"""Build quality buttons from the exact available tracks, before downloading."""

import re
from dataclasses import dataclass


@dataclass
class Option:
    label: str
    choice: dict
    command: str = "/video"


def pixels(row):
    return min(row.get("width") or float("inf"), row.get("height") or float("inf"))


def compatible(row):
    return (row.get("codec") or "").lower().startswith(("avc", "h264")) and row.get(
        "range"
    ) in (None, "SDR")


def audio_track(rows):
    if not rows:
        return None
    preferred = rows[0].get("language")
    return next(
        (r for r in rows if r.get("ext") == "m4a" and r.get("language") == preferred),
        rows[0],
    )


def video_rows(scan):
    audio = audio_track([f for f in scan["formats"] if f["audio"] and not f["video"]])
    rows = [f for f in scan["formats"] if f["video"] and (f["audio"] or audio)]
    return rows or [f for f in scan["formats"] if f["video"]]


def choose(scan, command):
    rows = scan["formats"]
    sound = audio_track([f for f in rows if f["audio"] and not f["video"]])
    combined = [f for f in rows if f["video"] and f["audio"]]
    choice = {"scan": scan["scan"]}
    if command == "/audio":
        # Keep the default language. Prefer the highest advertised audio
        # bitrate, falling back to the native M4A preference on ties.
        tracks = [r for r in rows if r["audio"] and not r["video"]]
        chosen = (
            max(
                (r for r in tracks if r.get("language") == sound.get("language")),
                key=lambda r: (r.get("bitrate") or 0, r.get("ext") == "m4a"),
            )
            if sound
            else combined[0]
            if combined
            else None
        )
        if not chosen:
            raise ValueError("This file has no available audio track.")
        if chosen["video"]:
            choice["extract_audio"] = True
    elif rows[0].get("photo"):
        chosen = rows[0]
    else:
        video = video_rows(scan)
        if video:
            level = re.fullmatch(r"/(\d{3,4})", command)
            limit = (
                int(level[1])
                if level
                else float("inf")
                if command in ("/best", "/file")
                else 1080
            )
            eligible = [r for r in video if pixels(r) <= limit]

            # At each resolution prefer H.264 and smaller known source files.
            def rank(row):
                return (
                    pixels(row),
                    compatible(row) if command != "/best" else False,
                    -(row.get("size") or float("inf")),
                )

            chosen = max(eligible, key=rank) if eligible else min(video, key=pixels)
            if not chosen["audio"] and sound:
                choice["audio"] = sound["id"]
        elif sound:
            chosen = sound
        else:
            raise ValueError("No usable media here.")
    choice["primary"] = chosen["id"]
    return choice


def estimate(choice, scan):
    primary = next(r for r in scan["formats"] if r["id"] == choice["primary"])
    second = next((r for r in scan["formats"] if r["id"] == choice.get("audio")), None)
    if not primary.get("size") or (second and not second.get("size")):
        return ""
    return f" · ~{(primary['size'] + (second['size'] if second else 0)) / 1e6:.1f} MB"


def menu(scan):
    rows = scan["formats"]
    if rows[0].get("photo"):
        return [
            Option(
                "📷 Download photo" + estimate({"primary": rows[0]["id"]}, scan),
                {"scan": scan["scan"], "primary": rows[0]["id"]},
                "/photo",
            )
        ]
    available = video_rows(scan)
    levels = sorted({int(pixels(r)) for r in available if pixels(r) != float("inf")})
    options = []
    for level in levels:
        choice = choose(scan, "/" + str(level))
        primary = next(r for r in rows if r["id"] == choice["primary"])
        second = next((r for r in rows if r["id"] == choice.get("audio")), None)
        known_size = (primary.get("size") or 0) + ((second or {}).get("size") or 0)
        speed = (
            " · Large"
            if known_size > 49_000_000
            else " · Fast"
            if compatible(primary)
            else " · Original"
            if level > 1080
            else " · Convert"
        )
        options.append(
            Option(
                f"🎬 {level}p{speed}" + estimate(choice, scan),
                choice,
                "/best" if level > 1080 else "/video",
            )
        )
    if available and not levels:
        options.append(Option("🎬 Video", choose(scan, "/video")))
    if any(r["audio"] for r in rows):
        choice = choose(scan, "/audio")
        options.append(
            Option("🎵 Audio only" + estimate(choice, scan), choice, "/audio")
        )
    if not available and rows[0].get("ext") in ("flac", "wav"):
        options.append(
            Option(
                "📎 Original " + rows[0]["ext"].upper(), choose(scan, "/file"), "/file"
            )
        )
    if available:
        choice = choose(scan, "/file")
        options.append(
            Option("📎 Original file" + estimate(choice, scan), choice, "/file")
        )
    return options


def cache_key(url, scan, choice, command):
    # Source URL stays internal. IDs distinguish codecs and audio languages.
    return (
        url,
        choice["primary"],
        choice.get("audio", ""),
        bool(choice.get("extract_audio")),
        command == "/file",
        command == "/best",
    )
