"""Song normalization, version classification, multi-region matching, and match caching.

HARD CONSTRAINT: Never calls /v1/catalog/*/search. Uses local DB -> iTunes public search ->
Apple catalog lookup by ID, ISRC, and CN artist songs only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from backend.apple.amp_client import AmpCatalogClient, AmpHttpError, normalize_amp_song
from backend.db import Database
from backend.imports.itunes import (
    PRIORITY_IMPORT,
    ItunesRateLimitedError,
    ItunesSearchClient,
    ItunesSearchError,
    get_global_itunes_client,
)
from backend.pipeline.audio import simplify_text_t2s
from backend.pipeline.filters import (
    clean_one_line,
    is_live as filters_is_live,
    is_various_artists,
    normalize_artist_token,
    normalize_title,
)

logger = logging.getLogger(__name__)

# ---- Normalization & version tag extraction -------------------------------

_LATIN = r"a-z\u00c0-\u00d6\u00d8-\u00f6\u00f8-\u024f\u1e00-\u1eff\u0300-\u036f"
_LB = rf"(?<![{_LATIN}])"
_RB = rf"(?![{_LATIN}])"

_BRACKET_RE = re.compile(r"[（(\[【][^（）()\[\]【】]*[）)\]】]")
_ARTIST_SPLIT_RE = re.compile(r"\s*(?:[/,&、，×;；]|(?<![a-z])(?:feat|ft)\.?\s+)\s*", re.IGNORECASE)

# Film / TV / anime / game soundtrack annotations (NOT version markers per spec)
_OST_NOTE_RE = re.compile(
    r"[(\[（【][^()\[\]（）【】]*"
    r"(?:电影|电视剧|网剧|动画|动漫|游戏|纪录片|舞台剧|影视|原声|主题曲|片头曲|片尾曲|插曲|推广曲|宣传曲|情感曲|人物曲|概念曲|"
    r"from\s+the\s+motion\s+picture|original\s+motion\s+picture|soundtrack)"
    r"[^()\[\]（）【】]*[)\]）】]",
    re.IGNORECASE,
)

# Version regexes evaluated AFTER t2s + NFKC + lower and AFTER stripping OST notes
_LIVE_RE = re.compile(rf"(?:{_LB}(?:live|concert|unplugged){_RB}|现场|演唱会|巡演|不插电)")
_INSTRUMENTAL_RE = re.compile(rf"(?:{_LB}(?:instrumental|karaoke|ktv|kala){_RB}|伴奏|纯音乐|卡拉)")
_REMIX_RE = re.compile(rf"(?:{_LB}(?:remix|dj|sped\s*up|slowed){_RB}|dj版|加速版?|降调版?|变速)")
_COVER_RE = re.compile(rf"(?:{_LB}cover{_RB}|翻唱)")
_DEMO_RE = re.compile(rf"{_LB}demo{_RB}")
_ACOUSTIC_RE = re.compile(rf"(?:{_LB}acoustic{_RB}|吉他版|钢琴版|木吉他|清唱版|弦乐版)")
# Matches explicit edition/version markers like "(Japanese Ver.)", "(Acoustic Ver.)", "(Solo Ver.)"
_VER_TAG_RE = re.compile(rf"(?:{_LB}ver\.?{_RB}|{_LB}version{_RB})")

NEGATIVE_CACHE_TTL_SECS = 7 * 86400
MATCH_CACHE_VERSION = "v2"
CN_ARTIST_CACHE_TTL_SECS = 3600.0
CN_ARTIST_MAX_PAGES = 10
CN_ARTIST_PAGE_SIZE = 20
MAX_CANDIDATES = 5


def to_simplified_norm(raw: object) -> str:
    """Traditional -> Simplified (OpenCC t2s) followed by NFKC + lowercase."""
    return normalize_title(simplify_text_t2s(raw))


def cut_title_subtitles(raw: object) -> str:
    """Remove bracketed/parenthetical subtitles; fall back to original if stripping leaves nothing."""
    text = str(raw or "").strip()
    if not text:
        return ""
    stripped = text
    while True:
        nxt = _BRACKET_RE.sub(" ", stripped)
        if nxt == stripped:
            break
        stripped = nxt
    stripped = re.sub(r"\s+", " ", stripped).strip()
    return stripped or text


def base_title(raw: object) -> str:
    """Canonical simplified title without bracketed subtitles, used for equality comparison."""
    simp = simplify_text_t2s(raw)
    return normalize_title(cut_title_subtitles(simp))


def base_album(raw: object) -> str:
    """Canonical simplified album name (ignoring Apple '- Single' / '- EP' suffixes and brackets)."""
    simp = simplify_text_t2s(raw)
    cleaned = re.sub(r"\s*[-–—]\s*(?:single|ep)\s*$", "", simp, flags=re.IGNORECASE)
    return normalize_title(cut_title_subtitles(cleaned))


def extract_version_tags(title: object, album: object = "") -> frozenset[str]:
    """Extract normalized version keywords AFTER OpenCC t2s conversion (ignoring OST notes)."""
    # Strip OST annotations from title before checking version keywords
    t_simp = to_simplified_norm(title)
    t_clean = _OST_NOTE_RE.sub(" ", t_simp)
    a_simp = to_simplified_norm(album)
    a_clean = _OST_NOTE_RE.sub(" ", a_simp)

    tags: set[str] = set()
    if _LIVE_RE.search(t_clean) or filters_is_live(t_clean) or _LIVE_RE.search(a_clean) or filters_is_live(a_clean):
        tags.add("live")
    if _INSTRUMENTAL_RE.search(t_clean):
        tags.add("instrumental")
    if _REMIX_RE.search(t_clean):
        tags.add("remix")
    if _COVER_RE.search(t_clean):
        tags.add("cover")
    if _DEMO_RE.search(t_clean):
        tags.add("demo")
    if _ACOUSTIC_RE.search(t_clean):
        tags.add("acoustic")
    # Explicit "xx Ver." / "xx Version" markers in title (e.g. Japanese ver., Piano ver.)
    if _VER_TAG_RE.search(t_clean):
        tags.add("ver")
    return frozenset(tags)


def describe_version_diff(src_tags: frozenset[str], cand_tags: frozenset[str]) -> str:
    """Short Chinese explanation for why a candidate differs in version."""
    diff = cand_tags - src_tags
    if not diff:
        diff = src_tags - cand_tags
    if "live" in diff:
        return "现场版" if "live" in cand_tags else "非现场版"
    if "instrumental" in diff:
        return "伴奏/纯音乐版"
    if "remix" in diff:
        return "Remix / DJ 版"
    if "cover" in diff:
        return "翻唱版"
    if "demo" in diff:
        return "Demo 版"
    if "acoustic" in diff:
        return "吉他/钢琴/不插电版"
    if "ver" in diff:
        return "其他版本"
    return "版本不同"


def split_artist_tokens(artists: list[str] | str) -> set[str]:
    """Split artist string(s) on / , & 、 × feat. ft. and return normalized simplified tokens."""
    items = [artists] if isinstance(artists, str) else list(artists or [])
    tokens: set[str] = set()
    for raw in items:
        simp = simplify_text_t2s(raw)
        # Also remove trailing parenthetical annotations like "(feat. X)" -> keep X as artist token
        for part in _ARTIST_SPLIT_RE.split(simp):
            tok = normalize_artist_token(part)
            if tok:
                tokens.add(tok)
    return tokens


def artists_match(src_artists: list[str] | str, cand_artists: list[str] | str) -> bool:
    """True if any artist token matches exactly or contains the other (with shorter len >= 2)."""
    a = split_artist_tokens(src_artists)
    b = split_artist_tokens(cand_artists)
    if not a or not b:
        return False
    for x in a:
        for y in b:
            if x == y:
                return True
            if min(len(x), len(y)) >= 2 and (x in y or y in x):
                return True
    return False


def _song_artists(song: dict[str, Any]) -> list[str]:
    arr = song.get("artists")
    if isinstance(arr, list) and arr:
        return [str(a) for a in arr if str(a or "").strip()]
    art = str(song.get("artist") or "").strip()
    return [art] if art else []


# ---- Candidate evaluation & ranking ---------------------------------------


@dataclass
class EvaluatedCandidate:
    song: dict[str, Any]
    tier: str  # "matched" | "review" | "diff_artist" | "none"
    reason: str
    same_album: bool
    is_compilation: bool
    is_live: bool
    release_date: str
    duration_diff_ms: int
    score: int  # 5=exact, 4=3-10s+album, 3=review(ver/dur), 2=diff_artist(<=3s), 1=diff_artist, 0=none


def evaluate_candidate(source_song: dict[str, Any], cand: dict[str, Any]) -> EvaluatedCandidate:
    """Score one candidate (local track or Apple catalog song) against a source song."""
    src_title = str(source_song.get("title") or "")
    cand_title = str(cand.get("title") or "")
    src_base = base_title(src_title)
    cand_base = base_title(cand_title)

    src_album_raw = str(source_song.get("album") or "")
    cand_album_raw = str(cand.get("album") or "")
    src_alb = base_album(src_album_raw)
    cand_alb = base_album(cand_album_raw)
    same_alb = bool(src_alb and cand_alb and src_alb == cand_alb)

    is_comp = bool(cand.get("is_compilation")) or is_various_artists(cand.get("album_artist") or "")
    cand_tags = extract_version_tags(cand_title, cand_album_raw)
    src_tags = extract_version_tags(src_title, src_album_raw)
    cand_live = "live" in cand_tags
    rel_date = str(cand.get("release_date") or "")[:10]

    src_ms = int(source_song.get("duration_ms") or 0)
    cand_ms = int(cand.get("duration_ms") or 0)
    dt_ms = abs(cand_ms - src_ms) if (src_ms > 0 and cand_ms > 0) else 0

    if not src_base or src_base != cand_base:
        return EvaluatedCandidate(cand, "none", "", same_alb, is_comp, cand_live, rel_date, dt_ms, 0)

    src_arts = _song_artists(source_song)
    cand_arts = _song_artists(cand)
    # If source has no artist at all (e.g. title-only text paste), never auto-match silently -> review
    if not src_arts:
        return EvaluatedCandidate(cand, "review", "缺少歌手信息，请确认", same_alb, is_comp, cand_live, rel_date, dt_ms, 3)

    same_ver = src_tags == cand_tags
    if not artists_match(src_arts, cand_arts):
        # Different artist spelling (e.g. Ghost (王琳凯) vs Lil Ghost小鬼), but exact same base title,
        # same version tags, same album, and both durations present within <=3s -> review (NEVER auto-matched!).
        if same_ver and same_alb and src_ms > 0 and cand_ms > 0 and dt_ms <= 3000:
            return EvaluatedCandidate(
                cand,
                "review",
                "歌手写法不同，请确认",
                same_alb,
                is_comp,
                cand_live,
                rel_date,
                dt_ms,
                2,
            )
        sc = 2 if (src_ms > 0 and cand_ms > 0 and dt_ms <= 3000) else 1
        return EvaluatedCandidate(cand, "diff_artist", "歌手不同", same_alb, is_comp, cand_live, rel_date, dt_ms, sc)

    if not same_ver:
        return EvaluatedCandidate(
            cand,
            "review",
            describe_version_diff(src_tags, cand_tags),
            same_alb,
            is_comp,
            cand_live,
            rel_date,
            dt_ms,
            3,
        )

    if src_ms > 0 and cand_ms > 0:
        if dt_ms <= 3000:
            return EvaluatedCandidate(cand, "matched", "", same_alb, is_comp, cand_live, rel_date, dt_ms, 5)
        if dt_ms <= 10_000:
            if same_alb:
                return EvaluatedCandidate(cand, "matched", "", same_alb, is_comp, cand_live, rel_date, dt_ms, 4)
            secs = max(3, int(round(dt_ms / 1000.0)))
            return EvaluatedCandidate(cand, "review", f"时长差 {secs} 秒", same_alb, is_comp, cand_live, rel_date, dt_ms, 3)
        secs = max(11, int(round(dt_ms / 1000.0)))
        return EvaluatedCandidate(cand, "review", f"时长差 {secs} 秒", same_alb, is_comp, cand_live, rel_date, dt_ms, 3)

    # Source has no duration (e.g. text paste): temporarily mark matched; caller deduplicates recordings
    return EvaluatedCandidate(cand, "matched", "", same_alb, is_comp, cand_live, rel_date, 0, 5)


def candidate_sort_key(ev: EvaluatedCandidate) -> tuple[Any, ...]:
    """Tie-breaker per spec: higher score -> album match -> non-compilation -> non-live -> earliest release."""
    rel = ev.release_date if ev.release_date else "9999-99-99"
    return (
        -ev.score,
        0 if ev.same_album else 1,
        1 if ev.is_compilation else 0,
        1 if ev.is_live else 0,
        rel,
        ev.duration_diff_ms,
    )


def _count_distinct_recordings(items: list[EvaluatedCandidate]) -> int:
    """Group matched candidates into distinct recordings by ISRC or duration within 3 seconds."""
    seen_isrcs: set[str] = set()
    durations: list[int] = []
    count = 0
    for ev in items:
        isrc = clean_one_line(ev.song.get("isrc"), 32).upper()
        if isrc:
            if isrc in seen_isrcs:
                continue
            seen_isrcs.add(isrc)
            dur = int(ev.song.get("duration_ms") or 0)
            if dur > 0:
                durations.append(dur)
            count += 1
            continue
        dur = int(ev.song.get("duration_ms") or 0)
        if dur > 0 and any(abs(dur - d) <= 3000 for d in durations):
            continue
        if dur > 0:
            durations.append(dur)
        count += 1
    return count


@dataclass
class MatchDecision:
    state: str  # "matched" | "review" | "not_found"
    match: dict[str, Any] | None = None
    candidates: list[dict[str, Any]] = field(default_factory=list)
    reason: str = ""


def decide_match(
    source_song: dict[str, Any],
    catalog_candidates: list[dict[str, Any]],
    *,
    primary_storefront: str = "",
) -> MatchDecision:
    """Apply Section III.3 & III.4 decision rules to a list of catalog song candidates."""
    evaluated = [evaluate_candidate(source_song, c) for c in catalog_candidates]
    evaluated = [ev for ev in evaluated if ev.score > 0]
    if not evaluated:
        return MatchDecision(state="not_found", match=None, candidates=[], reason="")

    # Deduplicate by apple_song_id keeping highest-ranked copy
    by_id: dict[str, EvaluatedCandidate] = {}
    for ev in evaluated:
        sid = str(ev.song.get("apple_song_id") or ev.song.get("ref_id") or id(ev.song))
        prev = by_id.get(sid)
        if prev is None or candidate_sort_key(ev) < candidate_sort_key(prev):
            by_id[sid] = ev
    ranked = sorted(by_id.values(), key=candidate_sort_key)

    matched_evs = [ev for ev in ranked if ev.tier == "matched"]
    review_evs = [ev for ev in ranked if ev.tier == "review"]
    diff_artist_evs = [ev for ev in ranked if ev.tier == "diff_artist"]

    src_ms = int(source_song.get("duration_ms") or 0)
    if matched_evs:
        if src_ms <= 0 and _count_distinct_recordings(matched_evs) > 1:
            return MatchDecision(
                state="review",
                match=None,
                candidates=[ev.song for ev in matched_evs[:MAX_CANDIDATES]],
                reason="存在多个版本，请确认",
            )
        best = matched_evs[0]
        reason = best.reason
        sf = str(best.song.get("storefront") or "").upper()
        if not reason and primary_storefront and sf and sf != primary_storefront.upper():
            reason = "只有美区有" if sf == "US" else f"仅 {sf} 区有"
        return MatchDecision(
            state="matched",
            match=best.song,
            candidates=[ev.song for ev in (matched_evs + review_evs)[:MAX_CANDIDATES]],
            reason=reason,
        )

    if review_evs:
        top = review_evs[0]
        return MatchDecision(
            state="review",
            match=None,
            candidates=[ev.song for ev in review_evs[:MAX_CANDIDATES]],
            reason=top.reason,
        )

    # Same title, different artist: MUST NOT auto-select; state is not_found, candidates still shown
    return MatchDecision(
        state="not_found",
        match=None,
        candidates=[ev.song for ev in diff_artist_evs[:MAX_CANDIDATES]],
        reason="仅找到同名不同歌手曲目" if diff_artist_evs else "",
    )


# ---- Local library batch matching -----------------------------------------


def match_source_songs_in_library(db: Database, songs: list[dict[str, Any]]) -> list[dict[str, Any] | None]:
    """Match external source songs against the local tracks table using Section III rules.

    Only returns a local track when it qualifies as ``matched`` (exact/3s or 3-10s with matching album
    and identical version flags). Different-version local tracks (e.g. Live) do NOT suppress matching.
    """
    if not songs:
        return []

    by_base_title: dict[str, list[dict[str, Any]]] = defaultdict(list)
    with db.read() as conn:
        for raw in conn.execute(
            "SELECT id, title, artist, artists_json, album, album_artist, duration_ms, isrc, apple_song_id, "
            "release_date, bit_depth, sample_rate FROM tracks ORDER BY bit_depth DESC, sample_rate DESC, id"
        ):
            row = dict(raw)
            try:
                arts = json.loads(row.get("artists_json") or "[]")
                if not isinstance(arts, list) or not arts:
                    arts = [row["artist"]]
            except Exception:
                arts = [row["artist"]]
            row["artists"] = arts
            bt = base_title(row["title"])
            if bt:
                by_base_title[bt].append(row)

    results: list[dict[str, Any] | None] = []
    for song in songs:
        bt = base_title(song.get("title"))
        cands = by_base_title.get(bt) or []
        if not cands:
            results.append(None)
            continue
        matched_evs = [ev for ev in (evaluate_candidate(song, c) for c in cands) if ev.tier == "matched"]
        if not matched_evs:
            results.append(None)
            continue
        matched_evs.sort(key=candidate_sort_key)
        results.append(matched_evs[0].song)
    return results


# ---- iTunes -> Apple multi-region catalog resolution ----------------------


def itunes_search_countries(storefronts: list[str]) -> list[str]:
    """Map account storefronts to iTunes public search countries (CN -> TW, then remaining, fallback US)."""
    out: list[str] = []
    for sf in storefronts:
        cc = (sf or "").strip().upper()
        if not cc:
            continue
        mapped = "TW" if cc == "CN" else cc
        if mapped not in out:
            out.append(mapped)
    if not out:
        return ["TW", "US"]
    if "US" not in out:
        out.append("US")
    return out


def _normalize_itunes_hit(raw: dict[str, Any], country: str) -> dict[str, Any] | None:
    tid = str(raw.get("trackId") or "").strip()
    title = clean_one_line(raw.get("trackName"), 300)
    artist = clean_one_line(raw.get("artistName"), 200)
    if not tid.isdigit() or not title or not artist:
        return None
    artwork = str(raw.get("artworkUrl100") or raw.get("artworkUrl60") or "").strip()
    if artwork:
        artwork = re.sub(r"/\d+x\d+bb\.", "/600x600bb.", artwork)
    return {
        "ref_id": f"am:{country.upper()}:{tid}",
        "apple_song_id": tid,
        "storefront": country.upper(),
        "lang": "",
        "title": title,
        "artist": artist,
        "artists": [artist],
        "artist_id": str(raw.get("artistId") or ""),
        "album": clean_one_line(raw.get("collectionName"), 300),
        "album_id": str(raw.get("collectionId") or ""),
        "album_artist": artist,
        "isrc": "",
        "release_date": str(raw.get("releaseDate") or "")[:10],
        "track_no": int(raw.get("trackNumber") or 0),
        "disc_no": int(raw.get("discNumber") or 1),
        "duration_ms": max(0, int(raw.get("trackTimeMillis") or 0)),
        "genre": clean_one_line(raw.get("primaryGenreName"), 80),
        "audio_traits": [],
        "has_lyrics": False,
        "cover_url": artwork,
        "view_url": str(raw.get("trackViewUrl") or "").strip(),
    }


def _has_play_params(raw_item: dict[str, Any]) -> bool:
    attrs = raw_item.get("attributes") if isinstance(raw_item.get("attributes"), dict) else {}
    return bool(attrs.get("playParams"))


class SongMatchEngine:
    """Resolves external songs to playable multi-region Apple Music catalog songs without calling /search."""

    def __init__(
        self,
        db: Database,
        amp: AmpCatalogClient,
        *,
        itunes: ItunesSearchClient | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.db = db
        self.amp = amp
        self.itunes = itunes or get_global_itunes_client()
        self._clock = clock or time.time
        self._cn_artist_lock = threading.Lock()
        # artist_id -> (fetched_at, list of normalized playable CN songs)
        self._cn_artist_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    @staticmethod
    def build_cache_key(
        song: dict[str, Any],
        storefronts: list[str],
        lang: str,
        *,
        version: str = MATCH_CACHE_VERSION,
    ) -> str:
        title_b = base_title(song.get("title"))
        arts = sorted(split_artist_tokens(_song_artists(song)))
        dur_ms = int(song.get("duration_ms") or 0)
        dur_bucket = str(round(dur_ms / 1000)) if dur_ms > 0 else "0"
        vtags = ",".join(sorted(extract_version_tags(song.get("title"), song.get("album"))))
        alb = base_album(song.get("album")) if dur_ms > 0 else ""
        sfs = ",".join(sf.upper() for sf in storefronts)
        raw = f"{version}|{sfs}|{lang}|{title_b}|{','.join(arts)}|{dur_bucket}|{vtags}|{alb}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _read_cache(self, cache_key: str, *, legacy_matched_key: str = "") -> MatchDecision | None:
        now = int(self._clock())
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM playlist_match_cache WHERE cache_key = ?", (cache_key,)).fetchone()
            if not row and legacy_matched_key and legacy_matched_key != cache_key:
                # Rule updates invalidate old v1 not_found/review cache entries while keeping valid v1 matched hits.
                legacy = conn.execute(
                    "SELECT * FROM playlist_match_cache WHERE cache_key = ? AND outcome = 'matched'",
                    (legacy_matched_key,),
                ).fetchone()
                row = legacy
        if not row:
            return None
        expires_at = int(row["expires_at"] or 0)
        if expires_at > 0 and now >= expires_at:
            return None
        match_obj = json.loads(row["match_json"]) if row["match_json"] else None
        candidates = json.loads(row["candidates_json"] or "[]")
        return MatchDecision(
            state=str(row["outcome"]),
            match=match_obj,
            candidates=candidates if isinstance(candidates, list) else [],
            reason=str(row["reason"] or ""),
        )

    def _write_cache(self, cache_key: str, decision: MatchDecision) -> None:
        now = int(self._clock())
        expires_at = 0 if decision.state == "matched" else (now + NEGATIVE_CACHE_TTL_SECS)
        with self.db.write() as conn:
            conn.execute(
                """
                INSERT INTO playlist_match_cache (cache_key, outcome, match_json, candidates_json, reason, created_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    outcome = excluded.outcome,
                    match_json = excluded.match_json,
                    candidates_json = excluded.candidates_json,
                    reason = excluded.reason,
                    created_at = excluded.created_at,
                    expires_at = excluded.expires_at
                """,
                (
                    cache_key,
                    decision.state,
                    json.dumps(decision.match, ensure_ascii=False) if decision.match else "",
                    json.dumps(decision.candidates, ensure_ascii=False),
                    decision.reason,
                    now,
                    expires_at,
                ),
            )

    def _lookup_amp_songs_with_artists(
        self,
        song_ids: list[str],
        storefront: str,
        lang: str,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]]]:
        """Batch fetch /v1/catalog/{sf}/songs?ids=...&include=artists (up to 50/call). Stops on 429."""
        cc = storefront.lower()
        songs_by_id: dict[str, dict[str, Any]] = {}
        artists_by_song: dict[str, list[str]] = {}
        unique_ids = list(dict.fromkeys(sid for sid in song_ids if sid and sid.isdigit()))
        for i in range(0, len(unique_ids), 50):
            batch = unique_ids[i : i + 50]
            resp = self.amp._get_json(
                f"/v1/catalog/{cc}/songs",
                {"ids": ",".join(batch), "include": "artists", "l": lang},
            )
            for item in resp.get("data") or []:
                if not isinstance(item, dict):
                    continue
                sid = str(item.get("id") or "").strip()
                norm = normalize_amp_song(item, storefront.upper(), lang)
                if norm and sid:
                    norm["_playable"] = _has_play_params(item)
                    songs_by_id[sid] = norm
                    rels = item.get("relationships") if isinstance(item.get("relationships"), dict) else {}
                    art_data = ((rels.get("artists") or {}).get("data")) if isinstance(rels.get("artists"), dict) else []
                    aids = [str(a["id"]) for a in (art_data or []) if isinstance(a, dict) and str(a.get("id") or "").isdigit()]
                    if aids:
                        artists_by_song[sid] = aids
        return songs_by_id, artists_by_song

    def _lookup_isrcs_in_storefront(
        self,
        isrcs: list[str],
        storefront: str,
        lang: str,
    ) -> dict[str, list[dict[str, Any]]]:
        """Batch fetch /v1/catalog/{sf}/songs?filter[isrc]=... (20 per batch) keeping only playable items."""
        cc = storefront.lower()
        by_isrc: dict[str, list[dict[str, Any]]] = defaultdict(list)
        unique_codes = list(dict.fromkeys(c.upper() for c in isrcs if c))
        for i in range(0, len(unique_codes), 20):
            batch = unique_codes[i : i + 20]
            resp = self.amp._get_json(
                f"/v1/catalog/{cc}/songs",
                {"filter[isrc]": ",".join(batch), "extend": "artistUrl", "l": lang},
            )
            for item in resp.get("data") or []:
                if not isinstance(item, dict) or not _has_play_params(item):
                    continue
                norm = normalize_amp_song(item, storefront.upper(), lang)
                if norm and norm.get("isrc"):
                    by_isrc[norm["isrc"].upper()].append(norm)
        return by_isrc

    def _get_cn_artist_songs(self, artist_id: str, lang: str) -> list[dict[str, Any]]:
        """Fetch and cache playable CN songs for an artist (/v1/catalog/cn/artists/{id}/songs, max 10 pages)."""
        aid = re.sub(r"\D", "", str(artist_id or ""))
        if not aid:
            return []
        now = self._clock()
        with self._cn_artist_lock:
            hit = self._cn_artist_cache.get(aid)
            if hit and now - hit[0] < CN_ARTIST_CACHE_TTL_SECS:
                return hit[1]

        collected: list[dict[str, Any]] = []
        for page in range(CN_ARTIST_MAX_PAGES):
            offset = page * CN_ARTIST_PAGE_SIZE
            resp = self.amp._get_json(
                f"/v1/catalog/cn/artists/{aid}/songs",
                {"limit": str(CN_ARTIST_PAGE_SIZE), "offset": str(offset), "l": lang},
            )
            data = resp.get("data") if isinstance(resp.get("data"), list) else []
            for item in data:
                if not isinstance(item, dict) or not _has_play_params(item):
                    continue
                norm = normalize_amp_song(item, "CN", lang)
                if norm:
                    collected.append(norm)
            if not resp.get("next") or not data:
                break

        with self._cn_artist_lock:
            self._cn_artist_cache[aid] = (now, collected)
            if len(self._cn_artist_cache) > 512:
                oldest = sorted(self._cn_artist_cache.items(), key=lambda kv: kv[1][0])[:64]
                for k, _ in oldest:
                    self._cn_artist_cache.pop(k, None)
        return collected

    def resolve_itunes_hits_to_storefronts(
        self,
        hits_by_country: dict[str, list[dict[str, Any]]],
        storefronts: list[str],
        lang: str,
        *,
        source_song: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Resolve iTunes search hits to playable catalog songs across ``storefronts`` in priority order."""
        sfs = [sf.upper() for sf in storefronts if sf] or ["US"]
        resolved_per_sf: dict[str, list[dict[str, Any]]] = {sf: [] for sf in sfs}
        all_isrcs: list[str] = []
        artist_ids: list[str] = []

        # Step 1: Fetch ISRC + artist IDs + localized metadata for the iTunes song IDs.
        for itunes_sf, hits in hits_by_country.items():
            ids = [str(h["apple_song_id"]) for h in hits if h.get("apple_song_id")]
            if not ids:
                continue
            # Only collect artist IDs for CN artist songs fallback from hits with score >= 2
            eligible_cn_ids: set[str] | None = None
            if source_song is not None:
                eligible_cn_ids = {
                    str(h["apple_song_id"])
                    for h in hits
                    if h.get("apple_song_id") and evaluate_candidate(source_song, h).score >= 2
                }
            songs_by_id, artists_by_song = self._lookup_amp_songs_with_artists(ids, itunes_sf, lang)
            for sid, song_obj in songs_by_id.items():
                isrc = clean_one_line(song_obj.get("isrc"), 32).upper()
                if isrc:
                    all_isrcs.append(isrc)
                if eligible_cn_ids is None or sid in eligible_cn_ids:
                    for aid in artists_by_song.get(sid, ()):
                        if aid not in artist_ids:
                            artist_ids.append(aid)
                # If the iTunes storefront itself is in account storefronts and playable, keep it!
                playable = bool(song_obj.pop("_playable", False))
                if playable and itunes_sf.upper() in resolved_per_sf:
                    resolved_per_sf[itunes_sf.upper()].append(song_obj)

        # Step 2: Check playability across each configured storefront in priority order via filter[isrc] (20/batch).
        if all_isrcs:
            for sf in sfs:
                by_isrc = self._lookup_isrcs_in_storefront(all_isrcs, sf, lang)
                for songs_list in by_isrc.values():
                    resolved_per_sf[sf].extend(songs_list)

        # Step 3: If CN is in account storefronts and CN doesn't yet have a clean match, check CN artist songs!
        if "CN" in sfs and artist_ids:
            cn_has_matched = False
            if source_song is not None and resolved_per_sf["CN"]:
                cn_has_matched = any(evaluate_candidate(source_song, c).tier == "matched" for c in resolved_per_sf["CN"])
            elif source_song is None and resolved_per_sf["CN"]:
                cn_has_matched = True

            if not cn_has_matched:
                for aid in artist_ids[:2]:
                    cn_songs = self._get_cn_artist_songs(aid, lang)
                    if source_song is not None:
                        relevant = [c for c in cn_songs if evaluate_candidate(source_song, c).score >= 3]
                        resolved_per_sf["CN"].extend(relevant)
                        if any(evaluate_candidate(source_song, c).tier == "matched" for c in relevant):
                            break
                    else:
                        resolved_per_sf["CN"].extend(cn_songs[:10])
                        if resolved_per_sf["CN"]:
                            break

        # Combine in storefront priority order: if a higher-priority storefront has a matched song for source_song,
        # prefer that storefront's playable songs first!
        ordered: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str]] = set()
        for sf in sfs:
            for song_obj in resolved_per_sf[sf]:
                key = (sf, str(song_obj.get("apple_song_id") or ""))
                if key not in seen_keys:
                    seen_keys.add(key)
                    ordered.append(song_obj)
        return ordered

    def match_song(
        self,
        source_song: dict[str, Any],
        *,
        storefronts: list[str],
        lang: str,
        priority: int = PRIORITY_IMPORT,
        bypass_cache: bool = False,
        stop_event: threading.Event | None = None,
    ) -> MatchDecision:
        """Full external matching pipeline for a single source song.

        Raises ItunesRateLimitedError / ItunesSearchError / AmpHttpError on upstream failure
        (callers must NOT cache failed matches).
        """
        sfs = [sf.upper() for sf in storefronts if sf] or ["US"]
        primary_sf = sfs[0]
        cache_key = self.build_cache_key(source_song, sfs, lang)

        if not bypass_cache:
            legacy_key = self.build_cache_key(source_song, sfs, lang, version="v1")
            cached = self._read_cache(cache_key, legacy_matched_key=legacy_key)
            if cached is not None:
                return cached

        title_clean = cut_title_subtitles(source_song.get("title"))
        arts = _song_artists(source_song)
        query = f"{title_clean} {arts[0]}".strip() if arts else title_clean
        if not query:
            decision = MatchDecision(state="not_found", match=None, candidates=[], reason="缺少歌名")
            self._write_cache(cache_key, decision)
            return decision

        # Query iTunes public search in mapped country order (CN -> TW, then remaining, fallback US)
        search_countries = itunes_search_countries(sfs)
        hits_by_country: dict[str, list[dict[str, Any]]] = {}
        best_prelim_score = 0

        for country in search_countries:
            raw_results = self.itunes.search_songs(
                query,
                country,
                limit=25,
                priority=priority,
                stop_event=stop_event,
            )
            norm_hits = [h for h in (_normalize_itunes_hit(r, country) for r in raw_results) if h]
            relevant_evs = [ev for ev in (evaluate_candidate(source_song, h) for h in norm_hits) if ev.score > 0]
            relevant_evs.sort(key=candidate_sort_key)
            if relevant_evs:
                hits_by_country[country] = [ev.song for ev in relevant_evs[:10]]
                best_prelim_score = max(best_prelim_score, relevant_evs[0].score)
            if best_prelim_score >= 4:
                break

        if not hits_by_country:
            decision = MatchDecision(state="not_found", match=None, candidates=[], reason="")
            self._write_cache(cache_key, decision)
            return decision

        # Resolve hits into configured storefronts via ID -> ISRC -> CN artist songs
        playable_songs = self.resolve_itunes_hits_to_storefronts(
            hits_by_country,
            sfs,
            lang,
            source_song=source_song,
        )

        if not playable_songs:
            decision = MatchDecision(state="not_found", match=None, candidates=[], reason="当前账号区服暂无版权")
            self._write_cache(cache_key, decision)
            return decision

        # Prefer storefronts strictly in account priority order for matched items:
        # e.g. if CN has a matched song AND US has a matched song, CN wins!
        by_sf: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for s in playable_songs:
            by_sf[str(s.get("storefront") or "").upper()].append(s)

        for sf in sfs:
            sf_cands = by_sf.get(sf) or []
            if not sf_cands:
                continue
            d = decide_match(source_song, sf_cands, primary_storefront=primary_sf)
            if d.state == "matched":
                self._write_cache(cache_key, d)
                return d

        # Otherwise evaluate across all storefronts combined (for review / diff_artist candidates)
        decision = decide_match(source_song, playable_songs, primary_storefront=primary_sf)
        self._write_cache(cache_key, decision)
        return decision


def search_via_itunes_fallback(
    amp: AmpCatalogClient,
    itunes: ItunesSearchClient,
    *,
    query: str,
    storefront: str,
    lang: str,
    limit: int = 20,
    max_wait: float = 4.0,
) -> dict[str, list[dict[str, Any]]]:
    """Section VI fallback when Apple's /v1/catalog/*/search returns 429.

    Uses iTunes public search with highest priority and <=4s wait budget, then resolves
    to the requested storefront via ID + ISRC (and CN artist lookup if needed).
    Propagates iTunes / Apple catalog errors so callers know fallback was unavailable;
    returns empty lists only when the search genuinely yielded 0 songs.
    """
    target_sf = (storefront or "US").strip().upper()
    search_cc = "TW" if target_sf == "CN" else target_sf
    raw_hits = itunes.search_songs(
        query,
        search_cc,
        limit=max(10, min(25, int(limit))),
        priority=0,
        max_wait=max_wait,
    )

    norm_hits = [h for h in (_normalize_itunes_hit(r, search_cc) for r in raw_hits) if h]
    if not norm_hits:
        return {"artists": [], "albums": [], "songs": []}

    # Resolve song IDs into target_sf using ID -> ISRC (and CN artist fallback if target_sf == CN),
    # preserving iTunes's original relevance order (and preferring matching album when an ISRC spans albums).
    songs: list[dict[str, Any]] = []
    isrcs: list[str] = []
    artist_ids: list[str] = []
    hit_rank_by_id: dict[str, int] = {}
    hit_album_by_id: dict[str, str] = {}
    for rank, h in enumerate(norm_hits[:25]):
        sid = str(h["apple_song_id"])
        hit_rank_by_id.setdefault(sid, rank)
        hit_album_by_id.setdefault(sid, base_album(h.get("album")))
    ids = list(hit_rank_by_id.keys())

    resp = amp._get_json(
        f"/v1/catalog/{search_cc.lower()}/songs",
        {"ids": ",".join(ids), "include": "artists", "l": lang},
    )
    direct_by_id: dict[str, dict[str, Any]] = {}
    isrc_meta: dict[str, tuple[int, str]] = {}  # isrc -> (best_itunes_rank, orig_album_norm)
    items_by_id: dict[str, dict[str, Any]] = {}
    for item in resp.get("data") or []:
        if isinstance(item, dict) and item.get("id"):
            items_by_id[str(item["id"]).strip()] = item

    # Walk in original iTunes rank order so isrcs and artist_ids preserve relevance order
    for sid in ids:
        item = items_by_id.get(sid)
        if not item:
            continue
        norm = normalize_amp_song(item, search_cc, lang)
        if not norm:
            continue
        rank = hit_rank_by_id[sid]
        orig_alb = hit_album_by_id.get(sid) or base_album(norm.get("album"))
        code = clean_one_line(norm.get("isrc"), 32).upper()
        if code:
            if code not in isrc_meta:
                isrc_meta[code] = (rank, orig_alb)
                isrcs.append(code)
        rels = item.get("relationships") if isinstance(item.get("relationships"), dict) else {}
        art_data = ((rels.get("artists") or {}).get("data")) if isinstance(rels.get("artists"), dict) else []
        for a in art_data or []:
            if isinstance(a, dict) and str(a.get("id") or "").isdigit():
                aid = str(a["id"])
                if aid not in artist_ids:
                    artist_ids.append(aid)
        if search_cc == target_sf and _has_play_params(item):
            direct_by_id[sid] = norm

    if search_cc == target_sf and direct_by_id:
        songs = [direct_by_id[sid] for sid in ids if sid in direct_by_id]
    elif isrcs:
        by_isrc: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for i in range(0, len(isrcs), 20):
            batch = isrcs[i : i + 20]
            isrc_resp = amp._get_json(
                f"/v1/catalog/{target_sf.lower()}/songs",
                {"filter[isrc]": ",".join(batch), "extend": "artistUrl", "l": lang},
            )
            for item in isrc_resp.get("data") or []:
                if not isinstance(item, dict) or not _has_play_params(item):
                    continue
                norm = normalize_amp_song(item, target_sf, lang)
                if norm and norm.get("isrc"):
                    by_isrc[norm["isrc"].upper()].append(norm)

        seen_ids: set[str] = set()
        for code in isrcs:
            cands = by_isrc.get(code)
            if not cands:
                continue
            _rank, orig_alb = isrc_meta[code]

            def _album_pref(s: dict[str, Any]) -> tuple[int, int, str]:
                alb_norm = base_album(s.get("album"))
                same_alb = 0 if (orig_alb and alb_norm and alb_norm == orig_alb) else 1
                is_comp = 1 if is_various_artists(s.get("album_artist") or "") else 0
                rel = str(s.get("release_date") or "")[:10] or "9999-99-99"
                return (same_alb, is_comp, rel)

            cands_sorted = sorted(cands, key=_album_pref)
            for cand in cands_sorted:
                cid = str(cand["apple_song_id"])
                if cid not in seen_ids:
                    seen_ids.add(cid)
                    songs.append(cand)
                    break

    # CN fallback via artist songs when ISRC lookup returns nothing in CN
    if target_sf == "CN" and not songs and artist_ids:
        wanted_titles = {base_title(h["title"]) for h in norm_hits if h.get("title")}
        seen_ids = set()
        for aid in artist_ids[:2]:
            for offset in (0, 20):
                art_resp = amp._get_json(
                    f"/v1/catalog/cn/artists/{aid}/songs",
                    {"limit": "20", "offset": str(offset), "l": lang},
                )
                data = art_resp.get("data") if isinstance(art_resp.get("data"), list) else []
                for item in data:
                    if not isinstance(item, dict) or not _has_play_params(item):
                        continue
                    norm = normalize_amp_song(item, "CN", lang)
                    if not norm or norm["apple_song_id"] in seen_ids:
                        continue
                    if not wanted_titles or base_title(norm["title"]) in wanted_titles:
                        seen_ids.add(norm["apple_song_id"])
                        songs.append(norm)
                if not art_resp.get("next") or len(songs) >= limit:
                    break
            if len(songs) >= limit:
                break

    # Derive minimal artists & albums from resolved songs ("歌手/专辑能给就给，不能给则为空")
    artists_out: list[dict[str, Any]] = []
    albums_out: list[dict[str, Any]] = []
    seen_art: set[str] = set()
    seen_alb: set[str] = set()
    for s in songs:
        aid = str(s.get("artist_id") or "")
        if aid and aid.isdigit() and aid not in seen_art:
            seen_art.add(aid)
            artists_out.append(
                {
                    "artist_id": aid,
                    "name": s["artist"],
                    "genre": s.get("genre") or "",
                    "cover_url": s.get("cover_url") or "",
                    "storefront": target_sf,
                    "album_count": 0,
                    "bio": "",
                }
            )
        cid = str(s.get("album_id") or "")
        if cid and cid.isdigit() and cid not in seen_alb and s.get("album"):
            seen_alb.add(cid)
            albums_out.append(
                {
                    "album_id": cid,
                    "name": s["album"],
                    "artist_name": s.get("album_artist") or s["artist"],
                    "artist": s.get("album_artist") or s["artist"],
                    "artist_id": aid,
                    "release_date": s.get("release_date") or "",
                    "track_count": 0,
                    "audio_traits": s.get("audio_traits") or [],
                    "cover_url": s.get("cover_url") or "",
                    "url": s.get("view_url") or f"https://music.apple.com/{target_sf.lower()}/album/{cid}",
                    "storefront": target_sf,
                    "genre": s.get("genre") or "",
                }
            )

    return {
        "artists": artists_out[:limit],
        "albums": albums_out[:limit],
        "songs": songs[:limit],
    }
