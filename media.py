"""Fetch direct public media without sending account cookies or using a generic extractor."""

import http.client
import ipaddress
import re
import socket
import ssl
import time
from contextlib import contextmanager
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import quote, unquote, urljoin, urlsplit

TYPES = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/avif": "avif",
    "video/mp4": "mp4",
    "video/webm": "webm",
    "video/quicktime": "mov",
    "video/x-matroska": "mkv",
    "audio/mpeg": "mp3",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/ogg": "ogg",
    "audio/webm": "webm",
    "audio/flac": "flac",
    "audio/x-flac": "flac",
    "audio/aac": "aac",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
}
EXTENSIONS = set(TYPES.values()) | {"jpeg", "opus"}
MAX_PHOTO = 40 * 1024**2
MAX_MEDIA = 12 * 1024**3


class MediaError(ValueError):
    pass


def direct_link(url):
    return Path(urlsplit(url).path).suffix.lower()[1:] in EXTENSIONS


def public_addresses(host):
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    for _, _, _, _, addr in addresses:
        ip = ipaddress.ip_address(addr[0])
        if (
            not ip.is_global
            or ip.is_multicast
            or ip.is_reserved
            or getattr(ip, "ipv4_mapped", None)
            or getattr(ip, "sixtofour", None)
            or getattr(ip, "teredo", None)
        ):
            raise MediaError("Use an HTTPS link to a public media file.")
    return addresses


class PublicConnection(http.client.HTTPSConnection):
    def connect(self):
        # Connect to the exact vetted address. Keep the host for TLS verification and SNI.
        for family, kind, proto, _, address in public_addresses(self.host):
            sock = socket.socket(family, kind, proto)
            sock.settimeout(self.timeout)
            try:
                sock.connect(address)
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                return
            except ssl.SSLError:
                sock.close()
                raise
            except OSError:
                sock.close()
        raise MediaError("The media server could not be reached.")


@contextmanager
def fetch(url, *, timeout=15):
    for _ in range(5):
        parts = urlsplit(url)
        host = parts.hostname or ""
        if (
            parts.scheme != "https"
            or parts.netloc.lower() != host
            or not re.fullmatch(r"[a-z0-9.-]{1,253}", host)
            or "." not in host
            or "\\" in url
            or len(url) > 8192
        ):
            raise MediaError(
                "Use a public HTTPS link without credentials or a custom port."
            )
        connection = PublicConnection(host, timeout=timeout)
        try:
            path = quote(parts.path or "/", safe="/%:;,@!~$&'()*+=-._")
            if parts.query:
                path += "?" + quote(parts.query, safe="/%:;,@!~$&'()*+=-._?")
            connection.request(
                "GET",
                path,
                headers={"User-Agent": "Airtube/1.0", "Accept-Encoding": "identity"},
            )
            response = connection.getresponse()
            if response.status in (301, 302, 303, 307, 308) and response.getheader(
                "Location"
            ):
                url = urljoin(url, response.getheader("Location"))
                continue
            if (
                response.status != 200
                or response.getheader("Content-Encoding", "identity") != "identity"
            ):
                raise MediaError(
                    "Source unavailable. Check that the link is public and hasn't expired."
                )
            yield url, response
            return
        finally:
            connection.close()
    raise MediaError("Too many redirects. Paste the final media link.")


IMAGE_KEYS = ("og:image:secure_url", "og:image", "og:image:url", "twitter:image")
MEDIA_KEYS = (
    "og:video:secure_url",
    "og:video:url",
    "og:video",
    "og:audio:secure_url",
    "og:audio:url",
    "og:audio",
)


class PageMedia(HTMLParser):
    def __init__(self):
        super().__init__()
        self.meta = {}

    def handle_starttag(self, tag, attrs):
        if tag == "meta":
            data = dict(attrs)
            key = (data.get("property") or data.get("name") or "").lower()
            if key in (*IMAGE_KEYS, *MEDIA_KEYS, "og:title") and data.get("content"):
                self.meta.setdefault(key, data["content"].strip())


def metadata(response):
    mime = response.headers.get_content_type()
    if mime not in TYPES:
        raise MediaError(
            "No supported media file here. Try a direct image, audio or video URL."
        )
    size = response.length
    if size is not None and size > (
        MAX_PHOTO if mime.startswith("image/") else MAX_MEDIA
    ):
        raise MediaError("This media exceeds the direct file size limit.")
    return mime, size


def inspect_file(url, photo=False, page=True):
    with fetch(url) as (final, response):
        if page and response.headers.get_content_type() == "text/html":
            parser = PageMedia()
            parser.feed(response.read(1_000_000).decode("utf-8", "ignore"))
            keys = IMAGE_KEYS if photo else MEDIA_KEYS
            target = next((parser.meta[k] for k in keys if parser.meta.get(k)), None)
            if not target:
                raise MediaError(
                    "No public preview image. Paste a direct photo link instead."
                    if photo
                    else "This page does not share a direct audio or video file. Try Photo or paste a direct media link."
                )
            result = inspect_file(urljoin(final, target), photo, page=False)
            if not photo and result["mime"].startswith("image/"):
                raise MediaError(
                    "This page only shares a preview. Choose Photo to save it."
                )
            result["title"] = (parser.meta.get("og:title") or result["title"])[:180]
            prefix = "Page preview · " if photo else "Page media · "
            result["channel"] = prefix + urlsplit(final).hostname
            return result

        mime, size = metadata(response)
        is_image = mime.startswith("image/")
        if photo and not is_image:
            raise MediaError(
                "Paste a photo link or a page with a public preview image."
            )
        parts = urlsplit(final)
        title = unquote(Path(parts.path).stem)[:180] or "Airtube"
        row = dict(
            id="original",
            photo=is_image,
            video=mime.startswith("video/"),
            audio=not is_image,
            ext=TYPES[mime],
            size=size,
            direct=True,
        )
        return dict(
            url=final,
            title=title,
            channel=parts.hostname,
            mime=mime,
            thumbnail=final if is_image else None,
            rows=[row],
        )


def image_matches(head, ext):
    return {
        "jpg": head.startswith(b"\xff\xd8\xff"),
        "png": head.startswith(b"\x89PNG\r\n\x1a\n"),
        "gif": head.startswith((b"GIF87a", b"GIF89a")),
        "webp": head[:4] == b"RIFF" and head[8:12] == b"WEBP",
        "avif": head[4:8] == b"ftyp" and head[8:12] in (b"avif", b"avis"),
    }.get(ext, False)


def save(url, directory, expected_type, progress):
    with fetch(url) as (_, response):
        mime, size = metadata(response)
        if mime != expected_type:
            raise MediaError("The source file changed. Refresh the link.")
        output = directory / ("media." + TYPES[mime])
        photo = mime.startswith("image/")
        limit = MAX_PHOTO if photo else MAX_MEDIA
        total = 0
        end = time.monotonic() + 3600
        with output.open("xb") as stream:
            while block := response.read(256 * 1024):
                if not total and photo and not image_matches(block, TYPES[mime]):
                    raise MediaError("The source did not return a valid image.")
                total += len(block)
                if total > limit or time.monotonic() > end:
                    raise MediaError("Direct download exceeded its size or time limit.")
                progress(
                    dict(
                        downloaded_bytes=total,
                        total_bytes=size,
                        info_dict={"format_id": "original"},
                    )
                )
                stream.write(block)
        if total == 0 or (size is not None and total != size):
            raise MediaError("Incomplete file. Refresh the source link.")
        return output
