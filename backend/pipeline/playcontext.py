"""What each user is listening through: the song lists shown to them lately, kept in memory only."""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Hashable, Iterable

CONTEXTS_PER_USER = 200
CONTEXT_TTL_SECS = 30 * 60.0
CONTEXT_SONGS = 500
CONTEXT_KINDS = ("album", "playlist")


class RecentKeys:
    """Remembers keys for a while, to do something only once in that time."""

    def __init__(self, ttl: float, size: int = 2000) -> None:
        self.ttl = ttl
        self.size = size
        self._seen: OrderedDict[Hashable, float] = OrderedDict()
        self._lock = threading.Lock()

    def add(self, key: Hashable) -> bool:
        """False if the key was added within the last ``ttl`` seconds."""
        now = time.monotonic()
        with self._lock:
            if key in self._seen and now - self._seen[key] < self.ttl:
                return False
            self._seen[key] = now
            self._seen.move_to_end(key)
            while len(self._seen) > self.size:
                self._seen.popitem(last=False)
            return True

    def contains(self, key: Hashable) -> bool:
        """True if the key was added within the last ``ttl`` seconds."""
        now = time.monotonic()
        with self._lock:
            ts = self._seen.get(key)
            return ts is not None and now - ts < self.ttl

    def discard(self, key: Hashable) -> None:
        with self._lock:
            self._seen.pop(key, None)


@dataclass(eq=False)
class PlayContext:
    kind: str
    key: str
    song_ids: list[str]  # "trk_…" or "am-song-…", in playing order
    aliases: list[frozenset[str]]  # per song: its ID and "isrc:…"
    album_id: str = ""  # Apple's, for catalog albums
    storefront: str = ""
    used_at: float = field(default_factory=time.monotonic)


class PlayContexts:
    def __init__(self) -> None:
        self._users: dict[str, OrderedDict[str, PlayContext]] = {}
        self._lock = threading.Lock()

    def remember(
        self, user_id: str, kind: str, key: str, songs: Iterable[dict[str, Any]], *, album_id: str = "", storefront: str = ""
    ) -> None:
        """``songs`` are OpenSubsonic song objects, or anything else with an ``id`` and optionally an ``isrc``."""
        ids: list[str] = []
        aliases: list[frozenset[str]] = []
        for song in songs:
            isrc = song.get("isrc") or []
            codes = [isrc] if isinstance(isrc, str) else isrc
            ids.append(str(song["id"]))
            aliases.append(frozenset([ids[-1], *(f"isrc:{code.upper()}" for code in codes)]))
            if len(ids) >= CONTEXT_SONGS:
                break
        if not ids:
            return
        context = PlayContext(kind, key, ids, aliases, album_id, storefront)
        with self._lock:
            mine = self._users.setdefault(user_id, OrderedDict())
            mine[key] = context
            mine.move_to_end(key)
            while len(mine) > CONTEXTS_PER_USER:
                mine.popitem(last=False)

    def find(self, user_id: str, aliases: Iterable[str], *, kind: str = "") -> tuple[PlayContext, int] | None:
        """The list the user most recently opened or played from that has the song, and the song's position in it."""
        wanted = set(aliases)
        now = time.monotonic()
        with self._lock:
            mine = self._users.get(user_id, OrderedDict())
            for key in [k for k, c in mine.items() if now - c.used_at > CONTEXT_TTL_SECS]:
                del mine[key]
            for context in reversed(mine.values()):
                if kind and context.kind != kind:
                    continue
                index = next((i for i, names in enumerate(context.aliases) if not wanted.isdisjoint(names)), None)
                if index is not None:
                    context.used_at = now
                    mine.move_to_end(context.key)
                    return context, index
        return None
