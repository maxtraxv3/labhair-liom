"""Room-mode identity, signature, and relay sender-binding tests."""

from __future__ import annotations

import os
import stat
import sys

import pytest
import pytest_asyncio

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from server.relay import Peer, Relay  # noqa: E402
from shared.crypto import (  # noqa: E402
    b64,
    generate_identity,
    generate_signing_identity,
    new_ephemeral,
    sign_identity,
    sign_key_exchange,
)
from shared.database import Database  # noqa: E402
from shared.identity import load_or_create_identity  # noqa: E402
from shared.protocol import MsgType, pack_json, unpack_json  # noqa: E402


class FakePeer(Peer):
    def __init__(self, db_user_id: int, user_id: str) -> None:
        self.user_id = user_id
        self.db_user_id = db_user_id
        self.display = user_id
        self.identity_pub = b""
        self.signing_pub = b""
        self.identity_sig = b""
        self.room = "room"
        self.token = ""
        self.current_server_id = 0
        self.current_channel_id = 0
        self.out: list[tuple[MsgType, dict]] = []

    async def send(self, packet) -> None:  # type: ignore[override]
        self.out.append((packet.type, unpack_json(packet.payload)))

    def received(self, msg_type: MsgType) -> list[dict]:
        return [body for typ, body in self.out if typ == msg_type]

    def clear(self) -> None:
        self.out.clear()


def _identity_bundle(sender: str, recipient: str):
    id_priv, id_pub = generate_identity()
    sign_priv, sign_pub = generate_signing_identity()
    identity_sig = sign_identity(sign_priv, id_pub)
    _eph_priv, eph_pub = new_ephemeral()
    eph_sig = sign_key_exchange(sign_priv, sender, recipient, id_pub, eph_pub)
    return id_pub, sign_pub, identity_sig, eph_pub, eph_sig


def test_identity_file_is_persistent_and_private(tmp_path):
    path = tmp_path / "identity.json"
    a_priv, a_pub, a_sign_priv, a_sign_pub = load_or_create_identity(path)
    b_priv, b_pub, b_sign_priv, b_sign_pub = load_or_create_identity(path)
    assert a_pub == b_pub
    assert a_sign_pub == b_sign_pub
    mode = stat.S_IMODE(path.stat().st_mode)
    assert mode & 0o077 == 0


@pytest_asyncio.fixture
async def relay_env():
    db = Database(":memory:")
    await db.connect()
    relay = Relay(db)
    alice = FakePeer(1, "alice")
    bob = FakePeer(2, "bob")
    relay.rooms["room"] = {"alice": alice, "bob": bob}
    yield relay, alice, bob
    await db.close()


@pytest.mark.asyncio
async def test_hello_does_not_double_count_connection():
    db = Database(":memory:")
    await db.connect()
    relay = Relay(db)
    try:
        peer = FakePeer(1, "alice")
        ident, signing, identity_sig, _eph, _eph_sig = _identity_bundle("alice", "bob")
        await relay._hello(peer, {
            "user_id": "alice",
            "display": "alice",
            "room": "room",
            "identity_pub": b64(ident),
            "signing_pub": b64(signing),
            "identity_sig": b64(identity_sig),
        })
        # handle() owns the connection count; _hello must not increment it.
        assert relay.peer_count == 0
        assert relay.rooms["room"]["alice"] is peer
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_relay_drops_spoofed_chat_from(relay_env):
    relay, alice, bob = relay_env
    bob.clear()
    await relay._dispatch(
        alice,
        pack_json(MsgType.CHAT, {"from": "bob", "to": "bob", "ct": "AAAA"}),
    )
    assert bob.received(MsgType.CHAT) == []

    await relay._dispatch(
        alice,
        pack_json(MsgType.CHAT, {"from": "alice", "to": "bob", "ct": "AAAA"}),
    )
    assert len(bob.received(MsgType.CHAT)) == 1


@pytest.mark.asyncio
async def test_relay_validates_key_exchange_signature(relay_env):
    relay, alice, bob = relay_env
    ident, signing, identity_sig, eph, eph_sig = _identity_bundle("alice", "bob")
    alice.identity_pub = ident
    alice.signing_pub = signing

    body = {
        "from": "alice",
        "to": "bob",
        "identity_pub": b64(ident),
        "signing_pub": b64(signing),
        "identity_sig": b64(identity_sig),
        "ephemeral_pub": b64(eph),
        "ephemeral_sig": b64(eph_sig),
    }

    bob.clear()
    await relay._dispatch(alice, pack_json(MsgType.KEY_EXCHANGE, body))
    assert len(bob.received(MsgType.KEY_EXCHANGE)) == 1

    # Tampered ephemeral key -> signature must fail.
    bad = dict(body)
    bad["ephemeral_pub"] = b64(b"\x00" * 32)
    bob.clear()
    await relay._dispatch(alice, pack_json(MsgType.KEY_EXCHANGE, bad))
    assert bob.received(MsgType.KEY_EXCHANGE) == []

    # Spoofed sender -> connection identity check must fail.
    spoof = dict(body)
    spoof["from"] = "bob"
    bob.clear()
    await relay._dispatch(alice, pack_json(MsgType.KEY_EXCHANGE, spoof))
    assert bob.received(MsgType.KEY_EXCHANGE) == []
