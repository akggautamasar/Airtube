"""Create a bounded Telegram playback copy. Never modify the website's file."""

import http.client
import json
import math
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import media

UPLOAD_LIMIT = 49_000_000
INPUT_LIMIT = 200_000_000
PHOTO_LIMIT = 9_900_000
IMAGES = {"jpg", "jpeg", "png", "webp", "gif", "avif"}
ALLOWED_INPUT = [
    "-protocol_whitelist",
    "file",
    "-format_whitelist",
    "mov,matroska,webm,mp3,aac,ogg,flac,wav,mpegts,avi,asf,flv,mpeg",
]
FFMPEG = [
    "ffmpeg",
    "-nostdin",
    "-v",
    "error",
    "-y",
    "-filter_threads",
    "1",
    "-threads",
    "2",
]


class Cancelled(Exception):
    pass


class Unsuitable(Exception):
    pass


@dataclass
class Upload:
    path: Path
    kind: str
    ext: str
    mime: str
    duration: int = 0
    width: int = 0
    height: int = 0


def inspect(path):
    output = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            *ALLOWED_INPUT,
            "-show_entries",
            "stream=index,codec_name,codec_type,width,height,pix_fmt,channels:stream_disposition=attached_pic:stream_side_data=rotation:format=duration",
            "-of",
            "json",
            str(path),
        ],
        timeout=25,
        stderr=subprocess.DEVNULL,
    )
    data = json.loads(output)
    tracks = {}
    for stream in data["streams"]:
        if not stream.get("disposition", {}).get("attached_pic"):
            tracks.setdefault(stream["codec_type"], stream)
    seconds = float(data.get("format", {}).get("duration", 0))
    if not math.isfinite(seconds) or seconds < 0:
        raise Unsuitable
    return tracks.get("video"), tracks.get("audio"), seconds


def render(source, output, args, cancelled):
    command = [
        *FFMPEG,
        "-xerror",
        *ALLOWED_INPUT,
        "-i",
        str(source),
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
        *args,
        "-movflags",
        "+faststart",
        str(output),
    ]
    deadline = time.monotonic() + 600
    with subprocess.Popen(command, stderr=subprocess.DEVNULL) as process:
        try:
            while process.poll() is None:
                if cancelled():
                    raise Cancelled
                if time.monotonic() > deadline or (
                    output.exists() and output.stat().st_size > UPLOAD_LIMIT
                ):
                    raise Unsuitable
                time.sleep(0.2)
            if process.returncode or not 0 < output.stat().st_size <= UPLOAD_LIMIT:
                raise Unsuitable
        finally:
            if process.poll() is None:
                process.kill()


def prepare(source, ext, cancelled, progress):
    size = source.stat().st_size
    if ext in IMAGES:
        if ext in ("jpg", "jpeg", "png") and size <= PHOTO_LIMIT:
            return Upload(
                source, "photo", ext, "image/png" if ext == "png" else "image/jpeg"
            )
        raise Unsuitable

    video, audio, seconds = inspect(source)
    duration = round(seconds)
    if not video:
        if not audio:
            raise Unsuitable
        if (
            ext in ("mp3", "m4a")
            and size <= UPLOAD_LIMIT
            and audio["codec_name"] in ("mp3", "aac")
        ):
            return Upload(
                source,
                "audio",
                ext,
                "audio/mpeg" if ext == "mp3" else "audio/mp4",
                duration,
            )
        if seconds > 2700:
            raise Unsuitable
        progress("🎵 Preparing audio")
        output = source.with_name("listen.m4a")
        codec = (
            ["-c:a", "copy"]
            if audio["codec_name"] == "aac" and size < UPLOAD_LIMIT
            else ["-c:a", "aac", "-ac", "2", "-b:a", "128k"]
        )
        render(source, output, ["-map", f"0:{audio['index']}", *codec], cancelled)
        _, sound, length = inspect(output)
        if not sound or (seconds and length + 1 < seconds):
            raise Unsuitable
        return Upload(output, "audio", "m4a", "audio/mp4", round(length))

    output = source.with_name("play.mp4")
    copy = (
        video["codec_name"] == "h264"
        and video.get("pix_fmt") == "yuv420p"
        and size <= UPLOAD_LIMIT
    )
    args = ["-map", f"0:{video['index']}"]
    if copy:
        progress("🎬 Preparing MP4")
        args += ["-c:v", "copy"]
    else:
        # Bound conversion cost on small ARM instances. Target a full-length file,
        # never use -fs (which can return success with a truncated video).
        if not 0 < seconds <= 720 or video["width"] * video["height"] > 3840 * 2160:
            raise Unsuitable
        progress("🎬 Converting to MP4")
        bitrate = min(7500, int(UPLOAD_LIMIT * 8 * 0.91 / seconds / 1000) - 140)
        if bitrate < 340:
            raise Unsuitable
        edge = 1080 if bitrate >= 1500 else 720 if bitrate >= 750 else 480
        scale = f"scale=w='if(gte(iw,ih),-2,min(iw,{edge}))':h='if(gte(iw,ih),min(ih,{edge}),-2)':force_divisible_by=2,pad=ceil(iw/2)*2:ceil(ih/2)*2"
        args += [
            "-vf",
            scale,
            "-c:v",
            "libx264",
            "-threads",
            "2",
            "-preset",
            "veryfast",
            "-pix_fmt",
            "yuv420p",
            "-crf",
            "21",
            "-maxrate",
            f"{bitrate}k",
            "-bufsize",
            f"{bitrate * 2}k",
        ]
    if audio:
        args += ["-map", f"0:{audio['index']}"]
        if audio["codec_name"] == "aac" and audio.get("channels", 0) <= 2 and copy:
            args += ["-c:a", "copy"]
        else:
            args += ["-c:a", "aac", "-ac", "2", "-b:a", "128k"]
    render(source, output, args, cancelled)
    picture, sound, length = inspect(output)
    if not picture or (audio and not sound) or (seconds and length + 1 < seconds):
        raise Unsuitable
    width, height = picture["width"], picture["height"]
    if any(item.get("rotation", 0) % 180 for item in picture.get("side_data_list", [])):
        width, height = height, width
    return Upload(output, "video", "mp4", "video/mp4", round(length), width, height)


def preview(url):
    """Fetch a small photo through the same public-address checks as the website."""
    if not url:
        return None
    try:
        with media.fetch(url, timeout=4) as (_, res):
            mime = res.headers.get_content_type()
            ext = media.TYPES.get(mime)
            if ext not in ("jpg", "png", "webp") or (res.length or 0) > 2_000_000:
                return None
            raw = res.read(2_000_001)
            if len(raw) > 2_000_000 or not media.image_matches(raw, ext):
                return None
            if ext == "webp":
                raw = frame(
                    ["-max_pixels", "16000000", "-f", "webp_pipe", "-i", "pipe:0"],
                    raw,
                    800,
                )
                if not raw:
                    return None
                ext, mime = "jpg", "image/jpeg"
            return ("cover." + ext, raw, mime)
    except (OSError, ValueError, http.client.HTTPException):
        return None


def frame(inputs, data=None, size=320):
    try:
        return subprocess.check_output(
            [
                *FFMPEG,
                *inputs,
                "-frames:v",
                "1",
                "-vf",
                f"scale={size}:{size}:force_original_aspect_ratio=decrease",
                "-threads",
                "1",
                "-q:v",
                "4",
                "-c:v",
                "mjpeg",
                "-f",
                "image2pipe",
                "pipe:1",
            ],
            input=data,
            timeout=12,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def thumbnail(upload):
    if upload.kind != "video":
        return None
    seek = min(3, upload.duration // 4)
    raw = frame([*ALLOWED_INPUT, "-ss", str(seek), "-i", str(upload.path)])
    if raw and len(raw) < 200_000:
        return ("thumbnail.jpg", raw, "image/jpeg")
