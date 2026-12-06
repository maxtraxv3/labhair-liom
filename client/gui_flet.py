"""Flet desktop UI entry point for Labhair-liom.

Usage:
    python client/gui_flet.py [--host HOST] [--port PORT]

This is the only desktop interface.  The shared networking/state backend is
``client.main.ChatClient``; the Android app uses the same backend.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Add project root to path so "client" package is importable
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import flet as ft


def main():
    from shared.settings import Settings

    parser = argparse.ArgumentParser(description="Labhair-liom Flet GUI")
    parser.add_argument("--host", default="127.0.0.1", help="Relay host")
    parser.add_argument("--port", type=int, default=9473, help="Relay port")
    parser.add_argument("--room", default="lobby", help="Room name")
    parser.add_argument("--user", default="user", help="Display name")
    parser.add_argument(
        "--tls", dest="tls", action="store_true", default=Settings().last_tls,
        help="Connect via TLS (default)",
    )
    parser.add_argument(
        "--no-tls", dest="tls", action="store_false",
        help="Disable TLS (plain TCP; only for local/trusted networks)",
    )
    parser.add_argument(
        "--tls-fingerprint", default="",
        help="Pin the relay certificate SHA-256 (accepts aa:bb:… or aabb…)",
    )
    parser.add_argument(
        "--identity", default="",
        help="Path to the persistent room identity JSON (default: config dir)",
    )
    parser.add_argument(
        "--no-verify", action="store_true",
        help="Encrypt but do not authenticate the relay (explicit downgrade)",
    )
    args = parser.parse_args()

    def run_app(page: ft.Page):
        from client.main import ChatClient
        from client.flet_app.app import LabhairLiomApp

        client = ChatClient(
            host=args.host,
            port=args.port,
            room=args.room,
            user_id="",
            display=args.user,
            voice=False,
            video=False,
            screen=False,
            cam=0,
            monitor=0,
            ascii_w=120,
            ascii_h=40,
            ascii_fps=6,
            screen_w=1920,
            screen_h=1080,
            screen_fps=30,
            mode=5,
            pixel=False,
            tls=args.tls,
            tls_no_verify=args.no_verify,
            tls_fingerprint=args.tls_fingerprint,
            identity_path=args.identity,
        )

        LabhairLiomApp(page, client)

    ft.app(target=run_app)


if __name__ == "__main__":
    main()
