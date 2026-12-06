"""Persistent long-term identities for room and server-mode E2E.

The identity file contains the raw X25519 DH private key and the Ed25519
signing private key.  It lives in the Labhair-liom config directory and is
chmod 600.  Treat it like an SSH private key.

Encrypted backups use Argon2id + AES-256-GCM.  The server never receives the
identity private keys or the backup passphrase; a backup file is controlled
entirely by the user.
"""

from __future__ import annotations

import base64
import json
import logging
import os
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.argon2 import Argon2id

from shared.settings import config_dir

log = logging.getLogger("identity")

BACKUP_KIND = "labhairliom-identity-backup"
BACKUP_VERSION = 1
BACKUP_AAD = b"labhairliom-identity-backup-v1"
BACKUP_MIN_PASSPHRASE = 12
_ARGON2_ITERATIONS = 3
_ARGON2_LANES = 1
_ARGON2_MEMORY_KIB = 65536  # 64 MiB


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _b64d(value: str) -> bytes:
    return base64.b64decode(value.encode("ascii"))


def _public_x25519(priv: X25519PrivateKey) -> bytes:
    return priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )


def _public_ed25519(priv: Ed25519PrivateKey) -> bytes:
    return priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )


def public_x25519(priv: X25519PrivateKey) -> bytes:
    """Return the raw public key for an X25519 private key."""
    return _public_x25519(priv)


def public_ed25519(priv: Ed25519PrivateKey) -> bytes:
    """Return the raw public key for an Ed25519 private key."""
    return _public_ed25519(priv)


def _x25519_bytes(priv: X25519PrivateKey) -> bytes:
    return priv.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )


def _ed25519_bytes(priv: Ed25519PrivateKey) -> bytes:
    return priv.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )


def _identity_payload(
    x_priv: X25519PrivateKey, e_priv: Ed25519PrivateKey
) -> dict:
    return {
        "version": 1,
        "x25519": _b64(_x25519_bytes(x_priv)),
        "ed25519": _b64(_ed25519_bytes(e_priv)),
    }


def save_identity_file(
    path: str | Path, x_priv: X25519PrivateKey, e_priv: Ed25519PrivateKey
) -> Path:
    """Write the long-term identity file with restrictive permissions."""
    identity_path = Path(path)
    identity_path.parent.mkdir(parents=True, exist_ok=True)
    identity_path.write_text(
        json.dumps(_identity_payload(x_priv, e_priv), indent=2),
        encoding="utf-8",
    )
    try:
        os.chmod(identity_path, 0o600)
    except OSError:
        pass
    return identity_path


def load_or_create_identity(
    path: str | Path | None = None,
) -> tuple[X25519PrivateKey, bytes, Ed25519PrivateKey, bytes]:
    """Load the persistent room identity, creating it on first use."""
    identity_path = Path(path) if path else config_dir() / "identity.json"
    if identity_path.exists():
        try:
            data = json.loads(identity_path.read_text(encoding="utf-8"))
            x_priv = X25519PrivateKey.from_private_bytes(_b64d(data["x25519"]))
            e_priv = Ed25519PrivateKey.from_private_bytes(_b64d(data["ed25519"]))
            return x_priv, _public_x25519(x_priv), e_priv, _public_ed25519(e_priv)
        except Exception as exc:
            log.warning(
                "identity file %s is unreadable (%s); generating a new identity",
                identity_path, exc,
            )

    x_priv = X25519PrivateKey.generate()
    e_priv = Ed25519PrivateKey.generate()
    try:
        save_identity_file(identity_path, x_priv, e_priv)
        log.warning(
            "new long-term identity created at %s; back it up if you rely on "
            "fingerprint verification",
            identity_path,
        )
    except OSError as exc:
        # Mobile/sandboxed environments may not have a writable config dir;
        # fall back to an in-memory identity for this session.
        log.warning("could not persist identity to %s: %s", identity_path, exc)
    return x_priv, _public_x25519(x_priv), e_priv, _public_ed25519(e_priv)


def _derive_backup_key(
    passphrase: str,
    salt: bytes,
    iterations: int,
    lanes: int,
    memory_kib: int,
) -> bytes:
    return Argon2id(
        salt=salt,
        length=32,
        iterations=iterations,
        lanes=lanes,
        memory_cost=memory_kib,
    ).derive(passphrase.encode("utf-8"))


def export_identity_backup(
    path: str | Path,
    x_priv: X25519PrivateKey,
    e_priv: Ed25519PrivateKey,
    passphrase: str,
) -> Path:
    """Write a passphrase-encrypted backup of the identity private keys."""
    if len(passphrase) < BACKUP_MIN_PASSPHRASE:
        raise ValueError(
            f"backup passphrase must be at least {BACKUP_MIN_PASSPHRASE} characters"
        )
    salt = os.urandom(16)
    nonce = os.urandom(12)
    key = _derive_backup_key(
        passphrase, salt, _ARGON2_ITERATIONS, _ARGON2_LANES, _ARGON2_MEMORY_KIB
    )
    plaintext = json.dumps(
        _identity_payload(x_priv, e_priv), separators=(",", ":")
    ).encode("utf-8")
    ciphertext = AESGCM(key).encrypt(nonce, plaintext, BACKUP_AAD)
    blob = {
        "kind": BACKUP_KIND,
        "version": BACKUP_VERSION,
        "kdf": "argon2id",
        "kdf_params": {
            "salt": _b64(salt),
            "iterations": _ARGON2_ITERATIONS,
            "lanes": _ARGON2_LANES,
            "memory_kib": _ARGON2_MEMORY_KIB,
        },
        "cipher": "aes-256-gcm",
        "nonce": _b64(nonce),
        "ciphertext": _b64(ciphertext),
        "identity_pub": _b64(_public_x25519(x_priv)),
        "signing_pub": _b64(_public_ed25519(e_priv)),
    }
    backup_path = Path(path)
    backup_path.parent.mkdir(parents=True, exist_ok=True)
    backup_path.write_text(json.dumps(blob, indent=2), encoding="utf-8")
    try:
        os.chmod(backup_path, 0o600)
    except OSError:
        pass
    return backup_path


def load_identity_backup(
    path: str | Path, passphrase: str
) -> tuple[X25519PrivateKey, Ed25519PrivateKey]:
    """Decrypt and validate an identity backup, returning the private keys."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"could not read identity backup: {exc}") from exc
    if data.get("kind") != BACKUP_KIND:
        raise ValueError("not a Labhair-liom identity backup")
    if int(data.get("version", 0) or 0) != BACKUP_VERSION:
        raise ValueError("unsupported identity backup version")
    if data.get("kdf") != "argon2id" or data.get("cipher") != "aes-256-gcm":
        raise ValueError("unsupported identity backup format")

    params = data.get("kdf_params") or {}
    try:
        iterations = int(params["iterations"])
        lanes = int(params["lanes"])
        memory_kib = int(params["memory_kib"])
        salt = _b64d(params["salt"])
        nonce = _b64d(data["nonce"])
        ciphertext = _b64d(data["ciphertext"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("corrupted identity backup header") from exc

    # Refuse hostile KDF parameters that would exhaust memory/CPU.
    if not 1 <= iterations <= 10:
        raise ValueError("unsupported identity backup KDF parameters")
    if not 1 <= lanes <= 4:
        raise ValueError("unsupported identity backup KDF parameters")
    if not 8192 <= memory_kib <= 1048576:
        raise ValueError("unsupported identity backup KDF parameters")
    if len(salt) != 16 or len(nonce) != 12:
        raise ValueError("corrupted identity backup header")

    key = _derive_backup_key(passphrase, salt, iterations, lanes, memory_kib)
    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext, BACKUP_AAD)
    except InvalidTag as exc:
        raise ValueError("wrong passphrase or corrupted identity backup") from exc

    try:
        payload = json.loads(plaintext.decode("utf-8"))
        if int(payload.get("version", 0) or 0) != BACKUP_VERSION:
            raise ValueError("unsupported identity payload version")
        x_priv = X25519PrivateKey.from_private_bytes(_b64d(payload["x25519"]))
        e_priv = Ed25519PrivateKey.from_private_bytes(_b64d(payload["ed25519"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("corrupted identity backup payload") from exc

    header_identity = data.get("identity_pub")
    header_signing = data.get("signing_pub")
    if header_identity and _b64d(header_identity) != _public_x25519(x_priv):
        raise ValueError("identity backup public key mismatch")
    if header_signing and _b64d(header_signing) != _public_ed25519(e_priv):
        raise ValueError("identity backup public key mismatch")
    return x_priv, e_priv
