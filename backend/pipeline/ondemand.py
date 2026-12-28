"""On-demand engine: play any Apple Music song by fetching it losslessly into the library first.

Shared by the WebUI and the OpenSubsonic API. Concurrent requests for one song (several clients, or one player opening
several HTTP ranges) trigger a single download and all receive the same library track.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Any, Callable, Hashable, TypeVar

from backend.apple.account_pool import AccountPool
from backend.apple.amp_client import AmpCatalogClient, AmpHttpError
from backend.apple.storefronts import normalize_storefront
from backend.config import AuretoneConfig
from backend.db import Database
from backend.pipeline.lyrics import resolve_music_file
from backend.pipeline.matcher import match_library_tracks
from backend.workers.queue import JobQueueWorker

logger = logging.getLogger(__name__)
T = TypeVar("T")

MAX_PARALLEL_FETCHES = 3  # a client caching a whole playlist must not start dozens of Hiro processes
MAX_WAITING_REQUESTS = 64
SONG_CACHE_SIZE = 5000
FALLBACK_STOREFRONTS = ("TW", "HK", "US", "JP", "CN")
FORBIDDEN_MESSAGE = "仅管理员或已授权成员可点播库外歌曲"


class OnDemandError(Exception):
    def __init__(self, code: str, message: str, status: int) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class SingleFlight:
    """Runs at most one call per key at a time; callers arriving meanwhile wait for and share its outcome."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._inflight: dict[Hashable, Future[Any]] = {}

    def run(self, key: Hashable, fn: Callable[[], T], *, timeout: float | None = None) -> T:
        with self._lock:
            future = self._inflight.get(key)
            leading = future is None
            if future is None:
                future = self._inflight[key] = Future()
        if not leading:
            return future.result(timeout)
        try:
            result = fn()
        except BaseException as exc:
            self._release(key)  # before publishing, so a waiter that retries starts a fresh attempt
            future.set_exception(exc)
            raise
        self._release(key)
        future.set_result(result)
        return result

    def _release(self, key: Hashable) -> None:
        with self._lock:
            del self._inflight[key]


class OnDemandStreamService:
    def __init__(
        self,
        db: Database,
        cfg: AuretoneConfig,
        pool: AccountPool,
        amp: AmpCatalogClient,
        queue: JobQueueWorker,
    ) -> None:
        self.db = db
        self.cfg = cfg
        self.pool = pool
        self.amp = amp
        self.queue = queue
        self._flights = SingleFlight()
        self._slots = threading.BoundedSemaphore(MAX_PARALLEL_FETCHES)
        # Waiting requests get their own threads: they must not use up the pool that serves the rest of the app.
        self._executor = ThreadPoolExecutor(max_workers=MAX_WAITING_REQUESTS, thread_name_prefix="ondemand")
        self._songs: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
        self._songs_lock = threading.Lock()

    # ---- catalog metadata -------------------------------------------------

    def metadata_lang(self) -> str:
        return str(self.queue.current_settings().get("metadata_lang") or self.cfg.default_metadata_lang)

    def remember_songs(self, songs: list[dict[str, Any]]) -> None:
        """Keep catalog songs shown to clients, so playing one needs no further lookup of its ID and storefront."""
        with self._songs_lock:
            for song in songs:
                key = (song["apple_song_id"], song["lang"])
                self._songs[key] = song
                self._songs.move_to_end(key)
            while len(self._songs) > SONG_CACHE_SIZE:
                self._songs.popitem(last=False)

    def lookup_song(self, adam_id: str, storefront: str = "") -> dict[str, Any]:
        """Catalog metadata of a song, trying every plausible storefront."""
        lang = self.metadata_lang()
        with self._songs_lock:
            known = self._songs.get((adam_id, lang))
        if known:
            return known
        candidates = [normalize_storefront(storefront), self.pool.default_storefront()]
        candidates += [acc["storefront"] for acc in self.pool.list_accounts()]
        for sf in dict.fromkeys(c for c in (*candidates, *FALLBACK_STOREFRONTS) if c):
            try:
                song = self.amp.lookup_song(adam_id, sf, lang)
            except Exception as exc:
                logger.warning("Apple lookup of song %s in %s failed: %s", adam_id, sf, exc)
                if isinstance(exc, AmpHttpError) and exc.status < 500 and exc.status != 429:
                    continue  # this storefront rejects the ID; another one may know it
                raise OnDemandError("apple_catalog_error", "Apple Music 目录暂时不可用，请稍后再试", 502) from exc
            if song:
                self.remember_songs([song])
                return song
        raise OnDemandError("not_found", "在 Apple Music 目录中找不到该曲目", 404)

    # ---- public entry points ----------------------------------------------

    @staticmethod
    def is_allowed(user: dict[str, Any]) -> bool:
        return bool(user.get("effective_can_ondemand_download"))

    def find_local(self, song: dict[str, Any]) -> dict[str, Any] | None:
        """The library track for a catalog song, provided its audio file really exists."""
        return match_library_tracks(self.db, [song], accept=self._has_file)[0]

    def resolve_and_fetch_song(
        self,
        adam_id: str,
        *,
        storefront: str = "",
        user: dict[str, Any],
        meta_hint: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return the local `tracks` row for an Apple Music song, downloading it into the library if needed.

        ``meta_hint`` ends up in the file's tags, so it must come from the catalog client, never from a request.
        """
        return self.fetch(adam_id, storefront=storefront, user=user, meta_hint=meta_hint)[0]

    async def fetch_async(self, adam_id: str, *, storefront: str = "", user: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """``fetch`` for async endpoints; local hits and permission checks bypass the download executor."""
        clean_id, local, resolved_song = await asyncio.to_thread(
            self._fast_check, adam_id, storefront=storefront, user=user
        )
        if local:
            return local, False
        call = self._executor.submit(
            self._fetch_remote, clean_id, storefront=storefront, user=user, meta_hint=resolved_song
        )
        return await asyncio.wrap_future(call)

    def fetch(
        self,
        adam_id: str,
        *,
        storefront: str = "",
        user: dict[str, Any],
        meta_hint: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Return (track row, whether it had to be downloaded)."""
        clean_id, local, resolved_song = self._fast_check(
            adam_id, storefront=storefront, user=user, meta_hint=meta_hint
        )
        if local:
            return local, False
        return self._fetch_remote(clean_id, storefront=storefront, user=user, meta_hint=resolved_song)

    def _fast_check(
        self,
        adam_id: str,
        *,
        storefront: str = "",
        user: dict[str, Any],
        meta_hint: dict[str, Any] | None = None,
    ) -> tuple[str, dict[str, Any] | None, dict[str, Any] | None]:
        clean_id = str(adam_id or "").strip()
        if not re.fullmatch(r"[0-9]{1,20}", clean_id):
            raise OnDemandError("invalid_song_id", "无效的 Apple Music 曲目 ID", 400)
        local = self.find_local({"apple_song_id": clean_id})
        if local:
            return clean_id, local, None

        try:
            song = meta_hint or self.lookup_song(clean_id, storefront)
        except OnDemandError:
            if not self.is_allowed(user):
                raise OnDemandError("ondemand_forbidden", FORBIDDEN_MESSAGE, 403)
            raise

        local = self.find_local(song)
        if local:
            return clean_id, local, song
        if not self.is_allowed(user):
            raise OnDemandError("ondemand_forbidden", FORBIDDEN_MESSAGE, 403)
        return clean_id, None, song

    def _fetch_remote(
        self,
        adam_id: str,
        *,
        storefront: str = "",
        user: dict[str, Any],
        meta_hint: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        # Longer than any single download can take, so waiting requests cannot hang forever.
        timeout = self.cfg.job_timeout_secs * 3 + 600
        try:
            return self._flights.run(
                ("song", adam_id), lambda: self._fetch_song(adam_id, storefront, user, meta_hint, timeout), timeout=timeout
            )
        except FutureTimeout as exc:
            raise OnDemandError("fetch_timeout", "等待无损音频获取超时，请稍后重试", 504) from exc

    # ---- download ---------------------------------------------------------

    def _has_file(self, row: dict[str, Any]) -> bool:
        return resolve_music_file(self.cfg.music_dir, row["file_path"]) is not None

    def _fetch_song(
        self, adam_id: str, storefront: str, user: dict[str, Any], meta_hint: dict[str, Any] | None, timeout: float
    ) -> tuple[dict[str, Any], bool]:
        song = meta_hint or self.lookup_song(adam_id, storefront)
        # Different Apple IDs can be the same recording (other storefront or album edition): share by ISRC as well.
        return self._flights.run(("isrc", song.get("isrc") or adam_id), lambda: self._download(song, user), timeout=timeout)

    def _download(self, song: dict[str, Any], user: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        with self._slots:
            local = self.find_local(song)
            if local:
                return local, False
            if not self.pool.select_candidates():
                raise OnDemandError(
                    "no_account", "没有可用的已登录 Apple Music 账号（请检查账号登录状态、日配额或冷却状态）", 503
                )
            payload = {**song, "source": "ondemand"}
            stale = match_library_tracks(self.db, [song])[0]
            if stale:  # indexed, but its file is gone: take over the row so favorites and playlists survive
                payload["replace_track_id"] = stale["id"]

            # Inserted as already running, so the background dispatcher never picks it up. If the process dies
            # midway, the queue's restart recovery finishes it as a normal job.
            job_id = f"job_{uuid.uuid4().hex[:16]}"
            now = int(time.time())
            with self.db.write() as conn:
                conn.execute(
                    "INSERT INTO jobs (id, kind, status, priority, created_by_user_id, payload_json, scheduled_at, "
                    "started_at, created_at, updated_at) VALUES (?, 'ondemand', 'running', 0, ?, ?, ?, ?, ?, ?)",
                    (job_id, user["id"], json.dumps(payload, ensure_ascii=False), now, now, now, now),
                )
            outcome = self.queue.process_job(job_id)

        if outcome.get("ok"):
            with self.db.read() as conn:
                row = conn.execute("SELECT * FROM tracks WHERE id = ?", (outcome["track_id"],)).fetchone()
            if row and self._has_file(dict(row)):
                return dict(row), outcome["action"] != "skipped_duplicate"
        logger.warning("On-demand fetch of Apple song %s failed: %s", song["apple_song_id"], outcome.get("error"))
        raise OnDemandError("fetch_failed", "无损音频获取失败，请稍后重试（原因见「后台任务」）", 502)
