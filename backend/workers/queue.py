"""Persistent SQLite download queue with multi-region ISRC fallback and anti-throttle jitter."""

from __future__ import annotations

import json
import logging
import os
import random
import re
import shutil
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from backend.apple.account_pool import AccountPool
from backend.apple.amp_client import AmpCatalogClient, parse_apple_music_url
from backend.apple.hiro_runner import HiroDownloadResult, HiroError, HiroRunner
from backend.apple.storefronts import normalize_storefront
from backend.config import AuretoneConfig
from backend.db import Database
from backend.pipeline.audio import (
    AUDIO_EXTENSIONS,
    atomic_install_track,
    choose_track_path,
    detect_image_mime,
    maybe_simplify_lyrics,
    normalize_lyrics_text,
    prepare_cover_bytes,
    probe_audio_file,
    transcode_or_remux,
    verify_audio_full_decode,
    write_tags_and_cover,
)
from backend.pipeline.filters import (
    build_target_relpath,
    clean_one_line,
    normalize_artist_token,
    normalize_title,
    track_version_flags,
)
from backend.pipeline.lyrics import resolve_music_file
from backend.pipeline.matcher import TITLE_MATCH_DURATION_TOLERANCE_MS, duration_matches, match_library_tracks
from backend.pipeline.scanner import LibraryScanner
from backend.pipeline.trash import backup_file_to_trash, move_file_to_trash, prune_empty_parents

logger = logging.getLogger(__name__)

# Downloads nobody asked for explicitly. They stop once the accounts' daily quota is down to the reserve.
AUTOMATIC_SOURCES = ("prefetch", "album_open", "album_autocomplete", "auto_region_upgrade")
ALBUM_AUTOCOMPLETE_MODES = ("off", "album_only", "all")
SAME_SONG_RETRY_SECS = 3
QUOTA_RETRY_SECS = 60
REGION_UPGRADE_INTERVAL_SECS = 1800
PLAY_PROTECT_SECS = 15 * 60
RECENT_PLAY_MAX_ENTRIES = 2048
FULL_DECODE_VERIFY_TIMEOUT_SECS = 60.0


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
    strict_storefront: str = ""
    preserve_existing_identity: bool = False
    require_higher_quality: bool = False
    reject_lower_quality: bool = False
    job_source: str = ""
    expected_file_path: str = ""
    expected_mtime_ns: int = 0
    expected_file_size: int = 0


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
        self.region_upgrade: Callable[[threading.Event], None] | None = None
        self._region_upgrade_thread: threading.Thread | None = None
        self._auto_scan_thread: threading.Thread | None = None
        self._last_auto_scan_at: float = 0.0
        self.reconcile_subscription: Callable[[str | None], int] | None = None
        self.on_job_finished: Callable[[str, str, dict[str, Any], dict[str, Any], str], None] | None = None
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
        self._recent_plays_lock = threading.Lock()
        self._install_locks = [threading.Lock() for _ in range(64)]
        self._recent_plays: OrderedDict[str, float] = OrderedDict()
        self._recover_interrupted_jobs()

    def note_track_played(self, track_id: str) -> None:
        """Record an in-memory monotonic timestamp when a library track file is actively streamed."""
        tid = (track_id or "").strip()
        if not tid:
            return
        now = time.monotonic()
        with self._recent_plays_lock:
            self._recent_plays[tid] = now
            self._recent_plays.move_to_end(tid)
            while self._recent_plays:
                oldest_k, oldest_ts = next(iter(self._recent_plays.items()))
                if len(self._recent_plays) > RECENT_PLAY_MAX_ENTRIES or (now - oldest_ts >= PLAY_PROTECT_SECS):
                    self._recent_plays.pop(oldest_k, None)
                else:
                    break

    def play_protection_remaining_secs(self, track_id: str) -> int:
        """Seconds remaining in the 15-minute post-playback window for ``track_id`` (0 if unprotected)."""
        tid = (track_id or "").strip()
        if not tid:
            return 0
        now = time.monotonic()
        with self._recent_plays_lock:
            ts = self._recent_plays.get(tid)
            if ts is None:
                return 0
            elapsed = now - ts
            if elapsed >= PLAY_PROTECT_SECS:
                self._recent_plays.pop(tid, None)
                return 0
            return max(1, int(PLAY_PROTECT_SECS - elapsed))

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
            "auto_region_upgrade": True,  # auto-upgrade supplementary storefront tracks when primary has higher quality
            "auto_region_upgrade_unknown_source": False,  # also auto-check tracks with empty source_storefront
            "delete_replaced_files": True,  # fresh installs delete verified replacement backups; upgraded DBs keep False
            "last_region_upgrade_at": 0,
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
        item_duration_ms = item.get("duration_ms")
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
                        "SELECT id, title, album, duration_ms, file_path, quality_tier FROM tracks "
                        "WHERE title_norm = ? AND album_artist_norm = ? AND album = ?",
                        (title_norm, aa_norm, album_raw),
                    ).fetchall()
                    for row in rows:
                        if (
                            track_version_flags(row["title"], row["album"]) == want_flags
                            and duration_matches(item_duration_ms, row["duration_ms"])
                        ):
                            return {k: row[k] for k in ("id", "title", "file_path", "quality_tier")}
                rows = conn.execute(
                    "SELECT id, title, album, duration_ms, file_path, quality_tier FROM tracks "
                    "WHERE title_norm = ? AND album_artist_norm = ?",
                    (title_norm, aa_norm),
                ).fetchall()
                for row in rows:
                    if (
                        track_version_flags(row["title"], row["album"]) == want_flags
                        and duration_matches(item_duration_ms, row["duration_ms"])
                    ):
                        return {k: row[k] for k in ("id", "title", "file_path", "quality_tier")}
        return None

    def _discover_unindexed_disk_match(
        self,
        canonical_meta: dict[str, Any],
        output_format: str,
    ) -> dict[str, Any] | None:
        """在调用 Hiro 消耗账号日配额前，检查目标专辑目录中是否有对端刚同步但尚未扫盘入库的同曲音频。"""
        existing = self.find_existing_track(canonical_meta)
        if existing:
            return existing

        music_root = self.cfg.music_dir.resolve()
        if not music_root.is_dir():
            return None

        from backend.pipeline.filters import sanitize_path_segment
        from backend.pipeline.tombstones import parse_sync_conflict_filename

        ext = "m4a" if output_format == "alac" else "flac"
        artist = clean_one_line(canonical_meta.get("artist"), 200)
        album_artist = clean_one_line(canonical_meta.get("album_artist") or artist, 200)
        album = clean_one_line(canonical_meta.get("album"), 300)
        title = clean_one_line(canonical_meta.get("title"), 300)
        rel_date = clean_one_line(canonical_meta.get("release_date"), 32)
        year = rel_date[:4] if len(rel_date) >= 4 and rel_date[:4].isdigit() else ""

        expected_rel = build_target_relpath(
            artist=artist,
            album_artist=album_artist,
            album=album,
            title=title,
            ext=ext,
        )
        aa_seg = sanitize_path_segment(album_artist or artist, "Unknown Artist")
        alb_seg = sanitize_path_segment(album, "Singles")

        # 仅精确检查当前目标专辑可能落盘的目录（标准首字母分层目录及常见无首字母/带年份专辑目录），绝不触发全库阻塞扫盘
        candidate_dirs: list[Path] = [
            music_root / expected_rel.parent,
            music_root / aa_seg / alb_seg,
        ]
        if year:
            dated_alb = sanitize_path_segment(f"{year} - {album}", alb_seg)
            candidate_dirs.append(music_root / expected_rel.parent.parent / dated_alb)
            candidate_dirs.append(music_root / aa_seg / dated_alb)

        seen_dirs: set[Path] = set()
        candidates: list[tuple[Path, str, int, int]] = []
        for cdir in candidate_dirs:
            try:
                resolved_dir = cdir.resolve()
            except OSError:
                continue
            if (
                resolved_dir in seen_dirs
                or resolved_dir == music_root
                or not resolved_dir.is_relative_to(music_root)
                or not resolved_dir.is_dir()
            ):
                continue
            seen_dirs.add(resolved_dir)
            try:
                for entry in sorted(resolved_dir.iterdir(), key=lambda p: p.name):
                    name = entry.name
                    lower = name.lower()
                    if (
                        name.startswith(".")
                        or lower.startswith("~syncthing~")
                        or lower.endswith(".part")
                        or lower.endswith(".tmp")
                        or parse_sync_conflict_filename(name) is not None
                    ):
                        continue
                    if entry.suffix.lower() not in AUDIO_EXTENSIONS or not entry.is_file():
                        continue
                    resolved = entry.resolve()
                    if not resolved.is_relative_to(music_root):
                        continue
                    st = entry.stat()
                    if st.st_size <= 0:
                        continue
                    candidates.append((resolved, str(resolved.relative_to(music_root)), st.st_mtime_ns, st.st_size))
            except OSError:
                continue

        if not candidates:
            return None

        rels = [rel for _, rel, _, _ in candidates]
        placeholders = ",".join("?" for _ in rels)
        with self.db.read() as conn:
            indexed = {
                str(r["file_path"]): (int(r["mtime_ns"]), int(r["file_size"]))
                for r in conn.execute(
                    f"SELECT file_path, mtime_ns, file_size FROM tracks WHERE file_path IN ({placeholders})",
                    rels,
                ).fetchall()
            }

        newly_indexed = False
        for path, rel, mtime_ns, size in candidates:
            if indexed.get(rel) == (mtime_ns, size):
                continue
            try:
                self.scanner.index_single_file(path)
                newly_indexed = True
            except Exception:
                continue

        if not newly_indexed:
            return None
        return self.find_existing_track(canonical_meta)

    def library_matcher(self) -> Callable[[dict[str, Any]], bool]:
        """Bulk equivalent of ``find_existing_track(item) is not None`` over one snapshot of the tracks table."""
        isrcs: set[str] = set()
        apple_ids: set[str] = set()
        songs: dict[tuple[str, str, tuple[bool, bool, bool, bool]], list[int]] = {}
        with self.db.read() as conn:
            for r in conn.execute(
                "SELECT UPPER(isrc) AS isrc, apple_song_id, title, album, title_norm, album_artist_norm, duration_ms FROM tracks"
            ):
                if r["isrc"]:
                    isrcs.add(r["isrc"])
                if r["apple_song_id"]:
                    apple_ids.add(r["apple_song_id"])
                if r["title_norm"] and r["album_artist_norm"]:
                    key = (r["title_norm"], r["album_artist_norm"], track_version_flags(r["title"], r["album"]))
                    songs.setdefault(key, []).append(int(r["duration_ms"] or 0))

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
            durations = songs.get((title, artist, track_version_flags(title_raw, album_raw)))
            if not durations:
                return False
            item_duration_ms = item.get("duration_ms")
            return any(duration_matches(item_duration_ms, d) for d in durations)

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

    def has_running_replacement_job(self) -> bool:
        """True if any track replacement job (upgrade/audit/lyrics refresh) is actively running."""
        with self.db.read() as conn:
            row = conn.execute(
                """
                SELECT 1 FROM jobs
                WHERE status = 'running'
                  AND COALESCE(json_extract(payload_json, '$.replace_track_id'), '') != ''
                LIMIT 1
                """
            ).fetchone()
        return row is not None

    def clear_deleted_recordings(self, items: list[dict[str, Any]]) -> None:
        """Undo the deletion marks and subscription skips of songs that a user explicitly asked for."""
        from backend.apple.subscriptions import clear_subscription_recording_skips
        from backend.pipeline.tombstones import remove_matching_tombstones, tombstones_dir_for

        if not items:
            return
        music_dir = getattr(self.db, "music_dir", None)
        has_tombstone_dir = bool(music_dir and tombstones_dir_for(Path(music_dir)).is_dir())
        if hasattr(self.db, "deleted_recording_matcher"):
            is_deleted = self.db.deleted_recording_matcher()
            for item in items:
                if is_deleted(item):
                    self.db.clear_deleted_recording(item)
                elif has_tombstone_dir and music_dir is not None:
                    # 防止对端刚同步来墓碑文件、本端尚未执行增量扫盘时用户就主动重下导致残留墓碑
                    remove_matching_tombstones(Path(music_dir), item)
        affected_artists = clear_subscription_recording_skips(self.db, items)
        if self.reconcile_subscription:
            for aid in affected_artists:
                try:
                    self.reconcile_subscription(aid)
                except Exception:
                    logger.debug("Reconciling subscription %s after clear_deleted_recordings failed", aid)

    def claim_song(self, payload: dict[str, Any], *, user_id: str, priority: int) -> tuple[str, bool]:
        """Reserve a song for an immediate download outside the queue: (job ID, whether the caller has to run it).

        If the song is being downloaded already, that job's ID is returned. A job still waiting in the queue is taken over.
        """
        if payload.get("source") not in AUTOMATIC_SOURCES:
            self.clear_deleted_recordings([payload])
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

    @staticmethod
    def _is_unknown_source_track(conn: Any, track_id: str) -> bool:
        if not track_id:
            return False
        row = conn.execute("SELECT source_storefront FROM tracks WHERE id = ?", (track_id,)).fetchone()
        return bool(row) and not str(row["source_storefront"] or "").strip()

    def _claim_queued(self, job_id: str) -> bool:
        """Mark a queued job as running unless it was cancelled or taken over, or has to wait."""
        settings = self.current_settings()
        reserve = int(settings.get("auto_quota_reserve") or 0)
        remaining = self.pool.remaining_quota()
        now = int(time.time())
        with self.db.write() as conn:
            row = conn.execute("SELECT payload_json FROM jobs WHERE id = ? AND status = 'queued'", (job_id,)).fetchone()
            if not row:
                return False
            payload = json.loads(row["payload_json"] or "{}")
            source = str(payload.get("source") or "")
            strict_sf = normalize_storefront(payload.get("strict_storefront") or "")
            defer_to = 0
            if any(j["status"] == "running" for j in self._active_jobs_of(conn, payload, exclude=job_id)):
                defer_to = now + SAME_SONG_RETRY_SECS  # by then it is in the library and this job ends as a duplicate
            elif source == "auto_region_upgrade":
                rep_id = str(payload.get("replace_track_id") or "").strip()
                if not bool(settings.get("auto_region_upgrade", True)):
                    defer_to = now + 300
                elif (
                    not bool(settings.get("auto_region_upgrade_unknown_source", False))
                    and self._is_unknown_source_track(conn, rep_id)
                ):
                    defer_to = now + 300
                elif rep_id and self.play_protection_remaining_secs(rep_id) > 0:
                    defer_to = now + PLAY_PROTECT_SECS
                else:
                    auto_ph = ",".join("?" for _ in AUTOMATIC_SOURCES)
                    has_fg = conn.execute(
                        f"SELECT 1 FROM jobs WHERE id != ? AND status IN ('queued', 'running') AND ("
                        f"kind = 'ondemand' OR COALESCE(json_extract(payload_json, '$.source'), '') NOT IN ({auto_ph})"
                        f") LIMIT 1",
                        [job_id, *AUTOMATIC_SOURCES],
                    ).fetchone()
                    if has_fg:
                        defer_to = now + 30
                    else:
                        sf = strict_sf or normalize_storefront(payload.get("storefront") or "")
                        primary_rem = self.pool.remaining_quota_for_storefront(sf) if sf else 0
                        running = conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'running'").fetchone()[0]
                        if not sf or primary_rem - running <= reserve:
                            resume_at = self.pool.next_storefront_available_at(sf, min_remaining=reserve + 1) if sf else None
                            defer_to = max(now + QUOTA_RETRY_SECS, resume_at) if resume_at else (now + 300)
            elif source in AUTOMATIC_SOURCES:
                running = conn.execute("SELECT COUNT(*) FROM jobs WHERE status = 'running'").fetchone()[0]
                if remaining - running < reserve:  # running jobs are about to use up quota as well
                    defer_to = now + QUOTA_RETRY_SECS
            elif strict_sf and not self.pool.select_candidates(preferred_storefront=strict_sf, strict_storefront=True):
                resume_at = self.pool.next_storefront_available_at(strict_sf)
                if resume_at is not None:
                    defer_to = max(now + QUOTA_RETRY_SECS, resume_at)
            if defer_to:
                conn.execute("UPDATE jobs SET scheduled_at = ?, updated_at = ? WHERE id = ?", (defer_to, now, job_id))
                return False
            conn.execute("UPDATE jobs SET status = 'running', started_at = ?, updated_at = ? WHERE id = ?", (now, now, job_id))
        return True

    def enqueue_batch(self, items: list[dict[str, Any]], *, user_id: str = "", priority: int = 100) -> dict[str, Any]:
        now = int(time.time())
        queued_ids: list[str] = []
        skipped = 0
        deleted_matcher = (
            self.db.deleted_recording_matcher()
            if hasattr(self.db, "deleted_recording_matcher")
            else (lambda _it: False)
        )
        to_clear_deleted: list[dict[str, Any]] = []
        with self.db.write() as conn:
            active: set[tuple[str, str]] = set()
            automatic: dict[tuple[str, str], str] = {}  # songs waiting in jobs nobody asked for explicitly
            for r in conn.execute("SELECT id, status, payload_json FROM jobs WHERE status IN ('queued', 'running')"):
                payload = json.loads(r["payload_json"] or "{}")
                keys = self._dedupe_keys(payload)
                active.update(keys)
                if r["status"] == "queued" and payload.get("source") in AUTOMATIC_SOURCES and not payload.get("replace_track_id"):
                    automatic.update({key: r["id"] for key in keys})
            for raw in items:
                if not isinstance(raw, dict):
                    continue
                if not clean_one_line(raw.get("title"), 300) and not clean_one_line(raw.get("apple_song_id") or raw.get("view_url"), 300):
                    continue
                keys = self._dedupe_keys(raw)
                # An upgrade is only a repeat of the same upgrade: the song it replaces is in the library anyway.
                upgrade = bool(raw.get("replace_track_id"))
                is_auto = raw.get("source") in AUTOMATIC_SOURCES
                if is_auto and not upgrade and deleted_matcher(raw):
                    skipped += 1
                    continue
                if not is_auto and not upgrade:
                    to_clear_deleted.append(raw)
                repeated = active.intersection(k for k in keys if k[0] == "replace" or not upgrade)
                if repeated or (not upgrade and self.find_existing_track(raw)):
                    waiting = next((automatic[k] for k in keys if k in automatic), None)
                    if waiting and not upgrade and not is_auto:  # now it is asked for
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
        self.clear_deleted_recordings(to_clear_deleted)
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
            row = conn.execute(
                "SELECT payload_json FROM jobs WHERE id = ? AND status IN ('failed', 'cancelled')",
                (job_id,),
            ).fetchone()
            changed = conn.execute(
                "UPDATE jobs SET status = 'queued', error = '', attempts = 0, scheduled_at = ?, updated_at = ? "
                "WHERE id = ? AND status IN ('failed', 'cancelled')",
                (now, now, job_id),
            ).rowcount
            if changed and row:
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                except Exception:
                    payload = {}
                rep_id = str(payload.get("replace_track_id") or "").strip()
                if payload.get("source") == "auto_region_upgrade" and rep_id:
                    conn.execute(
                        "UPDATE region_upgrade_checks SET status = 'queued', attempts = 0, next_check_at = 0, "
                        "note = '', updated_at = ? WHERE track_id = ?",
                        (now, rep_id),
                    )
        if changed:
            self._wake.set()
        return bool(changed)

    def cancel_job(self, job_id: str) -> bool:
        now = int(time.time())
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT payload_json FROM jobs WHERE id = ? AND status = 'queued'",
                (job_id,),
            ).fetchone()
            changed = conn.execute(
                "UPDATE jobs SET status = 'cancelled', updated_at = ? WHERE id = ? AND status = 'queued'",
                (now, job_id),
            ).rowcount
            if changed and row:
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                except Exception:
                    payload = {}
                rep_id = str(payload.get("replace_track_id") or "").strip()
                if payload.get("source") == "auto_region_upgrade" and rep_id:
                    from backend.pipeline.region_upgrade import CANCELLED_PAUSE_SECS

                    conn.execute(
                        "UPDATE region_upgrade_checks SET status = 'cancelled', next_check_at = ?, "
                        "note = '用户已取消，30 天内不自动重试', updated_at = ? WHERE track_id = ?",
                        (now + CANCELLED_PAUSE_SECS, now, rep_id),
                    )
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
                from backend.pipeline.region_upgrade import UPGRADE_DURATION_TOLERANCE_MS, duration_diff_ms

                def _rank(m: dict[str, Any]) -> tuple[int, int, int, int]:
                    # One ISRC can also cover an edited or extended cut on a compilation: the length asked for comes
                    # before quality. Among equally long ones, prefer higher quality and then the very same release.
                    diff = duration_diff_ms(m.get("duration_ms"), payload.get("duration_ms"))
                    off = 0 if diff is None or abs(diff) <= UPGRADE_DURATION_TOLERANCE_MS else abs(diff)
                    traits = m.get("audio_traits") or []
                    quality = 0 if "hi-res-lossless" in traits else (1 if "lossless" in traits else 2)
                    return off, quality, 0 if str(m.get("apple_song_id") or "") == song_id else 1, abs(diff or 0)

                chosen = min(matches, key=_rank)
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

    def _defer_job(self, job_id: str, scheduled_at: int, *, undo_attempt: bool = False) -> None:
        now = int(time.time())
        with self.db.write() as conn:
            if undo_attempt:
                conn.execute(
                    "UPDATE jobs SET status = 'queued', attempts = MAX(0, attempts - 1), started_at = 0, "
                    "scheduled_at = ?, updated_at = ? WHERE id = ?",
                    (scheduled_at, now, job_id),
                )
            else:
                conn.execute(
                    "UPDATE jobs SET status = 'queued', started_at = 0, scheduled_at = ?, updated_at = ? WHERE id = ?",
                    (scheduled_at, now, job_id),
                )

    def install_lock(self, path: Path) -> threading.Lock:
        """Hold while choosing the file name of a song and putting it there; "x.flac" and "x (2).flac" share a lock."""
        name = re.sub(r"( \(\d+\))+$", "", path.stem)  # all of them, as a title may end in "(2024)" itself
        return self._install_locks[hash((path.parent.name, name)) % len(self._install_locks)]

    def _backup_file_to_trash(self, audio_path: Path, *, tag: str) -> Path:
        """Atomically copy ``audio_path`` (and sidecar .lrc if present) into trash_dir and verify size."""
        return backup_file_to_trash(audio_path, self.cfg.trash_dir, tag=tag)

    def _record_auto_no_upgrade(
        self,
        track_id: str,
        target_storefront: str,
        *,
        song_id: str = "",
        spec: Any = None,
        mtime_ns: int = 0,
        file_size: int = 0,
        note: str = "",
    ) -> None:
        if not track_id:
            return
        now = int(time.time())
        p_bd = int(spec.bit_depth) if spec is not None else 0
        p_sr = int(spec.sample_rate) if spec is not None else 0
        p_hr = 1 if (spec is not None and spec.hi_res_lossless) else 0
        p_ll = 1 if (spec is not None and spec.is_lossless) else 0
        with self.db.write() as conn:
            if not conn.execute("SELECT 1 FROM tracks WHERE id = ?", (track_id,)).fetchone():
                return
            conn.execute(
                """
                INSERT INTO region_upgrade_checks (
                    track_id, target_storefront, status, primary_song_id,
                    primary_bit_depth, primary_sample_rate, primary_hi_res, primary_is_lossless,
                    file_mtime_ns, file_size, checked_at, next_check_at, attempts, note, updated_at
                ) VALUES (?, ?, 'no_upgrade', ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?)
                ON CONFLICT(track_id) DO UPDATE SET
                    target_storefront = excluded.target_storefront,
                    status = 'no_upgrade',
                    primary_bit_depth = excluded.primary_bit_depth,
                    primary_sample_rate = excluded.primary_sample_rate,
                    primary_hi_res = excluded.primary_hi_res,
                    primary_is_lossless = excluded.primary_is_lossless,
                    file_mtime_ns = excluded.file_mtime_ns,
                    file_size = excluded.file_size,
                    checked_at = excluded.checked_at,
                    next_check_at = 0,
                    attempts = 0,
                    note = excluded.note,
                    updated_at = excluded.updated_at
                """,
                (
                    track_id,
                    target_storefront,
                    song_id,
                    p_bd,
                    p_sr,
                    p_hr,
                    p_ll,
                    mtime_ns,
                    file_size,
                    now,
                    note[:300],
                    now,
                ),
            )

    def _release_queued_check(
        self,
        track_id: str,
        *,
        status: str = "pending",
        next_check_at: int = 0,
        note: str = "",
    ) -> None:
        """Ensure region_upgrade_checks does not stay stuck in 'queued' once its job ends without upgrading."""
        if not track_id:
            return
        now = int(time.time())
        with self.db.write() as conn:
            conn.execute(
                "UPDATE region_upgrade_checks SET status = ?, next_check_at = ?, note = ?, updated_at = ? "
                "WHERE track_id = ? AND status = 'queued'",
                (status, next_check_at, note[:300], now, track_id),
            )

    def fetch_source(self, job_id: str) -> FetchedSource | dict[str, Any]:
        """First half of a job: download the original audio. Returns the outcome instead if the job ends here."""
        now = int(time.time())
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if not row or row["status"] not in ("queued", "running"):
            return {"ok": False, "skipped": True}
        payload = json.loads(row["payload_json"] or "{}")

        settings = self.current_settings()
        output_format = str(settings.get("output_format") or "flac").lower()
        if output_format not in ("flac", "alac"):
            output_format = "flac"
        metadata_lang = str(settings.get("metadata_lang") or self.cfg.default_metadata_lang)
        simplify_lyrics = bool(settings.get("simplify_lyrics", False))
        write_lrc = bool(settings.get("write_lrc"))

        job_source = str(payload.get("source") or "")
        is_auto_region_upgrade = job_source == "auto_region_upgrade"
        strict_sf = normalize_storefront(payload.get("strict_storefront") or "")
        preserve_identity = bool(payload.get("preserve_existing_identity") or is_auto_region_upgrade)
        require_higher_quality = bool(payload.get("require_higher_quality") or is_auto_region_upgrade)
        reject_lower_quality = bool(payload.get("reject_lower_quality") or require_higher_quality)
        replace_track_id = str(payload.get("replace_track_id") or "").strip()

        # Respect auto_region_upgrade toggle even for already-queued jobs (do not consume attempts or download).
        if is_auto_region_upgrade and not bool(settings.get("auto_region_upgrade", True)):
            self._defer_job(job_id, now + 300)
            return {"ok": False, "skipped": True, "deferred": True, "reason": "auto_region_upgrade_disabled"}

        # Respect auto_region_upgrade_unknown_source toggle for already-queued unknown-source jobs.
        if (
            is_auto_region_upgrade
            and replace_track_id
            and not bool(settings.get("auto_region_upgrade_unknown_source", False))
        ):
            with self.db.read() as conn:
                is_unknown_src = self._is_unknown_source_track(conn, replace_track_id)
            if is_unknown_src:
                self._defer_job(job_id, now + 300)
                return {
                    "ok": False,
                    "skipped": True,
                    "deferred": True,
                    "reason": "auto_region_upgrade_unknown_source_disabled",
                }

        # Defer auto-upgrade if this track was streamed within the last 15 minutes (protects active playback).
        if is_auto_region_upgrade and replace_track_id and self.play_protection_remaining_secs(replace_track_id) > 0:
            defer_to = now + PLAY_PROTECT_SECS
            self._defer_job(job_id, defer_to)
            return {"ok": False, "deferred": True, "scheduled_at": defer_to, "reason": "recently_played"}

        # Snapshot and validate target track before downloading or consuming quota/attempts.
        expected_file_path = ""
        expected_mtime_ns = 0
        expected_file_size = 0
        local_duration_ms = 0
        if replace_track_id and preserve_identity:
            with self.db.read() as conn:
                old_row = conn.execute(
                    "SELECT id, file_path, source_storefront, duration_ms, mtime_ns, file_size FROM tracks WHERE id = ?",
                    (replace_track_id,),
                ).fetchone()
            old_file = resolve_music_file(self.cfg.music_dir, old_row["file_path"]) if old_row else None
            if not old_row or not old_file:
                res = {"action": "aborted_missing_target", "replaced_track_id": replace_track_id}
                self._mark_succeeded(job_id, "", res)
                if is_auto_region_upgrade and old_row:
                    self._release_queued_check(
                        replace_track_id,
                        status="error",
                        next_check_at=now + REGION_UPGRADE_INTERVAL_SECS,
                        note="磁盘文件缺失，待扫盘后重检",
                    )
                return {"ok": True, **res}
            if is_auto_region_upgrade and strict_sf and str(old_row["source_storefront"] or "").upper() == strict_sf:
                res = {
                    "action": "aborted_already_upgraded",
                    "replaced_track_id": replace_track_id,
                    "source_storefront": strict_sf,
                }
                self._mark_succeeded(job_id, "", res)
                self._release_queued_check(replace_track_id, status="no_upgrade", next_check_at=0, note="已为主区版本")
                return {"ok": True, **res}
            expected_file_path = str(old_row["file_path"])
            expected_mtime_ns = int(old_row["mtime_ns"] or 0)
            expected_file_size = int(old_row["file_size"] or 0)
            local_duration_ms = int(old_row["duration_ms"] or 0)
            if is_auto_region_upgrade and local_duration_ms <= 0:
                res = {"action": "aborted_unknown_duration", "replaced_track_id": replace_track_id}
                self._mark_succeeded(job_id, "", res)
                self._record_auto_no_upgrade(
                    replace_track_id,
                    strict_sf or normalize_storefront(payload.get("storefront") or ""),
                    song_id=clean_one_line(payload.get("apple_song_id"), 32),
                    mtime_ns=expected_mtime_ns,
                    file_size=expected_file_size,
                    note="本地曲目时长未知，未自动替换",
                )
                return {"ok": True, **res}
            # Check disk mtime/size against DB BEFORE calling Hiro so stale-disk files consume 0 download quota.
            disk_stat = old_file.stat()
            if (expected_mtime_ns and disk_stat.st_mtime_ns != expected_mtime_ns) or (
                expected_file_size and disk_stat.st_size != expected_file_size
            ):
                res = {"action": "aborted_target_changed", "replaced_track_id": replace_track_id}
                self._mark_succeeded(job_id, "", res)
                if is_auto_region_upgrade:
                    self._release_queued_check(
                        replace_track_id,
                        status="pending",
                        next_check_at=now + REGION_UPGRADE_INTERVAL_SECS,
                        note="磁盘文件与索引不一致，待扫盘后重检",
                    )
                return {"ok": True, **res}
        elif replace_track_id:
            with self.db.read() as conn:
                old_exists = conn.execute("SELECT 1 FROM tracks WHERE id = ?", (replace_track_id,)).fetchone()
            if not old_exists:
                res = {"action": "aborted_missing_target", "replaced_track_id": replace_track_id}
                self._mark_succeeded(job_id, "", res)
                return {"ok": True, **res}

        # Enforce strict storefront and primary quota reserve BEFORE incrementing attempts or touching Hiro.
        preferred_sf = strict_sf or str(payload.get("storefront") or "").upper()
        if strict_sf:
            if is_auto_region_upgrade:
                reserve = int(settings.get("auto_quota_reserve") or 0)
                primary_rem = self.pool.remaining_quota_for_storefront(strict_sf)
                if primary_rem <= reserve:
                    resume_at = self.pool.next_storefront_available_at(strict_sf, min_remaining=reserve + 1)
                    defer_to = max(now + QUOTA_RETRY_SECS, resume_at) if resume_at else (now + 300)
                    self._defer_job(job_id, defer_to)
                    return {"ok": False, "deferred": True, "scheduled_at": defer_to, "reason": "primary_quota_reserve"}
            candidates = self.pool.select_candidates(preferred_storefront=strict_sf, strict_storefront=True)
            if not candidates:
                resume_at = self.pool.next_storefront_available_at(strict_sf)
                if resume_at is not None:
                    defer_to = max(now + QUOTA_RETRY_SECS, resume_at)
                    self._defer_job(job_id, defer_to)
                    return {
                        "ok": False,
                        "deferred": True,
                        "scheduled_at": defer_to,
                        "reason": "storefront_quota_or_cooldown",
                    }
                if is_auto_region_upgrade:
                    defer_to = now + 1800
                    self._defer_job(job_id, defer_to)
                    return {"ok": False, "deferred": True, "scheduled_at": defer_to, "reason": "no_primary_account"}
                msg = f"没有可用的 {strict_sf} 区已登录账号（升级任务不会回退到其他区）"
                self._mark_failed(job_id, msg)
                return {"ok": False, "error": msg}
        else:
            candidates = self.pool.select_candidates(preferred_storefront=preferred_sf)
            if not candidates:
                # Every account is cooling down or out of quota: wait for the first one instead of failing the whole queue.
                resume_at = self.pool.next_available_at()
                if resume_at is not None:
                    defer_to = max(now + QUOTA_RETRY_SECS, resume_at)
                    self._defer_job(job_id, defer_to)
                    return {"ok": False, "deferred": True, "scheduled_at": defer_to, "reason": "accounts_unavailable"}

        # Protect legacy queued auto-upgrade jobs (created before duration verification existed) before consuming quota.
        if (
            is_auto_region_upgrade
            and replace_track_id
            and local_duration_ms > 0
            and not payload.get("duration_verified")
        ):
            from backend.pipeline.region_upgrade import (
                UPGRADE_DURATION_TOLERANCE_MS,
                duration_diff_ms,
                format_duration_diff_secs,
            )

            check_sf = strict_sf or preferred_sf
            check_song_id = clean_one_line(payload.get("apple_song_id"), 32)
            if not check_song_id and payload.get("view_url"):
                try:
                    parsed = parse_apple_music_url(str(payload.get("view_url") or ""))
                    if parsed.get("kind") == "song":
                        check_song_id = parsed.get("id") or ""
                except Exception:
                    check_song_id = ""
            if check_song_id and check_sf:
                try:
                    looked = self.amp.lookup_song(check_song_id, check_sf, metadata_lang)
                except Exception:
                    looked = None
                if looked is not None:
                    diff = duration_diff_ms(looked.get("duration_ms"), local_duration_ms)
                    if diff is not None and abs(diff) > UPGRADE_DURATION_TOLERANCE_MS:
                        reason = f"旧版待升记录时长不同（差 {format_duration_diff_secs(diff)} 秒），已取消本次下载并重检"
                        res = {
                            "action": "aborted_duration_mismatch",
                            "replaced_track_id": replace_track_id,
                            "duration_diff_ms": diff,
                        }
                        self._mark_succeeded(job_id, "", res)
                        self._release_queued_check(replace_track_id, status="pending", next_check_at=0, note=reason)
                        return {"ok": True, **res}

        with self.db.write() as conn:
            cur = conn.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
            if not cur or cur["status"] not in ("queued", "running"):
                return {"ok": False, "skipped": True}
            conn.execute(
                "UPDATE jobs SET status = 'running', attempts = attempts + 1, started_at = ?, updated_at = ? WHERE id = ?",
                (now, now, job_id),
            )

        job_started = time.monotonic()
        work_dir = self.cfg.staging_dir / job_id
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

            if not candidates:
                raise RuntimeError("没有可用的已登录 Apple Music 账号（请检查账号登录状态、日配额或冷却状态）")

            # Build localized canonical metadata (decoupled from download account storefront!)
            canonical_meta = self._enrich_canonical_meta(
                payload,
                preferred_sf or candidates[0]["storefront"],
                metadata_lang,
            )

            # 调用 Hiro 下载消耗日配额前，先检查磁盘是否已有对端通过 Syncthing 同步来的同曲文件
            if not replace_track_id:
                disk_existing = self._discover_unindexed_disk_match(canonical_meta, output_format)
                if disk_existing:
                    res = {
                        "action": "skipped_duplicate",
                        "track_id": disk_existing["id"],
                        "file_path": disk_existing["file_path"],
                    }
                    self._mark_succeeded(job_id, "", res)
                    return {"ok": True, **res}

            cover_request = self._request_cover(str(canonical_meta.get("cover_url") or ""))
            dl_result = None
            winning_acc: dict[str, Any] | None = None
            tried_storefronts: list[str] = []
            last_error = "所有可用区服账号均未能下载该曲目"
            saw_rate_limit = False
            saw_non_rate_limit = False

            for acc in candidates:
                sf = acc["storefront"]
                if strict_sf and sf != strict_sf:
                    continue
                target_url, alt_song = self._resolve_target_for_storefront(canonical_meta, sf, metadata_lang)
                if not target_url:
                    tried_storefronts.append(f"{sf}:no_isrc_match")
                    saw_non_rate_limit = True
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
                        saw_rate_limit = True
                        self.pool.record_failure(acc["id"], exc.message, rate_limited=True)
                        continue
                    saw_non_rate_limit = True
                    if exc.unavailable:
                        # Territory/catalog unavailability: do not penalize the account; fall through to next storefront!
                        continue
                    self.pool.record_failure(acc["id"], exc.message, rate_limited=False)
                    continue

            if dl_result is None or winning_acc is None:
                if strict_sf and saw_rate_limit and not saw_non_rate_limit:
                    resume_at = self.pool.next_storefront_available_at(strict_sf) or (now + 300)
                    defer_to = max(now + QUOTA_RETRY_SECS, resume_at)
                    self._defer_job(job_id, defer_to, undo_attempt=True)
                    return {"ok": False, "deferred": True, "scheduled_at": defer_to, "reason": "storefront_cooldown"}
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
                strict_storefront=strict_sf,
                preserve_existing_identity=preserve_identity,
                require_higher_quality=require_higher_quality,
                reject_lower_quality=reject_lower_quality,
                job_source=job_source,
                expected_file_path=expected_file_path,
                expected_mtime_ns=expected_mtime_ns,
                expected_file_size=expected_file_size,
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

            old_row: dict[str, Any] | None = None
            old_file: Path | None = None
            old_probed: dict[str, Any] | None = None
            if replace_track_id:
                with self.db.read() as conn:
                    raw_old = conn.execute("SELECT * FROM tracks WHERE id = ?", (replace_track_id,)).fetchone()
                old_row = dict(raw_old) if raw_old else None
                old_file = resolve_music_file(self.cfg.music_dir, old_row["file_path"]) if old_row else None

                # If the replacement target track was deleted while this job was running, never re-install it.
                if not old_row:
                    res = {"action": "aborted_missing_target", "replaced_track_id": replace_track_id}
                    self._mark_succeeded(job_id, winning_acc["id"], res)
                    return {"ok": True, **res}

                # Abort safely if original track was deleted, moved, or concurrently modified during download.
                if source.preserve_existing_identity or source.job_source == "auto_region_upgrade":
                    now_arch = int(time.time())
                    if not old_row or not old_file:
                        res = {"action": "aborted_missing_target", "replaced_track_id": replace_track_id}
                        self._mark_succeeded(job_id, winning_acc["id"], res)
                        if source.job_source == "auto_region_upgrade" and old_row:
                            self._release_queued_check(
                                replace_track_id,
                                status="error",
                                next_check_at=now_arch + REGION_UPGRADE_INTERVAL_SECS,
                                note="下载期间磁盘文件缺失",
                            )
                        return {"ok": True, **res}
                    if source.expected_file_path and str(old_row["file_path"]) != source.expected_file_path:
                        res = {"action": "aborted_target_changed", "replaced_track_id": replace_track_id}
                        self._mark_succeeded(job_id, winning_acc["id"], res)
                        if source.job_source == "auto_region_upgrade":
                            self._release_queued_check(
                                replace_track_id, status="pending", next_check_at=0, note="下载期间文件路径已变更，待重检"
                            )
                        return {"ok": True, **res}
                    if (
                        source.job_source == "auto_region_upgrade"
                        and source.strict_storefront
                        and str(old_row["source_storefront"] or "").upper() == source.strict_storefront
                    ):
                        res = {
                            "action": "aborted_already_upgraded",
                            "replaced_track_id": replace_track_id,
                            "source_storefront": source.strict_storefront,
                        }
                        self._mark_succeeded(job_id, winning_acc["id"], res)
                        self._release_queued_check(
                            replace_track_id, status="no_upgrade", next_check_at=0, note="已为主区版本"
                        )
                        return {"ok": True, **res}
                    if source.expected_mtime_ns:
                        disk_mtime = old_file.stat().st_mtime_ns
                        db_mtime = int(old_row["mtime_ns"] or 0)
                        if db_mtime != source.expected_mtime_ns or disk_mtime != source.expected_mtime_ns:
                            res = {"action": "aborted_target_changed", "replaced_track_id": replace_track_id}
                            self._mark_succeeded(job_id, winning_acc["id"], res)
                            if source.job_source == "auto_region_upgrade":
                                # Re-evaluate immediately if DB already matches disk (e.g. tag edit), else back off until scan.
                                next_at = 0 if disk_mtime == db_mtime else (now_arch + REGION_UPGRADE_INTERVAL_SECS)
                                self._release_queued_check(
                                    replace_track_id,
                                    status="pending",
                                    next_check_at=next_at,
                                    note="下载期间曲目已变动，待重检",
                                )
                            return {"ok": True, **res}

                if old_file and old_file.is_file():
                    old_probed = probe_audio_file(old_file, self.cfg.music_dir)

            raw_probed: dict[str, Any] | None = None
            new_probed: dict[str, Any] | None = None
            if replace_track_id and old_probed is not None:
                raw_probed = probe_audio_file(dl_result.audio_path, dl_result.audio_path.parent)
                new_probed = probe_audio_file(processed, processed.parent)

            # Pre-install duration guard (auto-upgrade only; manual upgrades are never rejected for duration).
            if replace_track_id and source.job_source == "auto_region_upgrade" and old_probed is not None and new_probed is not None:
                from backend.pipeline.region_upgrade import (
                    UPGRADE_DURATION_TOLERANCE_MS,
                    duration_diff_ms,
                    format_duration_diff_secs,
                )

                old_dur = int(old_probed.get("duration_ms") or 0)
                new_dur = int(new_probed.get("duration_ms") or (raw_probed or {}).get("duration_ms") or 0)
                diff = duration_diff_ms(new_dur, old_dur)
                if diff is None or abs(diff) > UPGRADE_DURATION_TOLERANCE_MS:
                    reason = (
                        "落盘核对时长未知，未自动替换"
                        if diff is None
                        else f"落盘核对实际时长不同（差 {format_duration_diff_secs(diff)} 秒），未自动替换"
                    )
                    self._record_auto_no_upgrade(
                        replace_track_id,
                        winning_acc["storefront"],
                        song_id=str(canonical_meta.get("apple_song_id") or ""),
                        mtime_ns=int(old_probed["mtime_ns"]),
                        file_size=int(old_probed["file_size"]),
                        note=reason,
                    )
                    res = {
                        "action": "skipped_duration_mismatch",
                        "replaced_track_id": replace_track_id,
                        "old_duration_ms": old_dur,
                        "new_duration_ms": new_dur,
                        "duration_diff_ms": diff,
                        "source_storefront": winning_acc["storefront"],
                        "account_id": winning_acc["id"],
                    }
                    self._mark_succeeded(job_id, winning_acc["id"], res)
                    return {"ok": True, **res}

            # Final pre-install quality verification against BOTH the downloaded source file (catches lossy AAC
            # before FLAC transcoding could mask its codec) and the transcoded output file.
            # Auto-upgrade requires strictly higher spec; manual upgrade allows same-spec replacement but always rejects downgrades.
            if (
                replace_track_id
                and (source.require_higher_quality or source.reject_lower_quality)
                and old_probed is not None
                and raw_probed is not None
                and new_probed is not None
            ):
                from backend.pipeline.region_upgrade import format_audio_spec, is_strictly_higher, spec_from_track

                old_spec = spec_from_track(old_probed)
                raw_spec = spec_from_track(raw_probed)
                new_spec = spec_from_track(new_probed)
                # Use the weaker of raw download and transcoded output as the true achieved spec.
                effective_spec = raw_spec if is_strictly_higher(new_spec, raw_spec) else new_spec
                effective_tier = str((raw_probed if effective_spec == raw_spec else new_probed).get("quality_tier") or "")
                is_downgrade = is_strictly_higher(old_spec, effective_spec)
                fails_strict = source.require_higher_quality and not is_strictly_higher(effective_spec, old_spec)
                if fails_strict or (source.reject_lower_quality and is_downgrade):
                    old_label = format_audio_spec(old_spec, fallback_tier=str(old_probed.get("quality_tier") or ""))
                    new_label = format_audio_spec(effective_spec, fallback_tier=effective_tier)
                    if source.job_source == "auto_region_upgrade":
                        self._record_auto_no_upgrade(
                            replace_track_id,
                            winning_acc["storefront"],
                            song_id=str(canonical_meta.get("apple_song_id") or ""),
                            spec=effective_spec,
                            mtime_ns=int(old_probed["mtime_ns"]),
                            file_size=int(old_probed["file_size"]),
                            note=f"落盘核对未更高（{new_label} ≤ {old_label}）",
                        )
                    action = "skipped_not_higher" if source.require_higher_quality else "skipped_lower_quality"
                    res = {
                        "action": action,
                        "replaced_track_id": replace_track_id,
                        "old_spec": old_label,
                        "new_spec": new_label,
                        "source_storefront": winning_acc["storefront"],
                        "account_id": winning_acc["id"],
                    }
                    self._mark_succeeded(job_id, winning_acc["id"], res)
                    return {"ok": True, **res}

            # Prepare tags, cover and lyrics. When preserving identity, keep existing library metadata/cover/lyrics.
            self._set_live(job_id, stage="tagging", stage_label="写入中文标签、封面与歌词", percent=84)
            tag_meta = dict(canonical_meta)
            lyrics_to_write = dl_result.lyrics_lrc
            if source.preserve_existing_identity and old_row and old_probed and old_file:
                try:
                    existing_artists = json.loads(old_row.get("artists_json") or "[]")
                    if not isinstance(existing_artists, list) or not existing_artists:
                        existing_artists = [old_row["artist"]]
                except Exception:
                    existing_artists = [old_row["artist"]]
                tag_meta = {
                    "title": old_row["title"],
                    "artist": old_row["artist"],
                    "artists": existing_artists,
                    "album": old_row["album"],
                    "album_artist": old_row["album_artist"] or old_row["artist"],
                    "track_no": int(old_row["track_no"] or 0),
                    "disc_no": int(old_row["disc_no"] or 1),
                    "release_date": str(old_row["release_date"] or ""),
                    "genre": str(old_row["genre"] or ""),
                    "isrc": str(old_row["isrc"] or canonical_meta.get("isrc") or ""),
                    "apple_song_id": str(canonical_meta.get("apple_song_id") or old_row["apple_song_id"] or ""),
                    "source_storefront": winning_acc["storefront"],
                }
                existing_cover = old_probed.get("cover_bytes") or b""
                if existing_cover:
                    cover_bytes = existing_cover
                    cover_mime = detect_image_mime(existing_cover)
                else:
                    cover_bytes, cover_mime = self._get_or_fetch_cover(
                        str(canonical_meta.get("cover_url") or ""),
                        dl_result.cover_bytes,
                        source.cover,
                    )
                old_embedded = str(old_probed.get("embedded_lyrics") or "")
                old_sidecar = ""
                if not old_embedded.strip() and old_file.with_suffix(".lrc").is_file():
                    try:
                        old_sidecar = normalize_lyrics_text(
                            old_file.with_suffix(".lrc").read_text(encoding="utf-8", errors="replace")
                        )
                    except OSError:
                        old_sidecar = ""
                from backend.pipeline.region_upgrade import UPGRADE_DURATION_TOLERANCE_MS, duration_diff_ms

                dur_diff = duration_diff_ms(
                    (new_probed or {}).get("duration_ms") or (raw_probed or {}).get("duration_ms"),
                    old_probed.get("duration_ms"),
                )
                lyrics_duration_mismatch = dur_diff is not None and abs(dur_diff) > UPGRADE_DURATION_TOLERANCE_MS
                new_lyrics = str(dl_result.lyrics_lrc or "")
                if lyrics_duration_mismatch and new_lyrics.strip():
                    lyrics_to_write = new_lyrics
                elif old_embedded.strip():
                    lyrics_to_write = old_embedded
                elif old_sidecar.strip():
                    lyrics_to_write = old_sidecar
                else:
                    lyrics_to_write = new_lyrics
            else:
                cover_bytes, cover_mime = self._get_or_fetch_cover(
                    str(canonical_meta.get("cover_url") or ""),
                    dl_result.cover_bytes,
                    source.cover,
                )
                tag_meta["source_storefront"] = winning_acc["storefront"]

            write_tags_and_cover(
                processed,
                meta=tag_meta,
                cover_bytes=cover_bytes or None,
                cover_mime=cover_mime,
                lyrics_lrc=lyrics_to_write,
            )
            expected_new_size = processed.stat().st_size

            self._set_live(job_id, stage="installing", stage_label="原子落盘并更新曲库", percent=94)
            rel_dest = build_target_relpath(
                artist=clean_one_line(tag_meta.get("artist"), 200),
                album_artist=clean_one_line(tag_meta.get("album_artist") or tag_meta.get("artist"), 200),
                album=clean_one_line(tag_meta.get("album"), 300),
                title=clean_one_line(tag_meta.get("title"), 300),
                ext=processed.suffix,
            )
            in_place = bool(source.preserve_existing_identity and old_file)
            target = old_file if in_place else self.cfg.music_dir / rel_dest
            with self.install_lock(target):
                if in_place:
                    if processed.suffix.lower() == old_file.suffix.lower():
                        dest_audio = old_file
                    else:
                        dest_audio = old_file.with_suffix(processed.suffix.lower())
                        if dest_audio.exists() and dest_audio.resolve() != old_file.resolve():
                            raise RuntimeError(f"目标路径已存在其他文件：{dest_audio.name}")
                else:
                    dest_audio = choose_track_path(target, processed, current=old_file, find_copy=not replace_track_id)
                    if not replace_track_id and dest_audio.exists():  # the same song arrived some other way meanwhile
                        indexed = self.scanner.index_single_file(dest_audio)
                        res = {"action": "skipped_duplicate", "track_id": indexed["id"], "file_path": indexed["file_path"]}
                        self._mark_succeeded(job_id, winning_acc["id"], res)
                        return {"ok": True, **res}

                replaced_old_path = ""
                trash_backup: Path | None = None
                trash_lrc_backup: Path | None = None
                stale_lrc_backup: Path | None = None
                same_path = bool(old_file and old_file.is_file() and old_file.resolve() == dest_audio.resolve())
                if replace_track_id and old_row and old_file and old_file.is_file():
                    # Must back up old file to trash BEFORE installing the replacement; failure keeps original intact.
                    trash_backup = self._backup_file_to_trash(old_file, tag=f"upg-{replace_track_id[-6:]}")
                    if trash_backup.with_suffix(".lrc").is_file():
                        trash_lrc_backup = trash_backup.with_suffix(".lrc")
                    replaced_old_path = str(old_row["file_path"])

                lrc_written = atomic_install_track(
                    processed,
                    dest_audio,
                    lyrics_lrc=lyrics_to_write,
                    write_lrc=write_lrc,
                )
                try:
                    indexed = self.scanner.index_single_file(dest_audio)
                except Exception:
                    if same_path and trash_backup and trash_backup.is_file():
                        try:
                            atomic_install_track(trash_backup, old_file, write_lrc=False)
                        except OSError:
                            pass
                    elif not same_path:
                        for created in filter(None, (dest_audio, lrc_written)):
                            try:
                                created.unlink(missing_ok=True)
                            except OSError:
                                pass
                    if trash_lrc_backup:  # the new lyrics may have been written over the old ones
                        try:
                            atomic_install_track(trash_lrc_backup, old_file.with_suffix(".lrc"), write_lrc=False)
                        except OSError:
                            pass
                    raise

            if replace_track_id:
                self.db.replace_track_preserve_userdata(replace_track_id, indexed["id"])
                if old_file and not same_path and old_file.is_file():
                    old_lrc = old_file.with_suffix(".lrc")
                    try:
                        old_file.unlink()
                    except OSError:
                        pass
                    if old_lrc.is_file():
                        try:
                            old_lrc.unlink()
                        except OSError:
                            pass
                    prune_empty_parents(old_file.parent, self.cfg.music_dir, keep_dirs=(self.cfg.trash_dir,))

            stale_lrc = dest_audio.with_suffix(".lrc")
            if stale_lrc.is_file() and lyrics_to_write.strip() and not write_lrc:
                # A leftover sidecar takes precedence over the new embedded lyrics when lyrics are read
                if trash_backup and same_path and trash_lrc_backup and trash_lrc_backup.is_file():
                    try:
                        stale_lrc.unlink()
                    except OSError:
                        pass
                else:
                    stale_lrc_backup = move_file_to_trash(
                        stale_lrc,
                        self.cfg.trash_dir,
                        self.cfg.music_dir,
                        tag=f"upg-{(replace_track_id or job_id)[-6:]}",
                    )

            backup_deleted = False
            backup_kept_reason = ""
            if (
                replace_track_id
                and trash_backup is not None
                and trash_backup.is_file()
                and bool(self.current_settings().get("delete_replaced_files", True))
            ):
                backup_deleted, backup_kept_reason = self._verify_replacement_and_delete_backup(
                    dest_audio=dest_audio,
                    expected_new_size=expected_new_size,
                    indexed=indexed,
                    old_file=old_file,
                    old_probed=old_probed,
                    same_path=same_path,
                    trash_backup=trash_backup,
                    trash_lrc_backup=trash_lrc_backup,
                    stale_lrc_backup=stale_lrc_backup,
                    lrc_written=lrc_written,
                )

            if replace_track_id and source.job_source == "auto_region_upgrade":
                now = int(time.time())
                prev_sf = str((old_row or {}).get("source_storefront") or "")
                prev_bd = int((old_probed or old_row or {}).get("bit_depth") or 0)
                prev_sr = int((old_probed or old_row or {}).get("sample_rate") or 0)
                prev_tier = str((old_probed or old_row or {}).get("quality_tier") or "")
                with self.db.write() as conn:
                    conn.execute(
                        """
                        INSERT INTO region_upgrade_checks (
                            track_id, target_storefront, status, primary_song_id,
                            primary_bit_depth, primary_sample_rate, primary_hi_res, primary_is_lossless,
                            prev_storefront, prev_bit_depth, prev_sample_rate, prev_quality_tier,
                            upgraded_bit_depth, upgraded_sample_rate,
                            file_mtime_ns, file_size, checked_at, next_check_at, upgraded_at, attempts, note, updated_at
                        ) VALUES (?, ?, 'upgraded', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, 0, ?, ?)
                        ON CONFLICT(track_id) DO UPDATE SET
                            target_storefront = excluded.target_storefront,
                            status = 'upgraded',
                            primary_song_id = excluded.primary_song_id,
                            primary_bit_depth = excluded.primary_bit_depth,
                            primary_sample_rate = excluded.primary_sample_rate,
                            primary_hi_res = excluded.primary_hi_res,
                            primary_is_lossless = excluded.primary_is_lossless,
                            prev_storefront = excluded.prev_storefront,
                            prev_bit_depth = excluded.prev_bit_depth,
                            prev_sample_rate = excluded.prev_sample_rate,
                            prev_quality_tier = excluded.prev_quality_tier,
                            upgraded_bit_depth = excluded.upgraded_bit_depth,
                            upgraded_sample_rate = excluded.upgraded_sample_rate,
                            file_mtime_ns = excluded.file_mtime_ns,
                            file_size = excluded.file_size,
                            checked_at = excluded.checked_at,
                            next_check_at = 0,
                            upgraded_at = excluded.upgraded_at,
                            attempts = 0,
                            note = excluded.note,
                            updated_at = excluded.updated_at
                        """,
                        (
                            indexed["id"],
                            winning_acc["storefront"],
                            str(tag_meta.get("apple_song_id") or ""),
                            int(indexed["bit_depth"] or 0),
                            int(indexed["sample_rate"] or 0),
                            1 if indexed["quality_tier"] == "HIRES" else 0,
                            1 if indexed["quality_tier"] in ("LOSSLESS", "HIRES") else 0,
                            prev_sf,
                            prev_bd,
                            prev_sr,
                            prev_tier,
                            int(indexed["bit_depth"] or 0),
                            int(indexed["sample_rate"] or 0),
                            int(indexed["mtime_ns"] or 0),
                            int(indexed["file_size"] or 0),
                            now,
                            now,
                            f"{prev_sf or '未知'} → {winning_acc['storefront']}",
                            now,
                        ),
                    )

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
                "backup_deleted": backup_deleted,
                "backup_kept_reason": backup_kept_reason,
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

    def _restore_replaced_track_from_backup(
        self,
        *,
        dest_audio: Path,
        indexed: dict[str, Any],
        old_file: Path | None,
        same_path: bool,
        trash_backup: Path,
        trash_lrc_backup: Path | None,
        lrc_written: Path | None,
    ) -> None:
        """Restore the original audio (and sidecar .lrc + DB record) from ``trash_backup`` after a corrupt install."""
        if not old_file or not trash_backup.is_file():
            return
        if not same_path:
            if dest_audio.is_file():
                try:
                    dest_audio.unlink()
                except OSError:
                    pass
            if lrc_written and lrc_written.is_file():
                try:
                    lrc_written.unlink()
                except OSError:
                    pass
            prune_empty_parents(dest_audio.parent, self.cfg.music_dir, keep_dirs=(self.cfg.trash_dir,))
        with self.install_lock(old_file):
            if not same_path:  # its old name was free for a while, so another song may have it by now
                old_file = choose_track_path(old_file, trash_backup, find_copy=False)
            atomic_install_track(trash_backup, old_file, write_lrc=False)
            if trash_lrc_backup and trash_lrc_backup.is_file():
                try:
                    atomic_install_track(trash_lrc_backup, old_file.with_suffix(".lrc"), write_lrc=False)
                except OSError:
                    pass
            restored = self.scanner.index_single_file(old_file)
        if indexed.get("id") and restored["id"] != indexed["id"]:
            self.db.replace_track_preserve_userdata(str(indexed["id"]), restored["id"])

    def _verify_replacement_and_delete_backup(
        self,
        *,
        dest_audio: Path,
        expected_new_size: int,
        indexed: dict[str, Any],
        old_file: Path | None,
        old_probed: dict[str, Any] | None,
        same_path: bool,
        trash_backup: Path,
        trash_lrc_backup: Path | None,
        stale_lrc_backup: Path | None,
        lrc_written: Path | None,
    ) -> tuple[bool, str]:
        """Verify installed replacement thoroughly; restore on corruption or delete only this job's backup if all pass."""
        from backend.pipeline.region_upgrade import (
            UPGRADE_DURATION_TOLERANCE_MS,
            duration_diff_ms,
            format_duration_diff_secs,
            is_strictly_higher,
            spec_from_track,
        )

        def _rollback_and_raise(reason: str) -> None:
            try:
                self._restore_replaced_track_from_backup(
                    dest_audio=dest_audio,
                    indexed=indexed,
                    old_file=old_file,
                    same_path=same_path,
                    trash_backup=trash_backup,
                    trash_lrc_backup=trash_lrc_backup,
                    lrc_written=lrc_written,
                )
            except Exception as restore_exc:  # noqa: BLE001
                logger.exception("Failed to restore track from trash backup %s: %s", trash_backup, restore_exc)
                raise RuntimeError(f"{reason}（尝试从回收站恢复失败：{restore_exc}，备份仍保留在回收站）") from restore_exc
            raise RuntimeError(f"{reason}，已从回收站恢复原文件")

        # 1) Final path & exact byte size match
        if not dest_audio.is_file() or expected_new_size <= 0 or dest_audio.stat().st_size != expected_new_size:
            _rollback_and_raise("新文件落盘后缺失或大小与处理结果不一致")

        # 2) Full end-to-end audio decode via ffmpeg -xerror
        decode_status, decode_detail = verify_audio_full_decode(
            dest_audio,
            ffmpeg_bin=self.cfg.ffmpeg_bin,
            timeout_secs=FULL_DECODE_VERIFY_TIMEOUT_SECS,
        )
        if decode_status == "corrupt":
            _rollback_and_raise(f"新文件完整解码核对失败（{decode_detail}）")
        if decode_status != "ok":
            return False, f"{decode_detail or '完整解码未完成'}，旧文件保留在回收站"

        # 3) Spec check: final installed audio must not be lower than the old file
        try:
            final_probed = probe_audio_file(dest_audio, self.cfg.music_dir)
        except Exception as exc:  # noqa: BLE001
            _rollback_and_raise(f"新文件元数据探测失败（{clean_one_line(exc, 160)}）")

        if old_probed is not None:
            old_spec = spec_from_track(old_probed)
            final_spec = spec_from_track(final_probed)
            if is_strictly_higher(old_spec, final_spec):
                _rollback_and_raise("新文件落盘后规格低于旧文件")

        # 4) DB library record must already point to the installed new file
        with self.db.read() as conn:
            db_row = conn.execute(
                "SELECT id, file_path, file_size FROM tracks WHERE id = ?",
                (indexed["id"],),
            ).fetchone()
        if (
            not db_row
            or str(db_row["file_path"]) != str(indexed["file_path"])
            or int(db_row["file_size"] or 0) != expected_new_size
            or (self.cfg.music_dir / db_row["file_path"]).resolve() != dest_audio.resolve()
        ):
            return False, "曲库记录与新文件不一致，旧文件保留在回收站"

        # 5) Duration tolerance check: if exceeded (e.g., manual different-edition upgrade), keep new file & keep backup
        if old_probed is not None:
            diff = duration_diff_ms(final_probed.get("duration_ms"), old_probed.get("duration_ms"))
            if diff is None:
                return False, "新旧文件时长未知，旧文件保留在回收站"
            if abs(diff) > UPGRADE_DURATION_TOLERANCE_MS:
                return (
                    False,
                    f"新旧文件时长相差 {format_duration_diff_secs(diff)} 秒（超过容差），旧文件保留在回收站",
                )

        # 6) All checks passed -> delete ONLY this job's backup file(s), never touching any other trash entry
        deleted_ok = True
        for path in (trash_backup, trash_lrc_backup, stale_lrc_backup):
            if path is None or not path.exists():
                continue
            try:
                path.unlink()
            except OSError as exc:
                logger.warning("替换核对通过但删除本次回收站备份失败（%s）：%s", path, exc)
                deleted_ok = False
        if not deleted_ok:
            return False, "删除本次回收站备份失败（已记日志）"
        return True, ""

    def _mark_succeeded(self, job_id: str, account_id: str, result: dict[str, Any]) -> None:
        now = int(time.time())
        payload: dict[str, Any] = {}
        with self.db.write() as conn:
            row = conn.execute("SELECT payload_json FROM jobs WHERE id = ?", (job_id,)).fetchone()
            conn.execute(
                "UPDATE jobs SET status = 'succeeded', account_id = ?, result_json = ?, error = '', finished_at = ?, updated_at = ? "
                "WHERE id = ?",
                (account_id, json.dumps(result, ensure_ascii=False), now, now, job_id),
            )
            if row:
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                except Exception:
                    payload = {}
        if self.on_job_finished:
            try:
                self.on_job_finished(job_id, "succeeded", payload, result, "")
            except Exception:
                logger.exception("on_job_finished hook failed for succeeded job %s", job_id)

    def _mark_failed(self, job_id: str, error: str) -> None:
        now = int(time.time())
        payload: dict[str, Any] = {}
        with self.db.write() as conn:
            row = conn.execute("SELECT payload_json FROM jobs WHERE id = ?", (job_id,)).fetchone()
            conn.execute(
                "UPDATE jobs SET status = 'failed', error = ?, finished_at = ?, updated_at = ? WHERE id = ?",
                (error, now, now, job_id),
            )
            if row:
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                except Exception:
                    payload = {}
                rep_id = str(payload.get("replace_track_id") or "").strip()
                if payload.get("source") == "auto_region_upgrade" and rep_id:
                    from backend.pipeline.region_upgrade import failure_backoff_secs

                    chk = conn.execute(
                        "SELECT attempts FROM region_upgrade_checks WHERE track_id = ?",
                        (rep_id,),
                    ).fetchone()
                    attempts = (int(chk["attempts"]) if chk else 0) + 1
                    wait_secs = failure_backoff_secs(attempts)
                    short_err = clean_one_line(error, 160)
                    note = (
                        f"连续失败 {attempts} 次，暂停 30 天：{short_err}"
                        if attempts >= 3
                        else f"升级失败（第 {attempts} 次）：{short_err}"
                    )
                    if chk:
                        conn.execute(
                            "UPDATE region_upgrade_checks SET status = 'error', attempts = ?, next_check_at = ?, "
                            "note = ?, updated_at = ? WHERE track_id = ?",
                            (attempts, now + wait_secs, note, now, rep_id),
                        )
                    elif conn.execute("SELECT 1 FROM tracks WHERE id = ?", (rep_id,)).fetchone():
                        conn.execute(
                            "INSERT INTO region_upgrade_checks (track_id, target_storefront, status, checked_at, "
                            "next_check_at, attempts, note, updated_at) VALUES (?, ?, 'error', ?, ?, ?, ?, ?)",
                            (
                                rep_id,
                                normalize_storefront(payload.get("strict_storefront") or payload.get("storefront") or ""),
                                now,
                                now + wait_secs,
                                attempts,
                                note,
                                now,
                            ),
                        )
        if self.on_job_finished:
            try:
                self.on_job_finished(job_id, "failed", payload, {}, error)
            except Exception:
                logger.exception("on_job_finished hook failed for failed job %s", job_id)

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
        if self._region_upgrade_thread:
            self._region_upgrade_thread.join(timeout=5)
        if self._auto_scan_thread:
            self._auto_scan_thread.join(timeout=5)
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

    def maybe_start_region_upgrade(self, settings: dict[str, Any]) -> bool:
        """Start the periodic cross-region quality check when due (~30 min), on its own thread."""
        if not self.region_upgrade or not settings.get("auto_region_upgrade", True):
            return False
        if self._region_upgrade_thread and self._region_upgrade_thread.is_alive():
            return False
        now = int(time.time())
        if 0 <= now - int(settings.get("last_region_upgrade_at") or 0) < REGION_UPGRADE_INTERVAL_SECS:
            return False
        self.db.set_setting("last_region_upgrade_at", now)
        self._region_upgrade_thread = threading.Thread(
            target=self.region_upgrade, args=(self._stop,), name="auretone-region-upgrade", daemon=True
        )
        self._region_upgrade_thread.start()
        return True

    def run_auto_scan_once(self, *, force: bool = False) -> dict[str, Any]:
        """执行一次轻量级目录指纹检查，若检测到外部变动则执行增量扫盘与墓碑对齐。"""
        if (not force and self._stop.is_set()) or self.has_running_replacement_job():
            return {"skipped": True, "reason": "busy_or_stopped"}
        if not force and not self.scanner.has_external_changes():
            return {"skipped": True, "reason": "unchanged"}
        summary = self.scanner.scan()
        if (
            summary.get("added_or_updated")
            or summary.get("removed")
            or summary.get("conflicts_resolved")
            or summary.get("tombstones_applied")
            or summary.get("tombstones_cleared")
        ):
            logger.info(
                "自动增量扫盘已同步外部 /music 变动：+%s/-%s 首曲目，裁决 %s 个同步冲突，+%s/-%s 条删除墓碑",
                summary.get("added_or_updated", 0),
                summary.get("removed", 0),
                summary.get("conflicts_resolved", 0),
                summary.get("tombstones_applied", 0),
                summary.get("tombstones_cleared", 0),
            )
        return summary

    def maybe_start_auto_scan(self) -> bool:
        """在独立后台线程定期监听 /music 外部文件变动（如 Syncthing 双向同步）。"""
        interval = float(getattr(self.cfg, "auto_scan_interval_secs", 0.0) or 0.0)
        if interval <= 0:
            return False
        if self._auto_scan_thread and self._auto_scan_thread.is_alive():
            return False
        if self.has_running_replacement_job():
            return False
        now_mono = time.monotonic()
        if self._last_auto_scan_at > 0 and (now_mono - self._last_auto_scan_at) < interval:
            return False
        self._last_auto_scan_at = now_mono

        def _worker() -> None:
            try:
                self.run_auto_scan_once()
            except Exception:
                logger.exception("后台自动增量扫盘失败")

        self._auto_scan_thread = threading.Thread(target=_worker, name="auretone-auto-scan", daemon=True)
        self._auto_scan_thread.start()
        return True

    def _loop(self) -> None:
        while not self._stop.is_set():
            settings = self.current_settings()
            self.maybe_start_auto_scan()
            self.maybe_start_auto_sync(settings)
            self.maybe_start_region_upgrade(settings)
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
