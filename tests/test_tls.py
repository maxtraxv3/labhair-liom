"""TLS trust tests: system CA loading, TOFU pinning, and pin mismatches."""

from __future__ import annotations

import asyncio
import os
import ssl
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from server.relay import _create_server_ssl_context, _generate_self_signed_cert  # noqa: E402
from shared.tls import TrustStore, build_ssl_context, open_connection  # noqa: E402


async def _start_echo_server(ctx: ssl.SSLContext):
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            data = await reader.read(64)
            if data:
                writer.write(data)
                await writer.drain()
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=ctx)
    port = server.sockets[0].getsockname()[1]
    return server, port


def _make_cert(tmp_path):
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    _generate_self_signed_cert(str(cert), str(key))
    return _create_server_ssl_context(str(cert), str(key))


def test_system_ca_store_is_loaded():
    ctx = build_ssl_context(no_verify=False)
    stats = ctx.cert_store_stats()
    assert stats["x509_ca"] > 0
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True


def test_pin_mismatch_is_rejected(tmp_path):
    store = TrustStore(tmp_path / "known_hosts.json")
    ok, reason = store.pin("example.test", 9473, "aa" * 32)
    assert ok
    assert store.get("example.test", 9473) == "aa" * 32

    ok, reason = store.pin("example.test", 9473, "bb" * 32)
    assert not ok
    assert "changed" in reason.lower()

    # An explicit new fingerprint is the documented recovery path.
    ok, reason = store.pin("example.test", 9473, "bb" * 32, overwrite=True)
    assert ok
    assert store.get("example.test", 9473) == "bb" * 32


@pytest.mark.asyncio
async def test_self_signed_certificate_is_pinned(tmp_path):
    ctx = _make_cert(tmp_path)
    server, port = await _start_echo_server(ctx)
    store = TrustStore(tmp_path / "known_hosts.json")
    try:
        reader, writer = await open_connection(
            "127.0.0.1", port, trust_store=store
        )
        writer.write(b"ping")
        await writer.drain()
        assert await reader.read(4) == b"ping"
        writer.close()
        await writer.wait_closed()

        pinned = store.get("127.0.0.1", port)
        assert pinned is not None
        assert len(pinned) == 64

        # Second connect reuses the stored pin.
        reader, writer = await open_connection(
            "127.0.0.1", port, trust_store=store
        )
        writer.close()
        await writer.wait_closed()
        assert store.get("127.0.0.1", port) == pinned
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_changed_certificate_is_rejected(tmp_path):
    ctx = _make_cert(tmp_path)
    server, port = await _start_echo_server(ctx)
    store = TrustStore(tmp_path / "known_hosts.json")
    try:
        # Pre-pin a fingerprint that does not match the server certificate.
        ok, _ = store.pin("127.0.0.1", port, "00" * 32)
        assert ok
        with pytest.raises(ssl.SSLError):
            await open_connection("127.0.0.1", port, trust_store=store)
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_no_verify_does_not_pin(tmp_path):
    ctx = _make_cert(tmp_path)
    server, port = await _start_echo_server(ctx)
    store = TrustStore(tmp_path / "known_hosts.json")
    try:
        reader, writer = await open_connection(
            "127.0.0.1", port, no_verify=True, trust_store=store
        )
        writer.close()
        await writer.wait_closed()
        assert store.get("127.0.0.1", port) is None
    finally:
        server.close()
        await server.wait_closed()
