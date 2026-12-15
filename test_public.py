"""Run with CADDY_BIN=/path/to/caddy python -m unittest test_public."""

import os
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("AIRTUBE_PASSWORD", "testing-only-password")
import httpx
import uvicorn
import app


def available_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@unittest.skipUnless(
    os.environ.get("CADDY_BIN"), "Set CADDY_BIN to test the real public gateway"
)
class PublicDownloads(unittest.TestCase):
    def test_authenticated_file_delivery(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(app, "root", Path(folder)),
            patch.dict(os.environ, {"AIRTUBE_ACCEL": "1"}),
        ):
            backend_port, web_port = available_port(), available_port()
            server = uvicorn.Server(
                uvicorn.Config(
                    app.app, host="127.0.0.1", port=backend_port, log_level="error"
                )
            )
            thread = threading.Thread(target=server.run, daemon=True)
            thread.start()
            gateway = None
            try:
                for _ in range(100):
                    if server.started:
                        break
                    time.sleep(0.05)
                self.assertTrue(server.started)
                directory = Path(tempfile.mkdtemp(prefix="airtube-job-", dir=folder))
                output = directory / "media.mp4"
                content = os.urandom(2 * 1024 * 1024)
                output.write_bytes(content)
                (Path(folder) / "youtube-cookies.txt").write_text("PRIVATE SESSION")
                app.jobs["testpublic"] = dict(
                    state="Ready",
                    title="Test हिन्दी",
                    file=output,
                    directory=directory,
                    readers=0,
                    expires=time.monotonic() + 3600,
                )
                env = dict(
                    os.environ,
                    AIRTUBE_HOST=f"http://127.0.0.1:{web_port}",
                    AIRTUBE_UPSTREAM=f"127.0.0.1:{backend_port}",
                    AIRTUBE_FILES=folder,
                    XDG_CONFIG_HOME=folder + "/config",
                    XDG_DATA_HOME=folder + "/data",
                )
                with open(Path(folder) / "caddy.log", "w+") as log:
                    gateway = subprocess.Popen(
                        [
                            os.environ["CADDY_BIN"],
                            "run",
                            "--config",
                            "deploy/Caddyfile",
                            "--adapter",
                            "caddyfile",
                        ],
                        env=env,
                        stdout=log,
                        stderr=log,
                    )
                    with httpx.Client(
                        base_url=f"http://127.0.0.1:{web_port}", trust_env=False
                    ) as client:
                        for _ in range(100):
                            try:
                                response = client.get("/")
                                break
                            except httpx.ConnectError:
                                time.sleep(0.05)
                        else:
                            log.seek(0)
                            self.fail(log.read())
                        self.assertEqual(response.status_code, 401)
                        path = "/jobs/testpublic/file"
                        self.assertEqual(client.get(path).status_code, 401)
                        client.auth = ("air", os.environ["AIRTUBE_PASSWORD"])
                        self.assertEqual(client.get("/").status_code, 200)
                        response = client.get(path)
                        self.assertEqual(response.status_code, 200)
                        self.assertEqual(response.content, content)
                        self.assertIn(
                            "attachment", response.headers["content-disposition"]
                        )
                        self.assertNotIn("x-accel-redirect", response.headers)
                        response = client.get(path, headers={"Range": "bytes=100-399"})
                        self.assertEqual(response.status_code, 206)
                        self.assertEqual(response.content, content[100:400])
                        self.assertEqual(
                            client.head(path).headers["content-length"],
                            str(len(content)),
                        )
                        for hidden in [
                            "/youtube-cookies.txt",
                            "/" + directory.name + "/media.mp4",
                            "/.env",
                        ]:
                            self.assertEqual(
                                client.get(
                                    hidden,
                                    headers={
                                        "X-Accel-Redirect": "/youtube-cookies.txt"
                                    },
                                ).status_code,
                                404,
                            )
                        self.assertGreater(
                            app.jobs["testpublic"]["expires"],
                            time.monotonic() + 23 * 3600,
                        )
            finally:
                if gateway:
                    gateway.terminate()
                    gateway.wait(timeout=10)
                server.should_exit = True
                thread.join(timeout=10)
                app.jobs.pop("testpublic", None)


if __name__ == "__main__":
    unittest.main()
