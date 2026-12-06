"""Server-mode E2E envelope tests (relay cannot read message bodies)."""

from __future__ import annotations

import json
import os
import sys

import pytest
import pytest_asyncio

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from server.relay import Peer, Relay  # noqa: E402
from shared.crypto import (  # noqa: E402
    b64,
    decrypt_server_payload,
    encrypt_server_payload,
    generate_identity,
    generate_signing_identity,
    sign_identity,
    sign_server_envelope,
    unwrap_message_key,
    verify_server_envelope,
    wrap_message_key,
)
from shared.database import Database  # noqa: E402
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

    def last(self, msg_type: MsgType) -> dict:
        for typ, body in reversed(self.out):
            if typ == msg_type:
                return body
        return {}


class Identity:
    def __init__(self) -> None:
        self.priv, self.pub = generate_identity()
        self.sign_priv, self.sign_pub = generate_signing_identity()
        self.identity_sig = sign_identity(self.sign_priv, self.pub)


def _envelope(identity: Identity, sender: int, recipients: dict[int, bytes],
              context: str, content: str,
              attachments: list | None = None) -> dict:
    message_key = os.urandom(32)
    uuid = b64(os.urandom(16))
    plaintext = json.dumps({
        "content": content,
        "attachments": attachments or [],
    }).encode()
    nonce, ct = encrypt_server_payload(message_key, plaintext, context, uuid)
    wrapped = {
        str(uid): wrap_message_key(
            identity.priv, pub, message_key, sender, uid
        )
        for uid, pub in recipients.items()
    }
    envelope = {
        "v": 1,
        "kind": context.split(":", 1)[0],
        "context": context,
        "sender_id": sender,
        "identity_pub": b64(identity.pub),
        "signing_pub": b64(identity.sign_pub),
        "uuid": uuid,
        "nonce": b64(nonce),
        "ct": b64(ct),
        "wrapped": wrapped,
    }
    envelope["signature"] = b64(sign_server_envelope(identity.sign_priv, envelope))
    return envelope


def _decode_payload(
    envelope: dict, identity: Identity, sender_pub: bytes, recipient: int
) -> dict:
    wrapped = envelope["wrapped"][str(recipient)]
    message_key = unwrap_message_key(
        identity.priv, sender_pub, wrapped, envelope["sender_id"], recipient
    )
    plaintext = decrypt_server_payload(
        message_key,
        __import__("base64").b64decode(envelope["nonce"]),
        __import__("base64").b64decode(envelope["ct"]),
        envelope["context"],
        envelope["uuid"],
    )
    return json.loads(plaintext)


def _decode(envelope: dict, identity: Identity, sender_pub: bytes, recipient: int) -> str:
    return _decode_payload(envelope, identity, sender_pub, recipient)["content"]


@pytest_asyncio.fixture
async def env():
    db = Database(":memory:")
    await db.connect()
    relay = Relay(db)
    alice_id = await db.create_user("alice", "alice@example.com", "h", "s")
    bob_id = await db.create_user("bob", "bob@example.com", "h", "s")
    server_id = await db.create_server("e2e", alice_id)
    channel_id = (await db.get_server_channels(server_id))[0]["id"]
    await db.add_member(server_id, bob_id)
    alice = FakePeer(alice_id, "alice")
    bob = FakePeer(bob_id, "bob")
    alice.current_server_id = server_id
    alice.current_channel_id = channel_id
    bob.current_server_id = server_id
    bob.current_channel_id = channel_id
    relay.rooms["room"] = {"alice": alice, "bob": bob}
    relay.channel_peers[channel_id] = {alice_id, bob_id}
    alice_id_keys = Identity()
    bob_id_keys = Identity()
    await db.set_user_keys(
        alice_id, b64(alice_id_keys.pub), b64(alice_id_keys.sign_pub)
    )
    await db.set_user_keys(
        bob_id, b64(bob_id_keys.pub), b64(bob_id_keys.sign_pub)
    )
    yield relay, db, alice, bob, channel_id, alice_id, bob_id, alice_id_keys, bob_id_keys
    await db.close()


@pytest.mark.asyncio
async def test_relay_stores_and_forwards_ciphertext_only(env):
    relay, db, alice, bob, channel_id, alice_id, bob_id, a_keys, b_keys = env
    envelope = _envelope(
        a_keys,
        alice_id,
        {alice_id: a_keys.pub, bob_id: b_keys.pub},
        f"channel:{channel_id}",
        "top secret e2e text",
    )
    await relay._dispatch(
        alice,
        pack_json(MsgType.MESSAGE_SEND, {
            "channel_id": channel_id,
            "e2e": envelope,
        }),
    )
    sent = alice.last(MsgType.MESSAGE_SEND)
    assert sent.get("success") is True
    assert "top secret e2e text" not in json.dumps(sent)

    received = bob.last(MsgType.MESSAGE_SEND)
    stored = received["message"]["content"]
    assert "top secret e2e text" not in stored
    parsed = json.loads(stored)
    assert verify_server_envelope(a_keys.sign_pub, parsed)
    assert _decode(parsed, b_keys, a_keys.pub, bob_id) == "top secret e2e text"
    assert _decode(parsed, a_keys, a_keys.pub, alice_id) == "top secret e2e text"


@pytest.mark.asyncio
async def test_relay_rejects_spoofed_or_tampered_e2e(env):
    relay, db, alice, bob, channel_id, alice_id, bob_id, a_keys, b_keys = env
    envelope = _envelope(
        a_keys,
        alice_id,
        {alice_id: a_keys.pub, bob_id: b_keys.pub},
        f"channel:{channel_id}",
        "secret",
    )

    spoof = dict(envelope)
    spoof["sender_id"] = bob_id
    await relay._dispatch(
        alice,
        pack_json(MsgType.MESSAGE_SEND, {"channel_id": channel_id, "e2e": spoof}),
    )
    assert alice.last(MsgType.MESSAGE_SEND).get("success") is False

    tampered = dict(envelope)
    tampered["ct"] = b64(b"\x00" * 32)
    await relay._dispatch(
        alice,
        pack_json(MsgType.MESSAGE_SEND, {"channel_id": channel_id, "e2e": tampered}),
    )
    assert alice.last(MsgType.MESSAGE_SEND).get("success") is False


@pytest.mark.asyncio
async def test_attachment_is_inside_the_envelope(env):
    relay, db, alice, bob, channel_id, alice_id, bob_id, a_keys, b_keys = env
    secret = b64(b"attachment secret bytes")
    envelope = _envelope(
        a_keys,
        alice_id,
        {alice_id: a_keys.pub, bob_id: b_keys.pub},
        f"channel:{channel_id}",
        "[file: file.txt]",
        attachments=[{
            "type": "file", "name": "file.txt",
            "mime": "text/plain", "data": secret,
            "size": 23, "encrypted": False,
        }],
    )
    await relay._dispatch(
        alice,
        pack_json(MsgType.MESSAGE_SEND, {
            "channel_id": channel_id, "e2e": envelope,
        }),
    )
    received = bob.last(MsgType.MESSAGE_SEND)
    assert received.get("success") is True
    stored = received["message"]["content"]
    assert "attachment secret bytes" not in stored
    payload = _decode_payload(
        json.loads(stored), b_keys, a_keys.pub, bob_id
    )
    assert payload["attachments"][0]["data"] == secret


@pytest.mark.asyncio
async def test_key_publish_and_get(env):
    relay, db, alice, bob, channel_id, alice_id, bob_id, a_keys, b_keys = env
    await relay._dispatch(
        bob,
        pack_json(MsgType.KEY_GET, {"user_ids": [alice_id]}),
    )
    keys = bob.last(MsgType.USER_KEYS)["keys"]
    assert keys[str(alice_id)]["identity_pub"] == b64(a_keys.pub)
    assert keys[str(alice_id)]["signing_pub"] == b64(a_keys.sign_pub)


@pytest.mark.asyncio
async def test_thread_message_is_e2e(env):
    relay, db, alice, bob, channel_id, alice_id, bob_id, a_keys, b_keys = env
    thread_id = await db.create_thread(channel_id, alice_id, "secret thread")
    await db.join_thread(thread_id, bob_id)
    envelope = _envelope(
        a_keys,
        alice_id,
        {alice_id: a_keys.pub, bob_id: b_keys.pub},
        f"thread:{thread_id}",
        "thread-only secret",
    )
    await relay._dispatch(
        alice,
        pack_json(MsgType.THREAD_MESSAGE_SEND, {
            "thread_id": thread_id, "e2e": envelope,
        }),
    )
    assert alice.last(MsgType.THREAD_MESSAGE_SEND).get("success") is True
    received = bob.last(MsgType.THREAD_MESSAGE_SEND)
    stored = received["message"]["content"]
    assert "thread-only secret" not in stored
    assert _decode(
        json.loads(stored), b_keys, a_keys.pub, bob_id
    ) == "thread-only secret"


@pytest.mark.asyncio
async def test_search_excludes_e2e_messages(env):
    relay, db, alice, bob, channel_id, alice_id, bob_id, a_keys, b_keys = env
    await db.save_message(channel_id, alice_id, "legacy needle")
    envelope = _envelope(
        a_keys,
        alice_id,
        {alice_id: a_keys.pub, bob_id: b_keys.pub},
        f"channel:{channel_id}",
        "encrypted needle",
    )
    await relay._dispatch(
        alice,
        pack_json(MsgType.MESSAGE_SEND, {
            "channel_id": channel_id, "e2e": envelope,
        }),
    )
    results = await db.search_messages("needle", channel_id=channel_id)
    assert [m["content"] for m in results] == ["legacy needle"]
    everything = await db.search_messages("", channel_id=channel_id)
    assert [m["content"] for m in everything] == ["legacy needle"]


@pytest.mark.asyncio
async def test_relay_rejects_e2e_from_unpublished_sender(env):
    relay, db, alice, bob, channel_id, alice_id, bob_id, a_keys, b_keys = env
    carol_id = await db.create_user("carol", "carol@example.com", "h", "s")
    await db.add_member(alice.current_server_id, carol_id)
    carol = FakePeer(carol_id, "carol")
    carol.current_server_id = alice.current_server_id
    carol.current_channel_id = channel_id
    relay.rooms["room"]["carol"] = carol
    relay.channel_peers[channel_id].add(carol_id)
    carol_keys = Identity()
    # Carol deliberately never publishes her keys.
    envelope = _envelope(
        carol_keys,
        carol_id,
        {carol_id: carol_keys.pub, bob_id: b_keys.pub},
        f"channel:{channel_id}",
        "unpublished secret",
    )
    await relay._dispatch(
        carol,
        pack_json(MsgType.MESSAGE_SEND, {
            "channel_id": channel_id, "e2e": envelope,
        }),
    )
    body = carol.last(MsgType.MESSAGE_SEND)
    assert body.get("success") is False
    assert "publish" in body.get("error", "").lower()


@pytest.mark.asyncio
async def test_authorization_middleware_denies_non_member(env):
    relay, db, alice, bob, channel_id, alice_id, bob_id, a_keys, b_keys = env
    outsider_id = await db.create_user("eve", "eve@example.com", "h", "s")
    eve = FakePeer(outsider_id, "eve")
    relay.rooms["room"]["eve"] = eve

    await relay._dispatch(
        eve,
        pack_json(MsgType.MESSAGE_HISTORY, {"channel_id": channel_id}),
    )
    body = eve.last(MsgType.MESSAGE_HISTORY)
    assert body.get("success") is False
    assert body.get("messages") == []
    assert body.get("error") == "not a member of this channel"

    await relay._dispatch(
        eve,
        pack_json(MsgType.THREAD_LIST, {"channel_id": channel_id}),
    )
    body = eve.last(MsgType.THREAD_LIST)
    assert body.get("success") is False
    assert body.get("threads") == []


@pytest.mark.asyncio
async def test_client_rejects_changed_pinned_fingerprint(env):
    from types import SimpleNamespace

    from client.main import ChatClient
    from shared.crypto import identity_fingerprint

    relay, db, alice, bob, channel_id, alice_id, bob_id, a_keys, b_keys = env
    recipient = object.__new__(ChatClient)
    recipient.db_user_id = bob_id
    recipient.identity_priv = b_keys.priv
    recipient.identity_pub = b_keys.pub
    recipient.signing_pub = b_keys.sign_pub
    recipient.user_keys = {}
    recipient.ui_warning = lambda message: None

    envelope = _envelope(
        a_keys,
        alice_id,
        {alice_id: a_keys.pub, bob_id: b_keys.pub},
        f"channel:{channel_id}",
        "pinned message",
    )
    message = {
        "is_e2e": 1,
        "author_id": alice_id,
        "content": json.dumps(envelope),
        "channel_id": channel_id,
    }

    recipient.settings = SimpleNamespace(verified_fingerprints={})
    assert recipient._decode_e2e_message(
        message, expected_context=f"channel:{channel_id}"
    )["content"] == "pinned message"

    good = identity_fingerprint(a_keys.pub, a_keys.sign_pub)
    recipient.settings = SimpleNamespace(
        verified_fingerprints={f"user:{alice_id}": good}
    )
    assert recipient._decode_e2e_message(
        message, expected_context=f"channel:{channel_id}"
    )["content"] == "pinned message"

    recipient.settings = SimpleNamespace(
        verified_fingerprints={f"user:{alice_id}": "00" * 32}
    )
    rejected = recipient._decode_e2e_message(
        message, expected_context=f"channel:{channel_id}"
    )
    assert rejected["content"] == "[unable to decrypt]"
    assert not rejected.get("e2e_verified")
