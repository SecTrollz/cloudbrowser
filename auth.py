"""Owner login for the dashboard: password hashing, sessions, throttling.

One owner, one password. Sessions live in memory, so logging out or
restarting the dashboard ends them for real.

    python auth.py    # prompts for a password, prints the .env line
"""

import base64
import hashlib
import hmac
import os
import secrets
import threading
import time

_N, _R, _P = 2**14, 8, 1


def hash_password(password):
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P)
    # No "$" in this format: docker compose would try to expand it in .env.
    return f"scrypt:{base64.urlsafe_b64encode(salt).decode()}:{base64.urlsafe_b64encode(digest).decode()}"


def _parse(stored):
    scheme, salt, digest = stored.split(":")
    salt, digest = base64.urlsafe_b64decode(salt), base64.urlsafe_b64decode(digest)
    if scheme != "scrypt" or len(salt) != 16 or len(digest) != 64:
        raise ValueError("not a scrypt hash")
    return salt, digest


def valid_hash(stored):
    try:
        _parse(stored)
        return True
    except ValueError:
        return False


def verify_password(password, stored):
    try:
        salt, digest = _parse(stored)
    except ValueError:
        return False
    return hmac.compare_digest(
        hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P), digest)


class Throttle:
    """Blocks a client after `limit` failures inside `window` seconds."""

    def __init__(self, limit=5, window=900, clock=time.monotonic):
        self._limit, self._window, self._clock = limit, window, clock
        self._failures, self._lock = {}, threading.Lock()

    def _recent(self, client):
        now = self._clock()
        return [t for t in self._failures.get(client, []) if now - t < self._window]

    def blocked(self, client):
        with self._lock:
            return len(self._recent(client)) >= self._limit

    def fail(self, client):
        with self._lock:
            if len(self._failures) > 10000:
                self._failures = {c: r for c in self._failures if (r := self._recent(c))}
            self._failures[client] = self._recent(client) + [self._clock()]

    def clear(self, client):
        with self._lock:
            self._failures.pop(client, None)


class Sessions:
    """Random tokens, stored hashed, with idle and absolute expiry."""

    def __init__(self, idle=3600, absolute=12 * 3600, clock=time.monotonic):
        self._idle, self._absolute, self._clock = idle, absolute, clock
        self._live, self._lock = {}, threading.Lock()

    @staticmethod
    def _key(token):
        return hashlib.sha256(token.encode()).digest()

    def create(self):
        token, now = secrets.token_urlsafe(32), self._clock()
        with self._lock:
            self._live = {k: v for k, v in self._live.items() if not self._expired(v, now)}
            self._live[self._key(token)] = [now, now]
        return token

    def _expired(self, entry, now):
        created, used = entry
        return now - used >= self._idle or now - created >= self._absolute

    def valid(self, token):
        if not token:
            return False
        with self._lock:
            entry, now = self._live.get(self._key(token)), self._clock()
            if entry is None or self._expired(entry, now):
                return False
            entry[1] = now
            return True

    def end(self, token):
        with self._lock:
            self._live.pop(self._key(token or ""), None)


if __name__ == "__main__":
    import getpass
    import sys

    first = getpass.getpass("New dashboard password (12+ characters): ")
    if len(first) < 12:
        sys.exit("Use at least 12 characters.")
    if first != getpass.getpass("Same password again: "):
        sys.exit("Those didn't match.")
    print("TOAST_PASSWORD_HASH=" + hash_password(first))
