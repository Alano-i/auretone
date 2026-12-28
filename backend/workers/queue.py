"""Persistent SQLite download queue with multi-region ISRC fallback and anti-throttle jitter."""

from __future__ import annotations

import json
import random
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from backend.apple.account_pool import AccountPool
from backend.apple.amp_client import AmpCatalogClient
from backend.apple.hiro_runner import HiroError, HiroRunner
from backend.config import AuretoneConfig
from backend.db import Database
from backend.pipeline.audio import atomic_install_track, prepare_cover_bytes, transcode_or_remux, write_tags_and_cover
from backend.pipeline.filters import build_target_relpath, clean_one_line, normalize_artist_token, normalize_title
from backend.pipeline.scanner import LibraryScanner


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
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._executor: ThreadPoolExecutor | None = None
        self._active_lock = threading.Lock()
        self._active_jobs: set[str] = set()
        self._recover_interrupted_jobs()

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
            "write_lrc": self.cfg.default_write_lrc,
            "concurrency": self.cfg.default_concurrency,
            "throttle_min_secs": self.cfg.default_throttle_min_secs,
            "throttle_max_secs": self.cfg.default_throttle_max_secs,
            "theme": "auto",
        }

    def current_settings(self) -> dict[str, Any]:
        return self.db.get_all_settings(self.settings_defaults())

    def find_existing_track(self, item: dict[str, Any]) -> dict[str, Any] | None:
        isrc = clean_one_line(item.get("isrc"), 32).upper()
        apple_id = clean_one_line(item.get("apple_song_id") or item.get("track_id"), 32)
        title_norm = normalize_title(item.get("title"))
        aa_norm = normalize_artist_token(item.get("album_artist") or item.get("artist"))
        album = clean_one_line(item.get("album"), 300)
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
                if album:
                    row = conn.execute(
                        "SELECT id, title, file_path, quality_tier FROM tracks "
                        "WHERE title_norm = ? AND album_artist_norm = ? AND album = ? LIMIT 1",
                        (title_norm, aa_norm, album),
                    ).fetchone()
                    if row:
                        return dict(row)
                row = conn.execute(
                    "SELECT id, title, file_path, quality_tier FROM tracks "
                    "WHERE title_norm = ? AND album_artist_norm = ? LIMIT 1",
                    (title_norm, aa_norm),
                ).fetchone()
                if row:
                    return dict(row)
        return None

    def enqueue_batch(self, items: list[dict[str, Any]], *, user_id: str = "", priority: int = 100) -> dict[str, Any]:
        now = int(time.time())
        queued_ids: list[str] = []
        skipped = 0
        with self.db.write() as conn:
            for raw in items:
                if not isinstance(raw, dict):
                    continue
                if not clean_one_line(raw.get("title"), 300) and not clean_one_line(raw.get("apple_song_id") or raw.get("view_url"), 300):
                    continue
                if self.find_existing_track(raw):
                    skipped += 1
                    continue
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
            out.append(
                {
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
            )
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
        write_lrc = bool(settings.get("write_lrc", True))

        work_dir = self.cfg.staging_dir / job_id
        try:
            # Deduplicate again just before downloading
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
            canonical_meta = dict(payload)
            if not canonical_meta.get("title") and canonical_meta.get("apple_song_id"):
                looked = self.amp.lookup_song(
                    str(canonical_meta["apple_song_id"]),
                    preferred_sf or candidates[0]["storefront"],
                    metadata_lang,
                )
                if looked:
                    canonical_meta.update(looked)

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
                try:
                    dl_result = self.hiro.download_track(
                        target_url,
                        Path(acc["state_dir"]),
                        work_dir / f"hiro-{sf.lower()}",
                    )
                    winning_acc = acc
                    self.pool.record_success(acc["id"])
                    # Fill missing fields from alt_song without overriding canonical localized title/artist/album
                    if alt_song:
                        for k in ("isrc", "cover_url", "genre", "release_date", "track_no", "disc_no", "apple_song_id"):
                            if not canonical_meta.get(k) and alt_song.get(k):
                                canonical_meta[k] = alt_song[k]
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

            # Transcode / remux according to user's FLAC vs ALAC preference
            processed = transcode_or_remux(
                dl_result.audio_path,
                work_dir / "out",
                output_format=output_format,
                effective_quality=dl_result.effective_quality,
                ffmpeg_bin=self.cfg.ffmpeg_bin,
                timeout_secs=min(self.cfg.job_timeout_secs, 300.0),
            )

            # Fetch & safely compress cover art (<= 1.8 MiB)
            cover_bytes = b""
            cover_mime = "image/jpeg"
            cover_url = str(canonical_meta.get("cover_url") or "").strip()
            if cover_url:
                try:
                    raw_cover = self.amp.fetch_cover(cover_url)
                    if raw_cover:
                        cover_bytes, cover_mime = prepare_cover_bytes(raw_cover)
                except Exception:
                    cover_bytes = b""

            canonical_meta["source_storefront"] = winning_acc["storefront"]
            write_tags_and_cover(
                processed,
                meta=canonical_meta,
                cover_bytes=cover_bytes or None,
                cover_mime=cover_mime,
                lyrics_lrc=dl_result.lyrics_lrc,
            )

            rel_dest = build_target_relpath(
                artist=clean_one_line(canonical_meta.get("artist"), 200),
                album_artist=clean_one_line(canonical_meta.get("album_artist") or canonical_meta.get("artist"), 200),
                album=clean_one_line(canonical_meta.get("album"), 300),
                title=clean_one_line(canonical_meta.get("title"), 300),
                ext=processed.suffix,
            )
            dest_audio = self.cfg.music_dir / rel_dest
            lrc_written = atomic_install_track(
                processed,
                dest_audio,
                lyrics_lrc=dl_result.lyrics_lrc,
                write_lrc=write_lrc,
            )
            indexed = self.scanner.index_single_file(dest_audio)
            res = {
                "action": "imported",
                "track_id": indexed["id"],
                "file_path": indexed["file_path"],
                "codec": indexed["codec"],
                "bit_depth": indexed["bit_depth"],
                "sample_rate": indexed["sample_rate"],
                "quality_tier": indexed["quality_tier"],
                "source_storefront": winning_acc["storefront"],
                "account_id": winning_acc["id"],
                "cross_region_fallback": bool(preferred_sf and winning_acc["storefront"] != preferred_sf),
                "tried_storefronts": tried_storefronts,
                "has_cover": indexed["has_cover"],
                "has_lrc": bool(lrc_written is not None),
            }
            self._mark_succeeded(job_id, winning_acc["id"], res)
            return {"ok": True, **res}
        except Exception as exc:  # noqa: BLE001
            self._mark_failed(job_id, clean_one_line(exc, 500))
            return {"ok": False, "error": clean_one_line(exc, 500)}
        finally:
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
        conc = max(1, min(4, int(self.current_settings().get("concurrency") or self.cfg.default_concurrency)))
        self._executor = ThreadPoolExecutor(max_workers=conc, thread_name_prefix="auretone-dl")
        self._thread = threading.Thread(target=self._loop, name="auretone-queue", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=5)
        if self._executor:
            self._executor.shutdown(wait=False, cancel_futures=True)

    def _run_and_release(self, job_id: str) -> None:
        try:
            self.process_job(job_id)
            settings = self.current_settings()
            lo = float(settings.get("throttle_min_secs") or 0.0)
            hi = max(lo, float(settings.get("throttle_max_secs") or lo))
            if hi > 0 and not self._stop.is_set():
                self._stop.wait(random.uniform(lo, hi))
        finally:
            with self._active_lock:
                self._active_jobs.discard(job_id)
            self._wake.set()

    def _loop(self) -> None:
        while not self._stop.is_set():
            settings = self.current_settings()
            max_conc = max(1, min(4, int(settings.get("concurrency") or 2)))
            with self._active_lock:
                slots = max(0, max_conc - len(self._active_jobs))
                active_snapshot = set(self._active_jobs)

            if slots > 0:
                now = int(time.time())
                with self.db.read() as conn:
                    rows = conn.execute(
                        "SELECT id FROM jobs WHERE status = 'queued' AND scheduled_at <= ? "
                        "ORDER BY priority ASC, created_at ASC LIMIT ?",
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
