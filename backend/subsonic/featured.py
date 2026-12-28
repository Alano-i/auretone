"""Apple Music's official playlists for OpenSubsonic clients: top songs charts and a mix of curated playlists.

A client asks for all playlists at once, song counts included, which takes dozens of catalog requests. So everything is
kept here for hours and renewed in the background; a request only waits for what has never been loaded or is very old.
"""

from __future__ import annotations

import logging
import re
import threading
import time
import unicodedata
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from backend.apple.amp_client import AmpCatalogClient

logger = logging.getLogger(__name__)

CHART_SIZE = 50
# How many official playlists each discover category contributes; a category that falls short is topped up by the others.
CURATED_MIX = (("featured", 7), ("mandopop", 4), ("western", 4), ("jpop_kpop", 4))
CURATED_SIZE = sum(count for _, count in CURATED_MIX)
FRESH_SECS = 6 * 3600.0
PARTIAL_FRESH_SECS = 300.0  # a list assembled while part of the catalog was unreachable is worth an early retry
MAX_STALE_SECS = 24 * 3600.0
MAX_SLOTS = 256
WARM_WORKERS = 6
VIDEO_RE = re.compile(r"影片|视频|視頻|ビデオ|\bvideos?\b", re.IGNORECASE)  # these hold music videos, not songs
EDITION_RE = re.compile(r"(?:19|20)\d{2}\s*年?(?:度最佳|度精選|度精选)?|\W+|_")


@dataclass
class Slot:
    """One cached catalog answer. A failed renewal keeps the previous value."""

    value: Any = None
    loaded_at: float = 0.0
    fresh_until: float = 0.0
    changed_at: float = 0.0
    error: Exception | None = None
    pending: Future[None] | None = None

    @property
    def missing(self) -> bool:
        """Apple answered that there is no such thing."""
        return self.value is None and self.loaded_at > 0


def _series(name: str) -> tuple[str, int]:
    """Split a name into its series and year, e.g. "A-List：流行樂 2026" or "今日热门：2026 年度最佳". No year sorts last."""
    name = unicodedata.normalize("NFKC", name)
    year = re.search(r"(?:19|20)\d{2}", name)
    return EDITION_RE.sub("", name).lower() or name, int(year.group()) if year else 9999


def mix_playlists(groups: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Pick official playlists of every category: no duplicates, and only the current edition of a yearly series."""
    official = {
        category: [p for p in groups.get(category, []) if p["is_apple_music"] and not VIDEO_RE.search(p["name"])]
        for category, _ in CURATED_MIX
    }
    newest: dict[str, dict[str, Any]] = {}
    for playlist in (p for playlists in official.values() for p in playlists):
        series, year = _series(playlist["name"])
        if series not in newest or year > _series(newest[series]["name"])[1]:
            newest[series] = playlist

    picked: dict[str, list[dict[str, Any]]] = {category: [] for category in official}
    taken: set[str] = set()
    for quotas in (dict(CURATED_MIX), dict.fromkeys(official, CURATED_SIZE)):  # the second round fills what is left
        for category, playlists in official.items():
            for playlist in playlists:
                series = _series(playlist["name"])[0]
                if len(picked[category]) >= quotas[category] or len(taken) >= CURATED_SIZE:
                    break
                if series not in taken:
                    taken.add(series)
                    picked[category].append(newest[series])
    return [playlist for playlists in picked.values() for playlist in playlists]


class OfficialPlaylists:
    def __init__(self, amp: AmpCatalogClient) -> None:
        self.amp = amp
        self._slots: OrderedDict[tuple[str, ...], Slot] = OrderedDict()
        self._lock = threading.Lock()
        self.stopped = False  # queued background requests are dropped, so that the process can exit
        self._pool = ThreadPoolExecutor(max_workers=WARM_WORKERS, thread_name_prefix="subsonic-playlists")

    # ---- cache ------------------------------------------------------------

    def _slot(self, key: tuple[str, ...], load: Callable[[], tuple[Any, float]]) -> Slot:
        """The cache slot of ``key``, with a renewal under way unless its value is fresh."""
        with self._lock:
            slot = self._slots.setdefault(key, Slot())
            self._slots.move_to_end(key)
            if time.time() >= slot.fresh_until and slot.pending is None:
                slot.pending = self._pool.submit(self._renew, slot, key, load)
            idle = [k for k, s in self._slots.items() if s.pending is None]
            for old in idle[: max(0, len(self._slots) - MAX_SLOTS)]:
                del self._slots[old]
        return slot

    def _renew(self, slot: Slot, key: tuple[str, ...], load: Callable[[], tuple[Any, float]]) -> None:
        try:
            if self.stopped:
                raise RuntimeError("shutting down")
            value, ttl = load()
        except Exception as exc:
            logger.warning("Loading Apple playlists %s failed: %s", key, exc)
            with self._lock:
                slot.error, slot.pending = exc, None
            return
        now = time.time()
        with self._lock:
            if value != slot.value:
                slot.value, slot.changed_at = value, now
            slot.loaded_at, slot.fresh_until, slot.error, slot.pending = now, now + ttl, None, None

    @staticmethod
    def _settle(slot: Slot, deadline: float) -> Slot:
        """Wait for a slot that has nothing presentable yet, but not beyond the deadline (monotonic time)."""
        pending = slot.pending
        if pending and (slot.value is None or time.time() - slot.loaded_at > MAX_STALE_SECS):
            try:
                pending.result(max(0.0, deadline - time.monotonic()))
            except TimeoutError:
                pass  # the renewal goes on, and the next request finds its result
        return slot

    # ---- catalog content --------------------------------------------------

    def _chart_slot(self, sf: str, lang: str) -> Slot:
        return self._slot(("chart", sf, lang), lambda: (self.amp.charts(sf, lang, CHART_SIZE)["songs"][:CHART_SIZE], FRESH_SECS))

    def _curated_slot(self, sf: str, lang: str) -> Slot:
        def _load() -> tuple[list[dict[str, Any]], float]:
            categories = [category for category, _ in CURATED_MIX]
            with ThreadPoolExecutor(max_workers=len(categories)) as pool:
                pages = list(pool.map(lambda c: self.amp.discover_catalog(c, sf, lang), categories))
            playlists = mix_playlists({page["category"]: page["playlists"] for page in pages})
            warning = next((page["warning"] for page in pages if page["warning"]), "")
            if warning and not playlists:
                raise RuntimeError(warning)
            return playlists, PARTIAL_FRESH_SECS if warning else FRESH_SECS

        return self._slot(("curated", sf, lang), _load)

    def _detail_slot(self, sf: str, playlist_id: str, lang: str) -> Slot:
        return self._slot(("detail", sf, playlist_id, lang), lambda: (self.amp.playlist_detail(playlist_id, sf, lang), FRESH_SECS))

    def chart(self, sf: str, lang: str, deadline: float) -> Slot:
        """Slot of a storefront's top songs; its value is None if they could not be loaded in time."""
        return self._settle(self._chart_slot(sf, lang), deadline)

    def detail(self, sf: str, playlist_id: str, lang: str, deadline: float) -> Slot:
        """Slot of a playlist with its ``tracks``; its value is None if it does not exist or could not be loaded in time."""
        return self._settle(self._detail_slot(sf, playlist_id, lang), deadline)

    def overview(
        self, chart_sfs: Iterable[str], sf: str, lang: str, deadline: float
    ) -> tuple[list[tuple[str, Slot]], list[tuple[dict[str, Any], Slot]]]:
        """Return ([(storefront, chart slot)], [(playlist, detail slot)]).

        Playlists are listed even while their details are still loading. Those known to have no songs, such as Apple's
        music video playlists, are left out.
        """
        charts = [(chart_sf, self._chart_slot(chart_sf, lang)) for chart_sf in chart_sfs]
        listed = self._settle(self._curated_slot(sf, lang), deadline).value or []
        curated = [(playlist, self._detail_slot(sf, playlist["playlist_id"], lang)) for playlist in listed]
        for _, slot in (*charts, *curated):
            self._settle(slot, deadline)
        return charts, [(p, slot) for p, slot in curated if not slot.missing and (slot.value is None or slot.value["tracks"])]

    def warm(self, chart_sfs: Iterable[str], sf: str, lang: str) -> None:
        """Load everything ``overview`` needs without making anyone wait."""
        threading.Thread(
            target=self.overview, args=(list(chart_sfs), sf, lang, time.monotonic() + 60), name="subsonic-warm", daemon=True
        ).start()
