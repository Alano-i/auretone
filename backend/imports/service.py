"""Playlist import workflow, single background matcher thread, download reconciliation, and playlist sync."""

from __future__ import annotations

import http.client
import json
import logging
import threading
import time
import urllib.error
import uuid
from typing import Any, Callable

from backend.apple.account_pool import AccountPool
from backend.apple.amp_client import AmpCatalogClient, AmpHttpError
from backend.db import Database
from backend.imports import ImportServiceError
from backend.imports.itunes import (
    PRIORITY_CHART_BATCH,
    PRIORITY_CHART_SINGLE,
    PRIORITY_IMPORT,
    ItunesCancelledError,
    ItunesRateLimitedError,
    ItunesSearchClient,
    ItunesSearchError,
    get_global_itunes_client,
)
from backend.imports.matcher import SongMatchEngine, match_source_songs_in_library
from backend.imports.sources import ExternalSourceClient, SourcePlaylist, parse_text_song_list
from backend.pipeline.filters import clean_one_line
from backend.pipeline.matcher import match_library_tracks
from backend.workers.queue import JobQueueWorker

logger = logging.getLogger(__name__)

IMPORT_PRIORITY_CHART_SINGLE = 10
IMPORT_PRIORITY_CHART_BATCH = 30
IMPORT_PRIORITY_PLAYLIST = 100
ETA_SECS_PER_SONG = 6.4  # a song missing from the first store needs a second rate-limited search
VALID_ITEM_STATES = frozenset(
    {"pending", "in_library", "matched", "review", "not_found", "queued", "downloaded", "failed", "skipped"}
)
RATE_LIMIT_WARNING_PREFIX = "iTunes 搜索触发限流"
APPLE_429_WARNING_PREFIX = "Apple Music 接口请求过于频繁"
TRANSIENT_WARNING_PREFIX = "网络暂时异常"
TRANSIENT_RETRY_BACKOFF_SECS: tuple[int, ...] = (5, 30, 120)


def _is_transient_network_error(exc: BaseException) -> bool:
    if isinstance(exc, (ItunesRateLimitedError, ItunesCancelledError)):
        return False
    if isinstance(exc, AmpHttpError):
        return exc.status >= 500 or exc.status == 408
    return isinstance(exc, (ItunesSearchError, OSError, TimeoutError, urllib.error.URLError, http.client.HTTPException))


def _empty_counts() -> dict[str, int]:
    return {
        "in_library": 0,
        "matched": 0,
        "review": 0,
        "not_found": 0,
        "pending": 0,
        "queued": 0,
        "downloaded": 0,
        "failed": 0,
    }


class PlaylistImportService:
    """Manages external playlist/text/chart imports and their background matching worker."""

    def __init__(
        self,
        db: Database,
        pool: AccountPool,
        amp: AmpCatalogClient,
        queue: JobQueueWorker,
        *,
        sources: ExternalSourceClient | None = None,
        itunes: ItunesSearchClient | None = None,
        matcher: SongMatchEngine | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.db = db
        self.pool = pool
        self.amp = amp
        self.queue = queue
        self.sources = sources or ExternalSourceClient()
        self.itunes = itunes or get_global_itunes_client()
        self.matcher = matcher or SongMatchEngine(db, amp, itunes=self.itunes)
        self._clock = clock or time.monotonic

        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._amp_429_until = 0.0
        self._retry_lock = threading.Lock()
        # (import_id, position) -> (consecutive_attempts, next_retry_at_monotonic)
        self._item_retries: dict[tuple[str, int], tuple[int, float]] = {}

    # ---- Lifecycle --------------------------------------------------------

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="auretone-import-matcher", daemon=True)
        self._thread.start()
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=5.0)
            self._thread = None

    def wake(self) -> None:
        self._wake.set()

    # ---- Formatting & Status Computation ----------------------------------

    def _compute_status(
        self,
        *,
        counts: dict[str, int],
        current_status: str,
        paused_by_ratelimit: bool,
    ) -> str:
        if counts["pending"] > 0:
            return "paused" if (paused_by_ratelimit or current_status == "paused") else "matching"
        if counts["queued"] > 0:
            return "downloading"
        if counts["matched"] > 0 or counts["review"] > 0:
            return "ready"
        return "done"

    def _format_import(self, conn: Any, row: Any) -> dict[str, Any]:
        counts = _empty_counts()
        skipped_count = 0
        total = 0
        for r in conn.execute(
            "SELECT state, COUNT(*) AS cnt FROM playlist_import_items WHERE import_id = ? GROUP BY state",
            (row["id"],),
        ):
            st = str(r["state"])
            cnt = int(r["cnt"])
            total += cnt
            if st in counts:
                counts[st] = cnt
            elif st == "skipped":
                skipped_count = cnt

        processed = total - counts["pending"]
        now_mono = self._clock()
        itunes_cd_rem = self.itunes.cooldown_remaining()
        amp_cd_rem = max(0.0, self._amp_429_until - now_mono)
        global_cd_rem = max(itunes_cd_rem, amp_cd_rem)
        paused_rl = global_cd_rem > 0 and counts["pending"] > 0

        cur_status = str(row["status"])
        warning = str(row["warning"] or "")

        if counts["pending"] > 0:
            if paused_rl:
                if not warning or (
                    amp_cd_rem > 0
                    and not warning.startswith(APPLE_429_WARNING_PREFIX)
                    and not warning.startswith(RATE_LIMIT_WARNING_PREFIX)
                ):
                    if amp_cd_rem >= itunes_cd_rem and amp_cd_rem > 0:
                        warning = f"{APPLE_429_WARNING_PREFIX}，已暂停匹配，约 {max(1, int(round(amp_cd_rem)))} 秒后自动继续"
                    else:
                        mins = max(1, int(round(itunes_cd_rem / 60.0)))
                        warning = f"{RATE_LIMIT_WARNING_PREFIX}，已暂停匹配，约 {mins} 分钟后自动继续"
            else:
                # Auto-recover from expired global rate-limit pause or expired per-item transient backoff
                imp_id = str(row["id"])
                with self._retry_lock:
                    has_active_backoff = any(
                        k[0] == imp_id and until > now_mono for k, (_att, until) in self._item_retries.items()
                    )
                if warning.startswith((RATE_LIMIT_WARNING_PREFIX, APPLE_429_WARNING_PREFIX)):
                    warning = ""
                    if cur_status == "paused" and not has_active_backoff:
                        cur_status = "matching"
                elif warning.startswith(TRANSIENT_WARNING_PREFIX) and not has_active_backoff:
                    warning = ""
                    if cur_status == "paused":
                        cur_status = "matching"

        status = self._compute_status(
            counts=counts,
            current_status=cur_status,
            paused_by_ratelimit=paused_rl,
        )
        eta = (
            int(round(counts["pending"] * ETA_SECS_PER_SONG)) + (int(round(global_cd_rem)) if paused_rl else 0)
            if counts["pending"] > 0
            else 0
        )
        return {
            "id": str(row["id"]),
            "kind": str(row["kind"]),
            "provider": str(row["provider"]),
            "source_url": str(row["source_url"] or ""),
            "name": str(row["name"]),
            "cover_url": str(row["cover_url"] or ""),
            "status": status,
            "warning": warning,
            "total": total,
            "processed": processed,
            "counts": counts,
            "skipped": skipped_count,
            "playlist_id": row["playlist_id"] if row["playlist_id"] else None,
            "created_at": int(row["created_at"]),
            "updated_at": int(row["updated_at"]),
            "eta_seconds": eta,
        }

    @staticmethod
    def _format_item(row: Any) -> dict[str, Any]:
        try:
            song = json.loads(row["song_json"] or "{}")
        except Exception:
            song = {}
        try:
            match = json.loads(row["match_json"]) if row["match_json"] else None
        except Exception:
            match = None
        try:
            candidates = json.loads(row["candidates_json"] or "[]")
            if not isinstance(candidates, list):
                candidates = []
        except Exception:
            candidates = []
        return {
            "position": int(row["position"]),
            "song": song,
            "state": str(row["state"]),
            "reason": str(row["reason"] or ""),
            "track_id": row["track_id"] if row["track_id"] else None,
            "match": match,
            "candidates": candidates[:5],
            "error": str(row["error"] or ""),
        }

    def _refresh_import_status(self, conn: Any, import_id: str, *, paused: bool | None = None, warning: str | None = None) -> str:
        row = conn.execute("SELECT status, warning FROM playlist_imports WHERE id = ?", (import_id,)).fetchone()
        if not row:
            return "done"
        counts = _empty_counts()
        for r in conn.execute(
            "SELECT state, COUNT(*) AS cnt FROM playlist_import_items WHERE import_id = ? GROUP BY state",
            (import_id,),
        ):
            st = str(r["state"])
            if st in counts:
                counts[st] = int(r["cnt"])
        cur_status = str(row["status"])
        if paused is True:
            cur_status = "paused"
        elif paused is False and cur_status == "paused":
            cur_status = "matching"
        new_status = self._compute_status(
            counts=counts,
            current_status=cur_status,
            paused_by_ratelimit=bool(paused),
        )
        now = int(time.time())
        if warning is not None:
            conn.execute(
                "UPDATE playlist_imports SET status = ?, warning = ?, updated_at = ? WHERE id = ?",
                (new_status, warning, now, import_id),
            )
        else:
            conn.execute(
                "UPDATE playlist_imports SET status = ?, updated_at = ? WHERE id = ?",
                (new_status, now, import_id),
            )
        return new_status

    # ---- Creation & Reuse -------------------------------------------------

    def _find_existing_by_source_key(self, source_key: str) -> dict[str, Any] | None:
        if not source_key:
            return None
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM playlist_imports WHERE source_key = ? ORDER BY created_at DESC LIMIT 1",
                (source_key,),
            ).fetchone()
            return dict(row) if row else None

    def find_chart_import_id(self, provider: str, chart_id: str) -> str | None:
        source_key = f"chart:{provider}:{chart_id}"
        source_url = f"chart://{provider}/{chart_id}"
        with self.db.read() as conn:
            row = conn.execute(
                "SELECT id FROM playlist_imports WHERE kind = 'chart' AND (source_key = ? OR source_url = ?) "
                "ORDER BY created_at DESC LIMIT 1",
                (source_key, source_url),
            ).fetchone()
            return str(row["id"]) if row else None

    @staticmethod
    def _song_dedupe_key(song: dict[str, Any]) -> str:
        ref_id = str(song.get("ref_id") or "").strip()
        if ref_id:
            return f"ref:{ref_id}"
        return f"ta:{str(song.get('title') or '').strip().lower()}|{str(song.get('artist') or '').strip().lower()}"

    def _append_to_existing_import(
        self,
        import_id: str,
        incoming_songs: list[dict[str, Any]],
        *,
        reset_failed_existing: bool = False,
        priority: int | None = None,
        name: str = "",
        cover_url: str = "",
        warning: str = "",
    ) -> tuple[dict[str, Any], int]:
        """Reuse an existing import: append new songs (by ref_id) at the end, and optionally reset failed/not_found/skipped."""
        self.reconcile_import(import_id)
        with self.db.read() as conn:
            existing_rows = conn.execute(
                "SELECT position, song_json, state FROM playlist_import_items WHERE import_id = ? ORDER BY position ASC",
                (import_id,),
            ).fetchall()

        existing_by_key: dict[str, tuple[int, str]] = {}
        max_pos = -1
        for r in existing_rows:
            pos = int(r["position"])
            if pos > max_pos:
                max_pos = pos
            try:
                s = json.loads(r["song_json"] or "{}")
            except Exception:
                s = {}
            existing_by_key[self._song_dedupe_key(s)] = (pos, str(r["state"]))

        to_append: list[dict[str, Any]] = []
        to_reset_positions: list[int] = []
        seen_new: set[str] = set()
        for song in incoming_songs:
            key = self._song_dedupe_key(song)
            if key in existing_by_key:
                pos, st = existing_by_key[key]
                if reset_failed_existing and st in ("not_found", "failed", "skipped"):
                    to_reset_positions.append(pos)
                continue
            if key in seen_new:
                continue
            seen_new.add(key)
            to_append.append(song)

        local_matches = match_source_songs_in_library(self.db, to_append) if to_append else []
        now = int(time.time())
        has_new_pending = bool(to_reset_positions) or any(m is None for m in local_matches)
        has_new_in_lib = any(m is not None for m in local_matches)

        with self.db.write() as conn:
            if to_reset_positions:
                for pos in to_reset_positions:
                    conn.execute(
                        "UPDATE playlist_import_items SET state = 'pending', prev_state = '', reason = '', "
                        "error = '', force_rematch = 1, updated_at = ? WHERE import_id = ? AND position = ?",
                        (now, import_id, pos),
                    )
                    with self._retry_lock:
                        self._item_retries.pop((import_id, pos), None)

            if to_append:
                rows_to_insert = []
                for offset, (song, local_track) in enumerate(zip(to_append, local_matches), 1):
                    state = "in_library" if local_track else "pending"
                    track_id = str(local_track["id"]) if local_track else None
                    rows_to_insert.append(
                        (
                            import_id,
                            max_pos + offset,
                            json.dumps(song, ensure_ascii=False),
                            state,
                            "",
                            "",
                            track_id,
                            "",
                            "[]",
                            "",
                            "",
                            0,
                            0,
                            now,
                        )
                    )
                conn.executemany(
                    """
                    INSERT INTO playlist_import_items (
                        import_id, position, song_json, state, prev_state, reason, track_id,
                        match_json, candidates_json, job_id, error, playlist_synced, force_rematch, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows_to_insert,
                )

            if priority is not None:
                conn.execute(
                    "UPDATE playlist_imports SET priority = MIN(priority, ?), updated_at = ? WHERE id = ?",
                    (int(priority), now, import_id),
                )
            if name or cover_url:
                conn.execute(
                    "UPDATE playlist_imports SET name = COALESCE(NULLIF(?, ''), name), "
                    "cover_url = COALESCE(NULLIF(?, ''), cover_url), updated_at = ? WHERE id = ?",
                    (name, cover_url, now, import_id),
                )
            self._refresh_import_status(
                conn,
                import_id,
                paused=False if has_new_pending else None,
                warning=warning if warning else None,
            )

        if has_new_in_lib:
            self.sync_playlist_for_import(import_id)
        if has_new_pending:
            self._wake.set()

        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM playlist_imports WHERE id = ?", (import_id,)).fetchone()
            return self._format_import(conn, row), len(to_append)

    def _create_import_from_source(
        self,
        source: SourcePlaylist,
        *,
        user_id: str,
        priority: int = IMPORT_PRIORITY_PLAYLIST,
        auto_enqueue: bool = False,
        dedupe_existing: bool = True,
        reset_failed_existing: bool = False,
    ) -> tuple[dict[str, Any], bool, int]:
        if dedupe_existing and source.source_key:
            existing = self._find_existing_by_source_key(source.source_key)
            if existing is not None:
                imp, added = self._append_to_existing_import(
                    str(existing["id"]),
                    source.songs,
                    reset_failed_existing=reset_failed_existing,
                    priority=priority,
                    name=source.name if source.kind == "playlist" else "",
                    cover_url=source.cover_url,
                    warning=source.warning,
                )
                return imp, True, added

        # Synchronous local library check for all songs at creation time
        local_matches = match_source_songs_in_library(self.db, source.songs)
        now = int(time.time())
        imp_id = f"imp_{uuid.uuid4().hex[:12]}"
        has_pending = any(m is None for m in local_matches)
        init_status = "matching" if has_pending else "done"

        with self.db.write() as conn:
            conn.execute(
                """
                INSERT INTO playlist_imports (
                    id, kind, provider, source_url, source_key, name, cover_url, status, warning,
                    priority, auto_enqueue, playlist_id, created_by_user_id, confirmed_by_user_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, '', ?, ?)
                """,
                (
                    imp_id,
                    source.kind,
                    source.provider,
                    source.source_url,
                    source.source_key,
                    source.name,
                    source.cover_url,
                    init_status,
                    source.warning,
                    int(priority),
                    1 if auto_enqueue else 0,
                    user_id,
                    now,
                    now,
                ),
            )
            rows_to_insert = []
            for pos, (song, local_track) in enumerate(zip(source.songs, local_matches)):
                state = "in_library" if local_track else "pending"
                track_id = str(local_track["id"]) if local_track else None
                rows_to_insert.append(
                    (
                        imp_id,
                        pos,
                        json.dumps(song, ensure_ascii=False),
                        state,
                        "",
                        "",
                        track_id,
                        "",
                        "[]",
                        "",
                        "",
                        0,
                        0,
                        now,
                    )
                )
            conn.executemany(
                """
                INSERT INTO playlist_import_items (
                    import_id, position, song_json, state, prev_state, reason, track_id,
                    match_json, candidates_json, job_id, error, playlist_synced, force_rematch, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows_to_insert,
            )
            self._refresh_import_status(conn, imp_id)
            row = conn.execute("SELECT * FROM playlist_imports WHERE id = ?", (imp_id,)).fetchone()
            formatted = self._format_import(conn, row)

        if has_pending:
            self._wake.set()
        return formatted, False, len(source.songs)

    def create_import(
        self,
        *,
        url: str | None = None,
        text: str | None = None,
        name: str = "",
        user_id: str,
    ) -> dict[str, Any]:
        clean_url = (url or "").strip()
        clean_text = (text or "").strip()
        if clean_url:
            source = self.sources.fetch_from_url(clean_url)
            imp, existing, added = self._create_import_from_source(
                source,
                user_id=user_id,
                priority=IMPORT_PRIORITY_PLAYLIST,
                auto_enqueue=False,
                dedupe_existing=True,
            )
            out: dict[str, Any] = {"import": imp}
            if existing:
                out["existing"] = True
                out["added"] = added
            return out
        if clean_text:
            source = parse_text_song_list(clean_text, name=name)
            imp, _, _ = self._create_import_from_source(
                source,
                user_id=user_id,
                priority=IMPORT_PRIORITY_PLAYLIST,
                auto_enqueue=False,
                dedupe_existing=False,
            )
            return {"import": imp}
        raise ImportServiceError("invalid_request", "请提供歌单链接（url）或文本列表（text）", 400)

    def create_chart_import(
        self,
        *,
        provider: str,
        chart_id: str,
        chart_name: str,
        cover_url: str,
        songs: list[dict[str, Any]],
        user_id: str,
    ) -> dict[str, Any]:
        if not songs:
            raise ImportServiceError("playlist_unavailable", "未选择任何有效歌曲", 400)
        source = SourcePlaylist(
            provider=provider,
            kind="chart",
            source_url=f"chart://{provider}/{chart_id}",
            source_key=f"chart:{provider}:{chart_id}",
            name=clean_one_line(chart_name, 200) or f"{provider} 榜单",
            cover_url=cover_url,
            songs=songs,
            warning="",
        )
        priority = IMPORT_PRIORITY_CHART_SINGLE if len(songs) == 1 else IMPORT_PRIORITY_CHART_BATCH
        imp, _, _ = self._create_import_from_source(
            source,
            user_id=user_id,
            priority=priority,
            auto_enqueue=True,
            dedupe_existing=True,
            reset_failed_existing=True,
        )
        return imp

    # ---- Queries ----------------------------------------------------------

    def list_imports(self) -> list[dict[str, Any]]:
        with self.db.read() as conn:
            active_ids = [
                str(r["id"])
                for r in conn.execute(
                    "SELECT DISTINCT import_id AS id FROM playlist_import_items "
                    "WHERE state = 'queued' OR (state = 'failed' AND job_id != '')"
                ).fetchall()
            ]
        for imp_id in active_ids:
            self.reconcile_import(imp_id)
        with self.db.read() as conn:
            rows = conn.execute("SELECT * FROM playlist_imports ORDER BY created_at DESC, rowid DESC").fetchall()
            return [self._format_import(conn, r) for r in rows]

    def get_import(self, import_id: str, *, state: str | None = None) -> dict[str, Any]:
        self.reconcile_import(import_id)
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM playlist_imports WHERE id = ?", (import_id,)).fetchone()
            if not row:
                raise ImportServiceError("not_found", "导入记录不存在", 404)
            imp = self._format_import(conn, row)
            if state:
                states = [s.strip() for s in state.split(",") if s.strip()]
                invalid = [s for s in states if s not in VALID_ITEM_STATES]
                if invalid:
                    raise ImportServiceError("invalid_state", f"不支持的筛选状态：{', '.join(invalid)}", 400)
                ph = ",".join("?" for _ in states)
                item_rows = conn.execute(
                    f"SELECT * FROM playlist_import_items WHERE import_id = ? AND state IN ({ph}) ORDER BY position ASC",
                    [import_id, *states],
                ).fetchall()
            else:
                item_rows = conn.execute(
                    "SELECT * FROM playlist_import_items WHERE import_id = ? ORDER BY position ASC",
                    (import_id,),
                ).fetchall()
            items = [self._format_item(r) for r in item_rows]
        return {"import": imp, "items": items}

    # ---- Item Mutation ----------------------------------------------------

    def patch_item(
        self,
        import_id: str,
        position: int,
        *,
        song: dict[str, Any] | None = None,
        skip: bool | None = None,
    ) -> dict[str, Any]:
        if song is None and skip is None:
            raise ImportServiceError("invalid_request", "请提供 song 或 skip 参数", 400)
        now = int(time.time())
        with self.db.write() as conn:
            imp_row = conn.execute("SELECT * FROM playlist_imports WHERE id = ?", (import_id,)).fetchone()
            if not imp_row:
                raise ImportServiceError("not_found", "导入记录不存在", 404)
            item_row = conn.execute(
                "SELECT * FROM playlist_import_items WHERE import_id = ? AND position = ?",
                (import_id, int(position)),
            ).fetchone()
            if not item_row:
                raise ImportServiceError("not_found", "曲目不存在", 404)

            cur_state = str(item_row["state"])
            if cur_state in ("queued", "downloaded"):
                raise ImportServiceError("invalid_state", "已入队或已下载的曲目不能修改状态", 409)

            if song is not None:
                if not isinstance(song, dict) or (not clean_one_line(song.get("title"), 300) and not clean_one_line(song.get("apple_song_id"), 32)):
                    raise ImportServiceError("invalid_song", "提供的候选歌曲对象缺少必要字段", 400)
                conn.execute(
                    """
                    UPDATE playlist_import_items
                    SET match_json = ?, state = 'matched', prev_state = '', reason = '', error = '', updated_at = ?
                    WHERE import_id = ? AND position = ?
                    """,
                    (json.dumps(song, ensure_ascii=False), now, import_id, int(position)),
                )
            elif skip is True:
                prev = cur_state if cur_state != "skipped" else str(item_row["prev_state"] or "not_found")
                conn.execute(
                    """
                    UPDATE playlist_import_items
                    SET state = 'skipped', prev_state = ?, updated_at = ?
                    WHERE import_id = ? AND position = ?
                    """,
                    (prev, now, import_id, int(position)),
                )
            elif skip is False:
                restored = str(item_row["prev_state"] or "")
                if restored not in VALID_ITEM_STATES or restored == "skipped":
                    if item_row["track_id"]:
                        restored = "in_library"
                    elif item_row["match_json"]:
                        restored = "matched"
                    elif item_row["candidates_json"] and item_row["candidates_json"] != "[]":
                        restored = "review"
                    else:
                        restored = "not_found"
                conn.execute(
                    """
                    UPDATE playlist_import_items
                    SET state = ?, prev_state = '', updated_at = ?
                    WHERE import_id = ? AND position = ?
                    """,
                    (restored, now, import_id, int(position)),
                )

            self._refresh_import_status(conn, import_id)
            new_imp = conn.execute("SELECT * FROM playlist_imports WHERE id = ?", (import_id,)).fetchone()
            new_item = conn.execute(
                "SELECT * FROM playlist_import_items WHERE import_id = ? AND position = ?",
                (import_id, int(position)),
            ).fetchone()
            return {"import": self._format_import(conn, new_imp), "item": self._format_item(new_item)}

    # ---- Confirm / Enqueue / Playlist Creation ----------------------------

    def _resolve_playlist_owner(self, user: dict[str, Any]) -> str:
        """Resolve user_playlists.user_id: human user -> self; API token -> creator if active/exists, else first admin."""
        if not user.get("is_api_token"):
            return str(user["id"])
        raw_id = str(user.get("id") or "")
        tok_id = raw_id[4:] if raw_id.startswith("tok:") else raw_id
        with self.db.read() as conn:
            tok_row = conn.execute(
                "SELECT created_by_user_id FROM api_tokens WHERE id = ?",
                (tok_id,),
            ).fetchone()
            if tok_row and tok_row["created_by_user_id"]:
                u_row = conn.execute("SELECT id FROM users WHERE id = ?", (tok_row["created_by_user_id"],)).fetchone()
                if u_row:
                    return str(u_row["id"])
            admin_row = conn.execute(
                "SELECT id FROM users WHERE role = 'admin' ORDER BY created_at ASC, rowid ASC LIMIT 1"
            ).fetchone()
            if admin_row:
                return str(admin_row["id"])
            any_row = conn.execute("SELECT id FROM users ORDER BY created_at ASC, rowid ASC LIMIT 1").fetchone()
            if any_row:
                return str(any_row["id"])
        raise ImportServiceError("no_playlist_owner", "找不到可用于归属歌单的用户账号", 500)

    def _ensure_import_playlist(self, import_id: str, *, playlist_name: str, owner_user_id: str) -> str:
        """Create user_playlist once for this import, or reuse existing playlist_id on repeat confirm."""
        now = int(time.time())
        with self.db.write() as conn:
            row = conn.execute("SELECT name, playlist_id FROM playlist_imports WHERE id = ?", (import_id,)).fetchone()
            if not row:
                raise ImportServiceError("not_found", "导入记录不存在", 404)
            existing_pid = row["playlist_id"]
            if existing_pid:
                exists = conn.execute("SELECT id FROM user_playlists WHERE id = ?", (existing_pid,)).fetchone()
                if exists:
                    return str(existing_pid)
            final_name = clean_one_line(playlist_name, 200) or clean_one_line(row["name"], 200) or "导入歌单"
            pid = f"pl-{uuid.uuid4().hex[:16]}"
            conn.execute(
                "INSERT INTO user_playlists (id, user_id, name, comment, is_public, created_at, updated_at) "
                "VALUES (?, ?, ?, '', 0, ?, ?)",
                (pid, owner_user_id, final_name, now, now),
            )
            conn.execute(
                "UPDATE playlist_imports SET playlist_id = ?, updated_at = ? WHERE id = ?",
                (pid, now, import_id),
            )
            return pid

    def sync_playlist_for_import(self, import_id: str) -> int:
        """Insert any newly available (in_library/downloaded, playlist_synced=0) tracks into the linked playlist.

        Preserves user manual reordering and user-added tracks, and NEVER re-adds tracks that were already
        synced once (playlist_synced=1) even if the user later removed them from the playlist.
        """
        now = int(time.time())
        added_count = 0
        with self.db.write() as conn:
            imp = conn.execute("SELECT playlist_id FROM playlist_imports WHERE id = ?", (import_id,)).fetchone()
            if not imp or not imp["playlist_id"]:
                return 0
            pid = str(imp["playlist_id"])
            if not conn.execute("SELECT 1 FROM user_playlists WHERE id = ?", (pid,)).fetchone():
                return 0

            # All import items with a valid local track_id ordered by source position
            item_rows = conn.execute(
                """
                SELECT i.position, i.track_id, i.playlist_synced
                FROM playlist_import_items i
                JOIN tracks t ON t.id = i.track_id
                WHERE i.import_id = ? AND i.state IN ('in_library', 'downloaded') AND i.track_id IS NOT NULL
                ORDER BY i.position ASC
                """,
                (import_id,),
            ).fetchall()
            to_add = [r for r in item_rows if int(r["playlist_synced"] or 0) == 0]
            if not to_add:
                return 0

            # Map source position -> track_id for all items of this import
            pos_to_tid = {int(r["position"]): str(r["track_id"]) for r in item_rows}
            sorted_positions = sorted(pos_to_tid.keys())

            current_rows = conn.execute(
                "SELECT track_id, added_at FROM user_playlist_items WHERE playlist_id = ? ORDER BY position ASC",
                (pid,),
            ).fetchall()
            entries: list[tuple[str, int]] = [(str(r["track_id"]), int(r["added_at"])) for r in current_rows]
            existing_tids = {tid for tid, _ in entries}

            synced_positions: list[int] = []
            for r in to_add:
                pos = int(r["position"])
                tid = str(r["track_id"])
                synced_positions.append(pos)
                if tid in existing_tids:
                    continue

                # Build current index lookup for existing playlist items
                tid_to_idx = {t: idx for idx, (t, _) in enumerate(entries)}
                insert_idx: int | None = None

                # Nearest predecessor (largest source pos < pos) currently in the playlist -> insert right after it
                for p in reversed(sorted_positions):
                    if p >= pos:
                        continue
                    pred_tid = pos_to_tid[p]
                    if pred_tid in tid_to_idx:
                        insert_idx = tid_to_idx[pred_tid] + 1
                        break

                # Else nearest successor (smallest source pos > pos) currently in the playlist -> insert right before it
                if insert_idx is None:
                    for p in sorted_positions:
                        if p <= pos:
                            continue
                        succ_tid = pos_to_tid[p]
                        if succ_tid in tid_to_idx:
                            insert_idx = tid_to_idx[succ_tid]
                            break

                if insert_idx is None:
                    entries.append((tid, now))
                else:
                    entries.insert(insert_idx, (tid, now))
                existing_tids.add(tid)
                added_count += 1

            if added_count > 0:
                conn.execute("DELETE FROM user_playlist_items WHERE playlist_id = ?", (pid,))
                conn.executemany(
                    "INSERT INTO user_playlist_items (playlist_id, position, track_id, added_at) VALUES (?, ?, ?, ?)",
                    [(pid, idx, tid, ts) for idx, (tid, ts) in enumerate(entries)],
                )
                conn.execute("UPDATE user_playlists SET updated_at = ? WHERE id = ?", (now, pid))

            if synced_positions:
                conn.executemany(
                    "UPDATE playlist_import_items SET playlist_synced = 1, updated_at = ? "
                    "WHERE import_id = ? AND position = ?",
                    [(now, import_id, p) for p in synced_positions],
                )
        return added_count

    def _enqueue_selected_items(
        self,
        import_id: str,
        target_positions: list[int] | None,
        *,
        user_id: str,
        priority: int = 100,
    ) -> tuple[int, int]:
        """Enqueue matched items via JobQueueWorker.enqueue_batch with source='playlist_import'."""
        with self.db.read() as conn:
            if target_positions is None:
                rows = conn.execute(
                    "SELECT * FROM playlist_import_items WHERE import_id = ? AND state = 'matched' ORDER BY position ASC",
                    (import_id,),
                ).fetchall()
            else:
                pos_set = sorted({int(p) for p in target_positions})
                if not pos_set:
                    return 0, 0
                ph = ",".join("?" for _ in pos_set)
                rows = conn.execute(
                    f"SELECT * FROM playlist_import_items WHERE import_id = ? AND position IN ({ph}) ORDER BY position ASC",
                    [import_id, *pos_set],
                ).fetchall()

        queued_total = 0
        skipped_total = 0
        now = int(time.time())

        # Prepare items to enqueue via enqueue_batch
        to_enqueue: list[tuple[int, dict[str, Any]]] = []
        for r in rows:
            pos = int(r["position"])
            st = str(r["state"])
            if st != "matched" or not r["match_json"]:
                skipped_total += 1
                continue
            try:
                match_obj = json.loads(r["match_json"])
            except Exception:
                skipped_total += 1
                continue
            if not isinstance(match_obj, dict):
                skipped_total += 1
                continue
            payload = {
                **match_obj,
                "source": "playlist_import",
                "import_id": import_id,
                "import_position": pos,
            }
            to_enqueue.append((pos, payload))

        if not to_enqueue:
            return 0, skipped_total

        # Enqueue in a batch so enqueue_batch handles dedupe + clear_deleted_recordings
        res = self.queue.enqueue_batch([p for _, p in to_enqueue], user_id=user_id, priority=priority)
        queued_total = int(res.get("queued") or 0)
        skipped_total += int(res.get("skipped") or 0)

        # Map each item to its job_id or existing local track
        with self.db.write() as conn:
            active_jobs = conn.execute(
                "SELECT id, payload_json FROM jobs WHERE status IN ('queued', 'running')"
            ).fetchall()
            by_pos: dict[int, str] = {}
            by_apple: dict[str, str] = {}
            by_isrc: dict[str, str] = {}
            for jr in active_jobs:
                try:
                    jp = json.loads(jr["payload_json"] or "{}")
                except Exception:
                    continue
                jid = str(jr["id"])
                if jp.get("import_id") == import_id and jp.get("import_position") is not None:
                    by_pos[int(jp["import_position"])] = jid
                aid = clean_one_line(jp.get("apple_song_id") or jp.get("track_id"), 32)
                if aid:
                    by_apple.setdefault(aid, jid)
                isrc = clean_one_line(jp.get("isrc"), 32).upper()
                if isrc:
                    by_isrc.setdefault(isrc, jid)

            for pos, payload in to_enqueue:
                aid = clean_one_line(payload.get("apple_song_id") or payload.get("track_id"), 32)
                isrc = clean_one_line(payload.get("isrc"), 32).upper()
                jid = by_pos.get(pos) or (by_apple.get(aid) if aid else None) or (by_isrc.get(isrc) if isrc else None)
                if jid:
                    conn.execute(
                        "UPDATE playlist_import_items SET state = 'queued', job_id = ?, error = '', updated_at = ? "
                        "WHERE import_id = ? AND position = ?",
                        (jid, now, import_id, pos),
                    )
                    continue
                existing_track = self.queue.find_existing_track(payload)
                if existing_track:
                    conn.execute(
                        "UPDATE playlist_import_items SET state = 'in_library', track_id = ?, error = '', updated_at = ? "
                        "WHERE import_id = ? AND position = ?",
                        (str(existing_track["id"]), now, import_id, pos),
                    )

            self._refresh_import_status(conn, import_id)

        return queued_total, skipped_total

    def confirm_import(
        self,
        import_id: str,
        *,
        positions: list[int] | None,
        create_playlist: bool,
        playlist_name: str,
        user: dict[str, Any],
    ) -> dict[str, Any]:
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM playlist_imports WHERE id = ?", (import_id,)).fetchone()
            if not row:
                raise ImportServiceError("not_found", "导入记录不存在", 404)
            imp_kind = str(row["kind"])

        user_id = str(user["id"])
        queued, skipped = self._enqueue_selected_items(
            import_id,
            positions,
            user_id=user_id,
            priority=80 if imp_kind == "chart" else 100,
        )

        playlist_id: str | None = None
        with self.db.write() as conn:
            conn.execute(
                "UPDATE playlist_imports SET confirmed_by_user_id = ?, updated_at = ? WHERE id = ?",
                (user_id, int(time.time()), import_id),
            )
            cur = conn.execute("SELECT playlist_id FROM playlist_imports WHERE id = ?", (import_id,)).fetchone()
            if cur and cur["playlist_id"]:
                playlist_id = str(cur["playlist_id"])

        if create_playlist:
            owner_id = self._resolve_playlist_owner(user)
            playlist_id = self._ensure_import_playlist(
                import_id,
                playlist_name=playlist_name,
                owner_user_id=owner_id,
            )

        if playlist_id:
            self.sync_playlist_for_import(import_id)

        with self.db.write() as conn:
            self._refresh_import_status(conn, import_id)
            imp_row = conn.execute("SELECT * FROM playlist_imports WHERE id = ?", (import_id,)).fetchone()
            formatted = self._format_import(conn, imp_row)

        return {
            "queued": queued,
            "skipped": skipped,
            "playlist_id": formatted["playlist_id"],
            "import": formatted,
        }

    # ---- Rematch & Delete -------------------------------------------------

    def rematch_import(self, import_id: str) -> dict[str, Any]:
        now = int(time.time())
        with self.db.write() as conn:
            row = conn.execute("SELECT * FROM playlist_imports WHERE id = ?", (import_id,)).fetchone()
            if not row:
                raise ImportServiceError("not_found", "导入记录不存在", 404)
            changed = conn.execute(
                """
                UPDATE playlist_import_items
                SET state = 'pending', prev_state = '', reason = '', error = '', force_rematch = 1, updated_at = ?
                WHERE import_id = ? AND state IN ('not_found', 'failed')
                """,
                (now, import_id),
            ).rowcount
            if changed:
                self._refresh_import_status(conn, import_id, paused=False)
            updated = conn.execute("SELECT * FROM playlist_imports WHERE id = ?", (import_id,)).fetchone()
            formatted = self._format_import(conn, updated)
        if changed:
            with self._retry_lock:
                for key in [k for k in self._item_retries if k[0] == import_id]:
                    self._item_retries.pop(key, None)
            self._wake.set()
        return formatted

    def delete_import(self, import_id: str) -> None:
        with self.db.write() as conn:
            deleted = conn.execute("DELETE FROM playlist_imports WHERE id = ?", (import_id,)).rowcount
            if not deleted:
                raise ImportServiceError("not_found", "导入记录不存在", 404)
        with self._retry_lock:
            for key in [k for k in self._item_retries if k[0] == import_id]:
                self._item_retries.pop(key, None)

    # ---- Download Completion Hook & Reconciliation ------------------------

    def on_job_finished(
        self,
        job_id: str,
        status: str,
        payload: dict[str, Any],
        result: dict[str, Any],
        error: str,
    ) -> None:
        """Called by JobQueueWorker whenever a download job finishes (including retried failed jobs)."""
        now = int(time.time())
        affected_imports: set[str] = set()
        with self.db.write() as conn:
            rows = conn.execute(
                "SELECT import_id, position, match_json FROM playlist_import_items "
                "WHERE job_id = ? AND state IN ('queued', 'failed')",
                (job_id,),
            ).fetchall()
            if not rows and payload.get("import_id") and payload.get("import_position") is not None:
                rows = conn.execute(
                    "SELECT import_id, position, match_json FROM playlist_import_items "
                    "WHERE import_id = ? AND position = ? AND state IN ('queued', 'failed')",
                    (str(payload["import_id"]), int(payload["import_position"])),
                ).fetchall()
            if not rows:
                return

            track_id = str(result.get("track_id") or "").strip() or None
            if status == "succeeded" and not track_id:
                existing = self.queue.find_existing_track(payload)
                if existing:
                    track_id = str(existing["id"])

            for r in rows:
                imp_id = str(r["import_id"])
                pos = int(r["position"])
                affected_imports.add(imp_id)
                if status == "succeeded":
                    valid_tid = None
                    if track_id and conn.execute("SELECT 1 FROM tracks WHERE id = ?", (track_id,)).fetchone():
                        valid_tid = track_id
                    conn.execute(
                        "UPDATE playlist_import_items SET state = 'downloaded', track_id = ?, error = '', updated_at = ? "
                        "WHERE import_id = ? AND position = ?",
                        (valid_tid, now, imp_id, pos),
                    )
                else:
                    conn.execute(
                        "UPDATE playlist_import_items SET state = 'failed', error = ?, updated_at = ? "
                        "WHERE import_id = ? AND position = ?",
                        (clean_one_line(error, 300) or "下载失败", now, imp_id, pos),
                    )

            for imp_id in affected_imports:
                self._refresh_import_status(conn, imp_id)

        for imp_id in affected_imports:
            self.sync_playlist_for_import(imp_id)

    def reconcile_import(self, import_id: str) -> None:
        """Reconcile queued items and retried failed-with-job items against jobs table or tracks table."""
        with self.db.read() as conn:
            candidate_rows = conn.execute(
                "SELECT position, state, job_id, match_json, error FROM playlist_import_items "
                "WHERE import_id = ? AND (state = 'queued' OR (state = 'failed' AND job_id != ''))",
                (import_id,),
            ).fetchall()
        if not candidate_rows:
            return

        now = int(time.time())
        changed = False
        needs_playlist_sync = False

        matches_for_lookup: list[tuple[int, str, dict[str, Any]]] = []
        job_ids = [str(r["job_id"]) for r in candidate_rows if r["job_id"]]
        jobs_by_id: dict[str, dict[str, Any]] = {}
        if job_ids:
            with self.db.read() as conn:
                ph = ",".join("?" for _ in job_ids)
                for jr in conn.execute(
                    f"SELECT id, status, result_json, error FROM jobs WHERE id IN ({ph})",
                    job_ids,
                ):
                    jobs_by_id[str(jr["id"])] = dict(jr)

        updates: list[tuple[str, str | None, str, int, str]] = []  # (new_state, track_id, error, pos, old_state)
        for r in candidate_rows:
            pos = int(r["position"])
            cur_state = str(r["state"])
            jid = str(r["job_id"] or "")
            jrow = jobs_by_id.get(jid)
            match_obj: dict[str, Any] = {}
            if r["match_json"]:
                try:
                    match_obj = json.loads(r["match_json"])
                except Exception:
                    match_obj = {}

            if jrow is not None:
                jst = str(jrow["status"])
                if jst in ("queued", "running"):
                    if cur_state == "failed":
                        updates.append(("queued", None, "", pos, cur_state))
                    continue
                if jst == "succeeded":
                    tid = None
                    try:
                        res = json.loads(jrow["result_json"] or "{}")
                        tid = str(res.get("track_id") or "").strip() or None
                    except Exception:
                        tid = None
                    if not tid and match_obj:
                        found = match_library_tracks(self.db, [match_obj])[0]
                        if found:
                            tid = str(found["id"])
                    updates.append(("downloaded", tid, "", pos, cur_state))
                    needs_playlist_sync = True
                elif jst == "failed":
                    err_msg = clean_one_line(jrow["error"], 300) or "下载失败"
                    if cur_state != "failed" or err_msg != str(r["error"] or ""):
                        updates.append(("failed", None, err_msg, pos, cur_state))
                elif jst == "cancelled":
                    found = match_library_tracks(self.db, [match_obj])[0] if match_obj else None
                    if found:
                        updates.append(("downloaded", str(found["id"]), "", pos, cur_state))
                        needs_playlist_sync = True
                    elif cur_state == "queued":
                        updates.append(("failed", None, "下载任务已取消", pos, cur_state))
            else:
                # Job row was cleared by user: look up library by Apple ID / ISRC / title+artist
                matches_for_lookup.append((pos, cur_state, match_obj))

        if matches_for_lookup:
            found_tracks = match_library_tracks(self.db, [m for _, _, m in matches_for_lookup])
            for (pos, cur_state, _m), track in zip(matches_for_lookup, found_tracks):
                if track:
                    updates.append(("downloaded", str(track["id"]), "", pos, cur_state))
                    needs_playlist_sync = True
                elif cur_state == "queued":
                    updates.append(("failed", None, "下载记录已清除且曲库中未找到该歌曲", pos, cur_state))

        if updates:
            with self.db.write() as conn:
                for new_state, tid, err, pos, old_state in updates:
                    valid_tid = None
                    if tid and conn.execute("SELECT 1 FROM tracks WHERE id = ?", (tid,)).fetchone():
                        valid_tid = tid
                    conn.execute(
                        "UPDATE playlist_import_items SET state = ?, track_id = ?, error = ?, updated_at = ? "
                        "WHERE import_id = ? AND position = ? AND state = ?",
                        (new_state, valid_tid, err, now, import_id, pos, old_state),
                    )
                    changed = True
                if changed:
                    self._refresh_import_status(conn, import_id)

        if needs_playlist_sync:
            self.sync_playlist_for_import(import_id)

    # ---- Background Matching Loop -----------------------------------------

    def _next_pending_work(self) -> tuple[dict[str, Any] | None, float]:
        """Return (work_row, wait_secs), skipping backed-off items so ready items proceed immediately.

        Only returns (None, shortest_wait) when EVERY pending item is currently in retry backoff.
        """
        now_mono = self._clock()
        with self._retry_lock:
            backed_off = {k: until for k, (_att, until) in self._item_retries.items() if until > now_mono}
        fetch_limit = len(backed_off) + 1
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT i.import_id, i.position, i.song_json, i.force_rematch,
                       p.kind, p.priority, p.auto_enqueue, p.created_by_user_id, p.warning
                FROM playlist_import_items i
                JOIN playlist_imports p ON p.id = i.import_id
                WHERE i.state = 'pending'
                ORDER BY p.priority ASC, p.created_at ASC, i.position ASC
                LIMIT ?
                """,
                (fetch_limit,),
            ).fetchall()
        if not rows:
            return None, 0.0

        min_wait: float | None = None
        for row in rows:
            key = (str(row["import_id"]), int(row["position"]))
            until = backed_off.get(key)
            if until is None or until <= now_mono:
                return dict(row), 0.0
            rem = until - now_mono
            if min_wait is None or rem < min_wait:
                min_wait = rem
        return None, (min_wait if min_wait is not None else 0.0)

    def _clear_retry_and_warning(self, conn: Any, imp_id: str, pos: int) -> None:
        with self._retry_lock:
            self._item_retries.pop((imp_id, pos), None)
        imp_row = conn.execute("SELECT warning FROM playlist_imports WHERE id = ?", (imp_id,)).fetchone()
        cur_warn = str(imp_row["warning"] or "") if imp_row else ""
        clear_warn = (
            ""
            if (
                cur_warn.startswith(RATE_LIMIT_WARNING_PREFIX)
                or cur_warn.startswith(APPLE_429_WARNING_PREFIX)
                or cur_warn.startswith(TRANSIENT_WARNING_PREFIX)
            )
            else None
        )
        self._refresh_import_status(conn, imp_id, paused=False, warning=clear_warn)

    def process_next_pending(self, *, stop_event: threading.Event | None = None) -> bool:
        """Process a single pending import item synchronously (used by the worker loop and tests).

        Returns True if an item was processed or paused, False if no ready pending work exists.
        """
        work, _wait_secs = self._next_pending_work()
        if work is None:
            return False

        imp_id = str(work["import_id"])
        pos = int(work["position"])
        try:
            song = json.loads(work["song_json"] or "{}")
        except Exception:
            song = {}

        # Re-check local library first (fast, no network)
        local_track = match_source_songs_in_library(self.db, [song])[0]
        now = int(time.time())
        if local_track is not None:
            with self.db.write() as conn:
                exists = conn.execute(
                    "SELECT 1 FROM playlist_import_items WHERE import_id = ? AND position = ? AND state = 'pending'",
                    (imp_id, pos),
                ).fetchone()
                if not exists:
                    return True
                conn.execute(
                    "UPDATE playlist_import_items SET state = 'in_library', track_id = ?, reason = '', error = '', "
                    "force_rematch = 0, updated_at = ? WHERE import_id = ? AND position = ?",
                    (str(local_track["id"]), now, imp_id, pos),
                )
                self._clear_retry_and_warning(conn, imp_id, pos)
            self.sync_playlist_for_import(imp_id)
            return True

        # Check Apple 429 cooldown
        now_mono = self._clock()
        if self._amp_429_until > now_mono:
            wait_s = max(1, int(round(self._amp_429_until - now_mono)))
            with self.db.write() as conn:
                self._refresh_import_status(
                    conn,
                    imp_id,
                    paused=True,
                    warning=f"{APPLE_429_WARNING_PREFIX}，已暂停匹配，约 {wait_s} 秒后自动继续",
                )
            return True

        # External match via iTunes + Apple ID/ISRC/CN artist lookup
        sfs = self.pool.subscription_storefronts()
        lang = str(self.queue.current_settings().get("metadata_lang") or "zh-Hans-CN")
        imp_prio = int(work["priority"] or IMPORT_PRIORITY_PLAYLIST)
        if imp_prio <= IMPORT_PRIORITY_CHART_SINGLE:
            itunes_prio = PRIORITY_CHART_SINGLE
        elif str(work["kind"]) == "chart":
            itunes_prio = PRIORITY_CHART_BATCH
        else:
            itunes_prio = PRIORITY_IMPORT

        try:
            decision = self.matcher.match_song(
                song,
                storefronts=sfs,
                lang=lang,
                priority=itunes_prio,
                bypass_cache=bool(work["force_rematch"]),
                stop_event=stop_event,
            )
        except ItunesRateLimitedError as exc:
            mins = max(1, int(round(exc.retry_after / 60.0)))
            warn = f"{RATE_LIMIT_WARNING_PREFIX}，已暂停匹配，约 {mins} 分钟后自动继续"
            with self.db.write() as conn:
                self._refresh_import_status(conn, imp_id, paused=True, warning=warn)
            return True
        except ItunesCancelledError:
            return False
        except AmpHttpError as exc:
            if exc.status == 429:
                self._amp_429_until = self._clock() + 60.0
                with self.db.write() as conn:
                    self._refresh_import_status(
                        conn,
                        imp_id,
                        paused=True,
                        warning=f"{APPLE_429_WARNING_PREFIX}，已暂停匹配，约 1 分钟后自动继续",
                    )
                return True
            if _is_transient_network_error(exc):
                return self._handle_transient_item_error(imp_id, pos, f"Apple 目录服务暂时不可用（HTTP {exc.status}）")
            with self.db.write() as conn:
                conn.execute(
                    "UPDATE playlist_import_items SET state = 'failed', error = ?, force_rematch = 0, updated_at = ? "
                    "WHERE import_id = ? AND position = ? AND state = 'pending'",
                    (f"Apple 目录查询失败（HTTP {exc.status}）", now, imp_id, pos),
                )
                self._clear_retry_and_warning(conn, imp_id, pos)
            return True
        except Exception as exc:
            if _is_transient_network_error(exc):
                return self._handle_transient_item_error(imp_id, pos, clean_one_line(exc, 240) or "网络连接失败")
            logger.exception("Unexpected error matching import %s item %s", imp_id, pos)
            with self.db.write() as conn:
                conn.execute(
                    "UPDATE playlist_import_items SET state = 'failed', error = ?, force_rematch = 0, updated_at = ? "
                    "WHERE import_id = ? AND position = ? AND state = 'pending'",
                    (f"匹配异常：{clean_one_line(exc, 200)}", now, imp_id, pos),
                )
                self._clear_retry_and_warning(conn, imp_id, pos)
            return True

        # Persist match decision (guard against concurrent DELETE of the import)
        now = int(time.time())
        auto_enqueue = bool(work["auto_enqueue"]) and decision.state == "matched"
        with self.db.write() as conn:
            imp_row = conn.execute("SELECT warning FROM playlist_imports WHERE id = ?", (imp_id,)).fetchone()
            if not imp_row:
                return True
            cur_item = conn.execute(
                "SELECT state FROM playlist_import_items WHERE import_id = ? AND position = ?",
                (imp_id, pos),
            ).fetchone()
            if not cur_item or str(cur_item["state"]) != "pending":
                return True
            conn.execute(
                """
                UPDATE playlist_import_items
                SET state = ?, reason = ?, match_json = ?, candidates_json = ?, error = '', force_rematch = 0, updated_at = ?
                WHERE import_id = ? AND position = ?
                """,
                (
                    decision.state,
                    decision.reason,
                    json.dumps(decision.match, ensure_ascii=False) if decision.match else "",
                    json.dumps(decision.candidates[:5], ensure_ascii=False),
                    now,
                    imp_id,
                    pos,
                ),
            )
            self._clear_retry_and_warning(conn, imp_id, pos)

        if auto_enqueue:
            self._enqueue_selected_items(
                imp_id,
                [pos],
                user_id=str(work["created_by_user_id"] or ""),
                priority=80,
            )

        return True

    def _handle_transient_item_error(self, imp_id: str, pos: int, detail: str) -> bool:
        """Apply 5/30/120s per-item backoff for transient network errors; mark failed after exhausting retries."""
        now_mono = self._clock()
        now = int(time.time())
        with self._retry_lock:
            prev_attempts = self._item_retries.get((imp_id, pos), (0, 0.0))[0]
            attempts = prev_attempts + 1
            if attempts <= len(TRANSIENT_RETRY_BACKOFF_SECS):
                delay = TRANSIENT_RETRY_BACKOFF_SECS[attempts - 1]
                self._item_retries[(imp_id, pos)] = (attempts, now_mono + delay)
                should_fail = False
            else:
                self._item_retries.pop((imp_id, pos), None)
                delay = 0
                should_fail = True

        with self.db.write() as conn:
            if not should_fail:
                warn = (
                    f"{TRANSIENT_WARNING_PREFIX}（{clean_one_line(detail, 80)}），已暂停匹配，"
                    f"{delay} 秒后重试（第 {attempts}/{len(TRANSIENT_RETRY_BACKOFF_SECS)} 次）"
                )
                self._refresh_import_status(conn, imp_id, paused=True, warning=warn)
            else:
                conn.execute(
                    "UPDATE playlist_import_items SET state = 'failed', error = ?, force_rematch = 0, updated_at = ? "
                    "WHERE import_id = ? AND position = ? AND state = 'pending'",
                    (clean_one_line(detail, 240) or "网络连接失败", now, imp_id, pos),
                )
                self._clear_retry_and_warning(conn, imp_id, pos)
        return True

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                cd_itunes = self.itunes.cooldown_remaining()
                cd_amp = max(0.0, self._amp_429_until - self._clock())
                wait_cd = max(cd_itunes, cd_amp)
                if wait_cd > 0:
                    self._stop.wait(timeout=min(wait_cd, 5.0))
                    continue

                work, retry_wait = self._next_pending_work()
                if work is None:
                    if retry_wait > 0:
                        self._stop.wait(timeout=min(retry_wait, 2.0))
                    else:
                        self._wake.wait(timeout=2.0)
                        self._wake.clear()
                    continue

                did_work = self.process_next_pending(stop_event=self._stop)
                if not did_work:
                    self._wake.wait(timeout=1.0)
                    self._wake.clear()
            except Exception:
                logger.exception("Unexpected error in playlist import background matcher")
                self._stop.wait(timeout=2.0)
