"""The automation path into a profile's live screen, used by /api/control."""

import asyncio
import base64
import os
import ssl
import tempfile
import threading
import time

import websockets
from vncdotool import api as vnc_api

VNC_IDLE_TIMEOUT = int(os.environ.get("TOAST_VNC_IDLE_TIMEOUT", "300"))
VNC_CONNECT_TIMEOUT = 10
KASM_INTERNAL_PORT = "6901"
KASM_WS_PATH = "/websockify"
KASM_USER = "kasm_user"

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

