"""Regression coverage for degraded and malformed music provider responses."""

import asyncio
import unittest
from unittest.mock import patch

import music

URL = "https://www.youtube.com/watch?v=abcdefghijk"
SAAVN_ID = "abcd1234"


class ProviderReliability(unittest.TestCase):
    def test_saavn_invalid_rows_do_not_hide_valid_results(self):
        rows = [
            None,
            {"id": "abcd1234", "title": 42},
            {"id": "abcd1234", "title": "   "},
            {"id": SAAVN_ID, "title": "Love &amp; music",
             "more_info": ["invalid"], "images": 7, "duration": "-1",
             "album": "Artist", "image": "https://c.saavncdn.com/art.jpg"},
        ]
        with patch.object(music, "api", return_value={"results": rows}):
            tracks = music.saavn_search("music")
        self.assertEqual(len(tracks), 1)
        self.assertEqual(tracks[0]["title"], "Love & music")
        self.assertEqual(tracks[0]["creator"], "Artist")
        self.assertIsNone(tracks[0]["duration"])
        self.assertEqual(tracks[0]["thumbnail"], "https://c.saavncdn.com/art.jpg")

    def test_invalid_envelope_reports_failure(self):
        with patch.object(music, "api", return_value={"results": "bad"}):
            self.assertIsNone(music.Search().lookup("JioSaavn", "test", None))

    def test_extractor_skips_bad_rows(self):
        raw = [None, {"url": URL}, {"url": URL, "title": 5},
               {"url": URL, "title": "Valid", "thumbnail": 42, "creator": []}]
        tracks = music.Search().lookup("YouTube", "test", lambda *args: raw)
        self.assertEqual(len(tracks), 1)
        self.assertEqual(tracks[0]["title"], "Valid")
        self.assertIsNone(tracks[0]["thumbnail"])

    def test_degraded_cache_expires_early(self):
        async def check():
            search = music.Search()
            key = ("YouTube", "test")
            old = {"tracks": [], "unavailable": ["YouTube"]}
            search.cache[key] = (music.time.monotonic() - 16, old)
            fresh = await search.query("YouTube", "test", lambda *args: [
                {"url": URL, "title": "Recovered"}
            ])
            self.assertEqual(fresh["unavailable"], [])
            self.assertEqual(fresh["tracks"][0]["title"], "Recovered")
        asyncio.run(check())


if __name__ == "__main__":
    unittest.main()
