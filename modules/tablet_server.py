"""
Recepción desde la tablet — servidor web local (solo biblioteca estándar).

La PC que corre WelcomeX publica una página táctil en la red Wi-Fi del salón.
La tablet la abre en el navegador (escaneando el QR que muestra la PC) y puede:
  - ver cuántos entraron y quién entró (con la hora),
  - buscar invitados y filtrar pendientes / acreditados,
  - acreditar y desacreditar,
  - repetir la bienvenida en la pantalla del kiosco,
  - agregar un invitado en la puerta.

No usa internet: funciona con que la PC y la tablet estén en el mismo Wi-Fi.
El acceso se protege con un PIN de 6 dígitos que cambia cada vez que se abre.

Las acciones que tocan el kiosco (video, sonido) no se hacen desde el hilo del
servidor: se encolan y la ventana principal las ejecuta con `procesar_cola()`.
"""

import json
import queue
import secrets
import socket
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.cookies import SimpleCookie
from urllib.parse import urlparse, parse_qs

from config.settings import DATABASE_PATH

PUERTO_BASE = 8765
KIOSCO_ID_TABLET = 0          # igual que el panel manual de la PC
MAX_INTENTOS_PIN = 8
BLOQUEO_SEGUNDOS = 60


# ─────────────────────────────────────────────────────────────────────────────
# Base de datos (conexión propia por pedido: el `db` global no es thread-safe)
# ─────────────────────────────────────────────────────────────────────────────

def _abrir():
    con = sqlite3.connect(DATABASE_PATH, timeout=5)
    con.row_factory = sqlite3.Row
    return con


@contextmanager
def _conectar():
    """Conexión que hace commit al terminar y siempre se cierra."""
    con = _abrir()
    try:
        yield con
        con.commit()
    finally:
        con.close()


def _invitados(evento_id):
    with _conectar() as con:
        filas = con.execute("""
            SELECT i.id, i.nombre, i.apellido, i.mesa, i.presente, i.acompanantes,
                   i.observaciones,
                   (SELECT a.timestamp FROM acreditaciones a
                     WHERE a.invitado_id = i.id AND a.evento_id = i.evento_id
                       AND a.tipo = 'ingreso'
                     ORDER BY a.timestamp DESC LIMIT 1) AS hora_ingreso
            FROM invitados i
            WHERE i.evento_id = ?
            ORDER BY i.apellido, i.nombre
        """, (evento_id,)).fetchall()
    return [dict(f) for f in filas]


def _ultimos_ingresos(evento_id, limite=30):
    with _conectar() as con:
        filas = con.execute("""
            SELECT a.tipo, a.timestamp, i.id, i.nombre, i.apellido, i.mesa
            FROM acreditaciones a
            JOIN invitados i ON a.invitado_id = i.id
            WHERE a.evento_id = ?
            ORDER BY a.timestamp DESC
            LIMIT ?
        """, (evento_id, limite)).fetchall()
    return [dict(f) for f in filas]


def _invitado(evento_id, invitado_id):
    with _conectar() as con:
        f = con.execute("SELECT * FROM invitados WHERE id = ? AND evento_id = ?",
                        (invitado_id, evento_id)).fetchone()
    return dict(f) if f else None


def _alternar_acreditacion(evento_id, invitado_id):
    """Misma lógica que DatabaseManager.acreditar_invitado: ingreso ↔ egreso."""
    con = _abrir()
    try:
        con.execute("BEGIN IMMEDIATE")
        ultima = con.execute("""
            SELECT tipo FROM acreditaciones
            WHERE invitado_id = ? AND evento_id = ?
            ORDER BY timestamp DESC LIMIT 1
        """, (invitado_id, evento_id)).fetchone()
        if not ultima or ultima["tipo"] == "egreso":
            tipo, presente = "ingreso", 1
        else:
            tipo, presente = "egreso", 0
        con.execute("""
            INSERT INTO acreditaciones (invitado_id, evento_id, tipo, timestamp, kiosco_id)
            VALUES (?, ?, ?, ?, ?)
        """, (invitado_id, evento_id, tipo, datetime.now().isoformat(), KIOSCO_ID_TABLET))
        con.execute("""
            UPDATE invitados SET presente = ?, kiosco_acreditador = ?
            WHERE id = ? AND evento_id = ?
        """, (presente, KIOSCO_ID_TABLET, invitado_id, evento_id))
        con.commit()
        return tipo
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def _agregar_invitado(evento_id, nombre, apellido, mesa):
    qr_code = f"EVT{evento_id}-{uuid.uuid4().hex[:8].upper()}"
    with _conectar() as con:
        cur = con.execute("""
            INSERT INTO invitados (evento_id, qr_code, nombre, apellido, mesa,
                                   observaciones, presente, fecha_registro)
            VALUES (?, ?, ?, ?, ?, ?, 0, ?)
        """, (evento_id, qr_code, nombre, apellido, mesa,
              "Agregado en la puerta (tablet)", datetime.now().isoformat()))
        return cur.lastrowid


# ─────────────────────────────────────────────────────────────────────────────
# Red
# ─────────────────────────────────────────────────────────────────────────────

def ip_local():
    """IP de la PC en la red Wi-Fi/LAN (no envía tráfico a internet)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"
    finally:
        s.close()


# ─────────────────────────────────────────────────────────────────────────────
# Servidor
# ─────────────────────────────────────────────────────────────────────────────

class ServidorTablet:
    def __init__(self, evento):
        self.evento = evento
        self.pin = f"{secrets.randbelow(1_000_000):06d}"
        self.tokens = set()
        self.cola = queue.Queue()          # acciones para el kiosco (hilo principal)
        self._intentos = {}                # ip -> (fallos, bloqueado_hasta)
        self._lock = threading.Lock()
        self._httpd = None
        self._hilo = None
        self.puerto = None

    # ── ciclo de vida ────────────────────────────────────────────────────────
    def iniciar(self):
        if self._httpd:
            return self.url()
        servidor = self
        handler = type("Handler", (_Handler,), {"servidor": servidor})
        ultimo_error = None
        for puerto in range(PUERTO_BASE, PUERTO_BASE + 10):
            try:
                self._httpd = ThreadingHTTPServer(("0.0.0.0", puerto), handler)
                self.puerto = puerto
                break
            except OSError as e:
                ultimo_error = e
        if not self._httpd:
            raise RuntimeError(f"No se pudo abrir un puerto para la tablet: {ultimo_error}")
        self._httpd.daemon_threads = True
        self._hilo = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._hilo.start()
        print(f"[Tablet] Panel en {self.url()}  PIN {self.pin}")
        return self.url()

    def detener(self):
        if self._httpd:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
        self._httpd = None
        self.tokens.clear()

    @property
    def activo(self):
        return self._httpd is not None

    def url(self):
        return f"http://{ip_local()}:{self.puerto}/"

    def url_con_pin(self):
        return f"{self.url()}?pin={self.pin}"

    # ── seguridad ────────────────────────────────────────────────────────────
    def bloqueado(self, ip):
        with self._lock:
            fallos, hasta = self._intentos.get(ip, (0, 0))
            return hasta > time.time()

    def validar_pin(self, ip, pin):
        with self._lock:
            fallos, hasta = self._intentos.get(ip, (0, 0))
            if hasta > time.time():
                return None
            if secrets.compare_digest(str(pin or ""), self.pin):
                self._intentos.pop(ip, None)
                token = secrets.token_urlsafe(24)
                self.tokens.add(token)
                return token
            fallos += 1
            hasta = time.time() + BLOQUEO_SEGUNDOS if fallos >= MAX_INTENTOS_PIN else 0
            self._intentos[ip] = (0 if hasta else fallos, hasta)
            return None

    # ── cola para el hilo principal ──────────────────────────────────────────
    def procesar_cola(self, kiosco):
        """Llamar desde la ventana principal (after). Ejecuta las acciones pendientes."""
        while True:
            try:
                accion, invitado = self.cola.get_nowait()
            except queue.Empty:
                return
            if not kiosco:
                continue
            try:
                if accion == "ingreso":
                    kiosco._beep("ok")
                    kiosco._mostrar_acreditacion(invitado, repetir=False)
                elif accion == "repetir":
                    kiosco._beep("repetir")
                    kiosco._mostrar_acreditacion(invitado, repetir=True)
            except Exception as e:
                print(f"[Tablet] Kiosco no disponible: {e}")


class _Handler(BaseHTTPRequestHandler):
    servidor: ServidorTablet = None

    def log_message(self, *args):
        pass

    # ── helpers ──────────────────────────────────────────────────────────────
    def _json(self, codigo, datos, cookie=None):
        cuerpo = json.dumps(datos, ensure_ascii=False).encode("utf-8")
        self.send_response(codigo)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        if cookie:
            self.send_header("Set-Cookie", f"wx_tablet={cookie}; Path=/; HttpOnly; SameSite=Strict")
        self.send_header("Content-Length", str(len(cuerpo)))
        self.end_headers()
        self.wfile.write(cuerpo)

    def _html(self):
        cuerpo = PAGINA.replace("{{EVENTO}}", _escapar(self.servidor.evento.get("nombre", ""))).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Length", str(len(cuerpo)))
        self.end_headers()
        self.wfile.write(cuerpo)

    def _token(self):
        c = SimpleCookie(self.headers.get("Cookie", ""))
        return c["wx_tablet"].value if "wx_tablet" in c else None

    def _autorizado(self):
        t = self._token()
        return bool(t) and t in self.servidor.tokens

    def _leer_json(self):
        largo = min(int(self.headers.get("Content-Length") or 0), 10_000)
        if not largo:
            return {}
        try:
            return json.loads(self.rfile.read(largo).decode("utf-8"))
        except Exception:
            return {}

    # ── rutas ────────────────────────────────────────────────────────────────
    def do_GET(self):
        ruta = urlparse(self.path)
        if ruta.path == "/":
            return self._html()
        if ruta.path == "/api/estado":
            if not self._autorizado():
                return self._json(401, {"error": "pin"})
            evento_id = self.servidor.evento["id"]
            invitados = _invitados(evento_id)
            presentes = sum(1 for i in invitados if i.get("presente"))
            return self._json(200, {
                "evento": self.servidor.evento.get("nombre", ""),
                "total": len(invitados),
                "presentes": presentes,
                "invitados": invitados,
                "ultimos": _ultimos_ingresos(evento_id),
            })
        self._json(404, {"error": "no existe"})

    def do_POST(self):
        ruta = urlparse(self.path).path
        ip = self.client_address[0]
        datos = self._leer_json()

        if ruta == "/api/login":
            if self.servidor.bloqueado(ip):
                return self._json(429, {"error": "Demasiados intentos. Esperá un minuto."})
            token = self.servidor.validar_pin(ip, datos.get("pin"))
            if not token:
                return self._json(403, {"error": "PIN incorrecto"})
            return self._json(200, {"ok": True}, cookie=token)

        if not self._autorizado():
            return self._json(401, {"error": "pin"})
        # Pedidos que cambian datos: solo desde la misma página (defensa CSRF básica)
        if self.headers.get("X-WelcomeX") != "1":
            return self._json(403, {"error": "origen"})

        evento_id = self.servidor.evento["id"]
        try:
            if ruta == "/api/acreditar":
                inv = _invitado(evento_id, int(datos.get("id", 0)))
                if not inv:
                    return self._json(404, {"error": "Invitado no encontrado"})
                tipo = _alternar_acreditacion(evento_id, inv["id"])
                if tipo == "ingreso":
                    inv["presente"] = 1
                    self.servidor.cola.put(("ingreso", inv))
                return self._json(200, {"ok": True, "tipo": tipo})

            if ruta == "/api/repetir":
                inv = _invitado(evento_id, int(datos.get("id", 0)))
                if not inv:
                    return self._json(404, {"error": "Invitado no encontrado"})
                self.servidor.cola.put(("repetir", inv))
                return self._json(200, {"ok": True})

            if ruta == "/api/agregar":
                nombre = str(datos.get("nombre", "")).strip()[:80]
                apellido = str(datos.get("apellido", "")).strip()[:80]
                mesa_txt = str(datos.get("mesa", "")).strip()
                if not nombre or not apellido:
                    return self._json(400, {"error": "Falta nombre o apellido"})
                mesa = int(mesa_txt) if mesa_txt.isdigit() else None
                nuevo_id = _agregar_invitado(evento_id, nombre, apellido, mesa)
                if datos.get("acreditar"):
                    _alternar_acreditacion(evento_id, nuevo_id)
                    inv = _invitado(evento_id, nuevo_id)
                    if inv:
                        self.servidor.cola.put(("ingreso", inv))
                return self._json(200, {"ok": True, "id": nuevo_id})
        except Exception as e:
            print(f"[Tablet] Error en {ruta}: {e}")
            return self._json(500, {"error": "No se pudo guardar. Probá de nuevo."})

        self._json(404, {"error": "no existe"})


def _escapar(texto):
    return (str(texto).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


# ─────────────────────────────────────────────────────────────────────────────
# Página de la tablet (una sola, sin archivos externos ni internet)
# ─────────────────────────────────────────────────────────────────────────────

PAGINA = r"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0f172a">
<meta name="mobile-web-app-capable" content="yes">
<title>Recepción — {{EVENTO}}</title>
<style>
  :root{--bg:#0f172a;--card:#1e293b;--borde:#334155;--txt:#f8fafc;--suave:#94a3b8;
        --ok:#10b981;--warn:#f59e0b;--err:#ef4444;--azul:#3b82f6;--oro:#d4af37}
  *{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
  html,body{margin:0;background:var(--bg);color:var(--txt);
            font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;font-size:18px}
  header{position:sticky;top:0;z-index:5;background:var(--card);border-bottom:1px solid var(--borde);
         padding:12px 16px;display:flex;align-items:center;gap:12px;flex-wrap:wrap}
  header h1{font-size:20px;margin:0;color:var(--oro);flex:1;min-width:180px}
  .contador{font-size:26px;font-weight:800}
  .contador small{font-size:15px;color:var(--suave);font-weight:400}
  .barra{height:6px;background:var(--borde);border-radius:3px;overflow:hidden;width:100%}
  .barra i{display:block;height:100%;background:var(--ok);width:0}
  main{display:grid;grid-template-columns:1fr;gap:14px;padding:14px}
  @media (min-width:900px){main{grid-template-columns:2fr 1fr}}
  .panel{background:var(--card);border:1px solid var(--borde);border-radius:14px;padding:12px}
  input,button{font:inherit}
  input[type=search],input[type=text],input[type=number],input[type=password]{
    width:100%;padding:14px;border-radius:10px;border:1px solid var(--borde);
    background:var(--bg);color:var(--txt);font-size:18px}
  .filtros{display:flex;gap:8px;margin:10px 0}
  .filtros button{flex:1;padding:12px;border-radius:10px;border:1px solid var(--borde);
                  background:transparent;color:var(--suave)}
  .filtros button.on{background:var(--azul);color:#fff;border-color:var(--azul)}
  ul{list-style:none;margin:0;padding:0}
  .inv{display:flex;align-items:center;gap:10px;padding:12px 8px;border-bottom:1px solid var(--borde)}
  .inv:last-child{border-bottom:0}
  .inv .datos{flex:1;min-width:0}
  .inv .nombre{font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
  .inv .sub{font-size:14px;color:var(--suave)}
  .inv.presente .nombre::before{content:"✅ "}
  .btn{border:0;border-radius:10px;padding:14px 16px;min-width:64px;font-weight:700;color:#fff;cursor:pointer}
  .btn.ok{background:var(--ok)} .btn.warn{background:var(--warn)} .btn.azul{background:var(--azul)}
  .btn.gris{background:var(--borde)}
  .btn:active{transform:scale(.97)}
  h2{font-size:17px;margin:4px 0 10px;color:var(--suave);font-weight:600}
  .feed li{padding:8px 4px;border-bottom:1px solid var(--borde);font-size:16px}
  .feed .hora{color:var(--suave);font-variant-numeric:tabular-nums;margin-right:8px}
  .feed .egreso{color:var(--warn)}
  .vacio{color:var(--suave);padding:16px;text-align:center}
  #login{max-width:380px;margin:12vh auto;padding:24px;text-align:center}
  #login h1{color:var(--oro)}
  #login input{text-align:center;letter-spacing:8px;font-size:28px;margin:14px 0}
  #login .btn{width:100%}
  .error{color:var(--err);min-height:24px}
  #aviso{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);background:var(--ok);
         color:#fff;padding:14px 22px;border-radius:12px;font-weight:700;display:none;z-index:20;
         max-width:90vw;text-align:center}
  #aviso.err{background:var(--err)}
  #sinconexion{display:none;background:var(--err);color:#fff;text-align:center;padding:8px;font-size:15px}
  .agregar{display:grid;grid-template-columns:1fr 1fr 110px;gap:8px;margin-top:8px}
  .agregar .acciones{grid-column:1/-1;display:flex;gap:8px}
  .agregar .acciones .btn{flex:1}
  details summary{cursor:pointer;color:var(--suave);padding:6px 0}
</style>
</head>
<body>
<div id="login" class="panel" hidden>
  <h1>Recepción</h1>
  <div>{{EVENTO}}</div>
  <input id="pin" type="password" inputmode="numeric" maxlength="6" autocomplete="off" placeholder="PIN">
  <div class="error" id="loginError"></div>
  <button class="btn azul" onclick="entrar()">Entrar</button>
  <p style="color:var(--suave);font-size:14px">El PIN aparece en la PC, en el botón “Tablet”.</p>
</div>

<div id="app" hidden>
  <div id="sinconexion">Sin conexión con la PC. Reintentando…</div>
  <header>
    <h1>{{EVENTO}}</h1>
    <div class="contador"><span id="presentes">0</span> <small>de <span id="total">0</span> entraron</small></div>
    <div class="barra"><i id="progreso"></i></div>
  </header>
  <main>
    <section class="panel">
      <input id="buscar" type="search" placeholder="Buscar por nombre, apellido o mesa" autocomplete="off">
      <div class="filtros">
        <button data-f="todos" class="on">Todos</button>
        <button data-f="pendientes">Faltan</button>
        <button data-f="acreditados">Entraron</button>
      </div>
      <ul id="lista"></ul>
    </section>
    <aside>
      <section class="panel">
        <h2>Últimos ingresos</h2>
        <ul class="feed" id="feed"></ul>
      </section>
      <section class="panel" style="margin-top:14px">
        <details>
          <summary>➕ Agregar invitado en la puerta</summary>
          <div class="agregar">
            <input id="nNombre" type="text" placeholder="Nombre">
            <input id="nApellido" type="text" placeholder="Apellido">
            <input id="nMesa" type="number" inputmode="numeric" placeholder="Mesa">
            <div class="acciones">
              <button class="btn ok" onclick="agregar(true)">Agregar y dar ingreso</button>
              <button class="btn gris" onclick="agregar(false)">Solo agregar</button>
            </div>
          </div>
        </details>
      </section>
    </aside>
  </main>
</div>
<div id="aviso"></div>

<script>
let datos = {invitados: [], ultimos: [], total: 0, presentes: 0};
let filtro = "todos";
let ocupado = false;

const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const hora = iso => iso ? iso.substring(11, 16) : "";
const norm = s => String(s ?? "").toLowerCase().normalize("NFD").replace(/[\u0300-\u036f]/g, "");

function aviso(texto, error) {
  const a = $("aviso");
  a.textContent = texto;
  a.className = error ? "err" : "";
  a.style.display = "block";
  clearTimeout(a._t);
  a._t = setTimeout(() => a.style.display = "none", 2200);
}

async function api(ruta, cuerpo) {
  const opciones = cuerpo === undefined ? {} : {
    method: "POST",
    headers: {"Content-Type": "application/json", "X-WelcomeX": "1"},
    body: JSON.stringify(cuerpo)
  };
  const r = await fetch(ruta, opciones);
  if (r.status === 401) { mostrarLogin(); throw new Error("pin"); }
  const j = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(j.error || "Error");
  return j;
}

function mostrarLogin() { $("app").hidden = true; $("login").hidden = false; $("pin").focus(); }

async function entrar(pin) {
  pin = pin ?? $("pin").value.trim();
  $("loginError").textContent = "";
  try {
    const r = await fetch("/api/login", {method: "POST", headers: {"Content-Type": "application/json"},
                                          body: JSON.stringify({pin})});
    const j = await r.json().catch(() => ({}));
    if (!r.ok) { $("loginError").textContent = j.error || "PIN incorrecto"; return; }
    history.replaceState(null, "", "/");
    $("login").hidden = true; $("app").hidden = false;
    refrescar();
  } catch (e) { $("loginError").textContent = "No se pudo conectar con la PC"; }
}
$("pin").addEventListener("keydown", e => { if (e.key === "Enter") entrar(); });

async function refrescar() {
  try {
    datos = await api("/api/estado");
    $("sinconexion").style.display = "none";
    pintar();
  } catch (e) {
    if (e.message !== "pin") $("sinconexion").style.display = "block";
  }
}

function pintar() {
  $("presentes").textContent = datos.presentes;
  $("total").textContent = datos.total;
  $("progreso").style.width = datos.total ? (100 * datos.presentes / datos.total) + "%" : "0";

  const q = norm($("buscar").value.trim());
  const orden = (a, b) => (a.apellido + " " + a.nombre).localeCompare(b.apellido + " " + b.nombre, "es", {sensitivity: "base"});
  let lista = datos.invitados.slice().sort(orden).filter(i => {
    if (filtro === "pendientes" && i.presente) return false;
    if (filtro === "acreditados" && !i.presente) return false;
    if (!q) return true;
    return norm(i.nombre + " " + i.apellido).includes(q) || norm(i.apellido + " " + i.nombre).includes(q)
           || String(i.mesa ?? "") === q;
  });
  const visibles = lista.slice(0, 200);
  $("lista").innerHTML = visibles.length ? visibles.map(i => `
    <li class="inv ${i.presente ? "presente" : ""}">
      <div class="datos">
        <div class="nombre">${esc(i.apellido)}, ${esc(i.nombre)}</div>
        <div class="sub">${i.mesa ? "Mesa " + esc(i.mesa) : "Sin mesa"}${i.acompanantes ? " · +" + esc(i.acompanantes) : ""}${i.presente && i.hora_ingreso ? " · entró " + hora(i.hora_ingreso) : ""}</div>
      </div>
      ${i.presente
        ? `<button class="btn azul" onclick="repetir(${i.id})" title="Repetir bienvenida">🔁</button>
           <button class="btn warn" onclick="acreditar(${i.id}, true)">Quitar</button>`
        : `<button class="btn ok" onclick="acreditar(${i.id}, false)">Dar ingreso</button>`}
    </li>`).join("") : `<li class="vacio">No hay invitados con ese filtro</li>`;
  if (lista.length > visibles.length)
    $("lista").insertAdjacentHTML("beforeend", `<li class="vacio">Mostrando 200 de ${lista.length}. Buscá para encontrar más.</li>`);

  $("feed").innerHTML = datos.ultimos.length ? datos.ultimos.map(u => `
    <li class="${u.tipo}"><span class="hora">${hora(u.timestamp)}</span>${u.tipo === "egreso" ? "↩︎ " : ""}${esc(u.nombre)} ${esc(u.apellido)}${u.mesa ? " · Mesa " + esc(u.mesa) : ""}</li>`).join("")
    : `<li class="vacio">Todavía no entró nadie</li>`;
}

async function acreditar(id, quitar) {
  if (ocupado) return;
  const inv = datos.invitados.find(i => i.id === id);
  if (quitar && !confirm(`¿Quitar el ingreso de ${inv ? inv.nombre + " " + inv.apellido : "este invitado"}?`)) return;
  ocupado = true;
  try {
    const r = await api("/api/acreditar", {id});
    aviso(r.tipo === "ingreso" ? `✅ ${inv ? inv.nombre + " " + inv.apellido : ""} entró` : "Ingreso quitado", r.tipo !== "ingreso");
    await refrescar();
  } catch (e) { if (e.message !== "pin") aviso(e.message, true); }
  ocupado = false;
}

async function repetir(id) {
  try { await api("/api/repetir", {id}); aviso("🔁 Bienvenida en pantalla"); }
  catch (e) { if (e.message !== "pin") aviso(e.message, true); }
}

async function agregar(darIngreso) {
  const cuerpo = {nombre: $("nNombre").value, apellido: $("nApellido").value, mesa: $("nMesa").value, acreditar: darIngreso};
  try {
    await api("/api/agregar", cuerpo);
    aviso(darIngreso ? "✅ Agregado y con ingreso" : "Invitado agregado");
    $("nNombre").value = $("nApellido").value = $("nMesa").value = "";
    await refrescar();
  } catch (e) { if (e.message !== "pin") aviso(e.message, true); }
}

let tBuscar;
$("buscar").addEventListener("input", () => { clearTimeout(tBuscar); tBuscar = setTimeout(pintar, 150); });
document.querySelectorAll(".filtros button").forEach(b => b.addEventListener("click", () => {
  document.querySelectorAll(".filtros button").forEach(x => x.classList.remove("on"));
  b.classList.add("on"); filtro = b.dataset.f; pintar();
}));

// Inicio: si vino con ?pin= (desde el QR de la PC) entra directo
const pinUrl = new URLSearchParams(location.search).get("pin");
fetch("/api/estado").then(r => {
  if (r.ok) { $("app").hidden = false; refrescar(); }
  else if (pinUrl) entrar(pinUrl);
  else mostrarLogin();
}).catch(mostrarLogin);
setInterval(() => { if (!$("app").hidden && !document.hidden) refrescar(); }, 2000);
</script>
</body>
</html>
"""
