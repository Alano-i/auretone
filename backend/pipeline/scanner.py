"""Incremental filesystem scanner that non-destructively indexes existing /music libraries."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from backend.config import AuretoneConfig
from backend.db import EMBEDDED_LYRICS_UNKNOWN, Database
from backend.pipeline.audio import AUDIO_EXTENSIONS, prepare_cover_bytes, probe_audio_file


class LibraryScanner:
    def __init__(self, db: Database, cfg: AuretoneConfig) -> None:
        self.db = db
        self.cfg = cfg
        self._has_pinyin_col = False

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

    def scan(self) -> dict[str, Any]:
        """Incrementally scan music_dir, indexing new/changed files and pruning missing ones."""
        started = time.monotonic()
        music_root = self.cfg.music_dir.resolve()
        if not music_root.is_dir():
            return {"scanned": 0, "added_or_updated": 0, "skipped_unchanged": 0, "removed": 0, "errors": 0, "duration_ms": 0}

        with self.db.read() as conn:
            existing = {
                row["file_path"]: (int(row["mtime_ns"]), int(row["file_size"]), int(row["has_lrc"]))
                if row["has_embedded_lyrics"] != EMBEDDED_LYRICS_UNKNOWN
                else None  # migrated row: probe once more
                for row in conn.execute("SELECT file_path, mtime_ns, file_size, has_lrc, has_embedded_lyrics FROM tracks").fetchall()
            }

        seen_paths: set[str] = set()
        to_upsert: list[dict[str, Any]] = []
        skipped = 0
        errors = 0
        trash_root = self.cfg.trash_dir.resolve()
        trash_in_music = trash_root != music_root and trash_root.is_relative_to(music_root)

        for dirpath, dirnames, filenames in os.walk(music_root):
            cur_dir = Path(dirpath)
            if trash_in_music:
                dirnames[:] = sorted(
                    d for d in dirnames if not (cur_dir / d).resolve().is_relative_to(trash_root)
                )
            else:
                dirnames.sort()
            for name in sorted(filenames):
                if name.startswith(".") or name.endswith(".part"):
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
                    lrc_exists = 1 if (path.with_suffix(".lrc").is_file() and path.with_suffix(".lrc").stat().st_size > 0) else 0
                    prev = existing.get(rel)
                    if prev and prev == (st.st_mtime_ns, st.st_size, lrc_exists):
                        skipped += 1
                        continue
                    info = probe_audio_file(path, music_root)
                    self._cache_cover(info["cover_hash"], info["cover_bytes"])
                    to_upsert.append(info)
                except Exception:
                    errors += 1

        missing = [p for p in existing if p not in seen_paths]
        now = int(time.time())
        if to_upsert or missing:
            with self.db.write() as conn:
                for info in to_upsert:
                    self._upsert_track_row(conn, info, now)
                for rel in missing:
                    conn.execute("DELETE FROM tracks WHERE file_path = ?", (rel,))

        return {
            "scanned": len(seen_paths),
            "added_or_updated": len(to_upsert),
            "skipped_unchanged": skipped,
            "removed": len(missing),
            "errors": errors,
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
