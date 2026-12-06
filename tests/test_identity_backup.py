"""Encrypted identity backup tests."""

from __future__ import annotations

import json
import os
import sys

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from shared.identity import (  # noqa: E402
    BACKUP_KIND,
    export_identity_backup,
    load_identity_backup,
    load_or_create_identity,
    public_ed25519,
    public_x25519,
    save_identity_file,
)


PASSPHRASE = "correct horse battery staple"


def _keys():
    return X25519PrivateKey.generate(), Ed25519PrivateKey.generate()


def test_backup_roundtrip(tmp_path):
    x_priv, e_priv = _keys()
    path = tmp_path / "identity.backup"
    export_identity_backup(path, x_priv, e_priv, PASSPHRASE)

    assert path.exists()
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600
    blob = json.loads(path.read_text(encoding="utf-8"))
    assert blob["kind"] == BACKUP_KIND
    assert PASSPHRASE not in path.read_text(encoding="utf-8")

    restored_x, restored_e = load_identity_backup(path, PASSPHRASE)
    assert public_x25519(restored_x) == public_x25519(x_priv)
    assert public_ed25519(restored_e) == public_ed25519(e_priv)


def test_wrong_passphrase_and_tampering_are_rejected(tmp_path):
    x_priv, e_priv = _keys()
    path = tmp_path / "identity.backup"
    export_identity_backup(path, x_priv, e_priv, PASSPHRASE)

    with pytest.raises(ValueError, match="wrong passphrase"):
        load_identity_backup(path, PASSPHRASE + "x")

    blob = json.loads(path.read_text(encoding="utf-8"))
    ciphertext = blob["ciphertext"]
    blob["ciphertext"] = ("A" if ciphertext[0] != "A" else "B") + ciphertext[1:]
    tampered = tmp_path / "tampered.backup"
    tampered.write_text(json.dumps(blob), encoding="utf-8")
    with pytest.raises(ValueError, match="wrong passphrase"):
        load_identity_backup(tampered, PASSPHRASE)


def test_short_passphrase_and_hostile_kdf_params_are_rejected(tmp_path):
    x_priv, e_priv = _keys()
    with pytest.raises(ValueError, match="at least"):
        export_identity_backup(
            tmp_path / "short.backup", x_priv, e_priv, "short"
        )

    path = tmp_path / "identity.backup"
    export_identity_backup(path, x_priv, e_priv, PASSPHRASE)
    blob = json.loads(path.read_text(encoding="utf-8"))
    blob["kdf_params"]["memory_kib"] = 1_000_000_000
    path.write_text(json.dumps(blob), encoding="utf-8")
    with pytest.raises(ValueError, match="KDF parameters"):
        load_identity_backup(path, PASSPHRASE)


def test_payload_public_key_mismatch_is_rejected(tmp_path):
    x_priv, e_priv = _keys()
    other_x, _ = _keys()
    path = tmp_path / "identity.backup"
    export_identity_backup(path, x_priv, e_priv, PASSPHRASE)

    blob = json.loads(path.read_text(encoding="utf-8"))
    # Replace the header public key with a different key while leaving the
    # encrypted payload intact.  The header is authenticated by the AEAD only
    # indirectly, so this must be an explicit consistency check.
    import base64

    blob["identity_pub"] = base64.b64encode(
        public_x25519(other_x)
    ).decode("ascii")
    path.write_text(json.dumps(blob), encoding="utf-8")
    with pytest.raises(ValueError, match="public key mismatch"):
        load_identity_backup(path, PASSPHRASE)


def test_restored_keys_can_be_saved_as_an_identity_file(tmp_path):
    x_priv, e_priv = _keys()
    path = tmp_path / "identity.backup"
    export_identity_backup(path, x_priv, e_priv, PASSPHRASE)
    restored_x, restored_e = load_identity_backup(path, PASSPHRASE)

    identity_path = tmp_path / "config" / "identity.json"
    save_identity_file(identity_path, restored_x, restored_e)
    loaded_x, loaded_x_pub, loaded_e, loaded_e_pub = load_or_create_identity(
        identity_path
    )
    assert loaded_x_pub == public_x25519(restored_x)
    assert loaded_e_pub == public_ed25519(restored_e)
    assert public_x25519(loaded_x) == public_x25519(x_priv)
    assert public_ed25519(loaded_e) == public_ed25519(e_priv)
    if os.name != "nt":
        assert identity_path.stat().st_mode & 0o777 == 0o600


def test_chat_client_restore_replaces_identity(tmp_path, monkeypatch):
    import asyncio

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    from client.main import ChatClient

    def make(name):
        return ChatClient(
            host="127.0.0.1", port=1, room="room", user_id=name,
            display=name, voice=False, video=False, screen=False,
            cam=0, monitor=0, ascii_w=80, ascii_h=24, ascii_fps=6,
            screen_w=640, screen_h=360, screen_fps=10, mode=5, pixel=False,
            identity_path=str(tmp_path / f"{name}.json"),
        )

    old = make("alice")
    old.export_identity_backup(str(tmp_path / "alice.backup"), PASSPHRASE)
    new = make("alice-new")
    assert new.identity_pub != old.identity_pub

    asyncio.run(
        new.restore_identity_backup(
            str(tmp_path / "alice.backup"), PASSPHRASE, publish=False
        )
    )
    assert new.identity_pub == old.identity_pub
    assert new.signing_pub == old.signing_pub
    assert new.own_fingerprint() == old.own_fingerprint()
    assert new.identity_path == str(tmp_path / "alice-new.json")

    reloaded_x, reloaded_x_pub, reloaded_e, reloaded_e_pub = (
        load_or_create_identity(new.identity_path)
    )
    assert reloaded_x_pub == old.identity_pub
    assert reloaded_e_pub == old.signing_pub
    assert public_x25519(reloaded_x) == public_x25519(old.identity_priv)
    assert public_ed25519(reloaded_e) == public_ed25519(old.signing_priv)
