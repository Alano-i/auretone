"""Persistent SQLite download queue with multi-region ISRC fallback and anti-throttle jitter."""

from __future__ import annotations

import json
import logging
import random
import shutil
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from backend.apple.account_pool import AccountPool
from backend.apple.amp_client import AmpCatalogClient, parse_apple_music_url
from backend.apple.hiro_runner import HiroDownloadResult, HiroError, HiroRunner
from backend.config import AuretoneConfig
from backend.db import Database
from backend.pipeline.audio import (
    atomic_install_track,
    maybe_simplify_lyrics,
    prepare_cover_bytes,
    transcode_or_remux,
    write_tags_and_cover,
)
from backend.pipeline.filters import (
    build_target_relpath,
    clean_one_line,
    normalize_artist_token,
    normalize_title,
    track_version_flags,
)
from backend.pipeline.matcher import match_library_tracks
from backend.pipeline.scanner import LibraryScanner

logger = logging.getLogger(__name__)

# Downloads nobody asked for explicitly. They stop once the accounts' daily quota is down to the reserve.
AUTOMATIC_SOURCES = ("prefetch", "album_open", "album_autocomplete")
ALBUM_AUTOCOMPLETE_MODES = ("off", "album_only", "all")
SAME_SONG_RETRY_SECS = 3
QUOTA_RETRY_SECS = 60


@dataclass
class FetchedSource:
    """A finished Hiro download that still has to be converted, tagged and installed by ``archive_source``."""

    job_id: str
    meta: dict[str, Any]
    result: HiroDownloadResult
    account: dict[str, Any]
    work_dir: Path
    output_format: str
    write_lrc: bool
    replace_track_id: str
    preferred_storefront: str
    started: float
    tried_storefronts: list[str] = field(default_factory=list)
    cover: Future[bytes] | None = None  # catalog artwork, requested while the audio was downloading
    playable_at: float | None = None  # monotonic timestamp once audio can be streamed (FastStream or archive)


class JobQueueWorker:
    def __init__(
        self,
        db: Database,
        cfg: AuretoneConfig,
        pool: AccountPool,
        amp: AmpCatalogClient,
        hiro: HiroRunner,
        scanner: LibraryScanner,
    ) -> None:
        self.db = db
        self.cfg = cfg
        self.pool = pool
        self.amp = amp
        self.hiro = hiro
        self.scanner = scanner
        # Set by the runtime (SubscriptionService depends on this queue, not the other way round).
        self.auto_sync: Callable[[threading.Event], None] | None = None
        self._auto_sync_thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._executor: ThreadPoolExecutor | None = None
        self._active_lock = threading.Lock()
        self._active_jobs: set[str] = set()
        self._live_lock = threading.Lock()
        self._live_progress: dict[str, dict[str, Any]] = {}
        self._cover_cache_lock = threading.Lock()
        self._cover_cache: dict[str, tuple[bytes, str]] = {}
        self._cover_requests: dict[str, Future[bytes]] = {}
        self._cover_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="auretone-cover")
        # Told about every downloaded source before it is archived; may return a callback for the archive's outcome.
        self.on_source: Callable[[FetchedSource], Callable[[dict[str, Any]], None] | None] | None = None
        self._batch_counter_lock = threading.Lock()
        self._completed_since_pause = 0
        self._recover_interrupted_jobs()

    def _set_live(self, job_id: str, **fields: Any) -> None:
        with self._live_lock:
            cur = self._live_progress.setdefault(job_id, {"started_monotonic": time.monotonic()})
            cur.update(fields)

    def _clear_live(self, job_id: str) -> None:
        with self._live_lock:
            self._live_progress.pop(job_id, None)

    def _snapshot_live(self, job_id: str) -> dict[str, Any] | None:
        with self._live_lock:
            entry = dict(self._live_progress.get(job_id) or {})
        if not entry:
            return None
        bytes_dl = 0
        work_dir = entry.get("work_dir")
        if work_dir:
            wpath = Path(work_dir)
            if wpath.is_dir():
                try:
                    for p in wpath.rglob("*"):
                        if p.is_file():
                            sz = p.stat().st_size
                            if sz > bytes_dl:
                                bytes_dl = sz
                except OSError:
                    pass
        elapsed = round(max(0.0, time.monotonic() - float(entry.get("started_monotonic") or time.monotonic())), 1)
        return {
            "stage": entry.get("stage", "downloading"),
            "stage_label": entry.get("stage_label", "准备中"),
            "percent": int(entry.get("percent", 10)),
            "storefront": entry.get("storefront", ""),
            "bytes_downloaded": bytes_dl,
            "elapsed_secs": elapsed,
        }

    def _request_cover(self, cover_url: str) -> Future[bytes] | None:
        """Start fetching catalog artwork in the background; tracks of one album share a request."""
        url = (cover_url or "").strip()
        if not url:
            return None
        with self._cover_cache_lock:
            if url in self._cover_cache:
                return None
            pending = self._cover_requests.get(url)
            if pending:
                return pending
            request = self._cover_requests[url] = self._cover_pool.submit(self.amp.fetch_cover, url)

        def forget(_done: Future[bytes]) -> None:
            with self._cover_cache_lock:
                self._cover_requests.pop(url, None)

        request.add_done_callback(forget)
        return request

    def _get_or_fetch_cover(
        self, cover_url: str, hiro_cover_bytes: bytes, requested: Future[bytes] | None = None
    ) -> tuple[bytes, str]:
        """Hiro's own cover (sidecar, then embedded), else the catalog artwork, which may already be on its way."""
        url = (cover_url or "").strip()
        if url:
            with self._cover_cache_lock:
                hit = self._cover_cache.get(url)
            if hit:
                return hit

        def from_catalog() -> bytes:
            if requested:
                return requested.result()
            return self.amp.fetch_cover(url) if url else b""

        for load in (lambda: hiro_cover_bytes, from_catalog):
            try:
                prepared = prepare_cover_bytes(load())
            except Exception:  # unreadable image or unreachable CDN: try the next source
                continue
            if prepared[0]:
                if url:
                    with self._cover_cache_lock:
                        self._cover_cache[url] = prepared
                        if len(self._cover_cache) > 128:
                            first_key = next(iter(self._cover_cache))
                            self._cover_cache.pop(first_key, None)
                return prepared
        return b"", "image/jpeg"

    def _enrich_canonical_meta(
        self,
        payload: dict[str, Any],
        default_sf: str,
        metadata_lang: str,
    ) -> dict[str, Any]:
        """Fill any missing core metadata fields (album, cover_url, genre, track_no, isrc, etc.) via Apple Catalog."""
        meta = dict(payload)
        view_url = str(meta.get("view_url") or "").strip()
        if view_url and (not meta.get("apple_song_id") or not meta.get("storefront")):
            try:
                parsed = parse_apple_music_url(view_url)
                if parsed.get("kind") == "song" and parsed.get("id") and not meta.get("apple_song_id"):
                    meta["apple_song_id"] = parsed["id"]
                if parsed.get("storefront") and not meta.get("storefront"):
                    meta["storefront"] = parsed["storefront"]
            except Exception:
                pass

        core_keys = ("title", "artist", "album", "cover_url", "genre", "release_date", "isrc")
        needs_lookup = any(not clean_one_line(meta.get(k), 300) for k in core_keys) or int(meta.get("track_no") or 0) <= 0
        if not needs_lookup:
            return meta

        sf = (str(meta.get("storefront") or "").strip() or default_sf or "US").upper()
        song_id = clean_one_line(meta.get("apple_song_id") or meta.get("track_id"), 32)
        isrc = clean_one_line(meta.get("isrc"), 32).upper()
        looked: dict[str, Any] | None = None
        try:
            if song_id:
                looked = self.amp.lookup_song(song_id, sf, metadata_lang)
            if looked is None and isrc:
                cands = self.amp.lookup_songs_by_isrc(isrc, sf, metadata_lang)
                if cands:
                    looked = cands[0]
        except Exception:
            looked = None

        if looked:
            for k in (
                "apple_song_id",
                "title",
                "artist",
                "album",
                "album_artist",
                "isrc",
                "genre",
                "release_date",
                "cover_url",
                "view_url",
                "storefront",
            ):
                if not clean_one_line(meta.get(k), 300) and looked.get(k):
                    meta[k] = looked[k]
            for num_k in ("track_no", "disc_no", "duration_ms"):
                if int(meta.get(num_k) or 0) <= 0 and int(looked.get(num_k) or 0) > 0:
                    meta[num_k] = int(looked[num_k])
            if not meta.get("artists") and looked.get("artists"):
                meta["artists"] = looked["artists"]
            if not meta.get("audio_traits") and looked.get("audio_traits"):
                meta["audio_traits"] = looked["audio_traits"]
        return meta

    @staticmethod
    def _choose_quality_chain(meta: dict[str, Any]) -> tuple[str, ...]:
        traits = meta.get("audio_traits")
        if isinstance(traits, list) and traits:
            low_traits = {str(t).strip().lower() for t in traits if t}
            if not any(t in low_traits for t in ("hi-res-lossless", "hi_res_lossless", "hires")):
                return ("alac", "aac")
        return ("hi-res", "alac", "aac")

    def _recover_interrupted_jobs(self) -> None:
        now = int(time.time())
        with self.db.write() as conn:
            conn.execute(
                "UPDATE jobs SET status = 'queued', updated_at = ? WHERE status = 'running'",
                (now,),
            )

    def settings_defaults(self) -> dict[str, Any]:
        return {
            "output_format": self.cfg.default_output_format,
            "metadata_lang": self.cfg.default_metadata_lang,
            "simplify_lyrics": self.cfg.default_simplify_lyrics,
            "write_lrc": self.cfg.default_write_lrc,
            "concurrency": self.cfg.default_concurrency,
            "throttle_min_secs": self.cfg.default_throttle_min_secs,
            "throttle_max_secs": self.cfg.default_throttle_max_secs,
            "auto_sync_subscriptions": False,
            "auto_sync_interval_hours": 24,
            "auto_enqueue_synced": False,
            "last_auto_sync_at": 0,
            "theme": "auto",
            "subsonic_storefront": "",  # charts and searches in OpenSubsonic clients; "" follows the preferred account
            "subsonic_chart_storefronts": [],  # top songs charts to list there; empty means just the one of subsonic_storefront
            "public_base_url": "",  # optional external URL (e.g. reverse proxy) shown in client setup and share cards
            "ondemand_prefetch_count": 1,  # songs to fetch ahead of the one being played
            "ondemand_prefetch_album_first": True,  # prepare an album's track 1 when it is opened
            "auto_complete_album_mode": "off",  # one of ALBUM_AUTOCOMPLETE_MODES
            "auto_complete_album_max_tracks": 20,
            "auto_quota_reserve": 50,  # daily quota that AUTOMATIC_SOURCES must leave untouched
        }

    def current_settings(self) -> dict[str, Any]:
        return self.db.get_all_settings(self.settings_defaults())

    def find_existing_track(self, item: dict[str, Any]) -> dict[str, Any] | None:
        isrc = clean_one_line(item.get("isrc"), 32).upper()
        apple_id = clean_one_line(item.get("apple_song_id") or item.get("track_id"), 32)
        title_raw = str(item.get("title") or "")
        album_raw = clean_one_line(item.get("album"), 300)
        title_norm = normalize_title(title_raw)
        aa_norm = normalize_artist_token(item.get("album_artist") or item.get("artist"))
        with self.db.read() as conn:
            if isrc:
                row = conn.execute("SELECT id, title, file_path, quality_tier FROM tracks WHERE UPPER(isrc) = ? LIMIT 1", (isrc,)).fetchone()
                if row:
                    return dict(row)
            if apple_id:
                row = conn.execute("SELECT id, title, file_path, quality_tier FROM tracks WHERE apple_song_id = ? LIMIT 1", (apple_id,)).fetchone()
                if row:
                    return dict(row)
            if title_norm and aa_norm:
                want_flags = track_version_flags(title_raw, album_raw)
                if album_raw:
                    rows = conn.execute(
                        "SELECT id, title, album, file_path, quality_tier FROM tracks "
                        "WHERE title_norm = ? AND album_artist_norm = ? AND album = ?",
                        (title_norm, aa_norm, album_raw),
                    ).fetchall()
                    for row in rows:
                        if track_version_flags(row["title"], row["album"]) == want_flags:
                            return {k: row[k] for k in ("id", "title", "file_path", "quality_tier")}
                rows = conn.execute(
                    "SELECT id, title, album, file_path, quality_tier FROM tracks "
                    "WHERE title_norm = ? AND album_artist_norm = ?",
                    (title_norm, aa_norm),
                ).fetchall()
                for row in rows:
                    if track_version_flags(row["title"], row["album"]) == want_flags:
                        return {k: row[k] for k in ("id", "title", "file_path", "quality_tier")}
        return None

    def library_matcher(self) -> Callable[[dict[str, Any]], bool]:
        """Bulk equivalent of ``find_existing_track(item) is not None`` over one snapshot of the tracks table."""
        isrcs: set[str] = set()
        apple_ids: set[str] = set()
        songs: set[tuple[str, str, tuple[bool, bool, bool, bool]]] = set()
        with self.db.read() as conn:
            for r in conn.execute(
                "SELECT UPPER(isrc) AS isrc, apple_song_id, title, album, title_norm, album_artist_norm FROM tracks"
            ):
                if r["isrc"]:
                    isrcs.add(r["isrc"])
                if r["apple_song_id"]:
                    apple_ids.add(r["apple_song_id"])
                if r["title_norm"] and r["album_artist_norm"]:
                    songs.add((r["title_norm"], r["album_artist_norm"], track_version_flags(r["title"], r["album"])))

        def matches(item: dict[str, Any]) -> bool:
            isrc = clean_one_line(item.get("isrc"), 32).upper()
            apple_id = clean_one_line(item.get("apple_song_id") or item.get("track_id"), 32)
            if isrc and isrc in isrcs:
                return True
            if apple_id and apple_id in apple_ids:
                return True
            title_raw = str(item.get("title") or "")
            album_raw = clean_one_line(item.get("album"), 300)
            title = normalize_title(title_raw)
            artist = normalize_artist_token(item.get("album_artist") or item.get("artist"))
            if not (title and artist):
                return False
            return (title, artist, track_version_flags(title_raw, album_raw)) in songs

        return matches

    def annotate_in_library(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Return copies of catalog songs with `in_library` set.

        Covers every match find_existing_track() makes, so nothing shown as new is skipped on enqueue.
        """
        return [{**it, "in_library": row is not None} for it, row in zip(items, match_library_tracks(self.db, items))]

    # ---- one active job per song ------------------------------------------

    @staticmethod
    def _song_ids(payload: dict[str, Any]) -> tuple[str, str]:
        return (
            clean_one_line(payload.get("apple_song_id") or payload.get("track_id"), 32),
            clean_one_line(payload.get("isrc"), 32).upper(),
        )

    def _dedupe_keys(self, payload: dict[str, Any]) -> list[tuple[str, str]]:
        apple_id, isrc = self._song_ids(payload)
        keys = [("id", apple_id), ("isrc", isrc), ("replace", clean_one_line(payload.get("replace_track_id"), 64))]
        return [k for k in keys if k[1]]

    def _active_jobs_of(self, conn: Any, payload: dict[str, Any], *, exclude: str = "") -> list[dict[str, Any]]:
        """Queued and running jobs for the same recording (Apple ID or ISRC), running ones first."""
        apple_id, isrc = self._song_ids(payload)
        rows = conn.execute(
            """
            SELECT id, status, payload_json FROM jobs WHERE status IN ('queued', 'running') AND id != ? AND (
                (? != '' AND CAST(COALESCE(json_extract(payload_json, '$.apple_song_id'), json_extract(payload_json, '$.track_id')) AS TEXT) = ?)
                OR (? != '' AND UPPER(json_extract(payload_json, '$.isrc')) = ?)
            ) ORDER BY status = 'queued', priority, created_at, rowid
            """,
            (exclude, apple_id, apple_id, isrc, isrc),
        ).fetchall()
        return [{"id": r["id"], "status": r["status"], "payload": json.loads(r["payload_json"])} for r in rows]

    def has_active_job(self, payload: dict[str, Any], *, running_only: bool = False) -> bool:
        with self.db.read() as conn:
            active = self._active_jobs_of(conn, payload)
        if running_only:
            return any(j["status"] == "running" for j in active)
        return bool(active)

    def is_running(self, job_id: str) -> bool:
        with self.db.read() as conn:
            row = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return bool(row) and row["status"] == "running"

    def claim_song(self, payload: dict[str, Any], *, user_id: str, priority: int) -> tuple[str, bool]:
        """Reserve a song for an immediate download outside the queue: (job ID, whether the caller has to run it).

        If the song is being downloaded already, that job's ID is returned. A job still waiting in the queue is taken over.
        """
        now = int(time.time())
        with self.db.write() as conn:
            jobs = self._active_jobs_of(conn, payload)
            if jobs and jobs[0]["status"] == "running":
                return jobs[0]["id"], False
            waiting = next((j for j in jobs if not j["payload"].get("replace_track_id")), None)
            # Inserted as already running, so the background dispatcher never picks it up. If the process dies
            # midway, the queue's restart recovery finishes it as a normal job.
            if waiting:
                merged = {**payload, **{k: v for k, v in waiting["payload"].items() if v}, "source": payload["source"]}
                conn.execute(
                    "UPDATE jobs SET kind = 'ondemand', status = 'running', priority = ?, payload_json = ?, started_at = ?, "
                    "updated_at = ? WHERE id = ?",
                    (priority, json.dumps(merged, ensure_ascii=False), now, now, waiting["id"]),
                )
                return waiting["id"], True
            job_id = f"job_{uuid.uuid4().hex[:16]}"
            conn.execute(
                "INSERT INTO jobs (id, kind, status, priority, created_by_user_id, payload_json, scheduled_at, "
                "started_at, created_at, updated_at) VALUES (?, 'ondemand', 'running', ?, ?, ?, ?, ?, ?, ?)",
                (job_id, priority, user_id, json.dumps(payload, ensure_ascii=False), now, now, now, now),
            )
        return job_id, True

    def _claim_queued(self, job_id: str) -> bool:
        """Mark a queued job as running unless it was cancelled or taken over, or has to wait."""
        reserve = int(self.current_settings().get("auto_quota_reserve") or 0)
        remaining = self.pool.remaining_quota()
        now = int(time.time())
        with self.db.write() as conn:
            row = conn.execute("SELECT payload_json FROM jobs WHERE id = ? AND status = 'queued'", (job_id,)).fetchone()
            if not row:
                return False
            payload = json.loads(row["payload_json"] or "{}")
            delay = 0
            if any(j["status"] == "running" for j in self._active_jobs_of(conn, payload, exclude=job_id)):
                delay = SAME_SONG_RETRY_SECS  # by then it is in the library and this job ends as a duplicate
            elif payload.get("source") in AUTOMATIC_SOURCES:
                running = conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'running'").fetchone()[0]
                if remaining - running < reserve:  # running jobs are about to use up quota as well
                    delay = QUOTA_RETRY_SECS
            if delay:
                conn.execute("UPDATE jobs SET scheduled_at = ?, updated_at = ? WHERE id = ?", (now + delay, now, job_id))
                return False
            conn.execute("UPDATE jobs SET status = 'running', started_at = ?, updated_at = ? WHERE id = ?", (now, now, job_id))
        return True

    def enqueue_batch(self, items: list[dict[str, Any]], *, user_id: str = "", priority: int = 100) -> dict[str, Any]:
        now = int(time.time())
        queued_ids: list[str] = []
        skipped = 0
        with self.db.write() as conn:
            active: set[tuple[str, str]] = set()
            automatic: dict[tuple[str, str], str] = {}  # songs waiting in jobs nobody asked for explicitly
            for r in conn.execute("SELECT id, status, payload_json FROM jobs WHERE status IN ('queued', 'running')"):
                payload = json.loads(r["payload_json"] or "{}")
                keys = self._dedupe_keys(payload)
                active.update(keys)
                if r["status"] == "queued" and payload.get("source") in AUTOMATIC_SOURCES:
                    automatic.update({key: r["id"] for key in keys})
            for raw in items:
                if not isinstance(raw, dict):
                    continue
                if not clean_one_line(raw.get("title"), 300) and not clean_one_line(raw.get("apple_song_id") or raw.get("view_url"), 300):
                    continue
                keys = self._dedupe_keys(raw)
                # An upgrade is only a repeat of the same upgrade: the song it replaces is in the library anyway.
                upgrade = bool(raw.get("replace_track_id"))
                repeated = active.intersection(k for k in keys if k[0] == "replace" or not upgrade)
                if repeated or (not upgrade and self.find_existing_track(raw)):
                    waiting = next((automatic[k] for k in keys if k in automatic), None)
                    if waiting and not upgrade and raw.get("source") not in AUTOMATIC_SOURCES:  # now it is asked for
                        conn.execute(
                            "UPDATE jobs SET priority = MIN(priority, ?), payload_json = json_set(payload_json, '$.source', ?), "
                            "scheduled_at = ?, updated_at = ? WHERE id = ?",
                            (int(priority), str(raw.get("source") or ""), now, now, waiting),
                        )
                    skipped += 1
                    continue
                active.update(keys)
                jid = f"job_{uuid.uuid4().hex[:16]}"
                conn.execute(
                    """
                    INSERT INTO jobs (
                        id, kind, status, priority, account_id, created_by_user_id,
                        payload_json, result_json, error, attempts, max_attempts,
                        scheduled_at, started_at, finished_at, created_at, updated_at
                    ) VALUES (?, 'download', 'queued', ?, '', ?, ?, '{}', '', 0, 2, ?, 0, 0, ?, ?)
                    """,
                    (jid, int(priority), user_id, json.dumps(raw, ensure_ascii=False), now, now, now),
                )
                queued_ids.append(jid)
        if queued_ids:
            self._wake.set()
        return {"queued": len(queued_ids), "skipped": skipped, "job_ids": queued_ids}

    def list_jobs(self, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        lim = max(1, min(500, int(limit)))
        sql = "SELECT * FROM jobs"
        args: list[Any] = []
        if status and status in ("queued", "running", "succeeded", "failed", "cancelled"):
            sql += " WHERE status = ?"
            args.append(status)
        sql += " ORDER BY created_at DESC LIMIT ?"
        args.append(lim)
        with self.db.read() as conn:
            rows = conn.execute(sql, args).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                payload = json.loads(r["payload_json"] or "{}")
            except Exception:
                payload = {}
            try:
                result = json.loads(r["result_json"] or "{}")
            except Exception:
                result = {}
            item_dict: dict[str, Any] = {
                "id": r["id"],
                "kind": r["kind"],
                "status": r["status"],
                "priority": int(r["priority"]),
                "account_id": r["account_id"],
                "payload": payload,
                "result": result,
                "error": r["error"],
                "attempts": int(r["attempts"]),
                "max_attempts": int(r["max_attempts"]),
                "scheduled_at": int(r["scheduled_at"]),
                "started_at": int(r["started_at"]),
                "finished_at": int(r["finished_at"]),
                "created_at": int(r["created_at"]),
                "updated_at": int(r["updated_at"]),
            }
            if r["status"] == "running":
                item_dict["live"] = self._snapshot_live(str(r["id"]))
            out.append(item_dict)
        return out

    def retry_job(self, job_id: str) -> bool:
        now = int(time.time())
        with self.db.write() as conn:
            changed = conn.execute(
                "UPDATE jobs SET status = 'queued', error = '', attempts = 0, scheduled_at = ?, updated_at = ? "
                "WHERE id = ? AND status IN ('failed', 'cancelled')",
                (now, now, job_id),
            ).rowcount
        if changed:
            self._wake.set()
        return bool(changed)

    def cancel_job(self, job_id: str) -> bool:
        now = int(time.time())
        with self.db.write() as conn:
            changed = conn.execute(
                "UPDATE jobs SET status = 'cancelled', updated_at = ? WHERE id = ? AND status = 'queued'",
                (now, job_id),
            ).rowcount
        return bool(changed)

    # ---- core download + cross-region ISRC routing execution --------------

    def _resolve_target_for_storefront(
        self,
        payload: dict[str, Any],
        target_sf: str,
        metadata_lang: str,
    ) -> tuple[str, dict[str, Any] | None]:
        """Return (view_url, optional_catalog_song) for the requested storefront."""
        orig_sf = str(payload.get("storefront") or "").upper()
        view_url = str(payload.get("view_url") or "").strip()
        song_id = clean_one_line(payload.get("apple_song_id") or payload.get("track_id"), 32)
        isrc = clean_one_line(payload.get("isrc"), 32).upper()

        # Primary storefront match: use original view_url (or lookup by song_id in same storefront)
        if orig_sf == target_sf and view_url:
            return view_url, None
        if orig_sf == target_sf and song_id:
            looked = self.amp.lookup_song(song_id, target_sf, metadata_lang)
            if looked and looked.get("view_url"):
                return str(looked["view_url"]), looked

        # Cross-region routing via ISRC
        if isrc:
            matches = self.amp.lookup_songs_by_isrc(isrc, target_sf, metadata_lang)
            if matches:
                matches.sort(
                    key=lambda m: (
                        0 if "hi-res-lossless" in (m.get("audio_traits") or []) else (1 if "lossless" in (m.get("audio_traits") or []) else 2),
                    )
                )
                chosen = matches[0]
                if chosen.get("view_url"):
                    return str(chosen["view_url"]), chosen

        # Fallback: direct song_id lookup in target_sf if no orig_sf was given
        if not orig_sf and song_id:
            looked = self.amp.lookup_song(song_id, target_sf, metadata_lang)
            if looked and looked.get("view_url"):
                return str(looked["view_url"]), looked
        if not orig_sf and view_url:
            return view_url, None

        return "", None

    def process_job(self, job_id: str) -> dict[str, Any]:
        """Execute a single queued download job synchronously (called by worker pool or tests)."""
        source = self.fetch_source(job_id)
        if isinstance(source, dict):
            return source
        settle = None
        if self.on_source:
            try:
                settle = self.on_source(source)
            except Exception:
                logger.exception("Offering the source of %s for playback failed", job_id)
        outcome = self.archive_source(source)
        if settle:
            settle(outcome)
        return outcome

    def fetch_source(self, job_id: str) -> FetchedSource | dict[str, Any]:
        """First half of a job: download the original audio. Returns the outcome instead if the job ends here."""
        now = int(time.time())
        with self.db.write() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not row or row["status"] not in ("queued", "running"):
                return {"ok": False, "skipped": True}
            conn.execute(
                "UPDATE jobs SET status = 'running', attempts = attempts + 1, started_at = ?, updated_at = ? WHERE id = ?",
                (now, now, job_id),
            )
            payload = json.loads(row["payload_json"] or "{}")

        settings = self.current_settings()
        output_format = str(settings.get("output_format") or "flac").lower()
        if output_format not in ("flac", "alac"):
            output_format = "flac"
        metadata_lang = str(settings.get("metadata_lang") or self.cfg.default_metadata_lang)
        simplify_lyrics = bool(settings.get("simplify_lyrics", False))
        write_lrc = bool(settings.get("write_lrc"))

        job_started = time.monotonic()
        work_dir = self.cfg.staging_dir / job_id
        replace_track_id = str(payload.get("replace_track_id") or "").strip()
        self._set_live(job_id, stage="preparing", stage_label="准备任务", percent=5, work_dir=str(work_dir))
        fetched = False
        try:
            # Deduplicate again just before downloading (unless this is an explicit Apple upgrade replacement)
            if not replace_track_id:
                existing = self.find_existing_track(payload)
                if existing:
                    res = {"action": "skipped_duplicate", "track_id": existing["id"], "file_path": existing["file_path"]}
                    self._mark_succeeded(job_id, "", res)
                    return {"ok": True, **res}

            preferred_sf = str(payload.get("storefront") or "").upper()
            candidates = self.pool.select_candidates(preferred_storefront=preferred_sf)
            if not candidates:
                raise RuntimeError("没有可用的已登录 Apple Music 账号（请检查账号登录状态、日配额或冷却状态）")

            # Build localized canonical metadata (decoupled from download account storefront!)
            canonical_meta = self._enrich_canonical_meta(
                payload,
                preferred_sf or candidates[0]["storefront"],
                metadata_lang,
            )

            cover_request = self._request_cover(str(canonical_meta.get("cover_url") or ""))
            dl_result = None
            winning_acc: dict[str, Any] | None = None
            tried_storefronts: list[str] = []
            last_error = "所有可用区服账号均未能下载该曲目"

            for acc in candidates:
                sf = acc["storefront"]
                target_url, alt_song = self._resolve_target_for_storefront(canonical_meta, sf, metadata_lang)
                if not target_url:
                    tried_storefronts.append(f"{sf}:no_isrc_match")
                    continue
                tried_storefronts.append(sf)
                q_meta = alt_song if (alt_song and alt_song.get("audio_traits")) else canonical_meta
                q_chain = self._choose_quality_chain(q_meta)
                self._set_live(
                    job_id,
                    stage="downloading",
                    stage_label=f"Hiro 下载解密中（{q_chain[0]}）",
                    percent=25,
                    storefront=sf,
                    work_dir=str(work_dir / f"hiro-{sf.lower()}"),
                )
                try:
                    dl_result = self.hiro.download_track(
                        target_url,
                        Path(acc["state_dir"]),
                        work_dir / f"hiro-{sf.lower()}",
                        quality_chain=q_chain,
                    )
                    winning_acc = acc
                    self.pool.record_success(acc["id"])
                    # Fill missing fields from alt_song or Hiro embedded source_tags without overriding localized canonical tags
                    if alt_song:
                        for k in ("isrc", "cover_url", "genre", "release_date", "track_no", "disc_no", "apple_song_id"):
                            if not canonical_meta.get(k) and alt_song.get(k):
                                canonical_meta[k] = alt_song[k]
                    if dl_result.source_tags:
                        for k in ("isrc", "genre", "release_date", "track_no", "disc_no"):
                            if not canonical_meta.get(k) and dl_result.source_tags.get(k):
                                canonical_meta[k] = dl_result.source_tags[k]
                    break
                except HiroError as exc:
                    last_error = f"[{sf}] {exc.message}"
                    if exc.rate_limited:
                        self.pool.record_failure(acc["id"], exc.message, rate_limited=True)
                        continue
                    if exc.unavailable:
                        # Territory/catalog unavailability: do not penalize the account; fall through to next storefront!
                        continue
                    self.pool.record_failure(acc["id"], exc.message, rate_limited=False)
                    continue

            if dl_result is None or winning_acc is None:
                raise RuntimeError(f"{last_error}（已尝试区服：{', '.join(tried_storefronts) or '无'}）")

            if dl_result.lyrics_lrc:
                dl_result.lyrics_lrc = maybe_simplify_lyrics(
                    dl_result.lyrics_lrc,
                    enabled=simplify_lyrics,
                )

            fetched = True
            return FetchedSource(
                job_id=job_id,
                meta=canonical_meta,
                result=dl_result,
                account=winning_acc,
                work_dir=work_dir,
                output_format=output_format,
                write_lrc=write_lrc,
                replace_track_id=replace_track_id,
                preferred_storefront=preferred_sf,
                started=job_started,
                tried_storefronts=tried_storefronts,
                cover=cover_request,
            )
        except Exception as exc:  # noqa: BLE001
            self._mark_failed(job_id, clean_one_line(exc, 500))
            return {"ok": False, "error": clean_one_line(exc, 500)}
        finally:
            if not fetched:
                self._clear_live(job_id)
                shutil.rmtree(work_dir, ignore_errors=True)

    def archive_source(self, source: FetchedSource) -> dict[str, Any]:
        """Second half of a job: convert, tag and install the audio. Only ever reads the downloaded file itself."""
        job_id, work_dir, dl_result = source.job_id, source.work_dir, source.result
        canonical_meta, winning_acc = source.meta, source.account
        output_format, write_lrc, replace_track_id = source.output_format, source.write_lrc, source.replace_track_id
        try:
            # Transcode / remux according to user's FLAC vs ALAC preference
            self._set_live(
                job_id,
                stage="transcoding",
                stage_label=f"转封装 {output_format.upper()}",
                percent=68,
                storefront=winning_acc["storefront"],
                work_dir=str(work_dir / "out"),
            )
            processed = transcode_or_remux(
                dl_result.audio_path,
                work_dir / "out",
                output_format=output_format,
                effective_quality=dl_result.effective_quality,
                ffmpeg_bin=self.cfg.ffmpeg_bin,
                timeout_secs=min(self.cfg.job_timeout_secs, 300.0),
            )

            # Reuse cached album cover or Hiro sidecar cover (eliminates duplicate CDN fetches & Pillow runs)
            self._set_live(job_id, stage="tagging", stage_label="写入中文标签、封面与歌词", percent=84)
            cover_bytes, cover_mime = self._get_or_fetch_cover(
                str(canonical_meta.get("cover_url") or ""),
                dl_result.cover_bytes,
                source.cover,
            )

            canonical_meta["source_storefront"] = winning_acc["storefront"]
            write_tags_and_cover(
                processed,
                meta=canonical_meta,
                cover_bytes=cover_bytes or None,
                cover_mime=cover_mime,
                lyrics_lrc=dl_result.lyrics_lrc,
            )

            self._set_live(job_id, stage="installing", stage_label="原子落盘并更新曲库", percent=94)
            rel_dest = build_target_relpath(
                artist=clean_one_line(canonical_meta.get("artist"), 200),
                album_artist=clean_one_line(canonical_meta.get("album_artist") or canonical_meta.get("artist"), 200),
                album=clean_one_line(canonical_meta.get("album"), 300),
                title=clean_one_line(canonical_meta.get("title"), 300),
                ext=processed.suffix,
            )
            dest_audio = self.cfg.music_dir / rel_dest
            replaced_old_path = ""
            if replace_track_id:
                from backend.pipeline.audit import move_file_to_trash

                with self.db.read() as conn:
                    old_row = conn.execute("SELECT id, file_path FROM tracks WHERE id = ?", (replace_track_id,)).fetchone()
                if old_row:
                    old_file = (self.cfg.music_dir / old_row["file_path"]).resolve()
                    if old_file.is_file() and old_file != dest_audio.resolve():
                        move_file_to_trash(old_file, self.cfg.trash_dir, self.cfg.music_dir, tag=f"upg-{replace_track_id[-6:]}")
                        replaced_old_path = str(old_row["file_path"])
                    elif old_file.is_file():
                        # Same path replacement: keep backup copy in trash before atomic overwrite
                        self.cfg.trash_dir.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(str(old_file), str(self.cfg.trash_dir / f"upg-{replace_track_id[-6:]}-{old_file.name}"))
                        replaced_old_path = str(old_row["file_path"])

            stale_lrc = dest_audio.with_suffix(".lrc")
            if stale_lrc.is_file() and dl_result.lyrics_lrc.strip() and not write_lrc:
                # A leftover sidecar takes precedence over the new embedded lyrics when lyrics are read
                self.cfg.trash_dir.mkdir(parents=True, exist_ok=True)
                shutil.move(str(stale_lrc), str(self.cfg.trash_dir / f"upg-{(replace_track_id or job_id)[-6:]}-{stale_lrc.name}"))

            lrc_written = atomic_install_track(
                processed,
                dest_audio,
                lyrics_lrc=dl_result.lyrics_lrc,
                write_lrc=write_lrc,
            )
            indexed = self.scanner.index_single_file(dest_audio)
            if replace_track_id:
                self.db.replace_track_preserve_userdata(replace_track_id, indexed["id"])
            finished = time.monotonic()
            playable_end = source.playable_at if source.playable_at is not None else finished
            res = {
                "action": "upgraded" if replace_track_id else "imported",
                "replaced_track_id": replace_track_id,
                "replaced_old_path": replaced_old_path,
                "track_id": indexed["id"],
                "file_path": indexed["file_path"],
                "file_size": int(indexed["file_size"]),
                "codec": indexed["codec"],
                "bit_depth": indexed["bit_depth"],
                "sample_rate": indexed["sample_rate"],
                "quality_tier": indexed["quality_tier"],
                "source_storefront": winning_acc["storefront"],
                "account_id": winning_acc["id"],
                "cross_region_fallback": bool(source.preferred_storefront and winning_acc["storefront"] != source.preferred_storefront),
                "tried_storefronts": source.tried_storefronts,
                "has_cover": bool(indexed["has_cover"]),
                "has_lyrics": bool(indexed["has_lyrics"]),
                "has_embedded_lyrics": indexed["has_embedded_lyrics"],
                "has_lrc": bool(lrc_written is not None),
                "playable_secs": round(max(0.1, playable_end - source.started), 1),
                "elapsed_secs": round(max(0.1, finished - source.started), 1),
            }
            self._mark_succeeded(job_id, winning_acc["id"], res)
            return {"ok": True, **res}
        except Exception as exc:  # noqa: BLE001
            self._mark_failed(job_id, clean_one_line(exc, 500))
            return {"ok": False, "error": clean_one_line(exc, 500)}
        finally:
            self._clear_live(job_id)
            shutil.rmtree(work_dir, ignore_errors=True)

    def _mark_succeeded(self, job_id: str, account_id: str, result: dict[str, Any]) -> None:
        now = int(time.time())
        with self.db.write() as conn:
            conn.execute(
                "UPDATE jobs SET status = 'succeeded', account_id = ?, result_json = ?, error = '', finished_at = ?, updated_at = ? "
                "WHERE id = ?",
                (account_id, json.dumps(result, ensure_ascii=False), now, now, job_id),
            )

    def _mark_failed(self, job_id: str, error: str) -> None:
        now = int(time.time())
        with self.db.write() as conn:
            conn.execute(
                "UPDATE jobs SET status = 'failed', error = ?, finished_at = ?, updated_at = ? WHERE id = ?",
                (error, now, now, job_id),
            )

    # ---- background loop -------------------------------------------------

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        # Keep max_workers=4 so changing concurrency (1-4) in settings takes effect live without container restart.
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="auretone-dl")
        self._thread = threading.Thread(target=self._loop, name="auretone-queue", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=5)
        if self._auto_sync_thread:
            self._auto_sync_thread.join(timeout=5)
        if self._executor:
            self._executor.shutdown(wait=False, cancel_futures=True)

    def _run_and_release(self, job_id: str) -> None:
        try:
            if not self._claim_queued(job_id):
                return
            outcome = self.process_job(job_id)
            settings = self.current_settings()
            lo = float(settings.get("throttle_min_secs") or 0.0)
            hi = max(lo, float(settings.get("throttle_max_secs") or lo))
            if hi > 0 and not self._stop.is_set():
                self._stop.wait(random.uniform(lo, hi))
            elif outcome.get("ok") and outcome.get("action") == "imported":
                # Batch-level anti-throttle (mirrors Yuki): zero per-track drag, gentle 8-12s breather every 50 downloads.
                should_pause = False
                with self._batch_counter_lock:
                    self._completed_since_pause += 1
                    if self._completed_since_pause >= 50:
                        self._completed_since_pause = 0
                        should_pause = True
                if should_pause and not self._stop.is_set():
                    self._stop.wait(random.uniform(8.0, 12.0))
        finally:
            with self._active_lock:
                self._active_jobs.discard(job_id)
            self._wake.set()

    def maybe_start_auto_sync(self, settings: dict[str, Any]) -> bool:
        """Start the periodic subscription sync when due, on its own thread so downloads keep being dispatched."""
        if not self.auto_sync or not settings.get("auto_sync_subscriptions"):
            return False
        if self._auto_sync_thread and self._auto_sync_thread.is_alive():
            return False
        now = int(time.time())
        interval = max(6, min(168, int(settings.get("auto_sync_interval_hours") or 24))) * 3600
        if 0 <= now - int(settings.get("last_auto_sync_at") or 0) < interval:
            return False
        # Stamped before running: a crash or restart mid-run must not hammer Apple again right away.
        self.db.set_setting("last_auto_sync_at", now)
        self._auto_sync_thread = threading.Thread(
            target=self.auto_sync, args=(self._stop,), name="auretone-auto-sync", daemon=True
        )
        self._auto_sync_thread.start()
        return True

    def _loop(self) -> None:
        while not self._stop.is_set():
            settings = self.current_settings()
            self.maybe_start_auto_sync(settings)
            max_conc = max(1, min(4, int(settings.get("concurrency") or 2)))
            with self._active_lock:
                slots = max(0, max_conc - len(self._active_jobs))
                active_snapshot = set(self._active_jobs)

            if slots > 0:
                now = int(time.time())
                with self.db.read() as conn:
                    rows = conn.execute(
                        "SELECT id FROM jobs WHERE status = 'queued' AND scheduled_at <= ? "
                        "ORDER BY priority ASC, created_at ASC, rowid ASC LIMIT ?",
                        (now, slots + len(active_snapshot)),
                    ).fetchall()
                dispatched = 0
                for r in rows:
                    jid = str(r["id"])
                    if jid in active_snapshot:
                        continue
                    if dispatched >= slots:
                        break
                    with self._active_lock:
                        if jid in self._active_jobs:
                            continue
                        self._active_jobs.add(jid)
                    if self._executor:
                        self._executor.submit(self._run_and_release, jid)
                        dispatched += 1
            self._wake.wait(timeout=2.0)
            self._wake.clear()
