"""The only part that can create containers, and only one kind: a throwaway
browser from the fixed list below. It takes an ID, a browser name and a
password, nothing else, and answers only to the dashboard.

Each browser gets its own Docker network that only the gateway joins, so
browsers can't see each other. session-firewall keeps them off this server
and its local network.
"""

import hmac
import ipaddress
import os
import re
import sys
import threading

import docker
from flask import Flask, jsonify, request

TAG = os.environ.get("TOAST_SESSION_TAG", "1.18.0-rolling-weekly")
BROWSERS = ("chrome", "firefox", "brave", "edge", "chromium", "vivaldi", "tor-browser")
TOKEN = os.environ.get("TOAST_LAUNCHER_TOKEN", "")
GATEWAY = "toast_gateway"
POOL = ipaddress.ip_network("10.213.0.0/16")  # firewall/run.sh blocks this range
LABEL = {"toast.role": "session"}

app = Flask(__name__)
client = docker.from_env()
_network_lock = threading.Lock()


@app.before_request
def only_the_dashboard():
    if not hmac.compare_digest(request.headers.get("Authorization", "").encode(), f"Bearer {TOKEN}".encode()):
        return jsonify(error="no"), 401


def image(browser):
    return f"kasmweb/{browser}:{TAG}"


def make_network(name):
    with _network_lock:
        taken = [ipaddress.ip_network(cfg["Subnet"]) for n in client.networks.list()
                 for cfg in (n.attrs.get("IPAM", {}).get("Config") or []) if ":" not in cfg.get("Subnet", ":")]
        subnet = next(s for s in POOL.subnets(new_prefix=28) if not any(s.overlaps(t) for t in taken))
        return client.networks.create(name, driver="bridge", labels=LABEL, ipam=docker.types.IPAMConfig(
            pool_configs=[docker.types.IPAMPool(subnet=str(subnet))]))


def join_gateway(network):
    network.reload()
    if GATEWAY not in [c["Name"] for c in network.attrs["Containers"].values()]:
        subnet = ipaddress.ip_network(network.attrs["IPAM"]["Config"][0]["Subnet"])
        network.connect(GATEWAY, ipv4_address=str(subnet[14]))  # firewall/run.sh lets .14 of each /28 through


def remove(sid):
    name = f"toast_s_{sid}"
    try:
        client.containers.get(name).remove(force=True, v=True)
    except docker.errors.NotFound:
        pass
    try:
        network = client.networks.get(name)
    except docker.errors.NotFound:
        return
    network.reload()
    for c in network.attrs["Containers"]:
        network.disconnect(c, force=True)
    network.remove()


@app.get("/browsers")
def browsers():
    have = {t for i in client.images.list() for t in i.tags}
    return jsonify([b for b in BROWSERS if image(b) in have])


@app.get("/sessions")
def sessions():
    out = {}
    for c in client.containers.list(all=True, filters={"label": "toast.role=session"}):
        out[c.name.removeprefix("toast_s_")] = c.status
        if c.status == "running":
            try:
                join_gateway(client.networks.get(c.name))  # after the gateway was replaced
            except docker.errors.APIError as e:
                print(f"[launcher] gateway: {e.explanation}", flush=True)
    return jsonify(out)


@app.post("/sessions")
def create():
    body = request.get_json()
    sid, browser, password = str(body.get("id")), body.get("browser"), str(body.get("password"))
    if not re.fullmatch(r"s[0-9a-f]{16}", sid) or browser not in BROWSERS or not re.fullmatch(r"[0-9a-f]{48}", password):
        return jsonify(error="bad request"), 400
    name = f"toast_s_{sid}"
    try:
        network = make_network(name)
        c = client.containers.run(
            image(browser), name=name, detach=True, network=name, labels=LABEL,
            environment={"VNC_PW": password, "KASM_SVC_AUDIO": "0"},
            dns=["1.1.1.1", "9.9.9.9"], shm_size="512m",
            mem_limit=os.environ.get("TOAST_SESSION_MEMORY", "2g"), memswap_limit=os.environ.get("TOAST_SESSION_MEMORY", "2g"),
            nano_cpus=int(float(os.environ.get("TOAST_SESSION_CPUS", "2")) * 1e9), pids_limit=2048,
            cap_drop=["ALL"], security_opt=["no-new-privileges:true"],
            log_config=docker.types.LogConfig(type="none"))
        join_gateway(network)
        c.reload()
        return jsonify(ip=c.attrs["NetworkSettings"]["Networks"][name]["IPAddress"])
    except docker.errors.DockerException as e:
        print(f"[launcher] {e}", flush=True)
        remove(sid)
        return jsonify(error="could not start"), 500


@app.delete("/sessions/<sid>")
def delete(sid):
    if not re.fullmatch(r"s[0-9a-f]{16}", sid):
        return jsonify(error="bad request"), 400
    remove(sid)
    return jsonify(ok=True)


if __name__ == "__main__":
    from waitress import serve
    if len(TOKEN) < 32:
        sys.exit("TOAST_LAUNCHER_TOKEN must be a random string of 32+ characters")
    serve(app, host="0.0.0.0", port=8090, threads=8)
