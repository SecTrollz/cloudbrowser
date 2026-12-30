import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import auth  # noqa: E402


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


def test_password_round_trip():
    stored = auth.hash_password("correct horse battery")
    assert "$" not in stored
    assert auth.valid_hash(stored)
    assert auth.verify_password("correct horse battery", stored)
    assert not auth.verify_password("wrong", stored)


@pytest.mark.parametrize("stored", ["", "x", "a:b:c", "scrypt::", "scrypt:!:!"])
def test_broken_hash_never_matches(stored):
    assert not auth.valid_hash(stored)
    assert not auth.verify_password("", stored)


def test_throttle_blocks_then_recovers_and_is_per_client():
    clock = Clock()
    t = auth.Throttle(limit=3, window=60, clock=clock)
    for _ in range(3):
        assert not t.blocked("a")
        t.fail("a")
    assert t.blocked("a") and not t.blocked("b")
    clock.now = 60
    assert not t.blocked("a")
