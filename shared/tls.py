"""TLS helpers for Labhair-liom.

Two trust modes:

* If the relay presents a certificate that chains to a system CA, normal
  hostname verification is used.
* Self-hosted relays usually use a self-signed certificate.  Those are handled
  with trust-on-first-use (TOFU): the SHA-256 fingerprint is stored in
  ``known_hosts.json`` and every later connection must match.  A changed
  certificate aborts the connection unless the operator supplies the new
  fingerprint explicitly (``--tls-fingerprint``).

``no_verify=True`` is an explicit, last-resort downgrade: it encrypts the link
but does not authenticate the peer.  It never writes a pin.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import ssl
import time
from pathlib import Path
from typing import Optional

from shared.settings import config_dir

log = logging.getLogger("tls")


class TrustStore:
    """Persistent host → certificate SHA-256 pin map."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else config_dir() / "known_hosts.json"
        self._data: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        try:
            if self.path.exists():
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self._data = loaded
        except Exception:
            self._data = {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps(self._data, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    @staticmethod
    def fingerprint(cert_der: bytes) -> str:
        return hashlib.sha256(cert_der).hexdigest()

    @staticmethod
    def _key(host: str, port: int) -> str:
        return f"{host.lower()}:{int(port)}"

    def get(self, host: str, port: int) -> Optional[str]:
        entry = self._data.get(self._key(host, port))
        if isinstance(entry, dict):
            value = entry.get("sha256")
            return str(value).lower() if value else None
        return None

    def pin(
        self,
        host: str,
        port: int,
        fingerprint: str,
        *,
        allow_new: bool = True,
        overwrite: bool = False,
    ) -> tuple[bool, str]:
        """Store or check a certificate fingerprint.

        Returns ``(ok, reason)``.  ``reason`` is safe to show to the user.
        """
        fingerprint = fingerprint.lower()
        key = self._key(host, port)
        current = self._data.get(key)
        current_fp = (
            str(current.get("sha256", "")).lower()
            if isinstance(current, dict)
            else ""
        )

        if current_fp == fingerprint:
            return True, "certificate already pinned"
        if current_fp and not overwrite:
            return False, (
                f"TLS certificate for {key} changed "
                f"(pinned {current_fp[:16]}…, received {fingerprint[:16]}…). "
                "If this is expected, reconnect with --tls-fingerprint "
                f"{fingerprint} after verifying the new certificate."
            )
        if not current_fp and not allow_new:
            return False, (
                f"No pinned TLS certificate for {key}. "
                f"Pass --tls-fingerprint {fingerprint} after verifying it."
            )

        self._data[key] = {
            "sha256": fingerprint,
            "first_seen": int(time.time()),
        }
        self._save()
        return True, "pinned new certificate" if not current_fp else "updated pin"

    def forget(self, host: str, port: int) -> bool:
        key = self._key(host, port)
        if key in self._data:
            del self._data[key]
            self._save()
            return True
        return False


def build_ssl_context(no_verify: bool = False) -> ssl.SSLContext:
    """Build a client context.

    ``no_verify`` is intentionally explicit and should only be used when the
    caller understands that the relay is not authenticated.
    """
    if no_verify:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    else:
        ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


async def _connect(
    host: str,
    port: int,
    ctx: ssl.SSLContext,
    *,
    sock=None,
    server_hostname: str | None = None,
):
    if sock is not None:
        return await asyncio.open_connection(
            sock=sock,
            ssl=ctx,
            server_hostname=server_hostname or host,
        )
    kwargs = {"ssl": ctx}
    if server_hostname:
        kwargs["server_hostname"] = server_hostname
    return await asyncio.open_connection(host, port, **kwargs)


async def open_connection(
    host: str,
    port: int,
    *,
    sock=None,
    no_verify: bool = False,
    expected_fingerprint: str | None = None,
    trust_store: TrustStore | None = None,
    allow_new_pin: bool = True,
    server_hostname: str | None = None,
):
    """Open a TLS connection with CA verification or TOFU pinning.

    Returns ``(reader, writer)``.  The caller must not send credentials until
    this function returns successfully.
    """
    if no_verify:
        log.warning(
            "TLS verification disabled for %s:%s — the relay is encrypted but "
            "not authenticated",
            host,
            port,
        )
        return await _connect(host, port, build_ssl_context(True), sock=sock,
                              server_hostname=server_hostname)

    expected = (expected_fingerprint or "").lower().replace(":", "").strip()

    # A connected proxy socket cannot be re-used for a second handshake, and
    # .onion certificates are normally self-signed, so go straight to TOFU.
    if sock is None:
        try:
            reader, writer = await _connect(
                host, port, build_ssl_context(False), server_hostname=server_hostname
            )
        except ssl.SSLCertVerificationError as exc:
            log.info(
                "CA verification failed for %s:%s (%s); trying TOFU pinning",
                host,
                port,
                exc.verify_message or exc,
            )
        else:
            if expected:
                ssl_obj = writer.get_extra_info("ssl_object")
                cert_der = ssl_obj.getpeercert(binary_form=True) if ssl_obj else None
                fingerprint = TrustStore.fingerprint(cert_der or b"")
                if fingerprint != expected:
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except Exception:
                        pass
                    raise ssl.SSLError(
                        f"TLS fingerprint mismatch for {host}:{port}: "
                        f"expected {expected[:16]}…, received {fingerprint[:16]}…"
                    )
            return reader, writer

    reader, writer = await _connect(
        host, port, build_ssl_context(True), sock=sock, server_hostname=server_hostname
    )
    try:
        ssl_obj = writer.get_extra_info("ssl_object")
        cert_der = ssl_obj.getpeercert(binary_form=True) if ssl_obj else None
        if not cert_der:
            raise ssl.SSLError("relay did not present a TLS certificate")

        fingerprint = TrustStore.fingerprint(cert_der)
        if expected and fingerprint != expected:
            raise ssl.SSLError(
                f"TLS fingerprint mismatch for {host}:{port}: "
                f"expected {expected[:16]}…, received {fingerprint[:16]}…"
            )

        store = trust_store or TrustStore()
        ok, reason = store.pin(
            host,
            port,
            fingerprint,
            allow_new=allow_new_pin,
            overwrite=bool(expected),
        )
        if not ok:
            raise ssl.SSLError(reason)
        if reason == "pinned new certificate":
            log.warning(
                "Pinned new TLS certificate for %s:%s (SHA-256 %s). "
                "Verify this fingerprint out of band if the relay is shared.",
                host,
                port,
                fingerprint,
            )
        return reader, writer
    except Exception:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        raise
