"""Field-level encryption for the Labhair-liom database.

Encrypts sensitive fields (usernames, emails, messages) at rest using
AES-256-GCM. Only the relay server holding the master key can decrypt.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import secrets
from pathlib import Path
from typing import Optional

log = logging.getLogger("encryption")


class FieldEncryptor:
    """AES-256-GCM field-level encryption with master key management."""

    # Fields that should be encrypted per table (everything except IDs and foreign keys)
    ENCRYPTED_FIELDS = {
        "users": {"username", "email", "display_name", "avatar_url", "about_me",
                  "status", "created_at", "last_seen"},
        "servers": {"name", "description", "icon_url", "created_at"},
        "channels": {"name", "topic", "created_at", "encryption_key"},
        "messages": {"content", "attachments", "created_at", "edited_at", "deleted_at"},
        "direct_messages": {"content", "attachments", "created_at", "deleted_at"},
        "roles": {"name", "created_at"},
        "threads": {"name", "created_at", "updated_at"},
        "reactions": {"emoji", "created_at"},
        "friendships": {"status", "created_at"},
        "server_bans": {"reason", "created_at"},
        "server_members": {"nickname", "joined_at"},
        "thread_members": {"joined_at"},
        "channel_permissions": {},
        "user_roles": {},
        "user_profiles": {"bio", "avatar_url", "custom_status", "updated_at"},
        "message_pins": {"pinned_at"},
        "server_invites": {"code", "created_at", "expires_at"},
    }

    # Fields that need lookup hashes (for WHERE clauses on encrypted values)
    LOOKUP_HASH_FIELDS = {
        "users": {"username", "email"},
        "server_invites": {"code"},
    }

    def __init__(self, key: bytes) -> None:
        if len(key) != 32:
            raise ValueError("Key must be 32 bytes (256 bits)")
        self._key = key
        # Separate key for deterministic lookups/search tokens.  This is an
        # HMAC key, not a second encryption key.
        self._lookup_key = hmac.new(
            key, b"labhairliom-lookup-v1", hashlib.sha256
        ).digest()

    @classmethod
    def generate_key(cls) -> bytes:
        """Generate a random 256-bit master key."""
        return secrets.token_bytes(32)

    @classmethod
    def load_or_create_key(cls, key_path: str | Path) -> bytes:
        """Load existing key or generate and save a new one."""
        path = Path(key_path)
        if path.exists():
            key = path.read_bytes()
            if len(key) != 32:
                raise ValueError(f"Invalid key file {key_path}: expected 32 bytes, got {len(key)}")
            return key
        key = cls.generate_key()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(key)
        # Restrict permissions (Unix only)
        try:
            os.chmod(path, 0o600)
        except (OSError, AttributeError):
            pass
        return key

    def encrypt(self, plaintext: str) -> str:
        """Encrypt a string value. Returns base64-encoded nonce:ciphertext."""
        if not plaintext:
            return ""
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        except ImportError:
            raise ImportError(
                "cryptography library required for encryption. "
                "Install with: pip install cryptography"
            )
        nonce = os.urandom(12)  # 96-bit nonce for GCM
        aesgcm = AESGCM(self._key)
        ciphertext = aesgcm.encrypt(nonce, plaintext.encode("utf-8"), None)
        # Store as base64(nonce:ciphertext)
        return base64.b64encode(nonce + ciphertext).decode("ascii")

    def decrypt(self, encrypted: str) -> str:
        """Decrypt a value encrypted with encrypt().

        Legacy plaintext values are returned unchanged with a warning so a
        partially migrated database stays readable.  The startup migration
        rewrites those values; after that this warning indicates a bug.
        """
        if not encrypted:
            return ""
        try:
            raw = base64.b64decode(encrypted, validate=True)
            if len(raw) < 12 + 16:
                raise ValueError("ciphertext too short")
            nonce = raw[:12]
            ciphertext = raw[12:]
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            aesgcm = AESGCM(self._key)
            plaintext = aesgcm.decrypt(nonce, ciphertext, None)
            return plaintext.decode("utf-8")
        except Exception as exc:
            log.warning("field decryption failed (%s); returning raw value", exc)
            return encrypted

    def try_decrypt(self, encrypted: str) -> tuple[bool, str]:
        """Return ``(decrypted_ok, value)`` without logging on failure."""
        if not encrypted:
            return True, ""
        try:
            raw = base64.b64decode(encrypted, validate=True)
            if len(raw) < 12 + 16:
                raise ValueError("ciphertext too short")
            nonce = raw[:12]
            ciphertext = raw[12:]
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            plaintext = AESGCM(self._key).decrypt(nonce, ciphertext, None)
            return True, plaintext.decode("utf-8")
        except Exception:
            return False, encrypted

    def encrypt_bytes(self, data: bytes) -> str:
        """Encrypt binary data (e.g. an avatar) as a prefixed base64 string."""
        if not data:
            return ""
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        nonce = os.urandom(12)
        ciphertext = AESGCM(self._key).encrypt(nonce, data, None)
        return "enc1:" + base64.b64encode(nonce + ciphertext).decode("ascii")

    def decrypt_bytes(self, value) -> bytes:
        """Decrypt a value produced by :meth:`encrypt_bytes`.

        Legacy plaintext BLOBs are returned unchanged so the migration can
        rewrite them on the next startup.
        """
        if value is None or value == "":
            return b""
        text: str | None = None
        if isinstance(value, bytes):
            try:
                text = value.decode("ascii")
            except UnicodeDecodeError:
                return value
        else:
            text = str(value)
        if text and text.startswith("enc1:"):
            raw = base64.b64decode(text[5:], validate=True)
            if len(raw) < 12 + 16:
                raise ValueError("avatar ciphertext too short")
            nonce, ciphertext = raw[:12], raw[12:]
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
            return AESGCM(self._key).decrypt(nonce, ciphertext, None)
        return value if isinstance(value, bytes) else text.encode("utf-8")

    def keyed_hash(self, value: str) -> str:
        """Deterministic, keyed hash for equality lookups and search tokens."""
        if not value:
            return ""
        return hmac.new(
            self._lookup_key, value.lower().encode("utf-8"), hashlib.sha256
        ).hexdigest()

    def lookup_hash(self, value: str) -> str:
        """Keyed lookup hash for encrypted columns used in WHERE clauses."""
        return self.keyed_hash(value)

    @staticmethod
    def legacy_lookup_hash(value: str) -> str:
        """The old unsalted hash, used only by the migration."""
        if not value:
            return ""
        return hashlib.sha256(value.lower().encode("utf-8")).hexdigest()

    def encrypt_field(self, table: str, column: str, value: Optional[str]) -> Optional[str]:
        """Encrypt a field value if the column is in the encrypted list."""
        if value is None or (table not in self.ENCRYPTED_FIELDS):
            return value
        if column not in self.ENCRYPTED_FIELDS[table]:
            return value
        return self.encrypt(value)

    def decrypt_field(self, table: str, column: str, value: Optional[str]) -> Optional[str]:
        """Decrypt a field value if the column is in the encrypted list."""
        if value is None or (table not in self.ENCRYPTED_FIELDS):
            return value
        if column not in self.ENCRYPTED_FIELDS[table]:
            return value
        return self.decrypt(value)

    def compute_lookup_hashes(self, table: str, row: dict) -> dict:
        """Compute lookup hash columns for encrypted fields that need querying."""
        hashes = {}
        if table not in self.LOOKUP_HASH_FIELDS:
            return hashes
        for column in self.LOOKUP_HASH_FIELDS[table]:
            if column in row and row[column]:
                hashes[f"_{column}_hash"] = self.lookup_hash(row[column])
        return hashes

    def get_lookup_hash(self, table: str, column: str, value: str) -> Optional[str]:
        """Get the lookup hash for a value, for use in WHERE clauses."""
        if table not in self.LOOKUP_HASH_FIELDS:
            return None
        if column not in self.LOOKUP_HASH_FIELDS[table]:
            return None
        return self.lookup_hash(value)

    def should_encrypt(self, table: str, column: str) -> bool:
        """Check if a column should be encrypted."""
        return table in self.ENCRYPTED_FIELDS and column in self.ENCRYPTED_FIELDS[table]

    def needs_lookup_hash(self, table: str, column: str) -> bool:
        """Check if a column needs a lookup hash."""
        return table in self.LOOKUP_HASH_FIELDS and column in self.LOOKUP_HASH_FIELDS[table]

    def encrypt_row(self, table: str, row: dict) -> dict:
        """Encrypt all sensitive fields in a row dict (for INSERT)."""
        result = dict(row)
        for column in self.ENCRYPTED_FIELDS.get(table, set()):
            if column in result and result[column] is not None:
                result[column] = self.encrypt_field(table, column, str(result[column]))
        return result

    def decrypt_row(self, table: str, row: dict) -> dict:
        """Decrypt all sensitive fields in a row dict (for SELECT results)."""
        if not row:
            return row
        result = dict(row)
        for column in self.ENCRYPTED_FIELDS.get(table, set()):
            if column in result and result[column] is not None:
                result[column] = self.decrypt_field(table, column, result[column])
        return result
