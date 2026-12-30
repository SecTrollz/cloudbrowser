#!/usr/bin/env python3
"""
ByteSwamp Cloud Browser: accounts, time, payments, and the browsers themselves.

Two kinds of browser:
  - Saved profiles, from docker-compose.yml. Only the owner can see them.
  - Throwaway browsers, started by the launcher. Only whoever started one can
    open it, and it's deleted when its time runs out.
"""

import base64
import hmac
import json
import os
import secrets
import sqlite3
import sys
import threading
import time

import docker
import requests
import webauthn
import yaml
from flask import Flask, Response, g, jsonify, redirect, render_template, request
from webauthn.helpers import structs as wa

import accounts
import auth
import payments
import vnc
from accounts import Problem

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
FARGATE = os.environ.get("TOAST_BACKEND") == "fargate"  # customers only, no saved profiles
client = None if FARGATE else docker.from_env()

COMPOSE_FILE = os.path.join(os.path.dirname(__file__), "docker-compose.yml")
CAPTURE_DIR = os.path.join(os.path.dirname(__file__), "proxy-runtime")
DEFAULT_SECRET_PLACEHOLDER = "changeme_use_env_file"
TOAST_SECRET = os.environ.get("TOAST_SECRET", "")
PASSWORD_HASH = os.environ.get("TOAST_PASSWORD_HASH", "")
OWNER_EMAIL = os.environ.get("TOAST_OWNER_EMAIL", "").strip()
TRUSTED_GATEWAY = os.environ.get("TOAST_TRUSTED_GATEWAY", "")
LAUNCHER = os.environ.get("TOAST_LAUNCHER", "http://launcher:8090")
LAUNCHER_TOKEN = os.environ.get("TOAST_LAUNCHER_TOKEN", "")
SESSION_COOKIE = "toast_session"
COOKIE_SECURE = os.environ.get("TOAST_COOKIE_SECURE", "true").lower() != "false"
PLACEHOLDER_SECRETS = {"", DEFAULT_SECRET_PLACEHOLDER, "replace_this_with_a_long_random_string"}

MAX_MINUTES = int(float(os.environ.get("TOAST_MAX_HOURS", "168")) * 60)
MIN_MINUTES = 10
MAX_BROWSERS = int(os.environ.get("TOAST_MAX_BROWSERS", "4"))
BROWSERS_EACH = int(os.environ.get("TOAST_BROWSERS_PER_CUSTOMER", "1"))

NAMES = {"chrome": "Chrome", "firefox": "Firefox", "brave": "Brave", "edge": "Edge", "chromium": "Chromium",
         "vivaldi": "Vivaldi", "tor-browser": "Tor Browser", "tor": "Tor Browser"}

# Addresses and accounts are counted apart, so one can be locked without the other.
login_throttle = accounts.Throttle("login address")
email_throttle = accounts.Throttle("login account", limit=30)
signup_throttle = accounts.Throttle("signup", limit=5, window=3600)
password_throttle = accounts.Throttle("password")


def check_config():
    """Refuse to start without real credentials, rather than run open."""
    problems = []
    if TOAST_SECRET in PLACEHOLDER_SECRETS or len(TOAST_SECRET) < 32:
        problems.append("TOAST_SECRET must be a random string of 32+ characters")
    if not auth.valid_hash(PASSWORD_HASH):
        problems.append("TOAST_PASSWORD_HASH is missing or broken (run: ./toast.sh set-password)")
    if "@" not in OWNER_EMAIL:
        problems.append("TOAST_OWNER_EMAIL must be your email address")
    if len(LAUNCHER_TOKEN) < 32:
        problems.append("TOAST_LAUNCHER_TOKEN must be a random string of 32+ characters")
    if payments.key_problem():
        problems.append(payments.key_problem())
    if problems:
        sys.exit("Not starting:\n  - " + "\n  - ".join(problems))


# ---------------------------------------------------------------------------
# Who may do what
# ---------------------------------------------------------------------------

# A route that isn't listed here is for the owner only.
PUBLIC = {"home", "login", "signup", "reset", "rules", "healthz", "static", "stripe_webhook"}
STARTED = {"verify", "verify_send", "verify_code", "verify_phone", "passkey_options", "passkey_finish", "logout"}
MEMBER = {"live", "launch", "browser_time", "browser_end", "browser_list", "stream_auth", "time_page", "checkout",
          "account", "account_settings", "account_password", "account_logout_others",
          "account_logout_one", "account_delete", "account_export", "passkey_remove"}


def has_api_token():
    supplied = request.headers.get("Authorization", "")
    return request.path.startswith("/api/") and hmac.compare_digest(
        supplied.encode(), f"Bearer {TOAST_SECRET}".encode())


def client_address():
    # Only the gateway may say who the visitor is. Anyone else who sends the
    # header (a compromised profile, say) is counted under their own address.
    if TRUSTED_GATEWAY and request.remote_addr == TRUSTED_GATEWAY:
        return request.headers.get("X-Real-IP") or request.remote_addr
    return request.remote_addr or "unknown"


def refuse(status, error, page):
    if request.method == "GET" and page and not request.path.startswith(("/api/", "/internal/")):
        return redirect(page)
    return jsonify(ok=False, error=error), status


@app.before_request
def gatekeeper():
    g.user = g.login = None
    if has_api_token():
        return None
    # Another site can't add this header without permission, so a form or
    # script elsewhere can't act as someone who's logged in.
    if (request.method not in ("GET", "HEAD") and request.endpoint != "stripe_webhook"
            and request.headers.get("X-Toast") != "1"):
        return jsonify(ok=False, error="missing X-Toast header"), 403
    g.user, g.login = accounts.find_login(request.cookies.get(SESSION_COOKIE))
    if request.endpoint in PUBLIC:
        return None
    if not g.user:
        return refuse(401, "login required", "/login")
    if request.endpoint in STARTED:
        return None
    if next_step(g.user, g.login):
        return refuse(403, "finish verifying your account", "/verify")
    if request.endpoint in MEMBER or g.user["role"] == "owner":
        return None
    return refuse(404, "not found", None)


CSP = ("default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; "
       "form-action 'self'; object-src 'none'")


@app.after_request
def security_headers(resp):
    if request.endpoint == "static":
        resp.headers["Cache-Control"] = "public, max-age=300"
    else:
        resp.headers.setdefault("Cache-Control", "no-store")
    resp.headers.setdefault("Content-Security-Policy", CSP)
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    return resp


@app.errorhandler(Problem)
def problem(e):
    return jsonify(ok=False, error=str(e)), e.status


def origin():
    """This site as the visitor's browser sees it. The gateway only lets our own hostnames through."""
    host = request.host.split(":")[0]
    return f"http://{host}:8081" if host in ("localhost", "127.0.0.1") else f"https://{host}"


def form(name, limit=2048):
    return request.form.get(name, "")[:limit]


def form_minutes(name="minutes", low=MIN_MINUTES):
    try:
        n = int(form(name))
    except ValueError:
        n = -1
    if not low <= n <= MAX_MINUTES:
        raise Problem(f"Choose between {low} minutes and {MAX_MINUTES // 60} hours.")
    return n


def confirm_password():
    """Asked again before anything that could lock someone out of their account."""
    if password_throttle.blocked(g.user["id"]):
        raise Problem("Too many wrong passwords. Try again in 15 minutes.", 429)
    if not auth.verify_password(form("password", 1024), g.user["password"]):
        password_throttle.fail(g.user["id"])
        raise Problem("Wrong password.", 403)


def next_step(user, login):
    return accounts.next_step(user, login, public=request.host.split(":")[0] not in ("localhost", "127.0.0.1"))


def duration(seconds):
    seconds = max(int(seconds), 0)
    h, m = seconds // 3600, seconds % 3600 // 60
    return f"{h} h {m} min" if h and m else f"{h} h" if h else f"{m} min"


app.jinja_env.filters["duration"] = duration
app.jinja_env.filters["day"] = lambda t: time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(t))
app.jinja_env.globals.update(NAMES=NAMES)


@app.context_processor
def page_context():
    user = getattr(g, "user", None)
    inside = bool(user and not next_step(user, g.login))
    return {"user": user if inside else None, "half_user": user, "is_owner": inside and user["role"] == "owner"}


# ---------------------------------------------------------------------------
# Saved profiles
# ---------------------------------------------------------------------------

def watched(name, env):
    """Anything set up to see inside this profile's traffic. Shown to the
    owner on every page that lists it, so it can't be on without them knowing."""
    found = []
    if env.get("SSLKEYLOGFILE"):
        found.append("traffic keys are being saved")
    for file, what in (("policy.json", "traffic is sent through a proxy"), ("ca-cert.pem", "an extra certificate is trusted")):
        if os.path.exists(os.path.join(CAPTURE_DIR, os.path.basename(name), file)):
            found.append(what)
    return found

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
                "port": label_map.get("toast.port", "6901"),
            }
    except Exception as e:
        print(f"Compose parse error: {e}")
    return services

def get_profiles():
    """Combine live Docker containers with profiles only defined in docker-compose.yml
    so undeployed profiles show up instead of silently disappearing."""
    if FARGATE:
        return []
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
                "port": labels.get("toast.port", "6901"),
                "container": c.name,
                "ip": ip,
                "deployed": True,
                "running": running,
                "status": c.status,
                "lang": env.get("LANG", "en-US"),
                "tz": env.get("TZ", "UTC"),
                "vnc_pw": env.get("VNC_PW", ""),
                "watched": watched(name, env),
            })
    except Exception as e:
        print(f"Docker error: {e}")

    for name, spec in get_compose_browser_services().items():
        if name in deployed_names:
            continue
        profiles.append({
            "name": name,
            "browser": spec["browser"],
            "port": spec["port"],
            "container": None,
            "ip": "",
            "deployed": False,
            "running": False,
            "status": "not deployed",
            "lang": "-",
            "tz": "-",
            "vnc_pw": "",
            "watched": watched(name, {}),
            "deploy_cmd": f"docker compose up -d {spec['service']}",
        })

    return sorted(profiles, key=lambda x: x["name"])

def container_action(name, action):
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


# ---------------------------------------------------------------------------
# Throwaway browsers
# ---------------------------------------------------------------------------

def launcher(method, path, **kw):
    try:
        r = requests.request(method, LAUNCHER + path, timeout=90,
                             headers={"Authorization": f"Bearer {LAUNCHER_TOKEN}"}, **kw)
        r.raise_for_status()
        return r.json()
    except requests.RequestException as e:
        print(f"[launcher] {method} {path}: {type(e).__name__}", flush=True)
        return None


_catalog = {"at": -1000.0, "list": []}


def catalog():
    if time.monotonic() - _catalog["at"] > 60:
        found = launcher("GET", "/browsers")
        if found is not None:
            _catalog.update(at=time.monotonic(), list=found)
    return _catalog["list"]


def open_browsers(user_id):
    return accounts.rows("SELECT * FROM browsers WHERE user_id=? AND status IN ('starting','open') ORDER BY started", user_id)


def my_browser(sid):
    row = accounts.one("SELECT * FROM browsers WHERE id=? AND user_id=? AND status='open'", sid, g.user["id"])
    if not row:
        raise Problem("That browser has ended.", 404)
    return row


def end_browser(sid, unused=None):
    """Close it once, give back time that wasn't used, and delete the container."""
    now = time.time()
    with accounts.tx() as c:
        row = c.execute("SELECT b.*, u.role FROM browsers b JOIN users u ON u.id=b.user_id "
                        "WHERE b.id=? AND b.status IN ('starting','open')", (sid,)).fetchone()
        if row:
            c.execute("UPDATE browsers SET status='ended', ends=?, password='' WHERE id=?", (now, sid))
            left = unused if unused is not None else int((row["ends"] or now) - now)
            if row["role"] != "owner" and left > 0:
                accounts.post(c, row["user_id"], left, "unused time", "end:" + sid)
    _stream_cache.pop(sid, None)
    _warming.pop(sid, None)
    launcher("DELETE", "/sessions/" + sid)  # if this fails, the housekeeper tries again


@app.route("/api/browsers", methods=["GET"])
def browser_list():
    now = time.time()
    return jsonify(ok=True, balance=max(accounts.balance(g.user["id"]), 0), browsers=[
        {"id": b["id"], "browser": b["browser"], "status": b["status"],
         "left": None if b["ends"] is None else max(int(b["ends"] - now), 0)} for b in open_browsers(g.user["id"])])


@app.route("/api/browsers", methods=["POST"])
def launch():
    user, browser = g.user, form("browser")
    if browser not in catalog():
        raise Problem("That browser isn't available.")
    no_limit = user["role"] == "owner" and form("minutes") == "0"
    seconds = None if no_limit else form_minutes() * 60
    sid, password, now = "s" + secrets.token_hex(8), secrets.token_hex(24), time.time()
    with accounts.tx() as c:
        count = "SELECT count(*) n FROM browsers WHERE status IN ('starting','open')"
        if user["role"] != "owner" and c.execute(count + " AND user_id=?", (user["id"],)).fetchone()["n"] >= BROWSERS_EACH:
            raise Problem("You already have a browser open. End it first.", 409)
        if c.execute(count).fetchone()["n"] >= MAX_BROWSERS:
            raise Problem("All browsers are in use right now. Try again soon.", 503)
        if seconds:
            accounts.spend(c, user, seconds, "start:" + sid)
            c.execute("UPDATE users SET minutes=? WHERE id=?", (seconds // 60, user["id"]))
        c.execute("INSERT INTO browsers (id,user_id,browser,status,started,ends,password) VALUES (?,?,?,'starting',?,?,?)",
                  (sid, user["id"], browser, now, now + seconds if seconds else None, password))
    made = launcher("POST", "/sessions", json={"id": sid, "browser": browser, "password": password})
    if not made:
        end_browser(sid, unused=seconds or 0)
        raise Problem("The browser could not start. Your time was not used.", 502)
    now = time.time()  # the clock starts once the browser exists
    if made.get("state") == "starting":
        _warming[sid] = (now, now)
    accounts.run("UPDATE browsers SET status='open', ip=?, started=?, ends=? WHERE id=? AND status='starting'",
                 made["ip"], now, now + seconds if seconds else None, sid)
    return jsonify(ok=True, next=f"/live/{sid}")


@app.route("/api/browsers/<sid>/time", methods=["POST"])
def browser_time(sid):
    """Add time to a running browser."""
    b, extra = my_browser(sid), form_minutes(low=1) * 60
    if b["ends"] is None:
        raise Problem("This browser has no time limit.")
    with accounts.tx() as c:
        b = c.execute("SELECT * FROM browsers WHERE id=? AND status='open'", (sid,)).fetchone()
        if not b or b["ends"] <= time.time():
            raise Problem("That browser has ended.", 404)
        if b["ends"] + extra - time.time() > MAX_MINUTES * 60:
            raise Problem(f"A browser can run for up to {MAX_MINUTES // 60} hours at a time.")
        accounts.spend(c, g.user, extra, "add:" + secrets.token_hex(8))
        c.execute("UPDATE browsers SET ends=ends+? WHERE id=?", (extra, sid))
    return jsonify(ok=True, left=int(b["ends"] + extra - time.time()))


@app.route("/api/browsers/<sid>/end", methods=["POST"])
def browser_end(sid):
    my_browser(sid)
    end_browser(sid)
    return jsonify(ok=True, next="/")


@app.route("/api/timer/<name>", methods=["POST"])
def profile_timer(name):
    """Stop a saved profile after a while. 0 minutes means no limit."""
    p, err = require_running_profile(name)
    if err:
        return err
    if form("add"):
        extra = form_minutes("add", low=1) * 60
        accounts.run("UPDATE timers SET ends=ends+? WHERE profile=?", extra, name)
    elif form("minutes") == "0":
        accounts.run("DELETE FROM timers WHERE profile=?", name)
    else:
        accounts.run("INSERT OR REPLACE INTO timers VALUES (?,?)", name, time.time() + form_minutes(low=1) * 60)
    t = accounts.one("SELECT ends FROM timers WHERE profile=?", name)
    return jsonify(ok=True, left=int(t["ends"] - time.time()) if t else None)


# Fargate browsers take a minute or two to start. Nobody pays for that wait.
_warming, WARM_LIMIT = {}, 300  # id: (when it began, when its clock was last put back)


def hold_clocks(states):
    now = time.time()
    for sid in {s for s, state in states.items() if state == "starting"} | set(_warming):
        began, last = _warming.get(sid, (now, now))
        if sid not in states and now - last < 30:
            continue  # just made, so not in AWS's list yet
        accounts.run("UPDATE browsers SET started=started+?, ends=ends+? WHERE id=? AND status='open'", now - last, now - last, sid)
        if states.get(sid) == "starting":
            _warming[sid] = (began, now)
        else:
            _warming.pop(sid, None)
        if sid not in states or (states[sid] == "starting" and now - began > WARM_LIMIT):
            end_browser(sid)  # it never started, so all the time goes back


def housekeeping():
    running = launcher("GET", "/sessions")
    if running is not None:
        hold_clocks(running)
    now = time.time()
    for b in accounts.rows("SELECT id FROM browsers WHERE status='open' AND ends <= ?", now):
        end_browser(b["id"])
    for t in accounts.rows("SELECT profile FROM timers WHERE ends <= ?", now):
        p = get_profile_by_name(t["profile"])
        if not p or not p["running"] or container_action(p["container"], "stop")["ok"]:
            accounts.run("DELETE FROM timers WHERE profile=?", t["profile"])
    if running is not None:
        for b in accounts.rows("SELECT id,status,started,ends FROM browsers WHERE status IN ('starting','open')"):
            died = b["status"] == "open" and running.get(b["id"]) not in ("running", "starting") and now - b["started"] > 30
            stuck = b["status"] == "starting" and now - b["started"] > 180
            if died or stuck:
                end_browser(b["id"])
        for sid in running:
            if not accounts.one("SELECT 1 FROM browsers WHERE id=? AND status IN ('starting','open')", sid):
                launcher("DELETE", "/sessions/" + sid)


def housekeeper():
    turn = 0
    while True:
        try:
            housekeeping()
            if turn % 8 == 0:
                payments.settle_pending()
        except Exception as e:
            print(f"[housekeeping] {type(e).__name__}: {e}", flush=True)
        turn += 1
        time.sleep(15)


# ---------------------------------------------------------------------------
# Sign up, log in, verify
# ---------------------------------------------------------------------------

def log_in(user_id):
    token = accounts.start_login(user_id, request.headers.get("User-Agent", ""))
    user, login = accounts.find_login(token)
    resp = jsonify(ok=True, next="/verify" if next_step(user, login) else "/")
    resp.set_cookie(SESSION_COOKIE, token, httponly=True, secure=COOKIE_SECURE, samesite="Lax", max_age=accounts.LOGIN_MAX)
    return resp


@app.route("/healthz")
def healthz():
    return "ok"


@app.route("/rules")
def rules():
    return render_template("rules.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        return redirect("/") if g.user else render_template("login.html")
    who, email = client_address(), form("email").strip().lower()
    # The limit per email slows down guessing from many addresses. An account with
    # a passkey is safe from that, and mustn't be locked out by a stranger's guesses.
    if login_throttle.blocked(who) or (email_throttle.blocked(email) and not accounts.email_has_passkey(email)):
        print(f"[login] throttled {who}", flush=True)
        raise Problem("Too many wrong passwords. Try again in 15 minutes.", 429)
    user = accounts.check_password(email, form("password", 1024))
    if not user:
        login_throttle.fail(who)
        email_throttle.fail(email)
        print(f"[login] wrong password from {who}", flush=True)
        raise Problem("Wrong email or password.", 401)
    login_throttle.clear(who)
    print(f"[login] ok from {who}", flush=True)
    return log_in(user["id"])


@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "GET":
        return redirect("/") if g.user else render_template("signup.html", open=accounts.signup_open())
    who = client_address()
    if signup_throttle.blocked(who):
        raise Problem("Too many sign-ups from here. Try again in an hour.", 429)
    signup_throttle.fail(who)
    return log_in(accounts.sign_up(form("email"), form("password", 2048), form("rules") == "yes"))


@app.route("/reset", methods=["GET", "POST"])
def reset():
    if request.method == "GET":
        return render_template("reset.html", open=accounts.mail_ready())
    who = client_address()
    if signup_throttle.blocked("reset " + who):
        raise Problem("Too many tries. Try again in an hour.", 429)
    user = accounts.one("SELECT * FROM users WHERE email=? AND email_ok=1", form("email").strip())
    if not form("code"):
        signup_throttle.fail("reset " + who)
        if user:
            # In the background, so the answer takes the same time either way.
            threading.Thread(target=_quiet_send, args=(user, "reset"), daemon=True).start()
        return jsonify(ok=True, message="If there's an account for that email, a code is on its way.")
    accounts.check_new_password(form("password", 2048))
    try:
        if not user:
            raise Problem("That code is wrong or expired. Try again, or send a new one.")
        accounts.check_code(user, "reset", form("code"))
    except Problem:
        signup_throttle.fail("reset " + who)
        raise
    accounts.set_password(user["id"], form("password", 2048))
    return jsonify(ok=True, next="/login")


def _quiet_send(user, kind):
    try:
        accounts.send_code(user, kind)
    except Problem as e:
        print(f"[reset] {e}", flush=True)


@app.route("/logout", methods=["POST"])
def logout():
    accounts.run("DELETE FROM logins WHERE key=?", g.login["key"])
    resp = jsonify(ok=True, next="/login")
    resp.delete_cookie(SESSION_COOKIE)
    return resp


@app.route("/verify")
def verify():
    step = next_step(g.user, g.login)
    return render_template("verify.html", step=step) if step else redirect("/")


@app.route("/verify/phone", methods=["POST"])
def verify_phone():
    accounts.set_phone(g.user, form("phone"))
    accounts.send_code(accounts.one("SELECT * FROM users WHERE id=?", g.user["id"]), "phone")
    return jsonify(ok=True, message="Code sent.")


@app.route("/verify/send", methods=["POST"])
def verify_send():
    if g.user["email_ok"]:
        raise Problem("Your email is already verified.", 409)
    accounts.send_code(g.user, "email")
    return jsonify(ok=True, message="Code sent.")


@app.route("/verify/code", methods=["POST"])
def verify_code():
    kind = next_step(g.user, g.login)
    if kind not in ("email", "phone"):
        raise Problem("Nothing to verify.", 409)
    accounts.check_code(g.user, kind, form("code"))
    try:
        accounts.run(f"UPDATE users SET {kind}_ok=1 WHERE id=?", g.user["id"])
    except sqlite3.IntegrityError:
        raise Problem("That phone can't be used.", 409)
    return jsonify(ok=True, next="/verify")


@app.route("/passkey/options", methods=["POST"])
def passkey_options():
    step, uid, rp = next_step(g.user, g.login), g.user["id"], request.host.split(":")[0]
    keys = [wa.PublicKeyCredentialDescriptor(id=webauthn.base64url_to_bytes(k["id"]))
            for k in accounts.rows("SELECT id FROM passkeys WHERE user_id=?", uid)]
    if step == "use-passkey":
        o = webauthn.generate_authentication_options(rp_id=rp, allow_credentials=keys,
                                                     user_verification=wa.UserVerificationRequirement.REQUIRED)
        accounts.set_challenge(g.login["key"], o.challenge, "use")
    elif step in (None, "add-passkey"):
        if step is None:
            confirm_password()
        o = webauthn.generate_registration_options(
            rp_id=rp, rp_name="ByteSwamp", user_name=g.user["email"], user_id=f"cloudbrowser-{uid}".encode(),
            exclude_credentials=keys, authenticator_selection=wa.AuthenticatorSelectionCriteria(
                user_verification=wa.UserVerificationRequirement.REQUIRED))
        accounts.set_challenge(g.login["key"], o.challenge, "add")
    else:
        raise Problem("Verify your email and phone first.", 403)
    return jsonify(ok=True, create=step != "use-passkey", options=json.loads(webauthn.options_to_json(o)))


@app.route("/passkey/finish", methods=["POST"])
def passkey_finish():
    step, uid = next_step(g.user, g.login), g.user["id"]
    want = dict(expected_rp_id=request.host.split(":")[0], expected_origin=origin(), require_user_verification=True)
    credential = request.get_json(silent=True)
    if not isinstance(credential, dict):
        raise Problem("Passkey rejected.")
    if step == "use-passkey":
        challenge = accounts.take_challenge(g.login["key"], "use")
        k = accounts.one("SELECT * FROM passkeys WHERE id=? AND user_id=?", str(credential.get("id")), uid)
        if not k:
            raise Problem("Passkey rejected.")
        try:
            v = webauthn.verify_authentication_response(
                credential=credential, expected_challenge=challenge, credential_public_key=k["public_key"],
                credential_current_sign_count=k["counter"], **want)
        except Exception as e:
            print(f"[passkey] {type(e).__name__}", flush=True)
            raise Problem("Passkey rejected.")
        accounts.run("UPDATE passkeys SET counter=? WHERE id=?", v.new_sign_count, k["id"])
    elif step in (None, "add-passkey"):
        challenge = accounts.take_challenge(g.login["key"], "add")
        try:
            v = webauthn.verify_registration_response(credential=credential, expected_challenge=challenge, **want)
        except Exception as e:
            print(f"[passkey] {type(e).__name__}", flush=True)
            raise Problem("Passkey rejected.")
        try:
            accounts.run("INSERT INTO passkeys VALUES (?,?,?,?,?)", webauthn.helpers.bytes_to_base64url(v.credential_id),
                         uid, v.credential_public_key, v.sign_count, time.time())
        except sqlite3.IntegrityError:
            raise Problem("That passkey is already in use.")
    else:
        raise Problem("Verify your email and phone first.", 403)
    accounts.run("UPDATE logins SET proven=1 WHERE key=?", g.login["key"])
    return jsonify(ok=True, next="/account" if step is None else "/")


# ---------------------------------------------------------------------------
# Account
# ---------------------------------------------------------------------------

@app.route("/account")
def account():
    uid = g.user["id"]
    return render_template(
        "account.html", stay_choices=accounts.LOGIN_CHOICES, max_minutes=MAX_MINUTES, this_login=g.login["key"],
        passkeys=accounts.rows("SELECT * FROM passkeys WHERE user_id=? ORDER BY created", uid),
        logins=accounts.rows("SELECT * FROM logins WHERE user_id=? ORDER BY used DESC", uid))


@app.route("/account/settings", methods=["POST"])
def account_settings():
    if not form("stay").isdigit() or int(form("stay")) not in accounts.LOGIN_CHOICES:
        raise Problem("Choose how long to stay logged in.")
    accounts.run("UPDATE users SET stay=?, minutes=? WHERE id=?", int(form("stay")), form_minutes(), g.user["id"])
    return jsonify(ok=True, message="Saved.")


@app.route("/account/password", methods=["POST"])
def account_password():
    confirm_password()
    accounts.set_password(g.user["id"], form("new_password", 2048), keep=g.login["key"])
    return jsonify(ok=True, message="Password changed. Other devices were logged out.")


@app.route("/account/logout-others", methods=["POST"])
def account_logout_others():
    accounts.run("DELETE FROM logins WHERE user_id=? AND key<>?", g.user["id"], g.login["key"])
    return jsonify(ok=True, next="/account")


@app.route("/account/logout/<key>", methods=["POST"])
def account_logout_one(key):
    accounts.run("DELETE FROM logins WHERE user_id=? AND key=?", g.user["id"], key)
    return jsonify(ok=True, next="/account")


@app.route("/account/passkey/remove", methods=["POST"])
def passkey_remove():
    confirm_password()
    with accounts.tx() as c:
        n = c.execute("SELECT count(*) n FROM passkeys WHERE user_id=?", (g.user["id"],)).fetchone()["n"]
        if n < 2 and g.user["role"] != "owner":
            raise Problem("Add another passkey before you remove this one.", 409)
        c.execute("DELETE FROM passkeys WHERE id=? AND user_id=?", (form("id"), g.user["id"]))
    return jsonify(ok=True, next="/account")


@app.route("/account/export")
def account_export():
    uid = g.user["id"]
    def table(sql):
        return [dict(r) for r in accounts.rows(sql, uid)]
    body = {
        "account": {k: g.user[k] for k in ("email", "phone", "role", "rules_at", "stay", "minutes", "created")},
        "logins": table("SELECT created, used, device FROM logins WHERE user_id=?"),
        "time": table("SELECT created, seconds, reason FROM ledger WHERE user_id=?"),
        "payments": table("SELECT created, id, seconds, amount, currency, status FROM payments WHERE user_id=?"),
        "browsers": table("SELECT browser, started, ends FROM browsers WHERE user_id=?")}
    return Response(json.dumps(body, indent=2), mimetype="application/json",
                    headers={"Content-Disposition": "attachment; filename=cloud-browser-account.json"})


@app.route("/account/delete", methods=["POST"])
def account_delete():
    confirm_password()
    if g.user["role"] == "owner":
        raise Problem("The owner's account can't be deleted.", 409)
    for b in open_browsers(g.user["id"]):
        end_browser(b["id"])
    accounts.run("DELETE FROM users WHERE id=?", g.user["id"])
    resp = jsonify(ok=True, next="/")
    resp.delete_cookie(SESSION_COOKIE)
    return resp


# ---------------------------------------------------------------------------
# Time: balance and payments
# ---------------------------------------------------------------------------

@app.route("/time")
def time_page():
    uid, paid = g.user["id"], request.args.get("paid", "")
    result = None
    if accounts.one("SELECT 1 FROM payments WHERE id=? AND user_id=?", paid, uid):
        try:
            result = payments.settle(paid)
        except payments.stripe.StripeError:
            result = "pending"
    return render_template(
        "time.html", balance=max(accounts.balance(uid), 0), packs=payments.packs(), test_mode=payments.test_mode(),
        result=result,
        ledger=accounts.rows("SELECT * FROM ledger WHERE user_id=? ORDER BY id DESC LIMIT 30", uid))


@app.route("/time/checkout", methods=["POST"])
def checkout():
    return jsonify(ok=True, next=payments.checkout(g.user, form("price"), origin()))


@app.route("/stripe/webhook", methods=["POST"])
def stripe_webhook():
    payments.webhook(request.get_data(), request.headers.get("Stripe-Signature", ""))
    return jsonify(ok=True)


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

def stream_url(name):
    return f"/p/{name}/?path=p/{name}/websockify&autoconnect=true&resize=remote"


_stream_cache = {}


@app.route("/internal/stream-auth/<name>")
def stream_auth(name):
    """The gateway asks this before proxying anything under /p/<name>/.
    It answers with where the browser is and its VNC login, which the gateway
    adds to the upstream request. The gateway never exposes this route."""
    if request.headers.get("X-Toast-Gateway") != "1":
        return "", 404
    hit = _stream_cache.get(name)
    if not hit or time.monotonic() - hit[0] > 5:
        b = accounts.one("SELECT * FROM browsers WHERE id=? AND status='open' AND (ends IS NULL OR ends > ?)", name, time.time())
        if b:
            hit = (time.monotonic(), b["ip"], b["password"], b["user_id"])
        else:
            p = get_profile_by_name(name) if g.user["role"] == "owner" else None
            if not p or not p["running"] or not p["ip"]:
                return "", 403
            hit = (time.monotonic(), p["ip"], p["vnc_pw"], None)
        _stream_cache[name] = hit
    _, ip, password, belongs_to = hit
    # A throwaway browser is only for whoever started it, the owner included.
    if belongs_to != g.user["id"] if belongs_to is not None else g.user["role"] != "owner":
        return "", 403
    resp = Response(status=204)
    resp.headers["X-Toast-Upstream"] = f"{ip}:{vnc.KASM_INTERNAL_PORT}"
    resp.headers["X-Toast-Authorization"] = "Basic " + base64.b64encode(f"{vnc.KASM_USER}:{password}".encode()).decode()
    return resp


@app.route("/")
def home():
    if not g.user:
        return render_template("landing.html", packs=payments.packs(),
                               browsers=catalog(), open=accounts.signup_open())
    if next_step(g.user, g.login):
        return redirect("/verify")
    owner = g.user["role"] == "owner"
    return render_template(
        "home.html", browsers=catalog(), mine=open_browsers(g.user["id"]), now=time.time(), max_minutes=MAX_MINUTES,
        profiles=get_profiles() if owner else [], balance=max(accounts.balance(g.user["id"]), 0),
        timers={t["profile"]: t["ends"] for t in accounts.rows("SELECT * FROM timers")} if owner else {})


@app.route("/live/<name>")
def live(name):
    b = accounts.one("SELECT * FROM browsers WHERE id=? AND user_id=? AND status='open'", name, g.user["id"])
    if b:
        title, ends, kind = NAMES.get(b["browser"], b["browser"]), b["ends"], "browser"
    else:
        p = get_profile_by_name(name) if g.user["role"] == "owner" else None
        if not p or not p["running"]:
            return redirect("/")
        t = accounts.one("SELECT ends FROM timers WHERE profile=?", name)
        title, ends, kind = name.capitalize(), t["ends"] if t else None, "profile"
    others = [(x["id"], NAMES.get(x["browser"], x["browser"])) for x in open_browsers(g.user["id"])]
    if g.user["role"] == "owner":
        others = [(x["name"], x["name"].capitalize()) for x in get_profiles() if x["running"]] + others
    return render_template("live.html", name=name, title=title, kind=kind, others=others, url=stream_url(name),
                           left=None if ends is None else max(int(ends - time.time()), 0))


@app.route("/system")
def system():
    count = accounts.one("SELECT count(*) n, sum(role='customer') customers FROM users")
    return render_template(
        "system.html", profiles=get_profiles(), customers=count["customers"] or 0, max_browsers=MAX_BROWSERS,
        open_now=accounts.one("SELECT count(*) n FROM browsers WHERE status IN ('starting','open')")["n"],
        browsers=catalog(), mail=accounts.mail_ready(), sms=accounts.sms_ready(), stripe=payments.ready(),
        webhook=bool(payments.WEBHOOK_SECRET), test_mode=payments.test_mode(), packs=payments.packs(),
        paid=accounts.rows("SELECT * FROM payments WHERE status='paid' ORDER BY created DESC LIMIT 20"), money=payments.money)


# ---------------------------------------------------------------------------
# API for the owner and for handibot
# ---------------------------------------------------------------------------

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
        png_bytes = vnc.vnc_pool.execute(name, p["ip"], p["vnc_pw"], vnc._capture_png)
    except vnc.VNCError as e:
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
        vnc.vnc_pool.execute(name, p["ip"], p["vnc_pw"], lambda c: c.mouseMove(x, y))
    except vnc.VNCError as e:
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
        vnc.vnc_pool.execute(name, p["ip"], p["vnc_pw"], op)
    except vnc.VNCError as e:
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
        vnc.vnc_pool.execute(name, p["ip"], p["vnc_pw"], lambda c: vnc._type_text(c, text))
    except vnc.VNCError as e:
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
        vnc.vnc_pool.execute(name, p["ip"], p["vnc_pw"], lambda c: c.keyPress(key))
    except vnc.VNCError as e:
        return jsonify({"ok": False, "error": f"vnc error: {e}"}), 502
    return jsonify({"ok": True})


def end_all():
    """For ./toast.sh down. Everyone gets their unused time back."""
    for b in accounts.rows("SELECT id FROM browsers WHERE status IN ('starting','open')"):
        end_browser(b["id"])


if __name__ == "__main__":
    if sys.argv[1:] == ["end-all"]:
        sys.exit(end_all())
    from waitress import serve
    check_config()
    accounts.init(OWNER_EMAIL, PASSWORD_HASH)
    threading.Thread(target=housekeeper, daemon=True).start()
    host, _, port = os.environ.get("TOAST_LISTEN", "0.0.0.0:8080").partition(":")
    serve(app, host=host, port=int(port), threads=32)
