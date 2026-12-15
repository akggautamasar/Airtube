import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

import bot
from deploy import setup_telegram


def message(uid, kind="private"):
    return {
        "chat": {"type": kind, "id": uid},
        "from": {"id": uid},
        "text": "/start pairing-code",
    }


class BotTest(unittest.TestCase):
    def test_pairing_and_auth(self):
        self.assertIsNone(bot.private_sender(message(32, "group")))
        self.assertIsNone(bot.private_sender({**message(32), "from": {"id": 24}}))
        self.assertIsNone(
            bot.private_sender({**message(32), "from": {"id": 32, "is_bot": True}})
        )
        self.assertEqual(bot.private_sender(message(32)), 32)

        def call(method, **kwargs):
            if method == "getMe":
                return {"username": "TestBot"}
            if method == "getWebhookInfo":
                return {}
            if method == "getUpdates":
                return [
                    {"update_id": i, "message": m}
                    for i, m in enumerate(
                        [
                            message(23, "group"),
                            {**message(22), "text": "/start wrong"},
                            message(32),
                        ]
                    )
                ]
            self.assertEqual(kwargs["chat_id"], 32)

        with patch("builtins.print"):
            self.assertEqual(setup_telegram.pair(call, "pairing-code"), ("TestBot", 32))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / ".telegram.env"
            setup_telegram.save(path, "dummy", 32, "https://air.test")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertIn("TELEGRAM_OWNER_ID=32", path.read_text())

    def test_quality(self):
        scan = {
            "scan": "s",
            "formats": [
                dict(video=True, audio=False, width=3840, height=2160, id="4k"),
                dict(video=True, audio=False, width=1080, height=1920, id="full"),
                dict(video=True, audio=True, width=1280, height=720, id="small"),
                dict(video=False, audio=True, id="audio"),
            ],
        }
        self.assertEqual(
            bot.choose(scan, "/best"), {"scan": "s", "primary": "4k", "audio": "audio"}
        )
        self.assertEqual(bot.choose(scan, "/video")["primary"], "full")
        self.assertEqual(bot.choose(scan, "/720"), {"scan": "s", "primary": "small"})
        self.assertEqual(bot.choose(scan, "/audio")["primary"], "audio")
        scan["formats"].pop()
        self.assertTrue(bot.choose(scan, "/audio")["extract_audio"])
        scan["formats"] = [dict(video=False, audio=False, photo=True, id="photo")]
        with self.assertRaises(bot.UserError):
            bot.choose(scan, "/audio")

    def test_private_transfer(self):
        telegram_requests = []

        def tg(req):
            self.assertNotIn("authorization", req.headers)
            telegram_requests.append(req)
            return httpx.Response(200, json={"ok": True, "result": True})

        def backend(req):
            self.assertIn("authorization", req.headers)
            if req.url.path == "/inspect":
                self.assertTrue(json.loads(req.content)["photo"])
                return httpx.Response(
                    200,
                    json={
                        "scan": "abc",
                        "title": "Example",
                        "formats": [
                            dict(id="original", video=False, audio=False, photo=True)
                        ],
                    },
                )
            if req.url.path == "/jobs":
                self.assertEqual(
                    json.loads(req.content), {"scan": "abc", "primary": "original"}
                )
                return httpx.Response(200, json={"id": "j"})
            if req.url.path == "/jobs/j":
                return httpx.Response(
                    200,
                    json={
                        "state": "Ready",
                        "size": 8,
                        "title": "Example",
                        "ext": "jpg",
                    },
                )
            self.assertEqual(req.url.path, "/jobs/j/file")
            return httpx.Response(200, content=b"testfile")

        with (
            httpx.Client(
                base_url="https://telegram.test/botFAKE/",
                transport=httpx.MockTransport(tg),
            ) as client,
            httpx.Client(
                base_url="http://airtube:8080",
                auth=("air", "testing-only"),
                transport=httpx.MockTransport(backend),
            ) as api,
        ):
            b = bot.Bot(client, api, 32, "https://air.test")
            b.handle("/photo https://photo.example/a")
            self.assertEqual(telegram_requests[-1].url.path, "/botFAKE/sendPhoto")
            self.assertIn(b"testfile", telegram_requests[-1].content)
            self.assertIn(b"Example.jpg", telegram_requests[-1].content)
            card = bot.Card(b, "https://example.org/v")
            card.scan = {"title": "Film"}
            b.deliver(
                "/jobs/big/file",
                dict(size=bot.UPLOAD_LIMIT + 1, title="Film", ext="mkv"),
                card,
                "/best",
            )
            msg = json.loads(telegram_requests[-1].content)
            self.assertIn("https://air.test/jobs/big/file", msg["text"])
            self.assertNotIn("testing-only", msg["text"])
            self.assertEqual(msg["chat_id"], 32)
            self.assertTrue(msg["link_preview_options"]["is_disabled"])

    def test_poll_ignores_other_people(self):
        replies = []

        def tg(req):
            method = req.url.path.split("/")[-1]
            if method == "setMyCommands":
                self.assertEqual(
                    json.loads(req.content)["scope"], {"type": "chat", "chat_id": 32}
                )
                return httpx.Response(200, json={"ok": True, "result": True})
            if method == "getMe":
                return httpx.Response(
                    200, json={"ok": True, "result": {"username": "TestBot"}}
                )
            if method == "getUpdates":
                self.assertIn(
                    "callback_query", json.loads(req.content)["allowed_updates"]
                )
                if json.loads(req.content)["offset"]:
                    raise KeyboardInterrupt
                updates = [
                    {"update_id": i, "message": {**message(uid, kind), "text": "/help"}}
                    for i, (uid, kind) in enumerate(
                        [(15, "private"), (32, "group"), (32, "private")], 1
                    )
                ]
                return httpx.Response(200, json={"ok": True, "result": updates})
            replies.append(json.loads(req.content))
            return httpx.Response(200, json={"ok": True, "result": True})

        with (
            httpx.Client(
                base_url="https://telegram.test/", transport=httpx.MockTransport(tg)
            ) as client,
            httpx.Client(
                base_url="http://airtube:8080",
                transport=httpx.MockTransport(
                    lambda r: httpx.Response(200, json={"ok": True})
                ),
            ) as api,
        ):
            b = bot.Bot(client, api, 32, "https://air.test")
            with self.assertRaises(KeyboardInterrupt):
                b.poll()
            self.assertEqual([r["chat_id"] for r in replies], [32])
