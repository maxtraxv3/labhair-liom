"""Optional PostgreSQL integration test.

Run against a disposable database by setting LABHAIR_TEST_PG_URL, e.g.:

    LABHAIR_TEST_PG_URL=postgresql://user@127.0.0.1:5432/labhair_test \
        .venv/bin/python -m pytest tests/test_postgres.py -q
"""

from __future__ import annotations

import os
import secrets
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from shared.database import Database  # noqa: E402
from shared.encryption import FieldEncryptor  # noqa: E402

PG_URL = os.environ.get("LABHAIR_TEST_PG_URL", "")
pytestmark = pytest.mark.skipif(
    not PG_URL, reason="set LABHAIR_TEST_PG_URL to run PostgreSQL tests"
)


@pytest.mark.asyncio
async def test_postgres_encrypted_roundtrip():
    # Fixed test key so repeated runs against the same disposable database
    # pass the key-check marker.
    test_key = b"pg-test-key-" + b"0" * 20
    db = Database(PG_URL, encryptor=FieldEncryptor(test_key))
    await db.connect()
    suffix = secrets.token_hex(4)
    try:
        alice = await db.create_user(f"alice_{suffix}", f"alice_{suffix}@example.com", "h", "s")
        bob = await db.create_user(f"bob_{suffix}", f"bob_{suffix}@example.com", "h", "s")
        assert (await db.get_user_by_username(f"alice_{suffix}"))["id"] == alice

        server = await db.create_server(f"PG {suffix}", alice)
        channel = (await db.get_server_channels(server))[0]["id"]
        message = await db.save_message(channel, alice, "postgres search value")
        assert [m["content"] for m in await db.search_messages(
            "search", channel_id=channel
        )] == ["postgres search value"]

        await db.add_reaction(message, bob, "🔥")
        assert await db.get_reactions(message) == {"🔥": [str(bob)]}
        await db.remove_reaction(message, bob, "🔥")
        assert await db.get_reactions(message) == {}

        invite = await db.create_invite(server, alice)
        assert (await db.join_by_invite(invite["code"], bob))["success"] is True

        assert await db.add_friend_request(alice, bob) is True
        assert await db.accept_friend_request(bob, alice) is True
        assert await db.are_friends(alice, bob) is True

        await db.save_dm(alice, bob, "hi from postgres")
        conversations = await db.get_dm_conversations(alice)
        assert conversations[0]["last_message"] == "hi from postgres"

        assert await db.pin_message(message, alice) is True
        pins = await db.get_pinned_messages(channel)
        assert pins[0]["content"] == "postgres search value"
        assert pins[0]["pinned_at"]
    finally:
        await db.close()
