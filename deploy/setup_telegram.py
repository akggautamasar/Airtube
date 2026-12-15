#!/usr/bin/env python3
"""Pair a new private bot from an interactive Oracle SSH session. No pip required."""

import getpass
import json
import os
import re
import secrets
import sys
import tempfile
import time
import urllib.request
from pathlib import Path


def pair(call, secret):
    name = call("getMe")["username"]
    if call("getWebhookInfo").get("url"):
        raise SystemExit(
            "This bot already uses a webhook. Create a dedicated bot in @BotFather."
        )
    print(
        f"Open this private link in Telegram now and press Start.\nhttps://t.me/{name}?start={secret}"
    )
    print("Do not share the link. Waiting up to 5 minutes…", flush=True)
    offset = 0
    end = time.monotonic() + 300
    while time.monotonic() < end:
        for update in call(
            "getUpdates", offset=offset, timeout=15, allowed_updates=["message"]
        ):
            offset = update["update_id"] + 1
            msg = update.get("message", {})
            chat = msg.get("chat", {})
            sender = msg.get("from", {})
            if (
                chat.get("type") == "private"
                and chat.get("id") == sender.get("id")
                and not sender.get("is_bot")
                and msg.get("text") == "/start " + secret
            ):
                owner = int(chat["id"])
                if owner <= 0:
                    continue
                call(
                    "sendMessage",
                    chat_id=owner,
                    text="Paired with Airtube. Once the server finishes starting, send /help or a media link.",
                )
                return name, owner
    raise SystemExit("Pairing expired. Run setup again for a new link.")


def save(path, token, owner, url):
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".telegram.env.")
    try:
        with os.fdopen(fd, "w") as file:
            file.write(
                f"TELEGRAM_BOT_TOKEN={token}\nTELEGRAM_OWNER_ID={owner}\nAIRTUBE_PUBLIC_URL={url}\n"
            )
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def main():
    if len(sys.argv) != 2 or not re.fullmatch(r"https://[a-zA-Z0-9.-]+", sys.argv[1]):
        raise SystemExit(
            "Usage: python3 deploy/setup_telegram.py https://your-host.example"
        )
    if not sys.stdin.isatty():
        raise SystemExit("Use an interactive terminal or ssh -t.")
    token = getpass.getpass("New @BotFather bot token (hidden): ").strip()
    if not re.fullmatch(r"[0-9]+:[a-zA-Z0-9_-]{30,}", token):
        raise SystemExit("Invalid token format. Paste only the new bot token.")

    def call(method, **data):
        request = urllib.request.Request(
            "https://api.telegram.org/bot" + token + "/" + method,
            json.dumps(data).encode(),
            {"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)["result"]

    try:
        name, owner = pair(call, secrets.token_urlsafe(24))
    except Exception:
        raise SystemExit(
            "Telegram pairing failed. Check connectivity, the token and that no other bot process is polling."
        ) from None
    save(
        Path(__file__).resolve().parents[1] / ".telegram.env", token, owner, sys.argv[1]
    )
    print(
        f"Paired @{name}. Start with sudo docker compose --profile telegram up -d --build"
    )


if __name__ == "__main__":
    main()
