"""Authentication helper tests."""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import shared.auth as auth  # noqa: E402


def test_pbkdf2_fallback_roundtrip(monkeypatch):
    monkeypatch.setattr(auth, "HAS_BCRYPT", False)
    password_hash, salt = auth.Auth.hash_password("GoodPass1")
    assert auth.Auth.verify_password("GoodPass1", password_hash, salt)
    assert not auth.Auth.verify_password("wrong", password_hash, salt)
    assert not auth.Auth.verify_password("GoodPass1", password_hash, None)


def test_password_strength():
    assert auth.Auth.validate_password_strength("GoodPass1")[0]
    assert not auth.Auth.validate_password_strength("short")[0]
    assert not auth.Auth.validate_password_strength("alllowercase1")[0]
    assert not auth.Auth.validate_password_strength("ALLUPPERCASE1")[0]
    assert not auth.Auth.validate_password_strength("NoDigitsHere")[0]
