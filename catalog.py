"""Audio catalogues with stable public references. No credentials or extractor cookies."""

import hashlib
import html
import http.client
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import PurePosixPath
from urllib.parse import quote

import httpx

import media

AUDIUS = "https://api.audius.co/v1/tracks"
COMMONS = "https://commons.wikimedia.org/w/api.php"
ARCHIVE = "https://archive.org"
AUDIO_ID = re.compile(re.escape(AUDIUS) + r"/([A-Za-z0-9_-]{2,30})")
PAGE_ID = re.compile(r"https://commons\.wikimedia\.org/\?curid=([1-9][0-9]{0,11})")
ITEM = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,119}")
ARCHIVE_ID = re.compile(
    re.escape(ARCHIVE) + r"/details/(" + ITEM.pattern + r")#audio-([0-9a-f]{20})"
)
MAX_BYTES = 220_000_000
USER_AGENT = "AirtubeMusic/1.0 (+https://github.com/akggautamasar/Airtube)"
ITEM_WORKERS = ThreadPoolExecutor(max_workers=3, thread_name_prefix="album")


def get_json(endpoint, params):
    # All endpoint origins are constants. Never follow redirects to unknown hosts.
    try:
        with httpx.stream(
            "GET",
            endpoint,
            params=params,
            headers={"User-Agent": USER_AGENT},
            timeout=12,
            trust_env=False,
        ) as res:
            res.raise_for_status()
            body = bytearray()
            for chunk in res.iter_bytes(65536):
                body.extend(chunk)
                if len(body) > 2_000_000:
                    raise ValueError
            return json.loads(body)
    except (httpx.HTTPError, ValueError):
        raise media.MediaError("Music source unavailable. Please retry.") from None


class Cache:
    """Small, thread-safe metadata cache. Never send transient audio URLs to clients."""

    def __init__(self):
        self.lock = threading.Lock()
        self.items = {}

    def store(self, key, value):
        with self.lock:
            self.items[key] = (time.monotonic() + 600, value)
            if len(self.items) > 512:
                self.items.pop(next(iter(self.items)))

    def read(self, key):
        with self.lock:
            expires, value = self.items.get(key, (0, None))
            return value if expires > time.monotonic() else None


cache = Cache()


def seconds(value):
    try:
        parts = str(value).split(":")
        if 1 <= len(parts) <= 3:
            result = sum(float(n) * 60**i for i, n in enumerate(reversed(parts)))
            if 0 < result <= 604800:
                return round(result)
    except ValueError:
        pass


def entry(url, title, creator, duration, thumbnail, audio, ext=None):
    record = dict(
        url=url,
        title=html.unescape(str(title))[:260],
        creator=html.unescape(str(creator or ""))[:180],
        duration=seconds(duration),
        thumbnail=thumbnail
        if isinstance(thumbnail, str) and thumbnail.startswith("https://")
        else None,
        quality=ext.upper() if ext else None,
    )
    cache.store(url, (record, audio, ext))
    return record


def audius_rows(rows):
    results = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = AUDIUS + "/" + str(row.get("id") or "")
        if (
            not AUDIO_ID.fullmatch(url)
            or not row.get("title")
            or row.get("is_downloadable") is not True
            or row.get("is_download_gated") is not False
            or (row.get("access") or {}).get("download") is not True
            or row.get("is_available") is False
            or row.get("is_unlisted")
            or row.get("is_delete")
        ):
            continue
        results.append(
            entry(
                url,
                row["title"],
                (row.get("user") or {}).get("name"),
                row.get("duration"),
                (row.get("artwork") or {}).get("480x480"),
                url + "/download?app_name=Airtube",
            )
        )
    return results


def audius_search(query):
    data = get_json(
        AUDIUS + "/search",
        dict(query=query, limit=50, is_downloadable="true", app_name="Airtube"),
    )
    return audius_rows(data["data"])


def commons_rows(**params):
    data = get_json(
        COMMONS,
        dict(
            action="query",
            format="json",
            formatversion=2,
            prop="imageinfo",
            iiprop="url|mime|size",
            **params,
        ),
    )
    if "error" in data:
        raise media.MediaError("Commons is unavailable.")
    results = []
    for row in sorted(
        data.get("query", {}).get("pages", []), key=lambda x: x.get("index", 0)
    ):
        info = (row.get("imageinfo") or [{}])[0]
        target = info.get("url", "").partition("?")[0]
        if (
            row.get("ns") != 6
            or not target.startswith("https://upload.wikimedia.org/wikipedia/commons/")
            or not info.get("mime", "").startswith(("audio/", "application/ogg"))
            or info.get("height")
            or not 0 < info.get("size", 0) <= MAX_BYTES
        ):
            continue
        path = PurePosixPath(row["title"].removeprefix("File:"))
        ext = path.suffix.lower().lstrip(".")
        if ext not in ("ogg", "oga", "flac", "wav", "mp3", "opus", "m4a"):
            continue
        results.append(
            entry(
                "https://commons.wikimedia.org/?curid=" + str(row["pageid"]),
                path.stem,
                "Wikimedia Commons",
                info.get("duration"),
                None,
                target,
                "ogg" if ext == "oga" else ext,
            )
        )
    return results


def keywords(query):
    return " ".join(re.sub(r"[^\w\s\u0900-\u097f]", " ", query).split())


def commons_search(query):
    words = keywords(query)
    if not words:
        return []
    return commons_rows(
        generator="search",
        gsrsearch=f'filetype:audio intitle:"{words}"',
        gsrnamespace=6,
        gsrlimit=20,
    )


def archive_album(item):
    if not ITEM.fullmatch(item):
        return []
    data = get_json(ARCHIVE + "/metadata/" + item, {})
    meta = data.get("metadata", {})
    if (
        meta.get("identifier") != item
        or meta.get("mediatype") != "audio"
        or data.get("is_dark")
        or str(meta.get("access-restricted-item", "")).lower() in ("true", "1")
        or not re.match(
            r"^https?://(?:www\.)?creativecommons\.org/(?:licenses|publicdomain)/",
            str(meta.get("licenseurl", "")),
        )
    ):
        return []
    creator = meta.get("creator") or meta.get("title")
    if isinstance(creator, list):
        creator = ", ".join(map(str, creator))
    formats = ("flac", "wav", "m4a", "ogg", "mp3")
    chosen = {}
    for f in data.get("files", [])[:1000]:
        name = f.get("name", "")
        path = PurePosixPath(name)
        ext = path.suffix[1:].lower()
        if (
            not name
            or path.is_absolute()
            or ".." in path.parts
            or "\\" in name
            or f.get("private")
            or ext not in formats
            or not str(f.get("size")).isdigit()
            or not 0 < int(f["size"]) <= MAX_BYTES
            or "sample" in str(f.get("format", "")).lower()
        ):
            continue
        group = str(path.with_suffix(""))
        if group not in chosen or formats.index(ext) < formats.index(chosen[group][0]):
            chosen[group] = (ext, f)
    result = []
    for group, (ext, f) in list(chosen.items())[:80]:
        token = hashlib.sha256(group.encode()).hexdigest()[:20]
        title = (
            f.get("title")
            or (meta.get("title") if len(chosen) == 1 else None)
            or PurePosixPath(group).name
        )
        result.append(
            entry(
                f"{ARCHIVE}/details/{item}#audio-{token}",
                title,
                creator,
                f.get("length"),
                ARCHIVE + "/services/img/" + item,
                ARCHIVE + "/download/" + item + "/" + quote(f["name"]),
                ext,
            )
        )
    return result


def archive_search(query):
    words = keywords(query)
    if not words:
        return []
    data = get_json(
        ARCHIVE + "/advancedsearch.php",
        dict(
            q=f'mediatype:audio AND licenseurl:*creativecommons.org* AND (title:"{words}" OR creator:"{words}")',
            rows=4,
            output="json",
            **{"fl[]": "identifier"},
        ),
    )
    albums = [
        ITEM_WORKERS.submit(archive_album, doc["identifier"])
        for doc in data["response"]["docs"][:4]
    ]
    rows = []
    for future in albums:
        try:
            rows.append(future.result())
        except (media.MediaError, TypeError, ValueError):
            continue
    if albums and not rows:
        raise media.MediaError("Archive metadata unavailable.")
    # Interleave albums so the first long release cannot bury other artists.
    return [album[i] for i in range(16) for album in rows if i < len(album)]


PROVIDERS = {
    "Audius": audius_search,
    "Internet Archive": archive_search,
    "Wikimedia Commons": commons_search,
}


def supported(url):
    return any(pattern.fullmatch(url) for pattern in (AUDIO_ID, PAGE_ID, ARCHIVE_ID))


def inspect_track(url):
    hit = cache.read(url)
    if not hit:
        if AUDIO_ID.fullmatch(url):
            audius_rows([get_json(url, {"app_name": "Airtube"})["data"]])
        elif page := PAGE_ID.fullmatch(url):
            commons_rows(pageids=page[1])
        elif item := ARCHIVE_ID.fullmatch(url):
            archive_album(item[1])
        hit = cache.read(url)
    if not hit:
        raise media.MediaError("This recording is no longer available for download.")
    row, audio, ext = hit
    return dict(
        url=audio,
        title=row["title"],
        channel=row["creator"],
        duration=row["duration"],
        thumbnail=row["thumbnail"],
        mime="audio/catalog",
        rows=[
            dict(
                id="original",
                audio=True,
                video=False,
                direct=True,
                ext=ext or "audio",
                size=None,
            )
        ],
    )


def save(url, directory, progress):
    # Entire redirect chain goes through media.fetch's HTTPS and public-address checks.
    try:
        with media.fetch(url, timeout=20) as (_, res):
            size = res.length
            if (size or 0) > MAX_BYTES:
                raise media.MediaError("Track exceeds the music size limit.")
            head = res.read(65536)
            ext = (
                "flac"
                if head.startswith(b"fLaC")
                else "ogg"
                if head.startswith(b"OggS")
                else "wav"
                if head.startswith(b"RIFF") and head[8:12] == b"WAVE"
                else "m4a"
                if head[4:8] == b"ftyp"
                else "mp3"
                if head.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"))
                else None
            )
            if not ext:
                raise media.MediaError(
                    "The source did not return a supported recording."
                )
            output = directory / ("media." + ext)
            deadline = time.monotonic() + 300
            with output.open("xb") as stream:
                block = head
                while block:
                    if (
                        stream.tell() + len(block) > MAX_BYTES
                        or time.monotonic() > deadline
                    ):
                        raise media.MediaError(
                            "Music transfer exceeded the size or time limit."
                        )
                    stream.write(block)
                    progress(
                        dict(
                            downloaded_bytes=stream.tell(),
                            total_bytes=size,
                            info_dict={"format_id": "original"},
                        )
                    )
                    block = res.read(262144)
                if size is not None and stream.tell() != size:
                    raise media.MediaError("Incomplete recording. Try again.")
            return output
    except (OSError, http.client.HTTPException):
        raise media.MediaError("The audio source is unavailable.") from None


def quality(stream):
    codec = str(stream.get("codec_name") or "").upper()
    if codec == "FLAC" or codec.startswith("PCM_"):
        rate = stream.get("sample_rate")
        return ("FLAC" if codec == "FLAC" else "PCM") + (
            f" · {int(rate) / 1000:g} kHz" if rate and str(rate).isdigit() else ""
        )
    rate = stream.get("bit_rate")
    return codec + (
        f" · {round(int(rate) / 1000)} kbps" if rate and str(rate).isdigit() else ""
    )
