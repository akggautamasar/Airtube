"""Private Telegram frontend. All media work goes through the authenticated Airtube API."""

import html
import json
import os
import re
import secrets
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

import bot_choices as bc
import telegram_media as tm
from music import Preferences, canonical_page
from music_bot import MusicBot, Navigation, button
from telegram_media import UPLOAD_LIMIT

HELP = """Send one public link to save a video, Reel, active Instagram Story (photo or video), audio track or direct image.
 /file link — original file as a document
 /720 link — prefer up to 720p
 /best link — highest available quality, including 4K or 8K
 /audio link — save just the audio
 /photo link — direct photo or public page preview
 /settings — choose audio mode, thumbnails and sources
 /playlists — open a playlist
 /newlist NAME — create a playlist
 /liked — songs you saved here and on the web
 /search words — or just type a title and tap a result
 /status — check progress
 /cancel — stop the current job
 /recent — open a prepared file on the website

Paste a link to choose video quality or Audio only before downloading. Buttons marked Fast usually avoid video conversion. Use Download original for the full file. Large files may open in your browser. Only save media you have permission to download."""


class UserError(Exception):
    pass


def choose(scan, command):
    try:
        return bc.choose(scan, command)
    except ValueError as exc:
        raise UserError(str(exc)) from None


def private_sender(message):
    chat = message.get("chat", {})
    sender = message.get("from", {})
    if (
        chat.get("type") == "private"
        and not sender.get("is_bot")
        and sender.get("id") == chat.get("id")
    ):
        return sender.get("id")


MENU = [
    ("start", "Open the main menu"),
    ("settings", "Audio mode, thumbnails and sources"),
    ("liked", "Your liked songs"),
    ("playlists", "Open your playlists"),
    ("newlist", "Create a playlist"),
    ("sources", "Choose a search source"),
    ("help", "How to download media"),
    ("search", "Find music and videos"),
    ("audio", "Save just the audio"),
    ("photo", "Save a photo or a page preview"),
    ("video", "Get a playable video"),
    ("720", "Prefer video up to 720p"),
    ("best", "Get the highest resolution"),
    ("file", "Send the original file as a document"),
    ("recent", "Show recent files"),
    ("status", "Check progress"),
    ("cancel", "Stop preparing the current file"),
]


def source_label(url):
    parsed = urlsplit(url)
    host = (parsed.hostname or "").removeprefix("www.")
    for domain, name in (
        ("youtube.com", "YouTube"),
        ("youtu.be", "YouTube"),
        ("instagram.com", "Instagram"),
        ("tiktok.com", "TikTok"),
        ("facebook.com", "Facebook"),
        ("fb.watch", "Facebook"),
        ("x.com", "X"),
        ("twitter.com", "X"),
        ("soundcloud.com", "SoundCloud"),
        ("jiosaavn-ap-it.vercel.app", "JioSaavn"),
        ("jiosaavn.com", "JioSaavn"),
        ("aac.saavncdn.com", "JioSaavn"),
        ("api.audius.co", "Audius"),
        ("archive.org", "InternetArchive"),
        ("commons.wikimedia.org", "WikimediaCommons"),
    ):
        if host == domain or host.endswith("." + domain):
            return "#" + name
    return host[:56] or "Airtube"


def caption(scan, url, label):
    title = html.escape(scan["title"][:200])
    creator = (scan.get("channel") or "")[:64]
    # Keep signed media URLs, query strings and server credentials out of captions.
    url = scan.get("matched_url") or url
    source = html.escape(source_label(url))
    page = urlsplit(url)
    if source == "#YouTube":
        key = (
            parse_qs(page.query).get("v", [""])[0]
            or page.path.strip("/").split("/")[-1]
        )
        if re.fullmatch(r"[\w-]{11}", key):
            title = f'<a href="https://www.youtube.com/watch?v={key}">{title}</a>'
    elif source == "#Instagram" and re.fullmatch(
        r"/(?:reels?|p|tv)/[\w-]+/?", page.path
    ):
        title = f'<a href="https://www.instagram.com{page.path}">{title}</a>'
    if scan.get("matched_source"):
        source = html.escape(scan["matched_source"]) + " match · JioSaavn listing"
    if creator:
        source += " · " + html.escape(creator)
    return f"<b>{title}</b>\n{source}\n\n{html.escape(label)}"


def upload_label(upload):
    if upload.kind == "video":
        parts = ["🎬 " + str(min(upload.width, upload.height)) + "p"]
    elif upload.kind == "audio":
        parts = ["🎵 Audio"]
    elif upload.kind == "photo":
        parts = ["📷 Photo"]
    else:
        parts = ["📎 Original file"]
    parts.append(upload.ext.upper())
    if upload.quality:
        parts.append(upload.quality)
    if upload.duration:
        mins, sec = divmod(upload.duration, 60)
        hours, mins = divmod(mins, 60)
        parts.append(f"{hours}:{mins:02}:{sec:02}" if hours else f"{mins}:{sec:02}")
    size = upload.path.stat().st_size
    parts.append(
        f"{size / 1e6:.1f} MB" if size >= 100000 else f"{max(1, round(size / 1000))} KB"
    )
    return " · ".join(parts)


class Card:
    """One status message per request. Edits are optional, delivery is independent."""

    def __init__(self, bot, url, origin=None):
        self.alternatives = []
        self.origin = origin
        self.track = None
        self.next_track = None
        self.is_audio = False
        self.lossless = None
        if origin and origin[0] in bot.pages:
            key, index = origin
            tracks = bot.pages[key][1]
            self.track = tracks[index]
            if index + 1 < len(tracks):
                self.next_track = f"next:{key}:{index + 1}"
        self.bot = bot
        self.url = url
        self.token = secrets.token_hex(8)
        self.scan = None
        self.photo = False
        self.status = "🔎 Checking your link…"
        self.last_update = 0
        self.last_sent = None
        self.id = None
        self.sending = False
        self.can_audio = False
        self.can_smaller = False
        self.options = []
        self.created = time.monotonic()
        self.waiting = False
        self.offered = False
        self.choice = None
        self.cache_key = None

    def buttons(self, path=None):
        if self.waiting:
            rows = [
                [{"text": item.label, "callback_data": f"pick:{self.token}:{i}"}]
                for i, item in enumerate(self.options)
            ]
            rows.append([{"text": "Dismiss", "callback_data": "dismiss:" + self.token}])
            return {"inline_keyboard": rows}
        if path is None:
            return {
                "inline_keyboard": []
                if self.sending
                else [[{"text": "Cancel", "callback_data": "stop:" + self.token}]]
            }
        buttons = [{"text": "Download original", "url": self.bot.public_url + path}]
        if self.can_audio:
            buttons.append(
                {"text": "Audio only", "callback_data": "audio:" + self.token}
            )
        if self.can_smaller:
            buttons.append({"text": "720p", "callback_data": "720:" + self.token})
        rows = [buttons]
        if self.is_audio:
            if self.lossless:
                buttons[0]["text"] = "Original " + self.lossless
            if any(row["video"] for row in self.scan["formats"]):
                buttons.append(button("Download video", "video:" + self.token))
            else:
                buttons.append(button("Find video", "find:" + self.token))
            if self.track:
                controls = [button("♡ Like", "like:" + self.token)]
                if self.next_track:
                    controls.append(button("Next track ›", self.next_track))
                controls.append(button("+ Playlist", "save:" + self.token))
                rows.append(controls)
            if self.scan.get("matched_source") and (page := canonical_page(self.url)):
                rows.append([{"text": "Open on JioSaavn", "url": page}])
        return {"inline_keyboard": rows}

    def begin(self):
        reply = self.bot.optional(
            "sendMessage",
            json={
                "chat_id": self.bot.owner,
                "text": self.status,
                "reply_markup": self.buttons(),
            },
        )
        if isinstance(reply, dict):
            self.id = reply.get("message_id")

    def selection(self, scan):
        self.scan = scan
        self.created = scan.get("_cached_at", self.created)
        self.options = bc.menu(scan)
        if not self.options:
            raise UserError("No usable media here.")
        self.waiting = True
        self.offered = True
        self.status = "Choose video quality or Audio only. Fast avoids video conversion. Large files may need the website. Sizes are source estimates."
        if not self.update(self.status, force=True, preview=True):
            reply = self.bot.call(
                "sendMessage",
                json={
                    "chat_id": self.bot.owner,
                    "text": caption(scan, self.url, self.status),
                    "parse_mode": "HTML",
                    "reply_markup": self.buttons(),
                    "link_preview_options": {"is_disabled": True},
                },
            )
            self.id = reply["message_id"]

    def attach(self, scan, choice):
        self.waiting = False
        self.scan = scan
        self.choice = choice
        rows = scan["formats"]
        selected = next(row for row in rows if row["id"] == choice["primary"])
        video = selected["video"] and not choice.get("extract_audio")
        self.is_audio = not video and selected["audio"]
        self.can_audio = video and any(row["audio"] for row in rows)
        self.can_smaller = (
            video
            and min(selected.get("height") or 0, selected.get("width") or 0) > 720
            and any(
                row["video"]
                and 0 < min(row.get("height") or 0, row.get("width") or 0) <= 720
                for row in rows
            )
        )
        status = "📥 Downloading to Airtube…"
        cover = (
            tm.preview(scan.get("thumbnail"))
            if self.id
            and self.bot.settings.thumbnails
            and not (self.origin and self.is_audio)
            and not self.offered
            and not self.photo
            and not selected.get("photo")
            else None
        )
        if cover:
            picture = {
                "type": "photo",
                "media": "attach://cover",
                "parse_mode": "HTML",
                "caption": caption(scan, self.url, status),
            }
            result = self.bot.optional(
                "editMessageMedia",
                data={
                    "chat_id": str(self.bot.owner),
                    "message_id": str(self.id),
                    "media": json.dumps(picture),
                    "reply_markup": json.dumps(self.buttons()),
                },
                files={"cover": cover},
            )
            if result:
                self.photo = True
                self.status = status
                self.last_update = time.monotonic()
                return
        self.update(status, force=True)

    def update(self, status, *, force=False, end=False, path=None, preview=False):
        self.status = status
        if not self.id or (not force and time.monotonic() - self.last_update < 4):
            return
        self.last_update = time.monotonic()
        self.last_sent = status
        body = {
            "chat_id": self.bot.owner,
            "message_id": self.id,
            "parse_mode": "HTML",
            "reply_markup": self.buttons(path)
            if path or not end
            else {"inline_keyboard": self.alternatives},
        }
        content = (
            caption(self.scan, self.url, status) if self.scan else html.escape(status)
        )
        if self.photo:
            body["caption"] = content
            return self.bot.optional("editMessageCaption", json=body)
        else:
            body.update(
                text=content,
                link_preview_options={
                    "is_disabled": not (preview and self.bot.settings.thumbnails)
                },
            )
            return self.bot.optional("editMessageText", json=body)

    def progress(self, job):
        if job["state"] == "Processing":
            text = "⚙️ Combining and checking tracks…"
        elif job["state"] == "Downloading":
            text = "📥 Downloading"
            if job.get("track") == self.choice.get("audio") and self.choice.get(
                "audio"
            ):
                text += " audio"
            if job.get("percent") is not None:
                text += f" · {job['percent']}%"
            if job.get("transferred"):
                text += f" · {job['transferred'] / 1e6:.1f} MB"
        else:
            return
        if text != self.last_sent:
            self.update(text)

    def failed(self, message):
        if self.track:
            key, index = self.origin
            sources = ("YouTube", "SoundCloud", "YouTube Music")
            self.alternatives = [
                [
                    button("Try " + source, f"alt:{key}:{index}:{i}")
                    for i, source in enumerate(sources)
                    if source != self.track.get("source")
                ][:2]
            ]
        if page := canonical_page(self.url):
            self.alternatives.append([{"text": "Open on JioSaavn", "url": page}])
        self.finish(message)

    def finish(self, message, path=None):
        if not self.update(message, force=True, end=True, path=path):
            self.bot.say(message + ("\n" + self.bot.public_url + path if path else ""))

    def clear(self):
        if self.id:
            if not self.bot.optional(
                "deleteMessage", json={"chat_id": self.bot.owner, "message_id": self.id}
            ):
                self.finish("✓ Sent to Telegram")


class Bot(MusicBot):
    def __init__(self, telegram, api, owner, public_url):
        self.telegram, self.api = telegram, api
        self.owner, self.public_url = owner, public_url.rstrip("/")
        self.job = None
        self.actions = {}
        self.menus = {}
        self.uploads = {}
        self.card = None
        self.init_music()
        self.results = []
        self.result_time = 0
        self.cancelled = False

    def call(self, method, **kwargs):
        response = self.telegram.post(method, **kwargs)
        response.raise_for_status()
        payload = response.json()
        if not payload.get("ok"):
            raise UserError("Telegram could not complete that request.")
        return payload["result"]

    def say(self, text):
        self.call(
            "sendMessage",
            json={
                "chat_id": self.owner,
                "text": text[:4000],
                "link_preview_options": {"is_disabled": True},
            },
        )

    def request(self, path, method="GET", **kwargs):
        response = self.api.request(method, path, **kwargs)
        if response.status_code in (404, 409, 410, 422):
            detail = response.json().get("detail")
            raise UserError(
                detail if isinstance(detail, str) else "Check the link and try again."
            )
        response.raise_for_status()
        return response.json()

    def optional(self, method, **kwargs):
        try:
            return self.call(method, timeout=8, **kwargs)
        except (httpx.HTTPError, UserError, ValueError):
            return None

    def send_upload(self, upload, card, path):
        name = (
            re.sub(r"[^\w .()-]", "_", card.scan["title"])[:60].strip(". ") or "Airtube"
        )
        field = upload.kind
        method = {
            "video": "sendVideo",
            "audio": "sendAudio",
            "photo": "sendPhoto",
            "document": "sendDocument",
        }[field]
        data = {
            "chat_id": str(self.owner),
            "parse_mode": "HTML",
            "caption": caption(card.scan, card.url, upload_label(upload)),
            "reply_markup": json.dumps(card.buttons(path)),
        }
        if upload.duration:
            data["duration"] = str(upload.duration)
        if field == "video":
            data.update(
                width=str(upload.width),
                height=str(upload.height),
                supports_streaming="true",
            )
        if field == "audio":
            data.update(title=card.scan["title"][:128])
            if card.scan.get("channel"):
                data["performer"] = card.scan["channel"][:100]
        thumb = tm.thumbnail(upload) if self.settings.thumbnails else None
        if self.cancelled:
            raise tm.Cancelled
        card.sending = True
        card.update("📤 Sending to Telegram…", force=True)
        with upload.path.open("rb") as stream:
            files = {field: (name + "." + upload.ext, stream, upload.mime)}
            if thumb:
                files["thumbnail"] = thumb
            result = self.call(method, data=data, files=files, timeout=240)
            media = result.get(field) if isinstance(result, dict) else None
            if isinstance(media, list):
                media = media[-1] if media else None
            if card.cache_key and isinstance(media, dict) and media.get("file_id"):
                self.uploads[card.cache_key] = {
                    "field": field,
                    "method": method,
                    "id": media["file_id"],
                    "caption": data["caption"],
                    "path": path,
                    "lossless": card.lossless,
                    "created": time.monotonic(),
                }
                while len(self.uploads) > 24:
                    self.uploads.pop(next(iter(self.uploads)))

    def deliver(self, path, job, card, command):
        """Leave the server copy intact. Serve it via a protected link on any size failure."""
        size = job["size"]
        ext = job["ext"].lower()
        original = command == "/file"
        if card.is_audio and ext in ("flac", "wav"):
            card.lossless = ext.upper()
        link_only = (
            f"📥 {size / 1e6:.1f} MB · Open the original in your browser and sign in."
        )
        if size > tm.INPUT_LIMIT or (
            size > UPLOAD_LIMIT
            and (
                original or command == "/best" or (card.scan.get("duration") or 0) > 720
            )
        ):
            return card.finish(link_only, path)
        with tempfile.TemporaryDirectory(prefix="air-play-") as tmp:
            source = Path(tmp) / "source"
            try:
                with (
                    source.open("wb") as stream,
                    self.api.stream("GET", path) as response,
                ):
                    response.raise_for_status()
                    for block in response.iter_bytes(128 * 1024):
                        if self.cancelled:
                            raise tm.Cancelled
                        if stream.tell() + len(block) > size:
                            raise UserError("File size changed.")
                        stream.write(block)
                    if stream.tell() != size:
                        raise UserError("File incomplete.")
                document = tm.Upload(
                    source, "document", ext, "application/octet-stream"
                )
                upload = document
                if not original:
                    try:
                        upload = tm.prepare(
                            source,
                            ext,
                            lambda: self.cancelled,
                            lambda stage: card.update(stage, force=True),
                            allow_conversion=command != "/best",
                        )
                    except (
                        tm.Unsuitable,
                        subprocess.SubprocessError,
                        OSError,
                        ValueError,
                        KeyError,
                    ):
                        # Conversion is optional. Never send a truncated playback copy.
                        upload = document
                if upload.path.stat().st_size > UPLOAD_LIMIT:
                    return card.finish(link_only, path)
                try:
                    self.send_upload(upload, card, path)
                except httpx.HTTPStatusError as exc:
                    # Only retry a definite rejection, not an ambiguous network timeout.
                    if (
                        exc.response.status_code != 400
                        or upload.kind == "document"
                        or size > UPLOAD_LIMIT
                    ):
                        raise
                    self.send_upload(document, card, path)
                card.clear()
            except (httpx.HTTPError, OSError, UserError):
                card.finish(
                    "Upload interrupted. Tap below to get the file from Airtube.", path
                )

    def remember(self, card):
        self.menus[card.token] = card
        while len(self.menus) > 12:
            self.menus.pop(next(iter(self.menus)))

    def scan_cached(self, url, photo=False):
        for card in reversed(self.menus.values()):
            if (
                card.scan
                and card.url == url
                and time.monotonic() - card.scan.get("_cached_at", card.created) < 600
                and bool(card.scan["formats"][0].get("photo")) == photo
            ):
                return card.scan
        result = self.request("/inspect", "POST", json={"url": url, "photo": photo})
        result["_cached_at"] = time.monotonic()
        return result

    def offer(self, url, origin=None):
        card = self.card = Card(self, url, origin)
        try:
            card.begin()
            scan = self.scan_cached(url)
            if self.cancelled:
                raise tm.Cancelled
            self.remember(card)
            card.selection(scan)
        except tm.Cancelled:
            card.finish("Cancelled.")
        except UserError as exc:
            card.failed(str(exc))
        except Exception:
            card.finish("Could not open this link. Try again in a minute.")
        finally:
            self.card = None

    def replay(self, card, key):
        saved = self.uploads.get(key)
        if not saved:
            return False
        if time.monotonic() - saved["created"] > 6 * 3600:
            self.uploads.pop(key, None)
            return False
        card.lossless = saved.get("lossless")
        path = saved["path"]
        try:
            self.request(path.removesuffix("/file"))
        except (httpx.HTTPError, UserError):
            path = None
        field = saved["field"]
        data = {
            "chat_id": self.owner,
            field: saved["id"],
            "caption": saved["caption"],
            "parse_mode": "HTML",
            "reply_markup": card.buttons(path) if path else {"inline_keyboard": []},
        }
        try:
            self.call(saved["method"], json=data, timeout=240)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 400:
                self.uploads.pop(key, None)
                return False
            raise
        card.clear()
        return True

    def transfer(self, url, command, selected=None, origin=None):
        card = self.card = selected[0] if selected else Card(self, url, origin)
        card.sending = False
        try:
            if not selected:
                card.begin()
            scan = card.scan if selected else self.scan_cached(url, command == "/photo")
            if self.cancelled:
                raise tm.Cancelled
            choice = selected[1] if selected else choose(scan, command)
            card.attach(scan, choice)
            self.remember(card)
            card.cache_key = (
                *bc.cache_key(scan.get("matched_url") or url, scan, choice, command),
                self.settings.thumbnails,
            )
            if card.can_audio or card.can_smaller or card.is_audio:
                self.actions[card.token] = (url, time.monotonic(), card)
                if len(self.actions) > 24:
                    self.actions.pop(next(iter(self.actions)))
            if self.replay(card, card.cache_key):
                return
            self.job = "/jobs/" + self.request("/jobs", "POST", json=choice)["id"]
            while True:
                if self.cancelled:
                    self.request(self.job, "DELETE")
                    raise tm.Cancelled
                job = self.request(self.job)
                if job["state"] == "Ready":
                    return self.deliver(self.job + "/file", job, card, command)
                if job["state"] == "Failed":
                    raise UserError(job["error"])
                card.progress(job)
                time.sleep(1)
        except tm.Cancelled:
            card.finish("Cancelled.")
        except UserError as exc:
            card.failed(str(exc))
        except Exception:
            card.finish("Transfer interrupted. Check /recent or retry in a minute.")
        finally:
            self.job = None
            self.card = None

    def callback(self, query, running):
        message = query.get("message", {})
        chat = message.get("chat", {})
        if (
            chat.get("type") != "private"
            or chat.get("id") != self.owner
            or query.get("from", {}).get("id") != self.owner
        ):
            return
        action, _, token = query.get("data", "").partition(":")
        reply = "This button expired. Send the link again."
        task = None
        card = self.card
        if action == "stop" and running and card and token == card.token:
            if card.sending:
                reply = "Upload already started."
            else:
                self.cancelled = True
                reply = "Stopping…"
        elif action == "music":
            if running:
                reply = "Please wait for the current request."
            else:
                mid = (
                    message.get("message_id")
                    if not message.get("photo")
                    and not message.get("audio")
                    and not message.get("video")
                    else None
                )
                rows = message.get("reply_markup", {}).get("inline_keyboard", [])
                if any(
                    b.get("callback_data", "").startswith("music:play:")
                    for row in rows
                    for b in row
                ):
                    mid = None
                task = Navigation(token, mid)
                reply = ""
        elif action in ("pick", "dismiss"):
            token, _, index = token.partition(":")
            pending = self.menus.get(token)
            if (
                pending
                and pending.id == message.get("message_id")
                and time.monotonic() - pending.created < 900
            ):
                if running:
                    reply = "Please wait for the current request."
                elif action == "dismiss":
                    self.menus.pop(token, None)
                    pending.waiting = False
                    pending.finish("Dismissed. Send another link when ready.")
                    reply = "Dismissed."
                elif index.isdigit() and 0 <= int(index) < len(pending.options):
                    task = (pending, int(index))
                    reply = "Preparing your selection…"
        elif action in ("audio", "720") and token in self.actions:
            url, created, _ = self.actions[token]
            if running:
                reply = "Please wait for the current download."
            elif time.monotonic() - created < 3600:
                task = f"/{action} {url}"
                reply = "Preparing audio…" if action == "audio" else "Preparing video…"
        self.optional(
            "answerCallbackQuery",
            json={"callback_query_id": query["id"], "text": reply},
        )
        return task

    def handle(self, text):
        parts = text.split(maxsplit=1)
        command = parts[0].lower().split("@")[0]
        arg = parts[1] if len(parts) > 1 else ""
        if command in ("/start", "/settings", "/sources", "/liked", "/playlists"):
            return self.navigate(
                Navigation("home" if command == "/start" else command[1:], None)
            )
        if command == "/newlist":
            if not arg.strip() or len(arg) > 48:
                return self.say("Use /newlist followed by a name up to 48 characters.")
            self.request(
                "/music/library", "POST", json={"action": "create", "name": arg.strip()}
            )
            return self.say(
                "Created " + arg.strip() + ". Tap + Playlist under a song to add it."
            )
        if command == "/help":
            return self.say(HELP)
        if command == "/recent":
            files = self.request("/recent")
            return self.say(
                "\n\n".join(
                    f"{f['title'][:80]}\n{self.public_url}/jobs/{f['id']}/file"
                    for f in files[:5]
                )
                or "No files ready yet."
            )
        if command == "/search":
            return self.search_tracks(arg)
        if command.startswith("/") and command not in (
            "/audio",
            "/photo",
            "/file",
            "/best",
            "/720",
            "/video",
        ):
            return self.say(HELP)
        raw = arg if command.startswith("/") else text
        if re.fullmatch("[1-8]", raw) and self.results:
            if (
                int(raw) > len(self.results)
                or time.monotonic() - self.result_time > 900
            ):
                raise UserError("Run /search again for a new list.")
            if self.current_page and not command.startswith("/"):
                key, offset = self.current_page
                return self.select_track(key, offset + int(raw) - 1)
            if self.current_page and command == "/audio":
                key, offset = self.current_page
                return self.select_track(key, offset + int(raw) - 1, "audio")
            url = self.results[int(raw) - 1]["url"]
        else:
            match = re.search(r"https?://[^\s<>\"']+", raw, re.IGNORECASE)
            if not match:
                if not command.startswith("/"):
                    return self.search_tracks(raw)
                if command in ("/audio", "/video"):
                    return self.search_tracks(
                        raw, mode="audio" if command == "/audio" else "choose"
                    )
                return self.say(HELP)
            url = match[0].rstrip(".,!)]")
        return (
            self.transfer(url, command) if command.startswith("/") else self.offer(url)
        )

    def process(self, text):
        try:
            if isinstance(text, Navigation):
                self.navigate(text)
            elif isinstance(text, tuple):
                card, index = text
                option = card.options[index]
                self.transfer(card.url, option.command, (card, option.choice))
            else:
                self.handle(text)
        except UserError as error:
            self.say(str(error))
        except Exception:
            # HTTP errors can contain secret Telegram URLs. Never log them.
            self.say("Transfer interrupted. Check /recent or retry in a minute.")

    def poll(self):
        offset = 0
        active = None
        name = None
        last_seen = float("-inf")
        menu_ready = False
        with ThreadPoolExecutor(max_workers=1) as executor:
            while True:
                try:
                    if time.monotonic() - last_seen > 60:
                        name = name or self.call("getMe")["username"]
                        self.request("/telegram", "POST", json={"name": name})
                        last_seen = time.monotonic()
                    if not menu_ready:
                        self.settings = Preferences(**self.request("/music/settings"))
                        self.optional(
                            "setMyCommands",
                            json={
                                "scope": {"type": "chat", "chat_id": self.owner},
                                "commands": [
                                    {"command": cmd, "description": desc}
                                    for cmd, desc in MENU
                                ],
                            },
                        )
                        menu_ready = True
                    updates = self.call(
                        "getUpdates",
                        json={
                            "offset": offset,
                            "timeout": 30,
                            "allowed_updates": ["message", "callback_query"],
                        },
                    )
                    for update in updates:
                        offset = update["update_id"] + 1
                        running = active is not None and not active.done()
                        if "callback_query" in update:
                            text = self.callback(update["callback_query"], running)
                            if text:
                                self.cancelled = False
                                active = executor.submit(self.process, text)
                            continue
                        message = update.get("message", {})
                        if private_sender(message) != self.owner:
                            continue
                        text = (
                            message.get("text") or message.get("caption") or ""
                        ).strip()
                        if not text:
                            continue
                        if text == "/cancel":
                            card = self.card
                            if card and card.sending:
                                self.say("Upload already started.")
                            elif running:
                                self.cancelled = True
                            elif (
                                self.menus
                                and (
                                    pending := next(reversed(self.menus.values()))
                                ).waiting
                            ):
                                pending.waiting = False
                                pending.finish("Cancelled.")
                                self.menus.pop(pending.token, None)
                            else:
                                self.say("No active request.")
                        elif text == "/status":
                            card = self.card
                            self.say(
                                card.status
                                if card
                                else "Checking…"
                                if running
                                else "No active request. Try /recent."
                            )
                        elif running:
                            self.say(
                                "Please wait for the current request or use /cancel."
                            )
                        else:
                            self.cancelled = False
                            active = executor.submit(self.process, text)
                except Exception:
                    print(
                        "Telegram polling interrupted. Retrying in 5 seconds.",
                        flush=True,
                    )
                    time.sleep(5)


def service_key():
    path = Path(os.environ["AIRTUBE_SERVICE_DIR"]) / "service.key"
    # Compose starts containers in order but the API may still be initializing.
    for _ in range(60):
        try:
            key = path.read_text().strip()
        except FileNotFoundError:
            time.sleep(0.5)
            continue
        if re.fullmatch("[a-f0-9]{64}", key):
            return key
        break
    raise SystemExit("Check the Airtube API and shared service volume.")


def main():
    owner = int(os.environ["TELEGRAM_OWNER_ID"])
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    url = os.environ["AIRTUBE_PUBLIC_URL"]
    if (
        owner <= 0
        or not re.fullmatch(r"\d+:[\w-]{30,}", token)
        or not re.fullmatch(r"https://[a-zA-Z0-9.-]+", url)
    ):
        raise SystemExit("Invalid Telegram setup. Run deploy/setup_telegram.py.")
    with (
        httpx.Client(
            base_url=f"https://api.telegram.org/bot{token}/",
            timeout=55,
            trust_env=False,
        ) as tg,
        httpx.Client(
            base_url="http://airtube:8080",
            headers={"X-Airtube-Service": service_key()},
            timeout=180,
            trust_env=False,
        ) as api,
    ):
        print("Airtube bot starting in private mode.", flush=True)
        Bot(tg, api, owner, url).poll()


if __name__ == "__main__":
    main()
