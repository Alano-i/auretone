"""Netease Cloud Music & QQ Music charts persistence, daily background refresh, and chart download orchestration."""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Callable

from backend.db import Database
from backend.imports import ImportServiceError
from backend.imports.matcher import match_source_songs_in_library
from backend.imports.service import PlaylistImportService
from backend.imports.sources import (
    NETEASE_CORE_CHARTS,
    QQ_CURATED_CHARTS,
    ExternalSourceClient,
)

logger = logging.getLogger(__name__)

CHART_REFRESH_INTERVAL_SECS = 86400  # 24 hours
CHART_ERROR_BACKOFF_SECS = 300.0  # 5 minutes
PROVIDER_LABELS: dict[str, str] = {
    "netease": "网易云音乐",
    "qq": "QQ 音乐",
}


class ExternalChartsService:
    """Manages persisted Netease & QQ charts with lazy initial load and daily background refresh."""

    def __init__(
        self,
        db: Database,
        sources: ExternalSourceClient,
        imports: PlaylistImportService,
        *,
        refresh_interval_secs: int = CHART_REFRESH_INTERVAL_SECS,
        error_backoff_secs: float = CHART_ERROR_BACKOFF_SECS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.db = db
        self.sources = sources
        self.imports = imports
        self.refresh_interval_secs = max(60, int(refresh_interval_secs))
        self.error_backoff_secs = max(1.0, float(error_backoff_secs))
        self._clock = clock or time.monotonic

        self._lock = threading.Lock()
        self._provider_warnings: dict[str, str] = {"netease": "", "qq": ""}
        self._provider_error_until: dict[str, float] = {}
        self._chart_error_until: dict[tuple[str, str], float] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- Lifecycle --------------------------------------------------------

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._refresh_loop, name="auretone-charts-refresh", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5.0)
            self._thread = None

    def _refresh_loop(self) -> None:
        while not self._stop.wait(timeout=3600.0):
            try:
                self.refresh_stale_charts()
            except Exception:
                logger.exception("Daily external charts refresh failed")

    # ---- Persistence & Refresh --------------------------------------------

    def _upsert_chart_meta(self, provider: str, entries: list[dict[str, Any]]) -> None:
        now = int(time.time())
        with self.db.write() as conn:
            for order, entry in enumerate(entries):
                cid = str(entry["id"])
                name = str(entry["name"])
                cover_url = str(entry.get("cover_url") or "")
                conn.execute(
                    """
                    INSERT INTO external_charts (provider, chart_id, name, cover_url, sort_order, songs_json, updated_at, last_error)
                    VALUES (?, ?, ?, ?, ?, '[]', 0, '')
                    ON CONFLICT(provider, chart_id) DO UPDATE SET
                        name = excluded.name,
                        cover_url = CASE WHEN excluded.cover_url != '' THEN excluded.cover_url ELSE external_charts.cover_url END,
                        sort_order = excluded.sort_order
                    """,
                    (provider, cid, name, cover_url, order),
                )
            # Touch settings timestamp for provider catalog list refresh
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (f"charts_list_updated_{provider}", str(now), now),
            )

    def _seed_fallback_catalog(self, provider: str) -> None:
        defaults = NETEASE_CORE_CHARTS if provider == "netease" else QQ_CURATED_CHARTS
        with self.db.write() as conn:
            existing = conn.execute("SELECT COUNT(*) FROM external_charts WHERE provider = ?", (provider,)).fetchone()[0]
            if int(existing) > 0:
                return
            for order, (cid, name) in enumerate(defaults):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO external_charts (provider, chart_id, name, cover_url, sort_order, songs_json, updated_at, last_error)
                    VALUES (?, ?, ?, '', ?, '[]', 0, '')
                    """,
                    (provider, cid, name, order),
                )

    def _refresh_provider_catalog(self, provider: str) -> str:
        """Fetch chart catalog list for ``provider``. Returns warning string on error."""
        try:
            entries = (
                self.sources.fetch_netease_toplists()
                if provider == "netease"
                else self.sources.fetch_qq_toplists()
            )
            if entries:
                self._upsert_chart_meta(provider, entries)
            self._provider_warnings[provider] = ""
            self._provider_error_until.pop(provider, None)
            return ""
        except Exception as exc:
            logger.warning("Refreshing %s chart list failed: %s", provider, exc)
            self._seed_fallback_catalog(provider)
            msg = f"{PROVIDER_LABELS[provider]}榜单列表更新失败，当前显示缓存数据"
            self._provider_warnings[provider] = msg
            self._provider_error_until[provider] = self._clock() + self.error_backoff_secs
            return msg

    def _ensure_provider_catalog(self, provider: str) -> str:
        if self._clock() < self._provider_error_until.get(provider, 0.0):
            return self._provider_warnings.get(provider, "")
        with self.db.read() as conn:
            cnt = int(conn.execute("SELECT COUNT(*) FROM external_charts WHERE provider = ?", (provider,)).fetchone()[0])
            ts_row = conn.execute(
                "SELECT value FROM settings WHERE key = ?",
                (f"charts_list_updated_{provider}",),
            ).fetchone()
        last_ts = int(ts_row["value"]) if ts_row and str(ts_row["value"]).isdigit() else 0
        now = int(time.time())
        if cnt == 0 or (now - last_ts) >= self.refresh_interval_secs:
            with self._lock:
                if self._clock() < self._provider_error_until.get(provider, 0.0):
                    return self._provider_warnings.get(provider, "")
                # Re-check under lock
                with self.db.read() as conn:
                    cnt2 = int(conn.execute("SELECT COUNT(*) FROM external_charts WHERE provider = ?", (provider,)).fetchone()[0])
                    ts_row2 = conn.execute(
                        "SELECT value FROM settings WHERE key = ?",
                        (f"charts_list_updated_{provider}",),
                    ).fetchone()
                last_ts2 = int(ts_row2["value"]) if ts_row2 and str(ts_row2["value"]).isdigit() else 0
                if cnt2 == 0 or (now - last_ts2) >= self.refresh_interval_secs:
                    return self._refresh_provider_catalog(provider)
        return self._provider_warnings.get(provider, "")

    def _refresh_single_chart(self, provider: str, chart_id: str) -> tuple[bool, str]:
        """Fetch songs for one chart from upstream and persist. Returns (ok, warning)."""
        key = (provider, chart_id)
        try:
            pl = (
                self.sources.fetch_netease_playlist(chart_id, kind="chart")
                if provider == "netease"
                else self.sources.fetch_qq_chart(chart_id)
            )
            now = int(time.time())
            with self.db.write() as conn:
                conn.execute(
                    """
                    INSERT INTO external_charts (provider, chart_id, name, cover_url, sort_order, songs_json, updated_at, last_error)
                    VALUES (?, ?, ?, ?, 99, ?, ?, '')
                    ON CONFLICT(provider, chart_id) DO UPDATE SET
                        name = CASE WHEN excluded.name != '' THEN excluded.name ELSE external_charts.name END,
                        cover_url = CASE WHEN excluded.cover_url != '' THEN excluded.cover_url ELSE external_charts.cover_url END,
                        songs_json = excluded.songs_json,
                        updated_at = excluded.updated_at,
                        last_error = ''
                    """,
                    (
                        provider,
                        chart_id,
                        pl.name,
                        pl.cover_url,
                        json.dumps(pl.songs, ensure_ascii=False),
                        now,
                    ),
                )
            self._chart_error_until.pop(key, None)
            return True, ""
        except Exception as exc:
            logger.warning("Refreshing chart %s/%s failed: %s", provider, chart_id, exc)
            err_msg = f"{PROVIDER_LABELS.get(provider, provider)}榜单更新失败，当前显示已有缓存"
            self._chart_error_until[key] = self._clock() + self.error_backoff_secs
            with self.db.write() as conn:
                conn.execute(
                    "UPDATE external_charts SET last_error = ? WHERE provider = ? AND chart_id = ?",
                    (err_msg, provider, chart_id),
                )
            return False, err_msg

    def refresh_stale_charts(self) -> int:
        """Background daily refresh of already-loaded charts whose updated_at is older than refresh_interval_secs."""
        refreshed = 0
        now = int(time.time())
        for provider in ("netease", "qq"):
            if self._stop.is_set():
                break
            with self.db.read() as conn:
                rows = conn.execute(
                    "SELECT chart_id, updated_at FROM external_charts WHERE provider = ? ORDER BY sort_order ASC",
                    (provider,),
                ).fetchall()
            if not rows:
                continue
            self._refresh_provider_catalog(provider)
            for r in rows:
                if self._stop.is_set():
                    break
                upd = int(r["updated_at"] or 0)
                if upd > 0 and (now - upd) >= self.refresh_interval_secs:
                    ok, _ = self._refresh_single_chart(provider, str(r["chart_id"]))
                    if ok:
                        refreshed += 1
        return refreshed

    # ---- Public API -------------------------------------------------------

    def list_providers(self) -> list[dict[str, Any]]:
        providers_out: list[dict[str, Any]] = []
        for provider in ("netease", "qq"):
            warning = self._ensure_provider_catalog(provider)
            with self.db.read() as conn:
                rows = conn.execute(
                    "SELECT chart_id, name, cover_url, updated_at FROM external_charts "
                    "WHERE provider = ? ORDER BY sort_order ASC, chart_id ASC",
                    (provider,),
                ).fetchall()
            providers_out.append(
                {
                    "id": provider,
                    "label": PROVIDER_LABELS[provider],
                    "charts": [
                        {
                            "id": str(r["chart_id"]),
                            "name": str(r["name"]),
                            "cover_url": str(r["cover_url"] or ""),
                            "updated_at": int(r["updated_at"] or 0),
                        }
                        for r in rows
                    ],
                    "warning": warning,
                }
            )
        return providers_out

    def _chart_download_states(self, provider: str, chart_id: str) -> dict[str, str]:
        """Map song ref_id -> download_state from the chart's import."""
        source_key = f"chart:{provider}:{chart_id}"
        source_url = f"chart://{provider}/{chart_id}"
        with self.db.read() as conn:
            imp_ids = [
                str(r["id"])
                for r in conn.execute(
                    "SELECT id FROM playlist_imports WHERE kind = 'chart' AND (source_key = ? OR source_url = ?) "
                    "ORDER BY created_at ASC",
                    (source_key, source_url),
                ).fetchall()
            ]
        for imp_id in imp_ids:
            self.imports.reconcile_import(imp_id)

        state_by_ref: dict[str, str] = {}
        if not imp_ids:
            return state_by_ref
        with self.db.read() as conn:
            ph = ",".join("?" for _ in imp_ids)
            rows = conn.execute(
                f"""
                SELECT i.song_json, i.state
                FROM playlist_import_items i
                JOIN playlist_imports p ON p.id = i.import_id
                WHERE i.import_id IN ({ph})
                ORDER BY p.created_at ASC, i.updated_at ASC
                """,
                imp_ids,
            ).fetchall()
        for r in rows:
            try:
                song = json.loads(r["song_json"] or "{}")
            except Exception:
                continue
            ref_id = str(song.get("ref_id") or "")
            if not ref_id:
                continue
            raw_state = str(r["state"])
            if raw_state in ("pending", "matched"):
                mapped = "pending"
            elif raw_state in ("review", "queued", "downloaded", "not_found"):
                mapped = raw_state
            elif raw_state == "in_library":
                mapped = "downloaded"
            else:
                mapped = ""
            if mapped:
                state_by_ref[ref_id] = mapped
        return state_by_ref

    def get_chart(self, provider: str, chart_id: str) -> dict[str, Any]:
        prov = (provider or "").strip().lower()
        if prov not in PROVIDER_LABELS:
            raise ImportServiceError("invalid_provider", f"不支持的榜单来源：{provider}", 400)
        cid = str(chart_id or "").strip()
        if not cid or not cid.isdigit():
            raise ImportServiceError("invalid_chart", "无效的榜单编号", 400)

        self._ensure_provider_catalog(prov)

        with self.db.read() as conn:
            row = conn.execute(
                "SELECT * FROM external_charts WHERE provider = ? AND chart_id = ?",
                (prov, cid),
            ).fetchone()

        now = int(time.time())
        warning = ""
        songs: list[dict[str, Any]] = []
        if row:
            try:
                songs = json.loads(row["songs_json"] or "[]")
            except Exception:
                songs = []
        in_error_backoff = self._clock() < self._chart_error_until.get((prov, cid), 0.0)
        needs_fetch = (row is None) or (not songs) or (now - int(row["updated_at"] or 0) >= self.refresh_interval_secs)

        if needs_fetch and not in_error_backoff:
            ok, warn = self._refresh_single_chart(prov, cid)
            if not ok:
                warning = warn
            with self.db.read() as conn:
                row = conn.execute(
                    "SELECT * FROM external_charts WHERE provider = ? AND chart_id = ?",
                    (prov, cid),
                ).fetchone()
            if row:
                try:
                    songs = json.loads(row["songs_json"] or "[]")
                except Exception:
                    songs = []

        if row is None or not songs:
            if warning or in_error_backoff:
                raise ImportServiceError("provider_error", f"{PROVIDER_LABELS[prov]}榜单加载失败，请稍后重试", 502)
            raise ImportServiceError("not_found", "榜单不存在或暂无数据", 404)

        if not warning and row["last_error"]:
            warning = str(row["last_error"])

        # Match ONLY against local library (never call Apple catalog while browsing charts!)
        local_matches = match_source_songs_in_library(self.db, songs)
        dl_states = self._chart_download_states(prov, cid)
        import_id = self.imports.find_chart_import_id(prov, cid)

        annotated: list[dict[str, Any]] = []
        for rank, (song, local_track) in enumerate(zip(songs, local_matches), 1):
            ref_id = str(song.get("ref_id") or "")
            in_lib = local_track is not None
            track_id = str(local_track["id"]) if local_track else None
            dl_state = "downloaded" if in_lib and dl_states.get(ref_id) == "queued" else dl_states.get(ref_id, "")
            if in_lib and dl_state not in ("", "downloaded"):
                dl_state = ""
            annotated.append(
                {
                    **song,
                    "rank": rank,
                    "in_library": in_lib,
                    "track_id": track_id,
                    "download_state": dl_state,
                }
            )

        return {
            "chart": {
                "id": str(row["chart_id"]),
                "name": str(row["name"]),
                "provider": prov,
                "cover_url": str(row["cover_url"] or ""),
                "updated_at": int(row["updated_at"] or 0),
            },
            "import_id": import_id,
            "songs": annotated,
            "warning": warning,
        }

    def download_chart_songs(
        self,
        provider: str,
        chart_id: str,
        ref_ids: list[str],
        *,
        user_id: str,
    ) -> dict[str, Any]:
        chart_data = self.get_chart(provider, chart_id)
        wanted = [str(r).strip() for r in (ref_ids or []) if str(r).strip()]
        if not wanted:
            raise ImportServiceError("invalid_request", "请选择至少一首歌曲", 400)
        by_ref = {str(s.get("ref_id") or ""): s for s in chart_data["songs"]}
        selected_songs: list[dict[str, Any]] = []
        seen: set[str] = set()
        for rid in wanted:
            if rid in seen:
                continue
            s = by_ref.get(rid)
            if s:
                seen.add(rid)
                selected_songs.append(
                    {
                        "title": s["title"],
                        "artist": s["artist"],
                        "artists": s["artists"],
                        "album": s["album"],
                        "duration_ms": s["duration_ms"],
                        "cover_url": s["cover_url"],
                        "ref_id": s["ref_id"],
                    }
                )
        if not selected_songs:
            raise ImportServiceError("not_found", "所选歌曲不在该榜单中", 404)

        chart_meta = chart_data["chart"]
        return self.imports.create_chart_import(
            provider=chart_meta["provider"],
            chart_id=chart_meta["id"],
            chart_name=chart_meta["name"],
            cover_url=chart_meta["cover_url"],
            songs=selected_songs,
            user_id=user_id,
        )
