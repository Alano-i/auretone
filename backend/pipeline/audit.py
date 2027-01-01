"""Library health audit, Apple Music upgrade matching, smart duplicate cleanup, and light tag editor."""

from __future__ import annotations

import json
import logging
import re
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

from backend.apple.account_pool import AccountPool
from backend.apple.amp_client import AmpCatalogClient
from backend.apple.storefronts import normalize_storefront
from backend.config import AuretoneConfig
from backend.db import EMBEDDED_LYRICS_UNKNOWN, Database
from backend.pipeline.audio import (
    atomic_write_tags_and_cover,
    choose_track_path,
    maybe_simplify_lyrics,
    normalize_lyrics_text,
    prepare_cover_bytes,
    probe_audio_file,
    simplify_chinese_lyrics,
)
from backend.pipeline.filters import (
    artist_matches,
    build_target_relpath,
    clean_one_line,
    is_non_studio,
    is_remix,
    normalize_artist_token,
    normalize_title,
    strip_title_credits,
)
from backend.pipeline.lyrics import resolve_music_file
from backend.pipeline.matcher import duration_matches
from backend.pipeline.region_upgrade import (
    MAX_SPEC_PROBE_CANDIDATES,
    UPGRADE_DURATION_TOLERANCE_MS,
    AudioSpec,
    duration_diff_ms,
    fetch_song_audio_spec,
    format_audio_spec,
    is_same_song,
    is_strictly_higher,
    spec_from_track,
)
from backend.pipeline.scanner import LibraryScanner
from backend.pipeline.trash import move_file_to_trash, prune_empty_parents
from backend.workers.queue import JobQueueWorker


logger = logging.getLogger(__name__)

TAGGABLE_EXTENSIONS = (".flac", ".m4a", ".mp4")
SIMPLIFY_MAX_SCAN = 200  # files read per request, so a large library that needs no change cannot time out
MATCH_DURATION_TOLERANCE_MS = 10_000
ENRICH_BATCH = 50
LYRICS_PROBE_BUDGET_SECS = 10.0


class AuditError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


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


def _missing_fields(row: dict[str, Any]) -> list[str]:
    """Which of cover, embedded lyrics and core tags a track lacks. A sidecar .lrc does not count as embedded."""
    missing = [] if row["has_cover"] else ["cover"]
    if not row["has_embedded_lyrics"]:
        missing.append("lyrics")
    missing += [k for k in ("genre", "release_date") if not str(row[k] or "").strip()]
    if int(row["track_no"] or 0) <= 0:
        missing.append("track_no")
    if not str(row["isrc"] or "").strip():
        missing.append("isrc")
    return missing


def _matches_meta_filter(missing: list[str], meta_filter: str) -> bool:
    if meta_filter in ("cover", "lyrics"):
        return meta_filter in missing
    if meta_filter == "tags":
        return any(k not in ("cover", "lyrics") for k in missing)
    return True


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
        self._simplify_lock = threading.Lock()
        self._simplify_stop = threading.Event()
        self._simplify_thread: threading.Thread | None = None
        self._simplify_state_lock = threading.Lock()
        self._simplify_state: dict[str, Any] = {
            "running": False, "total": 0, "scanned": 0, "converted": 0, "failed": 0, "error": "", "started_at": 0, "finished_at": 0
        }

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

        clusters: list[tuple[str, list[dict[str, Any]]]] = []
        for key, items in by_key.items():
            ranked = sorted(items, key=_quality_rank, reverse=True)
            if key.startswith("isrc:"):
                clusters.append((key, ranked))
                continue
            # Same title but another length is a different recording (a song and its reprise), not a spare copy.
            same_length: list[list[dict[str, Any]]] = []
            for t in ranked:
                home = next(
                    (c for c in same_length if all(duration_matches(o["duration_ms"], t["duration_ms"]) for o in c)), None
                )
                if home is None:
                    same_length.append([t])
                else:
                    home.append(t)
            clusters.extend((key if n == 0 else f"{key}|{n + 1}", c) for n, c in enumerate(same_length))

        groups: list[dict[str, Any]] = []
        for key, ranked in clusters:
            if len(ranked) < 2:
                continue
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

    def _resolve_unknown_lyrics(self, tracks: list[dict[str, Any]]) -> None:
        """Probe rows migrated from before `has_embedded_lyrics` existed, and store the answer for good.

        A large library is worked through over several reports: rows beyond the time budget count as complete until then,
        because earlier versions always embedded the lyrics they also wrote to a sidecar.
        """
        unknown = [t for t in tracks if t["has_embedded_lyrics"] == EMBEDDED_LYRICS_UNKNOWN]
        if not unknown:
            return
        deadline = time.monotonic() + LYRICS_PROBE_BUDGET_SECS

        def _probe(track: dict[str, Any]) -> bool | None:
            path = resolve_music_file(self.cfg.music_dir, track["file_path"])
            if not path or time.monotonic() > deadline:
                return None
            try:
                return probe_audio_file(path, self.cfg.music_dir)["has_embedded_lyrics"]
            except Exception:  # unreadable file
                return False

        with ThreadPoolExecutor(max_workers=8) as pool:
            answers = list(pool.map(_probe, unknown))
        known = [(int(found), t["id"]) for t, found in zip(unknown, answers) if found is not None]
        for t, found in zip(unknown, answers):
            t["has_embedded_lyrics"] = 1 if found is None else int(found)
        with self.db.write() as conn:
            conn.executemany("UPDATE tracks SET has_embedded_lyrics = ? WHERE id = ?", known)

    def health_report(
        self, *, limit: int = 200, meta_filter: str = "", meta_offset: int = 0, meta_limit: int | None = None
    ) -> dict[str, Any]:
        """Summary and first items of every audit tab; the `meta_*` arguments page through `incomplete_items`."""
        tracks = self._load_all_tracks()
        self._resolve_unknown_lyrics(tracks)
        non_apple: list[dict[str, Any]] = []
        incomplete_items: list[dict[str, Any]] = []
        missing_lrc = 0
        path_mismatches: list[dict[str, Any]] = []
        taken_names = {str(Path(t["file_path"]).with_suffix("")) for t in tracks}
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
            if not t["has_lrc"]:
                missing_lrc += 1

            missing_fields = _missing_fields(t)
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
                        "has_embedded_lyrics": bool(t["has_embedded_lyrics"]),
                        "has_lrc": bool(t["has_lrc"]),
                        "sidecar_lrc_available": "lyrics" in missing_fields and bool(t["has_lrc"]),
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
            # "Title (2).flac" is the right name while another song of the same title has "Title.flac"
            numbered = (
                re.sub(r" \(\d+\)(?=\.[^.]+$)", "", t["file_path"]) == expected
                and str(expected_path.with_suffix("")) in taken_names
            )
            if norm_exp != norm_cur and not same_short and not numbered:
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
                x["id"],
            )
        )
        dup_groups = self._build_duplicate_groups(tracks)

        missing_counts = {
            f: sum(_matches_meta_filter(it["missing_fields"], f) for it in incomplete_items) for f in ("cover", "lyrics", "tags")
        }
        filtered_incomplete = [
            it for it in incomplete_items if _matches_meta_filter(it["missing_fields"], meta_filter.strip().lower())
        ]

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
                "missing_cover_count": missing_counts["cover"],
                "missing_lyrics_count": missing_counts["lyrics"],
                "missing_tags_count": missing_counts["tags"],
                "missing_lrc_count": missing_lrc,
            },
            "non_apple_items": non_apple[:limit],
            "duplicate_groups": dup_groups[:100],
            "path_mismatches": path_mismatches[:limit],
            "incomplete_items": filtered_incomplete[meta_offset : meta_offset + (meta_limit or limit)],
            "incomplete_total": len(filtered_incomplete),
            "incomplete_offset": meta_offset,
        }

    # ---- Module ①: Match against Apple Music & enqueue in-place upgrade ---

    def match_apple_upgrades(self, track_ids: list[str], *, storefront: str = "") -> list[dict[str, Any]]:
        clean_ids = [str(tid).strip() for tid in track_ids if str(tid).strip()][:30]
        if not clean_ids:
            return []
        sf = (storefront or self.pool.primary_storefront() or self.pool.default_storefront()).upper()
        lang = str(self.queue.current_settings().get("metadata_lang") or self.cfg.default_metadata_lang)

        with self.db.read() as conn:
            placeholders = ",".join("?" for _ in clean_ids)
            rows = [dict(r) for r in conn.execute(f"SELECT * FROM tracks WHERE id IN ({placeholders})", clean_ids).fetchall()]

        def _spec_rank(spec: AudioSpec) -> tuple[int, int, int, int]:
            return (1 if spec.is_lossless else 0, spec.effective_bit_depth, 1 if spec.hi_res_lossless else 0, spec.sample_rate)

        def _match_one(row: dict[str, Any]) -> dict[str, Any]:
            isrc = clean_one_line(row.get("isrc"), 32).upper()
            title = str(row.get("title") or "")
            artist = str(row.get("album_artist") or row.get("artist") or "")
            local_duration_ms = int(row.get("duration_ms") or 0)
            current_spec = spec_from_track(row)
            best: dict[str, Any] | None = None
            target_spec: AudioSpec | None = None
            match_by = ""
            try:
                if isrc:
                    cands = [
                        c for c in self.amp.lookup_songs_by_isrc(isrc, sf, lang) if is_same_song(c, title, local_duration_ms)
                    ]
                    if cands:
                        def _cand_pre_sort(c: dict[str, Any]) -> tuple[int, int, int]:
                            traits = {str(t).strip().lower() for t in (c.get("audio_traits") or []) if t}
                            is_hr = 0 if ("hi-res-lossless" in traits or "hi_res_lossless" in traits) else 1
                            is_ll = 0 if "lossless" in traits else 1
                            d = duration_diff_ms(c.get("duration_ms"), local_duration_ms)
                            return (is_hr, is_ll, abs(d) if d is not None else 10**9)

                        matched_dur: list[dict[str, Any]] = []
                        other_cands: list[dict[str, Any]] = []
                        for c in cands:
                            d = duration_diff_ms(c.get("duration_ms"), local_duration_ms)
                            if d is not None and abs(d) <= UPGRADE_DURATION_TOLERANCE_MS:
                                matched_dur.append(c)
                            else:
                                other_cands.append(c)

                        matched_dur.sort(key=_cand_pre_sort)
                        other_cands.sort(key=_cand_pre_sort)

                        best_matched: dict[str, Any] | None = None
                        best_matched_spec: AudioSpec | None = None
                        best_matched_abs_diff = 10**9
                        for cand in matched_dur[:MAX_SPEC_PROBE_CANDIDATES]:
                            cand_spec = fetch_song_audio_spec(self.amp, cand, sf, lang, fallback_on_error=True)
                            d = duration_diff_ms(cand.get("duration_ms"), local_duration_ms)
                            abs_diff = abs(d) if d is not None else 10**9
                            if best_matched_spec is None or (
                                _spec_rank(cand_spec),
                                -abs_diff,
                            ) > (_spec_rank(best_matched_spec), -best_matched_abs_diff):
                                best_matched = cand
                                best_matched_spec = cand_spec
                                best_matched_abs_diff = abs_diff

                        if best_matched is not None and best_matched_spec is not None and is_strictly_higher(best_matched_spec, current_spec):
                            best = best_matched
                            target_spec = best_matched_spec
                        else:
                            best_other: dict[str, Any] | None = None
                            best_other_spec: AudioSpec | None = None
                            best_other_abs_diff = 10**9
                            for cand in other_cands[:MAX_SPEC_PROBE_CANDIDATES]:
                                cand_spec = fetch_song_audio_spec(self.amp, cand, sf, lang, fallback_on_error=True)
                                d = duration_diff_ms(cand.get("duration_ms"), local_duration_ms)
                                abs_diff = abs(d) if d is not None else 10**9
                                if best_other_spec is None or (
                                    _spec_rank(cand_spec),
                                    -abs_diff,
                                ) > (_spec_rank(best_other_spec), -best_other_abs_diff):
                                    best_other = cand
                                    best_other_spec = cand_spec
                                    best_other_abs_diff = abs_diff

                            if best_other is not None and best_other_spec is not None and (
                                best_matched_spec is None or _spec_rank(best_other_spec) > _spec_rank(best_matched_spec)
                            ):
                                best = best_other
                                target_spec = best_other_spec
                            else:
                                best = best_matched
                                target_spec = best_matched_spec
                        match_by = "isrc"
                if best is None and title:
                    cands = self.amp.search_songs(f"{title} {artist}".strip(), sf, lang, limit=8)
                    tnorm = normalize_title(title)
                    here = local_duration_ms

                    def _same_upgrade_song(cand: dict[str, Any], *, exact_title: bool) -> bool:
                        cand_title = str(cand.get("title") or "")
                        there = int(cand.get("duration_ms") or 0)
                        title_ok = (
                            normalize_title(cand_title) == tnorm
                            if exact_title
                            else strip_title_credits(cand_title) == strip_title_credits(tnorm)
                        )
                        return (
                            title_ok
                            and artist_matches(artist, str(cand.get("artist") or ""))
                            and (here <= 0 or there <= 0 or abs(here - there) <= MATCH_DURATION_TOLERANCE_MS)
                            and is_non_studio(cand_title) == is_non_studio(tnorm)
                            and is_remix(cand_title) == is_remix(tnorm)
                        )

                    for c in cands:
                        if _same_upgrade_song(c, exact_title=True):
                            best = c
                            match_by = "search_exact"
                            break
                    if best is None:
                        for c in cands:
                            if _same_upgrade_song(c, exact_title=False):
                                best = c
                                match_by = "search_strict"
                                break
                    if best is not None:
                        target_spec = fetch_song_audio_spec(self.amp, best, sf, lang, fallback_on_error=True)
            except Exception:
                best = None
                target_spec = None

            current_spec_label = format_audio_spec(current_spec, fallback_tier=str(row.get("quality_tier") or ""))
            traits = (best or {}).get("audio_traits") or []
            apple_hires = bool(
                (target_spec and target_spec.hi_res_lossless)
                or any(str(t).lower() in ("hi-res-lossless", "hi_res_lossless") for t in traits)
            )
            target_spec_label = format_audio_spec(target_spec) if target_spec is not None else ""
            higher = bool(target_spec is not None and is_strictly_higher(target_spec, current_spec))
            diff_ms = duration_diff_ms((best or {}).get("duration_ms"), local_duration_ms) if best is not None else None
            return {
                "track_id": row["id"],
                "title": title,
                "artist": artist,
                "current_tier": row.get("quality_tier"),
                "current_bit_depth": int(row.get("bit_depth") or 0),
                "current_sample_rate": int(row.get("sample_rate") or 0),
                "current_spec": current_spec_label,
                "matched": best is not None,
                "match_by": match_by,
                "apple_hires": apple_hires,
                "target_storefront": sf,
                "target_bit_depth": target_spec.effective_bit_depth if target_spec is not None else 0,
                "target_sample_rate": target_spec.sample_rate if target_spec is not None else 0,
                "target_hi_res": bool(target_spec and target_spec.hi_res_lossless),
                "target_is_lossless": bool(target_spec and target_spec.is_lossless),
                "target_spec": target_spec_label,
                "is_higher": higher,
                "duration_diff_ms": diff_ms,
                "duration_tolerance_ms": UPGRADE_DURATION_TOLERANCE_MS,
                "spec_comparison": f"{current_spec_label} → {target_spec_label}" if target_spec_label else "",
                "candidate": best,
            }

        with ThreadPoolExecutor(max_workers=min(6, len(rows))) as pool:
            return list(pool.map(_match_one, rows))

    def enqueue_upgrades(self, items: list[dict[str, Any]], *, user_id: str = "") -> dict[str, Any]:
        """Enqueue replacement download jobs that swap out old tracks into the trash directory upon success."""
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
            strict_sf = normalize_storefront(raw.get("strict_storefront") or cand.get("storefront") or "")
            if strict_sf:
                payload["strict_storefront"] = strict_sf
            # Manual upgrades explicitly chosen by the user may replace same-spec files (e.g. non-Apple -> Apple
            # original or lyrics refresh), while strictly rejecting actual quality downgrades before install.
            payload["reject_lower_quality"] = True
            payload["require_higher_quality"] = bool(raw.get("require_higher_quality", False))
            reason = clean_one_line(raw.get("reason"), 32)
            if reason:
                payload["reason"] = reason  # lets the job list tell a lyrics refresh from a quality upgrade
            prepared.append(payload)
        return self.queue.enqueue_batch(prepared, user_id=user_id, priority=80)

    # ---- Module ②: Safe duplicate cleanup & single-track deletion ---------

    def delete_track_info(self, track_id: str) -> dict[str, Any]:
        """Return confirmation details for deleting a single track."""
        from backend.apple.subscriptions import is_recording_in_subscriptions

        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM tracks WHERE id = ?", (track_id,)).fetchone()
        if not row:
            raise AuditError("not_found", "曲目不存在", 404)
        track = dict(row)
        in_sub = is_recording_in_subscriptions(self.db, track)
        in_album = bool(str(track.get("album") or "").strip())
        return {
            "id": track["id"],
            "title": track["title"],
            "artist": track["artist"],
            "album": track["album"],
            "in_subscription": in_sub,
            "in_album": in_album,
            "suppresses_redownload": in_sub or in_album,
        }

    def trash_tracks(self, track_ids: list[str]) -> dict[str, Any]:
        from backend.apple.subscriptions import mark_subscription_recording_skipped

        clean_ids = list(dict.fromkeys(str(tid).strip() for tid in track_ids if str(tid).strip()))
        if not clean_ids:
            raise AuditError("empty_selection", "请选择需要移入回收站的曲目")
        music_root = self.cfg.music_dir.resolve()
        trashed = 0
        freed_bytes = 0
        trash_paths: list[str] = []

        with self.db.read() as conn:
            placeholders = ",".join("?" for _ in clean_ids)
            rows = [dict(r) for r in conn.execute(f"SELECT * FROM tracks WHERE id IN ({placeholders})", clean_ids).fetchall()]

        removed_rows: list[dict[str, Any]] = []
        failure: OSError | None = None
        for r in rows:
            fpath = (music_root / r["file_path"]).resolve()
            if not fpath.is_relative_to(music_root):
                continue
            if fpath.is_file():
                try:
                    sz = fpath.stat().st_size
                    moved = move_file_to_trash(fpath, self.cfg.trash_dir, music_root, tag=r["id"][-6:])
                except OSError as exc:
                    failure = exc  # the songs already moved still need the bookkeeping below
                    break
                if moved:
                    freed_bytes += sz
                    trash_paths.append(moved.name)
            removed_rows.append(r)
            trashed += 1

        if removed_rows:
            now = int(time.time())
            with self.db.write() as conn:
                for r in removed_rows:
                    conn.execute("DELETE FROM tracks WHERE id = ?", (r["id"],))
                    # Cancel any queued replacement jobs targeting this deleted track.
                    conn.execute(
                        """
                        UPDATE jobs
                        SET status = 'cancelled', error = '目标曲目已删除', updated_at = ?
                        WHERE status = 'queued'
                          AND json_extract(payload_json, '$.replace_track_id') = ?
                        """,
                        (now, r["id"]),
                    )

        # Suppress automatic re-downloads ONLY when no copy of the same recording remains in the library
        # (so duplicate cleanup keeping a higher-res copy never marks the recording as deleted).
        suppressed = 0
        affected_artists: set[str] = set()
        for r in removed_rows:
            still_present = self.queue.find_existing_track(
                {
                    "isrc": r.get("isrc"),
                    "apple_song_id": r.get("apple_song_id"),
                    "title": r.get("title"),
                    "artist": r.get("artist"),
                    "album_artist": r.get("album_artist"),
                    "album": r.get("album"),
                    "duration_ms": r.get("duration_ms"),
                }
            )
            if still_present is not None:
                continue
            self.db.record_deleted_recording(r)
            suppressed += 1
            for aid in mark_subscription_recording_skipped(self.db, r):
                affected_artists.add(aid)

        if affected_artists and self.queue.reconcile_subscription:
            for aid in sorted(affected_artists):
                try:
                    self.queue.reconcile_subscription(aid)
                except Exception:
                    logger.debug("Reconciling subscription %s after trash_tracks failed", aid)

        if failure is not None:
            raise AuditError("trash_write_failed", str(failure), 500) from failure
        return {
            "trashed": trashed,
            "freed_bytes": freed_bytes,
            "trash_files": trash_paths,
            "suppressed_recordings": suppressed,
        }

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
        # Atomically rewrite tags into source FLAC/M4A while preserving existing cover & lyrics
        atomic_write_tags_and_cover(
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
            target = (music_root / rel_target).resolve()
            with self.queue.install_lock(target):  # no download may take the name in between
                dst_path = choose_track_path(target, cur_path, current=cur_path)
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
                    prune_empty_parents(old_parent, music_root, keep_dirs=(self.cfg.trash_dir,))
                    final_path = dst_path
                    moved = True

        indexed = self.scanner.index_single_file(final_path)
        if moved:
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

    def _lookup_catalog_for_track(self, tags: dict[str, Any], sf: str, lang: str) -> dict[str, Any] | None:
        """The catalog song of a local track: by Apple ID, then ISRC, then title, artist and duration."""
        song_id = clean_one_line(tags["apple_song_id"], 32)
        isrc = clean_one_line(tags["isrc"], 32).upper()
        title, artist = normalize_title(tags["title"]), str(tags["album_artist"] or tags["artist"])
        album = normalize_title(tags["album"])

        def rank(cand: dict[str, Any]) -> tuple[bool, ...]:
            return (
                normalize_title(cand["title"]) != title,
                normalize_title(cand["album"]) != album,
                not cand["has_lyrics"],
                "hi-res-lossless" not in cand["audio_traits"],
            )

        if song_id:
            found = self.amp.lookup_song(song_id, sf, lang)
            if found:
                return found
        if isrc:
            editions = self.amp.lookup_songs_by_isrc(isrc, sf, lang)
            if editions:
                return min(editions, key=rank)

        # A wrong match would write a wrong ISRC and Apple ID, which later decide what counts as a duplicate or gets replaced.
        def same_song(cand: dict[str, Any]) -> bool:
            here, there = int(tags["duration_ms"] or 0), int(cand.get("duration_ms") or 0)
            return (
                strip_title_credits(cand["title"]) == strip_title_credits(title)
                and artist_matches(artist, cand["artist"])
                and (here <= 0 or there <= 0 or abs(here - there) <= MATCH_DURATION_TOLERANCE_MS)
                and is_non_studio(cand["title"]) == is_non_studio(title)
                and is_remix(cand["title"]) == is_remix(title)
            )

        hits = [c for c in self.amp.search_songs(f"{tags['title']} {artist}", sf, lang, limit=8) if same_song(c)]
        return min(hits, key=rank) if hits else None

    def _prepare_enrichment(
        self,
        row: dict[str, Any],
        sf: str,
        lang: str,
        *,
        simplify_lyrics: bool = False,
    ) -> dict[str, Any] | None:
        """Read a track's file and fetch what it lacks. Runs concurrently; nothing is written here."""
        path = resolve_music_file(self.cfg.music_dir, row["file_path"])
        if not path:
            return None
        probed = probe_audio_file(path, self.cfg.music_dir)
        sidecar_lyrics = ""
        if not probed["has_embedded_lyrics"] and probed["has_lrc"]:
            sidecar = path.with_suffix(".lrc").read_text(encoding="utf-8", errors="replace")
            sidecar_lyrics = maybe_simplify_lyrics(
                normalize_lyrics_text(sidecar),
                enabled=simplify_lyrics,
            )
        has_lyrics = probed["has_embedded_lyrics"] or bool(sidecar_lyrics)
        song, cover, lookup_failed = None, (b"", ""), False
        if _missing_fields({**probed, "has_embedded_lyrics": has_lyrics}):
            try:
                song = self._lookup_catalog_for_track(probed, sf, lang)
            except Exception as exc:  # Apple unreachable: local work such as absorbing the .lrc still goes ahead
                logger.warning("Catalog lookup for %s failed: %s", row["file_path"], exc)
                lookup_failed = True
        if song and song["cover_url"] and not probed["has_cover"]:
            try:
                cover = prepare_cover_bytes(self.amp.fetch_cover(song["cover_url"]))
            except Exception as exc:
                logger.warning("Fetching the cover of %s failed: %s", row["file_path"], exc)
        return {
            "path": path,
            "probed": probed,
            "song": song,
            "lookup_failed": lookup_failed,
            "sidecar_lyrics": sidecar_lyrics,
            "cover": cover,
        }

    @staticmethod
    def _missing_tags(probed: dict[str, Any], song: dict[str, Any] | None) -> dict[str, Any]:
        """The tags the file lacks and the catalog song has. What is in the file is never touched."""
        if not song:
            return {}
        tags = {k: song[k] for k in ("genre", "release_date", "isrc", "apple_song_id") if song[k] and not probed[k]}
        # Without an album tag a file belongs to the album its folder is named after, unless it lies in the music root.
        no_album = "album" in probed["assumed"] and probed["album"] == "Singles"
        if no_album and song["album"]:
            tags["album"] = song["album"]
        # The same recording has other track numbers on other albums and discs.
        same_album = no_album or normalize_title(probed["album"]) == normalize_title(song["album"])
        any_disc = "disc_no" in probed["assumed"]
        if (
            probed["track_no"] <= 0
            and song["track_no"] > 0
            and (same_album or probed["apple_song_id"] == song["apple_song_id"])
            and (any_disc or probed["disc_no"] == song["disc_no"])
        ):
            tags["track_no"] = song["track_no"]
            if any_disc:
                tags["disc_no"] = song["disc_no"]
        return tags

    def enrich_tracks_metadata(self, track_ids: list[str], *, storefront: str = "") -> dict[str, Any]:
        """Fill missing covers and tags and embed sidecar lyrics in place, without downloading the audio again."""
        clean_ids = list(dict.fromkeys(str(tid).strip() for tid in track_ids if str(tid).strip()))[:ENRICH_BATCH]
        if not clean_ids:
            raise AuditError("empty_selection", "请选择需要补齐元数据的曲目")
        sf = (storefront or self.pool.default_storefront() or "US").upper()
        cur_settings = self.queue.current_settings()
        lang = str(cur_settings.get("metadata_lang") or self.cfg.default_metadata_lang)
        simplify_lyrics = bool(cur_settings.get("simplify_lyrics", False))
        with self.db.read() as conn:
            found = conn.execute(f"SELECT * FROM tracks WHERE id IN ({','.join('?' * len(clean_ids))})", clean_ids).fetchall()
        by_id = {r["id"]: dict(r) for r in found}
        rows = [by_id[tid] for tid in clean_ids if tid in by_id]

        updated = covers_filled = lyrics_embedded = tags_filled = 0
        no_lyrics: list[str] = []
        upgrades: list[dict[str, Any]] = []
        unmatched: list[str] = []
        lookup_failed: list[str] = []
        errors: list[dict[str, str]] = []

        def _prepare(row: dict[str, Any]) -> dict[str, Any] | Exception | None:
            try:
                return self._prepare_enrichment(row, sf, lang, simplify_lyrics=simplify_lyrics)
            except Exception as exc:  # one unreadable file must not abort the batch
                return exc

        with ThreadPoolExecutor(max_workers=6) as pool:
            for row, plan in zip(rows, pool.map(_prepare, rows)):
                tid = row["id"]
                if not isinstance(plan, dict):
                    reason = clean_one_line(plan, 200) if plan else "磁盘上找不到对应的音频文件"
                    errors.append({"track_id": tid, "reason": reason})
                    continue
                song, probed = plan["song"], plan["probed"]
                tags = self._missing_tags(probed, song)
                cover_bytes, cover_mime = plan["cover"]
                has_lyrics = probed["has_embedded_lyrics"]
                if not (plan["sidecar_lyrics"] or cover_bytes or tags):
                    if probed["mtime_ns"] != row["mtime_ns"] or has_lyrics != (row["has_embedded_lyrics"] == 1):
                        self.scanner.index_single_file(plan["path"])  # nothing to add, only its row was outdated
                elif plan["path"].suffix.lower() not in TAGGABLE_EXTENSIONS:
                    errors.append({"track_id": tid, "reason": f"暂不支持写入 {plan['path'].suffix} 标签，可改用洗版替换"})
                else:
                    try:
                        atomic_write_tags_and_cover(
                            plan["path"],
                            meta=tags,
                            cover_bytes=cover_bytes or None,  # without a new one, the existing cover stays untouched
                            cover_mime=cover_mime,
                            lyrics_lrc=plan["sidecar_lyrics"],
                        )
                        self.scanner.index_single_file(plan["path"])
                    except Exception as exc:
                        errors.append({"track_id": tid, "reason": clean_one_line(exc, 200)})
                        continue
                    updated += 1
                    covers_filled += bool(cover_bytes)
                    lyrics_embedded += bool(plan["sidecar_lyrics"])
                    tags_filled += bool(tags)
                    has_lyrics = has_lyrics or bool(plan["sidecar_lyrics"])

                if plan["lookup_failed"]:
                    lookup_failed.append(tid)
                elif has_lyrics:
                    pass
                elif song is None:
                    unmatched.append(tid)
                elif song["has_lyrics"]:
                    upgrades.append({"track_id": tid, "title": probed["title"], "artist": probed["artist"], "candidate": song})
                else:
                    no_lyrics.append(tid)

        return {
            "updated": updated,
            "covers_filled": covers_filled,
            "lyrics_embedded_from_lrc": lyrics_embedded,
            "tags_filled": tags_filled,
            "apple_no_lyrics_ids": no_lyrics,
            "lyrics_upgrade_candidates": upgrades,
            "unmatched_ids": unmatched,
            "lookup_failed_ids": lookup_failed,
            "errors": errors,
        }

    def simplify_status(self) -> dict[str, Any]:
        with self._simplify_state_lock:
            return dict(self._simplify_state)

    def start_simplify_library(self) -> dict[str, Any]:
        """Convert the whole library on a background thread. Starting it again while it runs only reports progress."""
        with self._simplify_state_lock:
            if not self._simplify_state["running"]:
                with self.db.read() as conn:
                    total = int(conn.execute("SELECT COUNT(*) FROM tracks WHERE has_lyrics = 1").fetchone()[0])
                self._simplify_state.update(
                    running=True, total=total, scanned=0, converted=0, failed=0, error="", started_at=int(time.time()), finished_at=0
                )
                self._simplify_stop.clear()
                self._simplify_thread = threading.Thread(
                    target=self._run_simplify_library, name="auretone-simplify-lyrics", daemon=True
                )
                self._simplify_thread.start()
            return dict(self._simplify_state)

    def stop(self) -> None:
        self._simplify_stop.set()
        if self._simplify_thread:
            self._simplify_thread.join(timeout=5.0)
            self._simplify_thread = None

    def _run_simplify_library(self) -> None:
        after_id, error = "", ""
        try:
            while True:
                if self._simplify_stop.is_set():
                    error = "服务正在关闭，转换没有做完"
                    break
                try:
                    res = self.simplify_library_lyrics(after_id=after_id, stop=self._simplify_stop)
                except AuditError:  # a request is converting one batch right now
                    self._simplify_stop.wait(timeout=1.0)
                    continue
                for item in res["errors"]:
                    logger.warning("Lyrics of %s were not simplified: %s", item["track_id"], item["reason"])
                with self._simplify_state_lock:
                    self._simplify_state["scanned"] += res["scanned"]
                    self._simplify_state["converted"] += res["converted"]
                    self._simplify_state["failed"] += len(res["errors"])
                if not res["has_more"]:
                    break
                after_id = res["next_after_id"]
        except Exception as exc:  # noqa: BLE001
            logger.exception("Simplifying the library's lyrics stopped early")
            error = clean_one_line(exc, 200)
        finally:
            with self._simplify_state_lock:
                self._simplify_state.update(running=False, error=error, finished_at=int(time.time()))

    def simplify_library_lyrics(
        self,
        track_ids: list[str] | None = None,
        *,
        after_id: str = "",
        max_writes: int = 80,
        stop: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Convert Traditional Chinese embedded (and sidecar .lrc) lyrics of existing tracks to Simplified Chinese atomically."""
        if not self._simplify_lock.acquire(blocking=False):
            raise AuditError("already_running", "存量歌词繁转简正在运行中，请稍候", 409)
        try:
            write_cap = max(1, min(500, int(max_writes or 80)))
            clean_ids = list(dict.fromkeys(str(tid).strip() for tid in (track_ids or []) if str(tid).strip()))[:500]
            with self.db.read() as conn:
                if clean_ids:
                    rows = [
                        dict(r)
                        for r in conn.execute(
                            f"SELECT id, file_path, lrc_path FROM tracks WHERE id IN ({','.join('?' * len(clean_ids))}) ORDER BY id ASC",
                            clean_ids,
                        ).fetchall()
                    ]
                else:
                    cursor = (after_id or "").strip()
                    rows = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT id, file_path, lrc_path FROM tracks WHERE has_lyrics = 1 AND id > ? ORDER BY id ASC",
                            (cursor,),
                        ).fetchall()
                    ]

            scanned = 0
            converted = 0
            sidecars_converted = 0
            unchanged = 0
            errors: list[dict[str, str]] = []
            has_more = False
            next_after_id = ""

            for idx, row in enumerate(rows):
                tid = row["id"]
                path = resolve_music_file(self.cfg.music_dir, row["file_path"])
                if not path:
                    continue
                scanned += 1
                try:
                    probed = probe_audio_file(path, self.cfg.music_dir)
                    orig_emb = str(probed.get("embedded_lyrics") or "")

                    cand_rel = str(Path(row["file_path"]).with_suffix(".lrc"))
                    sidecar = resolve_music_file(self.cfg.music_dir, row.get("lrc_path") or "") or resolve_music_file(
                        self.cfg.music_dir, cand_rel
                    )

                    sidecar_changed = False
                    orig_sidecar = ""
                    if sidecar and sidecar.stat().st_size > 0:
                        orig_sidecar = sidecar.read_text(encoding="utf-8", errors="replace")
                        new_sidecar = simplify_chinese_lyrics(orig_sidecar)
                        if new_sidecar != orig_sidecar:
                            tmp_lrc = sidecar.parent / f".auretone.{uuid.uuid4().hex}.lrc.part"
                            try:
                                tmp_lrc.write_text(new_sidecar, encoding="utf-8")
                                tmp_lrc.replace(sidecar)
                            finally:
                                if tmp_lrc.exists():
                                    tmp_lrc.unlink(missing_ok=True)
                            sidecar_changed = True
                            sidecars_converted += 1

                    source_for_emb = orig_emb if orig_emb.strip() else normalize_lyrics_text(orig_sidecar)
                    new_emb = simplify_chinese_lyrics(source_for_emb) if source_for_emb.strip() else ""
                    emb_changed = bool(new_emb and new_emb != orig_emb)

                    if emb_changed:
                        if path.suffix.lower() not in TAGGABLE_EXTENSIONS:
                            errors.append({"track_id": tid, "reason": f"暂不支持写入 {path.suffix} 内嵌标签"})
                            continue
                        atomic_write_tags_and_cover(path, meta={}, lyrics_lrc=new_emb)
                        self.scanner.index_single_file(path)
                        converted += 1
                    elif sidecar_changed:
                        self.scanner.index_single_file(path)
                        converted += 1
                    else:
                        unchanged += 1
                except Exception as exc:  # noqa: BLE001
                    errors.append({"track_id": tid, "reason": clean_one_line(exc, 200)})

                full = converted >= write_cap or scanned >= SIMPLIFY_MAX_SCAN or (stop is not None and stop.is_set())
                if not clean_ids and full and idx + 1 < len(rows):
                    has_more = True
                    next_after_id = tid
                    break

            return {
                "scanned": scanned,
                "converted": converted,
                "sidecars_converted": sidecars_converted,
                "unchanged": unchanged,
                "errors": errors,
                "has_more": has_more,
                "next_after_id": next_after_id,
            }
        finally:
            self._simplify_lock.release()
