"""At-rest encryption tests: timestamps, statuses, search, reactions, invites."""

from __future__ import annotations

import os
import sys

import pytest
import pytest_asyncio

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from shared.database import Database  # noqa: E402
from shared.encryption import FieldEncryptor  # noqa: E402


async def _raw(db: Database, sql: str, params: tuple = ()) -> dict:
    cursor = await db.backend.execute(sql, params)
    row = await cursor.fetchone()
    return dict(row) if row else {}


def _looks_plaintext(value: str | None) -> bool:
    if not value:
        return True
    # ISO timestamps, status words, and human-readable names are plaintext.
    return value in {"online", "offline", "idle", "dnd", "pending", "accepted"} or (
        len(value) >= 10 and value[4] == "-" and value[7] == "-"
    )


@pytest_asyncio.fixture
async def db():
    database = Database(":memory:", encryptor=FieldEncryptor(FieldEncryptor.generate_key()))
    await database.connect()
    yield database
    await database.close()


@pytest.mark.asyncio
async def test_timestamps_and_status_are_encrypted(db):
    alice = await db.create_user("alice", "alice@example.com", "hash", "salt")
    row = await _raw(db, "SELECT status, created_at, last_seen FROM users WHERE id = ?", (alice,))
    assert not _looks_plaintext(row["status"])
    assert not _looks_plaintext(row["created_at"])
    assert not _looks_plaintext(row["last_seen"])

    await db.update_user_status(alice, "online")
    row = await _raw(db, "SELECT status, last_seen FROM users WHERE id = ?", (alice,))
    assert not _looks_plaintext(row["status"])
    assert not _looks_plaintext(row["last_seen"])

    server = await db.create_server("Secret Server", alice)
    role = (await db.get_server_roles(server))[0]
    raw_role = await _raw(db, "SELECT name, created_at FROM roles WHERE id = ?", (role["id"],))
    assert not _looks_plaintext(raw_role["name"])
    assert not _looks_plaintext(raw_role["created_at"])

    channels = await db.get_server_channels(server)
    channel = channels[0]["id"]
    message = await db.save_message(channel, alice, "hello world secret")
    raw_msg = await _raw(
        db, "SELECT content, created_at FROM messages WHERE id = ?", (message,)
    )
    assert not _looks_plaintext(raw_msg["content"])
    assert not _looks_plaintext(raw_msg["created_at"])

    # Pinned-message timestamp is encrypted too, but the pin still works.
    assert await db.pin_message(message, alice) is True
    raw_pin = await _raw(
        db, "SELECT pinned_at FROM message_pins WHERE message_id = ?", (message,)
    )
    assert not _looks_plaintext(raw_pin["pinned_at"])
    pins = await db.get_pinned_messages(channel)
    assert pins and pins[0]["content"] == "hello world secret"
    assert pins[0]["pinned_at"]


@pytest.mark.asyncio
async def test_avatar_blob_is_encrypted(db):
    alice = await db.create_user("alice", "alice@example.com", "hash", "salt")
    png = b"\x89PNG\r\n\x1a\nfake-avatar-bytes"
    await db.update_user_profile(alice, avatar_data=png, avatar_mime="image/png")

    row = await _raw(
        db, "SELECT avatar_data FROM user_profiles WHERE user_id = ?", (alice,)
    )
    raw = row["avatar_data"]
    if isinstance(raw, bytes):
        assert not raw.startswith(b"\x89PNG")
        assert raw.startswith(b"enc1:")
    else:
        assert not raw.startswith("\x89PNG")
        assert raw.startswith("enc1:")

    data, mime = await db.get_user_avatar(alice)
    assert data == png
    assert mime == "image/png"


@pytest.mark.asyncio
async def test_keyed_username_lookup(db):
    await db.create_user("Alice", "alice@example.com", "hash", "salt")
    legacy = FieldEncryptor.legacy_lookup_hash("alice")
    row = await _raw(db, "SELECT _username_hash FROM users WHERE id = 1")
    assert row["_username_hash"] != legacy
    found = await db.get_user_by_username("alice")
    assert found is not None
    assert found["username"] == "Alice"


@pytest.mark.asyncio
async def test_encrypted_search(db):
    alice = await db.create_user("alice", "alice@example.com", "hash", "salt")
    server = await db.create_server("Search", alice)
    channel = (await db.get_server_channels(server))[0]["id"]

    await db.save_message(channel, alice, "the quick brown fox")
    await db.save_message(channel, alice, "jumps over the lazy dog")

    assert [m["content"] for m in await db.search_messages("quick", channel_id=channel)] == [
        "the quick brown fox"
    ]
    assert len(await db.search_messages("the", channel_id=channel)) == 2
    assert [m["content"] for m in await db.search_messages("brown fox", channel_id=channel)] == [
        "the quick brown fox"
    ]
    assert await db.search_messages("missing", channel_id=channel) == []


@pytest.mark.asyncio
async def test_encrypted_reactions_add_remove_and_dedupe(db):
    alice = await db.create_user("alice", "alice@example.com", "hash", "salt")
    bob = await db.create_user("bob", "bob@example.com", "hash", "salt")
    server = await db.create_server("Reactions", alice)
    channel = (await db.get_server_channels(server))[0]["id"]
    message = await db.save_message(channel, alice, "react to me")

    await db.add_reaction(message, bob, "👍")
    await db.add_reaction(message, bob, "👍")
    assert await db.get_reactions(message) == {"👍": [str(bob)]}

    row = await _raw(db, "SELECT emoji, emoji_token FROM reactions WHERE message_id = ?", (message,))
    assert not _looks_plaintext(row["emoji"])
    assert row["emoji_token"]

    await db.remove_reaction(message, bob, "👍")
    assert await db.get_reactions(message) == {}


@pytest.mark.asyncio
async def test_encrypted_friends_and_dm_conversations(db):
    alice = await db.create_user("alice", "alice@example.com", "hash", "salt")
    bob = await db.create_user("bob", "bob@example.com", "hash", "salt")

    assert await db.add_friend_request(alice, bob) is True
    assert await db.are_friends(alice, bob) is False
    pending = await db.get_pending_friend_requests(bob)
    assert [p["username"] for p in pending] == ["alice"]
    assert not _looks_plaintext(
        (await _raw(db, "SELECT status FROM friendships LIMIT 1"))["status"]
    )

    assert await db.accept_friend_request(bob, alice) is True
    assert await db.are_friends(alice, bob) is True
    assert [f["username"] for f in await db.get_friends(alice)] == ["bob"]

    await db.save_dm(alice, bob, "hello bob")
    conversations = await db.get_dm_conversations(alice)
    assert conversations[0]["other_username"] == "bob"
    assert conversations[0]["last_message"] == "hello bob"
    assert conversations[0]["last_message_at"]


@pytest.mark.asyncio
async def test_encrypted_invites(db):
    alice = await db.create_user("alice", "alice@example.com", "hash", "salt")
    bob = await db.create_user("bob", "bob@example.com", "hash", "salt")
    server = await db.create_server("Invite", alice)

    invite = await db.create_invite(server, alice)
    raw = await _raw(
        db,
        "SELECT code, code_hash, created_at FROM server_invites WHERE id = ?",
        (invite["id"],),
    )
    assert not _looks_plaintext(raw["code"])
    assert raw["code_hash"]
    assert not _looks_plaintext(raw["created_at"])

    joined = await db.join_by_invite(invite["code"], bob)
    assert joined["success"] is True
    assert await db.is_member(server, bob)

    listed = await db.list_invites(server)
    assert listed and listed[0]["code"] == invite["code"]


@pytest.mark.asyncio
async def test_wrong_key_is_rejected(tmp_path):
    path = tmp_path / "encrypted.db"
    key = FieldEncryptor.generate_key()

    first = Database(str(path), encryptor=FieldEncryptor(key))
    await first.connect()
    await first.create_user("alice", "alice@example.com", "hash", "salt")
    # Simulate an upgrade from a version that predates the key-check marker.
    await first.backend.execute("DELETE FROM meta WHERE key = 'key_check'")
    await first.backend.commit()
    await first.close()

    wrong = Database(str(path), encryptor=FieldEncryptor(FieldEncryptor.generate_key()))
    with pytest.raises(RuntimeError):
        await wrong.connect()
    await wrong.close()

    # Opening with the right key restores the marker, and a later wrong key
    # is still rejected by the marker check.
    good = Database(str(path), encryptor=FieldEncryptor(key))
    await good.connect()
    await good.close()

    wrong_again = Database(
        str(path), encryptor=FieldEncryptor(FieldEncryptor.generate_key())
    )
    with pytest.raises(RuntimeError):
        await wrong_again.connect()
    await wrong_again.close()


@pytest.mark.asyncio
async def test_legacy_plaintext_database_is_migrated(tmp_path):
    path = tmp_path / "legacy.db"
    key = FieldEncryptor.generate_key()

    # Phase 1: old-style database with encryption disabled/plaintext fields.
    legacy = Database(str(path))
    await legacy.connect()
    alice = await legacy.create_user("alice", "alice@example.com", "hash", "salt")
    bob = await legacy.create_user("bob", "bob@example.com", "hash", "salt")
    server = await legacy.create_server("Legacy", alice)
    channel = (await legacy.get_server_channels(server))[0]["id"]
    message = await legacy.save_message(channel, alice, "legacy message")
    invite = await legacy.create_invite(server, alice)
    await legacy.add_reaction(message, bob, "🎉")
    await legacy.add_friend_request(alice, bob)
    await legacy.update_user_profile(
        alice, avatar_data=b"legacy-avatar", avatar_mime="image/png"
    )
    await legacy.close()

    # Phase 2: reopen with encryption; the startup migration must rewrite the
    # legacy timestamps/statuses/names and rebuild the lookup/search indexes.
    migrated = Database(str(path), encryptor=FieldEncryptor(key))
    await migrated.connect()
    try:
        user = await migrated.get_user_by_username("alice")
        assert user is not None
        assert user["status"] in {"offline", "online"}

        raw_user = await _raw(
            migrated, "SELECT status, created_at FROM users WHERE id = ?", (alice,)
        )
        assert not _looks_plaintext(raw_user["status"])
        assert not _looks_plaintext(raw_user["created_at"])

        raw_msg = await _raw(
            migrated, "SELECT content, created_at FROM messages WHERE id = ?", (message,)
        )
        assert not _looks_plaintext(raw_msg["content"])
        assert not _looks_plaintext(raw_msg["created_at"])

        assert [m["content"] for m in await migrated.search_messages("legacy", channel_id=channel)] == [
            "legacy message"
        ]
        assert await migrated.get_reactions(message) == {"🎉": [str(bob)]}

        raw_invite = await _raw(
            migrated,
            "SELECT code, code_hash FROM server_invites WHERE id = ?",
            (invite["id"],),
        )
        assert not _looks_plaintext(raw_invite["code"])
        assert raw_invite["code_hash"]
        assert (await migrated.join_by_invite(invite["code"], bob))["success"] is True

        raw_avatar = await _raw(
            migrated,
            "SELECT avatar_data FROM user_profiles WHERE user_id = ?",
            (alice,),
        )
        avatar_value = raw_avatar["avatar_data"]
        assert (
            avatar_value.startswith(b"enc1:")
            if isinstance(avatar_value, bytes)
            else avatar_value.startswith("enc1:")
        )
        data, mime = await migrated.get_user_avatar(alice)
        assert data == b"legacy-avatar"
        assert mime == "image/png"
    finally:
        await migrated.close()
