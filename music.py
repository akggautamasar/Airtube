"""Music providers and the private, single-owner library."""

import asyncio
import html
import http.client
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from itertools import zip_longest
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

import catalog
import media

SAAVN = "https://airsongsapi.vercel.app"
SONG = "https://jiosaavn-ap-it.vercel.app/song?id="
songs = catalog.Cache()
SOURCES = (
    "All",
    "JioSaavn",
    "YouTube Music",
    "YouTube",
    "SoundCloud",
    "Bilibili",
    "Niconico",
    *catalog.PROVIDERS,
)
MIX = ("YouTube", "JioSaavn", "SoundCloud")


class Preferences(BaseModel):
    mode: Literal["audio", "choose"] = "choose"
    thumbnails: bool = True
    source: str = "All"


class Track(BaseModel):
    url: str = Field(min_length=1, max_length=2048)
    title: str = Field(min_length=1, max_length=260)
    creator: str = Field(default="", max_length=180)
    source: str = Field(default="", max_length=40)
    duration: float | None = Field(default=None, ge=0, le=604800)
    thumbnail: str | None = Field(default=None, max_length=2048)
    quality: str | None = Field(default=None, max_length=24)
    restricted: bool = False


class Edit(BaseModel):
    action: Literal["create", "delete", "add", "remove"]
    name: str = Field(min_length=1, max_length=48)
    track: Track | None = None


def read(path, default):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def write(path, value):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as out:
        try:
            json.dump(value, out, ensure_ascii=False)
            out.flush()
            os.fsync(out.fileno())
            os.replace(out.name, path)
        finally:
            if os.path.exists(out.name):
                os.unlink(out.name)


def library(root, edit=None):
    path = root / "music-library.json"
    lists = read(path, {"Liked songs": []})
    if not edit:
        return lists
    name = edit.name.strip()
    if not name or any(ord(c) < 32 for c in name):
        raise ValueError("Choose a playlist name.")
    if edit.action == "create":
        if name in lists or len(lists) >= 51:
            raise ValueError("Choose a new name or free a playlist slot.")
        lists[name] = []
    elif name not in lists:
        raise ValueError("That playlist no longer exists.")
    elif edit.action == "delete":
        if name == "Liked songs":
            raise ValueError("The liked songs list is permanent.")
        del lists[name]
    else:
        if not edit.track:
            raise ValueError("Choose a track.")
        songs = [s for s in lists[name] if s["url"] != edit.track.url]
        if edit.action == "add":
            songs.insert(0, edit.track.model_dump())
        lists[name] = songs
        if sum(map(len, lists.values())) > 2000:
            raise ValueError("Library full. Remove some tracks first.")
    write(path, lists)
    return lists


def canonical_page(value):
    if not isinstance(value, str):
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if (
        parts.scheme == "https"
        and parts.netloc in ("jiosaavn.com", "www.jiosaavn.com")
        and re.fullmatch(r"/song/[\w.%~-]+/[a-zA-Z0-9_,.-]{4,64}/?", parts.path)
    ):
        return "https://www.jiosaavn.com" + parts.path.rstrip("/")


def audio_rate(url):
    """Only the exact public AAC file format supplied by AirSongs."""
    if isinstance(url, str) and (
        m := re.fullmatch(
            r"https://aac[.]saavncdn[.]com/[0-9]{1,8}/[a-fA-F0-9]{32}_(320|256|192|160|128|96|64|48)[.]mp4",
            url,
        )
    ):
        return int(m[1])


def song_id(url):
    if audio_rate(url):
        return url
    # Keep pre-upgrade references usable in the library and in browser queues.
    if url.startswith(SONG) and re.fullmatch(
        r"[\w-]{3,40}", url[len(SONG) :], re.ASCII
    ):
        return url[len(SONG) :]
    return canonical_page(url)


def cdn(url):
    if (
        isinstance(url, str)
        and len(url) <= 2048
        and re.fullmatch(r"https://(?:[a-z0-9-]+\.)*saavncdn\.com/[^\\\s]+", url)
    ):
        return url


def api(path, **params):
    return catalog.get_json(SAAVN + path, params)


def restricted(row):
    return any(
        str(row.get(key)).lower() in ("1", "true") for key in ("disabled", "is_drm")
    ) or (
        "pro only"
        in str(
            row.get("disabled_text") or (row.get("rights") or {}).get("reason", "")
        ).lower()
    )


def variants(row):
    # The catalogue can label a listing Pro Only even when the API also
    # supplies a public AAC file. Use only that exact link in this case.
    if restricted(row):
        url = row.get("media_url")
        rate = audio_rate(url)
        return {url: rate} if rate and url != row.get("media_preview_url") else {}
    choices = {}

    def add(value, rate=None):
        if not cdn(value) or value == row.get("media_preview_url"):
            return
        parts = urlsplit(value)
        if (
            (parts.hostname or "").startswith("preview.")
            or not re.search(r"\.(?:mp4|m4a)$", parts.path, re.I)
            or "_p." in parts.path
        ):
            return
        suffix = re.search(r"_(320|256|192|160|128|96|64|48)\.", parts.path)
        choices[value] = int(suffix[1]) if suffix else rate

    add(row.get("media_url"))
    for n in (320, 256, 192, 160, 128, 96, 64, 48):
        add((row.get("media_urls") or {}).get(f"{n}_KBPS"), n)
    return dict(sorted(choices.items(), key=lambda pair: pair[1] or 0, reverse=True))


def remember_song(row):
    key = str(row.get("id") or "")
    if not re.fullmatch(r"[\w-]{3,40}", key, re.ASCII) or not row.get("song"):
        return
    # Retain only the fields needed for this recording. No session data, lyrics or encrypted fields.
    page = canonical_page(row.get("perma_url"))
    urls = variants(row)
    item = dict(
        id=key,
        page=page,
        title=html.unescape(str(row["song"]))[:240],
        creator=html.unescape(
            str(
                row.get("singers")
                or row.get("primary_artists")
                or row.get("album")
                or ""
            )
        )[:180],
        duration=catalog.seconds(row.get("duration")),
        thumbnail=cdn(row.get("image")),
        urls=urls,
        restricted=restricted(row) and not urls,
    )
    songs.store(key, item)
    if page:
        songs.store(page, item)
    return item


def saavn_search(query):
    # AirSongs returns the playable link with each result. Never fabricate a 320k URL.
    raw = api("/result/", query=query, page=1, limit=50)
    if not isinstance(raw, list):
        raise media.MediaError("JioSaavn search unavailable.")
    results = []
    for row in raw[:50]:
        if not isinstance(row, dict) or not (song := remember_song(row)):
            continue
        rate = next(iter(song["urls"].values()), None)
        results.append(
            dict(
                url=song["page"] or SONG + song["id"],
                title=song["title"],
                creator=song["creator"],
                thumbnail=song["thumbnail"],
                duration=song["duration"],
                restricted=song["restricted"],
                quality=f"{rate} kbps" if rate else None,
            )
        )
    return results


def lookup_song(key, title=None):
    if item := songs.read(key):
        return item
    raw = api("/song/", query=key)
    rows = raw if isinstance(raw, list) else [raw]
    for row in rows:
        if not isinstance(row, dict):
            continue
        page = canonical_page(row.get("perma_url"))
        if key != page and key != str(row.get("id")):
            continue
        if song := remember_song(row):
            return song
    # Older playlists stored only an ID. The by-ID route sometimes returns
    # an unrelated result. A title lookup is safe only on an exact ID match.
    if title and not canonical_page(key):
        saavn_search(title)
        if found := songs.read(key):
            return found
    raise media.MediaError(
        "AirSongs returned a different or missing recording. Search the title again."
    )


def resolve_song(key, title=None):
    if rate := audio_rate(key):
        song = dict(
            title="JioSaavn audio",
            creator="JioSaavn",
            thumbnail=None,
            duration=None,
            urls={key: rate},
            restricted=False,
        )
    else:
        song = lookup_song(key, title)
    if song["restricted"]:
        return {"match": song}
    available = song["urls"]
    if not available:
        raise media.MediaError("No full audio available. Try a different source.")
    return dict(
        url=next(iter(available)),
        variants=list(available),
        mime="audio/mp4",
        title=song["title"],
        channel=song["creator"],
        duration=song["duration"],
        thumbnail=song["thumbnail"],
        rows=[
            dict(
                id="original",
                audio=True,
                video=False,
                direct=True,
                ext="m4a",
                codec="aac",
                size=None,
                bitrate=next(iter(available.values())),
            )
        ],
    )


def recording_match(song, tracks):
    """Only accept a close public match. A title alone is insufficient."""

    def words(value):
        return set(re.findall(r"[\w\u0900-\u097f]+", value.casefold()))

    title = words(re.split(r"\s*[\[(]from\b", song["title"], flags=re.I)[0])
    artist = words(song["creator"].split(",")[0])
    if not title or not artist or not song["duration"]:
        return
    versions = {
        "cover",
        "reprise",
        "slowed",
        "sped",
        "remix",
        "karaoke",
        "live",
        "instrumental",
        "lofi",
        "mashup",
        "acoustic",
        "unplugged",
        "nightcore",
        "reverb",
        "teaser",
        "shorts",
    }
    fits = []
    for track in tracks:
        if not track.get("duration"):
            continue
        name = words(track["title"])
        distance = abs(track["duration"] - song["duration"])
        if (
            title <= name
            and artist <= name | words(track.get("creator") or "")
            and versions & title == versions & name
            and distance <= min(8, max(2, song["duration"] * 0.025))
        ):
            fits.append((distance, track))
    return min(fits, key=lambda pair: pair[0])[1] if fits else None


async def find_version(song, search, extract):
    query = (song["title"] + " " + song["creator"].split(",")[0]).strip()[:150]
    batches = await asyncio.gather(
        *(search.query(site, query, extract) for site in ("YouTube Music", "YouTube"))
    )
    match = recording_match(song, [t for batch in batches for t in batch["tracks"]])
    if not match:
        raise media.MediaError(
            "JioSaavn restricts this track. No close public match found. Choose another version."
        )
    return match


def playable_aac(path):
    # Require decodable AAC before accepting an MP4. Reject encrypted files,
    # invalid containers and HTML error pages without changing the original bytes.
    try:
        result = subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-protocol_whitelist",
                "file",
                "-f",
                "mov",
                "-c:a",
                "aac",
                "-i",
                str(path),
                "-map",
                "0:a:0",
                "-frames:a",
                "1",
                "-f",
                "s16le",
                "pipe:1",
            ],
            capture_output=True,
            timeout=10,
        )
        return result.returncode == 0 and bool(result.stdout)
    except (OSError, subprocess.TimeoutExpired):
        return False


def save_song(variants, directory, progress):
    """Some CDN hosts label AAC in an MP4 container as video/mp4 or binary."""
    output = directory / "media.m4a"
    limit = 150_000_000
    for url in variants:
        try:
            with media.fetch(url, timeout=10) as (final, res):
                size = res.length
                if not cdn(final) or (size or 0) > limit:
                    continue
                deadline = time.monotonic() + 180
                block = res.read(65536)
                if block[4:8] != b"ftyp":
                    continue
                with output.open("wb") as stream:
                    while block:
                        if (
                            stream.tell() + len(block) > limit
                            or time.monotonic() > deadline
                        ):
                            raise media.MediaError("Track too large.")
                        stream.write(block)
                        progress(
                            dict(
                                downloaded_bytes=stream.tell(),
                                total_bytes=size,
                                info_dict={"format_id": "original"},
                            )
                        )
                        block = res.read(256 * 1024)
                    complete = size is None or stream.tell() == size
                if complete and playable_aac(output):
                    return output
        except (media.MediaError, OSError, http.client.HTTPException):
            continue
    raise media.MediaError("JioSaavn audio unavailable. Choose another source.")


class Search:
    """Keep lookups independent of the download worker and bound slow providers."""

    def __init__(self):
        self.slots = threading.BoundedSemaphore(5)
        self.cache = {}

    def lookup(self, provider, query, extract):
        if not self.slots.acquire(blocking=False):
            return None
        try:
            if provider == "JioSaavn":
                raw = saavn_search(query)
            elif provider in catalog.PROVIDERS:
                raw = catalog.PROVIDERS[provider](query)
            else:
                raw = extract(provider, query, 16)
            rows = []
            for row in raw[:16]:
                track = dict(row, source=provider)
                if track.get("thumbnail") and len(track["thumbnail"]) > 2048:
                    track["thumbnail"] = None
                track["title"] = track["title"][:260]
                track["creator"] = (track.get("creator") or "")[:180]
                try:
                    rows.append(Track(**track).model_dump())
                except ValueError:
                    continue
            return rows
        except Exception:
            # Provider errors can include signed URLs and private query text.
            return None
        finally:
            self.slots.release()

    async def query(self, source, query, extract):
        if rate := audio_rate(query):
            track = Track(
                url=query,
                title="JioSaavn audio",
                source="JioSaavn",
                creator="JioSaavn",
                quality=f"{rate} kbps",
            )
            return {"tracks": [track.model_dump()], "unavailable": []}
        key = (source, query.casefold())
        cached = self.cache.get(key)
        if cached and time.monotonic() - cached[0] < (
            12 if cached[1]["unavailable"] else 180
        ):
            return cached[1]
        providers = MIX if source == "All" else (source,)

        async def fetch(provider):
            try:
                return await asyncio.wait_for(
                    asyncio.to_thread(self.lookup, provider, query, extract),
                    timeout=12
                    if source == "All"
                    else 28
                    if source == "Internet Archive"
                    else 16,
                )
            except asyncio.TimeoutError:
                return None

        # Give slower services a short grace period after the first useful
        # results. A failure or an empty response cannot end a search early.
        tasks = [asyncio.create_task(fetch(p)) for p in providers]
        pending = set(tasks)
        try:
            while pending:
                done, pending = await asyncio.wait(
                    pending, return_when=asyncio.FIRST_COMPLETED
                )
                if any(t.result() for t in done):
                    if pending:
                        await asyncio.wait(pending, timeout=3.0)
                    break
            batches = [t.result() if t.done() else None for t in tasks]
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
        seen, tracks = set(), []
        for group in zip_longest(*(batch or [] for batch in batches)):
            for track in group:
                if track and track["url"] not in seen:
                    seen.add(track["url"])
                    tracks.append(track)
        result = dict(
            tracks=tracks,
            unavailable=[p for p, b in zip(providers, batches) if b is None],
        )
        if tracks:
            self.cache[key] = time.monotonic(), result
            if len(self.cache) > 64:
                self.cache.pop(next(iter(self.cache)))
        return result
