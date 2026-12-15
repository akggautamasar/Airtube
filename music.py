"""Music providers and the private, single-owner library."""

import asyncio
import html
import http.client
import json
import os
import re
import tempfile
import threading
import time
from itertools import zip_longest
from typing import Literal

import httpx
from pydantic import BaseModel, Field

import media

AIRSONGS = "https://airsongsapi.vercel.app"
SAAVN = "https://jiosaavn-ap-it.vercel.app"
JAMENDO_API = "https://api.jamendo.com/v3.0/tracks/"
JAMENDO_TRACK = "https://www.jamendo.com/track/"
SONG = SAAVN + "/song?id="
SOURCES = (
    "All",
    "JioSaavn",
    "YouTube Music",
    "YouTube",
    "SoundCloud",
    "Bilibili",
    "Niconico",
    "Jamendo",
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


def song_id(url):
    if url.startswith(SONG) and re.fullmatch(
        r"[\w-]{3,40}", url[len(SONG) :], re.ASCII
    ):
        return url[len(SONG) :]


def cdn(url):
    if (
        isinstance(url, str)
        and len(url) <= 2048
        and re.fullmatch(r"https://(?:[a-z0-9-]+\.)*saavncdn\.com/[^\\\s]+", url)
    ):
        return url


def json_response(url, params, timeout=4):
    """Bound JSON from fixed provider endpoints; never follow arbitrary redirects."""
    with httpx.stream(
        "GET", url, params=params, timeout=timeout, trust_env=False,
        follow_redirects=False, headers={"Accept": "application/json"},
    ) as res:
        res.raise_for_status()
        body = bytearray()
        for chunk in res.iter_bytes():
            body.extend(chunk)
            if len(body) > 1_000_000:
                raise ValueError("Provider response too large")
        return json.loads(body)


def airsongs(path, params):
    """Adapt the array response used by the existing AirSongs website and bot."""
    if path == "/search":
        data = json_response(AIRSONGS + "/result/", {
            "query": params["query"], "page": 1, "limit": 32,
        }, timeout=3)
        if not isinstance(data, list):
            raise ValueError("Unexpected AirSongs search response")
        rows = [
            dict(row, title=row.get("song") or row.get("title"),
                 more_info={"singers": row.get("primary_artists")})
            for row in data if isinstance(row, dict)
        ]
        return {"status": True, "results": rows}
    if path == "/song":
        data = json_response(AIRSONGS + "/song/", {"query": params["id"]}, timeout=3)
        if isinstance(data, list):
            for row in data:
                if isinstance(row, dict) and row.get("id") == params["id"]:
                    return dict(row, status=True)
    raise ValueError("Unexpected AirSongs song response")


def api(path, **params):
    # Prefer the deployment used by AirSongs; keep legacy IDs and fallback intact.
    try:
        data = airsongs(path, params)
        if path == "/search" or (cdn(data.get("media_url")) or isinstance(data.get("media_urls"), dict)):
            return data
    except (httpx.HTTPError, ValueError):
        pass
    try:
        data = json_response(SAAVN + path, params)
        if isinstance(data, dict) and data.get("status") is True:
            return data
    except (httpx.HTTPError, ValueError):
        pass
    raise media.MediaError("JioSaavn is unavailable. Try another source.")


def duration(value):
    try:
        parts = str(value).split(":")
        if len(parts) <= 3:
            return sum(int(n) * 60**i for i, n in enumerate(reversed(parts))) or None
    except ValueError:
        pass


def saavn_search(query):
    payload = api("/search", query=query).get("results")
    if not isinstance(payload, list):
        raise media.MediaError("JioSaavn returned an invalid search response.")
    results = []
    for row in payload:
        if not isinstance(row, dict):
            continue
        key, title = row.get("id"), row.get("title")
        if not isinstance(key, str) or not isinstance(title, str):
            continue
        url = SONG + key
        title = html.unescape(title).strip()
        if not song_id(url) or not title:
            continue
        more = row.get("more_info")
        more = more if isinstance(more, dict) else {}
        images = row.get("images")
        images = images if isinstance(images, dict) else {}
        creator = next(
            (v for v in (more.get("singers"), row.get("album")) if isinstance(v, str) and v.strip()),
            "",
        )
        length = duration(row.get("duration"))
        results.append(
            dict(
                url=url,
                title=title[:260],
                creator=html.unescape(creator).strip()[:180],
                duration=length if length is not None and 0 <= length <= 604800 else None,
                thumbnail=next(
                    (valid for v in (images.get("500x500"), images.get("150x150"), row.get("image"))
                     if (valid := cdn(v))),
                    None,
                ),
            )
        )
    return results


def resolve_song(key):
    data = api("/song", id=key)
    if data.get("id") != key:
        raise media.MediaError("The song could not be verified.")
    links = data.get("media_urls")
    links = links if isinstance(links, dict) else {}
    variants = [(n, cdn(links.get(f"{n}_KBPS"))) for n in (320, 160, 96, 64, 48)]
    variants.append((None, cdn(data.get("media_url"))))
    available = {}
    for rate, url in variants:
        if url:
            available.setdefault(url, rate)
    if not available:
        raise media.MediaError("No full audio available. Try a different source.")
    return dict(
        url=next(iter(available)),
        variants=list(available),
        mime="audio/mp4",
        title=html.unescape(data.get("song") or key)[:200],
        channel=html.unescape(data.get("singers") or data.get("primary_artists") or "")[
            :180
        ],
        thumbnail=cdn(data.get("image")),
        duration=duration(data.get("duration")),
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


def save_song(variants, directory, progress):
    """Some CDN hosts label AAC in an MP4 container as video/mp4 or binary."""
    limit = 150_000_000
    for url in variants:
        try:
            with media.fetch(url, timeout=10) as (final, res):
                size = res.length
                if not cdn(final) or (size or 0) > limit:
                    continue
                deadline = time.monotonic() + 180
                block = res.read(65536)
                if block[4:8] == b"ftyp":
                    output = directory / "media.m4a"
                elif block.startswith(b"ID3") or (
                    len(block) >= 2 and block[0] == 255 and block[1] & 224 == 224
                ):
                    output = directory / "media.mp3"
                else:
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
                    if size is None or stream.tell() == size:
                        return output
                output.unlink(missing_ok=True)
        except (media.MediaError, OSError, http.client.HTTPException):
            continue
    raise media.MediaError("JioSaavn audio unavailable. Choose another source.")


def jamendo_id(url):
    if url.startswith(JAMENDO_TRACK):
        key = url[len(JAMENDO_TRACK):]
        if re.fullmatch(r"[0-9]{1,16}", key):
            return key


def jamendo_rows(**params):
    client_id = os.getenv("JAMENDO_CLIENT_ID", "").strip()
    if not client_id:
        raise media.MediaError("Jamendo requires JAMENDO_CLIENT_ID on the server.")
    try:
        data = json_response(JAMENDO_API, dict(
            params, client_id=client_id, format="json", type="single albumtrack",
            audiodlformat="mp32", imagesize=500,
        ))
        if data.get("headers", {}).get("status") == "success" and isinstance(data.get("results"), list):
            return data["results"]
    except (httpx.HTTPError, ValueError, AttributeError):
        pass
    raise media.MediaError("Jamendo is unavailable. Try another source.")


def jamendo_download(row):
    # Respect artist download permissions and only accept Jamendo's own HTTPS URLs.
    url = row.get("audiodownload")
    if row.get("audiodownload_allowed") is True and isinstance(url, str) and re.fullmatch(
        r"https://(?:[a-z0-9-]+\.)*jamendo\.com/[^\\\s]+", url
    ):
        return url


def jamendo_search(query):
    tracks = []
    for row in jamendo_rows(search=query, limit=40):
        if not isinstance(row, dict) or not jamendo_download(row):
            continue
        url = JAMENDO_TRACK + str(row.get("id", ""))
        if not jamendo_id(url) or not isinstance(row.get("name"), str):
            continue
        image = row.get("image")
        tracks.append(dict(
            url=url, title=row["name"], creator=row.get("artist_name") or "",
            duration=duration(row.get("duration")),
            thumbnail=image if isinstance(image, str) and image.startswith("https://usercontent.jamendo.com") else None,
        ))
    return tracks


def resolve_jamendo(key):
    for row in jamendo_rows(id=key, limit=1):
        if not isinstance(row, dict) or str(row.get("id")) != key:
            continue
        url = jamendo_download(row)
        if not url:
            break
        result = media.inspect_file(url, page=False)
        if not result["mime"].startswith("audio/"):
            break
        result.update(title=str(row.get("name") or key)[:200],
                      channel=str(row.get("artist_name") or "")[:180],
                      duration=duration(row.get("duration")))
        return result
    raise media.MediaError("This Jamendo track is not available for download.")


class Search:
    """Keep lookups independent of the download worker and bound slow providers."""

    def __init__(self):
        self.slots = threading.BoundedSemaphore(5)
        self.cache = {}

    def lookup(self, provider, query, extract):
        if not self.slots.acquire(blocking=False):
            return None
        try:
            raw = (
                saavn_search(query)
                if provider == "JioSaavn"
                else jamendo_search(query) if provider == "Jamendo"
                else extract(provider, query, 16)
            )
            rows = []
            if not isinstance(raw, list):
                return None
            for row in raw[:64]:
                if not isinstance(row, dict) or not isinstance(row.get("title"), str):
                    continue
                track = dict(row, source=provider)
                thumbnail = track.get("thumbnail")
                if not isinstance(thumbnail, str) or len(thumbnail) > 2048:
                    track["thumbnail"] = None
                track["title"] = track["title"].strip()[:260]
                creator = track.get("creator")
                track["creator"] = creator[:180] if isinstance(creator, str) else ""
                try:
                    rows.append(Track(**track).model_dump())
                except ValueError:
                    continue
                if len(rows) == 16:
                    break
            return rows
        except Exception:
            # Provider errors can include signed URLs and private query text.
            return None
        finally:
            self.slots.release()

    async def query(self, source, query, extract):
        key = (source, query.casefold())
        cached = self.cache.get(key)
        # Retry degraded searches sooner so a recovering provider is not hidden
        # for the full healthy-cache lifetime.
        if cached:
            ttl = 15 if cached[1]["unavailable"] else 180
            if time.monotonic() - cached[0] < ttl:
                return cached[1]
        providers = MIX if source == "All" else (source,)
        if source == "All" and os.getenv("JAMENDO_CLIENT_ID", "").strip():
            providers += ("Jamendo",)

        async def fetch(provider):
            try:
                return await asyncio.wait_for(
                    asyncio.to_thread(self.lookup, provider, query, extract),
                    timeout=6 if source == "All" else 12,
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
                        await asyncio.wait(pending, timeout=1.25)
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
