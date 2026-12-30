"""Password hashing and throttling. Accounts and logins are in accounts.py.

    python auth.py    # prompts for a password, prints the .env line
"""

import base64
import hashlib
import hmac
import os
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


if __name__ == "__main__":
    import getpass
    import sys

    first = getpass.getpass("New owner password (12+ characters): ")
    if len(first) < 12:
        sys.exit("Use at least 12 characters.")
    if first != getpass.getpass("Same password again: "):
        sys.exit("Those didn't match.")
    print("TOAST_PASSWORD_HASH=" + hash_password(first))
