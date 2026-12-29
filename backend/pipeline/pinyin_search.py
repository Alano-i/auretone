"""Pinyin initials & full-pinyin indexing, IME separator normalization, and relevance ranking for local search."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from typing import Sequence

from pypinyin import Style, lazy_pinyin, pinyin

_HAN_RUN_RE = re.compile(r"([\u3400-\u9fff\uf900-\ufaff]+)")
_NON_ALNUM_RE = re.compile(r"[^0-9a-z]+")
_LATIN_ALNUM_RE = re.compile(r"[0-9a-z]")
_WHITESPACE_RE = re.compile(r"\s+")
_IME_LATIN_QUERY_RE = re.compile(r"^[0-9A-Za-z\s'’.\-_]+$")
_ARTIST_SPLIT_RE = re.compile(r"\s*(?:[;；、,&]|(?<![A-Za-z])(?:feat\.?|ft\.?)(?![A-Za-z]))\s*", re.IGNORECASE)
_LIKE_ESCAPE_RE = re.compile(r"([\\%_])")
MAX_INITIAL_VARIANTS = 8
MAX_FULL_VARIANTS = 4
ScoreTuple = tuple[int, int, int]


@dataclass(frozen=True)
class PinyinKeys:
    compact_raw: str
    initials: str
    full: str
    alt_initials: tuple[str, ...]
    alt_full: tuple[str, ...] = ()

    @property
    def all_initials(self) -> tuple[str, ...]:
        return (self.initials, *self.alt_initials) if self.initials else self.alt_initials

    @property
    def all_full(self) -> tuple[str, ...]:
        return (self.full, *self.alt_full) if self.full else self.alt_full


@dataclass(frozen=True)
class SearchTerm:
    raw: str
    compact: str
    pinyin: str  # non-empty only when term is purely Latin/digit + IME separators


@dataclass(frozen=True)
class ParsedQuery:
    raw: str
    terms: tuple[SearchTerm, ...]
    # Coalesced version when adjacent single/multi-char IME Latin segments exist (e.g. "q h c" -> ("qhc",), "周杰伦 q h c" -> ("周杰伦", "qhc"))
    coalesced_terms: tuple[SearchTerm, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not self.terms


def _escape_like(val: str) -> str:
    return _LIKE_ESCAPE_RE.sub(r"\\\1", val)


def _normalize_text(raw: object) -> str:
    text = unicodedata.normalize("NFKC", str(raw or ""))
    text = text.replace("（", "(").replace("）", ")").replace("【", "[").replace("】", "]")
    return _WHITESPACE_RE.sub(" ", text).strip().casefold()


@lru_cache(maxsize=4096)
def _char_syllables(ch: str) -> tuple[str, ...]:
    """All distinct toneless pinyin syllables of a single Han character (bypasses phrase lock-in like 长相+思)."""
    raw = pinyin(ch, style=Style.NORMAL, heteronym=True)
    if not raw:
        return ()
    out: list[str] = []
    for s in raw[0]:
        clean = _NON_ALNUM_RE.sub("", (s or "").lower())
        if clean and clean not in out:
            out.append(clean)
    return tuple(out)


def _expand_variants(choice_lists: Sequence[Sequence[str]], cap: int) -> list[str]:
    prefixes = [""]
    for choices in choice_lists:
        if not choices:
            continue
        if len(prefixes) >= cap:
            prefixes = [p + choices[0] for p in prefixes]
            continue
        next_prefixes: list[str] = []
        for p in prefixes:
            for c in choices:
                cand = p + c
                if cand not in next_prefixes:
                    next_prefixes.append(cand)
                if len(next_prefixes) >= cap:
                    break
            if len(next_prefixes) >= cap:
                break
        prefixes = next_prefixes
    return prefixes


def _expand_han_segment(han_segment: str, primary_syllables: list[str]) -> tuple[list[str], list[str]]:
    """Expand polyphone initial and full-pinyin variants for a Han run using character-level heteronyms."""
    init_choices: list[list[str]] = []
    full_choices: list[list[str]] = []
    allow_full_hetero = len(han_segment) <= 6

    for idx, ch in enumerate(han_segment):
        prim_syl = primary_syllables[idx] if idx < len(primary_syllables) else ""
        char_syls = _char_syllables(ch)

        inits: list[str] = []
        if prim_syl[:1].isalnum():
            inits.append(prim_syl[:1])
        for s in char_syls:
            if s[:1].isalnum() and s[:1] not in inits:
                inits.append(s[:1])
        init_choices.append(inits)

        syls: list[str] = []
        if prim_syl:
            syls.append(prim_syl)
        if allow_full_hetero:
            for s in char_syls:
                if s not in syls:
                    syls.append(s)
        full_choices.append(syls)

    return (
        _expand_variants(init_choices, MAX_INITIAL_VARIANTS),
        _expand_variants(full_choices, MAX_FULL_VARIANTS),
    )


@lru_cache(maxsize=8192)
def pinyin_keys(text: str) -> PinyinKeys:
    """Compute (compact_raw, primary_initials, full_pinyin, extra_polyphone_initials, extra_full) for mixed text."""
    norm = _normalize_text(text)
    if not norm:
        return PinyinKeys("", "", "", (), ())
    compact_raw = _WHITESPACE_RE.sub("", norm)
    init_parts: list[str] = []
    full_parts: list[str] = []
    init_variants = [""]
    full_variants = [""]

    for part in _HAN_RUN_RE.split(norm):
        if not part:
            continue
        if _HAN_RUN_RE.fullmatch(part):
            syllables = [_NON_ALNUM_RE.sub("", s.lower()) for s in lazy_pinyin(part)]
            prim_init = "".join(s[:1] for s in syllables)
            prim_full = "".join(syllables)
            init_parts.append(prim_init)
            full_parts.append(prim_full)

            seg_inits, seg_fulls = _expand_han_segment(part, syllables)
            init_variants = _expand_variants([init_variants, seg_inits or [prim_init]], MAX_INITIAL_VARIANTS)
            full_variants = _expand_variants([full_variants, seg_fulls or [prim_full]], MAX_FULL_VARIANTS)
        else:
            plain = _NON_ALNUM_RE.sub("", part)
            if plain:
                init_parts.append(plain)
                full_parts.append(plain)
                init_variants = [pref + plain for pref in init_variants]
                full_variants = [pref + plain for pref in full_variants]

    primary_initials = "".join(init_parts)
    full_pinyin = "".join(full_parts)
    extra_inits = tuple(v for v in init_variants if v and v != primary_initials)
    extra_fulls = tuple(v for v in full_variants if v and v != full_pinyin)
    return PinyinKeys(compact_raw, primary_initials, full_pinyin, extra_inits, extra_fulls)


def track_secondary_fields(artist: str, album: str, album_artist: str) -> tuple[str, ...]:
    """Return secondary search fields of a track, splitting multi-artist strings identically for indexing and scoring."""
    out: list[str] = []
    for val in (artist, album, album_artist):
        if val and val not in out:
            out.append(val)
    if artist and _ARTIST_SPLIT_RE.search(artist):
        for piece in _ARTIST_SPLIT_RE.split(artist):
            clean = piece.strip()
            if clean and clean not in out:
                out.append(clean)
    return tuple(out)


def build_track_search_pinyin(title: str, artist: str, album: str, album_artist: str) -> str:
    """Build space-delimited lowercase pinyin search tokens stored in `tracks.search_pinyin`.

    Returns a single space sentinel `" "` when all fields contain only punctuation, so boot migration never re-scans it.
    """
    tokens: list[str] = []
    seen: set[str] = set()

    def _add(tok: str) -> None:
        if tok and tok not in seen:
            seen.add(tok)
            tokens.append(tok)

    for field_val in (title, *track_secondary_fields(artist, album, album_artist)):
        if not field_val:
            continue
        pk = pinyin_keys(field_val)
        for init in pk.all_initials:
            _add(init)
        for fl in pk.all_full:
            _add(fl)

    return f" {' '.join(tokens)} " if tokens else " "


def _coalesce_adjacent_pinyin_terms(terms: tuple[SearchTerm, ...]) -> tuple[SearchTerm, ...]:
    """Merge consecutive pure-pinyin tokens so space-separated IME input like 'q h c' or '周杰伦 q h c' matches '青花瓷'."""
    if len(terms) < 2:
        return ()
    merged: list[SearchTerm] = []
    changed = False
    i = 0
    while i < len(terms):
        if not terms[i].pinyin:
            merged.append(terms[i])
            i += 1
            continue
        j = i + 1
        while j < len(terms) and terms[j].pinyin:
            j += 1
        if j - i >= 2:
            joined = "".join(t.pinyin for t in terms[i:j])
            merged.append(SearchTerm(raw=joined, compact=joined, pinyin=joined))
            changed = True
        else:
            merged.append(terms[i])
        i = j
    return tuple(merged) if changed else ()


def parse_search_query(raw_query: str, *, strip_quotes: bool = False) -> ParsedQuery:
    cleaned = _normalize_text(raw_query)
    if strip_quotes:
        cleaned = cleaned.replace('"', " ").strip()
    if not cleaned:
        return ParsedQuery("", (), ())

    terms: list[SearchTerm] = []
    for piece in cleaned.split():
        compact = _WHITESPACE_RE.sub("", piece)
        py = _NON_ALNUM_RE.sub("", piece) if _IME_LATIN_QUERY_RE.fullmatch(piece) else ""
        if compact or py:
            terms.append(SearchTerm(raw=piece, compact=compact, pinyin=py))

    term_tuple = tuple(terms)
    coalesced = _coalesce_adjacent_pinyin_terms(term_tuple)
    return ParsedQuery(raw=cleaned, terms=term_tuple, coalesced_terms=coalesced)


def _is_whole_word_literal(raw_norm: str, compact_raw: str, term: SearchTerm) -> bool:
    """True when a literal hit is a full word: "iu" in "IU; SUGA" or "swift" in "Taylor Swift", but not in "Darius".

    A word prefix is not enough: "wo" means 我 far more often than an album called "World Tour".
    Han text has no word boundaries, so any literal hit that starts with a non-Latin character counts.
    """
    if compact_raw == term.compact or not _LATIN_ALNUM_RE.match(term.raw):
        return True
    return re.search(rf"(?<![0-9a-z]){re.escape(term.raw)}(?![0-9a-z])", raw_norm) is not None


def _match_single_field(pk: PinyinKeys, raw_norm: str, term: SearchTerm, *, is_primary: bool) -> int | None:
    """Return match rank (0..12, lower is better) for a single term against one field.

    Primary is the entity's own name (song title); secondary is the artist/album around it. A name the user typed out
    in full must beat a title whose pinyin merely happens to contain the same letters ("iu" -> IU, not 秋 "qiu"):

      0-2  primary literal: equal / prefix / contains
      3    secondary literal, whole word
      4    primary initials equal
      5    secondary initials or full pinyin equal ("she" -> S.H.E, "zjl" -> 周杰伦)
      6-7  primary initials: prefix / contains
      8-10 primary full pinyin: equal / prefix / contains
      11   secondary literal, part of a word
      12   secondary pinyin, partial
    """
    if not pk.compact_raw and not raw_norm:
        return None

    # 1) Direct literal match (Chinese characters, English words, punctuation like "don't")
    partial_literal = False
    if term.compact:
        if is_primary:
            if pk.compact_raw == term.compact:
                return 0
            if pk.compact_raw.startswith(term.compact) or raw_norm.startswith(term.raw):
                return 1
            if term.compact in pk.compact_raw or term.raw in raw_norm:
                return 2
        elif term.compact in pk.compact_raw or term.raw in raw_norm:
            # One Latin letter is an initial, not a name: only a field that is exactly that letter gets promoted
            if pk.compact_raw == term.compact or (
                len(term.pinyin) != 1 and _is_whole_word_literal(raw_norm, pk.compact_raw, term)
            ):
                return 3
            partial_literal = True

    # 2) Pinyin initials & full-pinyin match (also handles IME apostrophes like q'h'c -> qhc)
    py = term.pinyin
    if not py:
        return 11 if partial_literal else None

    if not is_primary:
        if len(py) > 1 and (py in pk.all_initials or py in pk.all_full):
            return 5
        if partial_literal:
            return 11
        if len(py) == 1:
            return 12 if any(init.startswith(py) for init in pk.all_initials) else None
        return 12 if any(py in key for key in (*pk.all_initials, *pk.all_full)) else None

    if len(py) == 1:
        # Single letter: match only start of initials to avoid noisy full-pinyin substring floods
        return 6 if any(init.startswith(py) for init in pk.all_initials) else None

    if any(init == py for init in pk.all_initials):
        return 4
    if any(init.startswith(py) for init in pk.all_initials):
        return 6
    if any(py in init for init in pk.all_initials):
        return 7
    if any(fl == py for fl in pk.all_full):
        return 8
    if any(fl.startswith(py) for fl in pk.all_full):
        return 9
    if any(py in fl for fl in pk.all_full):
        return 10
    return None


def score_entity_search(
    primary_text: str,
    secondary_texts: Sequence[str],
    parsed: ParsedQuery,
) -> ScoreTuple | None:
    """Score an artist/album/track against a ParsedQuery; returns None if unmatched, or (best_rank, sum_ranks, title_len)."""
    if parsed.is_empty:
        return (0, 0, 0)

    prim_norm = _normalize_text(primary_text)
    prim_pk = pinyin_keys(primary_text)
    sec_entries = [(_normalize_text(s), pinyin_keys(s)) for s in secondary_texts if s]
    prim_len = len(prim_pk.compact_raw)

    def _best_for_term(t: SearchTerm) -> int | None:
        best = _match_single_field(prim_pk, prim_norm, t, is_primary=True)
        for s_norm, s_pk in sec_entries:
            r = _match_single_field(s_pk, s_norm, t, is_primary=False)
            if r is not None and (best is None or r < best):
                best = r
        return best

    def _eval_term_group(group: Sequence[SearchTerm]) -> ScoreTuple | None:
        ranks: list[int] = []
        for t in group:
            r = _best_for_term(t)
            if r is None:
                return None
            ranks.append(r)
        return (min(ranks), sum(ranks), prim_len) if ranks else None

    best_score = _eval_term_group(parsed.terms)
    if parsed.coalesced_terms:
        alt_score = _eval_term_group(parsed.coalesced_terms)
        if alt_score is not None and (best_score is None or alt_score < best_score):
            best_score = alt_score

    return best_score


def _sql_clause_for_terms(terms: Sequence[SearchTerm]) -> tuple[str, list[str]]:
    text_cols = ("title", "title_norm", "artist", "album", "album_artist")
    clauses: list[str] = []
    args: list[str] = []
    for t in terms:
        or_parts: list[str] = []
        raw_pat = f"%{_escape_like(t.raw)}%"
        for col in text_cols:
            or_parts.append(f"{col} LIKE ? ESCAPE '\\'")
            args.append(raw_pat)
        if t.pinyin:
            or_parts.append("search_pinyin LIKE ? ESCAPE '\\'")
            if len(t.pinyin) == 1:
                args.append(f"% {_escape_like(t.pinyin)}%")
            else:
                args.append(f"%{_escape_like(t.pinyin)}%")
        clauses.append("(" + " OR ".join(or_parts) + ")")
    return " AND ".join(clauses), args


def build_track_sql_filter(
    raw_query: str,
    *,
    strip_quotes: bool = False,
) -> tuple[str, list[str], ParsedQuery]:
    """Build SQLite coarse WHERE clause & bound args for `tracks`, plus ParsedQuery for exact ranking."""
    parsed = parse_search_query(raw_query, strip_quotes=strip_quotes)
    if parsed.is_empty:
        return "1=1", [], parsed

    main_sql, main_args = _sql_clause_for_terms(parsed.terms)
    if parsed.coalesced_terms:
        coal_sql, coal_args = _sql_clause_for_terms(parsed.coalesced_terms)
        return f"(({main_sql}) OR ({coal_sql}))", [*main_args, *coal_args], parsed

    return main_sql, main_args, parsed
