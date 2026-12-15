import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

import bot
import bot_choices as bc
import telegram_media as tm


def fixture():
    return dict(
        scan="scan-one",
        title="Media",
        formats=[
            dict(
                id="v1080",
                video=True,
                audio=False,
                width=1920,
                height=1080,
                codec="vp9",
                ext="webm",
                size=10000000,
            ),
            dict(
                id="v720web",
                video=True,
                audio=False,
                width=1280,
                height=720,
                codec="vp9",
                ext="webm",
                size=4000000,
            ),
            dict(
                id="v720",
                video=True,
                audio=False,
                width=1280,
                height=720,
                codec="avc1.6400",
                ext="mp4",
                size=6000000,
            ),
            dict(
                id="v360",
                video=True,
                audio=True,
                width=640,
                height=360,
                codec="avc1",
                ext="mp4",
                size=2000000,
            ),
            dict(
                id="sound",
                video=False,
                audio=True,
                codec="opus",
                ext="webm",
                size=600000,
            ),
            dict(
                id="aac",
                video=False,
                audio=True,
                codec="mp4a.40.2",
                ext="m4a",
                size=700000,
            ),
        ],
    )


class SelectionTest(unittest.TestCase):
    def test_menu_matches_real_resolutions_and_audio(self):
        scan = fixture()
        menu = bc.menu(scan)
        self.assertEqual(len(menu), 5)
        self.assertIn("720p · Fast", menu[1].label)
        self.assertEqual(
            menu[1].choice, dict(scan="scan-one", primary="v720", audio="aac")
        )
        self.assertIn("~6.7 MB", menu[1].label)
        self.assertIn("Convert", menu[2].label)
        self.assertEqual(menu[2].choice["primary"], "v1080")
        self.assertEqual(menu[3].choice, dict(scan="scan-one", primary="aac"))
        self.assertEqual(menu[3].command, "/audio")
        self.assertEqual(menu[4].command, "/file")
        scan["formats"] = [dict(id="single", video=True, audio=True, ext="mp4")]
        self.assertTrue(bc.menu(scan)[1].choice["extract_audio"])

    def test_link_waits_for_button_and_reuses_scan_and_telegram_file(self):
        sent = []
        requests = []

        def telegram(req):
            method = req.url.path.split("/")[-1]
            sent.append((method, req))
            media = {"message_id": 44}
            if method == "sendVideo":
                media["video"] = {"file_id": "stored-video-id"}
            return httpx.Response(200, json={"ok": True, "result": media})

        def api(req):
            requests.append(req.url.path)
            if req.url.path == "/inspect":
                return httpx.Response(200, json=fixture())
            if req.url.path == "/jobs":
                self.assertEqual(
                    json.loads(req.content),
                    dict(scan="scan-one", primary="v720", audio="aac"),
                )
                return httpx.Response(200, json={"id": "ready"})
            if req.url.path == "/jobs/ready":
                return httpx.Response(
                    200, json={"state": "Ready", "size": 8, "ext": "mp4"}
                )
            if req.url.path == "/jobs/ready/file":
                return httpx.Response(200, content=b"not-used")
            raise AssertionError(req.url)

        with (
            httpx.Client(
                base_url="https://tg.test/", transport=httpx.MockTransport(telegram)
            ) as tg,
            httpx.Client(
                base_url="http://app:8080", transport=httpx.MockTransport(api)
            ) as app,
        ):
            b = bot.Bot(tg, app, 32, "https://air.test")
            url = "https://youtu.be/abcdefghijk"
            b.handle(url)
            self.assertEqual(requests, ["/inspect"])
            self.assertEqual(
                [method for method, _ in sent], ["sendMessage", "editMessageText"]
            )
            body = json.loads(sent[-1][1].content)
            buttons = body["reply_markup"]["inline_keyboard"]
            pick = buttons[1][0]["callback_data"]
            query = dict(
                id="q",
                message=dict(message_id=44, chat=dict(type="private", id=32)),
                **{"from": dict(id=32), "data": pick},
            )
            self.assertIsNone(b.callback({**query, "from": {"id": 44}}, False))
            self.assertIsNone(
                b.callback(
                    {
                        **query,
                        "message": dict(
                            message_id=99, chat=dict(type="private", id=32)
                        ),
                    },
                    False,
                )
            )
            self.assertIsNone(b.callback(query, True))
            work = b.callback(query, False)
            with (
                tempfile.TemporaryDirectory() as tmp,
                patch.object(tm, "thumbnail", return_value=None),
                patch.object(tm, "prepare") as prepare,
            ):
                file = Path(tmp) / "video.mp4"
                file.write_bytes(b"12345678")
                prepare.return_value = tm.Upload(
                    file, "video", "mp4", "video/mp4", 1, 1280, 720
                )
                b.process(work)
                self.assertEqual(requests.count("/inspect"), 1)
                self.assertEqual(requests.count("/jobs"), 1)
                self.assertIn("sendVideo", [method for method, _ in sent])
                b.process(b.callback(query, False))
                self.assertEqual(requests.count("/jobs"), 1)
                self.assertEqual(requests.count("/jobs/ready/file"), 1)
                replay = next(
                    req for method, req in reversed(sent) if method == "sendVideo"
                )
                self.assertEqual(json.loads(replay.content)["video"], "stored-video-id")
                self.assertEqual(prepare.call_count, 1)
            # Reopening the menu reuses metadata, but never extends its age.
            b.handle(url)
            self.assertEqual(requests.count("/inspect"), 1)
            with patch.object(
                bot.time, "monotonic", return_value=time.monotonic() + 1000
            ):
                self.assertIsNone(b.callback(query, False))
                b.handle(url)
                self.assertEqual(requests.count("/inspect"), 2)

    def test_dismiss_and_invalid_index(self):
        with httpx.Client(
            base_url="https://tg.test/",
            transport=httpx.MockTransport(
                lambda r: httpx.Response(
                    200, json={"ok": True, "result": {"message_id": 11}}
                )
            ),
        ) as tg:
            b = bot.Bot(tg, None, 32, "https://air.test")
            c = bot.Card(b, "https://youtu.be/abcdefghijk")
            c.id = 11
            c.scan = fixture()
            c.options = bc.menu(c.scan)
            c.waiting = True
            b.remember(c)
            q = {
                "id": "q",
                "from": {"id": 32},
                "message": {"message_id": 11, "chat": {"id": 32, "type": "private"}},
            }
            self.assertIsNone(b.callback({**q, "data": f"pick:{c.token}:99"}, False))
            self.assertIsNone(b.callback({**q, "data": f"dismiss:{c.token}"}, False))
            self.assertNotIn(c.token, b.menus)
            self.assertFalse(c.waiting)

    def test_streamable_mp4_skips_ffmpeg_and_best_avoids_loss(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fast.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=size=320x180",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine",
                    "-c:v",
                    "libx264",
                    "-threads",
                    "2",
                    "-c:a",
                    "aac",
                    "-t",
                    "1",
                    "-movflags",
                    "+faststart",
                    str(path),
                ],
                check=True,
            )
            with patch.object(
                tm, "render", side_effect=AssertionError("Unnecessary remux")
            ):
                result = tm.prepare(path, "mp4", lambda: False, lambda _: None)
                self.assertEqual(result.path, path)
                self.assertTrue(tm.fast_start(path))
            with (
                patch.object(
                    tm,
                    "inspect",
                    return_value=(
                        {
                            "index": 0,
                            "codec_name": "vp9",
                            "width": 1920,
                            "height": 1080,
                        },
                        None,
                        10,
                    ),
                ),
                self.assertRaises(tm.Unsuitable),
            ):
                tm.prepare(
                    path, "webm", lambda: False, lambda _: None, allow_conversion=False
                )
