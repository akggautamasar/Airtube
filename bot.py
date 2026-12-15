"""Private Telegram frontend. All media work goes through the authenticated Airtube API."""

import os
import re
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

import httpx

UPLOAD_LIMIT = 49_000_000
HELP = """Send one public link to save a video, Reel, audio track or direct image.
 /720 link — prefer up to 720p
 /best link — highest available quality, including 4K or 8K
 /audio link — save just the audio
 /photo link — direct photo or public page preview
 /search words — search YouTube, then send the result number
 /status — check progress
 /cancel — stop the current job
 /recent — open a prepared file on the website

Plain links prefer up to 1080p with sound. Files over 49 MB open in your private browser. Only save media you have permission to download."""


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
            chosen = max(eligible, key=pixels) if eligible else min(video, key=pixels)
            if not chosen["audio"] and audio:
                choice["audio"] = audio[0]["id"]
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


class Bot:
    def __init__(self, telegram, api, owner, public_url):
        self.telegram, self.api = telegram, api
        self.owner, self.public_url = owner, public_url.rstrip("/")
        self.job = None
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

    def deliver(self, path, job):
        url = self.public_url + path
        if job["size"] > UPLOAD_LIMIT:
            self.say(
                f"{job['title'][:200]} · {job['size'] / 1e6:.1f} MB\nOpen in your browser and sign in within an hour.\n{url}"
            )
            return
        name = re.sub(r"[^\w .()-]", "_", job["title"])[:60].strip(". ") or "Airtube"
        ext = job["ext"]
        try:
            with tempfile.TemporaryFile() as stream:
                with self.api.stream("GET", path) as response:
                    response.raise_for_status()
                    for block in response.iter_bytes(128 * 1024):
                        if stream.tell() + len(block) > UPLOAD_LIMIT:
                            raise UserError("File too large.")
                        stream.write(block)
                if stream.tell() != job["size"]:
                    raise UserError("Incomplete transfer.")
                stream.seek(0)
                self.call(
                    "sendDocument",
                    data={"chat_id": str(self.owner), "caption": job["title"][:400]},
                    files={
                        "document": (
                            name + "." + ext,
                            stream,
                            "application/octet-stream",
                        )
                    },
                    timeout=240,
                )
        except (httpx.HTTPError, OSError, UserError):
            self.say(
                "Upload interrupted. Download in your browser with your Airtube login.\n"
                + url
            )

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
        self.say("Checking the link…")
        scan = self.request(
            "/inspect", "POST", json={"url": url, "photo": command == "/photo"}
        )
        if self.cancelled:
            return self.say("Cancelled.")
        key = self.request("/jobs", "POST", json=choose(scan, command))["id"]
        self.job = "/jobs/" + key
        try:
            self.say(
                "Preparing " + scan["title"][:160] + "\nUse /status to check progress."
            )
            while True:
                if self.cancelled:
                    self.request(self.job, "DELETE")
                    return self.say("Cancellation requested.")
                job = self.request(self.job)
                if job["state"] == "Ready":
                    return self.deliver(self.job + "/file", job)
                if job["state"] == "Failed":
                    raise UserError(job["error"])
                time.sleep(2)
        finally:
            self.job = None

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
        with ThreadPoolExecutor(max_workers=1) as executor:
            while True:
                try:
                    if time.monotonic() - last_seen > 60:
                        name = name or self.call("getMe")["username"]
                        self.request("/telegram", "POST", json={"name": name})
                        last_seen = time.monotonic()
                    updates = self.call(
                        "getUpdates",
                        json={
                            "offset": offset,
                            "timeout": 30,
                            "allowed_updates": ["message"],
                        },
                    )
                    for update in updates:
                        offset = update["update_id"] + 1
                        message = update.get("message", {})
                        if private_sender(message) != self.owner:
                            continue
                        text = (
                            message.get("text") or message.get("caption") or ""
                        ).strip()
                        if not text:
                            continue
                        running = active is not None and not active.done()
                        if text == "/cancel":
                            self.cancelled = running
                            self.say(
                                "Stopping if still preparing…"
                                if running
                                else "No active request."
                            )
                        elif text == "/status":
                            path = self.job
                            if path:
                                job = self.request(path)
                                percent = job.get("percent")
                                self.say(
                                    job["state"]
                                    + (f" · {percent}%" if percent is not None else "")
                                )
                            else:
                                self.say(
                                    "Checking…"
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
