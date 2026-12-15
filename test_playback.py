"""Real FFmpeg output and a simulated Telegram + Airtube transport."""

import json
import subprocess
import tempfile
import unittest
from email.parser import BytesParser
from email.policy import default
from pathlib import Path
from unittest.mock import patch

import httpx

import bot
import telegram_media as tm


def fields(request):
    head = b"Content-Type: " + request.headers["Content-Type"].encode() + b"\r\n\r\n"
    parts = BytesParser(policy=default).parsebytes(head + request.content)
    return {
        part.get_param("name", header="Content-Disposition"): part.get_payload(
            decode=True
        )
        for part in parts.iter_parts()
    }


class PlaybackTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "source"
        self.sent = []
        self.reject = False

        def telegram(request):
            self.assertNotIn("authorization", request.headers)
            self.assertNotIn(b"secret-query", request.content)
            name = request.url.path.split("/")[-1]
            self.sent.append((name, request))
            if self.reject and name == "sendVideo":
                return httpx.Response(400, json={"ok": False})
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})

        def backend(request):
            path = request.url.path
            if path == "/inspect":
                return httpx.Response(
                    200,
                    json={
                        "title": "Song <HD> & friends",
                        "scan": "test",
                        "duration": 2,
                        "channel": "Air & Co",
                        "thumbnail": "https://thumb.example/pic.jpg",
                        "formats": [
                            dict(
                                id="high",
                                video=True,
                                audio=False,
                                width=1920,
                                height=1080,
                                codec="avc1",
                            ),
                            dict(
                                id="mid", video=True, audio=True, width=1280, height=720
                            ),
                            dict(id="music", video=False, audio=True, ext="m4a"),
                        ],
                    },
                )
            if path == "/jobs":
                return httpx.Response(200, json={"id": "test"})
            if path == "/jobs/test":
                return httpx.Response(
                    200,
                    json={
                        "state": "Ready",
                        "size": self.source.stat().st_size,
                        "ext": "mkv",
                        "title": "Song",
                    },
                )
            if path == "/jobs/test/file":
                return httpx.Response(200, content=self.source.read_bytes())
            raise AssertionError(path)

        client = httpx.Client(
            base_url="https://telegram.test/", transport=httpx.MockTransport(telegram)
        )
        api = httpx.Client(
            base_url="http://airtube:8080", transport=httpx.MockTransport(backend)
        )
        self.addCleanup(client.close)
        self.addCleanup(api.close)
        self.bot = bot.Bot(client, api, 32, "https://air.test")
        self.url = "https://youtu.be/abcdefghijk?si=secret-query"

    def clip(self, codec="libx264", audio="aac"):
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=270x480",
                "-f",
                "lavfi",
                "-i",
                "sine",
                "-c:v",
                codec,
                "-threads",
                "2",
                "-c:a",
                audio,
                "-t",
                "2",
                "-f",
                "matroska",
                str(self.source),
            ],
            check=True,
        )

    def test_inline_video(self):
        self.clip()
        original = self.source.read_bytes()
        with patch.object(
            tm, "preview", return_value=("cover.jpg", b"test-cover", "image/jpeg")
        ):
            self.bot.handle("/video " + self.url)
        methods = [name for name, _ in self.sent]
        self.assertEqual(methods.count("sendMessage"), 1)
        self.assertIn("editMessageMedia", methods)
        self.assertIn("editMessageCaption", methods)
        self.assertEqual(methods[-2:], ["sendVideo", "deleteMessage"])
        self.assertNotIn("sendDocument", methods)
        preview = fields(self.sent[methods.index("editMessageMedia")][1])
        self.assertEqual(preview["message_id"], b"42")
        self.assertEqual(preview["cover"], b"test-cover")
        data = fields(self.sent[-2][1])
        self.assertEqual(data["supports_streaming"], b"true")
        self.assertEqual((data["width"], data["height"]), (b"270", b"480"))
        self.assertTrue(data["thumbnail"].startswith(b"\xff\xd8\xff"))
        self.assertLess(len(data["thumbnail"]), 200000)
        self.assertLess(data["video"].index(b"moov"), data["video"].index(b"mdat"))
        self.assertIn(b"Song &lt;HD&gt; &amp; friends", data["caption"])
        self.assertIn(b"#YouTube", data["caption"])
        self.assertIn(b"270p", data["caption"])
        self.assertIn(b"watch?v=abcdefghijk", data["caption"])
        output = self.root / "received.mp4"
        output.write_bytes(data["video"])
        v, a, duration = tm.inspect(output)
        self.assertEqual((v["codec_name"], a["codec_name"]), ("h264", "aac"))
        self.assertAlmostEqual(duration, 2, delta=0.15)
        self.assertEqual(original, self.source.read_bytes())
        buttons = json.loads(data["reply_markup"])["inline_keyboard"][0]
        self.assertEqual(buttons[0]["url"], "https://air.test/jobs/test/file")
        self.assertEqual(
            [button["text"] for button in buttons[1:]], ["Audio only", "720p"]
        )
        callback = {
            "id": "query",
            "message": {"chat": {"id": 32, "type": "private"}},
            "from": {"id": 32},
            "data": buttons[1]["callback_data"],
        }
        self.assertIsNone(self.bot.callback({**callback, "from": {"id": 66}}, False))
        self.assertIsNone(self.bot.callback(callback, True))
        self.assertEqual(self.bot.callback(callback, False), "/audio " + self.url)
        with patch.object(bot.time, "monotonic", return_value=10**12):
            self.assertIsNone(self.bot.callback(callback, False))

    def test_transcode_and_cancel(self):
        self.clip("mpeg4", "libopus")
        with self.assertRaises(tm.Cancelled):
            tm.prepare(self.source, "mkv", lambda: True, lambda _: None)
        upload = tm.prepare(self.source, "mkv", lambda: False, lambda _: None)
        v, a, duration = tm.inspect(upload.path)
        self.assertEqual((v["codec_name"], a["codec_name"]), ("h264", "aac"))
        self.assertAlmostEqual(duration, 2, delta=0.15)
        with patch.object(tm, "UPLOAD_LIMIT", 1000), self.assertRaises(tm.Unsuitable):
            tm.prepare(self.source, "mkv", lambda: False, lambda _: None)

    def test_native_audio(self):
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine",
                "-c:a",
                "libopus",
                "-t",
                "1",
                "-f",
                "webm",
                str(self.source),
            ],
            check=True,
        )
        with patch.object(tm, "preview", return_value=None):
            self.bot.handle("/audio " + self.url)
        self.assertEqual(self.sent[-2][0], "sendAudio")
        data = fields(self.sent[-2][1])
        self.assertEqual(data["performer"], b"Air & Co")
        self.assertIn(b"ftyp", data["audio"][:16])

    def test_document_requested_or_video_rejected(self):
        self.clip()
        with patch.object(tm, "preview", return_value=None):
            self.bot.handle("/file " + self.url)
            self.assertEqual(self.sent[-2][0], "sendDocument")
            self.assertEqual(
                fields(self.sent[-2][1])["document"], self.source.read_bytes()
            )
            self.reject = True
            self.bot.handle("/video " + self.url)
            self.assertEqual(self.sent[-2][0], "sendDocument")
            self.assertIn("sendVideo", [name for name, _ in self.sent])

    def test_progress_cancel_and_expired_buttons(self):
        card = self.bot.card = bot.Card(self.bot, self.url)
        card.begin()
        card.attach(
            {"title": "Air", "formats": [dict(id="v", video=True, audio=True)]},
            {"primary": "v"},
        )
        card.last_update = -5
        card.progress({"state": "Downloading", "percent": 37, "transferred": 2000000})
        msg = json.loads(self.sent[-1][1].content)
        self.assertEqual(msg["message_id"], 42)
        self.assertIn("37%", msg["text"])
        query = {
            "id": "cb",
            "from": {"id": 32},
            "message": {"chat": {"type": "private", "id": 32}},
            "data": "stop:old",
        }
        self.bot.callback(query, True)
        self.assertFalse(self.bot.cancelled)
        self.bot.callback({**query, "data": "stop:" + card.token}, True)
        self.assertTrue(self.bot.cancelled)
        with patch.object(self.bot, "optional", return_value=None):
            card.finish("Open original", "/jobs/test/file")
        self.assertIn(
            "https://air.test/jobs/test/file",
            json.loads(self.sent[-1][1].content)["text"],
        )
