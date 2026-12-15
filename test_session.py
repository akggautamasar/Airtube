import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ["AIRTUBE_PASSWORD"] = "testing-only-password"
from fastapi.testclient import TestClient
from yt_dlp.utils import DownloadError
import app

COOKIES = (
    "# Netscape HTTP Cookie File\n"
    ".youtube.com\tTRUE\t/\tTRUE\t2147483647\tSID\tdummy-session\n"
    ".example.org\tTRUE\t/\tTRUE\t2147483647\tOTHER\tprivate-other\n"
)


class SessionTests(unittest.TestCase):
    def test_saved_cookies_survive_restart(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(app, "root", Path(folder)),
        ):
            with TestClient(app.app) as client:
                client.auth = ("air", os.environ["AIRTUBE_PASSWORD"])
                response = client.put(
                    "/session", content=COOKIES, headers={"Content-Type": "text/plain"}
                )
                self.assertEqual(response.status_code, 200)
            with TestClient(app.app) as client:
                client.auth = ("air", os.environ["AIRTUBE_PASSWORD"])
                self.assertTrue(client.get("/session").json()["configured"])
                with app.youtube_client(app.options) as ydl:
                    self.assertEqual(next(iter(ydl.cookiejar)).value, "dummy-session")

    def test_upload_use_delete(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(app, "root", Path(folder)),
            TestClient(app.app) as client,
        ):
            self.assertEqual(
                client.put(
                    "/session", content=COOKIES, headers={"Content-Type": "text/plain"}
                ).status_code,
                401,
            )
            client.auth = ("air", os.environ["AIRTUBE_PASSWORD"])
            self.assertFalse(client.get("/session").json()["configured"])
            response = client.put(
                "/session", content=COOKIES, headers={"Content-Type": "text/plain"}
            )
            self.assertEqual(response.status_code, 200)
            saved = Path(folder) / "youtube-cookies.txt"
            self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
            self.assertNotIn("private-other", saved.read_text())
            original = saved.read_bytes()
            with app.youtube_client(app.options) as ydl:
                copy = Path(ydl.params["cookiefile"])
                self.assertNotEqual(copy, saved)
                self.assertEqual(next(iter(ydl.cookiejar)).value, "dummy-session")
            self.assertFalse(copy.exists())
            self.assertEqual(original, saved.read_bytes())
            with patch.object(
                app,
                "inspect_video",
                side_effect=DownloadError(
                    "Sign in to confirm you’re not a bot. dummy-session"
                ),
            ):
                response = client.post(
                    "/inspect", json={"url": "https://youtu.be/abcdefghijk"}
                )
                self.assertEqual(response.status_code, 422)
                self.assertIn("saved cookies", response.text)
                self.assertNotIn("dummy-session", response.text)
            for value, expected in [
                ("not cookies", 422),
                ("x" * (256 * 1024 + 1), 413),
            ]:
                self.assertEqual(
                    client.put(
                        "/session",
                        content=value,
                        headers={"Content-Type": "text/plain"},
                    ).status_code,
                    expected,
                )
                self.assertEqual(original, saved.read_bytes())
            self.assertFalse(client.delete("/session").json()["configured"])
            self.assertFalse(saved.exists())
            with app.youtube_client(app.options) as ydl:
                self.assertNotIn("cookiefile", ydl.params)


if __name__ == "__main__":
    unittest.main()
