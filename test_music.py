"""Offline tests. Telegram, Saavn and extractor traffic never leaves the test."""

import io
import os
import subprocess
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

import bot
import bot_choices
import music
import telegram_media

os.environ.setdefault("AIRTUBE_PASSWORD", "music-test-only")
import app

SONG_ID = "K7pHpFNL"
URL = music.SONG + SONG_ID
TEST_TRACK = dict(title="Example", creator="An artist", source="JioSaavn", url=URL)
YOUTUBE = "https://www.youtube.com/watch?v=abcdefghijk"


class Web(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, val in dict(
            root=self.root, jobs={}, scans={}, music_search=music.Search()
        ).items():
            self.enterContext(patch.object(app, name, val))
        self.client = self.enterContext(TestClient(app.app))
        self.client.auth = ("air", app.password.decode())

    def test_auth_and_persistence(self):
        c = self.client
        for path in (
            "/music",
            "/music/settings",
            "/music/library",
            "/music/search?q=test",
        ):
            self.assertEqual(c.get(path, auth=None).status_code, 401)
        self.assertIn("Airtube Music", c.get("/music").text)
        self.assertIn('href="/music"', c.get("/").text)
        prefs = dict(source="YouTube Music", mode="audio", thumbnails=False)
        self.assertEqual(c.put("/music/settings", json=prefs).json(), prefs)
        self.assertEqual(
            c.put("/music/settings", json=dict(prefs, source="unknown")).status_code,
            422,
        )
        self.assertEqual(c.get("/music/settings").json(), prefs)
        self.assertEqual((self.root / "music-settings.json").stat().st_mode & 0o077, 0)
        path = "/music/library"
        c.post(path, json=dict(action="create", name="Training"))
        for name in ("Training", "Liked songs", "Training"):
            payload = dict(action="add", name=name, track=TEST_TRACK)
            self.assertEqual(len(c.post(path, json=payload).json()[name]), 1)
        self.assertEqual(music.library(self.root)["Training"][0]["url"], URL)
        self.assertFalse(
            c.post(path, json=dict(payload, action="remove")).json()["Training"]
        )
        self.assertNotIn(
            "Training", c.post(path, json=dict(action="delete", name="Training")).json()
        )
        self.assertEqual(
            c.post(path, json=dict(action="delete", name="Liked songs")).status_code,
            422,
        )
        self.assertEqual(len(c.get(path).json()["Liked songs"]), 1)

    def test_invalid_addresses(self):
        with patch.object(app, "inspect") as inspect:
            for url in (
                "https://127.0.0.1/private",
                URL + "&admin=true",
                URL + "/x",
                "http://internal/test",
            ):
                self.assertEqual(
                    self.client.post("/music/play", json={"url": url}).status_code, 422
                )
            inspect.assert_not_called()
        self.assertEqual(
            self.client.get("/music/search?q=hi&source=Unknown").status_code, 422
        )
        self.assertFalse(music.cdn("https://c.saavncdn.com.evil.test/foo"))
        self.assertFalse(music.cdn("https://localhost/a.mp4"))
        with patch.object(
            music,
            "api",
            return_value={"id": SONG_ID, "media_url": "https://example.com/f.mp4"},
        ):
            with self.assertRaisesRegex(ValueError, "No full audio"):
                music.resolve_song(SONG_ID)

    def test_parallel_search_fallback_cache(self):
        def extract(source, query, limit):
            if source == "SoundCloud":
                raise ValueError("Do not leak")
            return [dict(url=YOUTUBE, title="A song", duration=110)] * 2

        hits = dict(
            results=[
                dict(
                    id=SONG_ID,
                    title="Love &amp; music",
                    more_info=dict(
                        singers="Singer", vlink="https://example.com/preview.mp3"
                    ),
                    images={"500x500": "https://c.saavncdn.com/p.jpg"},
                ),
                dict(id="???", title="Ignore"),
            ]
        )
        with (
            patch.object(music, "api", return_value=hits) as provider,
            patch.object(app, "search_media", side_effect=extract),
        ):
            for _ in range(2):
                data = self.client.get("/music/search?q=song").json()
                self.assertEqual(data["unavailable"], ["SoundCloud"])
                self.assertEqual([r["url"] for r in data["tracks"]], [YOUTUBE, URL])
                self.assertEqual(data["tracks"][1]["title"], "Love & music")
                self.assertNotIn("preview", str(data))
            provider.assert_called_once_with("/search", query="song")

    def test_m4a_quality_fallback_range_and_replay(self):
        sample = self.root / "sample.m4a"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine",
                "-t",
                "1",
                "-c:a",
                "aac",
                str(sample),
            ],
            check=True,
        )
        audio = sample.read_bytes()
        urls = {
            f"{n}_KBPS": f"https://aac.saavncdn.com/example_{n}.mp4"
            for n in (96, 320, 160)
        }
        detail = dict(
            id=SONG_ID, song="Test", singers="Singer", media_urls=urls, duration="6:10"
        )
        seen = []

        @contextmanager
        def fetch(url, timeout):
            seen.append(url)
            response = io.BytesIO(b"unavailable" if "320" in url else audio)
            response.length = len(response.getvalue())
            yield url, response

        with (
            patch.object(music, "api", return_value=detail) as provider,
            patch.object(music.media, "fetch", side_effect=fetch),
        ):
            key = self.client.post("/music/play", json=dict(url=URL)).json()["id"]
            path = "/jobs/" + key
            for _ in range(200):
                job = self.client.get(path).json()
                if job["state"] in ("Ready", "Failed"):
                    break
                time.sleep(0.02)
            self.assertEqual(job["state"], "Ready", job)
            self.assertEqual(job["ext"], "m4a")
            self.assertEqual(seen, [urls["320_KBPS"], urls["160_KBPS"]])
            result = self.client.get(
                path + "/file?play=1", headers={"Range": "bytes=18-60"}
            )
            self.assertEqual(result.status_code, 206)
            self.assertTrue(result.headers["content-disposition"].startswith("inline"))
            self.assertEqual(result.headers["content-type"], "audio/mp4")
            self.assertEqual(result.content, audio[18:61])
            self.assertEqual(
                self.client.post("/music/play", json=dict(url=URL)).json()["id"], key
            )
            provider.assert_called_once_with("/song", id=SONG_ID)
            self.assertTrue(
                self.client.get(path + "/file")
                .headers["content-disposition"]
                .startswith("attachment")
            )


class Chat(unittest.TestCase):
    def setUp(self):
        self.b = bot.Bot(None, None, 33, "https://example.org")
        self.b.call = Mock(return_value={"message_id": 99})
        self.b.optional = Mock(return_value={"message_id": 99})
        self.b.request = Mock(return_value={})
        self.tracks = [
            dict(
                TEST_TRACK,
                url=YOUTUBE,
                title=f"Title {i}",
                duration=185,
                thumbnail="https://example.org/art.jpg",
                source="YouTube",
            )
            for i in range(11)
        ]
        self.preview = self.enterContext(
            patch.object(
                telegram_media,
                "preview",
                return_value=("cover.jpg", b"cover", "image/jpeg"),
            )
        )

    def tap(self, data, owner=33, running=False):
        query = {
            "id": "x",
            "message": {"message_id": 99, "chat": {"id": 33, "type": "private"}},
            "from": {"id": owner},
            "data": data,
        }
        task = self.b.callback(query, running)
        if task:
            self.b.process(task)
        return task

    def buttons(self):
        return self.b.call.call_args.kwargs["json"]["reply_markup"]["inline_keyboard"]

    def search(self):
        self.b.request.return_value = {"tracks": self.tracks}
        self.b.handle("Saiyaara song")
        self.b.request.assert_called_with(
            "/music/search", params={"q": "Saiyaara song", "source": "All"}
        )

    def test_menu_settings_and_private_callbacks(self):
        b = self.b
        b.handle("/start")
        self.assertIn("/music", self.buttons()[-1][0]["url"])
        self.assertIsNone(self.tap("music:mode:audio", owner=51))
        self.assertIsNone(self.tap("music:mode:audio", running=True))
        self.assertEqual(b.settings.mode, "choose")
        self.tap("music:mode:audio")
        self.tap("music:source:1")
        self.tap("music:toggle")
        b.request.assert_called_with(
            "/music/settings",
            "PUT",
            json={"mode": "audio", "source": "JioSaavn", "thumbnails": False},
        )
        b.request.return_value = {"tracks": self.tracks}
        b.handle("/search name")
        self.preview.assert_not_called()
        with patch.object(b, "offer") as offer:
            b.handle(YOUTUBE)
            offer.assert_called_once_with(YOUTUBE)

    def test_keyboard_navigation_and_number(self):
        self.b.settings.thumbnails = False
        self.search()
        rows = self.buttons()
        self.assertIn("3:05", rows[0][0]["text"])
        self.assertIn("More tracks", rows[8][0]["text"])
        self.assertLessEqual(len(rows[0][0]["callback_data"].encode()), 64)
        self.tap(rows[8][0]["callback_data"])
        self.assertIn("Title 8", self.buttons()[0][0]["text"])
        with patch.object(self.b, "offer") as choose:
            self.b.handle("1")
            self.assertEqual(choose.call_args.kwargs["origin"][1], 8)
        self.b.settings.mode = "audio"
        with patch.object(self.b, "transfer") as direct:
            self.tap(rows[1][0]["callback_data"])
            self.assertEqual(direct.call_args.args, (YOUTUBE, "/audio"))
            self.assertEqual(direct.call_args.kwargs["origin"][1], 1)
            self.b.pages.clear()
            self.tap(rows[1][0]["callback_data"])
            direct.assert_called_once()

    def test_unavailable_source_offers_another_search(self):
        self.b.settings.thumbnails = False
        self.b.list_tracks([TEST_TRACK], "title")
        key, _ = self.b.current_page
        card = bot.Card(self.b, URL, (key, 0))
        card.id = 9
        card.failed("Unavailable")
        rows = self.b.optional.call_args.kwargs["json"]["reply_markup"][
            "inline_keyboard"
        ]
        with patch.object(self.b, "search_tracks") as alternate:
            self.tap(rows[0][0]["callback_data"])
            alternate.assert_called_once_with("Example An artist", "YouTube", None)

    def test_playlist_names_are_resolved_safely(self):
        self.b.settings.thumbnails = False
        name = "गाने" * 10
        self.b.request.return_value = {name: self.tracks}
        self.b.handle("/playlists")
        data = self.buttons()[0][0]["callback_data"]
        self.assertLessEqual(len(data.encode()), 64)
        self.assertNotIn(name, data)
        self.tap(data)
        self.assertIn("Title 0", self.buttons()[0][0]["text"])
        self.b.request.return_value = {}
        self.tap(data)
        self.assertIn("unavailable", self.b.call.call_args.kwargs["json"]["text"])

    def test_audio_actions_and_best_track(self):
        self.search()
        self.preview.assert_called_once()
        b = self.b
        key, _ = b.current_page
        card = bot.Card(b, YOUTUBE, (key, 1))
        tracks = [
            dict(id="a", audio=True, video=False, ext="m4a", bitrate=96),
            dict(id="b", audio=True, video=False, ext="webm", bitrate=160),
            dict(id="v", audio=True, video=True, ext="mp4"),
        ]
        scan = dict(title="Song", scan="s", formats=tracks)
        choice = bot_choices.choose(scan, "/audio")
        self.assertEqual(choice["primary"], "b")
        card.attach(scan, choice)
        b.actions[card.token] = (card.url, time.monotonic(), card)
        rows = card.buttons("/jobs/j/file")["inline_keyboard"]
        self.assertEqual(rows[0][1]["text"], "Download video")
        with patch.object(b, "offer") as offer:
            self.tap(rows[0][1]["callback_data"])
            offer.assert_called_once_with(YOUTUBE, origin=(key, 1))
        self.tap(rows[1][0]["callback_data"])
        b.request.assert_called_with(
            "/music/library",
            "POST",
            json={"action": "add", "name": "Liked songs", "track": self.tracks[1]},
        )
        with patch.object(b, "transfer") as direct:
            self.tap(rows[1][1]["callback_data"])
            direct.assert_called_once_with(YOUTUBE, "/audio", origin=(key, 2))
        tracks.pop()
        self.assertEqual(
            card.buttons("/jobs/j/file")["inline_keyboard"][0][1]["text"], "Find video"
        )
        with patch.object(b, "search_tracks") as lookup:
            self.tap("music:find:" + card.token)
            lookup.assert_called_once_with("Song ", "YouTube", "choose")
