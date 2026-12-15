import io
import os
import socket
import subprocess
import tempfile
import time
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from yt_dlp.extractor import gen_extractor_classes

os.environ.setdefault("AIRTUBE_PASSWORD", "testing-only-password")
import app
import media

EXAMPLES = {
    "bsky.app/profile/air.bsky.social/post/3l4omssdl632g": "Bluesky",
    "www.snapchat.com/spotlight/W7_EDlXWTBiX": "SnapchatSpotlight",
    "likee.video/@air/video/7093444807096327263": "Likee",
    "air.tumblr.com/post/54196191430/travel": "Tumblr",
    "9gag.com/gag/ae5Ag7B": "NineGag",
    "coub.com/view/5u5n1": "Coub",
    "www.flickr.com/photos/air/5645318632/in/photostream/": "Flickr",
    "audiomack.com/music/song/track": "Audiomack",
    "www.newgrounds.com/audio/listen/549479": "Newgrounds",
    "archive.org/details/XD300-23_68HighlightsAResearchCntAugHumanIntellect": "ArchiveOrg",
    "www.loom.com/share/43d05f362f734614a2e81b4694a3a523": "Loom",
    "air.wistia.com/medias/807fafadvk": "Wistia",
    "medal.tv/games/valorant/clips/jTBFnLKdLy15K": "MedalTV",
    "kick.com/air/clips/clip_01GYXVB5Y8PWAPWCWMSBCFB05X": "KickClip",
    "odysee.com/@air:1/First-day:1": "LBRY",
    "www.bitchute.com/video/UGlrF9o9b-Q/": "BitChute",
    "www.espncricinfo.com/video/news-1289135": "ESPNCricInfo",
    "vk.com/video-77521_162222515": "VK",
    "ok.ru/video/1484130554189": "Odnoklassniki",
    "www.kickstarter.com/projects/1404461844/intersection/description": "KickStarter",
}


class Reply(io.BytesIO):
    def __init__(self, mime, content, location=None):
        super().__init__(content)
        self.headers = Message()
        self.headers["Content-Type"] = mime
        self.status = 302 if location else 200
        if location:
            self.headers["Location"] = location
        self.length = len(content)

    def getheader(self, name, default=None):
        return self.headers.get(name, default)


class TestMedia(unittest.TestCase):
    def test_public_page_media(self):
        with patch("media.PublicConnection") as conn:
            conn.return_value.getresponse.side_effect = [
                Reply(
                    "text/html", b'<meta property="og:audio" content="/listen?id=3">'
                ),
                Reply("audio/mpeg", b"audio"),
            ]
            info = media.inspect_file("https://other.example/podcast")
            self.assertEqual(info["url"], "https://other.example/listen?id=3")
            self.assertEqual(info["rows"][0]["ext"], "mp3")
            conn.return_value.getresponse.side_effect = [
                Reply(
                    "text/html",
                    b'<meta property="og:video" content="http://local.test/movie">',
                )
            ]
            with self.assertRaises(media.MediaError):
                media.inspect_file("https://other.example/movie")

    def test_extra_sites_match_installed_extractors(self):
        extractors = {c.ie_key(): c for c in gen_extractor_classes()}
        for path, key in EXAMPLES.items():
            with self.subTest(path=path):
                url = app.media_url("https://" + path)
                self.assertTrue(extractors[key].suitable(url))

    def test_only_public_https(self):
        for url in (
            "file:///a.jpg",
            "https://user@photos.test/p.jpg",
            "https://photos.test:444/foo",
            "http://photos.test/image.png",
        ):
            with self.assertRaises(media.MediaError):
                media.inspect_file(url)
        for ip in (
            "10.0.0.1",
            "169.254.169.254",
            "127.0.0.1",
            "::1",
            "224.0.0.1",
            "192.168.1.2",
            "::ffff:127.0.0.1",
        ):
            addresses = [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 443))
                for address in ("8.8.8.8", ip)
            ]
            with (
                patch("socket.getaddrinfo", return_value=addresses),
                self.assertRaises(media.MediaError),
            ):
                media.public_addresses("photos.test")
        with (
            patch("media.PublicConnection") as conn,
            self.assertRaises(media.MediaError),
        ):
            conn.return_value.getresponse.return_value = Reply(
                "text/html", b"", "http://example.org/image.jpg"
            )
            media.inspect_file("https://photos.test/image.jpg")

    def test_image_rejects_html(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            patch("media.PublicConnection") as conn,
        ):
            conn.return_value.getresponse.return_value = Reply(
                "image/jpeg", b"<html>not an image</html>"
            )
            with self.assertRaises(media.MediaError):
                media.save(
                    "https://example.org/image.jpg",
                    Path(temp),
                    "image/jpeg",
                    lambda data: None,
                )

    def test_download_preview_and_extract_audio(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(app, "root", Path(tmp)),
            patch.object(app, "jobs", {}),
            patch.object(app, "scans", {}),
            patch("media.PublicConnection") as conn,
            TestClient(app.app) as c,
        ):
            c.auth = ("air", os.environ["AIRTUBE_PASSWORD"])
            photo = b"\xff\xd8\xff" + b"photo" * 80
            page = b'<meta content="/photo.jpg" property="og:image"><meta property="og:title" content="Travel">'
            source = Path(tmp) / "input.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-loglevel",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=size=100x100",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine",
                    "-t",
                    "1",
                    str(source),
                ],
                check=True,
            )
            conn.return_value.getresponse.side_effect = [
                Reply("text/html", page),
                Reply("image/jpeg", photo),
                Reply("image/jpeg", photo),
                Reply("video/mp4", source.read_bytes()),
                Reply("video/mp4", source.read_bytes()),
            ]
            for url, is_image in [
                ("https://example.org/a", True),
                ("https://example.org/file.mp4", False),
            ]:
                scan = c.post("/inspect", json={"url": url, "photo": is_image}).json()
                if is_image:
                    self.assertEqual(scan["thumbnail"], "https://example.org/photo.jpg")
                    self.assertEqual(scan["title"], "Travel")
                    self.assertTrue(scan["formats"][0]["photo"])
                    self.assertEqual(
                        c.post(
                            "/jobs",
                            json={
                                "scan": scan["scan"],
                                "primary": "original",
                                "extract_audio": True,
                            },
                        ).status_code,
                        422,
                    )
                result = c.post(
                    "/jobs",
                    json={
                        "scan": scan["scan"],
                        "primary": "original",
                        "extract_audio": not is_image,
                    },
                ).json()
                path = "/jobs/" + result["id"]
                for _ in range(60):
                    state = c.get(path).json()
                    if state["state"] in ("Ready", "Failed"):
                        break
                    time.sleep(0.1)
                self.assertEqual(state["state"], "Ready", state)
                self.assertEqual(state["ext"], "jpg" if is_image else "m4a")
                if is_image:
                    self.assertEqual(c.get(path + "/file").content, photo)
                else:
                    output = app.jobs[result["id"]]["file"]
                    streams = subprocess.check_output(
                        [
                            "ffprobe",
                            "-v",
                            "error",
                            "-show_entries",
                            "stream=codec_type",
                            "-of",
                            "csv=p=0",
                            str(output),
                        ]
                    )
                    self.assertEqual(streams.strip(), b"audio")
            self.assertEqual(len(c.get("/recent").json()), 2)
            self.assertNotIn("directory", c.get("/recent").text)
            c.auth = None
            self.assertEqual(c.get("/recent").status_code, 401)
