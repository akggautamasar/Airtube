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

import telegram_media as tm
from telegram_media import UPLOAD_LIMIT

HELP = """Send one public link to save a video, Reel, audio track or direct image.
 /file link — original file as a document
 /720 link — prefer up to 720p
 /best link — highest available quality, including 4K or 8K
 /audio link — save just the audio
 /photo link — direct photo or public page preview
 /search words — search YouTube, then send the result number
 /status — check progress
 /cancel — stop the current job
 /recent — open a prepared file on the website

Plain links prefer up to 1080p with sound. Use Download original for the full file. Large files may open in your browser. Only save media you have permission to download."""


class UserError(Exception):
    pass


def choose(scan, command):
    rows = scan["formats"]
    audio = [f for f in rows if f["audio"] and not f["video"]]
    combined = [f for f in rows if f["video"] and f["audio"]]
    choice = {"scan": scan["scan"]}
    if command == "/audio":
        if audio:
            chosen = audio[0]
        elif combined:
            chosen = combined[0]
            choice["extract_audio"] = True
        else:
            raise UserError("This file has no available audio track.")
    elif rows[0].get("photo"):
        chosen = rows[0]
    else:
        video = [f for f in rows if f["video"] and (f["audio"] or audio)]
        video = video or [f for f in rows if f["video"]]
        if video:
            limit = {"/720": 720, "/best": float("inf")}.get(command, 1080)

            def pixels(f):
                return min(
                    f.get("width") or float("inf"), f.get("height") or float("inf")
                )

            eligible = [f for f in video if pixels(f) <= limit]

            def rank(row):
                compatible = command not in ("/best", "/file") and (
                    row.get("codec") or ""
                ).startswith(("avc", "h264"))
                return pixels(row), compatible

            chosen = max(eligible, key=rank) if eligible else min(video, key=pixels)
            if not chosen["audio"] and audio:
                sound = audio[0]
                if command not in ("/best", "/file"):
                    sound = next(
                        (
                            a
                            for a in audio
                            if a.get("ext") == "m4a"
                            and a.get("language") == sound.get("language")
                        ),
                        sound,
                    )
                choice["audio"] = sound["id"]
        elif audio:
            chosen = audio[0]
        else:
            raise UserError("No usable media here.")
    choice["primary"] = chosen["id"]
    return choice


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
    ("help", "How to download media"),
    ("search", "Find a YouTube video"),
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
    ):
        if host == domain or host.endswith("." + domain):
            return "#" + name
    return host[:56] or "Airtube"


def caption(scan, url, label):
    title = html.escape(scan["title"][:200])
    creator = (scan.get("channel") or "")[:64]
    # Keep signed media URLs, query strings and server credentials out of captions.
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

    def __init__(self, bot, url):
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

    def buttons(self, path=None):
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
        return {"inline_keyboard": [buttons]}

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

    def attach(self, scan, choice):
        self.scan = scan
        self.choice = choice
        rows = scan["formats"]
        selected = next(row for row in rows if row["id"] == choice["primary"])
        video = selected["video"] and not choice.get("extract_audio")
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
            if self.id and not selected.get("photo")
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

    def update(self, status, *, force=False, end=False, path=None):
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
            else {"inline_keyboard": []},
        }
        content = (
            caption(self.scan, self.url, status) if self.scan else html.escape(status)
        )
        if self.photo:
            body["caption"] = content
            return self.bot.optional("editMessageCaption", json=body)
        else:
            body.update(text=content, link_preview_options={"is_disabled": True})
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

    def finish(self, message, path=None):
        if not self.update(message, force=True, end=True, path=path):
            self.bot.say(message + ("\n" + self.bot.public_url + path if path else ""))

    def clear(self):
        if self.id:
            if not self.bot.optional(
                "deleteMessage", json={"chat_id": self.bot.owner, "message_id": self.id}
            ):
                self.finish("✓ Sent to Telegram")


class Bot:
    def __init__(self, telegram, api, owner, public_url):
        self.telegram, self.api = telegram, api
        self.owner, self.public_url = owner, public_url.rstrip("/")
        self.job = None
        self.actions = {}
        self.card = None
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
        thumb = tm.thumbnail(upload)
        if self.cancelled:
            raise tm.Cancelled
        card.sending = True
        card.update("📤 Sending to Telegram…", force=True)
        with upload.path.open("rb") as stream:
            files = {field: (name + "." + upload.ext, stream, upload.mime)}
            if thumb:
                files["thumbnail"] = thumb
            self.call(method, data=data, files=files, timeout=240)

    def deliver(self, path, job, card, command):
        """Leave the server copy intact. Serve it via a protected link on any size failure."""
        size = job["size"]
        ext = job["ext"].lower()
        original = command == "/file"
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

    def transfer(self, url, command):
        card = self.card = Card(self, url)
        try:
            card.begin()
            scan = self.request(
                "/inspect", "POST", json={"url": url, "photo": command == "/photo"}
            )
            if self.cancelled:
                raise tm.Cancelled
            choice = choose(scan, command)
            self.job = "/jobs/" + self.request("/jobs", "POST", json=choice)["id"]
            card.attach(scan, choice)
            while True:
                if self.cancelled:
                    self.request(self.job, "DELETE")
                    raise tm.Cancelled
                job = self.request(self.job)
                if job["state"] == "Ready":
                    if card.can_audio or card.can_smaller:
                        self.actions[card.token] = (url, time.monotonic())
                        while len(self.actions) > 12:
                            self.actions.pop(next(iter(self.actions)))
                    return self.deliver(self.job + "/file", job, card, command)
                if job["state"] == "Failed":
                    raise UserError(job["error"])
                card.progress(job)
                time.sleep(2)
        except tm.Cancelled:
            card.finish("Cancelled.")
        except UserError as exc:
            card.finish(str(exc))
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
        elif action in ("audio", "720") and token in self.actions:
            url, created = self.actions[token]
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
        if command in ("/help", "/start"):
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
            if not arg:
                raise UserError("Use /search followed by a video title.")
            self.results = self.request(
                "/search", params={"site": "YouTube", "q": arg}
            )[:8]
            self.result_time = time.monotonic()
            if not self.results:
                return self.say("No results. Try another title.")
            return self.say(
                "\n".join(
                    f"{i}. {f['title'][:110]} · {f['creator'][:45]}"
                    for i, f in enumerate(self.results, 1)
                )
                + "\n\nSend a number to download, or /audio and a number."
            )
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
        if re.fullmatch("[1-8]", raw):
            if (
                int(raw) > len(self.results)
                or time.monotonic() - self.result_time > 900
            ):
                raise UserError("Run /search again for a new list.")
            url = self.results[int(raw) - 1]["url"]
        else:
            match = re.search(r"https?://[^\s<>\"']+", raw, re.IGNORECASE)
            if not match:
                return self.say(HELP)
            url = match[0].rstrip(".,!)]")
        return self.transfer(url, command)

    def process(self, text):
        try:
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
            auth=("air", os.environ["AIRTUBE_PASSWORD"]),
            timeout=180,
            trust_env=False,
        ) as api,
    ):
        print("Airtube bot starting in private mode.", flush=True)
        Bot(tg, api, owner, url).poll()


if __name__ == "__main__":
    main()
