"""Cross-region audio quality comparison and automatic primary-storefront upgrade scheduler."""

from __future__ import annotations

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from backend.apple.account_pool import AccountPool
from backend.apple.amp_client import AmpCatalogClient
from backend.apple.storefronts import normalize_storefront
from backend.db import Database
from backend.imports.matcher import base_title
from backend.pipeline.audio import LOSSLESS_CODECS
from backend.pipeline.filters import clean_one_line
from backend.workers.queue import AUTOMATIC_SOURCES, JobQueueWorker

logger = logging.getLogger(__name__)

AUTO_REGION_UPGRADE_SOURCE = "auto_region_upgrade"
REGION_UPGRADE_PRIORITY = 250  # strictly lower than manual (100), audit (80), prefetch (150), album_open (175), autocomplete (200)
REGION_UPGRADE_INTERVAL_SECS = 1800  # ~30 minutes
REGION_UPGRADE_BATCH_SIZE = 20
REGION_UPGRADE_MAX_WORKERS = 2
NOT_IN_PRIMARY_RETRY_SECS = 30 * 86400
CANCELLED_PAUSE_SECS = 30 * 86400
MAX_CONSECUTIVE_FAILURES = 3
FAILURE_PAUSE_SECS = 30 * 86400
RECENT_UPGRADES_LIMIT = 10
UPGRADE_DURATION_TOLERANCE_MS = 1500
SAME_MASTER_DURATION_MS = 100
MAX_SPEC_PROBE_CANDIDATES = 3
READY_VERIFIED_TAG = "歌名、时长一致"  # "ready" records without it predate a check and are inspected again

# Matches ALAC HLS audio group IDs such as audio-alac-stereo-44100-24 or audio-alac-stereo-96000-24
ALAC_GROUP_RE = re.compile(r"audio-alac-[a-z0-9-]+?-(\d{4,6})-(\d{1,2})\b", re.IGNORECASE)


@dataclass(frozen=True)
class AudioSpec:
    """Normalized audio quality specification used for both catalog inspection and pre-install verification."""

    is_lossless: bool
    bit_depth: int = 0
    sample_rate: int = 0
    hi_res_lossless: bool = False
    codec: str = ""

    @property
    def effective_bit_depth(self) -> int:
        if not self.is_lossless:
            return 0
        if self.hi_res_lossless:
            return max(self.bit_depth, 24)
        return self.bit_depth


def parse_enhanced_hls_alac_specs(m3u8_text: str) -> list[tuple[int, int]]:
    """Extract unique (bit_depth, sample_rate) pairs from an Apple Music enhancedHls m3u8 master playlist."""
    specs: set[tuple[int, int]] = set()
    for match in ALAC_GROUP_RE.finditer(m3u8_text or ""):
        sr = int(match.group(1))
        bd = int(match.group(2))
        if 8000 <= sr <= 384000 and 8 <= bd <= 32:
            specs.add((bd, sr))
    return sorted(specs)


def resolve_remote_spec(audio_traits: list[str] | None, m3u8_text: str | None) -> AudioSpec:
    """Combine Apple catalog ``audioTraits`` with the ``enhancedHls`` master playlist into one AudioSpec.

    Note: ``audioTraits`` labels both 16-bit and 24-bit <=48kHz as ``lossless``, while ``enhancedHls``
    exposes the exact bit depth/sample rate but sometimes omits 96kHz+ tiers that ``hi-res-lossless`` signals.
    """
    low_traits = {str(t).strip().lower() for t in (audio_traits or []) if t}
    trait_hires = any(t in low_traits for t in ("hi-res-lossless", "hi_res_lossless"))
    trait_lossless = trait_hires or ("lossless" in low_traits)

    alac_specs = parse_enhanced_hls_alac_specs(m3u8_text or "") if m3u8_text else []
    if alac_specs:
        best_bd, best_sr = max(alac_specs)
        if trait_hires:
            best_bd = max(best_bd, 24)
        return AudioSpec(
            is_lossless=True,
            bit_depth=best_bd,
            sample_rate=best_sr,
            hi_res_lossless=trait_hires or (best_sr > 48000),
            codec="alac",
        )

    if trait_hires:
        return AudioSpec(is_lossless=True, bit_depth=24, sample_rate=0, hi_res_lossless=True, codec="alac")
    if trait_lossless:
        # Without ALAC entries in the playlist we cannot prove 24-bit; stay conservative at 16-bit/44.1kHz
        # so lossy local tracks still upgrade while lossless 16-bit tracks are not re-downloaded blindly.
        return AudioSpec(is_lossless=True, bit_depth=16, sample_rate=44100, hi_res_lossless=False, codec="alac")
    return AudioSpec(is_lossless=False, bit_depth=0, sample_rate=0, hi_res_lossless=False, codec="aac")


def spec_from_track(row: dict[str, Any]) -> AudioSpec:
    """Build an AudioSpec from a local library ``tracks`` row or ``probe_audio_file`` dict."""
    codec = str(row.get("codec") or "").strip().lower()
    tier = str(row.get("quality_tier") or "").strip().upper()
    is_lossless = (codec in LOSSLESS_CODECS) or (tier in ("LOSSLESS", "HIRES"))
    bd = int(row.get("bit_depth") or 0)
    sr = int(row.get("sample_rate") or 0)
    if not is_lossless:
        return AudioSpec(is_lossless=False, bit_depth=0, sample_rate=sr, hi_res_lossless=False, codec=codec)
    return AudioSpec(
        is_lossless=True,
        bit_depth=bd,
        sample_rate=sr,
        hi_res_lossless=(sr > 48000),
        codec=codec,
    )


def is_strictly_higher(target: AudioSpec, current: AudioSpec) -> bool:
    """Return True iff ``target`` is strictly higher audio quality than ``current``.

    Definition:
    - lossy -> lossless; OR
    - higher bit depth (both lossless); OR
    - same bit depth and higher sample rate (including remote ``hi-res-lossless`` while local file is <=48kHz).
    """
    if not target.is_lossless:
        return False
    if not current.is_lossless:
        return True
    target_bd = target.effective_bit_depth
    current_bd = current.bit_depth
    if target_bd > current_bd:
        return True
    if target_bd < current_bd:
        return False
    if target.sample_rate > current.sample_rate:
        return True
    if target.hi_res_lossless and current.sample_rate <= 48000:
        return True
    return False


def _fmt_khz(sample_rate: int) -> str:
    if sample_rate <= 0:
        return ""
    if sample_rate % 1000 == 0:
        return str(sample_rate // 1000)
    return f"{sample_rate / 1000:.1f}"


def format_audio_spec(spec: AudioSpec, *, fallback_tier: str = "") -> str:
    """Human-readable compact spec label, e.g. ``16-bit/44.1``, ``24-bit/44.1``, ``24-bit/96``, ``24-bit/>48kHz``."""
    if not spec.is_lossless:
        if spec.codec:
            return spec.codec.upper()
        if fallback_tier and fallback_tier.upper() == "LOSSY":
            return "有损"
        return "有损"
    bd = spec.effective_bit_depth
    if spec.hi_res_lossless and spec.sample_rate <= 48000:
        return f"{bd or 24}-bit/>48kHz"
    if bd > 0 and spec.sample_rate > 0:
        return f"{bd}-bit/{_fmt_khz(spec.sample_rate)}"
    if bd > 0:
        return f"{bd}-bit"
    return "无损"


def fetch_song_audio_spec(
    amp: AmpCatalogClient,
    song: dict[str, Any],
    storefront: str,
    lang: str = "",
    *,
    fallback_on_error: bool = False,
) -> AudioSpec:
    """Resolve the true audio spec for an Apple Music catalog song via extendedAssetUrls + enhancedHls + audioTraits."""
    base_traits = list(song.get("audio_traits") or [])
    song_id = clean_one_line(song.get("apple_song_id") or song.get("id"), 32)
    if not song_id:
        return resolve_remote_spec(base_traits, None)

    try:
        ext = amp.lookup_song_extended_assets(song_id, storefront, lang)
    except Exception:
        if fallback_on_error:
            return resolve_remote_spec(base_traits, None)
        raise

    traits = ext.get("audio_traits") or base_traits
    hls_url = str(ext.get("enhanced_hls") or "").strip()
    m3u8_text: str | None = None
    if hls_url:
        try:
            m3u8_text = amp.fetch_hls_playlist(hls_url)
        except Exception:
            if fallback_on_error:
                return resolve_remote_spec(traits, None)
            raise
    return resolve_remote_spec(traits, m3u8_text)


def duration_diff_ms(candidate_ms: int | None, local_ms: int | None) -> int | None:
    """Return ``candidate_ms - local_ms`` when both durations are known (> 0), otherwise None."""
    c = int(candidate_ms or 0)
    l = int(local_ms or 0)
    if c <= 0 or l <= 0:
        return None
    return c - l


def _title_key(raw: Any) -> str:
    title = base_title(raw).replace("妳", "你")
    return re.sub(r"[\W_]+", "", title) or title


def is_same_song(cand: dict[str, Any], local_title: Any, local_ms: int | None) -> bool:
    """Whether a catalog song that shares the ISRC really is the local song: Apple files some ISRCs under two songs.

    The title may also be the same one in another language or spelling, but then it is the same master, to the length.
    """
    if _title_key(cand.get("title")) == _title_key(local_title):
        return True
    diff = duration_diff_ms(cand.get("duration_ms"), local_ms)
    return diff is not None and abs(diff) <= SAME_MASTER_DURATION_MS


def format_duration_diff_secs(diff_ms: int) -> str:
    """Format an absolute duration difference in milliseconds as seconds with 1 decimal place."""
    return f"{abs(diff_ms) / 1000.0:.1f}"


def _spec_sort_key(spec: AudioSpec) -> tuple[int, int, int, int]:
    return (
        1 if spec.is_lossless else 0,
        spec.effective_bit_depth,
        1 if spec.hi_res_lossless else 0,
        spec.sample_rate,
    )


def _cand_trait_sort_key(cand: dict[str, Any], local_duration_ms: int) -> tuple[int, int, int]:
    traits = {str(t).strip().lower() for t in (cand.get("audio_traits") or []) if t}
    is_hires = 0 if ("hi-res-lossless" in traits or "hi_res_lossless" in traits) else 1
    is_lossless = 0 if "lossless" in traits else 1
    cand_dur = int(cand.get("duration_ms") or 0)
    abs_diff = abs(cand_dur - local_duration_ms) if (local_duration_ms > 0 and cand_dur > 0) else 10**9
    return (is_hires, is_lossless, abs_diff)


def failure_backoff_secs(attempts: int) -> int:
    """Backoff schedule: 30m -> 60m -> 30 days once consecutive failures reach 3."""
    if attempts >= MAX_CONSECUTIVE_FAILURES:
        return FAILURE_PAUSE_SECS
    return REGION_UPGRADE_INTERVAL_SECS * (2 ** max(0, attempts - 1))


class RegionUpgradeService:
    """Periodically inspects tracks downloaded from supplementary storefronts and upgrades them from the primary storefront."""

    def __init__(
        self,
        db: Database,
        pool: AccountPool,
        amp: AmpCatalogClient,
        queue: JobQueueWorker,
    ) -> None:
        self.db = db
        self.pool = pool
        self.amp = amp
        self.queue = queue
        self._run_lock = threading.Lock()

    def has_foreground_jobs(self) -> bool:
        """True if any manual download, manual upgrade, subscription download, or on-demand job is queued or running."""
        auto_placeholders = ",".join("?" for _ in AUTOMATIC_SOURCES)
        with self.db.read() as conn:
            row = conn.execute(
                f"""
                SELECT 1 FROM jobs
                WHERE status IN ('queued', 'running')
                  AND (
                      kind = 'ondemand'
                      OR COALESCE(json_extract(payload_json, '$.source'), '') NOT IN ({auto_placeholders})
                  )
                LIMIT 1
                """,
                list(AUTOMATIC_SOURCES),
            ).fetchone()
        return row is not None

    def _active_upgrade_track_ids(self) -> set[str]:
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT json_extract(payload_json, '$.replace_track_id') AS tid
                FROM jobs
                WHERE status IN ('queued', 'running')
                  AND json_extract(payload_json, '$.replace_track_id') IS NOT NULL
                """
            ).fetchall()
        return {str(r["tid"]) for r in rows if r["tid"]}

    def _active_auto_upgrade_count(self, storefront: str, *, include_unknown: bool = True) -> int:
        sf = normalize_storefront(storefront)
        with self.db.read() as conn:
            if include_unknown:
                row = conn.execute(
                    """
                    SELECT COUNT(*) FROM jobs
                    WHERE status IN ('queued', 'running')
                      AND json_extract(payload_json, '$.source') = ?
                      AND UPPER(COALESCE(json_extract(payload_json, '$.strict_storefront'), '')) = ?
                    """,
                    (AUTO_REGION_UPGRADE_SOURCE, sf),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT COUNT(*) FROM jobs j
                    LEFT JOIN tracks t ON t.id = json_extract(j.payload_json, '$.replace_track_id')
                    WHERE j.status IN ('queued', 'running')
                      AND json_extract(j.payload_json, '$.source') = ?
                      AND UPPER(COALESCE(json_extract(j.payload_json, '$.strict_storefront'), '')) = ?
                      AND (j.status = 'running' OR COALESCE(t.source_storefront, '') != '')
                    """,
                    (AUTO_REGION_UPGRADE_SOURCE, sf),
                ).fetchone()
        return int(row[0]) if row else 0

    def _reconcile_orphan_queued(self, now: int) -> int:
        """Reset region_upgrade_checks rows stuck in 'queued' whose job no longer exists or already ended."""
        active_tids = self._active_upgrade_track_ids()
        with self.db.write() as conn:
            queued_rows = conn.execute(
                "SELECT track_id, next_check_at FROM region_upgrade_checks WHERE status = 'queued'"
            ).fetchall()
            orphans = [
                (now, str(r["track_id"]))
                for r in queued_rows
                if str(r["track_id"]) not in active_tids and int(r["next_check_at"] or 0) <= now
            ]
            if orphans:
                conn.executemany(
                    "UPDATE region_upgrade_checks SET status = 'pending', next_check_at = 0, updated_at = ? "
                    "WHERE track_id = ? AND status = 'queued'",
                    orphans,
                )
        return len(orphans)

    @staticmethod
    def _track_scope_sql(include_unknown: bool) -> str:
        if include_unknown:
            return "((t.source_storefront != '' AND UPPER(t.source_storefront) != ?) OR (t.source_storefront = '' AND TRIM(t.isrc) != ''))"
        return "(t.source_storefront != '' AND UPPER(t.source_storefront) != ?)"

    def _select_candidates_to_check(
        self,
        primary_sf: str,
        *,
        now: int,
        limit: int,
        include_unknown: bool = False,
    ) -> list[dict[str, Any]]:
        active_tids = self._active_upgrade_track_ids()
        scope_sql = self._track_scope_sql(include_unknown)
        verified_like = f"%{READY_VERIFIED_TAG}%"
        with self.db.read() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    t.id, t.title, t.artist, t.album, t.album_artist, t.isrc,
                    t.source_storefront, t.codec, t.bit_depth, t.sample_rate,
                    t.duration_ms, t.quality_tier, t.mtime_ns, t.file_size,
                    c.target_storefront AS c_target_sf,
                    c.status AS c_status,
                    c.file_mtime_ns AS c_mtime_ns,
                    c.file_size AS c_file_size,
                    c.next_check_at AS c_next_check_at,
                    c.attempts AS c_attempts
                FROM tracks t
                LEFT JOIN region_upgrade_checks c ON c.track_id = t.id
                WHERE {scope_sql}
                  AND (
                      c.track_id IS NULL
                      OR UPPER(c.target_storefront) != ?
                      OR (c.status = 'pending' AND (c.next_check_at <= ? OR c.file_mtime_ns != t.mtime_ns OR c.file_size != t.file_size))
                      OR (c.status = 'no_upgrade' AND (c.file_mtime_ns != t.mtime_ns OR c.file_size != t.file_size))
                      OR (c.status = 'ready' AND (
                          c.file_mtime_ns != t.mtime_ns
                          OR c.file_size != t.file_size
                          OR COALESCE(c.note, '') NOT LIKE ?
                      ))
                      OR (c.status IN ('not_in_primary', 'error', 'cancelled') AND c.next_check_at <= ?)
                  )
                ORDER BY
                    CASE WHEN t.source_storefront != '' THEN 0 ELSE 1 END,
                    CASE WHEN c.track_id IS NULL THEN 0 ELSE 1 END,
                    COALESCE(c.checked_at, 0) ASC,
                    t.created_at DESC
                LIMIT ?
                """,
                (primary_sf, primary_sf, now, verified_like, now, limit + len(active_tids) + 10),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            if r["id"] in active_tids:
                continue
            out.append(dict(r))
            if len(out) >= limit:
                break
        return out

    def _upsert_check(
        self,
        *,
        track_id: str,
        target_storefront: str,
        status: str,
        primary_song_id: str = "",
        primary_view_url: str = "",
        primary_spec: AudioSpec | None = None,
        file_mtime_ns: int = 0,
        file_size: int = 0,
        checked_at: int = 0,
        next_check_at: int = 0,
        attempts: int = 0,
        note: str = "",
    ) -> None:
        now = int(time.time())
        p_bd = primary_spec.bit_depth if primary_spec else 0
        p_sr = primary_spec.sample_rate if primary_spec else 0
        p_hr = 1 if (primary_spec and primary_spec.hi_res_lossless) else 0
        p_ll = 1 if (primary_spec and primary_spec.is_lossless) else 0
        with self.db.write() as conn:
            # Guard against track deleted while check was in flight
            if not conn.execute("SELECT 1 FROM tracks WHERE id = ?", (track_id,)).fetchone():
                return
            conn.execute(
                """
                INSERT INTO region_upgrade_checks (
                    track_id, target_storefront, status, primary_song_id, primary_view_url,
                    primary_bit_depth, primary_sample_rate, primary_hi_res, primary_is_lossless,
                    file_mtime_ns, file_size, checked_at, next_check_at, attempts, note, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(track_id) DO UPDATE SET
                    target_storefront = excluded.target_storefront,
                    status = excluded.status,
                    primary_song_id = excluded.primary_song_id,
                    primary_view_url = excluded.primary_view_url,
                    primary_bit_depth = excluded.primary_bit_depth,
                    primary_sample_rate = excluded.primary_sample_rate,
                    primary_hi_res = excluded.primary_hi_res,
                    primary_is_lossless = excluded.primary_is_lossless,
                    file_mtime_ns = excluded.file_mtime_ns,
                    file_size = excluded.file_size,
                    checked_at = excluded.checked_at,
                    next_check_at = excluded.next_check_at,
                    attempts = excluded.attempts,
                    note = excluded.note,
                    updated_at = excluded.updated_at
                """,
                (
                    track_id,
                    target_storefront,
                    status,
                    primary_song_id,
                    primary_view_url,
                    p_bd,
                    p_sr,
                    p_hr,
                    p_ll,
                    file_mtime_ns,
                    file_size,
                    checked_at or now,
                    next_check_at,
                    attempts,
                    note[:300],
                    now,
                ),
            )

    def _inspect_one(self, row: dict[str, Any], primary_sf: str, lang: str) -> dict[str, Any]:
        """Inspect one non-primary track against primary_sf via exact ISRC + enhancedHls spec (zero download quota)."""
        now = int(time.time())
        tid = str(row["id"])
        mtime_ns = int(row.get("mtime_ns") or 0)
        file_size = int(row.get("file_size") or 0)
        prev_attempts = int(row.get("c_attempts") or 0) if str(row.get("c_target_sf") or "").upper() == primary_sf else 0
        isrc = clean_one_line(row.get("isrc"), 32).upper()

        if not isrc:
            self._upsert_check(
                track_id=tid,
                target_storefront=primary_sf,
                status="no_upgrade",
                file_mtime_ns=mtime_ns,
                file_size=file_size,
                checked_at=now,
                next_check_at=0,
                attempts=0,
                note="缺少 ISRC，跳过自动匹配",
            )
            return {"track_id": tid, "outcome": "no_upgrade"}

        local_duration_ms = int(row.get("duration_ms") or 0)
        if local_duration_ms <= 0:
            self._upsert_check(
                track_id=tid,
                target_storefront=primary_sf,
                status="no_upgrade",
                file_mtime_ns=mtime_ns,
                file_size=file_size,
                checked_at=now,
                next_check_at=0,
                attempts=0,
                note="本地曲目时长未知，未自动替换",
            )
            return {"track_id": tid, "outcome": "no_upgrade"}

        current_spec = spec_from_track(row)
        try:
            cands = self.amp.lookup_songs_by_isrc(isrc, primary_sf, lang)
            exact = [c for c in cands if clean_one_line(c.get("isrc"), 32).upper() == isrc]
            if not exact:
                self._upsert_check(
                    track_id=tid,
                    target_storefront=primary_sf,
                    status="not_in_primary",
                    file_mtime_ns=mtime_ns,
                    file_size=file_size,
                    checked_at=now,
                    next_check_at=now + NOT_IN_PRIMARY_RETRY_SECS,
                    attempts=0,
                    note=f"{primary_sf} 区未找到同 ISRC 录音",
                )
                return {"track_id": tid, "outcome": "not_in_primary"}

            same_song = [c for c in exact if is_same_song(c, row.get("title"), local_duration_ms)]
            if not same_song:
                other_title = clean_one_line(exact[0].get("title"), 80)
                self._upsert_check(
                    track_id=tid,
                    target_storefront=primary_sf,
                    status="no_upgrade",
                    file_mtime_ns=mtime_ns,
                    file_size=file_size,
                    checked_at=now,
                    next_check_at=0,
                    attempts=0,
                    note=f"{primary_sf} 区同 ISRC 的是另一首歌《{other_title}》，未自动替换",
                )
                return {"track_id": tid, "outcome": "no_upgrade"}

            # Filter by duration tolerance BEFORE slicing to MAX_SPEC_PROBE_CANDIDATES so valid editions later in the
            # list are never dropped behind mismatched-duration remasters.
            matched_duration: list[dict[str, Any]] = []
            mismatched_duration: list[dict[str, Any]] = []
            unknown_duration: list[dict[str, Any]] = []
            for cand in same_song:
                diff = duration_diff_ms(cand.get("duration_ms"), local_duration_ms)
                if diff is None:
                    unknown_duration.append(cand)
                elif abs(diff) <= UPGRADE_DURATION_TOLERANCE_MS:
                    matched_duration.append(cand)
                else:
                    mismatched_duration.append(cand)

            matched_duration.sort(key=lambda c: _cand_trait_sort_key(c, local_duration_ms))
            mismatched_duration.sort(key=lambda c: _cand_trait_sort_key(c, local_duration_ms))

            best_song: dict[str, Any] | None = None
            best_spec: AudioSpec | None = None
            best_abs_diff = 10**9
            probed_count = 0
            for cand in matched_duration[:MAX_SPEC_PROBE_CANDIDATES]:
                spec = fetch_song_audio_spec(self.amp, cand, primary_sf, lang, fallback_on_error=False)
                probed_count += 1
                abs_diff = abs(int(cand.get("duration_ms") or 0) - local_duration_ms)
                if best_spec is None or (_spec_sort_key(spec), -abs_diff) > (_spec_sort_key(best_spec), -best_abs_diff):
                    best_song = cand
                    best_spec = spec
                    best_abs_diff = abs_diff

            cur_label = format_audio_spec(current_spec, fallback_tier=str(row.get("quality_tier") or ""))

            if best_song is not None and best_spec is not None and is_strictly_higher(best_spec, current_spec):
                tgt_label = format_audio_spec(best_spec)
                self._upsert_check(
                    track_id=tid,
                    target_storefront=primary_sf,
                    status="ready",
                    primary_song_id=str(best_song.get("apple_song_id") or ""),
                    primary_view_url=str(best_song.get("view_url") or ""),
                    primary_spec=best_spec,
                    file_mtime_ns=mtime_ns,
                    file_size=file_size,
                    checked_at=now,
                    next_check_at=0,
                    attempts=prev_attempts,
                    note=f"{cur_label} → {tgt_label}（{READY_VERIFIED_TAG}）",
                )
                return {"track_id": tid, "outcome": "ready"}

            # No strictly higher duration-matched edition. Check bounded mismatched-duration candidates to give a
            # precise reason when a higher-spec edition exists only under a different duration.
            higher_mismatch_song: dict[str, Any] | None = None
            higher_mismatch_spec: AudioSpec | None = None
            higher_mismatch_diff = 0
            if mismatched_duration:
                mismatch_budget = max(1, MAX_SPEC_PROBE_CANDIDATES - probed_count)
                for cand in mismatched_duration[:mismatch_budget]:
                    spec = fetch_song_audio_spec(self.amp, cand, primary_sf, lang, fallback_on_error=True)
                    if is_strictly_higher(spec, current_spec):
                        diff = int(cand.get("duration_ms") or 0) - local_duration_ms
                        if higher_mismatch_spec is None or (
                            _spec_sort_key(spec),
                            -abs(diff),
                        ) > (_spec_sort_key(higher_mismatch_spec), -abs(higher_mismatch_diff)):
                            higher_mismatch_song = cand
                            higher_mismatch_spec = spec
                            higher_mismatch_diff = diff

            if higher_mismatch_song is not None and higher_mismatch_spec is not None:
                diff_secs = format_duration_diff_secs(higher_mismatch_diff)
                self._upsert_check(
                    track_id=tid,
                    target_storefront=primary_sf,
                    status="no_upgrade",
                    primary_song_id=str(higher_mismatch_song.get("apple_song_id") or ""),
                    primary_view_url=str(higher_mismatch_song.get("view_url") or ""),
                    primary_spec=higher_mismatch_spec,
                    file_mtime_ns=mtime_ns,
                    file_size=file_size,
                    checked_at=now,
                    next_check_at=0,
                    attempts=0,
                    note=f"{primary_sf} 区更高规格的版本时长不同（差 {diff_secs} 秒），未自动替换",
                )
                return {"track_id": tid, "outcome": "no_upgrade"}

            if best_song is not None and best_spec is not None:
                tgt_label = format_audio_spec(best_spec)
                self._upsert_check(
                    track_id=tid,
                    target_storefront=primary_sf,
                    status="no_upgrade",
                    primary_song_id=str(best_song.get("apple_song_id") or ""),
                    primary_view_url=str(best_song.get("view_url") or ""),
                    primary_spec=best_spec,
                    file_mtime_ns=mtime_ns,
                    file_size=file_size,
                    checked_at=now,
                    next_check_at=0,
                    attempts=0,
                    note=f"规格未更高（{cur_label} vs {tgt_label}）",
                )
                return {"track_id": tid, "outcome": "no_upgrade"}

            if mismatched_duration:
                closest = min(mismatched_duration, key=lambda c: abs(int(c.get("duration_ms") or 0) - local_duration_ms))
                diff_secs = format_duration_diff_secs(int(closest.get("duration_ms") or 0) - local_duration_ms)
                self._upsert_check(
                    track_id=tid,
                    target_storefront=primary_sf,
                    status="no_upgrade",
                    primary_song_id=str(closest.get("apple_song_id") or ""),
                    primary_view_url=str(closest.get("view_url") or ""),
                    file_mtime_ns=mtime_ns,
                    file_size=file_size,
                    checked_at=now,
                    next_check_at=0,
                    attempts=0,
                    note=f"{primary_sf} 区同 ISRC 版本时长不同（差 {diff_secs} 秒），未自动替换",
                )
                return {"track_id": tid, "outcome": "no_upgrade"}

            self._upsert_check(
                track_id=tid,
                target_storefront=primary_sf,
                status="no_upgrade",
                file_mtime_ns=mtime_ns,
                file_size=file_size,
                checked_at=now,
                next_check_at=0,
                attempts=0,
                note=f"{primary_sf} 区候选版本缺少时长信息，未自动替换",
            )
            return {"track_id": tid, "outcome": "no_upgrade"}
        except Exception as exc:
            attempts = prev_attempts + 1
            wait_secs = failure_backoff_secs(attempts)
            short_err = clean_one_line(type(exc).__name__ if not str(exc) else str(exc), 160)
            logger.debug("Region upgrade check failed for track %s (attempt %d): %s", tid, attempts, type(exc).__name__)
            self._upsert_check(
                track_id=tid,
                target_storefront=primary_sf,
                status="error",
                file_mtime_ns=mtime_ns,
                file_size=file_size,
                checked_at=now,
                next_check_at=now + wait_secs,
                attempts=attempts,
                note=f"读取规格失败（第 {attempts} 次）：{short_err}",
            )
            return {"track_id": tid, "outcome": "error"}

    def _enqueue_ready_tracks(self, primary_sf: str, settings: dict[str, Any]) -> int:
        if not settings.get("auto_region_upgrade", True):
            return 0
        if self.has_foreground_jobs():
            return 0
        include_unknown = bool(settings.get("auto_region_upgrade_unknown_source", False))
        reserve = int(settings.get("auto_quota_reserve") or 0)
        primary_rem = self.pool.remaining_quota_for_storefront(primary_sf)
        active_upgrades = self._active_auto_upgrade_count(primary_sf, include_unknown=include_unknown)
        budget = max(0, primary_rem - reserve - active_upgrades)
        if budget <= 0:
            return 0

        active_tids = self._active_upgrade_track_ids()
        scope_sql = self._track_scope_sql(include_unknown)
        with self.db.read() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    t.id, t.title, t.artist, t.album, t.album_artist, t.isrc,
                    t.source_storefront, t.duration_ms, t.mtime_ns, t.file_size,
                    c.primary_song_id, c.primary_view_url,
                    c.primary_hi_res, c.primary_is_lossless,
                    c.file_mtime_ns AS c_mtime_ns, c.file_size AS c_file_size,
                    c.note AS c_note
                FROM region_upgrade_checks c
                JOIN tracks t ON t.id = c.track_id
                WHERE c.status = 'ready'
                  AND UPPER(c.target_storefront) = ?
                  AND {scope_sql}
                ORDER BY
                    CASE WHEN t.source_storefront != '' THEN 0 ELSE 1 END,
                    c.checked_at ASC,
                    c.track_id ASC
                LIMIT ?
                """,
                (primary_sf, primary_sf, budget + len(active_tids) + 10),
            ).fetchall()

        payloads: list[dict[str, Any]] = []
        chosen_tids: list[str] = []
        stale_tids: list[str] = []
        unknown_dur_rows: list[tuple[str, int, int]] = []
        for r in rows:
            tid = str(r["id"])
            if tid in active_tids:
                continue
            if int(r["duration_ms"] or 0) <= 0:
                unknown_dur_rows.append((tid, int(r["mtime_ns"] or 0), int(r["file_size"] or 0)))
                continue
            if (
                int(r["mtime_ns"] or 0) != int(r["c_mtime_ns"] or 0)
                or int(r["file_size"] or 0) != int(r["c_file_size"] or 0)
                or READY_VERIFIED_TAG not in str(r["c_note"] or "")
            ):
                stale_tids.append(tid)
                continue
            song_id = str(r["primary_song_id"] or "").strip()
            view_url = str(r["primary_view_url"] or "").strip()
            if not view_url and song_id:
                view_url = f"https://music.apple.com/{primary_sf.lower()}/song/{song_id}"
            traits: list[str] = []
            if int(r["primary_hi_res"] or 0):
                traits.append("hi-res-lossless")
            if int(r["primary_is_lossless"] or 0) or traits:
                traits.append("lossless")
            payloads.append(
                {
                    "source": AUTO_REGION_UPGRADE_SOURCE,
                    "replace_track_id": tid,
                    "storefront": primary_sf,
                    "strict_storefront": primary_sf,
                    "preserve_existing_identity": True,
                    "require_higher_quality": True,
                    "duration_verified": True,
                    "apple_song_id": song_id,
                    "isrc": str(r["isrc"] or ""),
                    "title": str(r["title"] or ""),
                    "artist": str(r["artist"] or ""),
                    "album": str(r["album"] or ""),
                    "album_artist": str(r["album_artist"] or r["artist"] or ""),
                    "audio_traits": traits,
                    "view_url": view_url,
                }
            )
            chosen_tids.append(tid)
            if len(payloads) >= budget:
                break

        if stale_tids or unknown_dur_rows:
            now = int(time.time())
            with self.db.write() as conn:
                if stale_tids:
                    conn.executemany(
                        "UPDATE region_upgrade_checks SET status = 'pending', next_check_at = 0, updated_at = ? "
                        "WHERE track_id = ? AND status = 'ready'",
                        [(now, tid) for tid in stale_tids],
                    )
                if unknown_dur_rows:
                    conn.executemany(
                        "UPDATE region_upgrade_checks SET status = 'no_upgrade', file_mtime_ns = ?, file_size = ?, "
                        "next_check_at = 0, attempts = 0, note = '本地曲目时长未知，未自动替换', updated_at = ? "
                        "WHERE track_id = ? AND status = 'ready'",
                        [(mt, sz, now, tid) for tid, mt, sz in unknown_dur_rows],
                    )

        if not payloads:
            return 0

        enq = self.queue.enqueue_batch(payloads, user_id="", priority=REGION_UPGRADE_PRIORITY)
        queued_count = int(enq.get("queued") or 0)
        if queued_count > 0:
            active_now = self._active_upgrade_track_ids()
            queued_tids = [tid for tid in chosen_tids if tid in active_now]
            if queued_tids:
                now = int(time.time())
                with self.db.write() as conn:
                    conn.executemany(
                        "UPDATE region_upgrade_checks SET status = 'queued', updated_at = ? WHERE track_id = ? AND status = 'ready'",
                        [(now, tid) for tid in queued_tids],
                    )
        return queued_count

    def run_once(
        self,
        stop_event: threading.Event | None = None,
        *,
        batch_size: int = REGION_UPGRADE_BATCH_SIZE,
    ) -> dict[str, Any]:
        """Run one check + enqueue cycle (called periodically by the queue worker and directly in tests)."""
        if not self._run_lock.acquire(blocking=False):
            return {"ran": False, "reason": "busy"}
        try:
            settings = self.queue.current_settings()
            if not settings.get("auto_region_upgrade", True):
                return {"ran": False, "reason": "disabled"}
            primary_sf = self.pool.primary_storefront()
            if not primary_sf:
                return {"ran": False, "reason": "no_primary_storefront"}

            lang = str(settings.get("metadata_lang") or "zh-Hans-CN")
            include_unknown = bool(settings.get("auto_region_upgrade_unknown_source", False))
            now = int(time.time())
            self._reconcile_orphan_queued(now)
            limit = max(1, min(REGION_UPGRADE_BATCH_SIZE, int(batch_size)))
            candidates = self._select_candidates_to_check(
                primary_sf, now=now, limit=limit, include_unknown=include_unknown
            )

            checked = 0
            outcomes: dict[str, int] = {}
            if candidates and not (stop_event and stop_event.is_set()):
                def _run_one(row: dict[str, Any]) -> dict[str, Any] | None:
                    if stop_event and stop_event.is_set():
                        return None
                    return self._inspect_one(row, primary_sf, lang)

                workers = min(REGION_UPGRADE_MAX_WORKERS, len(candidates))
                with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="auretone-regupg") as ex:
                    for res in ex.map(_run_one, candidates):
                        if res is None:
                            continue
                        checked += 1
                        out_key = str(res.get("outcome") or "other")
                        outcomes[out_key] = outcomes.get(out_key, 0) + 1

            enqueued = 0
            if not (stop_event and stop_event.is_set()):
                enqueued = self._enqueue_ready_tracks(primary_sf, self.queue.current_settings())

            return {
                "ran": True,
                "primary_storefront": primary_sf,
                "checked": checked,
                "outcomes": outcomes,
                "enqueued": enqueued,
            }
        finally:
            self._run_lock.release()

    def status_summary(self, *, recent_limit: int = RECENT_UPGRADES_LIMIT) -> dict[str, Any]:
        """Aggregate counts and recent upgrade history for the Library Audit UI."""
        settings = self.queue.current_settings()
        enabled = bool(settings.get("auto_region_upgrade", True))
        include_unknown = bool(settings.get("auto_region_upgrade_unknown_source", False))
        reserve = int(settings.get("auto_quota_reserve") or 0)
        primary_sf = self.pool.primary_storefront()
        primary_rem = self.pool.remaining_quota_for_storefront(primary_sf) if primary_sf else 0

        counts = {
            "pending": 0,
            "waiting": 0,
            "upgraded": 0,
            "no_upgrade": 0,
            "not_in_primary": 0,
        }
        recent: list[dict[str, Any]] = []

        active_tids = self._active_upgrade_track_ids()
        scope_sql = self._track_scope_sql(include_unknown)
        with self.db.read() as conn:
            if primary_sf:
                rows = conn.execute(
                    f"""
                    SELECT
                        t.id, t.mtime_ns, t.file_size,
                        c.target_storefront, c.status, c.file_mtime_ns, c.file_size AS c_file_size, c.note
                    FROM tracks t
                    LEFT JOIN region_upgrade_checks c ON c.track_id = t.id
                    WHERE {scope_sql}
                    """,
                    (primary_sf,),
                ).fetchall()
                for r in rows:
                    c_sf = str(r["target_storefront"] or "").upper()
                    c_st = str(r["status"] or "")
                    if not c_st or c_sf != primary_sf:
                        counts["pending"] += 1
                    elif c_st == "ready":
                        if (
                            int(r["mtime_ns"] or 0) != int(r["file_mtime_ns"] or 0)
                            or int(r["file_size"] or 0) != int(r["c_file_size"] or 0)
                            or READY_VERIFIED_TAG not in str(r["note"] or "")
                        ):
                            counts["pending"] += 1
                        else:
                            counts["waiting"] += 1
                    elif c_st == "queued":
                        if str(r["id"]) in active_tids:
                            counts["waiting"] += 1
                        else:
                            counts["pending"] += 1
                    elif c_st == "no_upgrade":
                        if int(r["mtime_ns"] or 0) != int(r["file_mtime_ns"] or 0) or int(r["file_size"] or 0) != int(r["c_file_size"] or 0):
                            counts["pending"] += 1
                        else:
                            counts["no_upgrade"] += 1
                    elif c_st == "not_in_primary":
                        counts["not_in_primary"] += 1
                    elif c_st in ("pending", "error"):
                        counts["pending"] += 1
                    # 'cancelled' stays excluded from pending/waiting until 30-day pause expires

            counts["upgraded"] = int(
                conn.execute(
                    "SELECT COUNT(*) FROM region_upgrade_checks WHERE status = 'upgraded'"
                ).fetchone()[0]
            )

            recent_rows = conn.execute(
                """
                SELECT
                    c.track_id, t.title, t.artist, t.album,
                    c.prev_storefront, c.target_storefront,
                    c.prev_bit_depth, c.prev_sample_rate, c.prev_quality_tier,
                    c.upgraded_bit_depth, c.upgraded_sample_rate,
                    c.upgraded_at, c.note
                FROM region_upgrade_checks c
                JOIN tracks t ON t.id = c.track_id
                WHERE c.status = 'upgraded'
                ORDER BY c.upgraded_at DESC, c.updated_at DESC
                LIMIT ?
                """,
                (max(1, min(50, int(recent_limit))),),
            ).fetchall()
            for r in recent_rows:
                prev_spec = AudioSpec(
                    is_lossless=str(r["prev_quality_tier"] or "").upper() in ("LOSSLESS", "HIRES"),
                    bit_depth=int(r["prev_bit_depth"] or 0),
                    sample_rate=int(r["prev_sample_rate"] or 0),
                    hi_res_lossless=int(r["prev_sample_rate"] or 0) > 48000,
                )
                new_spec = AudioSpec(
                    is_lossless=True,
                    bit_depth=int(r["upgraded_bit_depth"] or 0),
                    sample_rate=int(r["upgraded_sample_rate"] or 0),
                    hi_res_lossless=int(r["upgraded_sample_rate"] or 0) > 48000,
                )
                recent.append(
                    {
                        "track_id": r["track_id"],
                        "title": r["title"],
                        "artist": r["artist"],
                        "album": r["album"],
                        "prev_storefront": r["prev_storefront"],
                        "target_storefront": r["target_storefront"],
                        "prev_spec": format_audio_spec(prev_spec, fallback_tier=str(r["prev_quality_tier"] or "")),
                        "new_spec": format_audio_spec(new_spec),
                        "upgraded_at": int(r["upgraded_at"] or 0),
                    }
                )

        return {
            "enabled": enabled,
            "include_unknown_source": include_unknown,
            "primary_storefront": primary_sf,
            "primary_remaining_quota": primary_rem,
            "quota_reserve": reserve,
            "counts": counts,
            "recent_upgrades": recent,
        }
