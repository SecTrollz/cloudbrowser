"""Accounts, logins and time balances, in one SQLite file.

Sign-up needs what every ByteSwamp door needs: a verified email, a verified
phone, a passkey and accepted rules.

    python accounts.py reset-passkeys someone@example.com
    python accounts.py backup > copy.db
"""

import contextlib
import hashlib
import hmac
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import sys
import threading
import time
from email.message import EmailMessage

import requests

import auth

# On Fargate a setting that isn't filled in yet arrives as "unset".
for _name in [k for k, v in os.environ.items() if v == "unset"]:
    del os.environ[_name]

DB_PATH = os.environ.get("TOAST_DB", "/data/cloudbrowser.db")
# WAL doesn't work on network storage, which is what Fargate has.
JOURNAL = "DELETE" if os.environ.get("TOAST_DB_JOURNAL") == "DELETE" else "WAL"
HOUR = 3600
DAY = 24 * HOUR
LOGIN_CHOICES = {HOUR: "1 hour", 8 * HOUR: "8 hours", DAY: "1 day"}
LOGIN_MAX = 7 * DAY
OWNER_LOGIN_MAX = 12 * HOUR
CODE_LIFE, CODE_TRIES, CODE_GAP = 600, 5, 60
SMS_PER_DAY = int(os.environ.get("TOAST_SMS_PER_DAY", "100"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY AUTOINCREMENT, email TEXT NOT NULL UNIQUE COLLATE NOCASE, password TEXT NOT NULL,
  role TEXT NOT NULL DEFAULT 'customer' CHECK (role IN ('owner','customer')),
  email_ok INTEGER NOT NULL DEFAULT 0, phone TEXT, phone_ok INTEGER NOT NULL DEFAULT 0, rules_at REAL,
  stay INTEGER NOT NULL DEFAULT 3600, minutes INTEGER NOT NULL DEFAULT 60, created REAL NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS one_phone ON users(phone) WHERE phone_ok = 1;
CREATE TABLE IF NOT EXISTS logins (
  key TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  created REAL NOT NULL, used REAL NOT NULL, proven INTEGER NOT NULL DEFAULT 0, device TEXT NOT NULL DEFAULT '',
  challenge BLOB, challenge_for TEXT, challenge_ends REAL);
CREATE TABLE IF NOT EXISTS codes (
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, kind TEXT NOT NULL,
  hash TEXT NOT NULL, ends REAL NOT NULL, tries INTEGER NOT NULL DEFAULT 0, sent REAL NOT NULL,
  PRIMARY KEY (user_id, kind));
CREATE TABLE IF NOT EXISTS sms_log (sent REAL NOT NULL);
CREATE TABLE IF NOT EXISTS failures (kind TEXT NOT NULL, who TEXT NOT NULL, at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS failures_who ON failures(kind, who, at);
CREATE TABLE IF NOT EXISTS passkeys (
  id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  public_key BLOB NOT NULL, counter INTEGER NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS ledger (
  id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  seconds INTEGER NOT NULL, reason TEXT NOT NULL, ref TEXT NOT NULL UNIQUE, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS payments (
  id TEXT PRIMARY KEY, user_id INTEGER REFERENCES users(id) ON DELETE SET NULL, price TEXT NOT NULL,
  seconds INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending', intent TEXT, amount INTEGER, currency TEXT,
  reversed INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS browsers (
  id TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, browser TEXT NOT NULL,
  status TEXT NOT NULL, started REAL NOT NULL, ends REAL, ip TEXT, password TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS timers (profile TEXT PRIMARY KEY, ends REAL NOT NULL);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
"""

_local = threading.local()


class Problem(Exception):
    """Something to tell the visitor, in words they can use."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def db():
    conn = getattr(_local, "conn", None)
    if conn is None or _local.path != DB_PATH:
        conn = sqlite3.connect(DB_PATH, isolation_level=None, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(f"PRAGMA journal_mode={JOURNAL}")
        _local.conn, _local.path = conn, DB_PATH
    return conn


@contextlib.contextmanager
def tx():
    """One writer at a time, all or nothing."""
    conn = db()
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def one(sql, *args):
    return db().execute(sql, args).fetchone()


def rows(sql, *args):
    return db().execute(sql, args).fetchall()


def run(sql, *args):
    return db().execute(sql, args).rowcount


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


class Throttle:
    """Blocks someone after `limit` failures inside `window` seconds. Kept in the
    database, so a restart doesn't let anyone back in early. Addresses and
    emails are stored hashed."""

    def __init__(self, kind, limit=5, window=900, clock=time.time):
        self._kind, self._limit, self._window, self._clock = kind, limit, window, clock

    def blocked(self, who):
        return one("SELECT count(*) n FROM failures WHERE kind=? AND who=? AND at>?",
                   self._kind, sha(str(who)), self._clock() - self._window)["n"] >= self._limit

    def fail(self, who):
        now = self._clock()
        with tx() as c:
            c.execute("DELETE FROM failures WHERE kind=? AND at<=?", (self._kind, now - self._window))
            c.execute("INSERT INTO failures VALUES (?,?,?)", (self._kind, sha(str(who)), now))

    def clear(self, who):
        run("DELETE FROM failures WHERE kind=? AND who=?", self._kind, sha(str(who)))


# ---- Setup ----

def init(owner_email, owner_hash):
    """Create the tables and the owner. A new password hash in .env replaces
    the owner's password and logs them out everywhere, which makes
    `toast.sh set-password` the way back in."""
    os.umask(0o077)
    db().executescript(SCHEMA)
    with tx() as c:
        owner = c.execute("SELECT * FROM users WHERE role='owner'").fetchone()
        seen = c.execute("SELECT v FROM meta WHERE k='owner_hash'").fetchone()
        if not owner:
            c.execute("DELETE FROM users WHERE email=? AND email_ok=0", (owner_email,))
            c.execute("INSERT INTO users (email,password,role,email_ok,created) VALUES (?,?,'owner',1,?)",
                      (owner_email, owner_hash, time.time()))
        else:
            c.execute("UPDATE users SET email=? WHERE id=?", (owner_email, owner["id"]))
            if not seen or seen["v"] != sha(owner_hash):
                c.execute("UPDATE users SET password=? WHERE id=?", (owner_hash, owner["id"]))
                c.execute("DELETE FROM logins WHERE user_id=?", (owner["id"],))
        c.execute("INSERT OR REPLACE INTO meta VALUES ('owner_hash',?)", (sha(owner_hash),))


# ---- Sending codes ----

def mail_ready():
    return all(os.environ.get(k) for k in ("TOAST_SMTP_HOST", "TOAST_SMTP_USER", "TOAST_SMTP_PASSWORD", "TOAST_MAIL_FROM"))


def sms_ready():
    return all(os.environ.get(k) for k in ("TWILIO_SID", "TWILIO_TOKEN", "TWILIO_FROM"))


def signup_open():
    return mail_ready() and sms_ready()


def deliver(channel, to, text):
    if channel == "email":
        if not mail_ready():
            raise Problem("Email isn't set up yet.", 503)
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = os.environ["TOAST_MAIL_FROM"], to, "Your ByteSwamp code"
        msg.set_content(text)
        try:
            with smtplib.SMTP_SSL(os.environ["TOAST_SMTP_HOST"], int(os.environ.get("TOAST_SMTP_PORT") or 465),
                                  timeout=15, context=ssl.create_default_context()) as s:
                s.login(os.environ["TOAST_SMTP_USER"], os.environ["TOAST_SMTP_PASSWORD"])
                s.send_message(msg)
        except (OSError, smtplib.SMTPException) as e:
            print(f"[mail] {type(e).__name__}", flush=True)
            raise Problem("The email could not be sent. Try again later.", 502)
        return
    if not sms_ready():
        raise Problem("Text messages aren't set up yet.", 503)
    sid = os.environ["TWILIO_SID"]
    try:
        r = requests.post(f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
                          auth=(sid, os.environ["TWILIO_TOKEN"]), timeout=15,
                          data={"To": to, "From": os.environ["TWILIO_FROM"], "Body": text})
    except requests.RequestException:
        r = None
    if r is None or not r.ok:
        print(f"[sms] failed {r.status_code if r is not None else 'no answer'}", flush=True)
        raise Problem("The text could not be sent. Check the number.", 502)


def code_hash(user, kind, code):
    # Tied to the address it went to: a code sent to one phone can't verify another.
    return sha(f"{user['id']}:{kind}:{user['phone'] if kind == 'phone' else user['email']}:{code}")


def send_code(user, kind):
    """kind: email, phone or reset."""
    now, code = time.time(), f"{secrets.randbelow(10**6):06d}"
    channel = "phone" if kind == "phone" else "email"
    with tx() as c:
        last = c.execute("SELECT sent FROM codes WHERE user_id=? AND kind=?", (user["id"], kind)).fetchone()
        if last and now - last["sent"] < CODE_GAP:
            raise Problem("Wait a minute before asking for another code.", 429)
        if channel == "phone":
            # Texts cost money, so a flood of fake sign-ups can't run up a bill.
            c.execute("DELETE FROM sms_log WHERE sent < ?", (now - DAY,))
            if c.execute("SELECT count(*) n FROM sms_log").fetchone()["n"] >= SMS_PER_DAY:
                raise Problem("No more texts can be sent today. Try again tomorrow.", 503)
            c.execute("INSERT INTO sms_log VALUES (?)", (now,))
        c.execute("INSERT OR REPLACE INTO codes VALUES (?,?,?,?,0,?)",
                  (user["id"], kind, code_hash(user, kind, code), now + CODE_LIFE, now))
    deliver(channel, user["phone"] if channel == "phone" else user["email"],
            f"Your ByteSwamp code is {code}. It expires in 10 minutes.")


def check_code(user, kind, code):
    user_id = user["id"]
    with tx() as c:
        row = c.execute("SELECT * FROM codes WHERE user_id=? AND kind=?", (user_id, kind)).fetchone()
        ok = bool(row and row["ends"] > time.time() and row["tries"] < CODE_TRIES)
        if ok:
            c.execute("UPDATE codes SET tries=tries+1 WHERE user_id=? AND kind=?", (user_id, kind))
            ok = hmac.compare_digest(code_hash(user, kind, code.strip()), row["hash"])
        if ok:
            c.execute("DELETE FROM codes WHERE user_id=? AND kind=?", (user_id, kind))
    if not ok:
        raise Problem("That code is wrong or expired. Try again, or send a new one.")


# ---- Accounts ----

def check_new_password(password):
    if len(password) < 12:
        raise Problem("Use a password of at least 12 characters.")
    if len(password) > 1024:
        raise Problem("That password is too long.")


def sign_up(email, password, rules):
    email = email.strip()
    if not signup_open():
        raise Problem("Sign-up isn't open yet.", 503)
    if len(email) > 254 or not re.fullmatch(r"[^@\s,;<>\"]+@[^@\s,;<>\"]+\.[^@\s,;<>\"]+", email):
        raise Problem("Enter a valid email address.")
    check_new_password(password)
    if not rules:
        raise Problem("You must accept the rules.")
    hashed = auth.hash_password(password)
    with tx() as c:
        # Nobody can hold an address they never proved is theirs.
        c.execute("DELETE FROM users WHERE email=? AND email_ok=0", (email,))
        if c.execute("SELECT 1 FROM users WHERE email=?", (email,)).fetchone():
            raise Problem("That email can't be used. Log in, or reset your password.", 409)
        return c.execute("INSERT INTO users (email,password,rules_at,created) VALUES (?,?,?,?)",
                         (email, hashed, time.time(), time.time())).lastrowid


_DUMMY = auth.hash_password("nobody")


def check_password(email, password):
    user = one("SELECT * FROM users WHERE email=?", email.strip()[:254])
    ok = auth.verify_password(password[:1024], user["password"] if user else _DUMMY)
    return user if user and ok else None


def set_password(user_id, password, keep=None):
    check_new_password(password)
    hashed = auth.hash_password(password)
    with tx() as c:
        c.execute("UPDATE users SET password=? WHERE id=?", (hashed, user_id))
        c.execute("DELETE FROM logins WHERE user_id=? AND key IS NOT ?", (user_id, keep))


def set_phone(user, phone):
    phone = re.sub(r"[\s().-]", "", phone)
    if not re.fullmatch(r"\+[1-9]\d{7,14}", phone):
        raise Problem("Enter the phone with country code, like +12025550100.")
    if not user["email_ok"]:
        raise Problem("Verify your email first.", 403)
    if user["phone_ok"]:
        raise Problem("Your phone is already verified.", 409)
    if one("SELECT 1 FROM users WHERE phone=? AND phone_ok=1", phone):
        raise Problem("That phone can't be used.", 409)
    run("UPDATE users SET phone=? WHERE id=?", phone, user["id"])


def has_passkey(user_id):
    return bool(one("SELECT 1 FROM passkeys WHERE user_id=?", user_id))


def email_has_passkey(email):
    return bool(one("SELECT 1 FROM passkeys p JOIN users u ON u.id=p.user_id WHERE u.email=?", email))


def next_step(user, login, public=True):
    """What's left before this login may use the site, or None. The owner needs a
    passkey too, except on the server itself (localhost), so they can set up."""
    if user["role"] != "owner":
        if not user["email_ok"]:
            return "email"
        if not user["phone_ok"]:
            return "phone"
    if not has_passkey(user["id"]) and (public or user["role"] != "owner"):
        return "add-passkey"
    if has_passkey(user["id"]) and not login["proven"]:
        return "use-passkey"
    return None


# ---- Logins ----

def start_login(user_id, device):
    token, now = secrets.token_urlsafe(32), time.time()
    run("INSERT INTO logins (key,user_id,created,used,device) VALUES (?,?,?,?,?)",
        sha(token), user_id, now, now, device[:120])
    return token


def find_login(token):
    """(user, login) for a live login, else (None, None)."""
    if not token:
        return None, None
    login, now = one("SELECT * FROM logins WHERE key=?", sha(token)), time.time()
    if not login:
        return None, None
    user = one("SELECT * FROM users WHERE id=?", login["user_id"])
    longest = OWNER_LOGIN_MAX if user["role"] == "owner" else LOGIN_MAX
    if now - login["used"] >= min(user["stay"], DAY) or now - login["created"] >= longest:
        run("DELETE FROM logins WHERE key=?", login["key"])
        return None, None
    if now - login["used"] > 30:
        run("UPDATE logins SET used=? WHERE key=?", now, login["key"])
    return user, login


def set_challenge(key, challenge, purpose):
    run("UPDATE logins SET challenge=?, challenge_for=?, challenge_ends=? WHERE key=?",
        challenge, purpose, time.time() + 300, key)


def take_challenge(key, purpose):
    """Each challenge works once, for the thing it was made for."""
    with tx() as c:
        row = c.execute("SELECT * FROM logins WHERE key=?", (key,)).fetchone()
        c.execute("UPDATE logins SET challenge=NULL WHERE key=?", (key,))
    if not row or not row["challenge"] or row["challenge_for"] != purpose or row["challenge_ends"] < time.time():
        raise Problem("That took too long. Start again.")
    return row["challenge"]


# ---- Time balance ----

def balance(user_id, conn=None):
    return (conn or db()).execute("SELECT coalesce(sum(seconds),0) s FROM ledger WHERE user_id=?", (user_id,)).fetchone()["s"]


def post(conn, user_id, seconds, reason, ref):
    """Add a ledger line. False if this ref was already counted.

    Free time for watching ads goes here too, once there's an ad provider:
    post(conn, user_id, minutes * 60, "ad", "ad:" + ticket)"""
    return conn.execute("INSERT OR IGNORE INTO ledger (user_id,seconds,reason,ref,created) VALUES (?,?,?,?,?)",
                        (user_id, int(seconds), reason, ref, time.time())).rowcount == 1


def spend(conn, user, seconds, ref):
    if user["role"] == "owner":
        return
    if balance(user["id"], conn) < seconds:
        raise Problem("You don't have enough time left. Add more first.", 402)
    post(conn, user["id"], -seconds, "browser", ref)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "reset-passkeys":
        who = one("SELECT id FROM users WHERE email=?", sys.argv[2])
        if not who:
            sys.exit("No account with that email.")
        run("DELETE FROM logins WHERE user_id=?", who["id"])
        print("Passkeys removed:", run("DELETE FROM passkeys WHERE user_id=?", who["id"]))
    elif sys.argv[1:] == ["backup"]:
        with contextlib.closing(sqlite3.connect(":memory:")) as copy:
            db().backup(copy)
            sys.stdout.buffer.write(copy.serialize())
    else:
        sys.exit(__doc__)
