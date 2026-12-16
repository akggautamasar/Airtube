"""Inline navigation for the private Airtube chat. Only opaque IDs go in callbacks."""

import hashlib
import json
import secrets
import time
from dataclasses import dataclass

import telegram_media as tm
from music import SOURCES, Preferences

PAGE = 8


@dataclass
class Navigation:
    data: str
    message_id: int | None


def button(label, data):
    return {"text": label, "callback_data": "music:" + data}


def label(track, position):
    seconds = int(track.get("duration") or 0)
    length = f"{seconds // 60}:{seconds % 60:02} · " if seconds else ""
    title = " ".join(track["title"].split())
    creator = " ".join(track.get("creator", "").split())
    name = title if len(title) <= 38 else title[:37] + "…"
    artist = (
        (" — " + creator[:22])
        if creator and creator.lower() not in title.lower()
        else ""
    )
    tag = {
        "YouTube": "YT",
        "YouTube Music": "YTM",
        "JioSaavn": "Jio",
        "SoundCloud": "SC",
        "Bilibili": "Bili",
        "Niconico": "Nico",
        "Wikimedia Commons": "Wiki",
        "Internet Archive": "Archive",
        "Audius": "Audius",
    }.get(track.get("source"), "")
    if track.get("restricted"):
        tag += " ↗"
    elif track.get("quality"):
        tag += " " + track["quality"]
    return f"{position}. {tag} · {length}{name}{artist}"[:70]


def list_key(name):
    # Telegram limits callback data to 64 bytes. Resolve live names again on tap.
    return hashlib.blake2s(name.encode(), digest_size=8).hexdigest()


class MusicBot:
    def init_music(self):
        self.settings = Preferences()
        self.pages = {}
        self.current_page = None

    def music_url(self):
        return {"text": "↗ Open music player", "url": self.public_url + "/music"}

    def show_menu(self, text, rows, message_id=None, image=None):
        payload = {
            "chat_id": self.owner,
            "text": text,
            "reply_markup": {"inline_keyboard": rows},
        }
        if message_id:
            if self.optional(
                "editMessageText", json={**payload, "message_id": message_id}
            ):
                return
        if image and self.settings.thumbnails and (cover := tm.preview(image)):
            if self.optional(
                "sendPhoto",
                data={
                    "chat_id": str(self.owner),
                    "caption": text[:1000],
                    "reply_markup": json.dumps(payload["reply_markup"]),
                },
                files={"photo": cover},
            ):
                return
        self.call(
            "sendMessage",
            json={**payload, "link_preview_options": {"is_disabled": True}},
        )

    def menu(self, tab="home", message_id=None):
        prefs = self.settings
        audio = prefs.mode == "audio"
        mode = "Audio" if audio else "Choose quality"
        back = [button("‹ Main menu", "home")]
        if tab == "settings":
            text = (
                "Playback settings\n\nAudio sends a song when you tap a result. "
                "Choose quality opens video and audio options. Pasted links always show formats."
            )
            rows = [
                [
                    button(("✓ " if audio else "") + "🎧 Audio", "mode:audio"),
                    button(
                        ("" if audio else "✓ ") + "🎬 Choose quality", "mode:choose"
                    ),
                ],
                [
                    button(
                        "Thumbnails · " + ("On" if prefs.thumbnails else "Off"),
                        "toggle",
                    )
                ],
                [button("Search source · " + prefs.source, "sources")],
                back,
            ]
        elif tab == "sources":
            text = "Search source\n\nAll mixes JioSaavn, YouTube and SoundCloud. Select one source to search it alone. Try Internet Archive for FLAC, Audius for artist downloads and Commons for open recordings."
            buttons = [
                button(("✓ " if source == prefs.source else "") + source, f"source:{i}")
                for i, source in enumerate(SOURCES)
            ]
            rows = (
                [buttons[:1]]
                + [buttons[i : i + 2] for i in range(1, len(buttons), 2)]
                + [[button("‹ Settings", "settings")]]
            )
        elif tab == "search":
            text = (
                f"Search · {prefs.source}\n\nSend a song, artist or video name, like Saiyaara. Tap a result to "
                + ("get audio." if audio else "choose a format.")
            )
            rows = [[button("Change source", "sources")], back]
        else:
            text = (
                "Airtube  •  Music & video\n\nType a song, artist or video title to search. "
                "Paste a link to see available formats.\n\n"
                + mode
                + "  ·  "
                + prefs.source
            )
            rows = [
                [button("🔎 Search", "search"), button("♡ Liked songs", "liked")],
                [button("⚙ Settings", "settings"), button("🎚 Sources", "sources")],
                [button("Playlists", "playlists"), button("Recent files", "recent")],
                [button("Help", "help")],
                [self.music_url()],
            ]
        self.show_menu(text, rows, message_id)

    def search_tracks(self, query, source=None, mode=None):
        query = " ".join(query.split())
        if not query:
            return self.menu("search")
        if len(query) > 150:
            return self.say("Shorten your search to 150 characters.")
        source = source or self.settings.source
        self.optional(
            "sendChatAction", json={"chat_id": self.owner, "action": "typing"}
        )
        data = self.request("/music/search", params={"q": query, "source": source})
        if self.cancelled:
            return
        failed = data.get("unavailable", [])
        if not data["tracks"]:
            message = "Source unavailable." if failed else "No results found."
            return self.show_menu(
                message + " Try a different title or source.",
                [[button("Change source", "sources")]],
            )
        title = f"🔎 {query}  ·  {source}"
        if failed:
            title += "\nUnavailable: " + ", ".join(failed)
        self.list_tracks(data["tracks"], title, mode)

    def list_tracks(self, tracks, title, mode=None):
        key = secrets.token_hex(6)
        self.pages[key] = (time.monotonic(), tracks, title, mode)
        if len(self.pages) > 12:
            self.pages.pop(next(iter(self.pages)))
        self.show_page(key, 0)

    def show_page(self, key, offset):
        created, tracks, title, override = self.pages[key]
        if not 0 <= offset < len(tracks):
            return
        self.current_page = (key, offset)
        self.results = tracks[offset : offset + PAGE]
        self.result_time = created
        rows = [
            [button(label(row, i + 1), f"play:{key}:{offset + i}")]
            for i, row in enumerate(self.results)
        ]
        nav = []
        if offset:
            nav.append(button("‹ Previous", f"page:{key}:{offset - PAGE}"))
        if offset + PAGE < len(tracks):
            nav.append(button("More tracks ›", f"page:{key}:{offset + PAGE}"))
        if nav:
            rows.append(nav)
        rows.append([button("Settings", "settings"), button("Sources", "sources")])
        mode = override or self.settings.mode
        subtitle = "Tap to get audio" if mode == "audio" else "Tap to choose quality"
        text = f"{title}\n{offset + 1}–{offset + len(self.results)} of {len(tracks)}  ·  {subtitle}"
        if any(r.get("restricted") for r in self.results):
            text += "\n↗ Restricted on JioSaavn. Tap to find a matching version on YouTube Music or YouTube."
        self.show_menu(text, rows, image=self.results[0].get("thumbnail"))

    def select_track(self, key, index, mode=None):
        created, tracks, _, override = self.pages[key]
        if time.monotonic() - created >= 900 or not 0 <= index < len(tracks):
            return self.say("These results expired. Search again.")
        url = tracks[index]["url"]
        selection = (key, index)
        if (mode or override or self.settings.mode) == "audio":
            return self.transfer(url, "/audio", origin=selection)
        return self.offer(url, origin=selection)

    def playlist_menu(self, offset=0, token="", message_id=None):
        library = self.request("/music/library")
        names = [name for name in library if name != "Liked songs"]
        if not names or offset >= len(names):
            return self.show_menu(
                "Create a playlist in the player or send /newlist followed by a name.",
                [[self.music_url()]],
            )
        rows = []
        for name in names[offset : offset + PAGE]:
            target = (
                f"add:{list_key(name)}:{token}" if token else f"list:{list_key(name)}"
            )
            rows.append([button(f"{name} · {len(library[name])}", target)])
        nav = []
        if offset:
            nav.append(button("‹ Previous", f"lists:{offset - PAGE}:{token}"))
        if offset + PAGE < len(names):
            nav.append(button("More ›", f"lists:{offset + PAGE}:{token}"))
        if nav:
            rows.append(nav)
        rows.append([self.music_url()])
        self.show_menu(
            "Add to playlist" if token else "Your playlists", rows, message_id
        )

    def navigate(self, event):
        task, _, arg = event.data.partition(":")
        mid = event.message_id
        if task in ("home", "settings", "sources", "search"):
            return self.menu(task, mid)
        if task in ("recent", "help"):
            return self.handle("/" + task)
        if task == "playlists":
            return self.playlist_menu()
        if task == "lists":
            offset, _, token = arg.partition(":")
            if offset.isdigit() and int(offset) <= 50:
                return self.playlist_menu(int(offset), token, mid)
        if task in ("list", "add"):
            key, _, token = arg.partition(":")
            library = self.request("/music/library")
            name = next((n for n in library if list_key(n) == key), None)
            if not name:
                return self.say("Playlist unavailable. Try /playlists.")
            if task == "list":
                if library[name]:
                    return self.list_tracks(library[name], "♫ " + name)
                return self.say(
                    "Empty playlist. Tap + Playlist under a song to add it."
                )
            item = self.actions.get(token)
            if item and time.monotonic() - item[1] < 3600 and item[2].track:
                self.request(
                    "/music/library",
                    "POST",
                    json={"action": "add", "name": name, "track": item[2].track},
                )
                return self.say("Saved to " + name + ".")
        if task == "liked":
            tracks = self.request("/music/library")["Liked songs"]
            if tracks:
                return self.list_tracks(tracks, "♡ Liked songs")
            return self.say(
                "No likes yet. Tap ♡ Like under a song or in the web player."
            )
        if task in ("toggle", "source", "mode"):
            prefs = self.settings.model_copy()
            if task == "toggle":
                prefs.thumbnails = not prefs.thumbnails
            elif task == "mode" and arg in ("choose", "audio"):
                prefs.mode = arg
            elif task == "source" and arg.isdigit() and int(arg) < len(SOURCES):
                prefs.source = SOURCES[int(arg)]
            else:
                return
            if prefs == self.settings:
                return
            self.request("/music/settings", "PUT", json=prefs.model_dump())
            self.settings = prefs
            return self.menu("settings", mid)
        if task == "alt":
            key, _, arg = arg.partition(":")
            index, _, source = arg.partition(":")
            page = self.pages.get(key)
            if (
                page
                and time.monotonic() - page[0] < 900
                and index.isdigit()
                and int(index) < len(page[1])
                and source in ("0", "1", "2")
            ):
                track = page[1][int(index)]
                query = track["title"] + " " + track.get("creator", "").split(",")[0]
                return self.search_tracks(
                    query.strip()[:150],
                    ("YouTube", "SoundCloud", "YouTube Music")[int(source)],
                    page[3],
                )
        if task in ("page", "play", "next"):
            key, _, index = arg.partition(":")
            page = self.pages.get(key)
            if (
                page
                and time.monotonic() - page[0] < 900
                and index.isdigit()
                and int(index) < len(page[1])
            ):
                if task == "page":
                    return self.show_page(key, int(index))
                return self.select_track(
                    key, int(index), "audio" if task == "next" else None
                )
        if task in ("video", "find", "like", "save"):
            item = self.actions.get(arg)
            if item and time.monotonic() - item[1] < 3600:
                card = item[2]
                if task == "video":
                    return self.offer(card.url, origin=card.origin)
                if task == "find":
                    query = card.scan["title"] + " " + (card.scan.get("channel") or "")
                    return self.search_tracks(query[:150], "YouTube", "choose")
                if card.track:
                    if task == "save":
                        return self.playlist_menu(token=arg)
                    self.request(
                        "/music/library",
                        "POST",
                        json={
                            "action": "add",
                            "name": "Liked songs",
                            "track": card.track,
                        },
                    )
                    return self.say("♥ Saved to Liked songs on Telegram and the web.")
        self.say("This button expired. Send the title again.")
