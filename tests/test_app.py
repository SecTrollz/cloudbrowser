"""Accounts, time, payments and who-can-see-what, against the real app with a
fake launcher and fake Stripe. Needs no Docker and no network."""

import hashlib
import hmac
import json
import os
import re
import sys
import time
from types import SimpleNamespace as NS

import docker
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ["TOAST_SECRET"] = "s" * 40
os.environ["TOAST_DB"] = "/nonexistent/never-used.db"
os.environ.pop("TOAST_TRUSTED_GATEWAY", None)

docker.from_env = lambda **kw: None  # app.py connects when it loads; nothing here uses it

import accounts  # noqa: E402
import app as site  # noqa: E402
import auth  # noqa: E402
import payments  # noqa: E402

OWNER, OWNER_PW = "owner@example.com", "owner password 123"
PW = "customer password 1"
OWNER_HASH = auth.hash_password(OWNER_PW)
H = {"X-Toast": "1"}


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "DB_PATH", str(tmp_path / "t.db"))
    accounts.init(OWNER, OWNER_HASH)
    w = NS(sent=[], containers={}, broken=False)
    monkeypatch.setattr(accounts, "signup_open", lambda: True)
    monkeypatch.setattr(accounts, "mail_ready", lambda: True)
    monkeypatch.setattr(accounts, "deliver", lambda ch, to, text: w.sent.append((ch, to, re.search(r"\d{6}", text)[0])))

    def launcher(method, path, **kw):
        if path == "/browsers":
            return ["chrome", "firefox"]
        if w.broken:
            return None
        if method == "POST":
            w.containers[kw["json"]["id"]] = "running"
            return {"ip": "10.213.0.3"}
        if method == "DELETE":
            w.containers.pop(path.rsplit("/", 1)[1], None)
            return {"ok": True}
        return dict(w.containers)
    monkeypatch.setattr(site, "launcher", launcher)
    monkeypatch.setattr(site, "get_profiles", lambda: [{
        "name": "banking", "browser": "firefox", "port": "6905", "container": "toast_banking", "ip": "172.20.0.14",
        "deployed": True, "running": True, "status": "running", "lang": "en", "tz": "UTC", "vnc_pw": "hunter2",
        "watched": []}])
    site._stream_cache.clear()
    site._catalog["at"] = -1000.0
    return w


def client():
    return site.app.test_client()


def post(c, url, **data):
    return c.post(url, data=data, headers=H)


def customer(email="a@example.com", phone="+12025550100", seconds=0):
    """A finished account that's logged in. (Real passkeys are covered in test_stack.py.)"""
    c = client()
    assert post(c, "/signup", email=email, password=PW, rules="yes").status_code == 200
    uid = accounts.one("SELECT id FROM users WHERE email=?", email)["id"]
    accounts.run("UPDATE users SET email_ok=1, phone=?, phone_ok=1 WHERE id=?", phone, uid)
    accounts.run("INSERT INTO passkeys VALUES (?,?,?,0,?)", "key" + email, uid, b"x", time.time())
    accounts.run("UPDATE logins SET proven=1 WHERE user_id=?", uid)
    if seconds:
        with accounts.tx() as t:
            accounts.post(t, uid, seconds, "purchase", "test" + email)
    return c, uid


def owner():
    c = client()
    assert post(c, "/login", email=OWNER, password=OWNER_PW).json["next"] == "/"
    return c


# ---- sign-up ----

def test_signup_needs_every_step(world):
    c = client()
    assert post(c, "/signup", email="a@example.com", password=PW).status_code == 400  # rules
    assert post(c, "/signup", email="a@example.com", password="short", rules="yes").status_code == 400
    assert post(c, "/signup", email="a@example.com", password=PW, rules="yes").json["next"] == "/verify"
    assert c.get("/time").headers["Location"] == "/verify"
    assert post(c, "/verify/phone", phone="+12025550100").status_code == 403  # email first
    post(c, "/verify/send")
    assert post(c, "/verify/send").status_code == 429
    assert post(c, "/verify/code", code="nope").status_code == 400
    assert post(c, "/verify/code", code=world.sent[-1][2]).status_code == 200
    assert post(c, "/verify/phone", phone="+1 (202) 555-0100").status_code == 200
    assert world.sent[-1][:2] == ("phone", "+12025550100")
    assert post(c, "/passkey/options").status_code == 403
    assert post(c, "/verify/code", code=world.sent[-1][2]).status_code == 200
    assert post(c, "/api/browsers", browser="chrome", minutes=30).status_code == 403  # still no passkey
    r = post(c, "/passkey/options").json
    assert r["create"] and r["options"]["authenticatorSelection"]["userVerification"] == "required"
    assert c.post("/passkey/finish", json={"id": "x"}, headers=H).status_code == 400


def test_a_code_for_one_phone_cannot_verify_another(world):
    c = client()
    post(c, "/signup", email="a@example.com", password=PW, rules="yes")
    accounts.run("UPDATE users SET email_ok=1 WHERE email='a@example.com'")
    post(c, "/verify/phone", phone="+12025550100")
    code = world.sent[-1][2]
    post(c, "/verify/phone", phone="+12025550199")  # refused for a minute, but the number is saved
    assert post(c, "/verify/code", code=code).status_code == 400


def test_code_guessing_stops(world):
    c = client()
    post(c, "/signup", email="a@example.com", password=PW, rules="yes")
    post(c, "/verify/send")
    for _ in range(5):
        post(c, "/verify/code", code="wrong")
    assert post(c, "/verify/code", code=world.sent[-1][2]).status_code == 400


def test_nobody_can_squat_an_email_or_share_a_phone(world):
    post(client(), "/signup", email="a@example.com", password="attacker password", rules="yes")
    customer()  # the real person can still sign up
    assert post(client(), "/signup", email="A@example.com", password=PW, rules="yes").status_code == 409
    c2, _ = customer("b@example.com", "+12025550111")
    accounts.run("UPDATE users SET phone_ok=0 WHERE email='b@example.com'")
    assert post(c2, "/verify/phone", phone="+12025550100").status_code == 409


def test_texts_have_a_daily_cap(world, monkeypatch):
    monkeypatch.setattr(accounts, "SMS_PER_DAY", 0)
    c = client()
    post(c, "/signup", email="a@example.com", password=PW, rules="yes")
    accounts.run("UPDATE users SET email_ok=1 WHERE email='a@example.com'")
    assert post(c, "/verify/phone", phone="+12025550100").status_code == 503 and not world.sent


# ---- logins ----

def test_password_alone_is_not_enough_once_there_is_a_passkey(world):
    customer(seconds=9000)
    c = client()
    assert post(c, "/login", email="a@example.com", password=PW).json["next"] == "/verify"
    for path in ("/time", "/account", "/account/export", "/live/banking"):
        assert c.get(path).headers["Location"] == "/verify"
    assert post(c, "/api/browsers", browser="chrome", minutes=30).status_code == 403
    assert post(c, "/account/password", password=PW, new_password="another password 1").status_code == 403


def test_login_length_is_the_users_choice(world, monkeypatch):
    c, uid = customer()
    assert post(c, "/account/settings", stay=12345, minutes=60).status_code == 400
    assert post(c, "/account/settings", stay=3600, minutes=60).status_code == 200
    now = time.time()
    monkeypatch.setattr(accounts.time, "time", lambda: now + 3500)
    assert c.get("/account").status_code == 200
    monkeypatch.setattr(accounts.time, "time", lambda: now + 3500 + 3601)
    assert c.get("/account").headers["Location"] == "/login"


def test_reset_logs_out_everywhere_and_keeps_the_passkey(world, monkeypatch):
    monkeypatch.setattr(site.threading, "Thread", lambda target, args, daemon: NS(start=lambda: target(*args)))
    c, uid = customer()
    assert post(client(), "/reset", email="nobody@example.com").json == post(client(), "/reset", email="a@example.com").json
    new = "brand new password"
    assert post(client(), "/reset", email="a@example.com", code="000000x", password=new).status_code == 400
    assert post(client(), "/reset", email="a@example.com", code=world.sent[-1][2], password=new).status_code == 200
    assert c.get("/account").headers["Location"] == "/login"
    assert post(client(), "/login", email="a@example.com", password=new).json["next"] == "/verify"


def test_wrong_passwords_lock_out(world):
    codes = [post(client(), "/login", email=OWNER, password="wrong").status_code for _ in range(6)]
    assert codes == [401] * 5 + [429]


def test_other_sites_cannot_act(world):
    c = owner()
    for url in ("/api/browsers", "/account/password", "/api/container/toast_banking/stop", "/logout"):
        assert c.post(url).status_code == 403


def test_sensitive_changes_ask_for_the_password(world):
    c, _ = customer()
    for url in ("/account/password", "/account/delete", "/account/passkey/remove", "/passkey/options"):
        assert post(c, url, password="wrong", new_password="another password 1").status_code == 403, url
    assert post(c, "/account/passkey/remove", password=PW, id="keya@example.com").status_code == 409  # the last one


def test_env_password_change_wins_once(world):
    c = owner()
    post(c, "/account/password", password=OWNER_PW, new_password="changed on the site")
    accounts.init(OWNER, OWNER_HASH)  # a restart must not undo it
    assert accounts.check_password(OWNER, "changed on the site")
    accounts.init(OWNER, auth.hash_password("changed in the env"))
    assert accounts.check_password(OWNER, "changed in the env") and c.get("/account").status_code == 302


# ---- who can see what ----

def test_every_route_is_private_unless_listed(world):
    public = {"/", "/login", "/signup", "/reset", "/rules", "/healthz"}
    for rule in site.app.url_map.iter_rules():
        if rule.endpoint == "static" or "GET" not in rule.methods:
            continue
        path = re.sub(r"<[^>]+>", "x", rule.rule)
        status = client().get(path).status_code
        assert status == 200 if path in public else status in (302, 401), path


def test_customers_cannot_reach_the_owners_things(world):
    c, _ = customer(seconds=9000)
    for path in ("/system", "/api/profiles", "/api/control/banking/screenshot"):
        assert c.get(path).status_code == 404, path
    assert c.get("/live/banking").headers["Location"] == "/"
    for path in ("/api/container/toast_banking/stop", "/api/timer/banking", "/api/control/banking/click"):
        assert post(c, path).status_code == 404, path
    assert "banking" not in c.get("/").text.lower()
    assert c.get("/internal/stream-auth/banking", headers={"X-Toast-Gateway": "1"}).status_code == 403
    assert owner().get("/internal/stream-auth/banking", headers={"X-Toast-Gateway": "1"}).status_code == 204
    # ...and not from the cache the owner just filled, either.
    assert c.get("/internal/stream-auth/banking", headers={"X-Toast-Gateway": "1"}).status_code == 403


def test_a_browser_is_only_for_whoever_started_it(world):
    a, _ = customer(seconds=9000)
    b, _ = customer("b@example.com", "+12025550111", seconds=9000)
    sid = post(a, "/api/browsers", browser="chrome", minutes=30).json["next"].split("/")[-1]
    gate = {"X-Toast-Gateway": "1"}
    ok = a.get(f"/internal/stream-auth/{sid}", headers=gate)
    assert ok.status_code == 204 and ok.headers["X-Toast-Upstream"] == "10.213.0.3:6901"
    for other in (b, owner()):
        assert other.get(f"/internal/stream-auth/{sid}", headers=gate).status_code == 403
        assert other.get(f"/live/{sid}").status_code == 302
        assert post(other, f"/api/browsers/{sid}/end").status_code == 404
        assert post(other, f"/api/browsers/{sid}/time", minutes=5).status_code == 404


def test_api_token_only_opens_the_api(world):
    h = {"Authorization": "Bearer " + "s" * 40}
    r = client().get("/api/profiles", headers=h)
    assert r.status_code == 200 and "hunter2" not in r.text and "172.20" not in r.text
    assert client().get("/account", headers=h).status_code == 302


# ---- time ----

def test_time_is_spent_added_and_given_back(world, monkeypatch):
    c, uid = customer(seconds=3600)
    assert post(c, "/api/browsers", browser="chrome", minutes=61).status_code == 402
    assert post(c, "/api/browsers", browser="chrome", minutes=5).status_code == 400
    assert post(c, "/api/browsers", browser="netscape", minutes=30).status_code == 400
    sid = post(c, "/api/browsers", browser="chrome", minutes=30).json["next"].split("/")[-1]
    assert accounts.balance(uid) == 1800
    assert post(c, "/api/browsers", browser="chrome", minutes=10).status_code == 409  # one each
    assert post(c, f"/api/browsers/{sid}/time", minutes=20).json["left"] in range(2990, 3001)
    assert accounts.balance(uid) == 600
    assert post(c, f"/api/browsers/{sid}/time", minutes=20).status_code == 402
    now = time.time()
    monkeypatch.setattr(site.time, "time", lambda: now + 600)
    assert post(c, f"/api/browsers/{sid}/end").status_code == 200
    assert accounts.balance(uid) in range(2990, 3005)  # used 10 of 60 minutes
    assert post(c, f"/api/browsers/{sid}/end").status_code == 404 and not world.containers
    assert accounts.balance(uid) in range(2990, 3005)


def test_failed_start_costs_nothing(world):
    c, uid = customer(seconds=3600)
    world.broken = True
    assert post(c, "/api/browsers", browser="chrome", minutes=30).status_code == 502
    assert accounts.balance(uid) == 3600 and not site.open_browsers(uid)


def test_housekeeping_ends_what_is_over_or_lost(world, monkeypatch):
    c, uid = customer(seconds=7200)
    post(c, "/api/browsers", browser="chrome", minutes=30)
    world.containers["sffffffffffffffff"] = "running"  # nobody's
    now = time.time()
    monkeypatch.setattr(site.time, "time", lambda: now + 1801)
    site.housekeeping()
    assert not world.containers and not site.open_browsers(uid) and accounts.balance(uid) == 5400
    monkeypatch.undo()


def test_owner_has_no_limit(world):
    c = owner()
    assert post(c, "/api/browsers", browser="chrome", minutes=0).status_code == 200
    site.housekeeping()
    assert len(world.containers) == 1
    assert post(c, "/api/timer/banking", minutes=30).json["left"] in range(1798, 1801)
    assert post(c, "/api/timer/banking", add=30).json["left"] in range(3598, 3601)
    assert post(c, "/api/timer/banking", minutes=0).json["left"] is None


def test_customers_cannot_ask_for_no_limit(world):
    c, _ = customer(seconds=9000)
    assert post(c, "/api/browsers", browser="chrome", minutes=0).status_code == 400
    assert post(c, "/api/browsers", browser="chrome", minutes=-30).status_code == 400


def test_deleting_an_account_removes_it(world):
    c, uid = customer(seconds=9000)
    post(c, "/api/browsers", browser="chrome", minutes=30)
    assert json.loads(c.get("/account/export").text)["account"]["email"] == "a@example.com"
    assert post(c, "/account/delete", password=PW).status_code == 200
    assert not world.containers
    for table in ("users WHERE id", "passkeys WHERE user_id", "ledger WHERE user_id", "logins WHERE user_id"):
        assert not accounts.one(f"SELECT 1 FROM {table}=?", uid), table
    assert post(owner(), "/account/delete", password=OWNER_PW).status_code == 409


def test_owner_needs_a_passkey_at_the_public_address(world):
    c = client()
    public = {"base_url": "https://browser.example.com"}
    r = c.post("/login", data={"email": OWNER, "password": OWNER_PW}, headers=H, **public)
    assert r.json["next"] == "/verify"
    assert c.get("/system", **public).headers["Location"] == "/verify"
    assert c.get("/internal/stream-auth/banking", headers={"X-Toast-Gateway": "1"}, **public).status_code == 403


def test_strangers_cannot_lock_out_an_account_with_a_passkey(world):
    customer()
    for _ in range(30):
        site.email_throttle.fail("a@example.com")
        site.email_throttle.fail(OWNER)
    assert post(client(), "/login", email="a@example.com", password=PW).status_code == 200
    assert post(client(), "/login", email=OWNER, password=OWNER_PW).status_code == 429  # no passkey yet


def test_throttle_blocks_then_recovers_and_is_per_client(world):
    now = [1000.0]
    t = accounts.Throttle("test", limit=3, window=60, clock=lambda: now[0])
    for _ in range(3):
        assert not t.blocked("a")
        t.fail("a")
    assert t.blocked("a") and not t.blocked("b")
    now[0] += 60
    assert not t.blocked("a")


def test_a_restart_does_not_lift_a_lockout(world):
    for _ in range(5):
        assert post(client(), "/login", email=OWNER, password="wrong password 1").status_code == 401
    accounts.db().close()
    del accounts._local.conn
    accounts.init(OWNER, OWNER_HASH)  # what a restart does
    assert post(client(), "/login", email=OWNER, password=OWNER_PW).status_code == 429
    assert accounts.Throttle("login address").blocked("127.0.0.1")  # a new process sees it too
    accounts.run("UPDATE failures SET at=at-901")
    assert post(client(), "/login", email=OWNER, password=OWNER_PW).status_code == 200


def test_address_and_account_are_locked_apart(world):
    for n in range(30):
        c = client()
        r = c.post("/login", data={"email": OWNER, "password": "wrong password 1"}, headers=H,
                   environ_base={"REMOTE_ADDR": f"10.0.0.{n}"})
        assert r.status_code == 401
    assert post(client(), "/login", email=OWNER, password=OWNER_PW).status_code == 429  # the account, from a new address
    assert not site.login_throttle.blocked("127.0.0.1")
    assert OWNER not in str([tuple(r) for r in accounts.rows("SELECT * FROM failures")])


def test_lockouts_do_not_stop_stripe(shop):
    for t in (site.login_throttle, site.signup_throttle, site.password_throttle):
        for _ in range(10):
            t.fail("127.0.0.1")
    assert hook("charge.refunded", {"id": "ch_9", "object": "charge", "payment_intent": "pi_none",
                                    "amount": 1, "amount_refunded": 1}).status_code == 200
    assert hook("charge.refunded", {"object": "charge"}, secret="guess").status_code == 400


def test_logins_end(world):
    c, uid = customer()
    assert c.get("/account").status_code == 200
    accounts.run("UPDATE logins SET used=used-3700 WHERE user_id=?", uid)  # an hour away, by default
    assert c.get("/account").status_code == 302
    o = owner()
    accounts.run("UPDATE logins SET created=created-?", 12 * 3600 + 1)
    assert o.get("/account").status_code == 302


# ---- payments ----

@pytest.fixture
def shop(world, monkeypatch):
    s = NS(paid=False, made=[])
    monkeypatch.setattr(payments, "KEY", "rk_live_x")
    monkeypatch.setattr(payments, "HOURS", {"price_1": 10.0})
    monkeypatch.setattr(payments, "WEBHOOK_SECRET", "whsec_x")
    monkeypatch.setitem(payments._cache, "at", 0.0)

    def create(params):
        s.made.append(params)
        return NS(id="cs_test_1", url="https://checkout.stripe.com/c/x")
    fake = NS(v1=NS(
        prices=NS(retrieve=lambda i: NS(active=True, type="one_time", unit_amount=500, currency="usd")),
        checkout=NS(sessions=NS(create=create, retrieve=lambda i: NS(
            payment_status="paid" if s.paid else "unpaid", status="complete" if s.paid else "open",
            payment_intent="pi_1", amount_total=500, currency="usd")))))
    monkeypatch.setattr(payments, "_client", lambda: fake)
    return s


def hook(event_type, obj, secret="whsec_x", live=True):
    body = json.dumps({"id": "evt_1", "object": "event", "type": event_type, "livemode": live, "data": {"object": obj}})
    t = int(time.time())
    sig = hmac.new(secret.encode(), f"{t}.{body}".encode(), hashlib.sha256).hexdigest()
    return client().post("/stripe/webhook", data=body, headers={"Stripe-Signature": f"t={t},v1={sig}"})


def test_only_the_release_accounts_restricted_key_is_accepted(shop, monkeypatch):
    for key, fine in (("", True), ("rk_live_x", True), ("sk_live_x", False), ("sk_test_x", False), ("rk_test_x", False)):
        monkeypatch.setattr(payments, "KEY", key)
        assert (payments.key_problem() is None) == fine, key
    monkeypatch.setattr(payments, "KEY", "rk_live_x")
    assert hook("checkout.session.completed", {"id": "cs_test_1", "object": "checkout.session"}, live=False).status_code == 400


def test_this_server_cannot_change_the_stripe_account():
    """It opens checkouts and reads. Nothing else is ever asked of Stripe."""
    with open(payments.__file__) as f:
        calls = set(re.findall(r"_client\(\)\.v1\.([a-z_.]+)\(", f.read()))
    assert calls == {"prices.retrieve", "checkout.sessions.create", "checkout.sessions.retrieve"}


def test_paying_adds_time_exactly_once(shop):
    c, uid = customer()
    assert "$5.00" in c.get("/time").text
    assert post(c, "/time/checkout", price="price_other").status_code == 404
    assert post(c, "/time/checkout", price="price_1").json["next"].startswith("https://checkout.stripe.com/")
    assert shop.made[0]["line_items"] == [{"price": "price_1", "quantity": 1}]
    assert shop.made[0]["payment_intent_data"] == {"statement_descriptor_suffix": "BYTESWAMP"}
    c.get("/time?paid=cs_test_1")
    assert hook("checkout.session.completed", {"id": "cs_test_1", "object": "checkout.session"}).status_code == 200
    assert accounts.balance(uid) == 0  # Stripe says unpaid, whatever the visitor or the event claims
    shop.paid = True
    assert "Payment received" in c.get("/time?paid=cs_test_1").text
    hook("checkout.session.completed", {"id": "cs_test_1", "object": "checkout.session"})
    payments.settle_pending()
    assert accounts.balance(uid) == 36000


def test_closed_tab_still_gets_its_time(shop):
    c, uid = customer()
    post(c, "/time/checkout", price="price_1")
    shop.paid = True
    payments.settle_pending()
    assert accounts.balance(uid) == 36000


def test_refunds_take_time_back_once(shop):
    c, uid = customer()
    post(c, "/time/checkout", price="price_1")
    shop.paid = True
    charge = {"id": "ch_1", "object": "charge", "payment_intent": "pi_1", "amount": 500, "amount_refunded": 250}
    for _ in range(2):
        assert hook("charge.refunded", charge).status_code == 200
    assert accounts.balance(uid) == 18000
    hook("charge.dispute.created", {"id": "dp_1", "object": "dispute", "payment_intent": "pi_1"})
    assert accounts.balance(uid) == 0


def test_forged_webhooks_are_refused(shop):
    assert hook("charge.refunded", {"object": "charge"}, secret="guess").status_code == 400
    assert client().post("/stripe/webhook", data="{}").status_code == 400


def test_earning_time_from_ads_is_only_a_placeholder(world):
    c, _ = customer()
    for text in (client().get("/").text, c.get("/time").text):
        assert "Watch ads to earn time. Not available yet." in text and "<iframe" not in text


def test_pages_render_without_emoji(shop):
    c, o = customer(seconds=90000)[0], owner()
    post(c, "/api/browsers", browser="chrome", minutes=30)
    pages = [client().get(p) for p in ("/", "/login", "/signup", "/reset", "/rules")]
    pages += [c.get(p) for p in ("/", "/time", "/account")] + [o.get(p) for p in ("/", "/time", "/account", "/system", "/live/banking")]
    for r in pages:
        assert r.status_code == 200 and "hunter2" not in r.text
        assert not re.search("[\u2190-\u2bff\U0001f000-\U0001faff\ufe0f]", r.text)
        assert not re.search(r"<script>|\son\w+=|style=", r.text)  # the CSP would block these
