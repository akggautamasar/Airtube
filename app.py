import asyncio
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.security import HTTPBasic
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask
from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError, sanitize_filename

password = os.environ["AIRTUBE_PASSWORD"].encode()
if len(password) < 12:
    raise RuntimeError("Set a password of at least 12 characters")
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
    skip_unavailable_fragments=False,
)


def authenticate(credentials=Depends(HTTPBasic())):
    if credentials.username != "air" or not secrets.compare_digest(
        credentials.password.encode(), password
    ):
        raise HTTPException(
            401, "Incorrect login", headers={"WWW-Authenticate": "Basic"}
        )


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
    dependencies=[Depends(authenticate)],
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.get("/")
async def home():
    return FileResponse(Path(__file__).with_name("index.html"))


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
        video = f.get("vcodec") not in (None, "none")
        audio = f.get("acodec") not in (None, "none")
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


class Choice(BaseModel):
    scan: str
    primary: str
    audio: str = ""


def inspect_video(url):
    with YoutubeDL(options) as client:
        return client.extract_info(url, download=False)


@app.post("/inspect")
async def inspect(link: Link):
    url = "https://www.youtube.com/watch?v=" + video_id(link.url)
    if worker.locked():
        raise HTTPException(
            409, "Another request is running. Try again when it finishes."
        )
    async with worker:
        try:
            info = await asyncio.to_thread(inspect_video, url)
        except DownloadError:
            raise HTTPException(
                422,
                "YouTube could not provide formats. Check availability, server access and the yt-dlp version.",
            )
        rows = formats(info)
        if info.get("is_live") or not rows:
            raise HTTPException(422, "No supported on-demand formats found.")
        token = secrets.token_hex(16)
        title = info.get("title") or info["id"]
        scans[token] = dict(
            url=url,
            title=title,
            rows={r["id"]: r for r in rows},
            expires=time.monotonic() + 1800,
        )
        return dict(scan=token, title=title, channel=info.get("channel"), formats=rows)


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
    config = dict(
        options,
        format=selector,
        merge_output_format="mkv",
        outtmpl=str(directory / "media.%(ext)s"),
        progress_hooks=[progress],
        postprocessor_hooks=[post],
    )
    with YoutubeDL(config) as client:
        client.extract_info(url, download=True)
    files = list(directory.glob("media.*"))
    if len(files) != 1 or files[0].suffix == ".part":
        raise ValueError("Incomplete output. Try a different format.")
    output = files[0]
    probe = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type",
            "-of",
            "json",
            str(output),
        ],
        timeout=90,
    )
    if not expected.issubset(
        {s.get("codec_type") for s in json.loads(probe)["streams"]}
    ):
        raise ValueError("The file is missing a requested track.")
    return output


async def run(job, url, selector, expected):
    try:
        async with worker:
            output = await asyncio.to_thread(download, job, url, selector, expected)
            if job["cancel"]:
                raise ValueError("Cancelled")
            job.update(
                state="Ready", file=output, size=output.stat().st_size, percent=100
            )
    except Exception as exc:
        shutil.rmtree(job["directory"], ignore_errors=True)
        message = (
            str(exc)
            if type(exc) is ValueError
            else "Download failed. Check server access and disk space, then refresh formats."
        )
        job.update(state="Failed", error="Cancelled" if job["cancel"] else message)
    finally:
        job["expires"] = time.monotonic() + 3600


@app.post("/jobs")
async def start(choice: Choice):
    scan = scans.get(choice.scan)
    if not scan:
        raise HTTPException(410, "Refresh formats to continue.")
    first = scan["rows"].get(choice.primary)
    second = scan["rows"].get(choice.audio)
    if not first or (
        choice.audio and (first["audio"] or not second or second["video"])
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
    key = secrets.token_hex(16)
    job = jobs[key] = dict(
        state="Starting",
        title=scan["title"],
        cancel=False,
        readers=0,
        directory=Path(tempfile.mkdtemp(prefix="airtube-job-", dir=root)),
    )
    job["task"] = asyncio.create_task(run(job, scan["url"], selector, expected))
    return {"id": key}


def lookup(key):
    if key not in jobs:
        raise HTTPException(404, "Job expired or server restarted.")
    return jobs[key]


@app.get("/jobs/{key}")
async def status(key: str):
    job = lookup(key)
    return {
        k: job[k]
        for k in ("state", "title", "percent", "track", "transferred", "size", "error")
        if k in job
    }


@app.delete("/jobs/{key}")
async def cancel(key: str):
    job = lookup(key)
    job["cancel"] = True
    return {"ok": True}


@app.get("/jobs/{key}/file")
async def file(key: str):
    job = lookup(key)
    if job["state"] != "Ready":
        raise HTTPException(409, "File unavailable")
    job["readers"] += 1

    async def release():
        job["readers"] -= 1

    name = (
        sanitize_filename(job["title"]).encode()[:180].decode(errors="ignore")
        or "Airtube"
    )
    return FileResponse(
        job["file"],
        filename=name + job["file"].suffix,
        background=BackgroundTask(release),
    )
