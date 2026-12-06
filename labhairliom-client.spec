# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the Labhair-liom GUI client.

Prefer ``flet pack client/gui_flet.py -n labhairliom-client`` for standalone
desktop bundles.  This spec also works when ``flet-cli`` is installed, because
its PyInstaller hook supplies the Flet/Flutter runtime data.
"""

import os
ROOT = os.path.abspath(SPECPATH)

a = Analysis(
    [os.path.join(ROOT, "client", "main.py")],
    pathex=[ROOT],
    datas=[],
    hiddenimports=[
        "client",
        "client.gui_flet",
        "client.main",
        "client.flet_app",
        "client.flet_app.app",
        "client.flet_app.connect_page",
        "client.flet_app.server_bar",
        "client.flet_app.channel_panel",
        "client.flet_app.chat_view",
        "client.flet_app.member_panel",
        "client.flet_app.dialogs",
        "client.flet_app.dm_view",
        "client.flet_app.thread_panel",
        "client.flet_app.viewer",
        "client.flet_app.audio_settings",
        "client.flet_app.theme",
        "client.audio_io",
        "client.video_io",
        "client.screencap",
        "client.web_viewer",
        "shared",
        "shared.protocol",
        "shared.crypto",
        "shared.labhair_liom",
        "shared.adpcm",
        "shared.image_share",
        "shared.file_share",
        "shared.upnp",
        "shared.database",
        "shared.auth",
        "shared.encryption",
        "shared.settings",
        "shared.tls",
        "shared.identity",
        "server.auth_handler",
        "server.server_manager",
        "server.channel_manager",
        "server.role_manager",
        "server.message_manager",
        "server.dm_manager",
        "server.friend_manager",
        "server.member_manager",
        "server.thread_manager",
        "aiosqlite",
        "bcrypt",
        "asyncpg",
        "miniupnpc",
        "sounddevice",
        "numpy",
        "cv2",
        "PIL",
        "mss",
    ],
    hookspath=[],
    runtime_hooks=[],
    excludes=[],
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="labhairliom-client",
    debug=False,
    strip=False,
    upx=False,
    console=False,
    icon=None,
)
