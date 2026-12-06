# Labhair-liom

Self-hosted chat with a Discord-inspired UI and two security modes.

- **Room mode (E2E)** — X25519 key exchange + ChaCha20-Poly1305 session encryption; the relay routes opaque ciphertext.
- **Server mode (client-side E2E, relay key directory)** — channel messages, DMs, threads, and attachments are encrypted on the client. The relay stores ciphertext, membership, public keys, and metadata. **This is not zero-trust:** a compromised relay can substitute public keys unless fingerprints are verified out of band.
- **Encrypted identity backup** — export a passphrase-protected copy of your E2E identity and restore it on a new device to read older messages. Argon2id + AES-256-GCM; the file stays with you, not on the relay.
- **Servers & channels** — persistent Discord-style server/channel system with roles and permissions
- **Invite-only servers** — all servers require an invite code to join (max 5 servers per user)
- **Flet GUI** — modern Discord-inspired desktop UI (Flutter-based, dark theme)
- **Voice channels** — per-channel voice chat with member tracking
- **Noise filtering** — mic noise gate and noise suppression options
- **Camera & screen share** — webcam + desktop capture with JPEG viewer
- **ADPCM voice** — IMA/DVI ADPCM @ 16 kHz, 64 kbit/s (free, public-domain, ultra-low CPU)
- **Image sharing** — inline previews encrypted inside the server-mode E2E envelope
- **File sharing** — attachments encrypted inside the server-mode E2E envelope
- **Direct messages** — E2E encrypted to the recipient’s published key (relay key directory)
- **Friend system** — add friends, accept/decline requests, see online status
- **Member management** — kick/ban users with role-based permissions
- **User avatars & server icons** — upload images for profiles and servers
- **Message search** — local search in the open channel for E2E messages; server-side search remains for legacy plaintext
- **Threads** — threaded conversations within channels
- **Reactions & editing** — add reactions, edit/delete messages
- **Android** — Kivy mobile client with Camera1 + MediaProjection + mic/speaker
- **Tor support** — route through Tor hidden services for anonymous relay hosting
- **Windows** — standalone `.exe` builds for Windows 10/11

In room mode the relay only routes opaque ciphertext. In server mode the relay still stores encrypted envelopes, membership, public keys, and metadata; it cannot read message bodies unless it substitutes a member’s public key. Read the trust model below before calling either mode “zero-trust”.

## Quick start

```bash
cd ~/Projects/Labhair-liom
python3 -m venv .venv
source .venv/bin/activate   # or: .venv/bin/activate.fish
pip install -r requirements.txt

# Shell 1 — relay (TLS on by default, bound to 127.0.0.1)
python server/relay.py --port 9473

# Shell 2 — Alice (Flet GUI)
python client/gui_flet.py --user alice --port 9473

# Shell 3 — Bob (Flet GUI)
python client/gui_flet.py --user bob --port 9473
```

> Building standalone desktop or Android binaries? See
> **[BUILDING.md](BUILDING.md)** for Windows 10/11, Debian/Ubuntu,
> CachyOS/Arch, macOS Intel/Apple Silicon, and Android.

### Using the app

The desktop app is the Flet UI (`client/gui_flet.py`); there is no terminal client.
It provides:

- Connection dialog with **Sign In** and **Register** (plus legacy room mode).
- Server rail, channel sidebar, chat view, and member list.
- Server/channel settings, roles, invites, and profiles.
- Direct messages, friends, threads, search, reactions, pins, and message editing.
- Voice/video/screen controls and the audio settings dialog.

Password requirements: min 8 chars, 1 uppercase, 1 lowercase, 1 digit.

### Client flags

`client/gui_flet.py` accepts:

| Flag | Description |
|------|-------------|
| `--host HOST` | Relay host (default `127.0.0.1`) |
| `--port PORT` | Relay port (default `9473`) |
| `--room ROOM` | Legacy room name (default `lobby`) |
| `--user NAME` | Display name pre-filled in the connection dialog |
| `--tls` | Connect via TLS (default) |
| `--no-tls` | Disable TLS (plain TCP; local/trusted networks only) |
| `--tls-fingerprint FP` | Pin the relay certificate SHA-256 (`aa:bb:…` or hex) |
| `--no-verify` | Encrypt but do not authenticate the relay (explicit downgrade) |
| `--identity PATH` | Use a specific persistent room identity JSON (default: config dir) |

### TLS encryption

TLS is **on by default** for both the relay and the desktop client. On first
connection the client pins the relay certificate's SHA-256 fingerprint
(trust-on-first-use). A later certificate change is rejected until you verify
the new fingerprint and reconnect with `--tls-fingerprint`.

```bash
# Server (defaults: 127.0.0.1, TLS on, self-signed cert)
python server/relay.py --port 9473

# LAN access: explicitly expose the relay; TLS stays on
python server/relay.py --host 0.0.0.0 --port 9473

# Bring your own certificate
python server/relay.py --certfile /path/to/cert.pem --keyfile /path/to/key.pem

# Client (defaults: TLS on; the self-signed cert is pinned on first use)
python client/gui_flet.py --port 9473

# Pre-pin a certificate you verified out of band
python client/gui_flet.py --tls-fingerprint aa:bb:cc:…
```

- The relay binds to `127.0.0.1` by default. Use `--host 0.0.0.0` to accept LAN connections.
- UPnP is **opt-in**: add `--upnp` if you need automatic port mapping.
- `--no-tls` disables encryption. Only use it on a local/trusted network.
- `--no-verify` encrypts the link but does not authenticate the relay. It is a last resort and never writes a pin.
- Pins are stored in `known_hosts.json` under the Labhair-liom config directory (`~/.config/labhairliom/` on Linux). If a relay's certificate legitimately changes, verify the new fingerprint and reconnect with `--tls-fingerprint <new>`; this updates the pin.

The auto-generated certificate lives in `.labhairliom_cert.pem` and
`.labhairliom_key.pem` in the database directory. The private key is `chmod
600`.

### Relay controls

Run `python server/relay.py --gui` to open the relay control window. It shows
whether the relay is listening, the active peer/room count, and offers a
Start/Stop button. Enable **Host through Tor (.onion)** before starting to
create an ephemeral onion service; its address appears in the status area.
This requires a local Tor daemon with its ControlPort enabled (default
`127.0.0.1:9051`). The onion service is removed when the relay stops. The
packaged Windows relay opens this window when launched normally; pass
`--no-gui` to use its console mode.

**Relay TLS flags**: `--tls` (default), `--no-tls`, `--certfile PATH`,
`--keyfile PATH`.

**Attachment cap**: `--max-attachment-size BYTES` (default `0` = no
application-level cap; the transport frame ceiling is 32 MiB).

### Upload privacy

Images are re-encoded as metadata-free WebP and sent with the neutral name
`image.webp`; source filenames and embedded EXIF/GPS/device metadata are not
copied. Other file formats are sent only after a warning and confirmation,
because the app cannot safely scrub every document, archive, audio, or video
format. Choosing **Send anyway** displays a red warning that identifying
metadata was not stripped.

## Flet GUI

The Flet GUI (`client/gui_flet.py`) provides a modern Discord-like interface built on Flutter:

- **Server bar** — left sidebar with server icons, DM, voice controls, viewer/screen/camera buttons
- **Channel panel** — channel list with text/voice channels, voice member display, search panel
- **Chat view** — message list with role-colored names, inline image preview, file attachment display
- **Member panel** — right sidebar grouped by role with role-colored names
- **Server settings** — tabbed dialog for server name/icon, channel management, role management
- **User settings** — profile editor with avatar upload, status, bio, camera/monitor selection
- **Audio settings** — mic/speaker device selection, volume, noise gate/suppression
- **Invite dialog** — create, list, copy, and delete invite codes
- **Context menu** — right-click messages for reactions, edit, delete, reply, copy
- **Emoji picker** — quick reaction picker with common emojis

### Audio noise filtering

The Audio Settings dialog provides three mic filter modes:

| Mode | Description |
|------|-------------|
| **Off** | No filtering (raw mic input) |
| **Noise Gate** | Silences mic when volume is below threshold. Good for cutting background hum between speech. |
| **Noise Suppression** | Estimates and removes constant background noise (fans, keyboard clicks). Calibrates from the first 30 frames of silence. |

Adjust the threshold slider to control how aggressively the gate cuts audio.

### Avatars & Server Icons

- **User avatars**: Click "Choose Image" in User Settings to upload a PNG/JPG/GIF. Images are resized to 128x128 and sent as base64.
- **Server icons**: Click the server settings cog, then "Choose Image" under Server Icon. Images are resized to 128x128 and stored as data URLs.
- Server bar buttons display icon images when set, otherwise show the first letter of the server name.

## Building

Full, platform-specific instructions are in **[BUILDING.md](BUILDING.md)** for:

- Windows 10/11
- Debian / Ubuntu
- CachyOS / Arch Linux
- macOS on Intel and Apple Silicon (M-series)
- Android (Buildozer / python-for-android)

Quick reference:

```bash
# Run from source (any desktop OS)
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python server/relay.py --port 9473
python client/gui_flet.py

# Standalone desktop client (bundles the Flet/Flutter runtime)
pip install -r requirements-build.txt
mkdir -p build-flet && cd build-flet
flet pack ../client/gui_flet.py -n labhairliom-client -y
cd ..

# Standalone relay
pyinstaller labhairliom-relay.spec

# Android (Linux or WSL2)
pip install buildozer cython
buildozer android debug
```

Generated binaries are written to `build-flet/dist/` (GUI), `dist/` (relay),
and `bin/` (Android).
Pushing a `v*` tag runs the cross-platform build in
`.github/workflows/release.yml`.

### Android app

The Android app reuses the same crypto, protocol, and codec layers as the desktop client. It features:

- Connection screen with host/port/room/name fields
- Chat with inline message display
- Mic / Camera / Screen toggle buttons
- Image and file sharing via Android file picker
- E2E encryption (X25519 + ChaCha20-Poly1305)
- Camera via Camera1 API (front-facing, 320x240 preview)
- Screen capture via MediaProjection API with foreground service (Android 14+)
- Mic/speaker via AudioRecord/AudioTrack (16 kHz ADPCM)

## Canvas viewer

The Canvas viewer renders screen share as JPEG in a browser with system audio playback. Open it from the viewer control in the left server bar; the Flet UI also has an embedded viewer window.

The viewer captures system audio (what plays through your speakers) from the sharing PC via PipeWire/PulseAudio monitor source and streams it to the browser. Click **Enable Sound** in the browser to start audio playback (required by browser autoplay policy).

**System dependencies for audio capture** (Linux only):
- `pactl` (PulseAudio/PipeWire) — for finding the audio monitor source
- `pw-record` (PipeWire) — for capturing system audio

## Architecture

```
┌────────────┐     ciphertext      ┌─────────────┐     ciphertext    ┌────────────┐
│  Client A  │ ───────────────────►│ Blind relay │──────────────────►│  Client B  │
│            │◄─────────────────── │  (no keys)  │◄──────────────────│            │
└─────┬──────┘                     └─────────────┘                   └─────┬──────┘
      │                                                                    │
      ├─ X25519 identity + ephemeral (triple-DH style) ────────────────────┤
      ├─ HKDF-SHA256 → directional ChaCha20-Poly1305 ──────────────────────┤
      ├─ Chat: JSON text ──────────────────────────────────────────────────┤
      ├─ Voice: ADPCM/ima-v1 frames (20 ms, 16 kHz) ───────────────────────┤
      ├─ Video: LABHAIR-LIOM/1.0 frames ───────────────────────────────────┤
      ├─ Image: WebP + ASCII preview ──────────────────────────────────────┤
      ├─ File: raw bytes + metadata ───────────────────────────────────────┤
      └─ Control: key exchange, media presence, peer info ─────────────────┘
```

### E2E crypto

1. Each client has a persistent **X25519 identity** key plus an **Ed25519 signing key** (`identity.json`, chmod 600). The signing key signs the X25519 key, binding them into one identity.
2. On peer join, both send signed **ephemeral** public keys. `KEY_EXCHANGE` carries `identity_pub`, `signing_pub`, `identity_sig`, `ephemeral_pub`, and `ephemeral_sig` over `sender|recipient|identity|ephemeral`.
3. Session material = `ECDH(eph,peer_eph) || ECDH(id,peer_eph) || ECDH(eph,peer_id)`.
4. HKDF derives two directional **chain keys** (initiator/responder ordered by identity).
5. Each message gets `HKDF(chain, counter)` as its AEAD key, then the chain ratchets. A bounded skipped-key cache handles out-of-order delivery; replayed or too-old counters are rejected.
6. Nonces are counters. AAD binds `from|to|msg_type`. The relay also drops any forwarded packet whose `from` does not match the connection identity.
7. The **User Settings → Security** section shows your fingerprint and the fingerprints of connected room peers; verified fingerprints are pinned and a changed identity is rejected.

The identity is stored in `identity.json` under the config directory (chmod
600). Use `--identity PATH` to keep separate room identities for separate
profiles, and back the file up if you rely on fingerprint verification.

### Server-mode E2E trust model

Channel messages, thread messages, DMs, and attachments are encrypted on the
client with a random per-message key. The key is wrapped to every current
recipient with static-static X25519 ECDH + HKDF, and the envelope is signed
with the sender’s Ed25519 key. The relay stores and forwards the envelope.

**This is not zero-trust.** Exactly what the relay can and cannot do:

- It cannot read message bodies or attachments if the public-key directory is
  correct.
- It stores and serves public keys. A compromised relay can replace a member’s
  X25519/Ed25519 public key with its own, receive wrapped message keys, and
  decrypt. This is detectable only by comparing fingerprints out of band.
- There is no transparency log or append-only key history. A malicious relay
  can show different keys to different users.
- It sees metadata: sender/recipient IDs, channel/thread/server membership,
  timestamps, message sizes, recipient lists, reactions, pins, typing/presence,
  roles, invites, and public keys.
- It can withhold, reorder, drop, delay, or replay messages; it can suppress
  key publication or add a phantom member whose key it controls (subject to
  fingerprint pinning).
- Server-mode messages have **no forward-secrecy ratchet**. Each message has a
  random key, but a compromised long-term identity key can unwrap messages
  addressed to it. The room-mode ratchet does not apply.
- One identity file per install. Logging in from a second device normally
  creates a new key and publishes it, so older messages are not readable there.
  **User Settings → Security → Export backup** writes a passphrase-encrypted
  copy of the identity; restore it before signing in on the new device to
  decrypt older messages. The backup file contains the private keys — protect
  it and the passphrase. The relay never stores this backup.
- Messages are wrapped only for the recipients known at send time. A member
  who joins a channel, thread, or server later cannot decrypt earlier
  messages unless someone re-shares them.
- Legacy plaintext messages and old channel-key attachments remain readable to
  the relay and server-side search; only new E2E envelopes get the protections
  above.
- Server-side search only covers legacy plaintext. E2E messages are searched
  locally in the open channel.
- Reactions, pins, edits, and deletions are metadata operations; their content
  is encrypted, but their existence is relay-visible.

Mitigation: **User Settings → Security** lists server-member fingerprints and
lets you pin them. Pinned keys are checked when sending and receiving; a key
change is rejected. Unpinned members are trust-on-first-use.

All current recipients must have published E2E keys. If a member has not, the
client refuses to send rather than silently downgrading that message to
plaintext. This means mixed old/new clients cannot exchange E2E messages until
the old clients are updated.

### Moving to a new device

**User Settings → Security → Export backup** writes a passphrase-encrypted
identity backup (Argon2id + AES-256-GCM, chmod 600). On the new device, use
**Restore identity backup** on the sign-in screen *before* signing in. The
restored identity publishes the same public key, so channel, DM, and thread
history addressed to the old key decrypts normally.

Caveats:

- The backup file contains your private keys. Anyone with the file and the
  passphrase can impersonate you and read messages addressed to you. Store it
  offline and use a strong passphrase.
- The relay never stores the backup and cannot recover it. If you lose the file
  and passphrase, old messages addressed to that key are unrecoverable.
- Restoring *after* signing in publishes the restored key late. Messages sent
  to the temporary key in between cannot be decrypted by the restored identity.
- Restored keys change the fingerprint seen by contacts. They will need to
  re-verify you if they pinned the temporary/new fingerprint.
- Close the old device/session before signing in on the new one. The relay
  currently allows one connection per username, so a simultaneous second
  session with the same name is rejected.
- The backup does not contain message history itself; it restores the key that
  lets the client decrypt history still stored by the relay.

### Database encryption

The relay uses AES-256-GCM field-level encryption and it is **on by default**
(`--no-encrypt-db` disables it). Encrypted fields include:

- usernames, emails, display names, avatars, biographies, custom statuses
- online status, `created_at`, `last_seen`, `updated_at`, `deleted_at`, `edited_at`, `joined_at`, `pinned_at`
- server/channel names and topics, roles, messages, DMs, attachments
- channel encryption keys, invite codes, friend-request statuses and reasons

Timestamps and statuses are deliberately kept encrypted. Queries that need to
order or filter them do so after decryption in Python; message history and
conversation lists order by numeric IDs instead of timestamps.

Because random-nonce ciphertext cannot be compared, the relay maintains keyed
HMAC indexes for usernames, emails, invite codes, reaction emojis, and message
search words. Message search is therefore **whole-word and AND-based**: searching for
`quick` finds `the quick brown fox`, searching for `quick fox` finds it too,
but a partial word may not match. The indexes are opaque hashes, not
plaintext.

Existing databases are migrated automatically on startup: legacy plaintext
timestamps/statuses, avatar BLOBs, and invite codes are encrypted, lookup
hashes are recomputed, and the search/reaction token indexes are rebuilt. The
relay stores an encrypted key-check marker and refuses to start with the wrong
master key.

The master key is stored in `.labhairliom_key` (chmod 600). It protects a
stolen database file; it does **not** protect against an attacker who already
controls the relay host or can read that key file. Back it up separately.

Some structural metadata necessarily stays plaintext so SQLite can join and
index rows: row IDs, foreign keys, server/channel membership rows, ownership,
boolean flags (`is_read`, `is_edited`, `is_archived`), permission bitmasks,
channel positions, and invite use counts. If you also need to hide the social
graph and schema, use full-disk encryption or a SQLCipher-backed SQLite build.

### PostgreSQL

Use `--db-url postgresql://user:pass@host/dbname` (or pass the URL to
`--db`). The schema is created on first connect and the same encrypted-field
layout is used. Timestamp columns are `TEXT` because encrypted values are
opaque strings; existing PostgreSQL databases are migrated on first connect.
An optional integration test is included:

```bash
LABHAIR_TEST_PG_URL=postgresql://user@127.0.0.1:5432/labhair_test \
  .venv/bin/python -m pytest tests/test_postgres.py -q
```

### Voice channels

Voice channels track connected members. Click a voice channel to join; click another to switch (with confirmation dialog). Voice members are displayed under each voice channel with mic icons.

### Screen capture backends (Wayland-safe)

`mss` often returns **black frames on Wayland**. The client probes backends in order and keeps the first that yields a real image:

| Backend | When it works | FPS |
|---------|---------------|-----|
| **gpu-screen-recorder** | Wayland (GPU-accelerated, persistent pipe mode) | ~27 |
| **grim** | wlroots (Sway, Hyprland, ...) | ~15 |
| **spectacle** | KDE Plasma / kwin_wayland | ~2 |
| **mss** | X11 (fast) | ~30 |
| **ImageMagick** | `magick import` / `import` fallback | ~3 |

`gpu-screen-recorder` uses a **persistent streaming mode**: one long-lived process encodes H264/MPEG-TS to a pipe, decoded in real-time by ffmpeg. This achieves ~27 fps vs ~2 fps with per-frame subprocess spawning.

Choose the capture monitor in **Audio Settings → Screen / Monitor**. The active backend and grab timing are logged at startup. Screen sharing is toggled from the left control bar.

### ADPCM voice

| Property | Value |
|----------|--------|
| Sample rate | 16 kHz mono (resampled from the device rate) |
| Frame | 20 ms (320 samples) |
| Bitrate | 64 kb/s active |
| DTX | silence suppression with SID frames |
| Payload tag | `ADPCM/ima-v1` |

IMA/DVI ADPCM is a public-domain algorithm with no patents. Ultra-low CPU cost.

### System audio (viewer)

The Canvas viewer captures system audio from the screen-sharing PC via PipeWire/PulseAudio's monitor source:

- Uses `pactl info` to find the default output sink
- Constructs `<sink>.monitor` source name
- Captures via `pw-record` at 16 kHz mono
- Streams to browser via HTTP polling (`GET /audio`)
- Browser decodes PCM and plays via Web Audio API

This captures everything playing through the speakers (browser audio, videos, music, games, system sounds).

### Image sharing

Images are converted to WebP on send (quality 80) to save bandwidth and a small preview is included in the payload. Use the attachment button in the composer to send an image; received images can be saved with the download action. Files are stored under `~/.local/share/labhairliom/images/` on Linux (or `$XDG_DATA_HOME/labhairliom/images/`) or `%LOCALAPPDATA%\labhairliom\images` on Windows.

### File sharing

Use the attachment button in the composer to send a file. Channel filenames are
replaced with a neutral extension (`file.pdf`, `image.webp`, …); MIME type and
size remain visible so the receiver can open the file.

The relay's optional attachment cap is set with
`--max-attachment-size BYTES` (default `0` = no application-level cap). The
hard transport ceiling is **32 MiB per frame**, so a single attachment is
practically limited to roughly 24 MiB after base64/JSON overhead. In
server-mode E2E the attachment bytes are base64-encoded in the payload and the
ciphertext is base64-encoded again in the envelope, so the practical file
ceiling is lower (roughly 18 MiB). The relay applies the cap to the encrypted
envelope, because it cannot inspect the plaintext attachment. Set a lower cap
if the relay accepts untrusted users. Older clients with the previous 1 MiB
frame limit must be updated to exchange larger attachments.

New attachments are encrypted inside the server-mode E2E envelope, so the relay stores ciphertext. Legacy attachments created by older clients used a relay-issued per-channel AES-256-GCM key; the relay holds that key, so **legacy attachments are not E2E**. The same is true of legacy plaintext messages. See the server-mode trust model above and `SECURITY_FIX_PLAN.md` for what remains relay-visible.

## Tests

```bash
# Install the dev test runner once
.venv/bin/pip install -r requirements-dev.txt

# Run all tests
.venv/bin/python -m pytest tests/ -v

# Run specific test suites
.venv/bin/python -m pytest tests/test_relay_authorization.py -v # Relay ACL regressions
.venv/bin/python -m pytest tests/test_tls.py -v                 # TLS pinning / trust
.venv/bin/python -m pytest tests/test_encryption_at_rest.py -v  # Encrypted DB fields
.venv/bin/python -m pytest tests/test_room_crypto.py -v         # Signed room identity
.venv/bin/python -m pytest tests/test_server_e2e.py -v          # Server-mode E2E envelopes
.venv/bin/python -m pytest tests/test_identity_backup.py -v     # Encrypted identity backup
.venv/bin/python -m pytest tests/test_message_manager.py -v     # Message tests
.venv/bin/python -m pytest tests/test_dm_friend.py -v           # DM & friend tests
.venv/bin/python -m pytest tests/test_member_manager.py -v      # Member management tests
.venv/bin/python -m pytest tests/test_codecs_crypto.py -v       # Crypto & codec tests

# Optional PostgreSQL integration test
LABHAIR_TEST_PG_URL=postgresql://user@127.0.0.1:5432/labhair_test \
  .venv/bin/python -m pytest tests/test_postgres.py -q

# Legacy test runner
.venv/bin/python tests/test_codecs_crypto.py
```

## Layout

```
Labhair-liom/
  server/
    relay.py                     # stateful relay with auth, servers, channels, DMs
    auth_handler.py              # register, login, password management
    server_manager.py            # server CRUD, join/leave, search, invite-only enforcement
    channel_manager.py           # channel CRUD with permission checks
    message_manager.py           # persistent message send/history/edit/delete/reactions
    dm_manager.py                # DM send/history/conversations/mark-read
    friend_manager.py            # friend add/accept/remove/list/pending
    member_manager.py            # kick/ban/unban/member list with permission checks
    role_manager.py              # roles, permissions, assign/remove
    thread_manager.py            # thread create/join/leave/messages/archive
  client/
    main.py                      # headless ChatClient backend (GUI + Android)
    gui_flet.py                  # Flet desktop UI entry point (the only desktop UI)
    audio_io.py                  # mic/speaker + ADPCM + noise gate/suppression
    video_io.py                  # camera + Labhair-liom + screen loop
    screencap.py                 # desktop capture backends + persistent GSR
    web_viewer.py                # Canvas viewer HTTP server + audio capture
    flet_app/                    # Flet GUI components
      app.py                     # main layout, callbacks, state management
      connect_page.py            # auth page with password hints
      server_bar.py              # server rail with icons, voice controls, viewer
      channel_panel.py           # channel list with search, settings, voice display
      chat_view.py               # messages with role colors, attachments, context menu
      member_panel.py            # member sidebar grouped by role
      dialogs.py                 # server settings, user settings, invite, status dialogs
      audio_settings.py          # mic/speaker device + volume + noise filter dialog
      dm_view.py                 # direct message view
      thread_panel.py            # thread sidebar
      viewer.py                  # video viewer with JPEG frame switching
      theme.py                   # Discord dark color constants
    android_app/
      __init__.py
      main.py                    # Kivy mobile UI (connection + chat screens)
      android_audio.py           # mic/speaker via Java AudioRecord/AudioTrack
      android_video.py           # camera (Camera1) + screen (MediaProjection)
      foreground_service.py      # Android 14+ MediaProjection foreground service
  shared/
    crypto.py                    # X25519 + ChaCha20-Poly1305
    protocol.py                  # length-prefixed packets + MsgType enums
    adpcm.py                     # IMA/DVI ADPCM voice codec (16 kHz)
    labhair_liom.py              # Labhair-liom codec (PIL, no cv2 required)
    image_share.py               # WebP image sharing
    file_share.py                # generic file transfer
    database.py                  # async SQLite/PostgreSQL (users, servers, channels, messages, etc.)
    encryption.py                # AES-256-GCM field-level encryption for database
    auth.py                      # bcrypt password hashing, session manager
    settings.py                  # client settings (camera, screen, audio preferences)
    identity.py                  # persistent X25519 + Ed25519 identity (room/server E2E)
    tls.py                       # TLS contexts, TOFU pinning, known_hosts
    upnp.py                      # UPnP IGD port mapping
    privacy.py                   # metadata scrubbing for shared files
  tests/
  requirements.txt
  requirements-build.txt         # PyInstaller + Flet CLI build tools
  requirements-dev.txt           # pytest test tools
  BUILDING.md                    # platform build guide (Windows/Linux/macOS/Android)
  buildozer.spec                 # Android APK build config (API 35)
  build.py                       # Windows .exe build script
  labhairliom-relay.spec          # PyInstaller spec (relay)
  labhairliom-client.spec         # PyInstaller spec (GUI client)
```

## Notes

- **Discord-like features**: The relay maintains persistent state in SQLite (users, servers, channels, messages, roles, DMs, friendships). Users register accounts and authenticate with bcrypt-hashed passwords. Messages are stored and can be retrieved with history.
- **Invite-only**: All servers require an invite code to join. Direct server joins are disabled. Create invites from the server settings dialog.
- **Server limit**: Each user can own a maximum of 5 servers. Delete a server before creating a new one if at the limit.
- **Permissions**: Role-based permissions with granular flags (KICK_MEMBERS, BAN_MEMBERS, MANAGE_SERVER, etc.). The default @everyone role is deliberately limited: it cannot kick, ban, manage channels, manage the server, or administer the server.
- **Noise filtering**: The VoiceEngine supports three mic modes: none, noise gate (RMS threshold), and noise suppression (adaptive noise floor estimation).
- **Security**: Room mode uses persistent signed identities, signed key exchange, a per-message chain ratchet (forward secrecy), and replay rejection. Server mode now encrypts channel messages, thread messages, DMs, and attachments on the client, but the relay is still the public-key directory and sees metadata. A compromised relay can substitute keys unless you pin member fingerprints in **User Settings → Security**; there is no transparency log, so this is **not zero-trust**. Server-mode messages also have no forward-secrecy ratchet. An encrypted, passphrase-protected identity backup can be exported and restored on a new device to read history addressed to the same key; it is local-only and the relay never stores it. At rest, sensitive fields (including statuses and timestamps) are AES-256-GCM encrypted and keyed hash indexes support login/search without plaintext. See `SECURITY_FIX_PLAN.md` for the remaining work.
- **Auth throttling**: registration/login are limited to 10 attempts per minute per source IP. The relay's connection cap counts TCP connections (not room members).
- **Headless**: Without a camera, video still streams an animated test pattern. If no mic/speaker is available, the UI reports the device error when voice is enabled.
- **Audio capture**: System audio in the viewer requires PipeWire or PulseAudio with monitor/loopback support. On PipeWire, `pw-record` and `pactl` must be installed. On PulseAudio, `parec` may be used instead. On Windows, WASAPI loopback is used automatically.
- **UPnP**: The relay can auto-map its port via UPnP IGD when started with `--upnp` (opt-in). Requires `miniupnpc` (included in `requirements.txt`) and falls back gracefully if no gateway is found.
- **Tor**: The relay can create an ephemeral hidden service with `--tor` (requires Tor with ControlPort enabled and the `stem` library).
- **Flet GUI**: Run `python client/gui_flet.py` for the only desktop interface. Supports voice, video, screen share, noise filtering, avatars, server icons, invites, and server settings.
- **Android**: Built with Buildozer + python-for-android. Camera uses Camera1 API (pyjnius cannot proxy Camera2's abstract StateCallback). Screen capture uses MediaProjection API with a foreground service (required on Android 14+). The Java `ScreenCaptureHelper` class is compiled into the APK via `android.add_src = src`.
- **Not affiliated with Discord**: Labhair-liom is an independent project. It is not affiliated with, endorsed by, or sponsored by Discord Inc. The interface is inspired by common chat-app layouts; all assets and the palette are original.

## Licenses

### Third-party dependencies

| Dependency | License |
|------------|---------|
| [cryptography](https://github.com/pyca/cryptography) | Apache-2.0 / BSD-3-Clause (dual) |
| [numpy](https://github.com/numpy/numpy) | BSD-3-Clause |
| [Pillow](https://github.com/python-pillow/Pillow) | MIT-CMU |
| [mss](https://github.com/BoboTiG/python-mss) | MIT |
| [python-socks](https://github.com/romis2012/python-socks) | Apache-2.0 |
| [miniupnpc](https://miniupnp.tuxfamily.org/) | BSD-3-Clause |
| [sounddevice](https://github.com/spatialaudio/python-sounddevice) | MIT |
| [opencv-python-headless](https://github.com/opencv/opencv-python) | Apache-2.0 |
| [aiosqlite](https://github.com/omnilib/aiosqlite) | MIT |
| [bcrypt](https://github.com/pyca/bcrypt) | Apache-2.0 |
| [asyncpg](https://github.com/MagicStack/asyncpg) | Apache-2.0 |
| [flet](https://github.com/flet-dev/flet) / flet-desktop | Apache-2.0 |
| [pyperclip](https://github.com/asweigart/pyperclip) | BSD |
| [pyspellchecker](https://github.com/barrysteyn/pyspellchecker) | MIT |
| [stem](https://gitlab.torproject.org/tpo/core/stem) | LGPL-3.0 |

**Notes:**
- **stem** (LGPL-3.0) is an optional dependency used only for Tor relay control. It is installed separately via `pip install stem` and loaded dynamically — it is not linked into or bundled with this project's code. Bundled Windows/Android builds do not include it.
- The **IMA/DVI ADPCM** codec (`shared/adpcm.py`) implements a public-domain algorithm with no patents.
- No third-party source code is vendored into this repository; all dependencies are installed from PyPI.
