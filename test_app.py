import os
import subprocess
import tempfile
import threading
import time
import unittest
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from fastapi.testclient import TestClient

os.environ["AIRTUBE_PASSWORD"] = "testing-only-password"
import app


class TestAirtube(unittest.TestCase):
    def test_flow(self):
        with tempfile.TemporaryDirectory() as tmp:
            for name, source in [("v.mp4", "color=size=320x180"), ("a.m4a", "sine")]:
                subprocess.run(
                    [
                        "ffmpeg",
                        "-loglevel",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        source,
                        "-t",
                        "1",
                        tmp + "/" + name,
                    ],
                    check=True,
                )
            server = ThreadingHTTPServer(
                ("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=tmp)
            )
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            base = "http://127.0.0.1:%s/" % server.server_port

            def fixture(client, url, download):
                return client.process_ie_result(
                    dict(
                        id="abcdefghijk",
                        title="Test",
                        extractor="test",
                        extractor_key="Test",
                        webpage_url=url,
                        formats=[
                            dict(
                                format_id="140",
                                url=base + "a.m4a",
                                acodec="aac",
                                vcodec="none",
                            ),
                            dict(
                                format_id="137",
                                url=base + "v.mp4",
                                acodec="none",
                                vcodec="h264",
                                height=180,
                                width=320,
                            ),
                        ],
                    ),
                    download=download,
                )

            with (
                patch.object(app, "root", app.Path(tmp)),
                patch.object(app.YoutubeDL, "extract_info", fixture),
                patch.object(app.media, "public_addresses", return_value=[]),
                TestClient(app.app) as c,
            ):
                self.assertEqual(c.get("/").status_code, 401)
                c.auth = ("air", os.environ["AIRTUBE_PASSWORD"])
                self.assertEqual(c.get("/").status_code, 200)
                self.assertEqual(
                    c.post(
                        "/inspect",
                        json={"url": "https://example.org/watch?v=abcdefghijk"},
                    ).status_code,
                    422,
                )
                scan = c.post(
                    "/inspect", json={"url": "https://youtu.be/abcdefghijk"}
                ).json()["scan"]
                for primary, audio in [("137", "140"), ("140", ""), ("137", "")]:
                    key = c.post(
                        "/jobs", json=dict(scan=scan, primary=primary, audio=audio)
                    ).json()["id"]
                    path = "/jobs/" + key
                    for _ in range(100):
                        job = c.get(path).json()
                        if job["state"] in ("Ready", "Failed"):
                            break
                        time.sleep(0.1)
                    self.assertEqual(job["state"], "Ready", job)
                    self.assertEqual(
                        c.get(
                            path + "/file", headers={"Range": "bytes=0-9"}
                        ).status_code,
                        206,
                    )
                    self.assertGreater(len(c.get(path + "/file").content), 100)


if __name__ == "__main__":
    unittest.main()
