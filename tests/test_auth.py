import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import auth  # noqa: E402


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
