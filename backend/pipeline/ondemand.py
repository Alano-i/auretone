"""On-demand engine: play any Apple Music song, fetching it losslessly into the library on the way.

Shared by the WebUI and the OpenSubsonic API. Concurrent requests for one song (several clients, or one player opening
several HTTP ranges) trigger a single download. When the library is kept in FLAC, the downloaded original is played
right away (see ``faststream``) while the FLAC file is made in the background.

Playing a song can also fetch the next ones of the list it was picked from, and queue the rest of its album.
"""

from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from collections import Counter, OrderedDict, deque
from concurrent.futures import Future, ThreadPoolExecutor, wait
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, Callable, Hashable, TypeVar

from backend.apple.account_pool import AccountPool
from backend.apple.amp_client import AmpCatalogClient, AmpHttpError
from backend.apple.storefronts import normalize_storefront
from backend.config import AuretoneConfig
from backend.db import Database
from backend.pipeline.faststream import FastStream, FastStreams, Key, recording_keys
from backend.pipeline.filters import normalize_artist_token
from backend.pipeline.lyrics import resolve_music_file
from backend.pipeline.matcher import match_library_tracks, song_keys
from backend.pipeline.playcontext import CONTEXT_KINDS, PlayContext, PlayContexts, RecentKeys
from backend.workers.queue import FetchedSource, JobQueueWorker

logger = logging.getLogger(__name__)
T = TypeVar("T")

MAX_PARALLEL_FETCHES = 3  # a client caching a whole playlist must not start dozens of Hiro processes
MAX_WAITING_REQUESTS = 64
SONG_CACHE_SIZE = 5000
FALLBACK_STOREFRONTS = ("TW", "HK", "US", "JP", "CN")
FORBIDDEN_MESSAGE = "仅管理员或已授权成员可点播库外歌曲"
ARCHIVE_WORKERS = 2
SHUTDOWN_GRACE_SECS = 8.0  # for unfinished archives; whatever is cut off is redone after the restart
ONDEMAND_PRIORITY, PREFETCH_PRIORITY, ALBUM_OPEN_PRIORITY, AUTOCOMPLETE_PRIORITY = 0, 150, 175, 200  # manual and subscription jobs have 100
PREFETCH_LOOKAHEAD = 50
PLAY_TTL_SECS = 600.0  # a player's many requests for one song count as one play
STREAM_CONFIRM_DELAY_SECS = 3.0  # wait for a client's "now playing" scrobble before acting on /rest/stream
ALBUM_COMPLETE_DWELL_SECS = 30.0  # how long a user must stay on a song before auto-completing its album
ALBUM_OPEN_TTL_SECS = 600.0  # repeated opens of one album in a short window trigger only once
ALBUM_OPEN_FAIL_TTL_SECS = 1800.0  # failed album-open downloads do not retry on repeated opens
AUTOCOMPLETE_TTL_SECS = 1800.0
SCROBBLING_CLIENTS_MAX = 1000
BACKGROUND_PREFETCH_SOURCES = ("prefetch", "album_open")
VARIOUS_ARTISTS = {normalize_artist_token(n) for n in ("Various Artists", "Various", "V.A.", "V/A", "VA", "合辑", "合輯", "ヴァリアス・アーティスト")}
VARIOUS_ARTISTS_WORDS = ("群星", "眾星", "variousartists")


class OnDemandError(Exception):
    def __init__(self, code: str, message: str, status: int) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


@dataclass
class Playback:
    """What to play for an Apple song: its library track, or a stream while there is no library file yet."""

    track: dict[str, Any] | None = None
    stream: FastStream | None = None
    fetched: bool = False


def is_various_artists(name: object) -> bool:
    norm = normalize_artist_token(name)
    return norm in VARIOUS_ARTISTS or any(word in norm for word in VARIOUS_ARTISTS_WORDS)


def _first_album_song(songs: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the album's track 1 in album order (by disc/track number when present, else the first entry)."""
    if not songs:
        return None
    if all(int(s.get("track") or s.get("track_no") or 0) > 0 for s in songs):
        return min(
            songs,
            key=lambda s: (int(s.get("discNumber") or s.get("disc_no") or 1), int(s.get("track") or s.get("track_no") or 0)),
        )
    return songs[0]


class PrefetchWorker:
    """Single background worker for automatic downloads: next-song prefetch first, then latest-opened album per user."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._high: deque[tuple[Callable[..., Any], tuple[Any, ...], dict[str, Any], Future[Any]]] = deque()
        self._albums: OrderedDict[str, Callable[[], None]] = OrderedDict()
        self._running = False
        self._stopped = False
        self._thread: threading.Thread | None = None

    def _ensure_started(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name="ondemand-prefetch", daemon=True)
            self._thread.start()

    def submit(self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> Future[T]:
        """Queue a high-priority task (next-song prefetch), always served ahead of album-open preparation."""
        future: Future[T] = Future()
        with self._lock:
            if self._stopped:
                future.cancel()
                return future
            self._high.append((fn, args, kwargs, future))
            self._ensure_started()
            self._cond.notify_all()
        return future

    def schedule_album(self, user_id: str, fn: Callable[[], None]) -> None:
        """Keep at most one waiting album-open task per user; a newer album replaces any unstarted one."""
        with self._lock:
            if self._stopped:
                return
            self._albums[user_id] = fn
            self._ensure_started()
            self._cond.notify_all()

    def wait_idle(self, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._lock:
            while self._running or self._high or self._albums:
                if deadline is not None:
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        return False
                    self._cond.wait(rem)
                else:
                    self._cond.wait()
            return True

    def start(self) -> None:
        with self._lock:
            self._stopped = False

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            while self._high:
                _, _, _, fut = self._high.popleft()
                fut.cancel()
            self._albums.clear()
            self._cond.notify_all()
            thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=2.0)

    def _run(self) -> None:
        while True:
            high_item = None
            album_fn = None
            with self._lock:
                while not self._stopped and not self._high and not self._albums:
                    self._cond.wait()
                if self._stopped:
                    return
                if self._high:
                    high_item = self._high.popleft()
                else:
                    _, album_fn = self._albums.popitem(last=False)
                self._running = True
            try:
                if high_item is not None:
                    fn, args, kwargs, fut = high_item
                    if fut.set_running_or_notify_cancel():
                        try:
                            res = fn(*args, **kwargs)
                        except BaseException as exc:
                            fut.set_exception(exc)
                        else:
                            fut.set_result(res)
                elif album_fn is not None:
                    album_fn()
            except Exception:
                logger.exception("Prefetch worker task failed")
            finally:
                with self._lock:
                    self._running = False
                    if not self._high and not self._albums:
                        self._cond.notify_all()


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
        # Without the queue worker nothing runs in the background either: songs are archived before they are played.
        self.background = cfg.start_worker
        self._stopping = False
        self.streams = FastStreams(cfg.staging_dir / "faststream")
        self.contexts = PlayContexts()
        self._archiver = ThreadPoolExecutor(max_workers=ARCHIVE_WORKERS, thread_name_prefix="ondemand-archive")
        self._followups = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ondemand-followup")
        self._prefetcher = PrefetchWorker()
        self._archives: set[Future[Any]] = set()
        self._archives_lock = threading.Lock()
        self._wanted: Counter[Key] = Counter()  # recordings somebody waits for while the queue downloads them
        self._wanted_lock = threading.Lock()
        self._plays = RecentKeys(PLAY_TTL_SECS)
        self._opened_albums = RecentKeys(ALBUM_OPEN_TTL_SECS)
        self._album_open_failures = RecentKeys(ALBUM_OPEN_FAIL_TTL_SECS)
        self._completed_albums = RecentKeys(AUTOCOMPLETE_TTL_SECS)
        self._play_lock = threading.Lock()
        self._scrobbling_clients: OrderedDict[tuple[str, str], None] = OrderedDict()
        self._pending_streams: dict[tuple[str, str], list[threading.Timer]] = {}
        self._pending_completions: dict[tuple[str, str], tuple[str, threading.Timer]] = {}
        queue.on_source = self._offer_source

    def start(self) -> None:
        self._stopping = False
        self._prefetcher.start()
        self.streams.open()

    def stop(self) -> None:
        self._stopping = True
        self._cancel_delayed_plays()
        self._prefetcher.stop()
        with self._archives_lock:
            pending = list(self._archives)
        wait([call for call in pending if not call.cancel()], timeout=SHUTDOWN_GRACE_SECS)
        self.streams.close()

    def _cancel_delayed_plays(self) -> None:
        with self._play_lock:
            stream_timers = [t for group in self._pending_streams.values() for t in group]
            self._pending_streams.clear()
            comp_timers = [t for _, t in self._pending_completions.values()]
            self._pending_completions.clear()
        for timer in (*stream_timers, *comp_timers):
            timer.cancel()

    def _forget_archive(self, call: Future[Any]) -> None:
        with self._archives_lock:
            self._archives.discard(call)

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

    async def open_async(
        self, adam_id: str, *, storefront: str = "", user: dict[str, Any], viewer: str = "", partial: bool = False
    ) -> Playback:
        """Something playable for an Apple song, downloading it if needed.

        Pass a ``viewer`` (an identifier of the client) if a stream will be served to it, and whether it asked for a
        byte range: a client that was given a stream keeps getting the same bytes for the ranges that follow.
        """
        clean_id, ready, song = await asyncio.to_thread(self._open_ready, adam_id, storefront, user, viewer, partial)
        if ready:
            return ready
        call = self._executor.submit(self._fetch_remote, clean_id, storefront=storefront, user=user, meta_hint=song)
        playback = await asyncio.wrap_future(call)
        if playback.stream and not self.streams.attach(playback.stream, viewer, [("id", clean_id)]):  # archived and gone in the meantime
            return Playback(track=await asyncio.to_thread(self._archived_row, playback.stream), fetched=True)
        return playback

    async def fetch_async(self, adam_id: str, *, storefront: str = "", user: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """``fetch`` for async endpoints; local hits and permission checks bypass the download executor."""
        playback = await self.open_async(adam_id, storefront=storefront, user=user)
        if playback.stream:
            return await asyncio.to_thread(self._archived_row, playback.stream), playback.fetched
        assert playback.track is not None
        return playback.track, playback.fetched

    def fetch(
        self,
        adam_id: str,
        *,
        storefront: str = "",
        user: dict[str, Any],
        meta_hint: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Return (track row, whether it had to be downloaded)."""
        clean_id, playback, song = self._open_ready(adam_id, storefront, user, "", False, meta_hint)
        if not playback:
            playback = self._fetch_remote(clean_id, storefront=storefront, user=user, meta_hint=song)
        row = self._archived_row(playback.stream) if playback.stream else playback.track
        assert row is not None
        return row, playback.fetched

    def _archived_row(self, stream: FastStream) -> dict[str, Any]:
        try:
            return stream.archive.result(self._timeout())
        except FutureTimeout as exc:
            raise OnDemandError("fetch_timeout", "等待无损音频入库超时，请稍后重试", 504) from exc

    def peek_stream(self, adam_id: str, *, user: dict[str, Any], viewer: str) -> FastStream | None:
        """The stream ``viewer`` would get for a byte range. Never downloads anything."""
        stream = self.streams.select([("id", adam_id)], viewer, partial=True)
        return stream if stream and (stream.archived or self.is_allowed(user)) else None

    def _open_ready(
        self,
        adam_id: str,
        storefront: str,
        user: dict[str, Any],
        viewer: str,
        partial: bool,
        meta_hint: dict[str, Any] | None = None,
    ) -> tuple[str, Playback | None, dict[str, Any] | None]:
        """Like ``_fast_check``, but a song that is just being archived is ready as well."""

        def streaming(keys: list[Key]) -> Playback | None:
            stream = self.streams.select(keys, viewer, partial=partial)
            if not stream:
                return None
            if not stream.archived and not self.is_allowed(user):
                raise OnDemandError("ondemand_forbidden", FORBIDDEN_MESSAGE, 403)
            return Playback(stream=stream)

        known_id = str(adam_id or "").strip()
        ready = streaming([("id", known_id)])
        if ready and ready.stream and ready.stream.failed and not partial:
            local = self.find_local({"apple_song_id": known_id})  # e.g. its job was retried by the admin
            ready = Playback(track=local) if local else ready
        if ready:
            return known_id, ready, None
        clean_id, local, song = self._fast_check(adam_id, storefront=storefront, user=user, meta_hint=meta_hint)
        if song:  # another Apple ID of a recording being archived
            ready = streaming([("id", clean_id), *recording_keys(song)])
        if not ready and local:
            ready = Playback(track=local)
        return clean_id, ready, song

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
        source: str = "ondemand",
    ) -> Playback:
        timeout = self._timeout()
        try:
            return self._flights.run(
                ("song", adam_id), lambda: self._fetch_song(adam_id, storefront, user, meta_hint, timeout, source), timeout=timeout
            )
        except FutureTimeout as exc:
            raise OnDemandError("fetch_timeout", "等待无损音频获取超时，请稍后重试", 504) from exc

    def _timeout(self) -> float:
        """Longer than any single download can take, so waiting requests cannot hang forever."""
        return self.cfg.job_timeout_secs * 3 + 600

    # ---- download ---------------------------------------------------------

    def _has_file(self, row: dict[str, Any]) -> bool:
        return resolve_music_file(self.cfg.music_dir, row["file_path"]) is not None

    def _fetch_song(
        self, adam_id: str, storefront: str, user: dict[str, Any], meta_hint: dict[str, Any] | None, timeout: float, source: str
    ) -> Playback:
        song = meta_hint or self.lookup_song(adam_id, storefront)
        # Different Apple IDs can be the same recording (other storefront or album edition): share by ISRC as well.
        return self._flights.run(("isrc", song.get("isrc") or adam_id), lambda: self._obtain(song, user, source, timeout), timeout=timeout)

    def _obtain(self, song: dict[str, Any], user: dict[str, Any], source: str, timeout: float) -> Playback:
        deadline = time.monotonic() + timeout
        while True:
            # Prefetching and album-open preparation have a worker thread of their own, so they never take a slot from somebody who is waiting.
            with nullcontext() if source in BACKGROUND_PREFETCH_SOURCES else self._slots:
                local = self.find_local(song)
                if local:
                    return Playback(track=local)
                stream = self.streams.find(recording_keys(song))
                if stream:
                    return Playback(stream=stream)
                if not self.pool.select_candidates():
                    raise OnDemandError(
                        "no_account", "没有可用的已登录 Apple Music 账号（请检查账号登录状态、日配额或冷却状态）", 503
                    )
                payload = {**song, "source": source}
                stale = match_library_tracks(self.db, [song])[0]
                if stale:  # indexed, but its file is gone: take over the row so favorites and playlists survive
                    payload["replace_track_id"] = stale["id"]
                priority = {
                    "prefetch": PREFETCH_PRIORITY,
                    "album_open": ALBUM_OPEN_PRIORITY,
                }.get(source, ONDEMAND_PRIORITY)
                job_id, mine = self.queue.claim_song(payload, user_id=user["id"], priority=priority)
                if mine:
                    return self._run_job(job_id, song)
            self._await_job(job_id, song, deadline)

    def _run_job(self, job_id: str, song: dict[str, Any]) -> Playback:
        source = self.queue.fetch_source(job_id)
        if isinstance(source, dict):
            return self._finished(song, source)
        stream = self._publish(source, song)
        if not stream:
            return self._finished(song, self.queue.archive_source(source))
        try:
            call = self._archiver.submit(self._archive, source, stream)
        except RuntimeError:  # shutting down
            self._archive(source, stream)
        else:
            with self._archives_lock:
                self._archives.add(call)
            call.add_done_callback(self._forget_archive)
        return Playback(stream=stream, fetched=True)

    def _publish(self, source: FetchedSource, song: dict[str, Any]) -> FastStream | None:
        """Make a download playable at once. Pointless for ALAC output, which takes no conversion."""
        if not self.background or source.output_format != "flac":
            return None
        try:
            stream = self.streams.publish(source.result.audio_path, {**song, **{k: v for k, v in source.meta.items() if v}})
            source.playable_at = time.monotonic()
            return stream
        except Exception as exc:
            logger.warning("Apple song %s cannot be played before it is archived: %s", song.get("apple_song_id"), exc)
            return None

    def _archive(self, source: FetchedSource, stream: FastStream) -> None:
        try:
            outcome = self.queue.archive_source(source)
        except Exception as exc:  # e.g. the database is unwritable; nobody may be left waiting for the stream's row
            logger.exception("Archiving %s failed", source.job_id)
            outcome = {"ok": False, "error": str(exc)}
        self._settle(stream, outcome)

    def _settle(self, stream: FastStream, outcome: dict[str, Any]) -> None:
        try:
            row = self._finished(stream.song, outcome).track
        except Exception as exc:
            self.streams.settle(stream, None, exc)
        else:
            self.streams.settle(stream, row)

    def _finished(self, song: dict[str, Any], outcome: dict[str, Any]) -> Playback:
        """Turn the outcome of a job into the library track it produced."""
        if outcome.get("ok"):
            with self.db.read() as conn:
                row = conn.execute("SELECT * FROM tracks WHERE id = ?", (outcome["track_id"],)).fetchone()
            if row and self._has_file(dict(row)):
                return Playback(track=dict(row), fetched=outcome["action"] != "skipped_duplicate")
        logger.warning("On-demand fetch of Apple song %s failed: %s", song.get("apple_song_id"), outcome.get("error"))
        raise OnDemandError("fetch_failed", "无损音频获取失败，请稍后重试（原因见「后台任务」）", 502)

    def _await_job(self, job_id: str, song: dict[str, Any], deadline: float) -> None:
        """Wait until a job of the queue has downloaded the song, or ended."""
        keys = recording_keys(song)
        with self._wanted_lock:
            self._wanted.update(keys)
        try:
            while self.queue.is_running(job_id) and not self.streams.find(keys):
                if time.monotonic() > deadline:
                    raise OnDemandError("fetch_timeout", "等待无损音频获取超时，请稍后重试", 504)
                time.sleep(0.15)
        finally:
            with self._wanted_lock:
                self._wanted.subtract(keys)
                self._wanted += Counter()  # drops the zeros

    def _offer_source(self, source: FetchedSource) -> Callable[[dict[str, Any]], None] | None:
        """Called by the queue for its own downloads: publish those somebody is waiting to play."""
        with self._wanted_lock:
            wanted = any(self._wanted[key] for key in recording_keys(source.meta))
        stream = self._publish(source, source.meta) if wanted else None
        return (lambda outcome: self._settle(stream, outcome)) if stream else None

    # ---- when an album is opened: prepare its first song ------------------

    def on_open_album(self, user: dict[str, Any], album_key: str, songs: list[dict[str, Any]], *, storefront: str = "") -> None:
        """Note that ``user`` opened an album; only enqueues track 1 in memory so the request returns immediately."""
        if not self.background or self._stopping:
            return
        if user.get("is_api_token") or user.get("role") not in ("admin", "member") or not self.is_allowed(user):
            return
        first = _first_album_song(songs)
        if not first:
            return
        first_id = str(first.get("id") or "")
        if not first_id.startswith("am-song-"):
            return
        adam_id = first_id.removeprefix("am-song-").strip()
        if not re.fullmatch(r"[0-9]{1,20}", adam_id):
            return
        dedupe_key = (user["id"], album_key)
        if self._opened_albums.contains(dedupe_key) or self._album_open_failures.contains(adam_id):
            return
        self._prefetcher.schedule_album(
            user["id"],
            lambda: self._prepare_album_first(user, album_key, adam_id, storefront),
        )

    def _prepare_album_first(self, user: dict[str, Any], album_key: str, adam_id: str, storefront: str) -> None:
        if self._stopping:
            return
        settings = self.queue.current_settings()
        if not settings.get("ondemand_prefetch_album_first"):
            return
        if user.get("is_api_token") or not self.is_allowed(user) or not self._quota_allows(settings):
            return
        dedupe_key = (user["id"], album_key)
        if self._opened_albums.contains(dedupe_key) or self._album_open_failures.contains(adam_id):
            return
        if (
            self.find_local({"apple_song_id": adam_id})
            or self.db.is_recording_deleted({"apple_song_id": adam_id})
            or self.streams.find([("id", adam_id)], include_failed=True)
            or self.queue.has_active_job({"apple_song_id": adam_id})
        ):
            return
        try:
            song = self.lookup_song(adam_id, storefront)
        except Exception as exc:
            self._opened_albums.add(dedupe_key)
            self._album_open_failures.add(adam_id)
            logger.warning("Preparing first song %s of album %s failed during lookup: %s", adam_id, album_key, exc)
            return
        if (
            self.find_local(song)
            or self.db.is_recording_deleted(song)
            or self.streams.find(recording_keys(song), include_failed=True)
            or self.queue.has_active_job(song)
        ):
            return
        # Re-check settings and daily quota right before actually starting the download.
        settings = self.queue.current_settings()
        if self._stopping or not settings.get("ondemand_prefetch_album_first") or not self._quota_allows(settings):
            return
        if not self._opened_albums.add(dedupe_key):
            return
        try:
            self._fetch_remote(song["apple_song_id"], user=user, meta_hint=song, source="album_open")
        except Exception as exc:
            self._album_open_failures.add(adam_id)
            logger.warning("Preparing first song %s of album %s failed: %s", song["apple_song_id"], album_key, exc)

    # ---- after a song was started: prefetch and album completion ----------

    def _can_track_play(self, user: dict[str, Any]) -> bool:
        return bool(self.background and not self._stopping and not user.get("is_api_token") and user.get("role") in ("admin", "member"))

    @staticmethod
    def _client_key(user: dict[str, Any], client: str) -> tuple[str, str]:
        return (str(user["id"]), (client or "web").strip().lower())

    def _submit_followup(self, fn: Callable[..., Any], *args: Any) -> None:
        if self._stopping:
            return
        try:
            self._followups.submit(fn, *args)
        except RuntimeError:
            pass  # shutting down

    def on_play(self, user: dict[str, Any], song_id: str, *, context: str = "", client: str = "web") -> None:
        """Note that ``user`` started to play ``trk_…`` or ``am-song-…``; everything else happens in the background.

        ``context`` tells where the song was picked if the client knows: "album", "playlist", or e.g. "search" for none.
        """
        if self._can_track_play(user):
            self._submit_followup(self._after_play, user, song_id, context, self._client_key(user, client))

    def on_now_playing(self, user: dict[str, Any], song_id: str, *, client: str) -> None:
        """Confirmed playback from OpenSubsonic ``scrobble?submission=false``.

        Learns that this client reports now-playing, drops any pending stream-triggered timers for it, and runs play follow-ups.
        """
        if not self._can_track_play(user):
            return
        client_key = self._client_key(user, client)
        with self._play_lock:
            self._scrobbling_clients[client_key] = None
            self._scrobbling_clients.move_to_end(client_key)
            while len(self._scrobbling_clients) > SCROBBLING_CLIENTS_MAX:
                self._scrobbling_clients.popitem(last=False)
            dropped = self._pending_streams.pop(client_key, [])
        for timer in dropped:
            timer.cancel()
        self._submit_followup(self._after_play, user, song_id, "", client_key)

    def on_stream_play(self, user: dict[str, Any], song_id: str, *, client: str) -> None:
        """OpenSubsonic ``/rest/stream`` request: ignored for known scrobbling clients, delayed briefly for unknown ones."""
        if not self._can_track_play(user):
            return
        client_key = self._client_key(user, client)
        delay = float(STREAM_CONFIRM_DELAY_SECS)
        with self._play_lock:
            if client_key in self._scrobbling_clients:
                return
            if delay <= 0:
                immediate = True
            else:
                immediate = False
                timer_box: list[threading.Timer] = []

                def _fire_stream() -> None:
                    timer = timer_box[0]
                    with self._play_lock:
                        group = self._pending_streams.get(client_key)
                        if not group or timer not in group:
                            return
                        group.remove(timer)
                        if not group:
                            del self._pending_streams[client_key]
                        if client_key in self._scrobbling_clients:
                            return
                    if not self._stopping:
                        self._submit_followup(self._after_play, user, song_id, "", client_key)

                timer = threading.Timer(delay, _fire_stream)
                timer.daemon = True
                timer_box.append(timer)
                self._pending_streams.setdefault(client_key, []).append(timer)
                timer.start()
        if immediate:
            self._submit_followup(self._after_play, user, song_id, "", client_key)

    def _cancel_other_completion(self, client_key: tuple[str, str], *, keep_song_key: str) -> None:
        old_timer: threading.Timer | None = None
        with self._play_lock:
            existing = self._pending_completions.get(client_key)
            if existing and existing[0] != keep_song_key:
                old_timer = self._pending_completions.pop(client_key)[1]
        if old_timer is not None:
            old_timer.cancel()

    def _after_play(self, user: dict[str, Any], song_id: str, context: str, client_key: tuple[str, str]) -> None:
        try:
            song = self._played_song(song_id)
            if not song:
                return
            aliases = [song_id, *(f"am-song-{v}" if k == "id" else f"isrc:{v}" for k, v in recording_keys(song))]
            song_key = aliases[-1]
            # Switching to another song on the same client cancels any pending dwell timer for the previous song.
            self._cancel_other_completion(client_key, keep_song_key=song_key)
            found = None
            if not context or context in CONTEXT_KINDS:
                found = self.contexts.find(user["id"], aliases, kind=context)
            ctx, index = found or (None, 0)
            if self._plays.add((user["id"], song_key, ctx and ctx.key, context)) and ctx:
                self._prefetch_after(user, ctx, index)
            self._schedule_album_completion(
                user, song, song_id, ctx, context or (ctx.kind if ctx else ""), client_key, song_key
            )
        except Exception as exc:
            logger.warning("Follow-up of playing %s failed: %s", song_id, exc)

    def _schedule_album_completion(
        self,
        user: dict[str, Any],
        song: dict[str, Any],
        song_id: str,
        ctx: PlayContext | None,
        kind: str,
        client_key: tuple[str, str],
        song_key: str,
    ) -> None:
        settings = self.queue.current_settings()
        mode = settings.get("auto_complete_album_mode")
        wanted = kind == "album" if mode == "album_only" or song_id.startswith("trk_") else True
        if user["role"] != "admin" or mode not in ("album_only", "all") or not wanted:
            return
        dwell = float(ALBUM_COMPLETE_DWELL_SECS)
        if dwell <= 0:
            self._complete_album(user, song, song_id, ctx, kind)
            return
        timer_box: list[threading.Timer] = []

        def _fire_complete() -> None:
            timer = timer_box[0]
            with self._play_lock:
                cur = self._pending_completions.get(client_key)
                if not cur or cur[1] is not timer:
                    return
                del self._pending_completions[client_key]
            if not self._stopping:
                self._submit_followup(self._run_delayed_complete, user, song, song_id, ctx, kind)

        timer = threading.Timer(dwell, _fire_complete)
        timer.daemon = True
        timer_box.append(timer)
        old_timer: threading.Timer | None = None
        with self._play_lock:
            if self._stopping:
                return
            existing = self._pending_completions.get(client_key)
            if existing:
                if existing[0] == song_key:
                    return  # already dwelling on the same song; do not reset the timer
                old_timer = existing[1]
            self._pending_completions[client_key] = (song_key, timer)
            timer.start()
        if old_timer is not None:
            old_timer.cancel()

    def _run_delayed_complete(
        self, user: dict[str, Any], song: dict[str, Any], song_id: str, ctx: PlayContext | None, kind: str
    ) -> None:
        try:
            self._complete_album(user, song, song_id, ctx, kind)
        except Exception as exc:
            logger.warning("Delayed album completion for %s failed: %s", song_id, exc)

    def _played_song(self, song_id: str) -> dict[str, Any] | None:
        if song_id.startswith("am-song-"):
            return self.lookup_song(song_id.removeprefix("am-song-"))
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM tracks WHERE id = ?", (song_id,)).fetchone()
        return {**dict(row), "storefront": row["source_storefront"]} if row else None

    def _quota_allows(self, settings: dict[str, Any]) -> bool:
        remaining = self.pool.remaining_quota()
        return remaining > 0 and remaining >= int(settings.get("auto_quota_reserve") or 0)

    def _prefetch_after(self, user: dict[str, Any], ctx: PlayContext, index: int) -> None:
        settings = self.queue.current_settings()
        count = int(settings.get("ondemand_prefetch_count") or 0)
        if count <= 0 or not self.is_allowed(user) or not self._quota_allows(settings):
            return
        for song_id in ctx.song_ids[index + 1 : index + 1 + PREFETCH_LOOKAHEAD]:
            if not song_id.startswith("am-song-"):
                continue
            song = self.lookup_song(song_id.removeprefix("am-song-"), ctx.storefront)
            if self.find_local(song) or self.db.is_recording_deleted(song):
                continue
            # Only a job actively downloading counts as on its way; queued auto-completion jobs are claimed by prefetch.
            if not self.streams.find(recording_keys(song)) and not self.queue.has_active_job(song, running_only=True):
                self._prefetcher.submit(self._prefetch, song, user)
            count -= 1
            if not count:
                return

    def _prefetch(self, song: dict[str, Any], user: dict[str, Any]) -> None:
        if self._stopping or not self._quota_allows(self.queue.current_settings()) or self.db.is_recording_deleted(song):
            return
        try:
            self._fetch_remote(song["apple_song_id"], user=user, meta_hint=song, source="prefetch")
        except Exception as exc:
            logger.warning("Prefetching Apple song %s failed: %s", song["apple_song_id"], exc)

    def _complete_album(self, user: dict[str, Any], song: dict[str, Any], song_id: str, ctx: PlayContext | None, kind: str) -> None:
        """Queue the album's missing songs, starting after the one being played."""
        settings = self.queue.current_settings()
        mode = settings.get("auto_complete_album_mode")
        # A library track played from anywhere but an album page is no on-demand play.
        wanted = kind == "album" if mode == "album_only" or song_id.startswith("trk_") else True
        if user["role"] != "admin" or mode not in ("album_only", "all") or not wanted or not self._quota_allows(settings):
            return

        lang = self.metadata_lang()
        if ctx and ctx.kind == "album" and ctx.album_id:
            album_id, storefront = ctx.album_id, ctx.storefront
        else:
            if not song.get("album_id") and song.get("apple_song_id"):
                song = self.amp.lookup_song(song["apple_song_id"], song.get("storefront") or self.pool.default_storefront(), lang) or song
            album_id, storefront = song.get("album_id"), song.get("storefront") or self.pool.default_storefront()
        if not album_id:
            return
        album_key = (storefront.upper(), album_id)
        if not self._completed_albums.add(album_key):
            return
        done = False
        try:
            done = self._enqueue_album(user, song, album_id, storefront, lang, int(settings.get("auto_complete_album_max_tracks") or 0))
        finally:
            if not done:  # nothing was queued, so another play may try again
                self._completed_albums.discard(album_key)

    def _enqueue_album(self, user: dict[str, Any], song: dict[str, Any], album_id: str, storefront: str, lang: str, limit: int) -> bool:
        album = self.amp.cached_album(album_id, storefront, lang)
        if not album:
            return False
        if album["is_compilation"] or is_various_artists(album["artist"]):
            return False
        if album["track_count"] > limit:
            return False
        tracks = album["tracks"]
        if len(tracks) < album["track_count"]:
            tracks = self.amp.album_tracks(album_id, storefront, lang) or tracks
        if len(tracks) > limit or any(is_various_artists(t["album_artist"]) for t in tracks):
            return False

        tracks = sorted(tracks, key=lambda t: (t["disc_no"], t["track_no"]))
        self.remember_songs(tracks)
        playing = set(song_keys(song))
        current = next((i for i, t in enumerate(tracks) if playing.intersection(recording_keys(t))), None)
        if current is None:
            current = next((i for i, t in enumerate(tracks) if playing.intersection(song_keys(t))), -1)
        following = tracks[current + 1 :] + tracks[: max(current, 0)]
        deleted_matcher = self.db.deleted_recording_matcher()
        missing = [
            t
            for t, row in zip(following, match_library_tracks(self.db, following))
            if not row and not deleted_matcher(t)
        ]
        result = self.queue.enqueue_batch(
            [{**t, "source": "album_autocomplete"} for t in missing], user_id=user["id"], priority=AUTOCOMPLETE_PRIORITY
        )
        logger.info("Album %s (%s): queued %d missing songs", album["name"], album_id, result["queued"])
        return True
