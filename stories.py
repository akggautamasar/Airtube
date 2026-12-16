"""Single Instagram Story lookup for the private Airtube worker."""

import re
from urllib.parse import urlsplit
from urllib.request import Request

from yt_dlp import YoutubeDL
from yt_dlp.cookies import YoutubeDLCookieJar
from yt_dlp.extractor.instagram import InstagramStoryIE
from yt_dlp.utils import ExtractorError, YoutubeDLError

import media

HOSTS = {"instagram.com", "www.instagram.com", "m.instagram.com"}
PATH = re.compile(
    r"/stories/(?!highlights/)([A-Za-z0-9_][A-Za-z0-9_.]{0,29})/([0-9]{1,24})/?",
    re.IGNORECASE,
)
GUIDE = "Open one active Instagram Story, tap Share → Copy link and paste the full /stories/username/number/ link."


def canonical(parts):
    match = PATH.fullmatch(parts.path)
    if parts.netloc.lower() in HOSTS and match:
        return "https://www.instagram.com/stories/{}/{}/".format(*match.groups())


def session_state(session):
    if not session.is_file():
        return "missing"
    jar = YoutubeDLCookieJar()
    try:
        jar.load(str(session))
    except (OSError, ValueError):
        return "invalid"
    state = "invalid"
    for cookie in jar:
        if (
            cookie.name == "sessionid"
            and cookie.value
            and cookie.path == "/"
            and cookie.domain.lstrip(".") in ("instagram.com", "www.instagram.com")
        ):
            if not cookie.is_expired():
                return "saved"
            state = "expired"
    return state


def failure(exc, session):
    code = getattr(getattr(exc, "cause", None), "status", None)
    if code == 429:
        return "Instagram is limiting requests. Wait before retrying."
    if isinstance(exc, (TimeoutError, ConnectionError)) or code in (500, 502, 503, 504):
        return "Instagram did not respond normally. Try again later."
    if code == 404:
        return "Instagram could not find this Story. Copy a fresh link from an active Story."
    state = session_state(session)
    if state == "saved":
        return (
            "An Instagram session is saved, but Instagram did not return this Story. "
            "Check the link in the same account, then refresh the Instagram session in Airtube settings if needed."
        )
    reason = {
        "missing": "No Instagram session is saved.",
        "invalid": "The saved Instagram session is incomplete.",
        "expired": "The saved Instagram session has expired.",
    }[state]
    return f"Story lookup failed. {reason} Open Airtube settings → Instagram session and save a fresh export."


def share_headers(session):
    # Only called for a fixed, first-party HTTPS origin. Never for CDN downloads.
    headers = {"User-Agent": "Mozilla/5.0", "Accept": "text/html"}
    if session.is_file():
        jar = YoutubeDLCookieJar()
        jar.load(str(session))
        jar.clear_expired_cookies()
        request = Request("https://www.instagram.com/share/")
        jar.add_cookie_header(request)
        if cookie := request.get_header("Cookie"):
            headers["Cookie"] = cookie
    return headers


class SingleStory(InstagramStoryIE):
    # The pinned yt-dlp extractor filters photos out and resolves the whole reel.
    # Intercept items before that filter. Never select a neighbour by position.
    item = None

    def _extract_product(self, product):
        key = str(product.get("pk") or product.get("id") or "").split("_")[0]
        if key == self.wanted:
            self.item = product
        return {}


def lookup(url, session):
    username, key = PATH.fullmatch(urlsplit(url).path).groups()
    with YoutubeDL(
        {
            "quiet": True,
            "no_warnings": True,
            "cachedir": False,
            "socket_timeout": 12,
            "retries": 1,
        }
    ) as client:
        if session.is_file():
            client.cookiejar.load(str(session))
            client.cookiejar.clear_expired_cookies()
        extractor = SingleStory(client)
        extractor.wanted = key
        try:
            extractor.extract(url)
        except (
            ExtractorError,
            YoutubeDLError,
            KeyError,
            TypeError,
            AttributeError,
            ValueError,
            OSError,
        ) as exc:
            raise media.MediaError(failure(exc, session)) from None
        item = extractor.item
        if (
            not item
            or str((item.get("user") or {}).get("username") or username).lower()
            != username.lower()
        ):
            raise media.MediaError("This Story is unavailable or expired. " + GUIDE)
        return item


def dimensions(row):
    return tuple(
        n if type(n) is int and 0 < n <= 16384 else 0
        for n in (row.get("width"), row.get("height"))
    )


def inspect(url, session, photo=False):
    item = lookup(url, session)
    user, key = PATH.fullmatch(urlsplit(url).path).groups()
    is_video = (
        str(item.get("media_type")) == "2"
        or bool(item.get("video_versions"))
        or item.get("is_video") is True
    )
    if photo and is_video:
        raise media.MediaError(
            "This Story is a video. Use Paste link or send the link without /photo."
        )
    if is_video:
        versions = item.get("video_versions")
    elif str(item.get("media_type")) == "1":
        versions = (item.get("image_versions2") or {}).get("candidates")
    else:
        versions = []
    candidates = []
    for row in versions or []:
        if not isinstance(row, dict) or not isinstance(row.get("url"), str):
            continue
        parts = urlsplit(row["url"])
        if parts.scheme == "https" and parts.netloc.endswith(
            (".cdninstagram.com", ".fbcdn.net")
        ):
            w, h = dimensions(row)
            candidates.append((w * h, row))
    for _, row in sorted(candidates, key=lambda pair: pair[0], reverse=True)[:3]:
        try:
            info = media.inspect_file(row["url"], not is_video, page=False)
        except (media.MediaError, OSError):
            continue
        if not info["mime"].startswith("video/" if is_video else "image/"):
            continue
        width, height = dimensions(row)
        info["rows"][0].update(width=width or None, height=height or None)
        # Keep expiring CDN addresses out of responses and Telegram captions.
        info.update(title=f"Story by {user} · {key}", channel=user, thumbnail=None)
        return info
    raise media.MediaError(
        "No accessible photo or video for this Story. Check that it is still active."
    )
