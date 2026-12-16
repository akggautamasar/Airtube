import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

import bot_choices
import stories
from test_media import Reply, app

URL = "https://www.instagram.com/stories/test.user/34567/"
CDN = "https://scontent.cdninstagram.com/"
SMALL = {"width": 360, "height": 640, "url": CDN + "small"}
LARGE = {"width": 1080, "height": 1920, "url": CDN + "large"}


class Stories(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for p in (
            patch.object(app, "root", self.root),
            patch.object(app, "scans", {}),
            patch.object(
                stories.SingleStory,
                "_download_webpage",
                return_value='{"user":{"pk":"12"}}',
            ),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.items = [
            {"pk": "111", "media_type": 1, "image_versions2": {"candidates": [SMALL]}}
        ]
        p = patch.object(
            stories.SingleStory,
            "_download_json",
            return_value={
                "reels": {
                    "12": {"user": {"username": "test.user"}, "items": self.items}
                }
            },
        )
        p.start()
        self.addCleanup(p.stop)

    def scan(self, url=URL, photo=False):
        return asyncio.run(app.inspect(app.Link(url=url, photo=photo)))

    def test_photo(self):
        self.items.append(
            {
                "id": "34567_12",
                "media_type": 1,
                "image_versions2": {"candidates": [SMALL, LARGE]},
            }
        )
        with patch("media.PublicConnection") as cdn:
            cdn.return_value.getresponse.return_value = Reply("image/jpeg", b"image")
            data = self.scan(URL + "?igsh=tracking")
            self.assertEqual(app.scans[data["scan"]]["url"], LARGE["url"])
            self.assertNotIn(CDN, str(data))
            self.assertTrue(data["formats"][0]["photo"])
            self.assertEqual(bot_choices.menu(data)[0].command, "/photo")

    def test_share_video_session(self):
        app.save_cookies(
            b"# Netscape HTTP Cookie File\n.instagram.com\tTRUE\t/\tTRUE\t0\tsessionid\texample\n.youtube.com\tTRUE\t/\tTRUE\t0\tother\tvalue\n",
            instagram=True,
        )
        saved = self.root / "instagram-cookies.txt"
        self.assertNotIn("youtube", saved.read_text())
        self.assertFalse((self.root / "youtube-cookies.txt").exists())
        self.items.append(
            {"pk": 34567, "media_type": 2, "video_versions": [SMALL, LARGE]}
        )
        with (
            patch("app.http.client.HTTPSConnection") as conn,
            patch("media.PublicConnection") as cdn,
        ):
            conn.return_value.getresponse.return_value = Reply(
                "text/html", b"", "/accounts/login/?next=" + quote(URL, safe="")
            )
            cdn.return_value.getresponse.return_value = Reply("video/mp4", b"file")
            data = self.scan("https://www.instagram.com/share/abc")
            self.assertEqual(app.scans[data["scan"]]["url"], LARGE["url"])
            self.assertTrue(data["formats"][0]["video"])
            self.assertIn("1080p", bot_choices.menu(data)[0].label)
            self.assertIn(
                "sessionid=example",
                conn.return_value.request.call_args.kwargs["headers"]["Cookie"],
            )
            self.assertNotIn("example", str(cdn.mock_calls))

    def test_expired(self):
        with self.assertRaises(app.HTTPException) as exc:
            self.scan()
        self.assertIn("expired", exc.exception.detail)

    def test_no_profile_or_external_redirect(self):
        with self.assertRaises(app.HTTPException):
            self.scan("https://www.instagram.com/stories/test.user/")
        with patch("app.http.client.HTTPSConnection") as conn:
            conn.return_value.getresponse.return_value = Reply(
                "text/html", b"", "https://example.com/stories/test.user/34567/"
            )
            with self.assertRaises(app.HTTPException):
                self.scan("https://instagram.com/share/abc")

    def test_no_video_poster_substitution(self):
        self.items.append(
            {"pk": 34567, "media_type": 2, "image_versions2": {"candidates": [LARGE]}}
        )
        with self.assertRaises(app.HTTPException):
            self.scan()

    def test_session_panel(self):
        from fastapi.testclient import TestClient

        url = "/session?instagram=true"
        headers = {"Content-Type": "text/plain"}
        raw = "# Netscape HTTP Cookie File\n.instagram.com\tTRUE\t/\tTRUE\t0\tsessionid\tfake-login\n"
        with TestClient(app.app) as client:
            self.assertEqual(client.get(url).json()["state"],"missing")
            client.headers["X-Airtube-Service"] = app.bot_key
            self.assertEqual(client.get(url).json()["state"], "missing")
            self.assertEqual(
                client.put(url, content=raw, headers=headers).status_code, 200
            )
            self.assertFalse(client.get("/session").json()["configured"])
            for bad in [
                raw.replace("sessionid", "other"),
                raw.replace("\t0\t", "\t123\t"),
            ]:
                result = client.put(url, content=bad, headers=headers)
                self.assertEqual(result.status_code, 422)
                self.assertNotIn("fake-login", result.text)
            self.assertEqual(
                client.get(url).json(), {"configured": True, "state": "saved"}
            )
            self.assertEqual(client.delete(url).status_code, 200)
            self.assertEqual(client.get(url).json()["state"], "missing")

    def test_missing_login_error(self):
        with patch.object(
            stories.SingleStory,
            "extract",
            side_effect=stories.ExtractorError("sensitive"),
        ):
            with self.assertRaises(app.HTTPException) as err:
                self.scan()
            self.assertIn("No Instagram session", err.exception.detail)
            self.assertNotIn("sensitive", err.exception.detail)
