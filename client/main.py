#!/usr/bin/env python3
"""Headless client backend for the Labhair-liom desktop UI and Android app.

The interactive terminal client has been removed.  `ChatClient` is the shared
networking/state layer used by `client/gui_flet.py` and `client/android_app`.
Running this module directly launches the Flet desktop UI.
"""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import queue
import ssl
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from typing import TYPE_CHECKING, Callable

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from shared.adpcm import SAMPLE_RATE
from shared.settings import Settings, config_dir
from shared.crypto import (
    SessionKeys,
    b64,
    b64d,
    decrypt_server_payload,
    derive_session,
    encrypt_server_payload,
    identity_fingerprint,
    new_ephemeral,
    sign_identity,
    sign_key_exchange,
    sign_server_envelope,
    unwrap_message_key,
    verify_identity,
    verify_key_exchange,
    verify_server_envelope,
    wrap_message_key,
)
from shared.identity import (
    export_identity_backup,
    load_identity_backup,
    load_or_create_identity,
    save_identity_file,
    public_ed25519,
    public_x25519,
)
from shared.protocol import (
    MAX_PAYLOAD,
    FrameReader,
    MsgType,
    Packet,
    pack_json,
    unpack_json,
)
from shared.image_share import (
    ImageMessage,
    load_and_convert,
    pack_image_payload,
    unpack_image_payload,
    save_received_image,
    format_image_info,
    format_image_preview,
    DEFAULT_QUALITY,
)
from shared.file_share import (
    FileMessage,
    make_file_id,
    pack_file_payload,
    unpack_file_payload,
    save_received_file,
    format_file_info,
    MAX_FILE_SIZE,
)
from shared.privacy import inspect_file, neutral_filename, sanitize_image
from shared.tls import TrustStore, open_connection as open_tls_connection

if TYPE_CHECKING:
    from client.audio_io import VoiceEngine
    from client.video_io import VideoEngine

log = logging.getLogger("client")


class ChatClient:
    AVATAR_MAX_SIZE = 8 * 1024 * 1024  # 8MB
    AVATAR_MIN_DIM = 16
    AVATAR_TARGET_SIZE = 32  # resize to this
    AVATAR_MIME_TYPES = {"image/png", "image/jpeg", "image/gif"}

    def __init__(
        self,
        host: str,
        port: int,
        room: str,
        user_id: str,
        display: str,
        voice: bool,
        video: bool,
        screen: bool,
        cam: int,
        monitor: int,
        ascii_w: int,
        ascii_h: int,
        ascii_fps: int,
        screen_w: int,
        screen_h: int,
        screen_fps: int,
        mode: int,
        pixel: bool,
        auto_show_screen: bool = False,
        want_viewer: bool = False,
        tor_proxy: str = "",
        upnp: bool = False,
        tls: bool = False,
        tls_no_verify: bool = False,
        tls_fingerprint: str = "",
        identity_path: str = "",
    ) -> None:
        self.host = host
        self.port = port
        self.room = room
        self.user_id = user_id
        self.display = display
        self.want_voice = voice
        self.want_video = video
        self.want_screen = screen
        self.want_viewer = want_viewer
        self.cam = cam
        self.monitor = monitor
        self.ascii_w = ascii_w
        self.ascii_h = ascii_h
        self.ascii_fps = ascii_fps
        self.screen_w = screen_w
        self.screen_h = screen_h
        self.screen_fps = screen_fps
        self.mode = mode
        self.pixel = pixel
        self.auto_show_screen = auto_show_screen
        self.tor_proxy = tor_proxy
        self.upnp = upnp
        self.tls = tls
        self.tls_no_verify = tls_no_verify
        self.tls_fingerprint = tls_fingerprint
        self.identity_path = identity_path
        self._trust_store = TrustStore()
        self._upnp_mapping = None
        self._received_images: dict[str, tuple[ImageMessage, bytes, str]] = {}  # id → (meta, webp, preview)
        self._received_files: dict[str, tuple[FileMessage, bytes]] = {}  # id → (meta, file_bytes)
        self._last_invites: list[dict] = []  # invite list for current server
        self._input_device: int | None = None
        self._output_device: int | None = None
        self.settings = Settings()
        # Apply saved device settings
        if self.settings.input_device is not None:
            self._input_device = self.settings.input_device
        if self.settings.output_device is not None:
            self._output_device = self.settings.output_device
        # Apply saved camera/monitor settings
        self.cam = self.settings.camera_index
        self.monitor = self.settings.screen_monitor

        (
            self.identity_priv,
            self.identity_pub,
            self.signing_priv,
            self.signing_pub,
        ) = load_or_create_identity(identity_path or None)
        self.identity_sig = sign_identity(self.signing_priv, self.identity_pub)
        self.eph_priv: X25519PrivateKey | None = None
        self.eph_pub: bytes = b""

        self.sessions: dict[str, SessionKeys] = {}
        self._seen_sessions: set[str] = set()
        self.peer_identity: dict[str, bytes] = {}
        self.peer_signing: dict[str, bytes] = {}
        self.peer_display: dict[str, str] = {}
        self.verified_peers: set[str] = set()
        self.pending_eph: dict[str, bytes] = {}  # peer → their eph pub awaiting ours

        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self.loop: asyncio.AbstractEventLoop | None = None

        self.voice: VoiceEngine | None = None
        self.video: VideoEngine | None = None
        self._stop = asyncio.Event()
        self.voice_active_peers: dict[str, bool] = {}
        self.voice_is_active: bool = False
        self.screen_active_peers: dict[str, bool] = {}  # peer uid -> streaming screen
        self.camera_active_peers: dict[str, bool] = {}  # peer uid -> camera on
        self.on_streaming_update: Callable[[], None] | None = None  # fires on screen/camera presence change
        self._speaking_users: dict[str, bool] = {}  # user_id -> currently speaking
        self.on_speaking_update: Callable[[str, bool], None] | None = None  # fires(user_id, speaking)
        self._gui_queue: queue.Queue | None = None  # set by GUI
        self._gui_mode: bool = False
        self.on_status: Callable[[str], None] | None = None
        self._channel_keys: dict[int, bytes] = {}  # channel_id → AES-256 key bytes
        self.max_attachment_bytes: int = 0  # 0 = server imposes no app-level cap
        self.user_keys: dict[int, dict] = {}  # account id → public E2E keys
        self._key_fetched: dict[int, float] = {}
        self._key_waiters: dict[int, list[asyncio.Future]] = {}
        self._thread_members: dict[int, list[int]] = {}
        self._thread_member_waiters: dict[int, list[asyncio.Future]] = {}
        self.server_e2e: bool = True

        # Auth state
        self.auth_token: str = ""
        self.db_user_id: int = 0
        self.authenticated: bool = False

        # Server/channel navigation state
        self.current_server_id: int = 0
        self.current_channel_id: int = 0
        self.servers: list[dict] = []
        self.channels: list[dict] = []
        self.members: list[dict] = []
        self.current_dm_user_id: int = 0  # >0 when viewing a DM conversation

        # Callbacks for GUI refresh (set by GUI)
        self.on_servers_updated: Callable[[], None] | None = None
        self.on_channels_updated: Callable[[], None] | None = None
        self.on_members_updated: Callable[[], None] | None = None
        self.on_messages_updated: Callable[[list[dict]], None] | None = None
        self.on_message_received: Callable[[dict], None] | None = None
        self.on_voice_members_update: Callable[[int, list[dict]], None] | None = None
        self.on_dm_updated: Callable[[list[dict]], None] | None = None
        self.on_dm_conversations: Callable[[list[dict]], None] | None = None
        self.on_dm_message: Callable[[dict], None] | None = None
        self.on_dm_unread: Callable[[int], None] | None = None
        self.on_dm_ignore_result: Callable[[int, bool], None] | None = None
        self.on_friends_updated: Callable[[list[dict]], None] | None = None
        self.on_friend_requests_updated: Callable[[list[dict]], None] | None = None
        self.on_settings_updated: Callable[[dict], None] | None = None
        self.on_reaction_updated: Callable[[dict], None] | None = None
        self.on_threads_updated: Callable[[], None] | None = None
        self.on_thread_list: Callable[[list[dict]], None] | None = None
        self.on_search_results: Callable[[list[dict]], None] | None = None
        self.on_auth_success: Callable[[dict], None] | None = None
        self.on_auth_error: Callable[[dict], None] | None = None
        self.on_local_video_frame: Callable[[bytes, str, str], None] | None = None
        self.on_remote_video_frame: Callable[[bytes, str, str], None] | None = None
        self._dm_conversations: list[dict] = []
        self.dm_unread_total: int = 0
        self.friend_request_count: int = 0
        self.auto_ignore_dm: bool = False
        self.settings_loaded: bool = False

    def _emit_dm_unread(self) -> None:
        """Notify the GUI of the combined unread badge count (DMs + friend reqs)."""
        if self.on_dm_unread:
            self.on_dm_unread(self.dm_unread_total + self.friend_request_count)

    # --- UI helpers ----------------------------------------------------------

    def ui(self, msg: str) -> None:
        if self._gui_queue is not None:
            self._gui_queue.put(("ui", (msg,), {}))
            return
        log.debug("%s", msg)

    def ui_status(self, msg: str) -> None:
        if self.on_status:
            try:
                self.on_status(msg)
            except Exception:
                pass
        if self._gui_queue is not None:
            self._gui_queue.put(("ui_status", (msg,), {}))
            return
        self.ui(f"* {msg}")

    def ui_sys(self, msg: str) -> None:
        if self._gui_queue is not None:
            self._gui_queue.put(("ui_sys", (msg,), {}))
            return
        self.ui(f"* {msg}")

    def ui_warning(self, msg: str) -> None:
        if self.on_status:
            try:
                self.on_status(f"Warning: {msg}")
            except Exception:
                pass
        if self._gui_queue is not None:
            self._gui_queue.put(("ui_warning", (msg,), {}))
            return
        self.ui(f"WARNING: {msg}")

    def ui_typing(self, username: str) -> None:
        if self._gui_queue is not None:
            self._gui_queue.put(("ui_typing", (username,), {}))
            return

    def ui_chat(self, who: str, text: str, mentioned: bool = False) -> None:
        if self._gui_queue is not None:
            self._gui_queue.put(("ui_chat", (who, text), {"mentioned": mentioned}))
            return
        self.ui(f"<{who}> {text}")
        # Play notification sound for incoming messages
        self._play_notification_sound()
        if mentioned:
            self._play_notification_sound()
            self.ui_sys("You were mentioned!")

    def _play_notification_sound(self, dm: bool = False) -> None:
        """Play a notification beep if enabled in settings."""
        if not self.settings.notification_sound and not dm:
            return
        if dm and not self.settings.notification_dm_sound:
            return
        vol = self.settings.notification_volume
        if vol <= 0:
            return
        try:
            import sounddevice as sd
            import numpy as np
            sr = 22050
            duration = 0.15
            t = np.linspace(0, duration, int(sr * duration), dtype=np.float32)
            # Pleasant two-tone beep
            freq1 = 880 if dm else 660
            freq2 = 1100 if dm else 880
            tone = (np.sin(2 * np.pi * freq1 * t) * 0.3 +
                    np.sin(2 * np.pi * freq2 * t) * 0.2) * vol
            # Fade out
            fade = np.linspace(1.0, 0.0, len(tone), dtype=np.float32)
            tone = (tone * fade).astype(np.float32)
            sd.play(tone, sr, blocking=False)
        except Exception:
            pass  # silent fallback

    def ui_video_jpeg(self, jpeg_bytes: bytes, source: str, sender: str = "?") -> None:
        """Push a raw JPEG frame to the GUI (if active)."""
        if self._gui_queue is not None:
            self._gui_queue.put(("ui_video_jpeg", (jpeg_bytes, source, sender), {}))

    def ui_image(self, image_id: str, webp_bytes: bytes, sender: str, name: str, width: int, height: int) -> None:
        """Push a received image to the GUI for pixel display."""
        if self._gui_queue is not None:
            self._gui_queue.put(("ui_image", (image_id, webp_bytes, sender, name, width, height), {}))

    def ui_file(self, file_id: str, file_bytes: bytes, sender: str, name: str, mime_type: str, size: int) -> None:
        """Push a received file to the GUI for display."""
        if self._gui_queue is not None:
            self._gui_queue.put(("ui_file", (file_id, file_bytes, sender, name, mime_type, size), {}))

    def ui_video_frame(self, text: str, label: str = "Labhair-liom") -> None:
        """Legacy ASCII-frame hook.

        The desktop UI renders JPEG frames via `on_remote_video_frame`; this
        hook is kept for API compatibility but only logs at debug level.
        """
        log.debug("%s (%d rows)", label, len(text.splitlines()))

    # --- networking ----------------------------------------------------------

    async def connect(self) -> None:
        self.loop = asyncio.get_running_loop()
        try:
            sock = None
            if self.tor_proxy:
                try:
                    from python_socks.async_.asyncio import Proxy
                except ImportError:
                    self.ui_status("python-socks not installed. Run: pip install python-socks[asyncio]")
                    raise SystemExit(1)
                proxy = Proxy.from_url(self.tor_proxy)
                sock = await proxy.connect(dest_host=self.host, dest_port=self.port)

            if self.tls:
                self.reader, self.writer = await open_tls_connection(
                    self.host,
                    self.port,
                    sock=sock,
                    no_verify=self.tls_no_verify,
                    expected_fingerprint=self.tls_fingerprint or None,
                    trust_store=self._trust_store,
                )
            elif sock is not None:
                self.reader, self.writer = await asyncio.open_connection(sock=sock)
            else:
                self.reader, self.writer = await asyncio.open_connection(self.host, self.port)
        except ssl.SSLError as exc:
            msg = f"TLS error: {exc}"
            self.ui_status(msg)
            if self.on_auth_error:
                try:
                    self.on_auth_error({"error": msg})
                except Exception:
                    pass
            raise
        except OSError as exc:
            self.ui_status(f"Cannot connect to {self.host}:{self.port} — {exc}")
            raise
        hello = pack_json(
            MsgType.HELLO,
            {
                "user_id": self.user_id,
                "display": self.display,
                "room": self.room,
                "identity_pub": b64(self.identity_pub),
                "signing_pub": b64(self.signing_pub),
                "identity_sig": b64(self.identity_sig),
            },
        )
        await self._send(hello)
        self.ui_sys(
            f"connected to {self.host}:{self.port} room={self.room!r} as {self.user_id}"
            + (" (via Tor)" if self.tor_proxy else "")
            + (" (TLS)" if self.tls else "")
        )
        self.ui_sys(
            f"identity fingerprint: {self._fp(self.identity_pub, self.signing_pub)}"
        )

    async def _send(self, pkt: Packet) -> None:
        assert self.writer is not None
        self.writer.write(pkt.encode())
        await self.writer.drain()

    async def _send_request(self, msg_type: MsgType, body: dict | None = None) -> None:
        """Send a plaintext JSON packet to the server (management channel)."""
        await self._send(pack_json(msg_type, body or {}))

    # --- Auth helpers ---------------------------------------------------------

    async def send_register(self, username: str, email: str, password: str) -> None:
        await self._send_request(MsgType.REGISTER, {
            "username": username, "email": email, "password": password,
        })

    async def send_login(self, username: str, password: str) -> None:
        await self._send_request(MsgType.LOGIN, {
            "username": username, "password": password,
        })

    async def send_admin_auth_request(self, display: str = "") -> None:
        await self._send_request(MsgType.ADMIN_AUTH_REQUEST, {"display": display})

    async def send_logout(self) -> None:
        await self._send_request(MsgType.LOGOUT)

    # --- Server helpers -------------------------------------------------------

    async def send_server_create(self, name: str) -> None:
        await self._send_request(MsgType.SERVER_CREATE, {"name": name})

    async def send_server_join(self, server_id: int) -> None:
        await self._send_request(MsgType.SERVER_JOIN, {"server_id": server_id})

    async def send_server_leave(self, server_id: int) -> None:
        await self._send_request(MsgType.SERVER_LEAVE, {"server_id": server_id})

    async def send_server_list(self) -> None:
        await self._send_request(MsgType.SERVER_LIST)

    async def send_server_info(self, server_id: int) -> None:
        await self._send_request(MsgType.SERVER_INFO, {"server_id": server_id})

    async def send_server_update(self, server_id: int, **kwargs) -> None:
        await self._send_request(MsgType.SERVER_UPDATE, {"server_id": server_id, **kwargs})

    async def send_channel_update(self, channel_id: int, **kwargs) -> None:
        await self._send_request(MsgType.CHANNEL_UPDATE, {"channel_id": channel_id, **kwargs})

    async def send_role_update(self, role_id: int, **kwargs) -> None:
        await self._send_request(MsgType.ROLE_UPDATE, {"role_id": role_id, **kwargs})

    async def send_role_delete(self, role_id: int) -> None:
        await self._send_request(MsgType.ROLE_DELETE, {"role_id": role_id})

    async def send_role_create(self, server_id: int, name: str, color: int = 0, permissions: int = 0) -> None:
        await self._send_request(MsgType.ROLE_CREATE, {"server_id": server_id, "name": name, "color": color, "permissions": permissions})

    async def send_role_list(self, server_id: int) -> None:
        await self._send_request(MsgType.ROLE_LIST, {"server_id": server_id})

    async def send_status_update(self, status: str) -> None:
        await self._send_request(MsgType.STATUS_UPDATE, {"status": status})

    async def send_invite_create(self, server_id: int, max_uses: int = 0, expires_in_seconds: int = 0) -> None:
        await self._send_request(MsgType.INVITE_CREATE, {"server_id": server_id, "max_uses": max_uses, "expires_in_seconds": expires_in_seconds})

    async def send_invite_join(self, code: str) -> None:
        await self._send_request(MsgType.INVITE_JOIN, {"code": code})

    async def send_invite_list(self, server_id: int) -> None:
        await self._send_request(MsgType.INVITE_LIST, {"server_id": server_id})

    async def send_invite_delete(self, invite_id: int, server_id: int) -> None:
        await self._send_request(MsgType.INVITE_DELETE, {"invite_id": invite_id, "server_id": server_id})

    async def send_msg_pin(self, message_id: int) -> None:
        await self._send_request(MsgType.MSG_PIN, {"message_id": message_id})

    async def send_msg_unpin(self, message_id: int) -> None:
        await self._send_request(MsgType.MSG_UNPIN, {"message_id": message_id})

    async def send_pinned_list(self, channel_id: int) -> None:
        await self._send_request(MsgType.MSG_PINNED_LIST, {"channel_id": channel_id})

    async def send_profile_get(self, user_id: int = 0) -> None:
        await self._send_request(MsgType.PROFILE_GET, {"user_id": user_id})

    async def send_avatar_get(self, user_id: int) -> None:
        await self._send_request(MsgType.AVATAR_GET, {"user_id": user_id})

    async def send_profile_update(self, bio: str = None, avatar_url: str = None, custom_status: str = None, avatar_path: str = None) -> str:
        body = {}
        if bio is not None:
            body["bio"] = bio
        if avatar_url is not None:
            body["avatar_url"] = avatar_url
        if custom_status is not None:
            body["custom_status"] = custom_status
        if avatar_path:
            if not os.path.isfile(avatar_path):
                return "Warning: avatar file not found"
            size = os.path.getsize(avatar_path)
            if size > self.AVATAR_MAX_SIZE:
                return f"Warning: avatar too large ({size} bytes, max {self.AVATAR_MAX_SIZE})"
            from PIL import Image
            from io import BytesIO
            try:
                img = Image.open(avatar_path)
                img.verify()
                img = Image.open(avatar_path)
            except Exception:
                return "Warning: image file is corrupted or unreadable"
            w, h = img.size
            if w < self.AVATAR_MIN_DIM or h < self.AVATAR_MIN_DIM:
                return f"Warning: image too small ({w}x{h}), minimum is {self.AVATAR_MIN_DIM}x{self.AVATAR_MIN_DIM}"
            mime = mimetypes.guess_type(avatar_path)[0] or "image/png"
            if mime not in self.AVATAR_MIME_TYPES:
                return f"Warning: unsupported format {mime} (use PNG, JPEG, or GIF)"
            img = img.convert("RGBA") if img.mode == "RGBA" else img.convert("RGB")
            img = img.resize((32, 32), Image.LANCZOS)
            buf = BytesIO()
            img.save(buf, format="PNG")
            data = buf.getvalue()
            body["avatar"] = b64(data)
            body["avatar_mime"] = "image/png"
        await self._send_request(MsgType.PROFILE_UPDATE, body)
        return ""

    async def send_server_delete(self, server_id: int) -> None:
        await self._send_request(MsgType.SERVER_DELETE, {"server_id": server_id})

    # --- Channel helpers ------------------------------------------------------

    async def send_channel_create(self, server_id: int, name: str, channel_type: str = "text") -> None:
        await self._send_request(MsgType.CHANNEL_CREATE, {
            "server_id": server_id, "name": name, "channel_type": channel_type,
        })

    async def send_channel_delete(self, channel_id: int) -> None:
        await self._send_request(MsgType.CHANNEL_DELETE, {"channel_id": channel_id})

    async def send_channel_list(self, server_id: int) -> None:
        await self._send_request(MsgType.CHANNEL_LIST, {"server_id": server_id})

    async def send_channel_join(self, channel_id: int) -> None:
        self.current_channel_id = channel_id
        await self._send_request(MsgType.CHANNEL_JOIN, {"channel_id": channel_id})

    # --- Message helpers ------------------------------------------------------

    async def send_message_send(self, channel_id: int, content: str, **kwargs) -> None:
        if self.server_e2e and self.db_user_id:
            try:
                recipients = self._channel_recipient_ids()
                if not recipients:
                    raise ValueError("member list is not loaded yet")
                envelope = await self._build_server_envelope(
                    "channel",
                    f"channel:{channel_id}",
                    recipients,
                    content,
                    kwargs.get("attachments"),
                )
                if not self._e2e_envelope_ok(envelope):
                    return
                outer = {"channel_id": channel_id, "e2e": envelope}
                if kwargs.get("reply_to_id"):
                    outer["reply_to_id"] = kwargs["reply_to_id"]
                await self._send_request(MsgType.MESSAGE_SEND, outer)
                return
            except Exception as exc:
                self.ui_status(f"encrypted message not sent: {exc}")
                return
        await self._send_request(MsgType.MESSAGE_SEND, {
            "channel_id": channel_id, "content": content, **kwargs,
        })

    def _get_channel_key(self, channel_id: int) -> bytes | None:
        """Get the AES-256 key for a channel (32 raw bytes)."""
        return self._channel_keys.get(channel_id)

    def _encrypt_with_key(self, key: bytes, plaintext: bytes) -> bytes:
        """AES-256-GCM encrypt. Returns nonce(12) || ciphertext||tag."""
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        nonce = os.urandom(12)
        ct = AESGCM(key).encrypt(nonce, plaintext, None)
        return nonce + ct

    def _decrypt_with_key(self, key: bytes, blob: bytes) -> bytes:
        """AES-256-GCM decrypt (reverses _encrypt_with_key)."""
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        if len(blob) < 12 + 16:
            raise ValueError("ciphertext too short")
        nonce, ct = blob[:12], blob[12:]
        return AESGCM(key).decrypt(nonce, ct, None)

    async def _fetch_channel_key(self, channel_id: int) -> None:
        """Request the channel encryption key from the server."""
        await self._send_request(MsgType.CHANNEL_JOIN, {"channel_id": channel_id})

    def _derive_channel_key(self, channel_key_b64: str, channel_id: int) -> bytes:
        """Derive a 32-byte AES key from the base64 channel key."""
        import base64 as _b64
        raw = _b64.b64decode(channel_key_b64)
        # The key is stored as a 32-byte token_urlsafe → 32 raw bytes when decoded
        if len(raw) == 32:
            return raw
        # If it was stored differently, derive via HKDF
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
        from cryptography.hazmat.primitives import hashes
        return HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=str(channel_id).encode(),
            info=b"channel-attachment-key",
        ).derive(raw)

    # --- server-mode E2E ------------------------------------------------------

    @staticmethod
    def _dm_context(user_a: int, user_b: int) -> str:
        lo, hi = sorted((int(user_a), int(user_b)))
        return f"dm:{lo}:{hi}"

    async def _request_user_keys(self, user_ids: list[int], timeout: float = 5.0) -> bool:
        """Fetch missing public keys for server-mode E2E recipients."""
        now = time.time()
        missing = [
            uid for uid in dict.fromkeys(int(u) for u in user_ids)
            if uid and uid != self.db_user_id
            and (
                uid not in self.user_keys
                or now - self._key_fetched.get(uid, 0) > 60.0
            )
        ]
        if not missing:
            return True
        loop = asyncio.get_running_loop()
        pending: list[tuple[int, asyncio.Future]] = []
        for uid in missing:
            fut = loop.create_future()
            self._key_waiters.setdefault(uid, []).append(fut)
            pending.append((uid, fut))
        try:
            await self._send_request(MsgType.KEY_GET, {"user_ids": missing})
            await asyncio.wait_for(
                asyncio.gather(*(fut for _, fut in pending)), timeout
            )
        except asyncio.TimeoutError:
            for uid, fut in pending:
                if not fut.done():
                    fut.cancel()
                    waiters = self._key_waiters.get(uid)
                    if waiters and fut in waiters:
                        waiters.remove(fut)
        except Exception as exc:
            for uid, fut in pending:
                if not fut.done():
                    fut.cancel()
                    waiters = self._key_waiters.get(uid)
                    if waiters and fut in waiters:
                        waiters.remove(fut)
            self.ui_status(f"could not fetch E2E keys: {exc}")
            return False
        return all(uid in self.user_keys for uid in user_ids if uid != self.db_user_id)

    async def _ensure_thread_members(self, thread_id: int, timeout: float = 5.0) -> list[int]:
        if thread_id in self._thread_members:
            return list(self._thread_members[thread_id])
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._thread_member_waiters.setdefault(thread_id, []).append(fut)
        try:
            await self._send_request(MsgType.THREAD_INFO, {"thread_id": thread_id})
            await asyncio.wait_for(fut, timeout)
        except Exception:
            pass
        return list(self._thread_members.get(thread_id, []))

    def _channel_recipient_ids(self) -> list[int]:
        result = []
        for member in self.members:
            try:
                uid = int(member.get("id", 0))
            except (TypeError, ValueError):
                continue
            if uid:
                result.append(uid)
        return result

    async def _build_server_envelope(
        self,
        kind: str,
        context: str,
        recipient_ids: list[int],
        content: str,
        attachments: list | None = None,
    ) -> dict:
        if not self.db_user_id:
            raise ValueError("not authenticated")
        recipients = sorted({int(uid) for uid in recipient_ids if uid} | {self.db_user_id}
        )
        if not await self._request_user_keys(recipients):
            raise ValueError("some recipients have not published E2E keys")
        recipients = sorted(set(recipients) | {self.db_user_id})
        for uid in recipients:
            if uid == self.db_user_id:
                continue
            keys = self.user_keys[uid]
            pinned = self.settings.verified_fingerprints.get(f"user:{uid}")
            if pinned:
                fingerprint = identity_fingerprint(
                    keys["identity_pub"], keys["signing_pub"]
                )
                if fingerprint != pinned:
                    raise ValueError(
                        f"verified fingerprint for user {uid} has changed"
                    )

        message_key = os.urandom(32)
        uuid = b64(os.urandom(16))
        plaintext = json.dumps(
            {"content": content, "attachments": attachments or []},
            separators=(",", ":"),
        ).encode("utf-8")
        nonce, ciphertext = encrypt_server_payload(
            message_key, plaintext, context, uuid
        )
        wrapped = {}
        for uid in recipients:
            pub = (
                self.identity_pub if uid == self.db_user_id
                else self.user_keys[uid]["identity_pub"]
            )
            wrapped[str(uid)] = wrap_message_key(
                self.identity_priv, pub, message_key, self.db_user_id, uid
            )
        envelope = {
            "v": 1,
            "kind": kind,
            "context": context,
            "sender_id": self.db_user_id,
            "identity_pub": b64(self.identity_pub),
            "signing_pub": b64(self.signing_pub),
            "uuid": uuid,
            "nonce": b64(nonce),
            "ct": b64(ciphertext),
            "wrapped": wrapped,
        }
        envelope["signature"] = b64(
            sign_server_envelope(self.signing_priv, envelope)
        )
        return envelope

    def _e2e_envelope_ok(self, envelope: dict) -> bool:
        try:
            encoded = json.dumps(envelope, separators=(",", ":"))
        except Exception:
            self.ui_status("encrypted message could not be encoded")
            return False
        if self.max_attachment_bytes and len(encoded) > self.max_attachment_bytes:
            self.ui_status(
                f"encrypted message too large: {len(encoded)} bytes "
                f"(server limit {self.max_attachment_bytes} bytes)"
            )
            return False
        if len(encoded) + 2048 > MAX_PAYLOAD:
            self.ui_status(
                f"encrypted message too large for the protocol "
                f"(~{MAX_PAYLOAD // (1024 * 1024)} MiB frame ceiling)"
            )
            return False
        return True

    def _decode_e2e_message(
        self, msg: dict, expected_context: str | None = None
    ) -> dict:
        if not msg.get("is_e2e"):
            return msg
        raw = msg.get("content")
        try:
            envelope = json.loads(raw) if isinstance(raw, str) else raw
            if not isinstance(envelope, dict):
                raise ValueError("invalid envelope")
            sender_id = int(envelope.get("sender_id", 0))
            author = msg.get("author_id", msg.get("sender_id", sender_id))
            if author and int(author) != sender_id:
                raise ValueError("sender does not match author")
            context = str(envelope.get("context", ""))
            if expected_context and context != expected_context:
                raise ValueError("wrong message context")

            ident_pub = b64d(envelope["identity_pub"])
            signing_pub = b64d(envelope["signing_pub"])
            if sender_id == self.db_user_id:
                if ident_pub != self.identity_pub or signing_pub != self.signing_pub:
                    raise ValueError("own identity mismatch")

            if not verify_server_envelope(signing_pub, envelope):
                raise ValueError("bad envelope signature")

            fingerprint = identity_fingerprint(ident_pub, signing_pub)
            pinned = self.settings.verified_fingerprints.get(f"user:{sender_id}")
            if pinned and pinned != fingerprint:
                raise ValueError("pinned identity fingerprint changed")
            cached = self.user_keys.get(sender_id)
            if cached and (
                cached["identity_pub"] != ident_pub
                or cached["signing_pub"] != signing_pub
            ):
                self.ui_warning(
                    f"E2E identity for user {sender_id} changed "
                    f"(new fingerprint {fingerprint})"
                )

            self.user_keys[sender_id] = {
                "identity_pub": ident_pub,
                "signing_pub": signing_pub,
            }
            wrapped = envelope.get("wrapped", {}).get(str(self.db_user_id))
            if not wrapped:
                raise ValueError("message is not wrapped for this device")
            message_key = unwrap_message_key(
                self.identity_priv, ident_pub, wrapped, sender_id, self.db_user_id
            )
            plaintext = decrypt_server_payload(
                message_key,
                b64d(envelope["nonce"]),
                b64d(envelope["ct"]),
                context,
                envelope["uuid"],
            )
            data = json.loads(plaintext.decode("utf-8"))
            return {
                **msg,
                "content": data.get("content", ""),
                "attachments": data.get("attachments", []),
                "is_e2e": True,
                "e2e_verified": True,
                "e2e_sender": sender_id,
            }
        except Exception as exc:
            return {
                **msg,
                "content": "[unable to decrypt]",
                "attachments": [],
                "is_e2e": True,
                "e2e_error": str(exc),
            }

    def _attachment_size_ok(self, raw_size: int, label: str) -> bool:
        """Check the server cap and the transport frame ceiling."""
        encoded_size = ((raw_size + 2) // 3) * 4
        if self.server_e2e and self.db_user_id:
            # Server mode base64-encodes the attachment, encrypts the JSON
            # plaintext, then base64-encodes the ciphertext in the envelope.
            encoded_size = ((encoded_size + 2) // 3) * 4
        if self.max_attachment_bytes > 0 and encoded_size > self.max_attachment_bytes:
            self.ui_status(
                f"{label} too large: ~{encoded_size} bytes on the wire "
                f"(server limit {self.max_attachment_bytes} bytes)"
            )
            return False
        # JSON envelope overhead must fit the protocol frame ceiling.
        if encoded_size + 4096 > MAX_PAYLOAD:
            self.ui_status(
                f"{label} too large for the protocol frame ceiling "
                f"(~{MAX_PAYLOAD // (1024 * 1024)} MiB)"
            )
            return False
        return True

    async def send_image_channel(self, path: str) -> None:
        """Send an image as an encrypted attachment in the current channel."""
        import base64 as _b64
        from pathlib import Path
        p = Path(path)
        if not p.is_file():
            self.ui_status(f"file not found: {path}")
            return
        try:
            from shared.image_share import load_and_convert
            meta, webp_bytes, preview = load_and_convert(path)
            if not self._attachment_size_ok(len(webp_bytes), "image"):
                return
            content = f"[image: {meta.width}x{meta.height}]"
            attachment = {
                "type": "image",
                "name": "image.webp",
                "data": _b64.b64encode(webp_bytes).decode(),
                "mime": "image/webp",
                "size": len(webp_bytes),
                "width": meta.width,
                "height": meta.height,
                "encrypted": False,
            }
            await self.send_message_send(
                self.current_channel_id, content, attachments=[attachment],
            )
        except Exception as exc:
            self.ui_status(f"image send failed: {exc}")

    async def send_file_channel(self, path: str) -> None:
        """Send a file as an encrypted attachment in the current channel."""
        import base64 as _b64
        import mimetypes
        from pathlib import Path
        p = Path(path)
        if not p.is_file():
            self.ui_status(f"file not found: {path}")
            return
        file_size = p.stat().st_size
        if not self._attachment_size_ok(file_size, "file"):
            return
        data = p.read_bytes()
        mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
        safe_name = neutral_filename(path, p.name)
        content = f"[file: {safe_name}]"
        attachment = {
            "type": "file",
            "name": safe_name,
            "data": _b64.b64encode(data).decode(),
            "mime": mime,
            "size": len(data),
            "encrypted": False,
        }
        await self.send_message_send(
            self.current_channel_id, content, attachments=[attachment],
        )

    async def send_typing_start(self, channel_id: int) -> None:
        await self._send_request(MsgType.TYPING_START, {"channel_id": channel_id})

    async def send_message_history(self, channel_id: int, limit: int = 50, before: int | None = None) -> None:
        body: dict = {"channel_id": channel_id, "limit": limit}
        if before is not None:
            body["before"] = before
        await self._send_request(MsgType.MESSAGE_HISTORY, body)

    async def send_message_edit(self, message_id: int, content: str) -> None:
        if self.server_e2e and self.db_user_id:
            try:
                recipients = self._channel_recipient_ids()
                if not recipients:
                    raise ValueError("member list is not loaded yet")
                envelope = await self._build_server_envelope(
                    "channel",
                    f"channel:{self.current_channel_id}",
                    recipients,
                    content,
                    None,
                )
                if not self._e2e_envelope_ok(envelope):
                    return
                await self._send_request(MsgType.MESSAGE_EDIT, {
                    "message_id": message_id, "e2e": envelope,
                })
                return
            except Exception as exc:
                self.ui_status(f"encrypted edit not sent: {exc}")
                return
        await self._send_request(MsgType.MESSAGE_EDIT, {
            "message_id": message_id, "content": content,
        })

    async def send_message_delete(self, message_id: int) -> None:
        await self._send_request(MsgType.MESSAGE_DELETE, {"message_id": message_id})

    # --- Reaction helpers -----------------------------------------------------

    async def send_reaction_add(self, message_id: int, emoji: str) -> None:
        await self._send_request(MsgType.MESSAGE_REACTION_ADD, {
            "message_id": message_id, "emoji": emoji,
        })

    async def send_reaction_remove(self, message_id: int, emoji: str) -> None:
        await self._send_request(MsgType.MESSAGE_REACTION_REMOVE, {
            "message_id": message_id, "emoji": emoji,
        })

    # --- Thread helpers -------------------------------------------------------

    async def send_thread_create(self, channel_id: int, name: str, parent_message_id: int | None = None) -> None:
        body: dict = {"channel_id": channel_id, "name": name}
        if parent_message_id is not None:
            body["parent_message_id"] = parent_message_id
        await self._send_request(MsgType.THREAD_CREATE, body)

    async def send_thread_join(self, thread_id: int) -> None:
        await self._send_request(MsgType.THREAD_JOIN, {"thread_id": thread_id})

    async def send_thread_leave(self, thread_id: int) -> None:
        await self._send_request(MsgType.THREAD_LEAVE, {"thread_id": thread_id})

    async def send_thread_list(self, channel_id: int) -> None:
        await self._send_request(MsgType.THREAD_LIST, {"channel_id": channel_id})

    async def send_thread_info(self, thread_id: int) -> None:
        await self._send_request(MsgType.THREAD_INFO, {"thread_id": thread_id})

    async def send_thread_message(self, thread_id: int, content: str) -> None:
        if self.server_e2e and self.db_user_id:
            try:
                members = await self._ensure_thread_members(thread_id)
                if not members:
                    raise ValueError("thread member list is not available")
                envelope = await self._build_server_envelope(
                    "thread", f"thread:{thread_id}", members, content, None
                )
                if not self._e2e_envelope_ok(envelope):
                    return
                await self._send_request(MsgType.THREAD_MESSAGE_SEND, {
                    "thread_id": thread_id, "e2e": envelope,
                })
                return
            except Exception as exc:
                self.ui_status(f"encrypted thread message not sent: {exc}")
                return
        await self._send_request(MsgType.THREAD_MESSAGE_SEND, {
            "thread_id": thread_id, "content": content,
        })

    async def send_thread_history(self, thread_id: int, limit: int = 50, before: int | None = None) -> None:
        body: dict = {"thread_id": thread_id, "limit": limit}
        if before is not None:
            body["before"] = before
        await self._send_request(MsgType.THREAD_MESSAGE_HISTORY, body)

    async def send_thread_archive(self, thread_id: int) -> None:
        await self._send_request(MsgType.THREAD_ARCHIVE, {"thread_id": thread_id})

    # --- Search helpers -------------------------------------------------------

    async def send_search_messages(self, query: str, server_id: int | None = None,
                                   channel_id: int | None = None, limit: int = 50) -> None:
        body: dict = {"query": query, "limit": limit}
        if server_id is not None:
            body["server_id"] = server_id
        if channel_id is not None:
            body["channel_id"] = channel_id
        await self._send_request(MsgType.SEARCH_MESSAGES, body)

    # --- DM helpers -----------------------------------------------------------

    async def send_dm_send(self, recipient_id: int, content: str) -> None:
        if self.server_e2e and self.db_user_id:
            try:
                envelope = await self._build_server_envelope(
                    "dm",
                    self._dm_context(self.db_user_id, recipient_id),
                    [recipient_id],
                    content,
                    None,
                )
                if not self._e2e_envelope_ok(envelope):
                    return
                await self._send_request(MsgType.DM_SEND, {
                    "recipient_id": recipient_id, "e2e": envelope,
                })
                return
            except Exception as exc:
                self.ui_status(f"encrypted DM not sent: {exc}")
                return
        await self._send_request(MsgType.DM_SEND, {
            "recipient_id": recipient_id, "content": content,
        })

    async def send_dm_history(self, user_id: int, limit: int = 50, before: int | None = None) -> None:
        body: dict = {"user_id": user_id, "limit": limit}
        if before is not None:
            body["before"] = before
        await self._send_request(MsgType.DM_HISTORY, body)

    async def send_dm_list(self) -> None:
        await self._send_request(MsgType.DM_LIST)

    async def send_dm_read(self, user_id: int) -> None:
        await self._send_request(MsgType.DM_READ, {"user_id": user_id})

    async def send_dm_ignore(self, user_id: int) -> None:
        await self._send_request(MsgType.DM_IGNORE, {"user_id": user_id})

    # --- Friend helpers -------------------------------------------------------

    async def send_friend_add(self, friend_id: int) -> None:
        await self._send_request(MsgType.FRIEND_ADD, {"friend_id": friend_id})

    async def send_friend_remove(self, friend_id: int) -> None:
        await self._send_request(MsgType.FRIEND_REMOVE, {"friend_id": friend_id})

    async def send_friend_list(self) -> None:
        await self._send_request(MsgType.FRIEND_LIST)

    async def send_friend_accept(self, friend_id: int) -> None:
        await self._send_request(MsgType.FRIEND_ACCEPT, {"friend_id": friend_id})

    async def send_friend_decline(self, friend_id: int) -> None:
        await self._send_request(MsgType.FRIEND_DECLINE, {"friend_id": friend_id})

    async def send_friend_requests(self) -> None:
        await self._send_request(MsgType.FRIEND_REQUESTS)

    # --- User settings --------------------------------------------------------

    async def send_settings_get(self) -> None:
        await self._send_request(MsgType.SETTINGS_GET)

    async def send_settings_update(self, auto_ignore_dm: bool) -> None:
        await self._send_request(MsgType.SETTINGS_UPDATE, {"auto_ignore_dm": auto_ignore_dm})

    # --- Member helpers -------------------------------------------------------

    async def send_member_list(self, server_id: int) -> None:
        await self._send_request(MsgType.MEMBER_LIST, {"server_id": server_id})

    async def send_member_leave(self, server_id: int) -> None:
        await self._send_request(MsgType.MEMBER_LEAVE, {"server_id": server_id})

    async def send_member_kick(self, server_id: int, target_id: int) -> None:
        await self._send_request(MsgType.MEMBER_KICK, {
            "server_id": server_id, "target_id": target_id,
        })

    async def send_member_ban(self, server_id: int, target_id: int, reason: str = "") -> None:
        await self._send_request(MsgType.MEMBER_BAN, {
            "server_id": server_id, "target_id": target_id, "reason": reason,
        })

    # --- Status helpers -------------------------------------------------------

    def _fp(self, identity_pub: bytes, signing_pub: bytes) -> str:
        return identity_fingerprint(identity_pub, signing_pub)

    def own_fingerprint(self) -> str:
        return self._fp(self.identity_pub, self.signing_pub)

    def export_identity_backup(self, path: str, passphrase: str) -> None:
        """Write a passphrase-encrypted copy of this install's identity keys."""
        export_identity_backup(
            path, self.identity_priv, self.signing_priv, passphrase
        )

    async def restore_identity_backup(
        self, path: str, passphrase: str, publish: bool = True
    ) -> None:
        """Replace this install's identity with an encrypted backup.

        Restoring before connecting is safest: the restored key is then the
        first key published for this session.  Restoring while connected
        republishes immediately, but messages sent to the temporary key in the
        meantime cannot be decrypted with the restored identity.
        """
        x_priv, e_priv = await asyncio.to_thread(
            load_identity_backup, path, passphrase
        )
        target = (
            Path(self.identity_path)
            if self.identity_path
            else config_dir() / "identity.json"
        )
        save_identity_file(target, x_priv, e_priv)
        self.identity_path = str(target)
        self.identity_priv = x_priv
        self.signing_priv = e_priv
        self.identity_pub = public_x25519(x_priv)
        self.signing_pub = public_ed25519(e_priv)
        self.identity_sig = sign_identity(self.signing_priv, self.identity_pub)
        self.user_keys.pop(self.db_user_id, None)
        # Existing room-mode sessions were derived from the old identity.
        self.sessions.clear()
        self._seen_sessions.clear()
        self.eph_priv = None
        self.eph_pub = b""
        self.ui_status(f"identity restored: {self.own_fingerprint()}")
        if publish and self.authenticated:
            await self._send_request(MsgType.PUBLISH_KEYS, {
                "identity_pub": b64(self.identity_pub),
                "signing_pub": b64(self.signing_pub),
                "identity_sig": b64(self.identity_sig),
            })
            self.ui_warning(
                "published the restored identity; peers with a pinned fingerprint "
                "may need to re-verify it"
            )

    def peer_fingerprints(self) -> list[dict]:
        result = []
        for uid in sorted(self.peer_identity):
            signing = self.peer_signing.get(uid)
            if not signing:
                continue
            result.append({
                "user_id": uid,
                "display": self.peer_display.get(uid, uid),
                "fingerprint": self._fp(self.peer_identity[uid], signing),
                "verified": uid in self.verified_peers,
            })
        return result

    def mark_peer_verified(
        self, user_id: str, fingerprint: str, verified: bool = True
    ) -> None:
        pinned = dict(self.settings.verified_fingerprints)
        if verified:
            pinned[user_id] = fingerprint
            self.verified_peers.add(user_id)
        else:
            pinned.pop(user_id, None)
            self.verified_peers.discard(user_id)
        self.settings.verified_fingerprints = pinned
        self.settings.save()

    def server_fingerprints(self) -> list[dict]:
        """Known server-mode member fingerprints for out-of-band checks."""
        names = {}
        for member in self.members:
            try:
                names[int(member.get("id", 0))] = member.get("username", "")
            except (TypeError, ValueError):
                pass
        result = []
        for uid, keys in sorted(self.user_keys.items()):
            if uid == self.db_user_id:
                continue
            fingerprint = identity_fingerprint(
                keys["identity_pub"], keys["signing_pub"]
            )
            result.append({
                "user_id": uid,
                "display": names.get(uid, str(uid)),
                "fingerprint": fingerprint,
                "verified": self.settings.verified_fingerprints.get(
                    f"user:{uid}"
                ) == fingerprint,
            })
        return result

    def mark_user_verified(
        self, user_id: int, fingerprint: str, verified: bool = True
    ) -> None:
        pinned = dict(self.settings.verified_fingerprints)
        key = f"user:{int(user_id)}"
        if verified:
            pinned[key] = fingerprint
        else:
            pinned.pop(key, None)
        self.settings.verified_fingerprints = pinned
        self.settings.save()

    def _key_exchange_body(self, peer_id: str) -> dict:
        if self.eph_priv is None:
            self.eph_priv, self.eph_pub = new_ephemeral()
        return {
            "from": self.user_id,
            "to": peer_id,
            "identity_pub": b64(self.identity_pub),
            "signing_pub": b64(self.signing_pub),
            "identity_sig": b64(self.identity_sig),
            "ephemeral_pub": b64(self.eph_pub),
            "ephemeral_sig": b64(sign_key_exchange(
                self.signing_priv,
                self.user_id,
                peer_id,
                self.identity_pub,
                self.eph_pub,
            )),
        }

    def _i_am_initiator(self, peer_id: str, peer_pub: bytes) -> bool:
        # Deterministic: lower identity fingerprint initiates
        return self.identity_pub < peer_pub or (
            self.identity_pub == peer_pub and self.user_id < peer_id
        )

    async def _ensure_session(self, peer_id: str) -> SessionKeys | None:
        if peer_id in self.sessions:
            return self.sessions[peer_id]
        peer_pub = self.peer_identity.get(peer_id)
        peer_sign = self.peer_signing.get(peer_id)
        if not peer_pub or not peer_sign:
            return None
        await self._send(
            pack_json(MsgType.KEY_EXCHANGE, self._key_exchange_body(peer_id))
        )
        return None

    async def _complete_session(self, peer_id: str, peer_eph: bytes) -> None:
        peer_pub = self.peer_identity.get(peer_id)
        peer_sign = self.peer_signing.get(peer_id)
        if not peer_pub or not peer_sign:
            return
        if self.eph_priv is None:
            # Send our ephemeral so the peer can finish too.
            await self._send(
                pack_json(MsgType.KEY_EXCHANGE, self._key_exchange_body(peer_id))
            )
        initiator = self._i_am_initiator(peer_id, peer_pub)
        try:
            sess = derive_session(
                self.identity_priv,
                self.eph_priv,
                peer_pub,
                peer_eph,
                i_am_initiator=initiator,
            )
        except Exception as exc:
            self.ui_status(f"key exchange failed with {peer_id}: {exc}")
            return
        self.sessions[peer_id] = sess
        if peer_id not in self._seen_sessions:
            self._seen_sessions.add(peer_id)
            self.ui_sys(
                f"E2E session established with {self.peer_display.get(peer_id, peer_id)} "
                f"[{self._fp(peer_pub, peer_sign)}] initiator={initiator}"
            )

    async def _encrypt_to_all(self, msg_type: MsgType, plaintext: bytes, meta: dict | None = None) -> None:
        """Encrypt the same plaintext under each peer session and send envelopes."""
        if not self.sessions:
            return
        for peer_id, sess in list(self.sessions.items()):
            try:
                aad = f"{self.user_id}|{peer_id}|{int(msg_type)}".encode()
                ct = sess.encrypt(plaintext, aad=aad)
                body = {
                    "from": self.user_id,
                    "to": peer_id,
                    "ct": b64(ct),
                }
                if meta:
                    body.update(meta)
                await self._send(pack_json(msg_type, body))
            except Exception as exc:
                self.ui_status(f"encrypt error → {peer_id}: {exc}")

    async def send_chat(self, text: str) -> None:
        if not self.sessions:
            self.ui_status("no E2E sessions yet — wait for a peer")
            return
        payload = json.dumps({"text": text}, separators=(",", ":")).encode()
        await self._encrypt_to_all(MsgType.CHAT, payload)
        self.ui_chat(self.display, text)

    async def send_image(self, path: str, orig_name: str = "") -> None:
        if not self.sessions:
            self.ui_status("no E2E sessions yet — wait for a peer")
            return
        try:
            meta, webp_bytes, preview = load_and_convert(path)
        except Exception as exc:
            self.ui_status(f"image load failed: {exc}")
            return
        # Image conversion removes embedded metadata; keep the source name
        # private as well.
        meta.name = "image.webp"
        payload = pack_image_payload(meta, webp_bytes, preview)
        if len(payload) > MAX_PAYLOAD // 2:
            self.ui_status(
                f"image too large after WebP ({len(payload)} bytes; "
                f"frame ceiling ~{MAX_PAYLOAD // (1024 * 1024)} MiB)"
            )
            return
        await self._encrypt_to_all(MsgType.IMAGE, payload)
        size_kb = meta.webp_size / 1024
        self.ui_sys(
            f"sent image {meta.name} ({meta.width}x{meta.height}, "
            f"WebP {size_kb:.1f} KB, id={meta.id})"
        )

    async def send_file(self, path: str, orig_name: str = "", allow_unsanitized: bool = False) -> None:
        if not self.sessions:
            self.ui_status("no E2E sessions yet — wait for a peer")
            return
        import hashlib as _hl
        from pathlib import Path as _P
        p = _P(path)
        if not p.is_file():
            self.ui_status(f"file not found: {path}")
            return
        report = inspect_file(p)
        if report.warning and not allow_unsanitized:
            self.ui_warning(report.warning + " Send cancelled.")
            return
        if report.can_strip:
            try:
                file_bytes, safe_name, mime = sanitize_image(p)
            except Exception as exc:
                self.ui_warning(f"Identifying metadata could not be stripped ({exc}). Send cancelled.")
                return
            safe_name = safe_name if allow_unsanitized is False else safe_name
        else:
            file_bytes = p.read_bytes()
            safe_name = neutral_filename(p, orig_name)
            mime = mimetypes.guess_type(safe_name)[0] or "application/octet-stream"
            if allow_unsanitized:
                self.ui_warning("IDENTIFYING METADATA NOT STRIPPED — file sent as selected.")
        if len(file_bytes) > MAX_FILE_SIZE:
            self.ui_status(f"file too large ({len(file_bytes)} bytes, max {MAX_FILE_SIZE})")
            return
        meta = FileMessage(
            id=make_file_id(file_bytes),
            name=safe_name,
            mime_type=mime,
            size=len(file_bytes),
            sha256=_hl.sha256(file_bytes).hexdigest(),
        )
        payload = pack_file_payload(meta, file_bytes)
        await self._encrypt_to_all(MsgType.FILE, payload)
        size_kb = len(file_bytes) / 1024
        self.ui_sys(
            f"sent file {meta.name} ({mime}, {size_kb:.1f} KB, id={meta.id})"
        )

    # --- media hooks (called from other threads) -----------------------------

    def _voice_frame_cb(self, blob: bytes, track: str = "mic") -> None:
        if not self.loop or not self.sessions:
            return
        meta = {"codec": "ADPCM/IMA", "sr": SAMPLE_RATE, "ptime": 20}
        asyncio.run_coroutine_threadsafe(
            self._encrypt_to_all(MsgType.VOICE, blob, meta=meta),
            self.loop,
        )

    def _on_speaking(self, sender: str, speaking: bool) -> None:
        """Called from VoiceEngine when a remote user starts/stops speaking."""
        self._speaking_users[sender] = speaking
        if self.on_speaking_update:
            try:
                self.on_speaking_update(sender, speaking)
            except Exception:
                pass
        # Broadcast speaking state to other peers
        if self.loop:
            asyncio.run_coroutine_threadsafe(
                self._send_speaking_state(sender, speaking), self.loop
            )

    async def _send_speaking_state(self, sender: str, speaking: bool) -> None:
        """Send speaking indicator to all peers via CONTROL."""
        if not self.sessions:
            return
        for peer_id, sess in list(self.sessions.items()):
            try:
                payload = json.dumps({"speaking_user": sender, "speaking": speaking}).encode()
                aad = f"{self.user_id}|{peer_id}|{int(MsgType.CONTROL)}".encode()
                ct = sess.encrypt(payload, aad=aad)
                body = {"from": self.user_id, "to": peer_id, "ct": b64(ct)}
                await self._send(pack_json(MsgType.CONTROL, body))
            except Exception:
                pass

    def _video_frame_cb(self, blob: bytes, source: str) -> None:
        if not self.loop or not self.sessions:
            return
        meta = {"codec": "LABHAIR-LIOM/1.0", "source": source}
        asyncio.run_coroutine_threadsafe(
            self._encrypt_to_all(MsgType.VIDEO, blob, meta=meta),
            self.loop,
        )

    def _emit_local_video_frame(self, jpg_bytes: bytes, source: str, resolution: str) -> None:
        """Fired from the capture thread with each locally captured JPEG frame."""
        cb = self.on_local_video_frame
        if cb:
            try:
                cb(jpg_bytes, source, resolution)
            except Exception:
                pass

    def _gui_sized_jpeg(self, jpg_bytes: bytes) -> bytes:
        """Downscale a remote JPEG to <=854px wide for the Flet panel.

        Safety net for senders that embed full-resolution img_b64 in their
        Labhair-liom frames (e.g. older android builds): full-res base64 pushed
        through page.update() is what makes remote viewers crawl at ~1fps.
        """
        try:
            import cv2
            import numpy as np
            arr = cv2.imdecode(np.frombuffer(jpg_bytes, np.uint8), cv2.IMREAD_COLOR)
            if arr is None:
                return jpg_bytes
            h, w = arr.shape[:2]
            if w <= 854:
                return jpg_bytes
            ph = max(1, round(h * 854 / w))
            small = cv2.resize(arr, (854, ph), interpolation=cv2.INTER_AREA)
            ok, buf = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 60])
            return buf.tobytes() if ok else jpg_bytes
        except Exception:
            return jpg_bytes

    def _emit_remote_video_frame(self, jpg_bytes: bytes, source: str, sender: str) -> None:
        """Fired from the network thread with each decoded remote video frame."""
        cb = self.on_remote_video_frame
        if cb:
            try:
                cb(jpg_bytes, source, sender)
            except Exception:
                pass

    def _ensure_video_engine(self) -> "VideoEngine":
        from client.video_io import VideoEngine
        if self.video is None:
            self.video = VideoEngine(
                self._video_frame_cb,
                width=self.ascii_w,
                height=self.ascii_h,
                fps=self.ascii_fps,
                camera_index=self.cam,
                monitor=self.monitor,
                screen_width=self.screen_w,
                screen_height=self.screen_h,
                screen_fps=self.screen_fps,
                mode=self.mode,
                pixel=self.pixel,
            )
            self.video.local_jpeg_cb = self._emit_local_video_frame
        return self.video

    def start_voice(self, listen_only: bool = False) -> None:
        if self.voice is not None:
            return
        from client.audio_io import VoiceEngine
        if listen_only:
            self.voice = VoiceEngine(
                self._voice_frame_cb,
                input_device=None,
                output_device=self._output_device,
            )
            self.voice.on_speaking = self._on_speaking
            try:
                self.voice.start_listen()
                self.ui_sys("voice LISTEN — speaker output only (no mic)")
            except Exception as exc:
                self.voice = None
                self.ui_status(f"voice listen failed: {exc}")
                return
        else:
            self.voice = VoiceEngine(
                self._voice_frame_cb,
                input_device=self._input_device,
                output_device=self._output_device,
            )
            self.voice.on_speaking = self._on_speaking
            try:
                self.voice.start()
                in_dev = self._input_device if self._input_device is not None else "default"
                out_dev = self._output_device if self._output_device is not None else "default"
                self.ui_sys(f"voice ON — ADPCM mic={in_dev} speaker={out_dev}")
            except Exception as exc:
                self.voice = None
                self.ui_status(f"voice failed: {exc}")
                return
        if not self.voice:
            return
        self.voice_is_active = True
        if self.loop:
            asyncio.run_coroutine_threadsafe(
                self._send_voice_presence(self.user_id, True), self.loop
            )

    def stop_voice(self) -> None:
        if self.voice:
            self.voice.stop()
            self.voice = None
            self.voice_is_active = False
            if self.loop:
                asyncio.run_coroutine_threadsafe(
                    self._send_voice_presence(self.user_id, False), self.loop
                )
            self.ui_sys("voice OFF")

    async def _send_voice_presence(self, who: str, active: bool) -> None:
        """Broadcast voice presence to all peers."""
        if not self.sessions:
            return
        for peer_id, sess in list(self.sessions.items()):
            plaintext = f'{{"voice_active":{str(active).lower()},"user":"{who}"}}'.encode()
            aad = f"{self.user_id}|{peer_id}|{int(MsgType.CONTROL)}".encode()
            ct = sess.encrypt(plaintext, aad=aad)
            body = {"from": self.user_id, "to": peer_id, "ct": b64(ct)}
            try:
                await self._send(pack_json(MsgType.CONTROL, body))
            except Exception:
                pass

    async def _send_media_presence(self, who: str, media_type: str, active: bool) -> None:
        """Broadcast screen/camera presence to all peers."""
        if not self.sessions:
            return
        for peer_id, sess in list(self.sessions.items()):
            plaintext = f'{{"media_type":"{media_type}","media_active":{str(active).lower()},"user":"{who}"}}'.encode()
            aad = f"{self.user_id}|{peer_id}|{int(MsgType.CONTROL)}".encode()
            ct = sess.encrypt(plaintext, aad=aad)
            body = {"from": self.user_id, "to": peer_id, "ct": b64(ct)}
            try:
                await self._send(pack_json(MsgType.CONTROL, body))
            except Exception:
                pass

    def start_video(self) -> None:
        eng = self._ensure_video_engine()
        if eng.camera_active:
            return
        eng.start_camera()
        note = "camera" if eng._cap is not None else "test-pattern (no camera)"
        self.ui_sys(
            f"camera ON — Labhair-liom {self.ascii_w}x{self.ascii_h} "
            f"@ {self.ascii_fps} fps ({note})"
        )
        if self.loop:
            asyncio.run_coroutine_threadsafe(
                self._send_media_presence(self.user_id, "camera", True), self.loop
            )

    def stop_video(self) -> None:
        if not self.video:
            return
        self.video.stop_camera()
        self.ui_sys("camera OFF")
        if not self.video.screen_active:
            self.video = None
        if self.loop:
            asyncio.run_coroutine_threadsafe(
                self._send_media_presence(self.user_id, "camera", False), self.loop
            )

    def open_web_viewer(self) -> int | None:
        """Open the video viewer in a separate movable/resizable window.

        Flet 0.25 has no secondary native-window support, so this uses the
        lightweight HTTP canvas viewer opened in the default browser (a real
        separate window: movable, resizable, closable via the tab's X).
        Re-opens the browser tab if the server is already running.
        """
        from client.web_viewer import open_viewer_window

        try:
            port = open_viewer_window()
        except Exception as exc:
            self.ui_status(f"viewer failed: {exc}")
            return None
        self.ui_sys(f"canvas viewer open at http://127.0.0.1:{port}")
        return port

    def toggle_floating_viewer(self) -> bool | None:
        """Toggle the floating desktop viewer (movable outside the app).

        Returns True when the floating window is now open, False when hidden.
        """
        try:
            from client.floating_viewer import toggle

            opened = toggle()
        except Exception as exc:
            self.ui_status(f"floating viewer failed: {exc}")
            return None
        if opened:
            self.ui_sys("floating viewer open — drag it anywhere on screen")
        else:
            self.ui_sys("floating viewer hidden")
        return opened

    def set_screen_resolution(self, width: int, height: int) -> None:
        """Set the screen-share capture resolution (applies now if sharing)."""
        eng = self.video or self._ensure_video_engine()
        try:
            eng.set_screen_resolution(width, height)
        except (ValueError, AttributeError) as exc:
            self.ui_status(str(exc))
            return
        label = f"{width}x{height}"
        if eng.screen_active:
            self.stop_screen()
            self.start_screen()
            self.ui_sys(f"screen resumed at {label}")
        else:
            self.ui_sys(f"screen resolution set to {label} (next screen share)")

    def start_screen(self) -> None:
        eng = self._ensure_video_engine()
        if eng.screen_active:
            return
        try:
            eng.monitor = self.monitor
            eng.start_screen()
        except Exception as exc:
            self.ui_status(f"screen share failed: {exc}")
            if not eng.camera_active:
                self.video = None
            return
        region = eng.region
        if region:
            where = f"region {region.left},{region.top} {region.width}x{region.height}"
        else:
            where = f"monitor {eng.monitor}"
        backend = eng.screen_backend_name or "?"
        fps = eng._screen.fps if eng._screen else eng.screen_fps
        cw = getattr(eng, "capture_width", eng.screen_width)
        ch = getattr(eng, "capture_height", eng.screen_height)
        self.ui_sys(
            f"screen ON — Labhair-liom {cw}x{ch} "
            f"@ {fps} fps ({where}, backend={backend})"
        )
        self.screen_active_peers[self.user_id] = True
        if self.on_streaming_update:
            try:
                self.on_streaming_update()
            except Exception:
                pass
        if self.loop:
            asyncio.run_coroutine_threadsafe(
                self._send_media_presence(self.user_id, "screen", True), self.loop
            )

    def stop_screen(self) -> None:
        if not self.video:
            return
        self.video.stop_screen()
        self.ui_sys("screen OFF")
        self.screen_active_peers.pop(self.user_id, None)
        if self.on_streaming_update:
            try:
                self.on_streaming_update()
            except Exception:
                pass
        if not self.video.camera_active:
            self.video = None
        if self.loop:
            asyncio.run_coroutine_threadsafe(
                self._send_media_presence(self.user_id, "screen", False), self.loop
            )

    # --- receive path --------------------------------------------------------

    async def recv_loop(self) -> None:
        assert self.reader is not None
        fr = FrameReader()
        try:
            while not self._stop.is_set():
                data = await self.reader.read(65536)
                if not data:
                    self.ui_status("server closed connection")
                    break
                try:
                    packets = fr.feed(data)
                except ValueError as exc:
                    self.ui_status(f"protocol error: {exc}")
                    break
                for pkt in packets:
                    try:
                        await self._on_packet(pkt)
                    except Exception as exc:
                        self.ui_status(f"packet handler error: {exc}")
        except Exception as exc:
            self.ui_status(f"recv error: {exc}")
        finally:
            self._stop.set()

    async def _on_packet(self, pkt: Packet) -> None:
        if pkt.type == MsgType.WELCOME:
            body = unpack_json(pkt.payload)
            self.max_attachment_bytes = int(body.get("max_attachment_bytes", 0) or 0)
            for p in body.get("peers", []):
                await self._register_peer(p)
            self.ui_sys(f"room peers: {len(body.get('peers', []))}")
            return
        if pkt.type == MsgType.PEER_JOIN:
            body = unpack_json(pkt.payload)
            if body.get("user_id") == self.user_id:
                return
            await self._register_peer(body)
            return
        if pkt.type == MsgType.PEER_LEAVE:
            body = unpack_json(pkt.payload)
            uid = body.get("user_id", "")
            self.sessions.pop(uid, None)
            self.peer_identity.pop(uid, None)
            self.peer_signing.pop(uid, None)
            self.voice_active_peers.pop(uid, None)
            self.screen_active_peers.pop(uid, None)
            self.camera_active_peers.pop(uid, None)
            name = self.peer_display.pop(uid, uid)
            self.ui_sys(f"{name} left")
            if self.on_streaming_update:
                try:
                    self.on_streaming_update()
                except Exception:
                    pass
            return
        if pkt.type == MsgType.KEY_EXCHANGE:
            body = unpack_json(pkt.payload)
            src = body.get("from", "")
            if src == self.user_id or body.get("to") != self.user_id:
                return
            known_ident = self.peer_identity.get(src)
            known_signing = self.peer_signing.get(src)
            if not known_ident or not known_signing:
                return
            try:
                ident = b64d(body["identity_pub"])
                signing = b64d(body["signing_pub"])
                identity_sig = b64d(body["identity_sig"])
                eph = b64d(body["ephemeral_pub"])
                eph_sig = b64d(body["ephemeral_sig"])
            except Exception:
                return
            if ident != known_ident or signing != known_signing:
                self.ui_warning(f"rejected key exchange from {src}: identity mismatch")
                return
            if not verify_identity(signing, ident, identity_sig):
                self.ui_warning(f"rejected key exchange from {src}: bad identity signature")
                return
            if not verify_key_exchange(
                signing, src, self.user_id, ident, eph, eph_sig
            ):
                self.ui_warning(f"rejected key exchange from {src}: bad ephemeral signature")
                return
            await self._complete_session(src, eph)
            return
        if pkt.type in (MsgType.CHAT, MsgType.VOICE, MsgType.VIDEO, MsgType.IMAGE, MsgType.FILE, MsgType.CONTROL):
            await self._on_encrypted(pkt)
            return

        # --- Management responses (plaintext, server → client) ---

        if pkt.type in (MsgType.AUTH_SUCCESS, MsgType.AUTH_ERROR):
            body = unpack_json(pkt.payload)
            if pkt.type == MsgType.AUTH_SUCCESS:
                self.authenticated = True
                self.auth_token = body.get("token", "")
                self.db_user_id = body.get("user_id", 0)
                self.max_attachment_bytes = int(
                    body.get("max_attachment_bytes", 0) or 0
                )
                await self._send_request(MsgType.PUBLISH_KEYS, {
                    "identity_pub": b64(self.identity_pub),
                    "signing_pub": b64(self.signing_pub),
                    "identity_sig": b64(self.identity_sig),
                })
                self.ui_sys(f"authenticated as {body.get('username', '?')} (id={self.db_user_id})")
                if self.on_auth_success:
                    self.on_auth_success(body)
            else:
                self.ui_status(f"auth failed: {body.get('error', 'unknown')}")
                if self.on_auth_error:
                    self.on_auth_error(body)
            return

        if pkt.type == MsgType.SERVER_NOTICE:
            body = unpack_json(pkt.payload)
            self.ui_sys(body.get("message", "Server notice"))
            return

        if pkt.type == MsgType.MSG_PIN:
            body = unpack_json(pkt.payload)
            if body.get("success"):
                username = body.get("username", "?")
                msg_id = body.get("message_id", "?")
                self.ui_sys(f"message #{msg_id} pinned by {username}")
            else:
                self.ui_status(f"pin error: {body.get('error', 'unknown')}")
            return

        if pkt.type == MsgType.MSG_UNPIN:
            body = unpack_json(pkt.payload)
            if body.get("success"):
                username = body.get("username", "?")
                msg_id = body.get("message_id", "?")
                self.ui_sys(f"message #{msg_id} unpinned by {username}")
            else:
                self.ui_status(f"unpin error: {body.get('error', 'unknown')}")
            return

        if pkt.type == MsgType.MSG_PINNED_LIST:
            body = unpack_json(pkt.payload)
            if body.get("success"):
                messages = [
                    self._decode_e2e_message(
                        message,
                        expected_context=f"channel:{body.get('channel_id', 0)}",
                    )
                    for message in body.get("messages", [])
                ]
                if messages:
                    self.ui_sys(f"pinned messages ({len(messages)}):")
                    for msg in messages:
                        name = msg.get("display_name", f"user:{msg.get('pinned_by', '?')}")
                        content = msg.get("content", "")
                        self.ui_sys(f"  #{msg.get('id')} by {name}: {content}")
                else:
                    self.ui_sys("no pinned messages")
            else:
                self.ui_status(f"pins error: {body.get('error', 'unknown')}")
            return

        if pkt.type == MsgType.ROLE_CREATE:
            body = unpack_json(pkt.payload)
            if body.get("success"):
                name = body.get('name', '?')
                role_id = body.get('role_id', '?')
                self.ui_sys(f"role created: {name} (id={role_id})")
            else:
                self.ui_status(f"role error: {body.get('error', 'unknown')}")
            return

        if pkt.type == MsgType.ROLE_LIST:
            body = unpack_json(pkt.payload)
            roles = body.get("roles", [])
            self.ui_sys(f"{len(roles)} role(s)")
            return

        if pkt.type == MsgType.ROLE_UPDATE:
            body = unpack_json(pkt.payload)
            if body.get("success"):
                self.ui_sys("role updated")
            else:
                self.ui_status(f"role error: {body.get('error', 'unknown')}")
            return

        if pkt.type == MsgType.ROLE_DELETE:
            body = unpack_json(pkt.payload)
            if body.get("success"):
                self.ui_sys("role deleted")
            else:
                self.ui_status(f"role error: {body.get('error', 'unknown')}")
            return

        if pkt.type == MsgType.CHANNEL_UPDATE:
            body = unpack_json(pkt.payload)
            if body.get("success"):
                self.ui_sys("channel updated")
            else:
                self.ui_status(f"channel error: {body.get('error', 'unknown')}")
            return

        if pkt.type == MsgType.TYPING_START:
            body = unpack_json(pkt.payload)
            username = body.get("username", "someone")
            self.ui_typing(username)
            return

        if pkt.type == MsgType.LOGOUT:
            self.authenticated = False
            self.auth_token = ""
            self.db_user_id = 0
            self.ui_sys("logged out")
            return

        if pkt.type == MsgType.SERVER_LIST:
            body = unpack_json(pkt.payload)
            self.servers = body.get("servers", [])
            self.ui_sys(f"server list: {len(self.servers)} servers")
            if self.on_servers_updated:
                self.on_servers_updated()
            return

        if pkt.type in (MsgType.SERVER_CREATE, MsgType.SERVER_JOIN, MsgType.SERVER_LEAVE,
                        MsgType.SERVER_INFO, MsgType.SERVER_UPDATE, MsgType.SERVER_DELETE):
            body = unpack_json(pkt.payload)
            if body.get("success", False):
                if pkt.type == MsgType.SERVER_CREATE:
                    srv = body.get("server", {})
                    self.ui_sys(f"created server: {srv.get('name', '?')} (id={srv.get('id', '?')})")
                    # Refresh list — creator is already a member via db.create_server
                    await self.send_server_list()
                    sid = srv.get("id") or body.get("server_id")
                    if sid:
                        await self.send_channel_list(sid)
                        await self.send_member_list(sid)
                elif pkt.type == MsgType.SERVER_JOIN:
                    self.ui_sys(f"joined server (id={body.get('server_id', '?')})")
                    await self.send_server_list()
                    # Fetch channels and members for this server
                    sid = body.get("server_id") or self.current_server_id
                    if sid:
                        await self.send_channel_list(sid)
                        await self.send_member_list(sid)
                elif pkt.type == MsgType.SERVER_LEAVE:
                    self.ui_sys(f"left server (id={body.get('server_id', '?')})")
                    if self.current_server_id == body.get("server_id"):
                        self.current_server_id = 0
                        self.current_channel_id = 0
                        self.channels = []
                    await self.send_server_list()
                elif pkt.type == MsgType.SERVER_DELETE:
                    self.ui_sys(f"deleted server (id={body.get('server_id', '?')})")
                    await self.send_server_list()
                elif pkt.type in (MsgType.SERVER_INFO, MsgType.SERVER_UPDATE):
                    await self.send_server_list()
            else:
                self.ui_status(f"server error: {body.get('error', 'unknown')}")
            return

        if pkt.type in (MsgType.INVITE_CREATE, MsgType.INVITE_JOIN, MsgType.INVITE_LIST, MsgType.INVITE_DELETE):
            body = unpack_json(pkt.payload)
            if pkt.type == MsgType.INVITE_CREATE:
                if body.get("code"):
                    self.ui_sys(f"invite created: {body['code']}")
                    # Refresh invite list
                    if self.current_server_id:
                        await self.send_invite_list(self.current_server_id)
                else:
                    self.ui_status(f"invite error: {body.get('error', 'unknown')}")
            elif pkt.type == MsgType.INVITE_JOIN:
                if body.get("success"):
                    self.ui_sys(f"joined server via invite (id={body.get('server_id', '?')})")
                    await self.send_server_list()
                    sid = body.get("server_id")
                    if sid:
                        await self.send_channel_list(sid)
                else:
                    self.ui_status(f"invite error: {body.get('error', 'unknown')}")
            elif pkt.type == MsgType.INVITE_LIST:
                if body.get("success"):
                    self._last_invites = body.get("invites", [])
                else:
                    self._last_invites = []
                    self.ui_status(f"invite error: {body.get('error', 'unknown')}")
            elif pkt.type == MsgType.INVITE_DELETE:
                if body.get("success"):
                    self.ui_sys("invite deleted")
                    # Refresh invite list
                    if self.current_server_id:
                        await self.send_invite_list(self.current_server_id)
                else:
                    self.ui_status(f"invite error: {body.get('error', 'unknown')}")
            return

        if pkt.type in (MsgType.PROFILE_GET, MsgType.PROFILE_UPDATE):
            body = unpack_json(pkt.payload)
            if pkt.type == MsgType.PROFILE_GET:
                if body.get("success"):
                    profile = body.get("profile", {})
                    name = profile.get("username", "?")
                    bio = profile.get("bio", "")
                    status = profile.get("custom_status", "")
                    avatar = profile.get("avatar_url", "")
                    # Store on client for GUI access
                    self._bio = bio
                    self._custom_status = status
                    self._avatar_url = avatar
                    self.ui_sys(f"profile for {name}:")
                    if status:
                        self.ui_sys(f"  status: {status}")
                    if bio:
                        self.ui_sys(f"  bio: {bio}")
                    if avatar:
                        self.ui_sys(f"  avatar: {avatar}")
                else:
                    self.ui_status(f"profile error: {body.get('error', 'unknown')}")
            elif pkt.type == MsgType.PROFILE_UPDATE:
                if body.get("success"):
                    self.ui_sys("profile updated")
                    # Refresh profile to get updated data
                    await self.send_profile_get(self.db_user_id)
                else:
                    self.ui_status(f"profile error: {body.get('error', 'unknown')}")
            return

        if pkt.type == MsgType.AVATAR_GET:
            body = unpack_json(pkt.payload)
            if body.get("success"):
                data = b64d(body["avatar"])
                mime = body.get("mime", "image/png")
                ext = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif"}.get(mime, ".png")
                import tempfile
                path = os.path.join(tempfile.gettempdir(), f"avatar_{body.get('user_id', 0)}{ext}")
                with open(path, "wb") as f:
                    f.write(data)
                self.ui_sys(f"avatar saved to {path}")
            else:
                self.ui_status(f"avatar: {body.get('error', 'not found')}")
            return

        if pkt.type in (MsgType.CHANNEL_CREATE, MsgType.CHANNEL_DELETE, MsgType.CHANNEL_JOIN):
            body = unpack_json(pkt.payload)
            if body.get("success", False):
                if pkt.type == MsgType.CHANNEL_CREATE:
                    self.ui_sys(f"created channel: {body.get('name', '?')}")
                    if self.current_server_id:
                        await self.send_channel_list(self.current_server_id)
                elif pkt.type == MsgType.CHANNEL_JOIN:
                    cid = body.get("channel_id")
                    update_only = body.get("update_only", False)
                    voice_members = body.get("voice_members", [])
                    # Store channel encryption key
                    enc_key = body.get("encryption_key")
                    if cid and enc_key:
                        try:
                            self._channel_keys[int(cid)] = self._derive_channel_key(enc_key, int(cid))
                        except Exception:
                            pass
                    if update_only:
                        # Voice channel member list update
                        if self.on_voice_members_update:
                            self.on_voice_members_update(cid, voice_members)
                    else:
                        self.ui_sys(f"joined channel (id={cid})")
                        # Update voice members display (including self)
                        if voice_members and self.on_voice_members_update:
                            self.on_voice_members_update(cid, voice_members)
                        elif voice_members:
                            self.ui_sys(f"voice: {len(voice_members)} users connected")
                        # Load message history for text channels
                        if cid:
                            await self.send_message_history(cid)
                            if self.current_server_id:
                                await self.send_member_list(self.current_server_id)
            else:
                self.ui_status(f"channel error: {body.get('error', 'unknown')}")
            return

        if pkt.type == MsgType.CHANNEL_LIST:
            body = unpack_json(pkt.payload)
            self.channels = body.get("channels", [])
            # Store channel encryption keys
            for ch in self.channels:
                cid = ch.get("id")
                key_b64 = ch.get("encryption_key")
                if cid and key_b64:
                    try:
                        self._channel_keys[int(cid)] = self._derive_channel_key(key_b64, int(cid))
                    except Exception:
                        pass
            self.ui_sys(f"channel list: {len(self.channels)} channels")
            if self.on_channels_updated:
                self.on_channels_updated()
            return

        if pkt.type == MsgType.MESSAGE_SEND:
            body = unpack_json(pkt.payload)
            if body.get("success"):
                msg = body.get("message", {})
                msg = self._decode_e2e_message(
                    msg,
                    expected_context=f"channel:{msg.get('channel_id', self.current_channel_id)}",
                )
                if not msg.get("username"):
                    msg["username"] = body.get("username", f"user:{msg.get('author_id', '?')}")
                content = msg.get("content", "")
                mentioned = False
                if content and msg.get("author_id") != self.db_user_id:
                    mentioned = (f"@{self.display}" in content if self.display else False) or \
                                (f"@{self.user_id}" in content if self.user_id else False)
                msg["mentioned"] = mentioned
                if self.on_message_received:
                    self.on_message_received(msg)
                # If this is our own message echo from the server, display it
                if msg.get("author_id") == self.db_user_id:
                    who = self.display
                else:
                    who = body.get("username", f"user:{msg.get('author_id', '?')}")
                if content:
                    self.ui_chat(who, content, mentioned=mentioned)
            else:
                self.ui_status(
                    f"Message not sent: {body.get('error', 'unknown')}"
                )
            return

        if pkt.type == MsgType.MESSAGE_HISTORY:
            body = unpack_json(pkt.payload)
            messages = body.get("messages", [])
            messages = [
                self._decode_e2e_message(
                    message,
                    expected_context=f"channel:{message.get('channel_id', body.get('channel_id', 0))}",
                )
                for message in messages
            ]
            self.ui_sys(f"loaded {len(messages)} messages")
            if self.on_messages_updated:
                self.on_messages_updated(messages)
            return

        if pkt.type in (MsgType.MESSAGE_EDIT, MsgType.MESSAGE_DELETE):
            body = unpack_json(pkt.payload)
            if body.get("success"):
                self.ui_sys(f"message {'edited' if pkt.type == MsgType.MESSAGE_EDIT else 'deleted'}")
            return

        if pkt.type in (MsgType.MESSAGE_REACTION_ADD, MsgType.MESSAGE_REACTION_REMOVE):
            body = unpack_json(pkt.payload)
            if body.get("success"):
                action = "reacted" if pkt.type == MsgType.MESSAGE_REACTION_ADD else "unreacted"
                emoji = body.get("emoji", "")
                msg_id = body.get("message_id", 0)
                username = body.get("username", "")
                self.ui_sys(f"{username} {action} {emoji} to message #{msg_id}")
                if self.on_reaction_updated:
                    self.on_reaction_updated(body)
            return

        if pkt.type in (MsgType.THREAD_CREATE, MsgType.THREAD_JOIN, MsgType.THREAD_LEAVE,
                        MsgType.THREAD_ARCHIVE):
            body = unpack_json(pkt.payload)
            if body.get("success"):
                thread = body.get("thread", {})
                thread_id = thread.get("id", body.get("thread_id", 0))
                if pkt.type == MsgType.THREAD_CREATE:
                    self.ui_sys(f"thread created: {thread.get('name', '?')} #{thread_id}")
                elif pkt.type == MsgType.THREAD_JOIN:
                    self.ui_sys(f"joined thread #{thread_id}")
                elif pkt.type == MsgType.THREAD_LEAVE:
                    self.ui_sys(f"left thread #{thread_id}")
                elif pkt.type == MsgType.THREAD_ARCHIVE:
                    self.ui_sys(f"archived thread #{thread_id}")
                if self.on_threads_updated:
                    self.on_threads_updated()
            return

        if pkt.type == MsgType.THREAD_LIST:
            body = unpack_json(pkt.payload)
            threads = body.get("threads", [])
            self.ui_sys(f"{len(threads)} thread(s)")
            if self.on_thread_list:
                self.on_thread_list(threads)
            return

        if pkt.type == MsgType.THREAD_INFO:
            body = unpack_json(pkt.payload)
            if body.get("success"):
                thread = body.get("thread", {})
                members = thread.get("members", [])
                try:
                    tids = [int(m) for m in members]
                except (TypeError, ValueError):
                    tids = []
                try:
                    thread_id = int(thread.get("id", body.get("thread_id", 0)) or 0)
                except (TypeError, ValueError):
                    thread_id = 0
                if thread_id:
                    self._thread_members[thread_id] = tids
                    for fut in self._thread_member_waiters.pop(thread_id, []):
                        if not fut.done():
                            fut.set_result(tids)
                self.ui_sys(f"thread #{thread.get('id')}: {thread.get('name')} ({len(members)} members)")
            return

        if pkt.type == MsgType.THREAD_MESSAGE_SEND:
            body = unpack_json(pkt.payload)
            if body.get("success"):
                msg = body.get("message", {})
                msg = self._decode_e2e_message(
                    msg,
                    expected_context=f"thread:{msg.get('thread_id', 0)}",
                )
                username = msg.get("username", f"user:{msg.get('author_id', '?')}")
                content = msg.get("content", "")
                thread_id = msg.get("thread_id", 0)
                if content:
                    self.ui_sys(f"[thread #{thread_id}] <{username}> {content}")
            return

        if pkt.type == MsgType.THREAD_MESSAGE_HISTORY:
            body = unpack_json(pkt.payload)
            messages = body.get("messages", [])
            messages = [
                self._decode_e2e_message(
                    message,
                    expected_context=f"thread:{message.get('thread_id', 0)}",
                )
                for message in messages
            ]
            self.ui_sys(f"loaded {len(messages)} thread messages")
            return

        if pkt.type == MsgType.SEARCH_RESULTS:
            body = unpack_json(pkt.payload)
            if body.get("success"):
                messages = body.get("messages", [])
                query = body.get("query", "")
                self.ui_sys(f"search '{query}': {len(messages)} result(s)")
                if self.on_search_results:
                    self.on_search_results(messages)
            else:
                self.ui_sys(f"search error: {body.get('error', 'unknown')}")
            return

        if pkt.type == MsgType.DM_SEND:
            body = unpack_json(pkt.payload)
            if body.get("success"):
                dm = body.get("dm", {})
                dm = self._decode_e2e_message(
                    dm,
                    expected_context=self._dm_context(
                        dm.get("sender_id", 0), dm.get("recipient_id", 0)
                    ),
                )
                if dm.get("sender_id") == self.db_user_id:
                    dm.setdefault("username", self.display)
                    self.ui_sys(f"DM sent to user {dm.get('recipient_id')}")
                else:
                    # incoming DM — bump unread unless we're viewing that chat
                    try:
                        viewing = int(self.current_dm_user_id)
                    except (TypeError, ValueError):
                        viewing = 0
                    if int(dm.get("sender_id", 0) or 0) != viewing:
                        self.dm_unread_total += 1
                        self._emit_dm_unread()
                if self.on_dm_message:
                    self.on_dm_message(dm)
            else:
                self.ui_status(f"DM not sent: {body.get('error', 'unknown')}")
            return

        if pkt.type == MsgType.DM_HISTORY:
            body = unpack_json(pkt.payload)
            messages = body.get("messages", [])
            messages = [
                self._decode_e2e_message(
                    message,
                    expected_context=self._dm_context(
                        message.get("sender_id", 0), message.get("recipient_id", 0)
                    ),
                )
                for message in messages
            ]
            self.ui_sys(f"loaded {len(messages)} DMs")
            if self.on_dm_updated:
                self.on_dm_updated(messages)
            return

        if pkt.type == MsgType.DM_LIST:
            body = unpack_json(pkt.payload)
            conversations = body.get("conversations", [])
            for conversation in conversations:
                if conversation.get("last_message_e2e"):
                    other = int(conversation.get("other_user_id", 0) or 0)
                    decoded = self._decode_e2e_message(
                        {
                            "content": conversation.get("last_message", ""),
                            "is_e2e": 1,
                        },
                        expected_context=self._dm_context(self.db_user_id, other),
                    )
                    conversation["last_message"] = decoded.get(
                        "content", "[encrypted]"
                    )
                    conversation["last_message_e2e"] = False
            self._dm_conversations = conversations
            self.ui_sys(f"DM conversations: {len(conversations)}")
            self.dm_unread_total = sum(
                int(c.get("unread_count", 0) or 0) for c in conversations
            )
            self._emit_dm_unread()
            if self._gui_queue is not None:
                self._gui_queue.put(("_refresh_dm_conversations", (conversations,), {}))
            if self.on_dm_conversations:
                self.on_dm_conversations(conversations)
            return

        if pkt.type == MsgType.DM_READ:
            return

        if pkt.type == MsgType.DM_IGNORE:
            body = unpack_json(pkt.payload)
            other_id = body.get("user_id", 0)
            if self.on_dm_ignore_result:
                self.on_dm_ignore_result(int(other_id), bool(body.get("success")))
            return

        if pkt.type in (MsgType.FRIEND_ADD, MsgType.FRIEND_REMOVE, MsgType.FRIEND_ACCEPT, MsgType.FRIEND_DECLINE):
            body = unpack_json(pkt.payload)
            if body.get("success"):
                action = pkt.type.name.split("_")[1].lower()
                self.ui_sys(f"friend {action}: ok")
            else:
                self.ui_status(f"friend error: {body.get('error', 'unknown')}")
            return

        if pkt.type == MsgType.FRIEND_LIST:
            body = unpack_json(pkt.payload)
            friends = body.get("friends", [])
            self.ui_sys(f"friends: {len(friends)}")
            if self.on_friends_updated:
                self.on_friends_updated(friends)
            return

        if pkt.type == MsgType.FRIEND_REQUESTS:
            body = unpack_json(pkt.payload)
            requests = body.get("requests", [])
            self.friend_request_count = len(requests)
            self._emit_dm_unread()
            self.ui_sys(f"friend requests: {len(requests)}")
            if self.on_friend_requests_updated:
                self.on_friend_requests_updated(requests)
            return

        if pkt.type == MsgType.SETTINGS_GET:
            body = unpack_json(pkt.payload)
            settings = body.get("settings", {})
            if "auto_ignore_dm" in settings:
                self.auto_ignore_dm = bool(settings.get("auto_ignore_dm"))
            self.settings_loaded = True
            if self.on_settings_updated:
                self.on_settings_updated(settings)
            return

        if pkt.type == MsgType.SETTINGS_UPDATE:
            body = unpack_json(pkt.payload)
            settings = body.get("settings", {})
            if "auto_ignore_dm" in settings:
                self.auto_ignore_dm = bool(settings.get("auto_ignore_dm"))
            self.settings_loaded = True
            if self.on_settings_updated:
                self.on_settings_updated(settings)
            if not body.get("success"):
                self.ui_status(f"settings update failed: {body.get('error', 'unknown')}")
            return

        if pkt.type == MsgType.MEMBER_LIST:
            body = unpack_json(pkt.payload)
            self.members = body.get("members", [])
            for member in self.members:
                ident = member.get("identity_pub")
                signing = member.get("signing_pub")
                if not ident or not signing:
                    continue
                try:
                    uid = int(member.get("id", 0))
                    self.user_keys[uid] = {
                        "identity_pub": b64d(ident),
                        "signing_pub": b64d(signing),
                    }
                    self._key_fetched[uid] = time.time()
                except Exception:
                    pass
            self.ui_sys(f"members: {len(self.members)}")
            if self.on_members_updated:
                self.on_members_updated()
            return

        if pkt.type == MsgType.PUBLISH_KEYS:
            body = unpack_json(pkt.payload)
            if not body.get("success"):
                self.ui_warning(
                    f"could not publish E2E keys: {body.get('error', 'unknown')}"
                )
            return

        if pkt.type == MsgType.USER_KEYS:
            body = unpack_json(pkt.payload)
            for uid_str, key in body.get("keys", {}).items():
                try:
                    uid = int(uid_str)
                    self.user_keys[uid] = {
                        "identity_pub": b64d(key["identity_pub"]),
                        "signing_pub": b64d(key["signing_pub"]),
                    }
                    self._key_fetched[uid] = time.time()
                except Exception:
                    continue
                for fut in self._key_waiters.pop(uid, []):
                    if not fut.done():
                        fut.set_result(True)
            return

        if pkt.type in (MsgType.MEMBER_KICK, MsgType.MEMBER_BAN):
            body = unpack_json(pkt.payload)
            if body.get("success"):
                action = "kicked" if pkt.type == MsgType.MEMBER_KICK else "banned"
                self.ui_sys(f"{action} user {body.get('target_id', '?')}")
            else:
                self.ui_status(f"member error: {body.get('error', 'unknown')}")
            return

        if pkt.type == MsgType.STATUS_UPDATE:
            body = unpack_json(pkt.payload)
            self.ui_sys(f"status: {body.get('status', '?')}")
            return

        if pkt.type == MsgType.ERROR:
            body = unpack_json(pkt.payload)
            self.ui_status(f"server error: {body.get('error')}")
            return

    async def _register_peer(self, p: dict) -> None:
        uid = p.get("user_id", "")
        if not uid or uid == self.user_id:
            return
        try:
            ident = b64d(p["identity_pub"])
            signing = b64d(p["signing_pub"])
            identity_sig = b64d(p["identity_sig"])
        except Exception:
            self.ui_warning(f"rejected peer {uid}: missing identity bundle")
            return

        if not verify_identity(signing, ident, identity_sig):
            self.ui_warning(f"rejected peer {uid}: invalid identity signature")
            return
        if uid in self.peer_identity and self.peer_identity[uid] != ident:
            self.ui_warning(f"rejected peer {uid}: identity key changed")
            return
        if uid in self.peer_signing and self.peer_signing[uid] != signing:
            self.ui_warning(f"rejected peer {uid}: signing key changed")
            return

        self.peer_identity[uid] = ident
        self.peer_signing[uid] = signing
        self.peer_display[uid] = p.get("display", uid)
        fp = self._fp(ident, signing)
        if self.settings.verified_fingerprints.get(uid) == fp:
            self.verified_peers.add(uid)
        else:
            self.verified_peers.discard(uid)
        self.ui_sys(f"peer {self.peer_display[uid]} joined  fp={fp}")
        await self._send(
            pack_json(MsgType.KEY_EXCHANGE, self._key_exchange_body(uid))
        )
        # Notify new peer of our voice status
        if self.voice_is_active:
            await self._send_voice_presence(self.user_id, True)
        # And our current screen/camera presence so the dot shows immediately
        for media_type, active_map in (
            ("screen", self.screen_active_peers),
            ("camera", self.camera_active_peers),
        ):
            if active_map.get(self.user_id):
                await self._send_media_presence(self.user_id, media_type, True)

    async def _on_encrypted(self, pkt: Packet) -> None:
        body = unpack_json(pkt.payload)
        src = body.get("from", "")
        dst = body.get("to", "")
        if dst and dst != self.user_id:
            return
        if src == self.user_id:
            return
        sess = self.sessions.get(src)
        if not sess:
            # maybe we can still establish
            await self._ensure_session(src)
            sess = self.sessions.get(src)
            if not sess:
                return
        try:
            aad = f"{src}|{self.user_id}|{int(pkt.type)}".encode()
            pt = sess.decrypt(b64d(body["ct"]), aad=aad)
        except Exception as exc:
            self.ui_status(f"decrypt fail from {src}: {exc}")
            return

        if pkt.type == MsgType.CHAT:
            try:
                msg = json.loads(pt.decode())
                text = msg.get("text", "")
            except Exception:
                text = pt.decode("utf-8", errors="replace")
            who = self.peer_display.get(src, src)
            self.ui_chat(who, text)
        elif pkt.type == MsgType.VOICE:
            if self.voice:
                self.voice.push_remote_frame(pt, sender=body.get("from", ""))
        elif pkt.type == MsgType.VIDEO:
            source_hint = body.get("source")
            sender = body.get("from", "")
            try:
                try:
                    eng = self._ensure_video_engine()
                    key = eng.push_remote_frame(pt, source_hint=source_hint, sender=sender)
                    msg_sender, src = key
                    # Push JPEG to GUI if active
                    if self._gui_queue is not None and src in ("screen", "camera"):
                        fr = eng.decoder.decode(pt)
                        if fr and fr.img_b64:
                            import base64 as _b64
                            jpg = self._gui_sized_jpeg(_b64.b64decode(fr.img_b64))
                            self._gui_queue.put(("ui_video_jpeg", (jpg, src, sender), {}))
                            self._emit_remote_video_frame(jpg, src, sender)
                except Exception:
                    # Android / headless: VideoEngine unavailable — decode Labhair-liom directly
                    from shared.labhair_liom import LabhairLiomDecoder
                    decoder = LabhairLiomDecoder()
                    fr = decoder.decode(pt)
                    src = source_hint or (fr.source if fr else None) or "screen"
                    if fr and fr.img_b64 and self._gui_queue is not None:
                        import base64 as _b64
                        jpg = self._gui_sized_jpeg(_b64.b64decode(fr.img_b64))
                        self._gui_queue.put(("ui_video_jpeg", (jpg, src, sender), {}))
                        self._emit_remote_video_frame(jpg, src, sender)
            except Exception as exc:
                self.ui_status(f"video decode fail: {exc}")
        elif pkt.type == MsgType.IMAGE:
            who = self.peer_display.get(src, src)
            try:
                meta, webp_bytes, preview = unpack_image_payload(pt)
                self._received_images[meta.id] = (meta, webp_bytes, preview)
                self.ui(format_image_info(meta, who))
                if self._gui_queue is not None:
                    self.ui_image(meta.id, webp_bytes, who, meta.name, meta.width, meta.height)
                elif preview:
                    self.ui(format_image_preview(meta, preview, who))
            except Exception as exc:
                self.ui_status(f"image decode fail: {exc}")
        elif pkt.type == MsgType.FILE:
            who = self.peer_display.get(src, src)
            try:
                meta, file_bytes = unpack_file_payload(pt)
                self._received_files[meta.id] = (meta, file_bytes)
                self.ui(format_file_info(meta, who))
                if self._gui_queue is not None:
                    self.ui_file(meta.id, file_bytes, who, meta.name, meta.mime_type, meta.size)
            except Exception as exc:
                self.ui_status(f"file decode fail: {exc}")
        elif pkt.type == MsgType.CONTROL:
            await self._on_control_decrypted(pt, src)

    async def _on_control_decrypted(self, pt: bytes, src: str):
        try:
            msg = json.loads(pt.decode())
        except Exception:
            return
        if "voice_active" in msg:
            self.voice_active_peers[src] = msg["voice_active"]
            who = self.peer_display.get(src, src)
            status = "joined voice" if msg["voice_active"] else "left voice"
            self.ui_sys(f"{who} {status}")
        elif "speaking_user" in msg:
            speaker = msg["speaking_user"]
            speaking = msg.get("speaking", False)
            self._speaking_users[speaker] = speaking
            if self.on_speaking_update:
                try:
                    self.on_speaking_update(speaker, speaking)
                except Exception:
                    pass
        elif "media_type" in msg:
            who = self.peer_display.get(src, src)
            media = msg["media_type"]
            active = msg.get("media_active", False)
            if media == "screen":
                self.screen_active_peers[src] = active
            elif media == "camera":
                self.camera_active_peers[src] = active
            else:
                return
            if self.on_streaming_update:
                try:
                    self.on_streaming_update()
                except Exception:
                    pass
            if active:
                self.ui_sys(f"{who} sharing {media}")
            else:
                self.ui_sys(f"{who} stopped sharing {media}")

    # --- lifecycle -----------------------------------------------------------

    async def run(self) -> None:
        try:
            await self.connect()
        except OSError:
            return
        # Send auth if pending (set by GUI before starting thread)
        auth = getattr(self, '_pending_auth', None)
        if auth:
            mode, username, email, password = auth
            if mode == "register":
                await self.send_register(username, email, password)
            elif mode == "login":
                await self.send_login(username, password)
            self._pending_auth = None
        if self.want_voice:
            self.start_voice()
        if self.want_video:
            self.start_video()
        if self.want_viewer:
            from client.web_viewer import start_viewer
            try:
                port = start_viewer()
                self.ui_sys(f"canvas viewer open at http://127.0.0.1:{port}")
                if self.upnp:
                    from shared.upnp import setup_port_mapping
                    self._upnp_mapping = setup_port_mapping(
                        port, description="Labhair-liom Viewer",
                    )
                    if self._upnp_mapping:
                        ext_ip = self._upnp_mapping.external_ip or "?"
                        self.ui_sys(f"UPnP: viewer reachable at http://{ext_ip}:{port}")
            except Exception as exc:
                self.ui_status(f"viewer failed: {exc}")
        if self.want_screen:
            self.start_screen()
        recv_task = asyncio.create_task(self.recv_loop())
        await self._stop.wait()
        self.stop_voice()
        self.stop_video()
        self.stop_screen()
        if self._upnp_mapping:
            self._upnp_mapping.cleanup()
            self._upnp_mapping = None
        recv_task.cancel()
        if self.writer:
            self.writer.close()
            try:
                await self.writer.wait_closed()
            except Exception:
                pass
        self.ui_sys("bye")


def main() -> None:
    from client.gui_flet import main as flet_main
    flet_main()


if __name__ == "__main__":
    main()
