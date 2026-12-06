"""Authorization regression tests for the relay.

These tests drive the real ``Relay._dispatch`` path with lightweight fake
peers, so they exercise the same checks the server uses in production.
"""

from __future__ import annotations

import os
import sys

import pytest
import pytest_asyncio

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from server.relay import Peer, Relay  # noqa: E402
from shared.database import DEFAULT_EVERYONE_PERMISSIONS, Database  # noqa: E402
from shared.encryption import FieldEncryptor  # noqa: E402
from shared.protocol import MsgType, pack_json, unpack_json  # noqa: E402


class FakePeer(Peer):
    """A peer that records outgoing packets instead of using a socket."""

    def __init__(self, user_id: int, display: str) -> None:
        self.user_id = str(user_id)
        self.db_user_id = user_id
        self.display = display
        self.room = "test"
        self.token = ""
        self.current_server_id = 0
        self.current_channel_id = 0
        self.identity_pub = b""
        self.out: list[tuple[MsgType, dict]] = []

    async def send(self, packet) -> None:  # type: ignore[override]
        self.out.append((packet.type, unpack_json(packet.payload)))

    def last(self, msg_type: MsgType) -> dict:
        for typ, body in reversed(self.out):
            if typ == msg_type:
                return body
        return {}


class Env:
    def __init__(self, db: Database, relay: Relay, alice: FakePeer, bob: FakePeer):
        self.db = db
        self.relay = relay
        self.alice = alice
        self.bob = bob
        self.server_id = 0
        self.channel_id = 0


async def _make_env(encrypt: bool = False) -> Env:
    encryptor = FieldEncryptor(FieldEncryptor.generate_key()) if encrypt else None
    db = Database(":memory:", encryptor=encryptor)
    await db.connect()
    relay = Relay(db)
    alice_id = await db.create_user("alice", "alice@example.com", "hash", "salt")
    bob_id = await db.create_user("bob", "bob@example.com", "hash", "salt")
    await db.update_user_status(alice_id, "online")
    await db.update_user_status(bob_id, "online")
    return Env(db, relay, FakePeer(alice_id, "alice"), FakePeer(bob_id, "bob"))


async def _create_server(env: Env) -> None:
    await env.relay._dispatch(env.alice, pack_json(MsgType.SERVER_CREATE, {"name": "secret"}))
    env.server_id = env.alice.last(MsgType.SERVER_CREATE)["server"]["id"]
    await env.relay._dispatch(
        env.alice, pack_json(MsgType.CHANNEL_LIST, {"server_id": env.server_id})
    )
    env.channel_id = env.alice.last(MsgType.CHANNEL_LIST)["channels"][0]["id"]


@pytest_asyncio.fixture
async def env():
    e = await _make_env()
    await _create_server(e)
    yield e
    await e.db.close()


@pytest_asyncio.fixture
async def encrypted_env():
    e = await _make_env(encrypt=True)
    await _create_server(e)
    yield e
    await e.db.close()


@pytest.mark.asyncio
async def test_default_everyone_role_has_no_admin(env):
    roles = await env.db.get_server_roles(env.server_id)
    everyone = next(r for r in roles if r["name"] == "@everyone")
    assert everyone["permissions"] == DEFAULT_EVERYONE_PERMISSIONS
    assert not (everyone["permissions"] & 0x00000008)  # ADMINISTRATOR


@pytest.mark.asyncio
async def test_non_member_cannot_join_channel_or_get_key(env):
    await env.relay._dispatch(
        env.bob, pack_json(MsgType.CHANNEL_JOIN, {"channel_id": env.channel_id})
    )
    body = env.bob.last(MsgType.CHANNEL_JOIN)
    assert body.get("success") is False
    assert not body.get("encryption_key")


@pytest.mark.asyncio
async def test_non_member_search_is_denied(env):
    await env.relay._dispatch(
        env.alice,
        pack_json(MsgType.MESSAGE_SEND, {"channel_id": env.channel_id, "content": "top secret"}),
    )
    await env.relay._dispatch(
        env.bob,
        pack_json(MsgType.SEARCH_MESSAGES, {"query": "secret", "server_id": env.server_id}),
    )
    body = env.bob.last(MsgType.SEARCH_RESULTS)
    assert body.get("success") is False
    assert body.get("messages", []) == []


@pytest.mark.asyncio
async def test_global_search_without_context_is_denied(env):
    await env.relay._dispatch(
        env.bob, pack_json(MsgType.SEARCH_MESSAGES, {"query": "anything"})
    )
    body = env.bob.last(MsgType.SEARCH_RESULTS)
    assert body.get("success") is False


@pytest.mark.asyncio
async def test_non_member_cannot_create_thread(env):
    await env.relay._dispatch(
        env.bob,
        pack_json(MsgType.THREAD_CREATE, {"channel_id": env.channel_id, "name": "evil"}),
    )
    body = env.bob.last(MsgType.THREAD_CREATE)
    assert body.get("success") is False


@pytest.mark.asyncio
async def test_non_member_cannot_create_invite(env):
    await env.relay._dispatch(
        env.bob, pack_json(MsgType.INVITE_CREATE, {"server_id": env.server_id})
    )
    body = env.bob.last(MsgType.INVITE_CREATE)
    assert body.get("success") is False
    assert not body.get("code")


@pytest.mark.asyncio
async def test_banned_user_cannot_rejoin_with_invite(env):
    await env.relay._dispatch(
        env.alice, pack_json(MsgType.INVITE_CREATE, {"server_id": env.server_id})
    )
    code = env.alice.last(MsgType.INVITE_CREATE)["code"]

    await env.relay._dispatch(env.bob, pack_json(MsgType.INVITE_JOIN, {"code": code}))
    assert env.bob.last(MsgType.INVITE_JOIN).get("success") is True

    await env.relay._dispatch(
        env.alice,
        pack_json(MsgType.MEMBER_BAN, {
            "server_id": env.server_id,
            "target_id": env.bob.db_user_id,
            "reason": "spam",
        }),
    )
    assert env.alice.last(MsgType.MEMBER_BAN).get("success") is True
    assert await env.db.is_banned(env.server_id, env.bob.db_user_id)

    await env.relay._dispatch(env.bob, pack_json(MsgType.INVITE_JOIN, {"code": code}))
    assert env.bob.last(MsgType.INVITE_JOIN).get("success") is False
    assert not await env.db.is_member(env.server_id, env.bob.db_user_id)


@pytest.mark.asyncio
async def test_auth_throttle(env):
    for _ in range(10):
        assert env.relay._auth_throttled(env.alice) is False
    assert env.relay._auth_throttled(env.alice) is True


@pytest.mark.asyncio
async def test_server_attachment_cap(env):
    env.relay.max_attachment_bytes = 32

    big = {
        "type": "file", "name": "big.bin", "mime": "application/octet-stream",
        "data": "A" * 100, "size": 10, "encrypted": False,
    }
    await env.relay._dispatch(
        env.alice,
        pack_json(MsgType.MESSAGE_SEND, {
            "channel_id": env.channel_id, "content": "too big",
            "attachments": [big],
        }),
    )
    rejected = env.alice.last(MsgType.MESSAGE_SEND)
    assert rejected.get("success") is False
    assert "attachment too large" in rejected.get("error", "")

    small = {
        "type": "file", "name": "small.bin", "mime": "application/octet-stream",
        "data": "A" * 40, "size": 10, "encrypted": False,
    }
    await env.relay._dispatch(
        env.alice,
        pack_json(MsgType.MESSAGE_SEND, {
            "channel_id": env.channel_id, "content": "small enough",
            "attachments": [small],
        }),
    )
    assert env.alice.last(MsgType.MESSAGE_SEND).get("success") is True


@pytest.mark.asyncio
async def test_member_can_pin_and_unpin(env):
    await env.relay._dispatch(
        env.alice,
        pack_json(MsgType.MESSAGE_SEND, {"channel_id": env.channel_id, "content": "pin me"}),
    )
    message_id = env.alice.last(MsgType.MESSAGE_SEND)["message"]["id"]

    await env.relay._dispatch(env.alice, pack_json(MsgType.MSG_PIN, {"message_id": message_id}))
    assert env.alice.last(MsgType.MSG_PIN).get("success") is True

    await env.relay._dispatch(env.alice, pack_json(MsgType.MSG_UNPIN, {"message_id": message_id}))
    assert env.alice.last(MsgType.MSG_UNPIN).get("success") is True


@pytest.mark.asyncio
async def test_legacy_everyone_mask_is_migrated(encrypted_env):
    env = encrypted_env
    roles = await env.db.get_server_roles(env.server_id)
    everyone = next(r for r in roles if r["name"] == "@everyone")

    # Simulate a database created by an older build.
    await env.db.backend.execute(
        "UPDATE roles SET permissions = ? WHERE id = ?",
        (104324665, everyone["id"]),
    )
    await env.db.backend.commit()

    await env.db._migrate_everyone_permissions()

    roles = await env.db.get_server_roles(env.server_id)
    everyone = next(r for r in roles if r["name"] == "@everyone")
    assert everyone["permissions"] == DEFAULT_EVERYONE_PERMISSIONS


@pytest.mark.asyncio
async def test_everyone_assigned_with_encryption_enabled(encrypted_env):
    env = encrypted_env
    await env.relay._dispatch(
        env.alice, pack_json(MsgType.INVITE_CREATE, {"server_id": env.server_id})
    )
    code = env.alice.last(MsgType.INVITE_CREATE)["code"]
    await env.relay._dispatch(env.bob, pack_json(MsgType.INVITE_JOIN, {"code": code}))
    assert env.bob.last(MsgType.INVITE_JOIN).get("success") is True

    roles = await env.db.get_user_roles(env.bob.db_user_id, env.server_id)
    assert any(r["name"] == "@everyone" for r in roles)


@pytest.mark.asyncio
async def test_encrypted_relay_search_reactions_and_pins(encrypted_env):
    env = encrypted_env
    await env.relay._dispatch(
        env.alice,
        pack_json(MsgType.MESSAGE_SEND, {
            "channel_id": env.channel_id,
            "content": "secret fox",
        }),
    )
    sent = env.alice.last(MsgType.MESSAGE_SEND)
    assert sent.get("success") is True
    message_id = sent["message"]["id"]

    await env.relay._dispatch(
        env.alice,
        pack_json(MsgType.SEARCH_MESSAGES, {
            "query": "secret",
            "channel_id": env.channel_id,
        }),
    )
    results = env.alice.last(MsgType.SEARCH_RESULTS)
    assert results.get("success") is True
    assert [m["content"] for m in results["messages"]] == ["secret fox"]

    await env.relay._dispatch(
        env.alice,
        pack_json(MsgType.MESSAGE_REACTION_ADD, {
            "message_id": message_id,
            "emoji": "🔥",
        }),
    )
    assert env.alice.last(MsgType.MESSAGE_REACTION_ADD).get("success") is True
    assert await env.db.get_reactions(message_id) == {
        "🔥": [str(env.alice.db_user_id)]
    }

    await env.relay._dispatch(
        env.alice, pack_json(MsgType.MSG_PIN, {"message_id": message_id})
    )
    assert env.alice.last(MsgType.MSG_PIN).get("success") is True
