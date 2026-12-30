"""增量文件系统扫描器：无损索引现有 /music 曲库，并支持多实例共享目录（如 Syncthing 双向同步）。

核心多端协同能力：
- 自动跳过隐藏目录（``.stversions``、``.stfolder``、``.auretone``、``.trash``）与同步临时文件。
- 自动裁决 ``*.sync-conflict-*`` 冲突音频副本：按完整解码完好性、无损规格、内嵌元数据完整度择优保留，
  次优或损坏副本安全移入本端 ``trash_dir`` 回收站。
- 双向对齐 ``/music/.auretone/tombstones/`` 下的跨端可逆删除墓碑。
- 提供 ~1 ms 级目录树结构指纹检测，使后台周期性自动扫盘在无外部变动时几乎零开销。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

from backend.config import AuretoneConfig
from backend.db import EMBEDDED_LYRICS_UNKNOWN, Database
from backend.pipeline.audio import (
    AUDIO_EXTENSIONS,
    prepare_cover_bytes,
    probe_audio_file,
    verify_audio_full_decode,
)
from backend.pipeline.tombstones import (
    parse_sync_conflict_filename,
    reconcile_disk_tombstones,
    tombstones_dir_for,
)
from backend.pipeline.trash import backup_file_to_trash, move_file_to_trash

logger = logging.getLogger(__name__)

_TIER_SCORES = {"HIRES": 3, "LOSSLESS": 2, "LOSSY": 1}


def _is_temp_or_hidden_filename(name: str) -> bool:
    lower = name.lower()
    return (
        name.startswith(".")
        or lower.startswith("~syncthing~")
        or lower.endswith(".part")
        or lower.endswith(".tmp")
    )


def _is_ignored_dirname(name: str) -> bool:
    return name.startswith(".") or name.lower().startswith("~syncthing~")


class LibraryScanner:
    def __init__(self, db: Database, cfg: AuretoneConfig) -> None:
        self.db = db
        self.cfg = cfg
        self._has_pinyin_col = False
        self._scan_lock = threading.RLock()
        self._last_fingerprint: tuple[Any, ...] | None = None
        self._last_scan_monotonic: float = 0.0
        # 可选回调 `(changed_summary_dict) -> None`，当 scan() 发现曲库或墓碑发生实际变更时触发。
        self.on_library_changed: Callable[[dict[str, Any]], None] | None = None

    def _supports_search_pinyin(self, conn: Any) -> bool:
        if not self._has_pinyin_col:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(tracks)").fetchall()}
            self._has_pinyin_col = "search_pinyin" in cols
        return self._has_pinyin_col

    def _cache_cover(self, cover_hash: str, cover_bytes: bytes) -> None:
        if not cover_hash or not cover_bytes:
            return
        target = self.cfg.covers_dir / f"{cover_hash}.jpg"
        if target.is_file() and target.stat().st_size > 0:
            return
        try:
            data, _mime = prepare_cover_bytes(cover_bytes, max_bytes=600_000)
            if data:
                target.write_bytes(data)
        except Exception:
            pass

    def _upsert_track_row(self, conn: Any, info: dict[str, Any], now: int) -> None:
        with_pinyin = self._supports_search_pinyin(conn)
        extra_col = "search_pinyin, " if with_pinyin else ""
        extra_ph = "?, " if with_pinyin else ""
        extra_upd = "search_pinyin = excluded.search_pinyin," if with_pinyin else ""
        extra_val = (info.get("search_pinyin") or "",) if with_pinyin else ()
        conn.execute(
            f"""
            INSERT INTO tracks (
                id, title, title_norm, artist, artists_json, album, album_artist, album_artist_norm,
                {extra_col}initial, genre, release_date, track_no, disc_no, duration_ms,
                isrc, apple_song_id, source_storefront,
                codec, bit_depth, sample_rate, bitrate_bps, channels, quality_tier,
                file_path, file_size, mtime_ns,
                has_cover, cover_hash, has_lyrics, has_embedded_lyrics, has_lrc, lrc_path,
                created_at, updated_at
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?,
                {extra_ph}?, ?, ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?, ?, ?,
                ?, ?
            )
            ON CONFLICT(file_path) DO UPDATE SET
                title = excluded.title,
                title_norm = excluded.title_norm,
                artist = excluded.artist,
                artists_json = excluded.artists_json,
                album = excluded.album,
                album_artist = excluded.album_artist,
                album_artist_norm = excluded.album_artist_norm,
                {extra_upd}
                initial = excluded.initial,
                genre = excluded.genre,
                release_date = excluded.release_date,
                track_no = excluded.track_no,
                disc_no = excluded.disc_no,
                duration_ms = excluded.duration_ms,
                isrc = excluded.isrc,
                apple_song_id = excluded.apple_song_id,
                source_storefront = excluded.source_storefront,
                codec = excluded.codec,
                bit_depth = excluded.bit_depth,
                sample_rate = excluded.sample_rate,
                bitrate_bps = excluded.bitrate_bps,
                channels = excluded.channels,
                quality_tier = excluded.quality_tier,
                file_size = excluded.file_size,
                mtime_ns = excluded.mtime_ns,
                has_cover = excluded.has_cover,
                cover_hash = excluded.cover_hash,
                has_lyrics = excluded.has_lyrics,
                has_embedded_lyrics = excluded.has_embedded_lyrics,
                has_lrc = excluded.has_lrc,
                lrc_path = excluded.lrc_path,
                updated_at = excluded.updated_at
            """,
            (
                info["id"],
                info["title"],
                info["title_norm"],
                info["artist"],
                json.dumps(info["artists"], ensure_ascii=False),
                info["album"],
                info["album_artist"],
                info["album_artist_norm"],
                *extra_val,
                info["initial"],
                info["genre"],
                info["release_date"],
                info["track_no"],
                info["disc_no"],
                info["duration_ms"],
                info["isrc"],
                info["apple_song_id"],
                info["source_storefront"],
                info["codec"],
                info["bit_depth"],
                info["sample_rate"],
                info["bitrate_bps"],
                info["channels"],
                info["quality_tier"],
                info["file_path"],
                info["file_size"],
                info["mtime_ns"],
                1 if info["has_cover"] else 0,
                info["cover_hash"],
                1 if info["has_lyrics"] else 0,
                1 if info["has_embedded_lyrics"] else 0,
                1 if info["has_lrc"] else 0,
                info["lrc_path"],
                now,
                now,
            ),
        )

    def index_single_file(self, path: Path) -> dict[str, Any]:
        info = probe_audio_file(path, self.cfg.music_dir)
        self._cache_cover(info["cover_hash"], info["cover_bytes"])
        now = int(time.time())
        with self.db.write() as conn:
            self._upsert_track_row(conn, info, now)
        info.pop("cover_bytes", None)
        info.pop("embedded_lyrics", None)
        info.pop("assumed", None)
        return info

    def compute_tree_fingerprint(self) -> tuple[Any, ...]:
        """计算可见曲库目录树与共享墓碑目录的轻量级结构指纹（空闲曲库耗时约 1 ms）。"""
        music_root = self.cfg.music_dir.resolve()
        if not music_root.is_dir():
            return ()
        assert self.cfg.trash_dir is not None
        trash_root = self.cfg.trash_dir.resolve()
        trash_in_music = trash_root != music_root and trash_root.is_relative_to(music_root)

        entries: list[tuple[str, int, int]] = []
        for dirpath, dirnames, filenames in os.walk(music_root):
            cur_dir = Path(dirpath)
            dirnames[:] = sorted(
                d
                for d in dirnames
                if not _is_ignored_dirname(d)
                and not (trash_in_music and (cur_dir / d).resolve().is_relative_to(trash_root))
            )
            visible_files = sum(1 for f in filenames if not _is_temp_or_hidden_filename(f))
            try:
                mtime_ns = cur_dir.stat().st_mtime_ns
            except OSError:
                mtime_ns = 0
            rel_dir = "." if cur_dir == music_root else str(cur_dir.relative_to(music_root))
            entries.append((rel_dir, mtime_ns, visible_files))

        tdir = tombstones_dir_for(music_root)
        if tdir.is_dir():
            try:
                t_stat = tdir.stat()
                t_files = tuple(sorted(p.name for p in tdir.iterdir() if not p.name.startswith(".") and p.name.endswith(".json")))
                entries.append((".auretone/tombstones", t_stat.st_mtime_ns, hash(t_files)))
            except OSError:
                pass
        return tuple(entries)

    def has_external_changes(self, *, full_recheck_secs: float = 600.0) -> bool:
        """若从未扫盘、目录树指纹发生变化，或已到达周期性兜底复检间隔，则返回 True。"""
        if self._last_fingerprint is None:
            return True
        if full_recheck_secs > 0 and (time.monotonic() - self._last_scan_monotonic) >= full_recheck_secs:
            return True
        return self.compute_tree_fingerprint() != self._last_fingerprint

    def _score_conflict_candidate(self, path: Path, music_root: Path, *, is_canonical: bool) -> tuple[Any, ...]:
        """为冲突候选文件打分排序：完整解码完好性 > 音频规格 > 元数据完整度 > 原主文件平局优先（防乒乓同步）。"""
        try:
            st = path.stat()
            if st.st_size <= 0:
                return (0, 0, 0, 0, 0, 0, 0, 0, 1 if is_canonical else 0, 0)
            info = probe_audio_file(path, music_root)
        except Exception:
            return (0, 0, 0, 0, 0, 0, 0, 0, 1 if is_canonical else 0, 0)

        decode_status, _ = verify_audio_full_decode(path, ffmpeg_bin=self.cfg.ffmpeg_bin, timeout_secs=30.0)
        is_intact = decode_status != "corrupt" and int(info.get("duration_ms") or 0) > 0
        if not is_intact:
            return (0, 0, 0, 0, 0, 0, 0, 0, 1 if is_canonical else 0, 0)

        tier = _TIER_SCORES.get(str(info.get("quality_tier") or "").upper(), 0)
        return (
            1,
            tier,
            int(info.get("bit_depth") or 0),
            int(info.get("sample_rate") or 0),
            1 if info.get("has_cover") else 0,
            1 if info.get("has_embedded_lyrics") else 0,
            1 if str(info.get("isrc") or "").strip() else 0,
            1 if str(info.get("source_storefront") or "").strip() else 0,
            1 if is_canonical else 0,
            int(info.get("file_size") or 0),
        )

    def _resolve_directory_sync_conflicts(
        self,
        cur_dir: Path,
        filenames: list[str],
        music_root: Path,
    ) -> tuple[list[str], int]:
        """检测并自动裁决 ``cur_dir`` 中的 ``*.sync-conflict-*`` 文件，返回 ``(清理后文件名列表, 裁决数量)``。"""
        conflict_groups: dict[str, list[Path]] = {}
        sidecar_lrc_by_stem: dict[str, Path] = {}
        for name in filenames:
            if _is_temp_or_hidden_filename(name):
                continue
            parsed = parse_sync_conflict_filename(name)
            if parsed is None:
                continue
            canonical_name, ext = parsed
            if ext in AUDIO_EXTENSIONS:
                conflict_groups.setdefault(canonical_name, []).append(cur_dir / name)
            elif ext == ".lrc":
                sidecar_lrc_by_stem[Path(name).stem] = cur_dir / name

        if not conflict_groups and not sidecar_lrc_by_stem:
            return filenames, 0

        assert self.cfg.trash_dir is not None
        trash_dir = self.cfg.trash_dir
        resolved = 0
        consumed_lrc_stems: set[str] = set()

        for canonical_name, cpaths in conflict_groups.items():
            canonical_path = cur_dir / canonical_name
            candidates: list[tuple[Path, bool]] = []
            if canonical_path.is_file():
                candidates.append((canonical_path, True))
            for cp in sorted(cpaths, key=lambda p: p.name):
                if cp.is_file():
                    candidates.append((cp, False))
            if not candidates:
                continue

            scored = [
                (self._score_conflict_candidate(p, music_root, is_canonical=is_canon), p, is_canon)
                for p, is_canon in candidates
            ]
            scored.sort(key=lambda item: item[0], reverse=True)
            best_score, winner_path, winner_is_canon = scored[0]

            try:
                if best_score[0] == 0:
                    # 所有候选均未通过完整性校验：仅将冲突副本移入回收站，保留原主文件不动
                    for _sc, p, is_canon in scored:
                        if not is_canon and p.is_file():
                            move_file_to_trash(p, trash_dir, music_root, tag="sync-conflict-corrupt")
                            consumed_lrc_stems.add(p.stem)
                            resolved += 1
                    continue

                if winner_is_canon:
                    for _sc, p, is_canon in scored[1:]:
                        if not is_canon and p.is_file():
                            move_file_to_trash(p, trash_dir, music_root, tag="sync-conflict")
                            consumed_lrc_stems.add(p.stem)
                            resolved += 1
                else:
                    had_canonical = canonical_path.is_file()
                    if had_canonical:
                        # backup_file_to_trash 会同时备份原主音频及其同名 .lrc 到回收站
                        backup_file_to_trash(canonical_path, trash_dir, tag="sync-conflict")
                    winner_lrc = sidecar_lrc_by_stem.get(winner_path.stem)
                    winner_has_embedded_lyrics = bool(best_score[5])
                    os.replace(str(winner_path), str(canonical_path))
                    canonical_lrc = canonical_path.with_suffix(".lrc")
                    if winner_lrc is not None and winner_lrc.is_file():
                        os.replace(str(winner_lrc), str(canonical_lrc))
                        consumed_lrc_stems.add(winner_path.stem)
                    elif winner_has_embedded_lyrics and canonical_lrc.is_file():
                        # 晋升音频已内嵌歌词且无配对边车时，清理旧残留 .lrc 以免遮盖新内嵌歌词（若原主文件存在则已在上方备份）
                        if had_canonical:
                            canonical_lrc.unlink(missing_ok=True)
                        else:
                            move_file_to_trash(canonical_lrc, trash_dir, music_root, tag="sync-conflict")
                    resolved += 1
                    for _sc, p, is_canon in scored[1:]:
                        if not is_canon and p != winner_path and p.is_file():
                            move_file_to_trash(p, trash_dir, music_root, tag="sync-conflict")
                            consumed_lrc_stems.add(p.stem)
                            resolved += 1
            except OSError as exc:
                logger.warning("Aborting sync-conflict resolution for %s (trash unavailable?): %s", canonical_path, exc)

        # 清理其余未晋升或孤立的 `*.sync-conflict-*.lrc` 边车冲突文件
        for stem_key, lrc_conflict in sidecar_lrc_by_stem.items():
            if stem_key in consumed_lrc_stems or not lrc_conflict.is_file():
                continue
            try:
                move_file_to_trash(lrc_conflict, trash_dir, music_root, tag="sync-conflict")
            except OSError as exc:
                logger.warning("Failed moving sidecar .lrc conflict %s to trash: %s", lrc_conflict, exc)

        try:
            refreshed = sorted(p.name for p in cur_dir.iterdir() if p.is_file() or p.is_symlink())
        except OSError:
            refreshed = [f for f in filenames if parse_sync_conflict_filename(f) is None]
        return refreshed, resolved

    def scan(self) -> dict[str, Any]:
        """增量扫描 music_dir：自动裁决 Syncthing 冲突副本、更新曲库索引并对齐共享删除墓碑。"""
        with self._scan_lock:
            started = time.monotonic()
            music_root = self.cfg.music_dir.resolve()
            if not music_root.is_dir():
                return {
                    "scanned": 0,
                    "added_or_updated": 0,
                    "skipped_unchanged": 0,
                    "removed": 0,
                    "conflicts_resolved": 0,
                    "tombstones_applied": 0,
                    "tombstones_cleared": 0,
                    "errors": 0,
                    "duration_ms": 0,
                }

            with self.db.read() as conn:
                existing = {
                    row["file_path"]: (int(row["mtime_ns"]), int(row["file_size"]), int(row["has_lrc"]))
                    if row["has_embedded_lyrics"] != EMBEDDED_LYRICS_UNKNOWN
                    else None  # migrated row: probe once more
                    for row in conn.execute(
                        "SELECT file_path, mtime_ns, file_size, has_lrc, has_embedded_lyrics FROM tracks"
                    ).fetchall()
                }

            seen_paths: set[str] = set()
            to_upsert: list[dict[str, Any]] = []
            skipped = 0
            errors = 0
            conflicts_resolved = 0
            assert self.cfg.trash_dir is not None
            trash_root = self.cfg.trash_dir.resolve()
            trash_in_music = trash_root != music_root and trash_root.is_relative_to(music_root)

            for dirpath, dirnames, filenames in os.walk(music_root):
                cur_dir = Path(dirpath)
                dirnames[:] = sorted(
                    d
                    for d in dirnames
                    if not _is_ignored_dirname(d)
                    and not (trash_in_music and (cur_dir / d).resolve().is_relative_to(trash_root))
                )
                clean_names, resolved_here = self._resolve_directory_sync_conflicts(cur_dir, sorted(filenames), music_root)
                conflicts_resolved += resolved_here

                for name in clean_names:
                    if _is_temp_or_hidden_filename(name):
                        continue
                    # 若回收站不可写导致冲突副本仍留在原地，跳过索引避免曲库出现重复歌曲
                    if parse_sync_conflict_filename(name) is not None:
                        continue
                    path = cur_dir / name
                    if path.suffix.lower() not in AUDIO_EXTENSIONS:
                        continue
                    resolved_path = path.resolve()
                    if trash_in_music and resolved_path.is_relative_to(trash_root):
                        continue
                    if not resolved_path.is_relative_to(music_root):
                        continue
                    rel = str(resolved_path.relative_to(music_root))
                    seen_paths.add(rel)
                    try:
                        st = path.stat()
                        lrc_exists = (
                            1
                            if (path.with_suffix(".lrc").is_file() and path.with_suffix(".lrc").stat().st_size > 0)
                            else 0
                        )
                        prev = existing.get(rel)
                        if prev and prev == (st.st_mtime_ns, st.st_size, lrc_exists):
                            skipped += 1
                            continue
                        info = probe_audio_file(path, music_root)
                        self._cache_cover(info["cover_hash"], info["cover_bytes"])
                        to_upsert.append(info)
                    except Exception:
                        errors += 1

            missing = [p for p in existing if p not in seen_paths and not (music_root / p).is_file()]
            now = int(time.time())
            if to_upsert or missing:
                with self.db.write() as conn:
                    for info in to_upsert:
                        self._upsert_track_row(conn, info, now)
                    for rel in missing:
                        if not (music_root / rel).is_file():
                            conn.execute("DELETE FROM tracks WHERE file_path = ?", (rel,))

            with self.db.read() as conn:
                live_tracks = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT id, title, title_norm, artist, album, album_artist, album_artist_norm, "
                        "isrc, apple_song_id, mtime_ns FROM tracks"
                    ).fetchall()
                ]
            tomb_res = reconcile_disk_tombstones(self.db, music_root, live_tracks)

            self._last_fingerprint = self.compute_tree_fingerprint()
            self._last_scan_monotonic = time.monotonic()

            summary = {
                "scanned": len(seen_paths),
                "added_or_updated": len(to_upsert),
                "skipped_unchanged": skipped,
                "removed": len(missing),
                "conflicts_resolved": conflicts_resolved,
                "tombstones_applied": int(tomb_res["applied"]),
                "tombstones_cleared": int(tomb_res["cleared"]) + int(tomb_res["healed"]),
                "errors": errors,
                "duration_ms": int((time.monotonic() - started) * 1000),
            }

            has_changes = bool(
                to_upsert
                or missing
                or conflicts_resolved
                or tomb_res["applied"]
                or tomb_res["cleared"]
                or tomb_res["healed"]
            )
            if has_changes and self.on_library_changed:
                try:
                    self.on_library_changed(summary)
                except Exception:
                    logger.debug("on_library_changed hook failed after scan", exc_info=True)

            return summary
