"""Library health audit, Apple Music upgrade matching, smart duplicate cleanup, and light tag editor."""

from __future__ import annotations

import json
import os
import re
import shutil
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

from backend.apple.account_pool import AccountPool
from backend.apple.amp_client import AmpCatalogClient
from backend.config import AuretoneConfig
from backend.db import Database
from backend.pipeline.audio import normalize_lyrics_text, prepare_cover_bytes, probe_audio_file, write_tags_and_cover
from backend.pipeline.filters import (
    artist_matches,
    build_target_relpath,
    clean_one_line,
    normalize_artist_token,
    normalize_title,
)
from backend.pipeline.scanner import LibraryScanner
from backend.workers.queue import JobQueueWorker


class AuditError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def prune_empty_parents(start_dir: Path, stop_root: Path) -> None:
    """Remove empty directories walking upward from start_dir, stopping strictly below stop_root."""
    root = stop_root.resolve()
    cur = start_dir.resolve()
    while cur != root and str(cur).startswith(str(root) + os.sep):
        try:
            if any(cur.iterdir()):
                break
            cur.rmdir()
            cur = cur.parent
        except OSError:
            break


def move_file_to_trash(audio_path: Path, trash_dir: Path, music_root: Path, tag: str = "") -> Path | None:
    """Safely move an audio file (and sidecar .lrc if present) to /data/trash instead of hard-deleting."""
    if not audio_path.is_file():
        return None
    trash_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    prefix = f"{stamp}-{tag or uuid.uuid4().hex[:8]}"
    dst = trash_dir / f"{prefix}-{audio_path.name}"
    if dst.exists():
        dst = trash_dir / f"{prefix}-{uuid.uuid4().hex[:4]}-{audio_path.name}"
    parent = audio_path.parent
    shutil.move(str(audio_path), str(dst))
    lrc = audio_path.with_suffix(".lrc")
    if lrc.is_file():
        try:
            shutil.move(str(lrc), str(dst.with_suffix(".lrc")))
        except OSError:
            pass
    prune_empty_parents(parent, music_root)
    return dst


def _quality_rank(row: dict[str, Any]) -> tuple[int, int, int, int, int]:
    tier_map = {"HIRES": 3, "LOSSLESS": 2, "LOSSY": 1}
    tier_score = tier_map.get(str(row.get("quality_tier") or "").upper(), 0)
    apple_score = 1 if (row.get("source_storefront") or (row.get("genre") and row.get("isrc"))) else 0
    return (
        tier_score,
        int(row.get("bit_depth") or 0),
        int(row.get("sample_rate") or 0),
        apple_score,
        int(row.get("file_size") or 0),
    )


def _classify_source(row: dict[str, Any]) -> str:
    if row.get("source_storefront"):
        return "apple_native"
    has_genre = bool(str(row.get("genre") or "").strip())
    has_isrc = bool(str(row.get("isrc") or "").strip())
    tno = int(row.get("track_no") or 0)
    if has_genre and tno > 0:
        return "apple_like"
    if has_isrc:
        return "rerouted_suspected"
    return "legacy_other"


class LibraryAuditService:
    def __init__(
        self,
        db: Database,
        cfg: AuretoneConfig,
        pool: AccountPool,
        amp: AmpCatalogClient,
        scanner: LibraryScanner,
        queue: JobQueueWorker,
    ) -> None:
        self.db = db
        self.cfg = cfg
        self.pool = pool
        self.amp = amp
        self.scanner = scanner
        self.queue = queue

    def _load_all_tracks(self) -> list[dict[str, Any]]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT * FROM tracks ORDER BY album_artist ASC, album ASC, disc_no ASC, track_no ASC, title ASC"
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            try:
                d["artists"] = json.loads(d.get("artists_json") or "[]")
            except Exception:
                d["artists"] = [d.get("artist") or ""]
            d["source_kind"] = _classify_source(d)
            d["cover_url"] = f"/api/covers/{d['cover_hash']}" if d.get("cover_hash") else ""
            out.append(d)
        return out

    def _build_duplicate_groups(self, tracks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # Group primarily by non-empty ISRC, secondarily by (album_artist_norm, title_norm)
        by_key: dict[str, list[dict[str, Any]]] = {}
        isrc_assigned: set[str] = set()
        for t in tracks:
            isrc = clean_one_line(t.get("isrc"), 32).upper()
            if isrc:
                by_key.setdefault(f"isrc:{isrc}", []).append(t)
        for k, group in list(by_key.items()):
            if len(group) >= 2:
                for t in group:
                    isrc_assigned.add(t["id"])
            else:
                del by_key[k]

        for t in tracks:
            if t["id"] in isrc_assigned:
                continue
            aa = str(t.get("album_artist_norm") or "")
            tn = str(t.get("title_norm") or "")
            if aa and tn:
                by_key.setdefault(f"name:{aa}|{tn}", []).append(t)

        groups: list[dict[str, Any]] = []
        for key, items in by_key.items():
            if len(items) < 2:
                continue
            ranked = sorted(items, key=_quality_rank, reverse=True)
            entries = []
            for idx, tr in enumerate(ranked):
                entries.append(
                    {
                        "id": tr["id"],
                        "title": tr["title"],
                        "artist": tr["artist"],
                        "album": tr["album"],
                        "album_artist": tr["album_artist"],
                        "quality_tier": tr["quality_tier"],
                        "codec": tr["codec"],
                        "bit_depth": int(tr["bit_depth"] or 0),
                        "sample_rate": int(tr["sample_rate"] or 0),
                        "file_size": int(tr["file_size"] or 0),
                        "file_path": tr["file_path"],
                        "source_kind": tr["source_kind"],
                        "source_storefront": tr.get("source_storefront") or "",
                        "cover_url": tr.get("cover_url") or "",
                        "recommended_keep": idx == 0,
                        "recommended_trash": idx > 0,
                    }
                )
            groups.append(
                {
                    "group_key": key,
                    "title": ranked[0]["title"],
                    "artist": ranked[0]["album_artist"] or ranked[0]["artist"],
                    "count": len(entries),
                    "reclaimable_bytes": sum(e["file_size"] for e in entries[1:]),
                    "items": entries,
                }
            )
        groups.sort(key=lambda g: (g["reclaimable_bytes"], g["count"]), reverse=True)
        return groups

    def health_report(self, *, limit: int = 200, meta_filter: str = "") -> dict[str, Any]:
        tracks = self._load_all_tracks()
        music_root = self.cfg.music_dir.resolve()
        non_apple: list[dict[str, Any]] = []
        incomplete_items: list[dict[str, Any]] = []
        missing_cover = 0
        missing_lrc = 0
        missing_embedded_lyrics = 0
        missing_tags = 0
        emb_backfill_ids: list[str] = []
        path_mismatches: list[dict[str, Any]] = []
        source_counts = {"apple_native": 0, "apple_like": 0, "rerouted_suspected": 0, "legacy_other": 0}
        hires_count = 0
        lossless_count = 0

        for t in tracks:
            sk = t["source_kind"]
            source_counts[sk] = source_counts.get(sk, 0) + 1
            if t["quality_tier"] == "HIRES":
                hires_count += 1
            elif t["quality_tier"] == "LOSSLESS":
                lossless_count += 1
            if not t["has_cover"]:
                missing_cover += 1
            if not t["has_lrc"]:
                missing_lrc += 1

            has_emb_lyr = bool(t.get("has_embedded_lyrics"))
            if not has_emb_lyr and t["has_lyrics"] and t["has_lrc"]:
                # Legacy row created before has_embedded_lyrics column existed: probe once to confirm
                fpath = (music_root / t["file_path"]).resolve()
                if fpath.is_relative_to(music_root) and fpath.is_file():
                    try:
                        pr = probe_audio_file(fpath, music_root)
                        if pr.get("has_embedded_lyrics"):
                            has_emb_lyr = True
                            emb_backfill_ids.append(t["id"])
                    except Exception:
                        pass

            if not has_emb_lyr:
                missing_embedded_lyrics += 1

            missing_fields: list[str] = []
            if not t["has_cover"]:
                missing_fields.append("cover")
            if not has_emb_lyr:
                missing_fields.append("lyrics")
            tag_gaps: list[str] = []
            if not str(t.get("genre") or "").strip():
                tag_gaps.append("genre")
            if not str(t.get("release_date") or "").strip():
                tag_gaps.append("release_date")
            if int(t.get("track_no") or 0) <= 0:
                tag_gaps.append("track_no")
            if not str(t.get("isrc") or "").strip():
                tag_gaps.append("isrc")
            if tag_gaps:
                missing_tags += 1
                missing_fields.extend(tag_gaps)

            if missing_fields:
                incomplete_items.append(
                    {
                        "id": t["id"],
                        "title": t["title"],
                        "artist": t["artist"],
                        "album": t["album"],
                        "album_artist": t["album_artist"],
                        "isrc": t["isrc"],
                        "apple_song_id": t.get("apple_song_id") or "",
                        "genre": t["genre"],
                        "release_date": t["release_date"],
                        "track_no": int(t["track_no"] or 0),
                        "quality_tier": t["quality_tier"],
                        "codec": t["codec"],
                        "bit_depth": int(t["bit_depth"] or 0),
                        "sample_rate": int(t["sample_rate"] or 0),
                        "file_size": int(t["file_size"] or 0),
                        "file_path": t["file_path"],
                        "cover_url": t["cover_url"],
                        "has_cover": bool(t["has_cover"]),
                        "has_embedded_lyrics": has_emb_lyr,
                        "has_lrc": bool(t["has_lrc"]),
                        "sidecar_lrc_available": (not has_emb_lyr) and bool(t["has_lrc"]),
                        "missing_fields": missing_fields,
                    }
                )

            if sk in ("rerouted_suspected", "legacy_other"):
                non_apple.append(
                    {
                        "id": t["id"],
                        "title": t["title"],
                        "artist": t["artist"],
                        "album": t["album"],
                        "album_artist": t["album_artist"],
                        "isrc": t["isrc"],
                        "genre": t["genre"],
                        "quality_tier": t["quality_tier"],
                        "codec": t["codec"],
                        "bit_depth": int(t["bit_depth"] or 0),
                        "sample_rate": int(t["sample_rate"] or 0),
                        "file_size": int(t["file_size"] or 0),
                        "file_path": t["file_path"],
                        "source_kind": sk,
                        "cover_url": t["cover_url"],
                        "has_cover": bool(t["has_cover"]),
                        "has_lrc": bool(t["has_lrc"]),
                    }
                )

            ext = Path(t["file_path"]).suffix or ".flac"
            expected_path = build_target_relpath(
                artist=t["artist"],
                album_artist=t["album_artist"] or t["artist"],
                album=t["album"],
                title=t["title"],
                ext=ext,
            )
            cur_parts = Path(t["file_path"]).parts
            exp_parts = expected_path.parts
            # If our minimal GB2312 table falls back to '#' for a rare CJK char (e.g. 喆) while disk already has A-Z, respect disk initial.
            if (
                len(cur_parts) == 4
                and len(exp_parts) == 4
                and exp_parts[0] == "#"
                and len(cur_parts[0]) == 1
                and cur_parts[0].isalpha()
            ):
                expected_path = Path(cur_parts[0]) / exp_parts[1] / exp_parts[2] / exp_parts[3]
            expected = str(expected_path)
            # Ignore trivial whitespace-before-paren or long-filename truncation noise
            norm_cur = re.sub(r"\s+", " ", t["file_path"]).replace(" )", ")").strip()
            norm_exp = re.sub(r"\s+", " ", expected).replace(" )", ")").strip()
            same_short = (
                len(cur_parts) == 4
                and len(exp_parts) == 4
                and cur_parts[0] == exp_parts[0]
                and (cur_parts[1][:60] == exp_parts[1][:60])
                and (cur_parts[2][:60] == exp_parts[2][:60])
                and (cur_parts[3][:60] == exp_parts[3][:60])
                and (len(cur_parts[1]) > 75 or len(cur_parts[2]) > 75 or len(cur_parts[3]) > 100)
            )
            if norm_exp != norm_cur and not same_short:
                path_mismatches.append(
                    {
                        "id": t["id"],
                        "title": t["title"],
                        "artist": t["artist"],
                        "album": t["album"],
                        "album_artist": t["album_artist"],
                        "current_path": t["file_path"],
                        "expected_path": expected,
                    }
                )

        if emb_backfill_ids:
            with self.db.write() as conn:
                for bid in emb_backfill_ids:
                    conn.execute("UPDATE tracks SET has_embedded_lyrics = 1 WHERE id = ?", (bid,))

        # Prioritize rerouted_suspected first so user sees easy Hi-Res upgrade wins at the top
        non_apple.sort(key=lambda x: (0 if x["source_kind"] == "rerouted_suspected" else 1, x["album_artist"], x["album"], x["title"]))
        incomplete_items.sort(
            key=lambda x: (
                0 if "cover" in x["missing_fields"] else 1,
                0 if "lyrics" in x["missing_fields"] else 1,
                -len(x["missing_fields"]),
                x["album_artist"],
                x["album"],
                x["track_no"],
                x["title"],
            )
        )
        dup_groups = self._build_duplicate_groups(tracks)

        mflt = (meta_filter or "").strip().lower()
        if mflt == "cover":
            filtered_incomplete = [it for it in incomplete_items if "cover" in it["missing_fields"]]
        elif mflt == "lyrics":
            filtered_incomplete = [it for it in incomplete_items if "lyrics" in it["missing_fields"]]
        elif mflt == "tags":
            filtered_incomplete = [it for it in incomplete_items if any(k not in ("cover", "lyrics") for k in it["missing_fields"])]
        else:
            filtered_incomplete = incomplete_items

        return {
            "summary": {
                "total_tracks": len(tracks),
                "hires_count": hires_count,
                "lossless_count": lossless_count,
                "source_counts": source_counts,
                "upgrade_candidates_count": len(non_apple),
                "duplicate_groups_count": len(dup_groups),
                "duplicate_extra_tracks": sum(g["count"] - 1 for g in dup_groups),
                "duplicate_reclaimable_bytes": sum(g["reclaimable_bytes"] for g in dup_groups),
                "path_mismatch_count": len(path_mismatches),
                "missing_metadata_count": len(incomplete_items),
                "missing_cover_count": missing_cover,
                "missing_lyrics_count": missing_embedded_lyrics,
                "missing_tags_count": missing_tags,
                "missing_lrc_count": missing_lrc,
            },
            "non_apple_items": non_apple[:limit],
            "duplicate_groups": dup_groups[:100],
            "path_mismatches": path_mismatches[:limit],
            "incomplete_items": filtered_incomplete[:limit],
        }

    # ---- Module ①: Match against Apple Music & enqueue in-place upgrade ---

    def match_apple_upgrades(self, track_ids: list[str], *, storefront: str = "") -> list[dict[str, Any]]:
        clean_ids = [str(tid).strip() for tid in track_ids if str(tid).strip()][:30]
        if not clean_ids:
            return []
        sf = (storefront or self.pool.default_storefront()).upper()
        lang = str(self.queue.current_settings().get("metadata_lang") or self.cfg.default_metadata_lang)

        with self.db.read() as conn:
            placeholders = ",".join("?" for _ in clean_ids)
            rows = [dict(r) for r in conn.execute(f"SELECT * FROM tracks WHERE id IN ({placeholders})", clean_ids).fetchall()]

        def _match_one(row: dict[str, Any]) -> dict[str, Any]:
            isrc = clean_one_line(row.get("isrc"), 32).upper()
            title = str(row.get("title") or "")
            artist = str(row.get("album_artist") or row.get("artist") or "")
            best: dict[str, Any] | None = None
            match_by = ""
            try:
                if isrc:
                    cands = self.amp.lookup_songs_by_isrc(isrc, sf, lang)
                    if cands:
                        cands.sort(key=lambda c: 0 if "hi-res-lossless" in (c.get("audio_traits") or []) else 1)
                        best = cands[0]
                        match_by = "isrc"
                if best is None and title:
                    cands = self.amp.search_songs(f"{title} {artist}".strip(), sf, lang, limit=8)
                    tnorm = normalize_title(title)
                    for c in cands:
                        if normalize_title(c.get("title")) == tnorm and artist_matches(artist, str(c.get("artist") or "")):
                            best = c
                            match_by = "search_exact"
                            break
                    if best is None:
                        for c in cands:
                            if tnorm in normalize_title(c.get("title")) and artist_matches(artist, str(c.get("artist") or "")):
                                best = c
                                match_by = "search_fuzzy"
                                break
            except Exception:
                best = None

            traits = (best or {}).get("audio_traits") or []
            apple_hires = any(str(t).lower() in ("hi-res-lossless", "hi_res_lossless") for t in traits)
            return {
                "track_id": row["id"],
                "title": title,
                "artist": artist,
                "current_tier": row.get("quality_tier"),
                "current_bit_depth": int(row.get("bit_depth") or 0),
                "matched": best is not None,
                "match_by": match_by,
                "apple_hires": apple_hires,
                "candidate": best,
            }

        with ThreadPoolExecutor(max_workers=min(6, len(rows))) as pool:
            return list(pool.map(_match_one, rows))

    def enqueue_upgrades(self, items: list[dict[str, Any]], *, user_id: str = "") -> dict[str, Any]:
        """Enqueue replacement download jobs that swap out old tracks into /data/trash upon success."""
        prepared: list[dict[str, Any]] = []
        for raw in items:
            if not isinstance(raw, dict):
                continue
            cand = raw.get("candidate") if isinstance(raw.get("candidate"), dict) else raw
            rep_id = str(raw.get("replace_track_id") or raw.get("track_id") or "").strip()
            if not rep_id or not cand.get("title"):
                continue
            payload = dict(cand)
            payload["replace_track_id"] = rep_id
            prepared.append(payload)
        return self.queue.enqueue_batch(prepared, user_id=user_id, priority=80)

    # ---- Module ②: Safe duplicate cleanup to /data/trash ------------------

    def trash_tracks(self, track_ids: list[str]) -> dict[str, Any]:
        clean_ids = list(dict.fromkeys(str(tid).strip() for tid in track_ids if str(tid).strip()))
        if not clean_ids:
            raise AuditError("empty_selection", "请选择需要移入回收站的曲目")
        music_root = self.cfg.music_dir.resolve()
        trashed = 0
        freed_bytes = 0
        trash_paths: list[str] = []

        with self.db.read() as conn:
            placeholders = ",".join("?" for _ in clean_ids)
            rows = [dict(r) for r in conn.execute(f"SELECT id, file_path, file_size FROM tracks WHERE id IN ({placeholders})", clean_ids).fetchall()]

        removed_ids: list[str] = []
        for r in rows:
            fpath = (music_root / r["file_path"]).resolve()
            if not fpath.is_relative_to(music_root):
                continue
            if fpath.is_file():
                sz = fpath.stat().st_size
                moved = move_file_to_trash(fpath, self.cfg.trash_dir, music_root, tag=r["id"][-6:])
                if moved:
                    freed_bytes += sz
                    trash_paths.append(moved.name)
            removed_ids.append(r["id"])
            trashed += 1

        if removed_ids:
            with self.db.write() as conn:
                for rid in removed_ids:
                    conn.execute("DELETE FROM tracks WHERE id = ?", (rid,))

        return {"trashed": trashed, "freed_bytes": freed_bytes, "trash_files": trash_paths}

    # ---- Module ③: Light metadata editor + optional path normalization ----

    def edit_track(
        self,
        track_id: str,
        *,
        title: str | None = None,
        artist: str | None = None,
        album: str | None = None,
        album_artist: str | None = None,
        genre: str | None = None,
        release_date: str | None = None,
        track_no: int | None = None,
        disc_no: int | None = None,
        normalize_path: bool = False,
    ) -> dict[str, Any]:
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM tracks WHERE id = ?", (track_id,)).fetchone()
        if not row:
            raise AuditError("not_found", "曲目不存在", 404)

        music_root = self.cfg.music_dir.resolve()
        cur_path = (music_root / row["file_path"]).resolve()
        if not cur_path.is_relative_to(music_root) or not cur_path.is_file():
            raise AuditError("file_missing", "磁盘上找不到对应的音频文件", 404)

        probed = probe_audio_file(cur_path, music_root)
        new_title = clean_one_line(title, 300) if title is not None and title.strip() else row["title"]
        new_artist_raw = clean_one_line(artist, 200) if artist is not None and artist.strip() else row["artist"]
        new_artists = [clean_one_line(p, 200) for p in re.split(r"\s*;\s*", new_artist_raw) if clean_one_line(p, 200)] or [new_artist_raw]
        new_album = clean_one_line(album, 300) if album is not None else row["album"]
        new_album_artist = clean_one_line(album_artist, 200) if album_artist is not None and album_artist.strip() else (row["album_artist"] or new_artists[0])
        new_genre = clean_one_line(genre, 80) if genre is not None else row["genre"]
        new_date = clean_one_line(release_date, 20) if release_date is not None else row["release_date"]
        new_tno = int(track_no) if track_no is not None else int(row["track_no"] or 0)
        new_dno = int(disc_no) if disc_no is not None else int(row["disc_no"] or 1)

        meta = {
            "title": new_title,
            "artist": "; ".join(new_artists),
            "artists": new_artists,
            "album": new_album,
            "album_artist": new_album_artist,
            "genre": new_genre,
            "release_date": new_date,
            "track_no": new_tno,
            "disc_no": new_dno,
            "isrc": row["isrc"],
            "apple_song_id": row["apple_song_id"],
            "source_storefront": row["source_storefront"],
        }
        # Write tags directly into source FLAC/M4A while preserving existing cover & lyrics
        write_tags_and_cover(
            cur_path,
            meta=meta,
            cover_bytes=probed.get("cover_bytes") or None,
            lyrics_lrc=probed.get("embedded_lyrics") or "",
        )

        final_path = cur_path
        moved = False
        if normalize_path:
            rel_target = build_target_relpath(
                artist="; ".join(new_artists),
                album_artist=new_album_artist,
                album=new_album,
                title=new_title,
                ext=cur_path.suffix,
            )
            dst_path = (music_root / rel_target).resolve()
            if dst_path != cur_path:
                if dst_path.exists():
                    raise AuditError(
                        "path_conflict",
                        f"目标路径已存在其他文件：{rel_target}（请先在「同曲去重」中处理重复曲目）",
                        409,
                    )
                dst_path.parent.mkdir(parents=True, exist_ok=True)
                old_parent = cur_path.parent
                old_lrc = cur_path.with_suffix(".lrc")
                shutil.move(str(cur_path), str(dst_path))
                if old_lrc.is_file():
                    shutil.move(str(old_lrc), str(dst_path.with_suffix(".lrc")))
                prune_empty_parents(old_parent, music_root)
                final_path = dst_path
                moved = True

        indexed = self.scanner.index_single_file(final_path)
        if moved and indexed["id"] != track_id:
            self.db.replace_track_preserve_userdata(track_id, indexed["id"])
        return {"track": indexed, "moved": moved}

    def batch_normalize_paths(self, track_ids: list[str]) -> dict[str, Any]:
        """Batch-normalize disk paths, gracefully skipping conflicting targets without aborting the batch."""
        clean_ids = list(dict.fromkeys(str(tid).strip() for tid in track_ids if str(tid).strip()))[:300]
        if not clean_ids:
            raise AuditError("empty_selection", "请选择需要归正路径的曲目")
        moved = 0
        unchanged = 0
        conflicts: list[dict[str, str]] = []
        errors: list[dict[str, str]] = []
        for tid in clean_ids:
            try:
                res = self.edit_track(tid, normalize_path=True)
                if res.get("moved"):
                    moved += 1
                else:
                    unchanged += 1
            except AuditError as exc:
                if exc.code == "path_conflict":
                    conflicts.append({"track_id": tid, "reason": exc.message})
                else:
                    errors.append({"track_id": tid, "reason": exc.message})
            except Exception as exc:  # noqa: BLE001
                errors.append({"track_id": tid, "reason": clean_one_line(exc, 200)})
        return {
            "moved": moved,
            "unchanged": unchanged,
            "conflicts": conflicts,
            "errors": errors,
        }

    # ---- Module ④: In-place metadata, cover & embedded lyrics enrichment --

    def _lookup_catalog_for_track(self, row: dict[str, Any], sf: str, lang: str) -> dict[str, Any] | None:
        song_id = clean_one_line(row.get("apple_song_id"), 32)
        isrc = clean_one_line(row.get("isrc"), 32).upper()
        title = str(row.get("title") or "")
        artist = str(row.get("album_artist") or row.get("artist") or "")
        try:
            if song_id:
                found = self.amp.lookup_song(song_id, sf, lang)
                if found:
                    return found
            if isrc:
                cands = self.amp.lookup_songs_by_isrc(isrc, sf, lang)
                if cands:
                    cands.sort(
                        key=lambda c: (
                            0 if c.get("has_lyrics") else 1,
                            0 if "hi-res-lossless" in (c.get("audio_traits") or []) else 1,
                        )
                    )
                    return cands[0]
            if title:
                cands = self.amp.search_songs(f"{title} {artist}".strip(), sf, lang, limit=8)
                tnorm = normalize_title(title)
                for c in cands:
                    if normalize_title(c.get("title")) == tnorm and artist_matches(artist, str(c.get("artist") or "")):
                        return c
                for c in cands:
                    if tnorm in normalize_title(c.get("title")) and artist_matches(artist, str(c.get("artist") or "")):
                        return c
        except Exception:
            return None
        return None

    def enrich_tracks_metadata(self, track_ids: list[str], *, storefront: str = "") -> dict[str, Any]:
        """Fill missing covers, tags, and absorb sidecar .lrc into embedded tags in-place without re-downloading audio."""
        clean_ids = list(dict.fromkeys(str(tid).strip() for tid in track_ids if str(tid).strip()))[:50]
        if not clean_ids:
            raise AuditError("empty_selection", "请选择需要补齐元数据的曲目")

        sf = (storefront or self.pool.default_storefront()).upper()
        lang = str(self.queue.current_settings().get("metadata_lang") or self.cfg.default_metadata_lang)
        music_root = self.cfg.music_dir.resolve()

        with self.db.read() as conn:
            placeholders = ",".join("?" for _ in clean_ids)
            rows = [dict(r) for r in conn.execute(f"SELECT * FROM tracks WHERE id IN ({placeholders})", clean_ids).fetchall()]
        if not rows:
            return {
                "updated": 0,
                "covers_filled": 0,
                "lyrics_embedded_from_lrc": 0,
                "tags_filled": 0,
                "apple_no_lyrics_ids": [],
                "lyrics_upgrade_candidates": [],
                "unmatched_ids": [],
            }

        def _maybe_lookup(row: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
            needs_net = (
                not row.get("has_cover")
                or not str(row.get("genre") or "").strip()
                or not str(row.get("release_date") or "").strip()
                or int(row.get("track_no") or 0) <= 0
                or not str(row.get("isrc") or "").strip()
                or (not row.get("has_embedded_lyrics") and not row.get("has_lrc"))
            )
            if not needs_net:
                return row["id"], None
            return row["id"], self._lookup_catalog_for_track(row, sf, lang)

        with ThreadPoolExecutor(max_workers=min(6, len(rows))) as pool:
            cand_map = dict(pool.map(_maybe_lookup, rows))

        updated = 0
        covers_filled = 0
        lyrics_embedded = 0
        tags_filled = 0
        apple_no_lyrics_ids: list[str] = []
        lyrics_upgrade_candidates: list[dict[str, Any]] = []
        unmatched_ids: list[str] = []

        for row in rows:
            tid = row["id"]
            cur_path = (music_root / row["file_path"]).resolve()
            if not cur_path.is_relative_to(music_root) or not cur_path.is_file():
                continue

            probed = probe_audio_file(cur_path, music_root)
            cand = cand_map.get(tid)
            changed = False

            # 1) Absorb sidecar .lrc into embedded lyrics if embedded lyrics are missing
            final_lyrics = str(probed.get("embedded_lyrics") or "")
            if not final_lyrics.strip():
                sidecar = cur_path.with_suffix(".lrc")
                if sidecar.is_file() and sidecar.stat().st_size > 0:
                    absorbed = normalize_lyrics_text(sidecar.read_text(encoding="utf-8", errors="replace"))
                    if absorbed:
                        final_lyrics = absorbed
                        lyrics_embedded += 1
                        changed = True

            # 2) Fill missing cover art from Apple CDN
            final_cover: bytes | None = probed.get("cover_bytes") or None
            final_mime = "image/jpeg"
            if not final_cover and cand and cand.get("cover_url"):
                raw_cov = self.amp.fetch_cover(str(cand["cover_url"]))
                if raw_cov:
                    try:
                        prep_bytes, prep_mime = prepare_cover_bytes(raw_cov)
                        if prep_bytes:
                            final_cover = prep_bytes
                            final_mime = prep_mime
                            covers_filled += 1
                            changed = True
                    except Exception:
                        pass

            # 3) Fill missing tag fields without clobbering existing non-empty values
            try:
                existing_artists = json.loads(row.get("artists_json") or "[]")
                if not isinstance(existing_artists, list) or not existing_artists:
                    existing_artists = [row["artist"]]
            except Exception:
                existing_artists = [row["artist"]]

            meta: dict[str, Any] = {
                "title": row["title"],
                "artist": row["artist"],
                "artists": existing_artists,
                "album": row["album"],
                "album_artist": row["album_artist"] or existing_artists[0],
                "genre": row["genre"],
                "release_date": row["release_date"],
                "track_no": int(row["track_no"] or 0),
                "disc_no": int(row["disc_no"] or 1),
                "isrc": row["isrc"],
                "apple_song_id": row.get("apple_song_id") or "",
                "source_storefront": row.get("source_storefront") or "",
            }
            tag_changed = False
            if cand:
                for k in ("genre", "release_date", "isrc", "apple_song_id"):
                    if not clean_one_line(meta.get(k), 120) and cand.get(k):
                        meta[k] = cand[k]
                        tag_changed = True
                if (not meta["album"] or meta["album"] == "Singles") and cand.get("album"):
                    meta["album"] = cand["album"]
                    tag_changed = True
                if int(meta["track_no"] or 0) <= 0 and int(cand.get("track_no") or 0) > 0:
                    meta["track_no"] = int(cand["track_no"])
                    tag_changed = True
                if int(meta["disc_no"] or 0) <= 0 and int(cand.get("disc_no") or 0) > 0:
                    meta["disc_no"] = int(cand["disc_no"])
                    tag_changed = True
            if tag_changed:
                tags_filled += 1
                changed = True

            if changed:
                write_tags_and_cover(
                    cur_path,
                    meta=meta,
                    cover_bytes=final_cover,
                    cover_mime=final_mime,
                    lyrics_lrc=final_lyrics,
                )
                self.scanner.index_single_file(cur_path)
                updated += 1
            elif probed.get("has_embedded_lyrics") and not row.get("has_embedded_lyrics"):
                self.scanner.index_single_file(cur_path)

            # 4) Diagnose remaining missing embedded lyrics
            if not final_lyrics.strip():
                if cand is None:
                    unmatched_ids.append(tid)
                elif cand.get("has_lyrics"):
                    lyrics_upgrade_candidates.append(
                        {
                            "track_id": tid,
                            "title": row["title"],
                            "artist": row["artist"],
                            "candidate": cand,
                        }
                    )
                else:
                    apple_no_lyrics_ids.append(tid)

        return {
            "updated": updated,
            "covers_filled": covers_filled,
            "lyrics_embedded_from_lrc": lyrics_embedded,
            "tags_filled": tags_filled,
            "apple_no_lyrics_ids": apple_no_lyrics_ids,
            "lyrics_upgrade_candidates": lyrics_upgrade_candidates,
            "unmatched_ids": unmatched_ids,
        }
