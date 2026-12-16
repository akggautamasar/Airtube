"""Offline tests. Telegram, Saavn and extractor traffic never leaves the test."""

import io
import json
import subprocess
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
from fastapi.testclient import TestClient

import bot
import bot_choices
import catalog
import music
import telegram_media

import app

AAC_LINK = "https://aac.saavncdn.com/759/0123456789abcdef0123456789abcdef_320.mp4"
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
        self.enterContext(patch.object(music, "songs", catalog.Cache()))
        self.enterContext(patch.object(catalog, "cache", catalog.Cache()))
        self.client = self.enterContext(TestClient(app.app))
        self.client.headers["X-Airtube-Service"] = app.bot_key

    def test_auth_and_persistence(self):
        c = self.client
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
            return_value={
                "id": SONG_ID,
                "song": "Test",
                "media_url": "https://example.com/f.mp4",
            },
        ):
            with self.assertRaisesRegex(ValueError, "No full audio"):
                music.resolve_song(SONG_ID)

    def test_parallel_search_fallback_cache(self):
        def extract(source, query, limit):
            if source == "SoundCloud":
                raise ValueError("Do not leak")
            return [dict(url=YOUTUBE, title="A song", duration=110)] * 2

        hits = [
            dict(
                id=SONG_ID,
                song="Love &amp; music",
                singers="Singer",
                media_preview_url="https://preview.saavncdn.com/preview.mp4",
                media_url="https://aac.saavncdn.com/music_320.mp4",
                image="https://c.saavncdn.com/p.jpg",
            ),
            dict(id="???", song="Ignore"),
        ]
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
            provider.assert_called_once_with("/result/", query="song", page=1, limit=50)

    def test_air_results_reused_without_guessing_quality_or_leaking_urls(self):
        page = "https://www.jiosaavn.com/song/a-song/OfBJ6d3g"
        row = dict(
            id=SONG_ID,
            song="A Song",
            perma_url=page,
            duration="210",
            primary_artists="Singer",
            media_url="https://aac.saavncdn.com/track_160.mp4",
            **{"320kbps": "true"},
        )
        with patch.object(music, "api", return_value=[row]) as api:
            result = self.client.get(
                "/music/search", params={"q": "A Song", "source": "JioSaavn"}
            ).json()["tracks"][0]
            self.assertEqual(
                (result["duration"], result["quality"], result["url"]),
                (210, "160 kbps", page),
            )
            self.assertNotIn("track_160", str(result))
            scan = self.client.post(
                "/inspect", json={"url": page + "?tracking=unwanted"}
            ).json()
            self.assertEqual(scan["formats"][0]["bitrate"], 160)
            self.assertEqual(app.scans[scan["scan"]]["variants"], [row["media_url"]])
            api.assert_called_once_with("/result/", query="A Song", page=1, limit=50)
        with (
            patch.object(music, "songs", catalog.Cache()),
            patch.object(music, "api", return_value=row) as by_link,
        ):
            self.assertEqual(music.resolve_song(page)["title"], "A Song")
            by_link.assert_called_once_with("/song/", query=page)
        self.assertFalse(
            music.variants({"media_url": "https://preview.saavncdn.com/song.mp4"})
        )
        self.assertFalse(
            music.variants({"media_url": "https://aac.saavncdn.com/song_96_p.mp4"})
        )

    def test_wrong_song_not_returned_after_restart(self):
        wrong = dict(
            song="Different",
            id="other123",
            media_url="https://aac.saavncdn.com/wrong.mp4",
        )
        right = dict(
            song="Example", id=SONG_ID, media_url="https://aac.saavncdn.com/correct.mp4"
        )
        with patch.object(music, "api", return_value=[wrong]):
            self.assertEqual(
                self.client.post("/inspect", json={"url": URL}).status_code, 422
            )
        self.client.post(
            "/music/library",
            json=dict(action="add", name="Liked songs", track=TEST_TRACK),
        )
        with patch.object(music, "api", side_effect=[[wrong], [wrong, right]]):
            self.assertEqual(
                self.client.post("/inspect", json={"url": URL}).json()["title"],
                "Example",
            )

    def test_restricted_listing_checks_artist_version_and_duration(self):
        row = dict(
            id=SONG_ID,
            song="Example",
            singers="Test Singer",
            duration="213",
            disabled="true",
            is_drm=1,
            media_url="https://aac.saavncdn.com/locked.mp4",
        )
        with patch.object(music, "api", return_value=[row]):
            hit = music.saavn_search("Example")[0]
        self.assertTrue(hit["restricted"])
        self.assertFalse(music.songs.read(SONG_ID)["urls"])
        track = dict(
            title="Example", creator="Test Singer - Topic", duration=214, url=YOUTUBE
        )
        wrong = [
            dict(track, title="Example cover", url=YOUTUBE[:-1] + "1"),
            dict(track, creator="Other", url=YOUTUBE[:-1] + "2"),
            dict(track, duration=250, url=YOUTUBE[:-1] + "3"),
        ]
        with (
            patch.object(app, "search_media", return_value=wrong),
            patch.object(app, "inspect_video") as inspect,
        ):
            self.assertEqual(
                self.client.post("/inspect", json={"url": URL}).status_code, 422
            )
            inspect.assert_not_called()
        info = dict(
            title="Matched track",
            formats=[dict(format_id="aac", acodec="aac", vcodec="none", ext="m4a")],
        )
        with (
            patch.object(app, "music_search", music.Search()),
            patch.object(app, "search_media", return_value=wrong + [track]),
            patch.object(app, "inspect_video", return_value=info) as inspect,
        ):
            scan = self.client.post("/inspect", json={"url": URL}).json()
            self.assertEqual(scan["matched_source"], "YouTube Music")
            self.assertEqual(scan["matched_url"], YOUTUBE)
            inspect.assert_called_once_with(YOUTUBE)
            self.assertFalse(app.scans[scan["scan"]]["variants"])
            self.assertIn("YouTube Music match", bot.caption(scan, URL, "ready"))

    def test_audius_downloads_require_artist_permission(self):
        row = dict(
            id="abc45",
            title="Track",
            user={"name": "Artist"},
            is_downloadable=True,
            is_download_gated=False,
            access={"download": True},
            download={"url": "secret"},
        )
        with patch.object(
            catalog,
            "get_json",
            return_value={
                "data": [
                    row,
                    dict(row, id="bad", is_download_gated=True),
                    dict(row, id="bad2", access={"download": False}),
                    dict(row, id="bad3", is_downloadable=False),
                ]
            },
        ):
            tracks = self.client.get("/music/search?q=artist&source=Audius").json()[
                "tracks"
            ]
        self.assertEqual(len(tracks), 1)
        self.assertNotIn("secret", str(tracks))
        self.assertEqual(
            catalog.inspect_track(tracks[0]["url"])["url"],
            catalog.AUDIUS + "/abc45/download?app_name=Airtube",
        )
        self.assertFalse(catalog.supported(catalog.AUDIUS + "/abc45?url=elsewhere"))

    def test_archive_original_and_restricted_item(self):
        meta = dict(
            identifier="album",
            mediatype="audio",
            creator="Concert",
            licenseurl="https://creativecommons.org/licenses/by/4.0/",
        )
        files = [
            dict(name=name, size="1000", length="1:34")
            for name in ("intro.mp3", "intro.flac", "../other.mp3", "unrelated.mp4")
        ]
        with patch.object(
            catalog, "get_json", return_value=dict(metadata=meta, files=files)
        ):
            results = catalog.archive_album("album")
            self.assertEqual(len(results), 1)
            self.assertEqual(
                (results[0]["quality"], results[0]["duration"]), ("FLAC", 94)
            )
            self.assertTrue(catalog.supported(results[0]["url"]))
            self.assertEqual(
                catalog.inspect_track(results[0]["url"])["url"],
                "https://archive.org/download/album/intro.flac",
            )
            meta["access-restricted-item"] = "true"
            self.assertEqual(catalog.archive_album("album"), [])

    def test_commons_accepts_only_original_audio(self):
        file = dict(
            url="https://upload.wikimedia.org/wikipedia/commons/a/ab/audio.ogg?tracking=1",
            size=5000,
            mime="application/ogg",
            duration=120,
        )
        row = dict(title="File:Test.ogg", pageid=123, ns=6, imageinfo=[file])
        with patch.object(
            catalog,
            "get_json",
            return_value={
                "query": {
                    "pages": [
                        row,
                        dict(
                            row,
                            pageid=456,
                            imageinfo=[dict(file, url="https://example.com/a.ogg")],
                        ),
                        dict(row, pageid=789, imageinfo=[dict(file, height=100)]),
                    ]
                }
            },
        ):
            found = catalog.commons_search("Test")
            self.assertEqual(len(found), 1)
            self.assertTrue(catalog.supported(found[0]["url"]))
            self.assertNotIn("tracking", catalog.inspect_track(found[0]["url"])["url"])

    def test_flac_preserved_and_quality_measured(self):
        original = self.root / "test.flac"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:sample_rate=48000",
                "-t",
                "1",
                str(original),
            ],
            check=True,
        )
        original_bytes = original.read_bytes()
        url = "https://commons.wikimedia.org/?curid=301"
        catalog.entry(
            url,
            "Tone",
            "Test",
            1,
            None,
            "https://upload.wikimedia.org/wikipedia/commons/03/tone.flac",
            "flac",
        )

        @contextmanager
        def fetch(url, timeout):
            res = io.BytesIO(original_bytes)
            res.length = len(original_bytes)
            yield url, res

        with patch.object(catalog.media, "fetch", side_effect=fetch):
            key = self.client.post("/music/play", json={"url": url}).json()["id"]
            for _ in range(200):
                job = self.client.get("/jobs/" + key).json()
                if job["state"] in ("Ready", "Failed"):
                    break
                time.sleep(0.02)
            self.assertEqual(job["state"], "Ready", job)
            self.assertEqual(job["quality"], "FLAC · 48 kHz")
            self.assertEqual(
                self.client.get("/jobs/" + key + "/file?play=1").content, original_bytes
            )
        self.assertEqual(
            catalog.quality(dict(codec_name="aac", bit_rate="159800")), "AAC · 160 kbps"
        )

    def test_saavn_direct_link_and_catalogue(self):
        result = self.client.get("/music/search", params={"q": AAC_LINK}).json()[
            "tracks"
        ][0]
        self.assertEqual(result["source"], "JioSaavn")
        self.assertEqual(result["quality"], "320 kbps")
        self.assertEqual(app.track_url(AAC_LINK), AAC_LINK)
        with patch.object(music, "api", side_effect=AssertionError):
            scan = self.client.post("/inspect", json={"url": AAC_LINK}).json()
            self.assertEqual(scan["formats"][0]["ext"], "m4a")
            self.assertFalse(scan["formats"][0]["video"])
            self.assertEqual(bot.source_label(AAC_LINK), "#JioSaavn")
        row = dict(
            id=SONG_ID, song="Track", media_url=AAC_LINK, is_drm=1, disabled="true"
        )
        self.assertFalse(music.remember_song(row)["restricted"])
        for link in (
            AAC_LINK.replace(".com/", ".com.evil/"),
            AAC_LINK.replace("_320", "_96_p"),
            AAC_LINK.replace("https", "http"),
        ):
            self.assertFalse(music.variants(dict(row, media_url=link)))
        self.assertFalse(music.variants(dict(row, media_preview_url=AAC_LINK)))
        invalid = self.root / "bad.m4a"
        invalid.write_bytes(b"0000ftyp" + bytes(100))
        self.assertFalse(music.playable_aac(invalid))

    def test_telegram_search_to_original_aac_upload(self):
        # Real authenticated API and FFmpeg. Mock only network boundaries.
        audio = self.root / "sample.m4a"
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
                str(audio),
            ],
            check=True,
        )
        content = audio.read_bytes()
        row = dict(
            id=SONG_ID,
            song="Demo track",
            duration="1",
            primary_artists="Test singer",
            perma_url="https://www.jiosaavn.com/song/demo/ABC123",
            media_url=AAC_LINK,
            disabled="true",
            disabled_text="Pro Only",
            is_drm=1,
        )
        sent = []

        def telegram(req):
            sent.append(req)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

        @contextmanager
        def fetch(url, timeout):
            self.assertEqual(url, row["media_url"])
            response = io.BytesIO(content)
            response.length = len(content)
            yield url, response

        with (
            httpx.Client(
                base_url="https://telegram.test/",
                transport=httpx.MockTransport(telegram),
            ) as tg,
            patch.object(music, "api", return_value=[row]) as api,
            patch.object(music.media, "fetch", side_effect=fetch),
        ):
            b = bot.Bot(tg, self.client, 34, "https://example.org")
            b.settings = music.Preferences(
                mode="audio", source="JioSaavn", thumbnails=False
            )
            b.handle("Demo track")
            button = json.loads(sent[-1].content)["reply_markup"]["inline_keyboard"][0][
                0
            ]
            task = b.callback(
                {
                    "id": "callback",
                    "from": {"id": 34},
                    "data": button["callback_data"],
                    "message": {"message_id": 1, "chat": {"id": 34, "type": "private"}},
                },
                False,
            )
            b.process(task)
            uploads = [r for r in sent if r.url.path == "/sendAudio"]
            self.assertEqual(len(uploads), 1)
            self.assertIn(content, uploads[0].content)
            self.assertIn(b"AAC", uploads[0].content)
            self.assertNotIn(b"saavncdn.com", uploads[0].content)
            api.assert_called_once_with(
                "/result/", query="Demo track", page=1, limit=50
            )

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
            provider.assert_called_once_with("/song/", query=SONG_ID)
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
