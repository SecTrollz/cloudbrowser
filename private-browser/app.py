#!/usr/bin/env python3
"""
Toast Browser Dashboard
Reads Docker labels to auto-discover browser profiles and serves the control panel.
"""

import os
import json
import time
import ssl
import base64
import asyncio
import tempfile
import threading
import hmac
import sys
import yaml
import websockets
from flask import Flask, render_template_string, jsonify, request, redirect, Response
import docker
from vncdotool import api as vnc_api

import auth

app = Flask(__name__)
FARGATE = os.environ.get("TOAST_BACKEND") == "fargate"
if FARGATE:
    import fargate_mode
    client = None
else:
    client = docker.from_env()

COMPOSE_FILE = os.path.join(os.path.dirname(__file__), "docker-compose.yml")
DEFAULT_SECRET_PLACEHOLDER = "changeme_use_env_file"
TOAST_SECRET = os.environ.get("TOAST_SECRET", "")
VNC_IDLE_TIMEOUT = int(os.environ.get("TOAST_VNC_IDLE_TIMEOUT", "300"))
VNC_CONNECT_TIMEOUT = 10
KASM_INTERNAL_PORT = "6901"
KASM_WS_PATH = "/websockify"
KASM_USER = "kasm_user"

PASSWORD_HASH = os.environ.get("TOAST_PASSWORD_HASH", "")
password_file = fargate_mode.PasswordFile("/data/password_hash") if FARGATE else None
PUBLIC_HOST = os.environ.get("TOAST_HOSTNAME", "")

def password_hash():
    return password_file.read() if password_file else PASSWORD_HASH

TRUSTED_GATEWAY = os.environ.get("TOAST_TRUSTED_GATEWAY", "")
SESSION_COOKIE = "toast_session"
COOKIE_SECURE = os.environ.get("TOAST_COOKIE_SECURE", "true").lower() != "false"
PLACEHOLDER_SECRETS = {"", DEFAULT_SECRET_PLACEHOLDER, "replace_this_with_a_long_random_string"}

sessions = auth.Sessions()
login_throttle = auth.Throttle()

def check_config():
    """Refuse to start without real credentials, rather than run open."""
    problems = []
    if TOAST_SECRET in PLACEHOLDER_SECRETS or len(TOAST_SECRET) < 32:
        problems.append("TOAST_SECRET must be a random string of 32+ characters")
    if not FARGATE and not auth.valid_hash(PASSWORD_HASH):
        problems.append("TOAST_PASSWORD_HASH is missing or broken (run: ./toast.sh set-password)")
    if problems:
        sys.exit("Not starting:\n  - " + "\n  - ".join(problems))

def parse_env(env_list):
    d = {}
    for item in env_list or []:
        if "=" in item:
            k, v = item.split("=", 1)
            d[k] = v
    return d

def get_compose_browser_services():
    """Read docker-compose.yml for every service labeled toast.role=browser,
    regardless of whether it's ever been created in Docker yet."""
    services = {}
    try:
        with open(COMPOSE_FILE) as f:
            compose = yaml.safe_load(f) or {}
        for service_name, spec in (compose.get("services") or {}).items():
            labels = spec.get("labels") or []
            label_map = {}
            for item in labels:
                if isinstance(item, str) and "=" in item:
                    k, v = item.split("=", 1)
                    label_map[k] = v
            if label_map.get("toast.role") != "browser":
                continue
            services[label_map.get("toast.profile", service_name)] = {
                "service": service_name,
                "browser": label_map.get("toast.browser", "chrome"),
                "color": label_map.get("toast.color", "#6B7280"),
                "icon": label_map.get("toast.icon", "🌐"),
                "port": label_map.get("toast.port", "6901"),
            }
    except Exception as e:
        print(f"Compose parse error: {e}")
    return services

def get_profiles():
    """Combine live Docker containers with profiles only defined in docker-compose.yml
    so undeployed profiles show up instead of silently disappearing."""
    if FARGATE:
        return [fargate_mode.profile()]
    profiles = []
    deployed_names = set()
    try:
        containers = client.containers.list(all=True, filters={"label": "toast.role=browser"})
        for c in containers:
            labels = c.labels
            env = parse_env(c.attrs.get("Config", {}).get("Env", []))
            running = c.status == "running"
            name = labels.get("toast.profile", "unknown")
            deployed_names.add(name)
            networks = c.attrs.get("NetworkSettings", {}).get("Networks", {}) or {}
            ip = next(iter(networks.values()), {}).get("IPAddress", "")
            profiles.append({
                "name": name,
                "browser": labels.get("toast.browser", "chrome"),
                "color": labels.get("toast.color", "#6B7280"),
                "icon": labels.get("toast.icon", "🌐"),
                "port": labels.get("toast.port", "6901"),
                "container": c.name,
                "ip": ip,
                "deployed": True,
                "running": running,
                "status": c.status,
                "lang": env.get("LANG", "en-US"),
                "tz": env.get("TZ", "UTC"),
                "vnc_pw": env.get("VNC_PW", ""),
            })
    except Exception as e:
        print(f"Docker error: {e}")

    for name, spec in get_compose_browser_services().items():
        if name in deployed_names:
            continue
        profiles.append({
            "name": name,
            "browser": spec["browser"],
            "color": spec["color"],
            "icon": spec["icon"],
            "port": spec["port"],
            "container": None,
            "ip": "",
            "deployed": False,
            "running": False,
            "status": "not deployed",
            "lang": "-",
            "tz": "-",
            "vnc_pw": "",
            "deploy_cmd": f"docker compose up -d {spec['service']}",
        })

    return sorted(profiles, key=lambda x: x["name"])

def container_action(name, action):
    if FARGATE:
        if action != "stop" or name != fargate_mode.profile()["container"]:
            return {"ok": False, "error": "only stopping works here"}
        fargate_mode.shut_down("turned off by owner", delay=1)
        return {"ok": True}
    try:
        c = client.containers.get(name)
        if c.labels.get("toast.role") != "browser":
            return {"ok": False, "error": "not a browser profile"}
        if action == "start":
            c.start()
        elif action == "stop":
            c.stop(timeout=5)
        elif action == "restart":
            c.restart(timeout=5)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}

def has_api_token():
    supplied = request.headers.get("Authorization", "")
    return hmac.compare_digest(supplied.encode(), f"Bearer {TOAST_SECRET}".encode())

def client_address():
    # Only the gateway may say who the visitor is. Anyone else who sends the
    # header (a compromised profile, say) is counted under their own address.
    if TRUSTED_GATEWAY and request.remote_addr == TRUSTED_GATEWAY:
        return request.headers.get("X-Real-IP") or request.remote_addr
    return request.remote_addr or "unknown"

# Everything needs a login unless it's listed here, so a new route is
# private by default.
PUBLIC_ENDPOINTS = {"login", "healthz"}

@app.before_request
def require_login():
    if request.endpoint in PUBLIC_ENDPOINTS or has_api_token():
        return None
    if not sessions.valid(request.cookies.get(SESSION_COOKIE)):
        if request.path == "/" and request.method == "GET":
            return redirect("/login")
        return jsonify({"ok": False, "error": "login required"}), 401
    # Another site can't add this header without permission, so a form or
    # script elsewhere can't act with the owner's session.
    if request.method not in ("GET", "HEAD") and request.headers.get("X-Toast") != "1":
        return jsonify({"ok": False, "error": "missing X-Toast header"}), 403
    return None

@app.after_request
def security_headers(resp):
    resp.headers.setdefault("Cache-Control", "no-store")
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp

def get_profile_by_name(name):
    for p in get_profiles():
        if p["name"] == name:
            return p
    return None

def require_running_profile(name):
    """Returns (profile, None) or (None, (response, status)) for route handlers."""
    p = get_profile_by_name(name)
    if p is None:
        return None, (jsonify({"ok": False, "error": "no such profile"}), 404)
    if not p["running"]:
        return None, (jsonify({"ok": False, "error": "profile is not running"}), 409)
    return p, None

class VNCError(Exception):
    pass

class WSBridge:
    """KasmVNC only exposes RFB tunneled inside a WebSocket at /websockify on
    its HTTPS port (verified — no separate raw VNC TCP port is listening in
    this image) — the exact same endpoint the browser's own noVNC client
    connects to, self-signed cert, HTTP Basic Auth on the upgrade request,
    'binary' subprotocol. vncdotool only speaks plain TCP RFB, so this runs a
    local per-profile TCP listener that transparently forwards bytes to/from
    that same WebSocket endpoint — a protocol shim, not an alternate path.

    NOTE: each browser_* service needs VNCOPTIONS=-SecurityTypes None (see
    docker-compose.yml) because this image's legacy classic-VNC-Auth
    challenge doesn't validate against VNC_PW (its password file isn't
    derived from it) — without disabling it, RFB auth fails outright and
    nothing works, not even screenshots. With it disabled, screenshot
    capture is fully verified working; mouse/keyboard control endpoints
    exist and report success but have NOT been confirmed to actually land
    input on the browser in testing — likely because that same legacy auth
    layer is also how KasmVNC grants the "owner" (write/input) role from
    its .kasmpasswd permission model, which a bare RFB connection bypassing
    it never acquires. Fixing this needs figuring out how KasmVNC ties
    input authorization to a WS-tunneled RFB session outside that legacy
    challenge — not yet solved here."""

    def __init__(self):
        self._loop = asyncio.new_event_loop()
        threading.Thread(target=self._loop.run_forever, daemon=True).start()
        self._ports = {}
        self._lock = threading.Lock()

    def get_local_port(self, name, ip, password):
        with self._lock:
            cached = self._ports.get(name)
        if cached:
            return cached
        fut = asyncio.run_coroutine_threadsafe(self._start_server(ip, password), self._loop)
        local_port = fut.result(timeout=VNC_CONNECT_TIMEOUT)
        with self._lock:
            self._ports[name] = local_port
        return local_port

    def invalidate(self, name):
        with self._lock:
            self._ports.pop(name, None)

    async def _start_server(self, ip, password):
        async def handle(reader, writer):
            url = f"wss://{ip}:{KASM_INTERNAL_PORT}{KASM_WS_PATH}"
            auth = base64.b64encode(f"{KASM_USER}:{password}".encode()).decode()
            ssl_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ssl_ctx.check_hostname = False
            ssl_ctx.verify_mode = ssl.CERT_NONE
            try:
                async with websockets.connect(
                    url, subprotocols=["binary"],
                    additional_headers={
                        "Authorization": f"Basic {auth}",
                        "Origin": f"https://{ip}:{KASM_INTERNAL_PORT}",
                    },
                    ssl=ssl_ctx, max_size=None,
                ) as ws:
                    async def tcp_to_ws():
                        try:
                            while True:
                                data = await reader.read(65536)
                                if not data:
                                    break
                                await ws.send(data)
                        except Exception:
                            pass
                    async def ws_to_tcp():
                        try:
                            async for msg in ws:
                                writer.write(msg)
                                await writer.drain()
                        except Exception:
                            pass
                    await asyncio.gather(tcp_to_ws(), ws_to_tcp())
            finally:
                writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        return server.sockets[0].getsockname()[1]

ws_bridge = WSBridge()

class VNCPool:
    """Pools RFB (raw VNC, port 5901) connections to each profile's container,
    reached directly over the toast_net bridge — the same session KasmVNC's own
    web UI streams over websockets, not a separate automation channel.

    One RLock per profile serializes all operations against that profile's
    session (screenshot/move/click/type must not interleave on one RFB
    connection); different profiles run fully concurrently. A daemon thread
    reaps connections idle past VNC_IDLE_TIMEOUT."""

    def __init__(self, idle_timeout=VNC_IDLE_TIMEOUT):
        self._idle_timeout = idle_timeout
        self._dict_lock = threading.Lock()
        self._locks = {}
        self._clients = {}
        threading.Thread(target=self._reap_loop, daemon=True).start()

    def _get_lock(self, name):
        with self._dict_lock:
            if name not in self._locks:
                self._locks[name] = threading.RLock()
            return self._locks[name]

    def _connect(self, name, host, password):
        local_port = ws_bridge.get_local_port(name, host, password)
        vnc_client = vnc_api.connect(f"127.0.0.1::{local_port}", password=password,
                                      timeout=VNC_CONNECT_TIMEOUT)
        self._clients[name] = {"client": vnc_client, "last_used": time.time()}
        return vnc_client

    def invalidate(self, name):
        entry = self._clients.pop(name, None)
        if entry:
            try:
                entry["client"].disconnect()
            except Exception:
                pass
        ws_bridge.invalidate(name)

    def execute(self, name, host, password, op):
        lock = self._get_lock(name)
        with lock:
            entry = self._clients.get(name)
            vnc_client = entry["client"] if entry else self._connect(name, host, password)
            try:
                result = op(vnc_client)
                self._clients[name]["last_used"] = time.time()
                return result
            except Exception:
                self.invalidate(name)
                try:
                    vnc_client = self._connect(name, host, password)
                    result = op(vnc_client)
                    self._clients[name]["last_used"] = time.time()
                    return result
                except Exception as e:
                    raise VNCError(str(e))

    def _reap_loop(self):
        while True:
            time.sleep(30)
            now = time.time()
            with self._dict_lock:
                stale = [n for n, e in self._clients.items()
                         if now - e["last_used"] > self._idle_timeout]
            for n in stale:
                print(f"[vnc-pool] idle timeout, disconnecting '{n}'")
                self.invalidate(n)

vnc_pool = VNCPool()

def _capture_png(vnc_client):
    fd, path = tempfile.mkstemp(suffix=".png", dir="/tmp")
    os.close(fd)
    try:
        vnc_client.captureScreen(path)
        with open(path, "rb") as f:
            return f.read()
    finally:
        try:
            os.remove(path)
        except OSError:
            pass

def _type_text(vnc_client, text):
    for ch in text:
        vnc_client.keyPress("minus" if ch == "-" else ch)

DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Toast Browser</title>
<style>
  :root {
    --bg: #0a0a0f;
    --surface: #12121a;
    --surface2: #1a1a26;
    --border: rgba(255,255,255,0.07);
    --text: #e8e8f0;
    --muted: #6b6b8a;
    --accent: #7c6cfc;
    --green: #22d3a0;
    --red: #f4476b;
    --mono: 'Space Mono', ui-monospace, monospace;
    --sans: 'DM Sans', system-ui, sans-serif;
  }

  * { box-sizing: border-box; margin: 0; padding: 0; }

  body {
    background: var(--bg);
    color: var(--text);
    font-family: var(--sans);
    min-height: 100vh;
    background-image:
      radial-gradient(ellipse 60% 40% at 70% 10%, rgba(124,108,252,0.08) 0%, transparent 60%),
      radial-gradient(ellipse 40% 30% at 10% 80%, rgba(34,211,160,0.05) 0%, transparent 50%);
  }

  header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 24px 40px;
    border-bottom: 1px solid var(--border);
    backdrop-filter: blur(8px);
    position: sticky;
    top: 0;
    z-index: 100;
    background: rgba(10,10,15,0.85);
  }

  .logo {
    display: flex;
    align-items: center;
    gap: 12px;
  }

  .logo-mark {
    width: 36px; height: 36px;
    background: linear-gradient(135deg, var(--accent), var(--green));
    border-radius: 10px;
    display: flex; align-items: center; justify-content: center;
    font-size: 18px;
  }

  .logo-text {
    font-family: var(--mono);
    font-size: 15px;
    font-weight: 700;
    letter-spacing: 0.05em;
  }

  .logo-sub {
    font-size: 11px;
    color: var(--muted);
    font-family: var(--mono);
    letter-spacing: 0.1em;
    text-transform: uppercase;
  }

  .header-meta {
    font-family: var(--mono);
    font-size: 11px;
    color: var(--muted);
    display: flex;
    align-items: center;
    gap: 16px;
  }

  .status-dot {
    width: 6px; height: 6px;
    border-radius: 50%;
    background: var(--green);
    box-shadow: 0 0 6px var(--green);
    display: inline-block;
    margin-right: 5px;
  }

  main {
    max-width: 1200px;
    margin: 0 auto;
    padding: 48px 40px;
  }

  .section-header {
    margin-bottom: 28px;
    display: flex;
    align-items: baseline;
    gap: 12px;
  }

  .section-title {
    font-family: var(--mono);
    font-size: 12px;
    text-transform: uppercase;
    letter-spacing: 0.15em;
    color: var(--muted);
  }

  .section-line {
    flex: 1;
    height: 1px;
    background: var(--border);
  }

  .grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(320px, 1fr));
    gap: 16px;
    margin-bottom: 60px;
  }

  .card {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 16px;
    padding: 24px;
    position: relative;
    overflow: hidden;
    transition: border-color 0.2s, transform 0.15s;
    cursor: default;
  }

  .card:hover {
    border-color: rgba(255,255,255,0.14);
    transform: translateY(-1px);
  }

  .card::before {
    content: '';
    position: absolute;
    top: 0; left: 0; right: 0;
    height: 2px;
    background: var(--profile-color);
    opacity: 0.8;
  }

  .card-top {
    display: flex;
    align-items: flex-start;
    justify-content: space-between;
    margin-bottom: 20px;
  }

  .profile-icon {
    width: 48px; height: 48px;
    border-radius: 12px;
    display: flex; align-items: center; justify-content: center;
    font-size: 22px;
    background: color-mix(in srgb, var(--profile-color) 12%, transparent);
    border: 1px solid color-mix(in srgb, var(--profile-color) 25%, transparent);
  }

  .badge {
    font-family: var(--mono);
    font-size: 10px;
    padding: 4px 8px;
    border-radius: 20px;
    text-transform: uppercase;
    letter-spacing: 0.05em;
    font-weight: 700;
  }

  .badge-running {
    background: rgba(34,211,160,0.12);
    color: var(--green);
    border: 1px solid rgba(34,211,160,0.25);
  }

  .badge-stopped {
    background: rgba(107,107,138,0.12);
    color: var(--muted);
    border: 1px solid rgba(107,107,138,0.2);
  }

  .badge-undeployed {
    background: rgba(244,71,107,0.08);
    color: var(--red);
    border: 1px dashed rgba(244,71,107,0.3);
  }

  .card-undeployed { opacity: 0.75; }

  .deploy-hint {
    font-family: var(--mono);
    font-size: 10px;
    color: var(--muted);
    background: var(--surface2);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 10px 12px;
    margin: 16px 0;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    word-break: break-all;
  }

  .profile-name {
    font-size: 18px;
    font-weight: 600;
    margin-bottom: 4px;
    text-transform: capitalize;
  }

  .profile-meta {
    font-family: var(--mono);
    font-size: 11px;
    color: var(--muted);
    display: flex;
    gap: 12px;
  }

  .profile-meta span {
    display: flex;
    align-items: center;
    gap: 4px;
  }

  .fingerprint-block {
    background: var(--surface2);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px 14px;
    margin: 16px 0;
    font-family: var(--mono);
    font-size: 10px;
    color: var(--muted);
    line-height: 1.8;
  }

  .fp-row {
    display: flex;
    justify-content: space-between;
    gap: 8px;
  }

  .fp-key { color: var(--muted); }
  .fp-val { color: var(--text); opacity: 0.7; }

  .login-block {
    background: color-mix(in srgb, var(--accent) 6%, var(--surface2));
    border: 1px solid color-mix(in srgb, var(--accent) 18%, var(--border));
    border-radius: 10px;
    padding: 12px 14px;
    margin: 0 0 16px;
    font-family: var(--mono);
    font-size: 10px;
    color: var(--muted);
    line-height: 1.8;
  }

  .pw-mask {
    cursor: pointer;
    user-select: none;
    letter-spacing: 1px;
  }

  .copy-btn {
    background: transparent;
    border: none;
    color: var(--muted);
    cursor: pointer;
    font-size: 11px;
    padding: 0 0 0 8px;
    line-height: 1;
  }

  .copy-btn:hover { color: var(--accent); }

  .actions {
    display: flex;
    gap: 8px;
    margin-top: 16px;
  }

  .btn {
    flex: 1;
    padding: 9px 0;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: transparent;
    color: var(--text);
    font-family: var(--mono);
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.05em;
    text-transform: uppercase;
    cursor: pointer;
    transition: all 0.15s;
    text-decoration: none;
    display: flex; align-items: center; justify-content: center;
    gap: 5px;
  }

  .btn:hover {
    background: rgba(255,255,255,0.05);
    border-color: rgba(255,255,255,0.15);
  }

  .btn-open {
    background: color-mix(in srgb, var(--profile-color) 12%, transparent);
    border-color: color-mix(in srgb, var(--profile-color) 30%, transparent);
    color: var(--profile-color);
  }

  .btn-open:hover {
    background: color-mix(in srgb, var(--profile-color) 20%, transparent);
  }

  .btn-stop { color: var(--red); }
  .btn-stop:hover { border-color: rgba(244,71,107,0.3); background: rgba(244,71,107,0.07); }

  .btn-start { color: var(--green); }
  .btn-start:hover { border-color: rgba(34,211,160,0.3); background: rgba(34,211,160,0.07); }

  .privacy-panel {
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 16px;
    padding: 28px 32px;
    margin-bottom: 40px;
  }

  .privacy-title {
    font-family: var(--mono);
    font-size: 13px;
    font-weight: 700;
    margin-bottom: 6px;
    display: flex; align-items: center; gap: 8px;
  }

  .privacy-desc {
    font-size: 13px;
    color: var(--muted);
    line-height: 1.6;
    margin-bottom: 20px;
    max-width: 700px;
  }

  .principles {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(200px, 1fr));
    gap: 12px;
  }

  .principle {
    background: var(--surface2);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px;
    font-size: 12px;
  }

  .principle-icon { font-size: 18px; margin-bottom: 6px; }
  .principle-title { font-weight: 600; margin-bottom: 3px; }
  .principle-text { color: var(--muted); font-size: 11px; line-height: 1.5; }

  .add-card {
    background: transparent;
    border: 1px dashed rgba(255,255,255,0.1);
    border-radius: 16px;
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 10px;
    padding: 40px;
    cursor: pointer;
    transition: all 0.2s;
    color: var(--muted);
    text-decoration: none;
    min-height: 200px;
    font-family: var(--mono);
    font-size: 11px;
    text-transform: uppercase;
    letter-spacing: 0.1em;
  }

  .add-card:hover {
    border-color: rgba(124,108,252,0.3);
    background: rgba(124,108,252,0.04);
    color: var(--accent);
  }

  .add-icon {
    font-size: 28px;
    opacity: 0.4;
  }

  footer {
    border-top: 1px solid var(--border);
    padding: 20px 40px;
    font-family: var(--mono);
    font-size: 10px;
    color: var(--muted);
    display: flex;
    justify-content: space-between;
    letter-spacing: 0.05em;
    text-transform: uppercase;
  }

  .tag {
    font-family: var(--mono);
    font-size: 9px;
    padding: 2px 6px;
    background: rgba(124,108,252,0.1);
    color: var(--accent);
    border-radius: 4px;
    border: 1px solid rgba(124,108,252,0.2);
  }

  @media (max-width: 640px) {
    header, main, footer { padding-left: 20px; padding-right: 20px; }
    .grid { grid-template-columns: 1fr; }
    .header-meta { display: none; }
  }

  .switcher { margin-bottom: 40px; }

  .switcher-strip {
    display: flex;
    align-items: center;
    gap: 8px;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 8px;
    margin-bottom: 10px;
    position: sticky;
    top: 88px;
    z-index: 90;
    overflow-x: auto;
  }

  .switcher-item {
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 2px;
    width: 52px;
    flex-shrink: 0;
    padding: 8px 0;
    border-radius: 8px;
    border: 1px solid transparent;
    background: transparent;
    cursor: pointer;
    color: var(--text);
    font-family: var(--sans);
  }

  .switcher-item:hover { background: rgba(255,255,255,0.05); }

  .switcher-item.active {
    border-color: color-mix(in srgb, var(--profile-color) 40%, transparent);
    background: color-mix(in srgb, var(--profile-color) 14%, transparent);
  }

  .switcher-item-disabled { opacity: 0.3; cursor: not-allowed; }

  .switcher-icon { font-size: 18px; }
  .switcher-key { font-family: var(--mono); font-size: 9px; color: var(--muted); }
  .switcher-spacer { flex: 1; }

  .workspace-frame-wrap {
    position: relative;
    min-height: 640px;
    border-radius: 16px;
    overflow: hidden;
    border: 1px solid var(--border);
    background: var(--surface);
  }

  .workspace-iframe {
    width: 100%;
    height: 640px;
    border: 0;
    display: block;
  }

  .workspace-empty, .workspace-fallback {
    display: flex;
    flex-direction: column;
    align-items: center;
    justify-content: center;
    gap: 16px;
    height: 640px;
    color: var(--muted);
    font-family: var(--mono);
    font-size: 12px;
    text-align: center;
    padding: 40px;
  }

  .workspace-fallback p { max-width: 420px; line-height: 1.6; }
</style>
</head>
<body>

<header>
  <div class="logo">
    <div class="logo-mark">🍞</div>
    <div>
      <div class="logo-text">TOAST BROWSER</div>
      <div class="logo-sub">Isolated Profile Manager</div>
    </div>
  </div>
  <div class="header-meta">
    <span><span class="status-dot"></span> self-hosted</span>
    <span>{{ profiles|length }} profiles</span>
    <span>{{ profiles|selectattr('running')|list|length }} active</span>
  </div>
  <button class="btn" style="flex:none; padding:10px 16px" onclick="logout()">Log out</button>
</header>

<main>

  {% set switchable = profiles|selectattr('deployed')|list %}
  {% if switchable %}
  <div class="switcher" id="switcher">
    <div class="switcher-strip" id="switcher-strip">
      {% for p in switchable %}
      <button class="switcher-item {{ '' if p.running else 'switcher-item-disabled' }}"
              style="--profile-color: {{ p.color }}"
              data-name="{{ p.name }}"
              {{ 'disabled' if not p.running }}
              onclick="switchProfile('{{ p.name }}')"
              title="{{ p.name }} (press {{ loop.index }})">
        <span class="switcher-icon">{{ p.icon }}</span>
        <span class="switcher-key">{{ loop.index }}</span>
      </button>
      {% endfor %}
      <div class="switcher-spacer"></div>
      <a id="switcher-newtab" class="btn" target="_blank" style="max-width:160px; flex:none;">↗ Open in new tab</a>
    </div>

    <div class="workspace-frame-wrap" id="workspace-wrap">
      <div class="workspace-empty" id="workspace-empty">
        Select a profile above (or press 1–{{ switchable|length }}) to view it here.
      </div>
      <iframe id="workspace-frame" class="workspace-iframe" style="display:none;"
              allow="clipboard-read; clipboard-write"></iframe>
      <div class="workspace-fallback" id="workspace-fallback" style="display:none;">
        <p>This profile hasn't loaded here yet — likely its self-signed certificate hasn't
        been trusted in this browser, or KasmVNC's login hasn't been accepted once.</p>
        <a id="workspace-fallback-link" class="btn btn-open" target="_blank">↗ Open once in a new tab to trust it, then come back</a>
      </div>
    </div>
  </div>
  {% endif %}

  <div class="privacy-panel">
    <div class="privacy-title">🔐 Fingerprint Isolation Architecture</div>
    <div class="privacy-desc">
      Each profile runs in its own Docker container with a separate filesystem, network stack, and browser state.
      Profiles cannot share cookies, storage, or canvas/WebGL fingerprints. No cross-profile association is possible at the OS level.
    </div>
    <div class="principles">
      <div class="principle">
        <div class="principle-icon">🗂️</div>
        <div class="principle-title">Separate Volumes</div>
        <div class="principle-text">Each profile has its own Docker volume — cookies, history, and storage never mix.</div>
      </div>
      <div class="principle">
        <div class="principle-icon">🌐</div>
        <div class="principle-title">Network Isolation</div>
        <div class="principle-text">Each container gets its own IP on the toast_net bridge. No shared sockets.</div>
      </div>
      <div class="principle">
        <div class="principle-icon">🖥️</div>
        <div class="principle-title">VNC Streaming</div>
        <div class="principle-text">Browser runs headless in container, streamed via KasmVNC — your local browser sees only pixels.</div>
      </div>
      <div class="principle">
        <div class="principle-icon">🧬</div>
        <div class="principle-title">Locale Spoofing</div>
        <div class="principle-text">Each profile uses a different timezone and language setting for distinct fingerprints.</div>
      </div>
      <div class="principle">
        <div class="principle-icon">🗑️</div>
        <div class="principle-title">Disposable Mode</div>
        <div class="principle-text">Stop a container and its ephemeral state is gone. Persistent profiles are opt-in via volumes.</div>
      </div>
      <div class="principle">
        <div class="principle-icon">🔒</div>
        <div class="principle-title">No Shared Secrets</div>
        <div class="principle-text">Each profile has its own VNC password. The dashboard signs you in without ever sending it to your browser.</div>
      </div>
    </div>
  </div>

  <div class="section-header">
    <span class="section-title">Browser Profiles</span>
    <div class="section-line"></div>
  </div>

  <div class="grid" id="profiles-grid">
    {% for p in profiles %}
    <div class="card {{ 'card-undeployed' if not p.deployed }}" style="--profile-color: {{ p.color }}">
      <div class="card-top">
        <div class="profile-icon">{{ p.icon }}</div>
        {% if not p.deployed %}
        <span class="badge badge-undeployed">⚠ not deployed</span>
        {% else %}
        <span class="badge {{ 'badge-running' if p.running else 'badge-stopped' }}">
          {{ '● running' if p.running else '○ stopped' }}
        </span>
        {% endif %}
      </div>

      <div class="profile-name">{{ p.name }}</div>
      <div class="profile-meta">
        <span>🌍 {{ p.browser }}</span>
        <span>⚡ :{{ p.port }}</span>
        <span class="tag">isolated</span>
      </div>

      {% if not p.deployed %}
      <div class="deploy-hint">
        <span id="cmd-{{ p.name }}">{{ p.deploy_cmd }}</span>
        <button class="copy-btn" onclick="copyPw(this, '{{ p.deploy_cmd }}')" title="copy command">📋</button>
      </div>
      <div class="fingerprint-block">
        <div class="fp-row"><span class="fp-key">status</span><span class="fp-val">defined in docker-compose.yml, container not created yet</span></div>
      </div>
      {% else %}
      <div class="fingerprint-block">
        <div class="fp-row"><span class="fp-key">locale</span><span class="fp-val">{{ p.lang }}</span></div>
        <div class="fp-row"><span class="fp-key">timezone</span><span class="fp-val">{{ p.tz }}</span></div>
        <div class="fp-row"><span class="fp-key">storage</span><span class="fp-val">isolated volume</span></div>
      </div>
      {% endif %}

      <div class="actions">
        {% if not p.deployed %}
        <span class="btn" style="opacity:0.5; cursor:default;" title="run the command above on the host">not deployed</span>
        {% elif p.running %}
        <a href="{{ stream_url(p.name) }}" target="_blank" rel="noopener" class="btn btn-open">↗ Open</a>
        <button class="btn btn-stop" onclick="containerAction('{{ p.container }}', 'stop')">■ Stop</button>
        {% if not fargate %}<button class="btn" onclick="containerAction('{{ p.container }}', 'restart')">↺</button>{% endif %}
        {% else %}
        <button class="btn btn-start" onclick="containerAction('{{ p.container }}', 'start')">▶ Start</button>
        {% endif %}
      </div>
    </div>
    {% endfor %}

    {% if fargate %}
    <a href="/__start" class="add-card">
      <div class="add-icon">⇄</div>
      <span>Switch profile</span>
    </a>
    {% else %}
    <a href="#" class="add-card" onclick="alert('Edit docker-compose.yml to add profiles, then run: docker compose up -d')">
      <div class="add-icon">+</div>
      <span>Add Profile</span>
      <span style="opacity:0.5; font-size:9px;">edit docker-compose.yml</span>
    </a>
    {% endif %}
  </div>

</main>

<footer>
  <span>Toast Browser — Self-Hosted · Open Source</span>
  <span>All browsing isolated in Docker containers · No telemetry · No cloud · No subscription</span>
</footer>

<script>
const TOAST_PROFILES = {{ profiles_data|tojson }};

async function apiFetch(url, opts = {}) {
  opts.headers = Object.assign({}, opts.headers, {'X-Toast': '1'});
  const res = await fetch(url, opts);
  if (res.status === 401) location.href = '/login';
  return res;
}

async function logout() {
  await apiFetch('/logout', { method: 'POST' });
  location.href = '/login';
}

async function containerAction(name, action) {
  const btn = event.target;
  btn.disabled = true;
  btn.textContent = '...';
  try {
    const res = await apiFetch(`/api/container/${name}/${action}`, { method: 'POST' });
    const data = await res.json();
    if (data.ok) {
      setTimeout(() => { location.href = {{ '"/__start"' | safe if fargate else '"/"' | safe }}; }, 1500);
    } else {
      alert('Error: ' + (data.error || 'unknown'));
      btn.disabled = false;
    }
  } catch(e) {
    alert('Request failed: ' + e.message);
    btn.disabled = false;
  }
}

function copyPw(btn, pw) {
  navigator.clipboard.writeText(pw).then(() => {
    const orig = btn.textContent;
    btn.textContent = '✓';
    setTimeout(() => btn.textContent = orig, 1200);
  });
}

let activeProfile = null;
let loadWatchdog = null;

function profileByName(name) { return TOAST_PROFILES.find(p => p.name === name); }

function switchProfile(name) {
  const p = profileByName(name);
  if (!p || !p.running) return;
  activeProfile = name;
  localStorage.setItem('toast_last_profile', name);

  document.querySelectorAll('.switcher-item').forEach(el =>
    el.classList.toggle('active', el.dataset.name === name));

  const url = p.url;
  document.getElementById('switcher-newtab').href = url;
  document.getElementById('workspace-fallback-link').href = url;

  const frame = document.getElementById('workspace-frame');
  const empty = document.getElementById('workspace-empty');
  const fallback = document.getElementById('workspace-fallback');

  empty.style.display = 'none';
  fallback.style.display = 'none';
  frame.style.display = 'block';
  frame.dataset.loaded = 'false';
  frame.src = url;

  clearTimeout(loadWatchdog);
  loadWatchdog = setTimeout(() => {
    if (frame.dataset.loaded !== 'true') {
      frame.style.display = 'none';
      fallback.style.display = 'flex';
    }
  }, 4000);
}

document.addEventListener('DOMContentLoaded', () => {
  const frame = document.getElementById('workspace-frame');
  if (!frame) return;
  frame.addEventListener('load', () => { frame.dataset.loaded = 'true'; });

  const last = localStorage.getItem('toast_last_profile');
  const lastProfile = last ? profileByName(last) : null;
  if (lastProfile && lastProfile.running) switchProfile(last);
});

window.addEventListener('keydown', (e) => {
  if (e.target.tagName === 'INPUT' || e.target.tagName === 'TEXTAREA') return;
  const deployed = TOAST_PROFILES.filter(p => p.deployed);
  const n = parseInt(e.key, 10);
  if (!Number.isNaN(n) && n >= 1 && n <= deployed.length) {
    switchProfile(deployed[n - 1].name);
  }
});
</script>

</body>
</html>"""

LOGIN_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Log in - Toast Browser</title>
<style>
  body { background:#0a0a0f; color:#e8e8f0; font:16px system-ui,sans-serif; min-height:100vh; margin:0; display:grid; place-items:center; }
  form { width:min(320px, 88vw); display:grid; gap:14px; }
  h1 { font-size:20px; margin:0 0 6px; }
  input, button { font:inherit; padding:12px; border-radius:10px; }
  input { background:#12121a; color:inherit; border:1px solid #6b6b8a; }
  button { background:#7c6cfc; color:#0a0a0f; font-weight:600; border:0; cursor:pointer; }
  :focus-visible { outline:3px solid #22d3a0; outline-offset:2px; }
  .error { color:#ff8ba3; margin:0; }
</style></head><body>
<form method="post" action="/login">
  <h1>Toast Browser</h1>
  {% if error %}<p class="error" role="alert">{{ error }}</p>{% endif %}
  {% if choosing %}<p>First visit. Choose a password of 12 or more characters.</p>{% endif %}
  <label for="password">{{ "New password" if choosing else "Password" }}</label>
  <input id="password" name="password" type="password" autocomplete="{{ 'new-password' if choosing else 'current-password' }}" required autofocus>
  {% if choosing %}<label for="again">Same password again</label>
  <input id="again" name="again" type="password" autocomplete="new-password" required>{% endif %}
  <button type="submit">{{ "Save and log in" if choosing else "Log in" }}</button>
</form></body></html>"""

@app.route("/healthz")
def healthz():
    return "ok"

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        if sessions.valid(request.cookies.get(SESSION_COOKIE)):
            return redirect("/")
        return render_template_string(LOGIN_HTML, error=None, choosing=FARGATE and not password_hash())
    who = client_address()
    if FARGATE and not password_hash():
        return choose_password(who)
    if login_throttle.blocked(who):
        print(f"[login] throttled {who}", flush=True)
        return render_template_string(
            LOGIN_HTML, error="Too many wrong passwords. Try again in 15 minutes."), 429
    if not auth.verify_password(request.form.get("password", "")[:1024], password_hash()):
        login_throttle.fail(who)
        print(f"[login] wrong password from {who}", flush=True)
        return render_template_string(LOGIN_HTML, error="Wrong password."), 401
    login_throttle.clear(who)
    print(f"[login] ok from {who}", flush=True)
    return logged_in()

def choose_password(who):
    # Pages inside the cloud browser can reach this port too. They can't fake
    # the public address, which only arrives through the owner's Cloudflare
    # login, so nothing in there can choose the password first.
    if request.host != PUBLIC_HOST or request.headers.get("Origin") != f"https://{PUBLIC_HOST}":
        return "", 403
    first, again = request.form.get("password", ""), request.form.get("again", "")
    problem = ("Use at least 12 characters." if len(first) < 12 else
               "Use 1024 characters or fewer." if len(first) > 1024 else
               "Those didn't match." if first != again else None)
    if problem:
        return render_template_string(LOGIN_HTML, error=problem, choosing=True), 400
    if not password_file.create(auth.hash_password(first)):
        return redirect("/login")
    print(f"[login] password chosen from {who}", flush=True)
    return logged_in()

def logged_in():
    resp = redirect("/")
    resp.set_cookie(SESSION_COOKIE, sessions.create(), httponly=True,
                    secure=COOKIE_SECURE, samesite="Lax", max_age=12 * 3600)
    return resp

@app.route("/logout", methods=["POST"])
def logout():
    sessions.end(request.cookies.get(SESSION_COOKIE))
    resp = jsonify({"ok": True})
    resp.delete_cookie(SESSION_COOKIE)
    return resp

def stream_url(name):
    return f"/p/{name}/?path=p/{name}/websockify&autoconnect=true&resize=remote"

_stream_cache = {}

@app.route("/internal/stream-auth/<name>")
def stream_auth(name):
    """The gateway asks this before proxying anything under /p/<name>/.
    It answers with where the profile is and its VNC login, which the gateway
    adds to the upstream request. The gateway never exposes this route."""
    if request.headers.get("X-Toast-Gateway") != "1":
        return "", 404
    hit = _stream_cache.get(name)
    if not hit or time.monotonic() - hit[0] > 5:
        p = get_profile_by_name(name)
        if not p or not p["running"] or not p["ip"]:
            return "", 403
        login_header = base64.b64encode(f"{KASM_USER}:{p['vnc_pw']}".encode()).decode()
        hit = (time.monotonic(), p["ip"], f"Basic {login_header}")
        _stream_cache[name] = hit
    resp = Response(status=204)
    resp.headers["X-Toast-Upstream"] = f"{hit[1]}:{KASM_INTERNAL_PORT}"
    resp.headers["X-Toast-Authorization"] = hit[2]
    return resp

@app.route("/")
def index():
    profiles = get_profiles()
    profiles_data = [
        {"name": p["name"], "running": p["running"], "deployed": p["deployed"], "url": stream_url(p["name"])}
        for p in profiles
    ]
    return render_template_string(DASHBOARD_HTML, profiles=profiles,
                                   profiles_data=profiles_data, stream_url=stream_url, fargate=FARGATE)

@app.route("/api/profiles")
def api_profiles():
    return jsonify([{k: v for k, v in p.items() if k not in ("vnc_pw", "ip")} for p in get_profiles()])

@app.route("/api/container/<name>/<action>", methods=["POST"])
def api_container(name, action):
    if action not in ("start", "stop", "restart"):
        return jsonify({"ok": False, "error": "invalid action"}), 400
    result = container_action(name, action)
    return jsonify(result)

@app.route("/api/control/<name>/screenshot", methods=["GET"])
def api_control_screenshot(name):
    p, err = require_running_profile(name)
    if err:
        return err
    try:
        png_bytes = vnc_pool.execute(name, p["ip"], p["vnc_pw"], _capture_png)
    except VNCError as e:
        return jsonify({"ok": False, "error": f"vnc error: {e}"}), 502
    return Response(png_bytes, mimetype="image/png")

@app.route("/api/control/<name>/move", methods=["POST"])
def api_control_move(name):
    p, err = require_running_profile(name)
    if err:
        return err
    data = request.get_json(silent=True) or {}
    x, y = data.get("x"), data.get("y")
    if not isinstance(x, int) or not isinstance(y, int):
        return jsonify({"ok": False, "error": "x and y (int) required"}), 400
    try:
        vnc_pool.execute(name, p["ip"], p["vnc_pw"], lambda c: c.mouseMove(x, y))
    except VNCError as e:
        return jsonify({"ok": False, "error": f"vnc error: {e}"}), 502
    return jsonify({"ok": True})

@app.route("/api/control/<name>/click", methods=["POST"])
def api_control_click(name):
    p, err = require_running_profile(name)
    if err:
        return err
    data = request.get_json(silent=True) or {}
    x, y, button = data.get("x"), data.get("y"), data.get("button", 1)
    if not isinstance(x, int) or not isinstance(y, int):
        return jsonify({"ok": False, "error": "x and y (int) required"}), 400
    def op(c):
        c.mouseMove(x, y)
        c.mousePress(button)
    try:
        vnc_pool.execute(name, p["ip"], p["vnc_pw"], op)
    except VNCError as e:
        return jsonify({"ok": False, "error": f"vnc error: {e}"}), 502
    return jsonify({"ok": True})

@app.route("/api/control/<name>/type", methods=["POST"])
def api_control_type(name):
    p, err = require_running_profile(name)
    if err:
        return err
    text = (request.get_json(silent=True) or {}).get("text", "")
    if not isinstance(text, str) or not text:
        return jsonify({"ok": False, "error": "text (str) required"}), 400
    try:
        vnc_pool.execute(name, p["ip"], p["vnc_pw"], lambda c: _type_text(c, text))
    except VNCError as e:
        return jsonify({"ok": False, "error": f"vnc error: {e}"}), 502
    return jsonify({"ok": True})

@app.route("/api/control/<name>/keypress", methods=["POST"])
def api_control_keypress(name):
    p, err = require_running_profile(name)
    if err:
        return err
    key = (request.get_json(silent=True) or {}).get("key", "")
    if not key:
        return jsonify({"ok": False, "error": "key (str) required, e.g. Return, Tab, ctrl-a"}), 400
    try:
        vnc_pool.execute(name, p["ip"], p["vnc_pw"], lambda c: c.keyPress(key))
    except VNCError as e:
        return jsonify({"ok": False, "error": f"vnc error: {e}"}), 502
    return jsonify({"ok": True})

if __name__ == "__main__":
    from waitress import serve
    check_config()
    if FARGATE:
        fargate_mode.watch()
        serve(app, host="127.0.0.1", port=8090, threads=16)
    else:
        serve(app, host="0.0.0.0", port=8080, threads=16)
