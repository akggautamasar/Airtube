import asyncio
import copy
import html
import hashlib
import hmac
from contextvars import ContextVar
import http.client
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from contextlib import asynccontextmanager, contextmanager
from http.cookiejar import Cookie
from pathlib import Path
from urllib.parse import parse_qs, quote, urljoin, urlsplit

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask
from yt_dlp import YoutubeDL
from yt_dlp.cookies import YoutubeDLCookieJar
from yt_dlp.utils import DownloadError, sanitize_filename

import catalog
import media
import music
import stories
from bot_choices import choose as choose_track

# The service key is generated for the paired Telegram container only.
bot_key = secrets.token_hex(32)
visitor = ContextVar("visitor", default="bot")
root = Path(os.environ.get("CACHE_DIR", "/tmp/airtube-cache"))
jobs, scans = {}, {}
worker = asyncio.Lock()
options = dict(
    quiet=True,
    noprogress=True,
    no_warnings=True,
    noplaylist=True,
    cachedir=False,
    js_runtimes={"node": {}},
    socket_timeout=25,
    retries=3,
    fragment_retries=3,
    concurrent_fragment_downloads=4,
    skip_unavailable_fragments=False,
)


class CookieFileError(ValueError):
    pass


@contextmanager
def youtube_client(config, use_session=True):
    # yt-dlp writes its cookie jar on exit. Keep the supplied session unchanged.
    with tempfile.TemporaryDirectory(prefix="airtube-session-") as folder:
        source = workspace() / "youtube-cookies.txt"
        settings = dict(config)
        if use_session and source.is_file():
            target = Path(folder) / "cookies.txt"
            shutil.copyfile(source, target)
            target.chmod(0o600)
            settings["cookiefile"] = str(target)
        with YoutubeDL(settings) as client:
            yield client


def download_error(exc):
    message = str(exc).lower()
    if (
        "not a bot" in message
        or "confirm you’re" in message
        or "confirm you're" in message
    ):
        if (workspace() / "youtube-cookies.txt").is_file():
            return (
                "YouTube still requires verification. Your saved cookies may have expired, "
                "or YouTube may be rejecting this server connection. Refresh your exported "
                "YouTube cookies in YouTube session below. Downloads are not guaranteed."
            )
        return (
            "YouTube requires sign-in verification from this server. Open YouTube session "
            "below to supply an exported cookies.txt file from your own browser."
        )
    return "YouTube could not complete the request. Check video availability, server access and the yt-dlp version."


def save_cookies(raw, *, instagram=False):
    site = "instagram.com" if instagram else "youtube.com"
    label = "Instagram" if instagram else "YouTube"
    try:
        text = raw.decode("utf-8-sig")
        if not text.startswith(("# Netscape HTTP Cookie File", "# HTTP Cookie File")):
            raise ValueError()
        selected = []
        for line in text.splitlines()[1:]:
            http_only = line.startswith("#HttpOnly_")
            if http_only:
                line = line[len("#HttpOnly_") :]
            elif line.startswith("#") or not line.strip():
                continue
            domain, subdomains, path, secure, expiry, name, value = line.split("\t")
            if subdomains not in ("TRUE", "FALSE") or secure not in ("TRUE", "FALSE"):
                raise ValueError()
            if (
                not path.startswith("/")
                or not name
                or (expiry and not expiry.isdigit())
            ):
                raise ValueError()
            if domain.startswith(".") != (subdomains == "TRUE"):
                raise ValueError()
            domain = domain.lower()
            if domain.lstrip(".") != site and not domain.endswith("." + site):
                continue
            expires = int(expiry) if expiry and int(expiry) else None
            selected.append(
                Cookie(
                    0,
                    name,
                    value,
                    None,
                    False,
                    domain,
                    subdomains == "TRUE",
                    domain.startswith("."),
                    path,
                    True,
                    secure == "TRUE",
                    expires,
                    expires is None,
                    None,
                    None,
                    {"HTTPOnly": ""} if http_only else {},
                )
            )
        if not selected:
            raise ValueError()
    except Exception:
        # Parser errors can contain session values. Do not expose their contents.
        raise CookieFileError(
            f"Choose a Netscape cookies.txt export containing {label} cookies."
        ) from None
    fd, temporary = tempfile.mkstemp(prefix="cookies-", dir=workspace(write=True))
    os.close(fd)
    try:
        output = YoutubeDLCookieJar(temporary)
        for cookie in selected:
            output.set_cookie(cookie)
        output.save(ignore_discard=True, ignore_expires=True)
        if instagram:
            state = stories.session_state(Path(temporary))
            if state != "saved":
                raise CookieFileError(
                    "Instagram login expired. Export again after signing in."
                    if state == "expired"
                    else "Missing Instagram login cookie. Export Instagram cookies while signed in."
                )
        os.replace(
            temporary,
            workspace()
            / ("instagram-cookies.txt" if instagram else "youtube-cookies.txt"),
        )
    finally:
        Path(temporary).unlink(missing_ok=True)


def workspace(write=False):
    if visitor.get() == "bot":
        return root
    folder = root / "browsers" / visitor.get()
    if write:
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    return folder


def own(record):
    return record.get("owner", "bot") == visitor.get()


def sign(value):
    return hmac.new(bot_key.encode(), value.encode(), hashlib.sha256).hexdigest()


async def select_workspace(request: Request, response: Response):
    supplied = request.headers.get("x-airtube-service")
    if supplied is not None:
        if not secrets.compare_digest(supplied.encode(), bot_key.encode()):
            raise HTTPException(403, "Invalid service key")
        who = "bot"
    else:
        if request.method not in ("GET", "HEAD") and request.headers.get(
            "sec-fetch-site"
        ) in ("cross-site", "same-site"):
            raise HTTPException(403, "Use the Airtube website.")
        secure = (
            request.url.scheme == "https"
            or request.headers.get("x-forwarded-proto") == "https"
        )
        cookie = "__Host-airtube" if secure else "airtube-browser"
        who, _, signature = request.cookies.get(cookie, "").partition(".")
        if not re.fullmatch("[a-f0-9]{32}", who) or not secrets.compare_digest(
            sign(who).encode(), signature.encode()
        ):
            who = secrets.token_hex(16)
            request.state.new_cookie = (cookie, who + "." + sign(who), secure)
            set_browser_cookie(request, response)
    token = visitor.set(who)
    try:
        yield
    finally:
        visitor.reset(token)


def set_browser_cookie(request, response):
    if info := getattr(request.state, "new_cookie", None):
        name, value, secure = info
        response.set_cookie(
            name, value, max_age=31536000, httponly=True, secure=secure, samesite="lax"
        )
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def cleanup():
    while True:
        now = time.monotonic()
        for key, job in list(jobs.items()):
            if job.get("expires", float("inf")) < now and not job["readers"]:
                shutil.rmtree(job["directory"], ignore_errors=True)
                del jobs[key]
        for key, scan in list(scans.items()):
            if scan["expires"] < now:
                del scans[key]
        await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(app):
    global bot_key
    if directory := os.getenv("AIRTUBE_SERVICE_DIR"):
        key_path = Path(directory) / "service.key"
        if not key_path.exists():
            with tempfile.NamedTemporaryFile(
                dir=directory, mode="w", delete=False
            ) as tmp:
                tmp.write(secrets.token_hex(32))
            os.replace(tmp.name, key_path)
        bot_key = key_path.read_text().strip()
        if not re.fullmatch("[a-f0-9]{64}", bot_key):
            raise RuntimeError("Invalid Airtube service key")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    for folder in root.glob("airtube-job-*"):
        shutil.rmtree(folder, ignore_errors=True)
    task = asyncio.create_task(cleanup())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(
    lifespan=lifespan,
    dependencies=[Depends(select_workspace)],
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.get("/")
async def home(request: Request):
    return set_browser_cookie(
        request, FileResponse(Path(__file__).with_name("index.html"))
    )


@app.get("/music")
async def music_home(request: Request):
    return set_browser_cookie(
        request, FileResponse(Path(__file__).with_name("music.html"))
    )


music_search = music.Search()


@app.get("/music/search")
async def search_music(q: str, source: str = "All"):
    if source not in music.SOURCES or not 1 <= len(q.strip()) <= 150:
        raise HTTPException(422, "Choose a source and enter up to 150 characters.")
    return await music_search.query(source, q.strip(), search_media)


@app.get("/music/settings")
async def preferences():
    return music.read(
        workspace() / "music-settings.json", music.Preferences().model_dump()
    )


@app.put("/music/settings")
async def update_preferences(settings: music.Preferences):
    if settings.source not in music.SOURCES:
        raise HTTPException(422, "Unknown source.")
    music.write(workspace(write=True) / "music-settings.json", settings.model_dump())
    return settings


@app.get("/music/library")
async def library():
    return music.library(workspace())


def track_url(url):
    return music.canonical_page(url) or (
        url if music.song_id(url) or catalog.supported(url) else media_url(url)
    )


@app.post("/music/library")
async def update_library(edit: music.Edit):
    if edit.track:
        edit.track.url = track_url(edit.track.url)
        if not (edit.track.thumbnail or "").startswith("https://"):
            edit.track.thumbnail = None
    try:
        return music.library(workspace(write=True), edit)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@app.get("/session")
async def session_status(instagram: bool = False):
    if instagram:
        state = stories.session_state(workspace() / "instagram-cookies.txt")
        return {"configured": state == "saved", "state": state}
    return {"configured": (workspace() / "youtube-cookies.txt").is_file()}


class BotName(BaseModel):
    name: str = Field(pattern=r"^[a-zA-Z0-9_]{2,29}[bB][oO][tT]$")


@app.post("/telegram")
async def heartbeat(bot: BotName):
    if visitor.get() != "bot":
        raise HTTPException(403, "Bot only")
    app.state.bot = (bot.name, time.monotonic())
    return {"ok": True}


@app.get("/telegram")
async def bot_status():
    if visitor.get() != "bot":
        return {"name": None}
    name, seen = getattr(app.state, "bot", (None, 0))
    return {"name": name if time.monotonic() - seen < 150 else None}


@app.put("/session")
async def upload_session(request: Request, instagram: bool = False):
    if request.headers.get("content-type", "").split(";")[0] != "text/plain":
        raise HTTPException(415, "Upload a text cookies file.")
    raw = bytearray()
    async for chunk in request.stream():
        raw.extend(chunk)
        if len(raw) > 256 * 1024:
            raise HTTPException(413, "Cookie file must be smaller than 256 KB.")
    if worker.locked():
        raise HTTPException(409, "Wait for the current request to finish.")
    async with worker:
        try:
            save_cookies(raw, instagram=instagram)
        except CookieFileError as exc:
            raise HTTPException(422, str(exc)) from None
    return {"configured": True}


@app.delete("/session")
async def delete_session(instagram: bool = False):
    if worker.locked():
        raise HTTPException(409, "Wait for the current request to finish.")
    (
        workspace() / ("instagram-cookies.txt" if instagram else "youtube-cookies.txt")
    ).unlink(missing_ok=True)
    return {"configured": False}


def video_id(link):
    try:
        parts = urlsplit(link.strip())
        host = parts.hostname
        path = parts.path.strip("/").split("/")
        if parts.scheme in ("https", "http"):
            if host == "youtu.be" and len(path) == 1:
                candidate = path[0]
            elif host in (
                "www.youtube.com",
                "youtube.com",
                "m.youtube.com",
                "music.youtube.com",
            ):
                if path == ["watch"]:
                    candidate = parse_qs(parts.query).get("v", [""])[0]
                elif len(path) == 2 and path[0] in ("shorts", "embed", "live"):
                    candidate = path[1]
                else:
                    candidate = ""
            else:
                candidate = ""
            if re.fullmatch(r"[a-zA-Z0-9_-]{11}", candidate):
                return candidate
    except ValueError:
        pass
    raise HTTPException(422, "Enter a YouTube video or Shorts link.")


def formats(info):
    rows = []
    for f in reversed(info.get("formats", [])):
        fid = f.get("format_id", "")
        if f.get("has_drm") or not re.fullmatch(r"[A-Za-z0-9_-]+", fid):
            continue
        video = f.get("vcodec") != "none" and bool(
            f.get("vcodec") or f.get("height") or f.get("ext") in ("mp4", "webm", "mov")
        )
        audio = f.get("acodec") != "none" and bool(
            f.get("acodec")
            or video
            or f.get("ext") in ("mp3", "m4a", "ogg", "wav", "flac", "opus")
        )
        if not (video or audio):
            continue
        rows.append(
            dict(
                id=fid,
                video=video,
                audio=audio,
                ext=f["ext"],
                height=f.get("height"),
                width=f.get("width"),
                fps=f.get("fps"),
                codec=f.get("vcodec") if video else f.get("acodec"),
                range=f.get("dynamic_range"),
                language=f.get("language"),
                bitrate=f.get("abr") or f.get("tbr"),
                size=f.get("filesize") or f.get("filesize_approx"),
            )
        )
    return rows


class Link(BaseModel):
    url: str = Field(max_length=2048)
    photo: bool = False


class Choice(BaseModel):
    scan: str
    primary: str
    audio: str = ""
    extract_audio: bool = False


SITES = {
    "instagram.com": r"/(?:[\w.-]+/)?(?:reels?|p|tv)/[\w-]+/?",
    "tiktok.com": r"/(?:@[^/]+/video/\d+|t/[\w-]+|[\w-]+)/?",
    "x.com": r"/[\w-]+/status/\d+.*",
    "twitter.com": r"/[\w-]+/status/\d+.*",
    "facebook.com": r"/(?:reel/|watch|[^/]+/videos/|share/v/|share/r/).*",
    "fb.watch": r"/[\w-]+/?",
    "vimeo.com": r"/(?:video/)?\d+(?:/[\w-]+)?/?",
    "dailymotion.com": r"/video/[\w-]+/?",
    "dai.ly": r"/[\w-]+/?",
    "soundcloud.com": r"/[\w.-]+/[\w.-]+/?",
    "bilibili.com": r"/video/[\w-]+/?",
    "nicovideo.jp": r"/watch/[\w-]+/?",
    "twitch.tv": r"/(?:videos/\d+|[\w-]+/clip/[\w-]+|[\w-]+)/?",
    "reddit.com": r"/r/[\w-]+/comments/[\w-]+/.*",
    "pinterest.com": r"/pin/[\w-]+/?",
    "ted.com": r"/talks/[\w-]+/?",
    "rumble.com": r"/v[\w.-]+/?",
    "streamable.com": r"/[\w-]+/?",
    "bandcamp.com": r"/track/[\w-]+/?",
    "mixcloud.com": r"/[\w-]+/[\w-]+/?",
    "imgur.com": r"/[\w-]+/?",
    "bsky.app": r"/profile/[\w.:%-]+/post/\w+/?",
    "snapchat.com": r"/spotlight/\w+/?",
    "likee.video": r"/(?:@?[\w.-]+/video/|v/)\w+/?",
    "tumblr.com": r"/(?:post|video|[\w-]+)/\d+(?:/[\w-]+)?/?",
    "9gag.com": r"/gag/[\w-]+/?",
    "coub.com": r"/(?:view|embed)/[a-z0-9]+/?",
    "flickr.com": r"/photos/[\w@-]+/\d+(?:/in/[\w-]+)?/?",
    "audiomack.com": r"/(?:[\w-]+/song/|song/[\w-]+/)[\w-]+/?",
    "newgrounds.com": r"/(?:audio/listen|portal/view)/\d+/?",
    "archive.org": r"/(?:details|embed)/[\w.-]+/?",
    "loom.com": r"/(?:share|embed)/[a-f0-9]{32}/?",
    "wistia.com": r"/(?:embed/)?(?:iframe|medias)/[a-z0-9]{10}/?",
    "medal.tv": r"/games/[\w-]+/clips/[\w-]+/?",
    "kick.com": r"/[\w-]+/(?:clips/clip_[\w-]+|videos/[\da-f-]{36})/?",
    "odysee.com": r"/(?:@[\w.-]+(?::[a-f0-9]+)?/)?[\w.%~-]+:[a-f0-9]+/?",
    "bitchute.com": r"/(?:video|embed)/[\w-]+/?",
    "espncricinfo.com": r"/(?:cricket-)?videos?/[\w-]+-\d+/?",
    "vk.com": r"/(?:video|clip)-?\d+_\d+/?",
    "ok.ru": r"/video/\d+/?",
    "kickstarter.com": r"/projects/[\w-]+/[\w-]+(?:/description)?/?",
}
SEARCH = {
    "YouTube": "ytsearch",
    "SoundCloud": "scsearch",
    "Bilibili": "bilisearch",
    "Niconico": "nicosearch",
}
YT = "https://www.youtube.com/watch?v="


def media_url(link):
    try:
        return YT + video_id(link)
    except HTTPException:
        pass
    try:
        parts = urlsplit(link.strip())
        host = parts.hostname or ""
        if (
            parts.scheme in ("https", "http")
            and parts.netloc.lower() == host
            and re.fullmatch(r"[a-z0-9.-]+", host)
            and "\\" not in link
        ):
            for domain, pattern in SITES.items():
                if (host == domain or host.endswith("." + domain)) and re.fullmatch(
                    pattern, parts.path
                ):
                    return parts._replace(scheme="https", fragment="").geturl()
    except ValueError:
        pass
    raise HTTPException(
        422,
        "Paste a supported video, track or direct media link. For a page image, choose Photo.",
    )


def preview(info):
    images = [info.get("thumbnail")]
    images.extend(
        t.get("url")
        for t in reversed(info.get("thumbnails") or [])
        if isinstance(t, dict)
    )
    for image in images:
        if isinstance(image, str) and image.startswith("https://"):
            return image
    return None


def search_media(site, query, limit=8):
    config = dict(
        options,
        extract_flat=True,
        playlistend=limit,
        ignoreerrors=True,
        socket_timeout=7,
        retries=1,
        extractor_retries=1,
    )
    youtube = site in ("YouTube", "YouTube Music")
    address = (
        "https://music.youtube.com/search?q=" + quote(query, safe="")
        if site == "YouTube Music"
        else f"{SEARCH[site]}{limit}:{query}"
    )
    with youtube_client(
        config, False
    ) as client:  # Shared search results must be public.
        info = client.extract_info(address, download=False)
        results = []
        for entry in (info or {}).get("entries") or []:
            if not entry or entry.get("is_live"):
                continue
            link = entry.get("webpage_url") or entry.get("url") or ""
            if youtube and entry.get("id"):
                link = YT + entry["id"]
            if site == "SoundCloud" and entry.get("permalink_url"):
                link = entry["permalink_url"]
            try:
                link = media_url(link)
            except HTTPException:
                continue
            results.append(
                dict(
                    url=link,
                    thumbnail=preview(entry),
                    duration=entry.get("duration"),
                    title=entry.get("title") or link,
                    creator=entry.get("uploader") or entry.get("channel") or "",
                )
            )
        return results


@app.get("/search")
async def search(site: str, q: str):
    if site not in SEARCH or not 1 <= len(q.strip()) <= 150:
        raise HTTPException(422, "Choose a search site and enter up to 150 characters.")
    if worker.locked():
        raise HTTPException(409, "Wait for the current operation to finish.")
    async with worker:
        try:
            return await asyncio.to_thread(search_media, site, q.strip())
        except DownloadError:
            raise HTTPException(422, "Search unavailable. Try a direct link.") from None


def resolve_link(link):
    parts = urlsplit(link)
    if parts.scheme in ("http", "https") and parts.netloc.lower() in stories.HOSTS:
        if story := stories.canonical(parts):
            return story
        if parts.path.startswith("/stories/"):
            raise HTTPException(422, stories.GUIDE)
    if (
        parts.scheme not in ("http", "https")
        or parts.netloc.lower() not in stories.HOSTS
        or not parts.path.startswith("/share/")
    ):
        return media_url(link)
    host = "www.instagram.com"
    for _ in range(4):
        if not re.fullmatch(r"/share/(?:[A-Za-z0-9_-]+/)?[A-Za-z0-9_-]+/?", parts.path):
            break
        connection = http.client.HTTPSConnection(host, timeout=8)
        try:
            connection.request(
                "GET",
                parts.path + ("?" + parts.query if parts.query else ""),
                headers=stories.share_headers(workspace() / "instagram-cookies.txt"),
            )
            response = connection.getresponse()
            target = response.getheader("Location")
            if not target and response.status == 200:
                page = html.unescape(response.read(512000).decode("utf8", "ignore"))
                match = re.search(
                    r'<(?:link|meta)\b[^>]*(?:canonical|og:url)["\'][^>]*(?:href|content)=["\']([^"\']+)',
                    page,
                    re.IGNORECASE,
                )
                target = match.group(1) if match else None
            if not target:
                break
            parts = urlsplit(urljoin("https://" + host + parts.path, target))
            if parts.netloc not in (
                "instagram.com",
                "www.instagram.com",
                "m.instagram.com",
            ):
                break
            if parts.path.rstrip("/") == "/accounts/login":
                next_url = parse_qs(parts.query).get("next", [""])[0]
                parts = urlsplit(urljoin("https://" + host + "/", next_url))
                if parts.netloc not in stories.HOSTS:
                    break
            if story := stories.canonical(parts):
                return story
            if re.fullmatch(SITES["instagram.com"], parts.path):
                return "https://" + host + parts.path
        except (OSError, ValueError, http.client.HTTPException):
            break
        finally:
            connection.close()
    raise HTTPException(
        422,
        "Instagram could not open this share link. Open it in your browser and copy the full /stories/username/number/, /reel/ or /p/ address.",
    )


def inspect_video(url):
    with youtube_client(dict(options, playlistend=1), url.startswith(YT)) as client:
        return client.extract_info(url, download=False)


def listed_host(host):
    return any(
        host == domain or host.endswith("." + domain)
        for domain in (*SITES, "youtube.com", "youtu.be")
    )


@app.post("/inspect")
async def inspect(link: Link):
    try:
        url = link.url.strip()
        host = urlsplit(url).hostname or ""
    except ValueError:
        raise HTTPException(422, "Invalid link.") from None
    matched = None
    recording = None
    try:
        if not link.photo and (song := music.song_id(url)):
            hint = None
            if url.startswith(music.SONG) and not music.songs.read(song):
                hint = next(
                    (
                        track["title"]
                        for songs in music.library(workspace()).values()
                        for track in songs
                        if track["url"] == url
                    ),
                    None,
                )
            recording = await asyncio.to_thread(music.resolve_song, song, hint)
            if "match" in recording:
                matched = await music.find_version(
                    recording["match"], music_search, search_media
                )
                url = media_url(matched["url"])
                host = urlsplit(url).hostname
                recording = None
        elif not link.photo and catalog.supported(url):
            recording = await asyncio.to_thread(catalog.inspect_track, url)
    except media.MediaError as exc:
        raise HTTPException(422, str(exc)) from None
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(
            422, "This recording could not be verified. Try another source."
        ) from None
    if worker.locked():
        raise HTTPException(
            409, "Another request is running. Try again when it finishes."
        )
    async with worker:
        try:
            direct = (
                bool(recording)
                or link.photo
                or media.direct_link(url)
                or not listed_host(host)
            )
            if host in stories.HOSTS and urlsplit(url).path.startswith(
                ("/stories/", "/share/")
            ):
                url = await asyncio.to_thread(resolve_link, url)
            if host in stories.HOSTS and stories.canonical(urlsplit(url)):
                info = await asyncio.to_thread(
                    stories.inspect,
                    url,
                    workspace() / "instagram-cookies.txt",
                    link.photo,
                )
                url = info["url"]
                direct = True
            elif recording:
                info = recording
                url = info["url"]
            elif direct:
                info = await asyncio.to_thread(media.inspect_file, url, link.photo)
                url = info["url"]
            else:
                url = await asyncio.to_thread(resolve_link, url)
                info = await asyncio.to_thread(inspect_video, url)
        except media.MediaError as exc:
            raise HTTPException(422, str(exc)) from None
        except (OSError, ValueError, http.client.HTTPException):
            raise HTTPException(
                422,
                "Could not read that public link. Check its address and availability.",
            ) from None
        except DownloadError as exc:
            raise HTTPException(
                422,
                download_error(exc)
                if url.startswith(YT)
                else "This site could not provide the media. Try a public single-video link.",
            ) from None
        if not info or "entries" in info:
            raise HTTPException(
                422, "Use a single video or track. Collections are unsupported."
            )
        rows = info["rows"] if direct else formats(info)
        if info.get("is_live") or not rows:
            raise HTTPException(422, "No supported on-demand formats found.")
        token = secrets.token_hex(16)
        title = info.get("title") or info["id"]
        scans[token] = dict(
            owner=visitor.get(),
            url=url,
            title=title,
            rows={r["id"]: r for r in rows},
            mime=info["mime"] if direct else None,
            variants=info.get("variants") if direct else None,
            matched_source=matched["source"] if matched else None,
            expires=time.monotonic() + 1800,
            inspected=time.monotonic(),
            info=None if direct else info,
        )
        while len(scans) > 64:
            scans.pop(next(iter(scans)))
        return dict(
            scan=token,
            matched_source=matched["source"] if matched else None,
            matched_url=url if matched else None,
            title=title,
            channel=info.get("channel") or info.get("uploader"),
            formats=rows,
            thumbnail=preview(info),
            duration=info.get("duration"),
        )


def check_space(size=0):
    if shutil.disk_usage(root).free < 2 * size + 1024**3:
        raise ValueError("Insufficient disk space on the server.")


def download(job, url, selector, expected):
    def progress(data):
        if job["cancel"]:
            raise ValueError("Cancelled")
        check_space()
        total = data.get("total_bytes") or data.get("total_bytes_estimate")
        done = data.get("downloaded_bytes", 0)
        job.update(
            state="Downloading",
            percent=min(100, round(100 * done / total)) if total else None,
            track=data["info_dict"].get("format_id"),
            transferred=done,
        )

    def post(data):
        job.update(state="Processing", percent=None)

    directory = job["directory"]
    if job.get("variants"):
        output = music.save_song(job["variants"], directory, progress)
    elif job.get("mime") == "audio/catalog":
        output = catalog.save(url, directory, progress)
    elif job.get("mime"):
        output = media.save(url, directory, job["mime"], progress)
        if job["mime"].startswith("image/"):
            return output
    else:
        output = download_streams(
            directory, url, selector, progress, post, job.get("info")
        )
    if job.get("extract_audio"):
        post({})
        audio = directory / "converted.m4a"
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                *SAFE_INPUT,
                "-i",
                str(output),
                "-map",
                "0:a:0",
                "-vn",
                "-c:a",
                "aac",
                "-b:a",
                "192k",
                str(audio),
            ],
            check=True,
            timeout=1800,
        )
        output.unlink()
        output = audio.rename(directory / "media.m4a")
    streams = check_tracks(output, expected)
    if expected == {"audio"}:
        job["quality"] = catalog.quality(
            next(t for t in streams if t["codec_type"] == "audio")
        )
    return output


SAFE_INPUT = [
    "-protocol_whitelist",
    "file",
    "-format_whitelist",
    "mov,matroska,webm,mp3,aac,ogg,flac,wav,mpegts,avi,asf,flv,mpeg",
]


def download_streams(directory, url, selector, progress, post, info=None):
    config = dict(
        options,
        format=selector,
        merge_output_format="mkv",
        outtmpl=str(directory / "media.%(ext)s"),
        progress_hooks=[progress],
        postprocessor_hooks=[post],
    )
    with youtube_client(config, url.startswith(YT)) as client:
        if info:
            # Extractor metadata was produced by this server. Re-select tracks using
            # the new format selector and a copy because yt-dlp mutates the dictionary.
            cached = copy.deepcopy(info)
            for key in (
                "requested_downloads",
                "requested_formats",
                "requested_subtitles",
            ):
                cached.pop(key, None)
            try:
                client.process_ie_result(cached, download=True)
            except DownloadError:
                # A media URL can expire before the scan. Refresh once on failure.
                for stale in directory.glob("media*"):
                    if stale.is_file():
                        stale.unlink()
                client.extract_info(url, download=True)
        else:
            client.extract_info(url, download=True)
    files = list(directory.glob("media.*"))
    if len(files) != 1 or files[0].suffix == ".part":
        raise ValueError("Incomplete output. Try a different format.")
    return files[0]


def check_tracks(output, expected):
    probe = subprocess.check_output(
        [
            "ffprobe",
            *SAFE_INPUT,
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,codec_name,bit_rate,sample_rate:stream_disposition=attached_pic",
            "-of",
            "json",
            str(output),
        ],
        timeout=90,
    )
    streams = [
        s
        for s in json.loads(probe)["streams"]
        if not s.get("disposition", {}).get("attached_pic")
    ]
    kinds = {s.get("codec_type") for s in streams}
    if not expected.issubset(kinds) or (expected == {"audio"} and "video" in kinds):
        raise ValueError("The file is missing a requested track.")
    return streams


async def run(job, url, selector, expected):
    try:
        async with worker:
            output = await asyncio.to_thread(download, job, url, selector, expected)
            if job["cancel"]:
                raise ValueError("Cancelled")
            job.update(
                state="Ready",
                file=output,
                ext=output.suffix[1:],
                size=output.stat().st_size,
                percent=100,
            )
    except Exception as exc:
        shutil.rmtree(job["directory"], ignore_errors=True)
        message = (
            str(exc)
            if type(exc) in (ValueError, media.MediaError)
            else (
                download_error(exc)
                if url.startswith(YT)
                else "Source download failed. Refresh formats."
            )
            if isinstance(exc, DownloadError)
            else "Download failed. Check server access and disk space, then refresh formats."
        )
        job.update(state="Failed", error="Cancelled" if job["cancel"] else message)
    finally:
        job.pop("info", None)
        job.pop("variants", None)
        job["expires"] = time.monotonic() + 3600


@app.post("/jobs")
async def start(choice: Choice):
    scan = scans.get(choice.scan)
    if not scan or not own(scan):
        raise HTTPException(410, "Refresh formats to continue.")
    first = scan["rows"].get(choice.primary)
    second = scan["rows"].get(choice.audio)
    if (
        not first
        or (choice.extract_audio and not (first["video"] and first["audio"]))
        or (
            choice.audio
            and (
                not first["video"]
                or first["audio"]
                or not second
                or second["video"]
                or not second["audio"]
            )
        )
    ):
        raise HTTPException(422, "Invalid track selection.")
    if worker.locked() or any("expires" not in j for j in jobs.values()):
        raise HTTPException(409, "A job is already running.")
    try:
        check_space((first["size"] or 0) + ((second or {}).get("size") or 0))
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    selector = first["id"] + ("+" + second["id"] if second else "")
    expected = {k for k in ("video", "audio") if first[k] or (second and second[k])}
    if choice.extract_audio:
        expected = {"audio"}
    elif scan.get("mime") and first["video"]:
        expected = {"video"}  # A direct video file can be silent.
    key = secrets.token_hex(16)
    job = jobs[key] = dict(
        owner=visitor.get(),
        state="Starting",
        title=scan["title"],
        mime=scan.get("mime"),
        variants=scan.get("variants"),
        matched_source=scan.get("matched_source"),
        audio_only=expected == {"audio"},
        extract_audio=choice.extract_audio,
        info=scan.get("info")
        if time.monotonic() - scan.get("inspected", 0) < 600
        else None,
        cancel=False,
        readers=0,
        directory=Path(tempfile.mkdtemp(prefix="airtube-job-", dir=root)),
    )
    job["task"] = asyncio.create_task(run(job, scan["url"], selector, expected))
    return {"id": key}


@app.post("/music/play")
async def play_music(link: Link):
    url = track_url(link.url)
    for key, job in reversed(jobs.items()):
        if (
            own(job)
            and job.get("music_url") == url
            and job["state"] != "Failed"
            and job.get("expires", float("inf")) > time.monotonic()
        ):
            return {"id": key}
    scan = await inspect(Link(url=url))
    try:
        selected = choose_track(scan, "/audio")
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    result = await start(Choice(**selected))
    jobs[result["id"]]["music_url"] = url
    return result


def lookup(key):
    if key not in jobs or not own(jobs[key]):
        raise HTTPException(404, "Job expired or server restarted.")
    return jobs[key]


@app.get("/jobs/{key}")
async def status(key: str):
    job = lookup(key)
    return {
        k: job[k]
        for k in (
            "state",
            "title",
            "percent",
            "track",
            "transferred",
            "size",
            "error",
            "ext",
            "quality",
            "matched_source",
        )
        if k in job
    }


@app.get("/recent")
async def recent():
    now = time.monotonic()
    return [
        dict(
            id=key,
            title=job["title"],
            size=job["size"],
            ext=job["ext"],
            expires_in=int(job["expires"] - now),
        )
        for key, job in reversed(jobs.items())
        if own(job) and job["state"] == "Ready" and job.get("expires", 0) > now
    ][:12]


@app.delete("/jobs/{key}")
async def cancel(key: str):
    job = lookup(key)
    job["cancel"] = True
    return {"ok": True}


@app.api_route("/jobs/{key}/file", methods=["GET", "HEAD"])
async def file(key: str, request: Request):
    # A random download URL can be opened from Telegram or another device.
    job = jobs.get(key)
    if not job:
        raise HTTPException(404, "File expired or unavailable.")
    if job["state"] != "Ready":
        raise HTTPException(409, "File unavailable")
    # Permit a later Range retry for a large file. A server restart still clears jobs.
    job["expires"] = time.monotonic() + 24 * 3600
    name = (
        sanitize_filename(job["title"]).encode()[:180].decode(errors="ignore")
        or "Airtube"
    )
    inline = job.get("audio_only") and request.query_params.get("play") == "1"
    if (
        not inline
        and os.environ.get("AIRTUBE_ACCEL") == "1"
        and request.headers.get("x-airtube-accel") == "1"
    ):
        relative = job["file"].resolve().relative_to(root.resolve())
        if not re.fullmatch(
            r"airtube-job-[A-Za-z0-9_-]+/media\.[A-Za-z0-9]+", relative.as_posix()
        ):
            raise HTTPException(409, "Invalid download path")
        return Response(
            headers={
                "X-Accel-Redirect": "/" + relative.as_posix(),
                "Content-Disposition": "attachment; filename*=UTF-8''"
                + quote(name + job["file"].suffix),
                "Cache-Control": "private, no-store",
            }
        )
    job["readers"] += 1

    async def release():
        job["readers"] -= 1

    return FileResponse(
        job["file"],
        filename=name + job["file"].suffix,
        content_disposition_type="inline" if inline else "attachment",
        media_type=(
            {
                "m4a": "audio/mp4",
                "mp3": "audio/mpeg",
                "flac": "audio/flac",
                "wav": "audio/wav",
                "webm": "audio/webm",
                "ogg": "audio/ogg",
                "opus": "audio/ogg",
            }.get(job.get("ext"))
            if inline
            else None
        ),
        background=BackgroundTask(release),
    )
