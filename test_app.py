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
            extraction_count = 0

            def fixture(client, url, download):
                nonlocal extraction_count
                extraction_count += 1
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
                self.assertEqual(
                    extraction_count, 1, "Fresh scans should avoid repeated extraction"
                )
                self.assertEqual(app.options["concurrent_fragment_downloads"], 4)
                original_process = app.YoutubeDL.process_ie_result
                expired = True

                def expired_once(client, info, download=True, **kwargs):
                    nonlocal expired
                    if expired:
                        expired = False
                        template = client.params["outtmpl"]["default"]
                        (app.Path(template).parent / "media.stale.mp4").write_bytes(
                            b"partial"
                        )
                        raise app.DownloadError("Expired media URL")
                    return original_process(client, info, download=download, **kwargs)

                with patch.object(app.YoutubeDL, "process_ie_result", expired_once):
                    key = c.post(
                        "/jobs", json=dict(scan=scan, primary="137", audio="140")
                    ).json()["id"]
                    for _ in range(100):
                        state = c.get("/jobs/" + key).json()
                        if state["state"] in ("Ready", "Failed"):
                            break
                        time.sleep(0.1)
                    self.assertEqual(state["state"], "Ready", state)
                    self.assertEqual(
                        extraction_count, 2, "Expired cached URLs should refresh once"
                    )


if __name__ == "__main__":
    unittest.main()
