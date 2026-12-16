import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

import app
import bot


class BrowserTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(app, root=self.root, jobs={}, scans={}))
        self.one = self.enterContext(TestClient(app.app, base_url="https://testserver"))
        self.two = TestClient(app.app, base_url="https://testserver")
        self.addCleanup(self.two.close)

    def test_no_login_separate_browsers(self):
        for client, page in [(self.one, "/"), (self.two, "/music")]:
            response = client.get(page)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("www-authenticate", response.headers)
            self.assertIn("HttpOnly", response.headers["set-cookie"])
            self.assertIn("Secure", response.headers["set-cookie"])
        self.assertEqual(
            self.one.post(
                "/music/library", json={"action": "create", "name": "Mine"}
            ).status_code,
            200,
        )
        self.assertIn("Mine", self.one.get("/music/library").json())
        self.assertNotIn("Mine", self.two.get("/music/library").json())
        self.assertNotIn(
            "Mine",
            self.one.get(
                "/music/library", headers={"x-airtube-service": app.bot_key}
            ).json(),
        )
        self.assertEqual(
            self.one.post("/telegram", json={"name": "ExampleBot"}).status_code, 403
        )
        self.assertEqual(
            self.two.get(
                "/recent", headers={"x-airtube-service": "invalid"}
            ).status_code,
            403,
        )
        self.assertEqual(
            self.one.delete(
                "/session", headers={"sec-fetch-site": "cross-site"}
            ).status_code,
            403,
        )

    def test_source_sessions_and_jobs(self):
        (self.root / "youtube-cookies.txt").write_text("owner only")
        self.assertFalse(self.one.get("/session").json()["configured"])
        raw = (
            "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tdummy\n"
        )
        self.assertEqual(
            self.one.put(
                "/session", content=raw, headers={"Content-Type": "text/plain"}
            ).status_code,
            200,
        )
        self.assertTrue(self.one.get("/session").json()["configured"])
        self.assertFalse(self.two.get("/session").json()["configured"])
        self.two.delete("/session")
        self.assertEqual((self.root / "youtube-cookies.txt").read_text(), "owner only")
        owner = self.one.cookies["__Host-airtube"].split(".")[0]
        app.jobs["job"] = dict(
            owner=owner,
            state="Ready",
            title="file",
            size=20,
            ext="mp4",
            expires=time.monotonic() + 100,
            readers=0,
        )
        app.scans["scan"] = dict(owner=owner, expires=time.monotonic() + 100)
        self.assertEqual(self.one.get("/recent").json()[0]["id"], "job")
        self.assertEqual(self.two.get("/recent").json(), [])
        self.assertEqual(self.two.delete("/jobs/job").status_code, 404)
        self.assertEqual(
            self.two.post("/jobs", json={"scan": "scan", "primary": "1"}).status_code,
            410,
        )


class InternalKeyTests(unittest.TestCase):
    def test_pairing_persists(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.dict(os.environ, {"AIRTUBE_SERVICE_DIR": folder}),
            patch.object(app, "root", Path(folder) / "files"),
            patch.object(app, "bot_key", ""),
        ):
            with TestClient(app.app) as client:
                key = bot.service_key()
                self.assertEqual(len(key), 64)
                self.assertNotIn(key, client.get("/").text)
                client.post(
                    "/music/library", json={"action": "create", "name": "Local"}
                )
                cookies = client.cookies
            with TestClient(app.app) as client:
                self.assertEqual(bot.service_key(), key)
                client.cookies.update(cookies)
                self.assertIn("Local", client.get("/music/library").json())
                self.assertNotIn(
                    "Local",
                    client.get(
                        "/music/library", headers={"X-Airtube-Service": key}
                    ).json(),
                )
