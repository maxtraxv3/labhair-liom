"""End-to-end cryptography.

Identity: a long-term X25519 key for DH plus an Ed25519 key for signatures.
The Ed25519 key signs the X25519 key, binding the two into one identity.
Session: ephemeral X25519 ECDH + HKDF-SHA256, then a per-message HKDF chain
ratchet feeding ChaCha20-Poly1305.  The relay never sees plaintext.

Each peer pair derives independent TX/RX chains so ciphertext is not reusable
across directions.  The chain ratchet gives forward secrecy for messages that
have already been sent: a later chain key cannot recover earlier message keys.
"""

from __future__ import annotations

import json
import os
import struct
from dataclasses import dataclass, field

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.asymmetric.x25519 import (
    X25519PrivateKey,
    X25519PublicKey,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM, ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

IDENTITY_SIG_CONTEXT = b"labhairliom-identity-v1"
KEY_EXCHANGE_SIG_CONTEXT = b"labhairliom-kx-v1"
FINGERPRINT_CONTEXT = b"labhairliom-fingerprint-v1"
SERVER_ENVELOPE_CONTEXT = b"labhairliom-server-envelope-v1"
SERVER_MESSAGE_CONTEXT = b"labhairliom-server-msg-v1"
SERVER_WRAP_CONTEXT = b"labhairliom-server-wrap-v1"
MAX_SKIPPED_MESSAGES = 256


def generate_identity() -> tuple[X25519PrivateKey, bytes]:
    priv = X25519PrivateKey.generate()
    pub = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return priv, pub


def load_public(raw: bytes) -> X25519PublicKey:
    if len(raw) != 32:
        raise ValueError("X25519 public key must be 32 bytes")
    return X25519PublicKey.from_public_bytes(raw)


def generate_signing_identity() -> tuple[Ed25519PrivateKey, bytes]:
    """Generate the long-term Ed25519 signing key for one peer."""
    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return priv, pub


def load_signing_public(raw: bytes) -> Ed25519PublicKey:
    if len(raw) != 32:
        raise ValueError("Ed25519 public key must be 32 bytes")
    return Ed25519PublicKey.from_public_bytes(raw)


def sign_identity(signing_priv: Ed25519PrivateKey, identity_pub: bytes) -> bytes:
    """Bind the X25519 identity key to the Ed25519 signing key."""
    return signing_priv.sign(IDENTITY_SIG_CONTEXT + identity_pub)


def verify_identity(signing_pub: bytes, identity_pub: bytes, signature: bytes) -> bool:
    try:
        load_signing_public(signing_pub).verify(
            signature, IDENTITY_SIG_CONTEXT + identity_pub
        )
        return True
    except (InvalidSignature, ValueError):
        return False


def key_exchange_signing_payload(
    sender: str, recipient: str, identity_pub: bytes, ephemeral_pub: bytes
) -> bytes:
    return (
        KEY_EXCHANGE_SIG_CONTEXT
        + sender.encode("utf-8")
        + b"|"
        + recipient.encode("utf-8")
        + b"|"
        + identity_pub
        + ephemeral_pub
    )


def sign_key_exchange(
    signing_priv: Ed25519PrivateKey,
    sender: str,
    recipient: str,
    identity_pub: bytes,
    ephemeral_pub: bytes,
) -> bytes:
    return signing_priv.sign(
        key_exchange_signing_payload(sender, recipient, identity_pub, ephemeral_pub)
    )


def verify_key_exchange(
    signing_pub: bytes,
    sender: str,
    recipient: str,
    identity_pub: bytes,
    ephemeral_pub: bytes,
    signature: bytes,
) -> bool:
    try:
        load_signing_public(signing_pub).verify(
            signature,
            key_exchange_signing_payload(sender, recipient, identity_pub, ephemeral_pub),
        )
        return True
    except (InvalidSignature, ValueError):
        return False


def identity_fingerprint(identity_pub: bytes, signing_pub: bytes) -> str:
    """Human-comparable fingerprint for the bound identity."""
    import hashlib

    return hashlib.sha256(
        FINGERPRINT_CONTEXT + identity_pub + signing_pub
    ).hexdigest()[:16]


def b64(data: bytes) -> str:
    import base64

    return base64.b64encode(data).decode("ascii")


def b64d(data: str) -> bytes:
    import base64

    return base64.b64decode(data.encode("ascii"))


def _message_key(chain_key: bytes, counter: int) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=b"labhairliom-msg-v2" + struct.pack("!Q", counter),
    ).derive(chain_key)


def _ratchet(chain_key: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=b"labhairliom-chain-v2",
    ).derive(chain_key)


@dataclass
class SessionKeys:
    """Directional per-message chains for one peer pair."""

    send_chain: bytes
    recv_chain: bytes
    send_nonce_prefix: bytes  # 4 bytes
    recv_nonce_prefix: bytes  # 4 bytes
    _send_counter: int = 0
    _recv_expected: int = 0
    _recv_skipped: dict[int, bytes] = field(default_factory=dict)

    def encrypt(self, plaintext: bytes, aad: bytes = b"") -> bytes:
        """Return nonce_counter(8) || ciphertext||tag.

        The chain ratchets after every message, so a compromised chain key
        cannot recover earlier message keys.
        """
        counter = self._send_counter
        key = _message_key(self.send_chain, counter)
        self.send_chain = _ratchet(self.send_chain)
        self._send_counter += 1
        nonce12 = self.send_nonce_prefix + struct.pack("!Q", counter)
        ct = ChaCha20Poly1305(key).encrypt(nonce12, plaintext, aad)
        return struct.pack("!Q", counter) + ct

    def decrypt(self, blob: bytes, aad: bytes = b"") -> bytes:
        if len(blob) < 8 + 16:
            raise ValueError("ciphertext too short")
        counter = struct.unpack("!Q", blob[:8])[0]
        nonce12 = self.recv_nonce_prefix + struct.pack("!Q", counter)

        # Out-of-order message whose key was already cached.
        if counter < self._recv_expected:
            key = self._recv_skipped.pop(counter, None)
            if key is None:
                raise ValueError("replayed or too-old message")
            try:
                return ChaCha20Poly1305(key).decrypt(nonce12, blob[8:], aad)
            except Exception:
                self._recv_skipped[counter] = key
                raise

        skipped_ahead = counter - self._recv_expected
        if skipped_ahead > MAX_SKIPPED_MESSAGES:
            raise ValueError("too many skipped messages")

        # Compute keys without mutating the chain; commit only after AEAD
        # authentication succeeds so forged counters cannot advance state.
        chain = self.recv_chain
        skipped: dict[int, bytes] = {}
        for i in range(self._recv_expected, counter):
            skipped[i] = _message_key(chain, i)
            chain = _ratchet(chain)
        key = _message_key(chain, counter)
        next_chain = _ratchet(chain)

        plaintext = ChaCha20Poly1305(key).decrypt(nonce12, blob[8:], aad)

        self.recv_chain = next_chain
        self._recv_expected = counter + 1
        if skipped:
            self._recv_skipped.update(skipped)
            if len(self._recv_skipped) > MAX_SKIPPED_MESSAGES:
                for old in sorted(self._recv_skipped)[
                    : len(self._recv_skipped) - MAX_SKIPPED_MESSAGES
                ]:
                    self._recv_skipped.pop(old, None)
        return plaintext


def derive_session(
    my_identity: X25519PrivateKey,
    my_ephemeral: X25519PrivateKey,
    peer_identity_pub: bytes,
    peer_ephemeral_pub: bytes,
    i_am_initiator: bool,
) -> SessionKeys:
    """Triple-DH style key agreement (identity + ephemeral).

    shared = ECDH(eph, peer_eph) || ECDH(id, peer_eph) || ECDH(eph, peer_id)

    Both peers must feed the same ordered IKM into HKDF. ECDH is symmetric for
    matching key pairs, but the concatenation order of the three DH results
    must be identical on both sides — we order the two mixed terms by who is
    the initiator (lower identity public key).
    """
    peer_id = load_public(peer_identity_pub)
    peer_eph = load_public(peer_ephemeral_pub)

    my_id_bytes = my_identity.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )

    # DH(eph, peer_eph) — same on both sides
    dh_ee = my_ephemeral.exchange(peer_eph)
    # Mixed terms: initiator's identity with responder's ephemeral, and vice versa
    dh_me_peer_eph = my_identity.exchange(peer_eph)  # my_id × peer_eph
    dh_my_eph_peer_id = my_ephemeral.exchange(peer_id)  # my_eph × peer_id

    if i_am_initiator:
        # IKM = EE || (init_id × resp_eph) || (init_eph × resp_id)
        ikm = dh_ee + dh_me_peer_eph + dh_my_eph_peer_id
        id_lo, id_hi = my_id_bytes, peer_identity_pub
    else:
        # Mirror: EE || (init_id × resp_eph) || (init_eph × resp_id)
        # As responder: init_id × resp_eph = peer_id × my_eph = dh_my_eph_peer_id
        #               init_eph × resp_id = peer_eph × my_id = dh_me_peer_eph
        ikm = dh_ee + dh_my_eph_peer_id + dh_me_peer_eph
        id_lo, id_hi = peer_identity_pub, my_id_bytes

    info = b"e2e-labhairliom-chat/v1" + id_lo + id_hi

    material = HKDF(
        algorithm=hashes.SHA256(),
        length=64 + 8,
        salt=None,
        info=info,
    ).derive(ikm)

    # Shared material: key_a/prefix_a = initiator→responder, key_b = reverse
    key_a = material[0:32]
    key_b = material[32:64]
    prefix_a = material[64:68]
    prefix_b = material[68:72]

    if i_am_initiator:
        send_key, recv_key = key_a, key_b
        send_p, recv_p = prefix_a, prefix_b
    else:
        send_key, recv_key = key_b, key_a
        send_p, recv_p = prefix_b, prefix_a

    return SessionKeys(
        send_chain=send_key,
        recv_chain=recv_key,
        send_nonce_prefix=send_p,
        recv_nonce_prefix=recv_p,
    )


def new_ephemeral() -> tuple[X25519PrivateKey, bytes]:
    return generate_identity()


def random_token(n: int = 16) -> str:
    return b64(os.urandom(n)).rstrip("=")


# --- Server-mode E2E envelopes -------------------------------------------
#
# The relay is a key directory and stores the envelope, but never receives a
# private key.  Each message gets a random 32-byte key.  That key is wrapped
# to every recipient with a static-static X25519 ECDH + HKDF key, and the
# envelope is signed with the sender's Ed25519 key.
#
# Trust note: a compromised relay can substitute a member's published public
# key with its own and receive a wrapped message key.  Fingerprint pinning /
# out-of-band comparison is the mitigation; there is no transparency log.

def _canonical_json(obj: dict) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def server_message_aad(context: str, uuid: str) -> bytes:
    return SERVER_MESSAGE_CONTEXT + b"|" + context.encode("utf-8") + b"|" + uuid.encode("ascii")


def _wrap_key(
    my_priv: X25519PrivateKey,
    peer_pub: bytes,
    salt: bytes,
    sender_id: int,
    recipient_id: int,
) -> bytes:
    shared = my_priv.exchange(load_public(peer_pub))
    info = (
        SERVER_WRAP_CONTEXT
        + b"|"
        + str(sender_id).encode("ascii")
        + b"|"
        + str(recipient_id).encode("ascii")
    )
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        info=info,
    ).derive(shared)


def wrap_message_key(
    my_priv: X25519PrivateKey,
    peer_pub: bytes,
    message_key: bytes,
    sender_id: int,
    recipient_id: int,
) -> dict:
    salt = os.urandom(16)
    nonce = os.urandom(12)
    key = _wrap_key(my_priv, peer_pub, salt, sender_id, recipient_id)
    ct = AESGCM(key).encrypt(nonce, message_key, None)
    return {
        "salt": b64(salt),
        "nonce": b64(nonce),
        "ct": b64(ct),
    }


def unwrap_message_key(
    my_priv: X25519PrivateKey,
    peer_pub: bytes,
    wrapped: dict,
    sender_id: int,
    recipient_id: int,
) -> bytes:
    salt = b64d(wrapped["salt"])
    nonce = b64d(wrapped["nonce"])
    ct = b64d(wrapped["ct"])
    key = _wrap_key(my_priv, peer_pub, salt, sender_id, recipient_id)
    return AESGCM(key).decrypt(nonce, ct, None)


def encrypt_server_payload(
    message_key: bytes,
    plaintext: bytes,
    context: str,
    uuid: str,
) -> tuple[bytes, bytes]:
    nonce = os.urandom(12)
    ct = AESGCM(message_key).encrypt(
        nonce, plaintext, server_message_aad(context, uuid)
    )
    return nonce, ct


def decrypt_server_payload(
    message_key: bytes,
    nonce: bytes,
    ciphertext: bytes,
    context: str,
    uuid: str,
) -> bytes:
    return AESGCM(message_key).decrypt(
        nonce, ciphertext, server_message_aad(context, uuid)
    )


def sign_server_envelope(signing_priv: Ed25519PrivateKey, envelope: dict) -> bytes:
    body = {k: v for k, v in envelope.items() if k != "signature"}
    return signing_priv.sign(SERVER_ENVELOPE_CONTEXT + _canonical_json(body))


def verify_server_envelope(signing_pub: bytes, envelope: dict) -> bool:
    try:
        signature = b64d(envelope["signature"])
        body = {k: v for k, v in envelope.items() if k != "signature"}
        load_signing_public(signing_pub).verify(
            signature, SERVER_ENVELOPE_CONTEXT + _canonical_json(body)
        )
        return True
    except (InvalidSignature, ValueError, KeyError, TypeError):
        return False
