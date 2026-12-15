"""Contract tests derived from the uploaded AirSongs client; no live API required."""
import unittest
from unittest.mock import patch

import httpx
import music

KEY = "abcd1234"
CDN = "https://aac.saavncdn.com/song.mp4"


class AirSongsContract(unittest.TestCase):
    def test_array_search(self):
        response = [{"id": KEY, "song": "A &amp; B", "primary_artists": "Artist",
                     "duration": "210", "image": "https://c.saavncdn.com/art.jpg"}]
        with patch.object(music, "json_response", return_value=response) as call:
            tracks = music.saavn_search("test")
        call.assert_called_once_with(music.AIRSONGS + "/result/",
                                     {"query": "test", "page": 1, "limit": 32}, timeout=3)
        self.assertEqual(tracks[0]["title"], "A & B")
        self.assertEqual(tracks[0]["url"], music.SONG + KEY)
        self.assertEqual(tracks[0]["creator"], "Artist")

    def test_array_song_unlabelled_rate(self):
        with patch.object(music, "json_response", return_value=[
            {"id": KEY, "song": "A", "media_url": CDN}
        ]):
            result = music.resolve_song(KEY)
        self.assertEqual(result["variants"], [CDN])
        self.assertIsNone(result["rows"][0]["bitrate"])

    def test_legacy_fallback(self):
        with patch.object(music, "json_response", side_effect=[
            ValueError("invalid array"), {"status": True, "results": []}
        ]) as call:
            self.assertEqual(music.saavn_search("test"), [])
        self.assertEqual(call.call_args.args[0], music.SAAVN + "/search")

    def test_wrong_id_cannot_resolve(self):
        with patch.object(music, "json_response", side_effect=[
            [{"id": "wrong", "media_url": CDN}], {"status": True, "id": "wrong"}
        ]):
            with self.assertRaises(music.media.MediaError):
                music.resolve_song(KEY)

    def test_jamendo_permission_and_url(self):
        good = {"id": "42", "name": "Song", "artist_name": "Artist",
                "audiodownload": "https://prod-1.storage.jamendo.com/download/track/42/mp32/",
                "audiodownload_allowed": True}
        with patch.object(music, "jamendo_rows", return_value=[
            good, dict(good, id="43", audiodownload_allowed=False),
            dict(good, id="44", audiodownload="https://jamendo.com.evil.test/file")
        ]):
            tracks = music.jamendo_search("test")
        self.assertEqual([t["url"] for t in tracks], [music.JAMENDO_TRACK + "42"])


if __name__ == "__main__":
    unittest.main()
