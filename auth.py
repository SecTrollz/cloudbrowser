"""Password hashing. Accounts, logins and lockouts are in accounts.py.

    python auth.py    # prompts for a password, prints the .env line
"""

import base64
import hashlib
import hmac
import os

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


if __name__ == "__main__":
    import getpass
    import sys

    first = getpass.getpass("New owner password (12+ characters): ")
    if len(first) < 12:
        sys.exit("Use at least 12 characters.")
    if first != getpass.getpass("Same password again: "):
        sys.exit("Those didn't match.")
    print("TOAST_PASSWORD_HASH=" + hash_password(first))
