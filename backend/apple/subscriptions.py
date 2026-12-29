"""Artist subscriptions, configurable category filtering, recording dedup, library reconciliation, and Apple Music URL parser."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from backend.apple.account_pool import AccountPool
from backend.apple.amp_client import AmpCatalogClient, AmpHttpError, parse_apple_music_url
from backend.apple.storefronts import STOREFRONT_COUNTRY_CODES, normalize_storefront
from backend.db import Database
from backend.pipeline.filters import (
    DEFAULT_FILTER_RULES,
    FILTER_CATEGORIES,
    artist_matches,
    classify_filter_categories,
    clean_one_line,
    normalize_title,
    ordered_filter_categories,
    track_version_flags,
)
from backend.workers.queue import JobQueueWorker


logger = logging.getLogger(__name__)

CURRENT_CATALOG_VERSION = 1
MAX_OVERRIDE_BATCH = 200
VALID_STOREFRONTS = frozenset(STOREFRONT_COUNTRY_CODES.values())
VALID_ITEM_STATES = frozenset({"pending", "queued", "imported", "skipped", "unavailable"})
STOREFRONT_CN_LABELS: dict[str, str] = {
    "US": "美区",
    "CN": "国区",
    "TW": "台区",
    "HK": "港区",
    "JP": "日区",
    "GB": "英区",
    "KR": "韩区",
    "SG": "新加坡区",
    "CA": "加区",
    "AU": "澳区",
}


def _storefront_cn_label(storefront: str) -> str:
    sf = normalize_storefront(storefront) or str(storefront or "").upper()
    return STOREFRONT_CN_LABELS.get(sf, f"{sf}区" if sf else "未知区")


def _storefront_from_ref_id(ref_id: object) -> str:
    parts = str(ref_id or "").strip().split(":")
    if len(parts) == 3 and parts[0].lower() == "am":
        return normalize_storefront(parts[1])
    return ""


class SubscriptionError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _validate_storefront(raw: str) -> str:
    text = str(raw or "").strip()
    if not text:
        return ""
    sf = normalize_storefront(text)
    if not sf or sf not in VALID_STOREFRONTS:
        raise SubscriptionError("invalid_storefront", f"不支持的区服代码：{text}", 400)
    return sf


def _resolve_filter_rules_from_row(sub: Any) -> dict[str, bool]:
    rules = dict(DEFAULT_FILTER_RULES)
    raw_json = str(sub["filter_rules_json"] or "").strip() if "filter_rules_json" in sub.keys() else ""
    if raw_json:
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict):
                for key in FILTER_CATEGORIES:
                    if key in parsed and isinstance(parsed[key], bool):
                        rules[key] = parsed[key]
        except Exception:
            pass
    # Legacy columns remain canonical for the three historic toggles so upgraded/rolled-back rows never contradict.
    rules["single"] = bool(sub["include_singles"])
    rules["ost"] = not bool(sub["skip_soundtracks"])
    rules["other_artist"] = not bool(sub["artist_match_only"])
    return rules


def _merge_and_validate_filter_rules(
    base: dict[str, bool],
    *,
    filter_rules: dict[str, Any] | None = None,
    include_singles: bool | None = None,
    skip_soundtracks: bool | None = None,
    artist_match_only: bool | None = None,
) -> dict[str, bool]:
    if filter_rules is not None:
        if not isinstance(filter_rules, dict):
            raise SubscriptionError("invalid_filter_rules", "过滤规则必须为对象", 400)
        for key, val in filter_rules.items():
            if key not in FILTER_CATEGORIES:
                raise SubscriptionError("invalid_filter_rules", f"未知的过滤种类：{key}", 400)
            if not isinstance(val, bool):
                raise SubscriptionError("invalid_filter_rules", f"过滤开关必须为布尔值：{key}", 400)
        if "single" in filter_rules and include_singles is not None and filter_rules["single"] != bool(include_singles):
            raise SubscriptionError("conflicting_filter_rules", "filter_rules.single 与 include_singles 冲突", 400)
        if "ost" in filter_rules and skip_soundtracks is not None and filter_rules["ost"] != (not bool(skip_soundtracks)):
            raise SubscriptionError("conflicting_filter_rules", "filter_rules.ost 与 skip_soundtracks 冲突", 400)
        if (
            "other_artist" in filter_rules
            and artist_match_only is not None
            and filter_rules["other_artist"] != (not bool(artist_match_only))
        ):
            raise SubscriptionError("conflicting_filter_rules", "filter_rules.other_artist 与 artist_match_only 冲突", 400)

    out = dict(base)
    if filter_rules is not None:
        for key, val in filter_rules.items():
            out[key] = val
    if include_singles is not None:
        out["single"] = bool(include_singles)
    if skip_soundtracks is not None:
        out["ost"] = not bool(skip_soundtracks)
    if artist_match_only is not None:
        out["other_artist"] = not bool(artist_match_only)
    return {k: bool(out[k]) for k in FILTER_CATEGORIES}


def _legacy_columns_from_rules(rules: dict[str, bool]) -> tuple[int, int, int, str]:
    inc_singles = 1 if rules["single"] else 0
    skip_ost = 0 if rules["ost"] else 1
    artist_only = 0 if rules["other_artist"] else 1
    encoded = json.dumps({k: bool(rules[k]) for k in FILTER_CATEGORIES}, ensure_ascii=False)
    return inc_singles, skip_ost, artist_only, encoded


def _parse_cats_json(raw: Any) -> list[str]:
    try:
        parsed = json.loads(raw or "[]")
        if isinstance(parsed, list):
            return ordered_filter_categories([str(x) for x in parsed])
    except Exception:
        pass
    return []


def _dedup_key(row: Any) -> tuple[str, ...]:
    isrc = clean_one_line(row["isrc"], 32).upper()
    if isrc:
        return ("isrc", isrc)
    return ("ta", normalize_title(row["title"]), normalize_title(row["album"]))


def _recording_keys(
    *,
    apple_song_id: object,
    isrc: object,
    title: object,
    album: object,
    artist: object,
    sub_artist_name: str,
) -> list[tuple[Any, ...]]:
    """Same-recording keys shared across storefronts: Apple song ID, ISRC, or (title_norm, track_version_flags) for this artist."""
    keys: list[tuple[Any, ...]] = []
    sid = clean_one_line(apple_song_id, 32)
    if sid:
        keys.append(("id", sid))
    code = clean_one_line(isrc, 32).upper()
    if code:
        keys.append(("isrc", code))
    tnorm = normalize_title(title)
    art_str = str(artist or "")
    if tnorm and art_str.strip() and artist_matches(sub_artist_name, art_str):
        flags = track_version_flags(str(title or ""), str(album or ""))
        keys.append(("tv", tnorm, flags))
    return keys


class _RecordingCoverageIndex:
    """Tracks filter_categories sets of recorded tracks in a subscription for subset-based cross-region coverage."""

    def __init__(self) -> None:
        self._by_key: dict[tuple[Any, ...], list[set[str]]] = {}

    def add(self, keys: list[tuple[Any, ...]], cats: set[str]) -> None:
        cat_copy = set(cats)
        for k in keys:
            self._by_key.setdefault(k, []).append(cat_copy)

    def is_covered(self, keys: list[tuple[Any, ...]], cand_cats: set[str]) -> bool:
        """Return True iff an existing same-recording item has filter_categories <= cand_cats."""
        for k in keys:
            for existing_cats in self._by_key.get(k, ()):
                if existing_cats <= cand_cats:
                    return True
        return False


def _dedup_rank(
    entry: dict[str, Any],
    storefront_order: list[str] | None = None,
) -> tuple[int, int, int, int, int, str, str]:
    """Lower tuple wins recording deduplication: primary region > supplement, then studio > single > compilation > non-studio, then earlier release."""
    row = entry["row"]
    cat_set = set(entry["cats"])
    is_comp = bool(row["is_compilation"])
    is_single = bool(row["is_single"])
    if is_comp:
        album_tier = 2
    elif is_single:
        album_tier = 1
    else:
        album_tier = 0
    if cat_set & {"live", "remix", "demo", "instrumental", "other_artist"}:
        kind_tier = 2
    elif "ost" in cat_set:
        kind_tier = 1
    else:
        kind_tier = 0
    non_studio_penalty = 1 if kind_tier == 2 else 0
    region_tier = 0
    if storefront_order:
        sf = _storefront_from_ref_id(entry["ref_id"])
        try:
            region_tier = storefront_order.index(sf)
        except ValueError:
            region_tier = len(storefront_order)
    rel = str(row["release_date"] or "")
    return (region_tier, non_studio_penalty, album_tier, kind_tier, 0 if rel else 1, rel, entry["ref_id"])


def _subscription_recording_groups(
    rows: list[Any], sub_name: str
) -> list[list[Any]]:
    """Group subscription_items rows belonging to the same recording via union-find (identical to _prune_and_reconcile)."""
    if not rows:
        return []
    parent = list(range(len(rows)))

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            parent[rb] = ra

    by_base_key: dict[tuple[Any, ...], int] = {}
    by_song_id: dict[str, int] = {}
    by_tv_key: dict[tuple[Any, ...], list[int]] = {}
    for idx, r in enumerate(rows):
        bk = _dedup_key(r)
        if bk in by_base_key:
            _union(by_base_key[bk], idx)
        else:
            by_base_key[bk] = idx
        sid = clean_one_line(r["apple_song_id"], 32)
        if sid:
            if sid in by_song_id:
                _union(by_song_id[sid], idx)
            else:
                by_song_id[sid] = idx
        tnorm = normalize_title(r["title"])
        art_str = str(r["artist"] or "")
        if tnorm and art_str.strip() and artist_matches(sub_name, art_str):
            tvk = (tnorm, track_version_flags(str(r["title"] or ""), str(r["album"] or "")))
            by_tv_key.setdefault(tvk, []).append(idx)

    for idxs in by_tv_key.values():
        if len(idxs) > 1:
            sfs = {_storefront_from_ref_id(str(rows[i]["ref_id"])) for i in idxs} - {""}
            if len(sfs) > 1:
                first = idxs[0]
                for other in idxs[1:]:
                    _union(first, other)

    groups: dict[int, list[Any]] = {}
    for idx, r in enumerate(rows):
        groups.setdefault(_find(idx), []).append(r)
    return list(groups.values())


def _item_matches_recording(r: Any, sub_name: str, target: dict[str, Any]) -> bool:
    """Return True if subscription_items row ``r`` refers to the same recording as ``target``."""
    t_isrc = clean_one_line(target.get("isrc"), 32).upper()
    r_isrc = clean_one_line(r["isrc"], 32).upper()
    if t_isrc and r_isrc and t_isrc == r_isrc:
        return True
    t_sid = clean_one_line(target.get("apple_song_id") or target.get("track_id"), 32)
    r_sid = clean_one_line(r["apple_song_id"], 32)
    if t_sid and r_sid and t_sid == r_sid:
        return True
    t_title_raw = str(target.get("title") or "")
    t_album_raw = clean_one_line(target.get("album"), 300)
    t_tnorm = normalize_title(t_title_raw)
    r_tnorm = normalize_title(r["title"])
    if not (t_tnorm and r_tnorm and t_tnorm == r_tnorm):
        return False
    if track_version_flags(t_title_raw, t_album_raw) != track_version_flags(str(r["title"] or ""), str(r["album"] or "")):
        return False
    t_artists = [str(target.get("album_artist") or ""), str(target.get("artist") or "")]
    r_artist = str(r["artist"] or "")
    return any(
        ta.strip() and (artist_matches(ta, r_artist) or (sub_name and artist_matches(ta, sub_name)))
        for ta in t_artists
    )


def is_recording_in_subscriptions(db: Database, target: dict[str, Any]) -> bool:
    """Return True if ``target`` matches any existing subscription item."""
    with db.read() as conn:
        sub_map = {str(r["artist_id"]): str(r["name"] or "") for r in conn.execute("SELECT artist_id, name FROM subscriptions").fetchall()}
        if not sub_map:
            return False
        rows = conn.execute(
            "SELECT artist_id, ref_id, apple_song_id, isrc, title, artist, album FROM subscription_items"
        ).fetchall()
    return any(_item_matches_recording(r, sub_map.get(str(r["artist_id"]), ""), target) for r in rows)


def mark_subscription_recording_skipped(db: Database, target: dict[str, Any]) -> list[str]:
    """Set ``manual_override='skip'`` and ``state='skipped'`` on ALL subscription items in ``target``'s recording group.

    Returns the list of affected ``artist_id``s.
    """
    with db.read() as conn:
        sub_map = {str(r["artist_id"]): str(r["name"] or "") for r in conn.execute("SELECT artist_id, name FROM subscriptions").fetchall()}
        if not sub_map:
            return []
        all_rows = conn.execute(
            "SELECT artist_id, ref_id, apple_song_id, isrc, title, artist, album, manual_override, state FROM subscription_items"
        ).fetchall()

    by_artist: dict[str, list[Any]] = {}
    for r in all_rows:
        by_artist.setdefault(str(r["artist_id"]), []).append(r)

    to_skip: list[tuple[str, str]] = []
    affected_artists: set[str] = set()
    for aid, rows in by_artist.items():
        sub_name = sub_map.get(aid, "")
        for group in _subscription_recording_groups(rows, sub_name):
            if any(_item_matches_recording(r, sub_name, target) for r in group):
                affected_artists.add(aid)
                for r in group:
                    to_skip.append((aid, str(r["ref_id"])))

    if not to_skip:
        return []
    now = int(time.time())
    with db.write() as conn:
        conn.executemany(
            """
            UPDATE subscription_items
            SET manual_override = 'skip', state = 'skipped', is_duplicate = 0, duplicate_of = '', updated_at = ?
            WHERE artist_id = ? AND ref_id = ?
            """,
            [(now, aid, ref_id) for aid, ref_id in to_skip],
        )
    return sorted(affected_artists)


def clear_subscription_recording_skips(db: Database, targets: list[dict[str, Any]]) -> list[str]:
    """Clear ``manual_override='skip'`` on ALL subscription items in the recording groups of ``targets``.

    Only artists that have skipped items are loaded, and their items are grouped once for the whole batch, so that
    importing a long playlist does not pay for the subscriptions once per song. Returns the affected ``artist_id``s.
    """
    if not targets:
        return []
    with db.read() as conn:
        sub_map = {
            str(r["artist_id"]): str(r["name"] or "")
            for r in conn.execute(
                """
                SELECT artist_id, name FROM subscriptions
                WHERE artist_id IN (SELECT artist_id FROM subscription_items WHERE manual_override = 'skip')
                """
            ).fetchall()
        }
        rows_by_artist = {
            aid: conn.execute(
                "SELECT artist_id, ref_id, apple_song_id, isrc, title, artist, album, manual_override, state "
                "FROM subscription_items WHERE artist_id = ?",
                (aid,),
            ).fetchall()
            for aid in sub_map
        }

    to_clear: list[tuple[str, str]] = []
    affected_artists: set[str] = set()
    for aid, rows in rows_by_artist.items():
        sub_name = sub_map[aid]
        for group in _subscription_recording_groups(rows, sub_name):
            skipped = [r for r in group if str(r["manual_override"] or "") == "skip"]
            if skipped and any(_item_matches_recording(r, sub_name, t) for t in targets for r in group):
                affected_artists.add(aid)
                to_clear.extend((aid, str(r["ref_id"])) for r in skipped)

    if not to_clear:
        return []
    now = int(time.time())
    with db.write() as conn:
        conn.executemany(
            """
            UPDATE subscription_items
            SET manual_override = '', updated_at = ?
            WHERE artist_id = ? AND ref_id = ? AND manual_override = 'skip'
            """,
            [(now, aid, ref_id) for aid, ref_id in to_clear],
        )
    return sorted(affected_artists)


class SubscriptionService:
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

    def _effective_lang(self) -> str:
        return str(self.queue.current_settings().get("metadata_lang") or "zh-Hans-CN")

    def _target_storefronts(self, preferred: str = "") -> list[str]:
        sf = normalize_storefront(preferred)
        if sf:
            return [sf]
        return self.pool.subscription_storefronts()

    def _effective_storefront(self, preferred: str = "") -> str:
        return self._target_storefronts(preferred)[0]

    def _prune_and_reconcile(self, artist_id: str | None = None) -> int:
        """Bidirectionally re-evaluate all subscription item states, filter categories, and recording dedup.

        - Local library matches stay `imported` (never flipped back to `skipped` by rule toggles).
        - Already `queued` items stay `queued` regardless of rule toggles (unless now in local library).
        - `pending` <-> `skipped` transitions work both ways when rules or manual overrides change.
        - Recording deduplication runs only among eligible items, preferring studio album > single > compilation,
          then primary storefront > supplement storefront, then earlier release date.
        """
        with self.db.read() as conn:
            if artist_id:
                sub_rows = conn.execute("SELECT * FROM subscriptions WHERE artist_id = ?", (artist_id,)).fetchall()
                item_rows = conn.execute("SELECT * FROM subscription_items WHERE artist_id = ?", (artist_id,)).fetchall()
            else:
                sub_rows = conn.execute("SELECT * FROM subscriptions").fetchall()
                item_rows = conn.execute("SELECT * FROM subscription_items").fetchall()

        if not item_rows:
            return 0

        sub_map: dict[str, tuple[str, dict[str, bool], str]] = {
            str(r["artist_id"]): (
                str(r["name"] or ""),
                _resolve_filter_rules_from_row(r),
                normalize_storefront(r["preferred_storefront"]),
            )
            for r in sub_rows
        }
        items_by_artist: dict[str, list[Any]] = {}
        for r in item_rows:
            items_by_artist.setdefault(str(r["artist_id"]), []).append(r)

        in_library = self.queue.library_matcher()
        updates: list[tuple[str, str, int, str, str, str]] = []

        for aid, rows in items_by_artist.items():
            sub_name, rules, sub_pref = sub_map.get(aid, ("", dict(DEFAULT_FILTER_RULES), ""))
            sf_order = self._target_storefronts(sub_pref)

            entry_list: list[dict[str, Any]] = []
            for r in rows:
                cats = ordered_filter_categories(
                    classify_filter_categories(
                        title=str(r["title"] or ""),
                        album=str(r["album"] or ""),
                        artist=str(r["artist"] or ""),
                        sub_artist_name=sub_name,
                        is_single=bool(r["is_single"]),
                        is_compilation=bool(r["is_compilation"]),
                    )
                )
                blocking = [c for c in cats if not rules.get(c, False)]
                override = str(r["manual_override"] or "")
                if override not in ("allow", "skip"):
                    override = ""
                eligible = True if override == "allow" else (False if override == "skip" else len(blocking) == 0)
                state = str(r["state"] or "pending")
                exists = in_library(
                    {
                        "isrc": r["isrc"],
                        "apple_song_id": r["apple_song_id"],
                        "title": r["title"],
                        "artist": r["artist"],
                        "album_artist": sub_name or r["artist"],
                        "album": r["album"],
                        "duration_ms": r["duration_ms"],
                    }
                )
                ref_id = str(r["ref_id"])
                entry_list.append(
                    {
                        "row": r,
                        "ref_id": ref_id,
                        "storefront": _storefront_from_ref_id(ref_id),
                        "cats": cats,
                        "cats_json": json.dumps(cats, ensure_ascii=False),
                        "eligible": eligible,
                        "in_lib": exists,
                        "is_queued": state == "queued",
                        "is_imported": state == "imported",
                        "is_unavail": state == "unavailable",
                    }
                )

            # Group same recordings via union-find:
            # - Always unify by _dedup_key (ISRC or title+album) and Apple song ID.
            # - Across different storefronts, also unify by (normalized title, track_version_flags) for this artist.
            parent = list(range(len(entry_list)))

            def _find(x: int) -> int:
                while parent[x] != x:
                    parent[x] = parent[parent[x]]
                    x = parent[x]
                return x

            def _union(a: int, b: int) -> None:
                ra, rb = _find(a), _find(b)
                if ra != rb:
                    parent[rb] = ra

            by_base_key: dict[tuple[Any, ...], int] = {}
            by_song_id: dict[str, int] = {}
            by_tv_key: dict[tuple[Any, ...], list[int]] = {}
            for idx, entry in enumerate(entry_list):
                r = entry["row"]
                bk = _dedup_key(r)
                if bk in by_base_key:
                    _union(by_base_key[bk], idx)
                else:
                    by_base_key[bk] = idx
                sid = clean_one_line(r["apple_song_id"], 32)
                if sid:
                    if sid in by_song_id:
                        _union(by_song_id[sid], idx)
                    else:
                        by_song_id[sid] = idx
                tnorm = normalize_title(r["title"])
                art_str = str(r["artist"] or "")
                if tnorm and art_str.strip() and artist_matches(sub_name, art_str):
                    tvk = (tnorm, track_version_flags(str(r["title"] or ""), str(r["album"] or "")))
                    by_tv_key.setdefault(tvk, []).append(idx)

            for idxs in by_tv_key.values():
                if len(idxs) > 1:
                    sfs = {entry_list[i]["storefront"] for i in idxs if entry_list[i]["storefront"]}
                    if len(sfs) > 1:
                        first = idxs[0]
                        for other in idxs[1:]:
                            _union(first, other)

            groups: dict[int, list[dict[str, Any]]] = {}
            for idx, entry in enumerate(entry_list):
                groups.setdefault(_find(idx), []).append(entry)

            rank_key = lambda e: _dedup_rank(e, sf_order)

            for entries in groups.values():
                in_lib_entries = [e for e in entries if e["in_lib"]]
                queued_entries = [e for e in entries if e["is_queued"]]
                eligible_entries = [e for e in entries if e["eligible"] and not e["is_queued"]]

                resolved: dict[str, tuple[str, int, str]] = {}

                if in_lib_entries:
                    def _lib_winner_key(e: dict[str, Any]) -> tuple[Any, ...]:
                        rank = rank_key(e)
                        return (0 if e["is_imported"] else 1, rank[0], 0 if (e["eligible"] or e["is_queued"]) else 1, rank[1:])

                    winner = min(in_lib_entries, key=_lib_winner_key)
                    resolved[winner["ref_id"]] = ("imported", 0, "")
                    for e in entries:
                        if e["ref_id"] == winner["ref_id"]:
                            continue
                        if e["is_queued"] and not e["in_lib"]:
                            resolved[e["ref_id"]] = ("queued", 0, "")
                        elif e["eligible"]:
                            resolved[e["ref_id"]] = ("skipped", 1, winner["ref_id"])
                        else:
                            resolved[e["ref_id"]] = ("skipped", 0, "")
                elif queued_entries:
                    q_winner = min(queued_entries, key=rank_key)
                    for e in queued_entries:
                        resolved[e["ref_id"]] = ("queued", 0, "")
                    for e in entries:
                        if e["ref_id"] in resolved:
                            continue
                        if e["eligible"]:
                            resolved[e["ref_id"]] = ("skipped", 1, q_winner["ref_id"])
                        else:
                            resolved[e["ref_id"]] = ("skipped", 0, "")
                elif eligible_entries:
                    winner = min(eligible_entries, key=rank_key)
                    w_state = "unavailable" if winner["is_unavail"] else "pending"
                    resolved[winner["ref_id"]] = (w_state, 0, "")
                    for e in entries:
                        if e["ref_id"] == winner["ref_id"]:
                            continue
                        if e["eligible"]:
                            resolved[e["ref_id"]] = ("skipped", 1, winner["ref_id"])
                        else:
                            resolved[e["ref_id"]] = ("skipped", 0, "")
                else:
                    for e in entries:
                        resolved[e["ref_id"]] = ("skipped", 0, "")

                for e in entries:
                    r = e["row"]
                    new_state, new_dup, new_dup_of = resolved[e["ref_id"]]
                    if (
                        new_state != str(r["state"])
                        or e["cats_json"] != str(r["filter_categories_json"] or "[]")
                        or new_dup != int(r["is_duplicate"] or 0)
                        or new_dup_of != str(r["duplicate_of"] or "")
                    ):
                        updates.append((new_state, e["cats_json"], new_dup, new_dup_of, aid, e["ref_id"]))

        if not updates:
            return 0
        now = int(time.time())
        with self.db.write() as conn:
            for new_state, cats_json, new_dup, new_dup_of, upd_aid, ref_id in updates:
                conn.execute(
                    """
                    UPDATE subscription_items
                    SET state = ?, filter_categories_json = ?, is_duplicate = ?, duplicate_of = ?, updated_at = ?
                    WHERE artist_id = ? AND ref_id = ?
                    """,
                    (new_state, cats_json, new_dup, new_dup_of, now, upd_aid, ref_id),
                )
        return len(updates)

    def _format_subscription(self, conn: Any, sub: Any) -> dict[str, Any]:
        aid = str(sub["artist_id"])
        sub_pref = normalize_storefront(sub["preferred_storefront"])
        target_sfs = self._target_storefronts(sub_pref)
        rules = _resolve_filter_rules_from_row(sub)
        rows = conn.execute(
            "SELECT ref_id, state, filter_categories_json, manual_override, is_duplicate FROM subscription_items WHERE artist_id = ?",
            (aid,),
        ).fetchall()

        present_sfs = {_storefront_from_ref_id(r["ref_id"]) for r in rows} - {""}
        effective_primary_sf = sub_pref or next((sf for sf in target_sfs if sf in present_sfs), target_sfs[0])

        state_counts: dict[str, int] = {}
        filtered_counts: dict[str, int] = {k: 0 for k in FILTER_CATEGORIES}
        filtered_counts["manual_skip"] = 0
        filtered_counts["duplicate"] = 0
        category_counts: dict[str, int] = {k: 0 for k in FILTER_CATEGORIES}
        supplement_total = 0
        supplement_counts: dict[str, int] = {}

        for r in rows:
            st = str(r["state"] or "pending")
            state_counts[st] = state_counts.get(st, 0) + 1
            cats = _parse_cats_json(r["filter_categories_json"])
            for c in cats:
                category_counts[c] += 1
            if st == "skipped":
                if int(r["is_duplicate"] or 0):
                    filtered_counts["duplicate"] += 1
                elif str(r["manual_override"] or "") == "skip":
                    filtered_counts["manual_skip"] += 1
                else:
                    blocking = [c for c in cats if not rules.get(c, False)]
                    for c in blocking:
                        filtered_counts[c] += 1
            elif not sub_pref:
                item_sf = _storefront_from_ref_id(r["ref_id"])
                if item_sf and item_sf != effective_primary_sf:
                    supplement_total += 1
                    supplement_counts[item_sf] = supplement_counts.get(item_sf, 0) + 1

        skipped = int(state_counts.get("skipped", 0))
        total = sum(int(v) for k, v in state_counts.items() if k != "skipped")
        catalog_version = int(sub["catalog_version"] or 0) if "catalog_version" in sub.keys() else 0
        sync_warning = str(sub["sync_warning"] or "") if "sync_warning" in sub.keys() else ""

        return {
            "artist_id": aid,
            "name": sub["name"],
            "preferred_storefront": sub["preferred_storefront"],
            "storefronts": target_sfs,
            "supplement_total": supplement_total,
            "supplement_counts": supplement_counts,
            "include_singles": bool(rules["single"]),
            "skip_soundtracks": not bool(rules["ost"]),
            "artist_match_only": not bool(rules["other_artist"]),
            "filter_rules": rules,
            "filtered_counts": filtered_counts,
            "category_counts": category_counts,
            "enabled": bool(sub["enabled"]),
            "last_sync_at": int(sub["last_sync_at"] or 0),
            "last_error": sub["last_error"] or "",
            "sync_warning": sync_warning,
            "catalog_version": catalog_version,
            "needs_backfill": catalog_version < CURRENT_CATALOG_VERSION,
            "total": total,
            "pending": int(state_counts.get("pending", 0)),
            "queued": int(state_counts.get("queued", 0)),
            "imported": int(state_counts.get("imported", 0)),
            "skipped": skipped,
            "duplicates": filtered_counts["duplicate"],
            "unavailable": int(state_counts.get("unavailable", 0)),
        }

    def _get_subscription_summary(self, artist_id: str) -> dict[str, Any]:
        with self.db.read() as conn:
            sub = conn.execute("SELECT * FROM subscriptions WHERE artist_id = ?", (artist_id,)).fetchone()
            if not sub:
                return {"artist_id": artist_id}
            return self._format_subscription(conn, sub)

    def list_subscriptions(self) -> list[dict[str, Any]]:
        self._prune_and_reconcile()
        with self.db.read() as conn:
            subs = conn.execute("SELECT * FROM subscriptions ORDER BY created_at DESC").fetchall()
            return [self._format_subscription(conn, sub) for sub in subs]

    def add_subscription(
        self,
        artist_id: str,
        *,
        name: str = "",
        preferred_storefront: str = "",
        include_singles: bool | None = None,
        skip_soundtracks: bool | None = None,
        artist_match_only: bool | None = None,
        filter_rules: dict[str, Any] | None = None,
        sync_now: bool = True,
    ) -> dict[str, Any]:
        aid = re.sub(r"\D", "", str(artist_id or ""))
        if not aid or len(aid) > 18:
            raise SubscriptionError("invalid_artist_id", "无效的 Apple Music 歌手 ID")
        sf = _validate_storefront(preferred_storefront)
        rules = _merge_and_validate_filter_rules(
            dict(DEFAULT_FILTER_RULES),
            filter_rules=filter_rules,
            include_singles=include_singles,
            skip_soundtracks=skip_soundtracks,
            artist_match_only=artist_match_only,
        )
        inc_singles, skip_ost, artist_only, rules_json = _legacy_columns_from_rules(rules)

        lang = self._effective_lang()
        clean_name = clean_one_line(name, 200)
        if not clean_name:
            target_sfs = self._target_storefronts(sf)
            for idx, region_sf in enumerate(target_sfs):
                try:
                    det = self.amp.artist_detail(aid, region_sf, lang)
                except AmpHttpError as exc:
                    if exc.status == 404 or idx > 0:
                        continue
                    raise
                except Exception:
                    if idx > 0:
                        continue
                    raise
                if det and det.get("name"):
                    clean_name = clean_one_line(det["name"], 200)
                    break
            clean_name = clean_name or aid
        now = int(time.time())
        with self.db.write() as conn:
            conn.execute(
                """
                INSERT INTO subscriptions (
                    artist_id, name, preferred_storefront, include_singles,
                    skip_soundtracks, artist_match_only, filter_rules_json, catalog_version,
                    enabled, last_sync_at, last_error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 1, 0, '', ?, ?)
                ON CONFLICT(artist_id) DO UPDATE SET
                    name = excluded.name,
                    preferred_storefront = excluded.preferred_storefront,
                    include_singles = excluded.include_singles,
                    skip_soundtracks = excluded.skip_soundtracks,
                    artist_match_only = excluded.artist_match_only,
                    filter_rules_json = excluded.filter_rules_json,
                    enabled = 1,
                    updated_at = excluded.updated_at
                """,
                (
                    aid,
                    clean_name,
                    sf,
                    inc_singles,
                    skip_ost,
                    artist_only,
                    rules_json,
                    now,
                    now,
                ),
            )
        if sync_now:
            return self.sync_subscription(aid, force=False)
        summary = self._get_subscription_summary(aid)
        summary["synced"] = False
        return summary

    def _fetch_catalog_for_artist(
        self,
        artist_id: str,
        storefront: str,
        lang: str,
        *,
        already_synced: set[str] | None = None,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, list[dict[str, Any]]], int]:
        try:
            albums = self.amp.artist_albums(artist_id, storefront, lang, limit=200)
        except AmpHttpError as exc:
            if exc.status == 404:
                return [], [], {}, 0
            raise
        all_albums: list[dict[str, Any]] = []
        seen_aids: set[str] = set()
        for alb in albums:
            cid = str(alb.get("album_id") or "").strip()
            aname = clean_one_line(alb.get("name"), 300)
            if not cid or cid in seen_aids or not aname:
                continue
            seen_aids.add(cid)
            all_albums.append(alb)

        synced_set = already_synced or set()
        to_fetch = [a for a in all_albums if str(a["album_id"]) not in synced_set]
        fetched: dict[str, list[dict[str, Any]]] = {}
        failed_count = 0
        if to_fetch:
            with ThreadPoolExecutor(max_workers=min(6, len(to_fetch))) as pool:
                futs = {
                    pool.submit(self.amp.album_tracks, str(a["album_id"]), storefront, lang): str(a["album_id"])
                    for a in to_fetch
                }
                for fut, cid in futs.items():
                    try:
                        fetched[cid] = fut.result()
                    except Exception as exc:
                        failed_count += 1
                        logger.warning("Failed to fetch tracks for album %s (%s): %s", cid, storefront, exc)
        return all_albums, to_fetch, fetched, failed_count

    def _fetch_multi_region_catalog(
        self,
        artist_id: str,
        target_storefronts: list[str],
        lang: str,
        *,
        synced_by_region: dict[str, set[str]] | None = None,
        existing_storefronts: set[str] | None = None,
    ) -> dict[str, Any]:
        """Fetch catalog serially across regions (max 6 concurrent album track requests inside each region).

        - If the primary storefront (index 0) fails with a network/HTTP error, raise immediately.
        - If a primary storefront returns 404/empty while this subscription already has items from it, treat as a
          transient failure and raise SubscriptionError instead of promoting a supplement region.
        - Only when no items exist from the primary storefront may the first non-empty later region act as primary.
        - If the effective primary has any failed album fetches (failed_count > 0), defer supplement regions to the
          next sync so missing primary tracks are never shadowed by supplement copies.
        - If a supplement region fails (network error or album track errors), record a clear warning and continue
          so the primary result still commits and existing supplement items are never cleared.
        - A supplement region returning 404/empty is normal and produces no warning.
        """
        synced_map = synced_by_region or {}
        existing_sfs = {normalize_storefront(sf) for sf in (existing_storefronts or set())} - {""}
        effective_primary: str | None = None
        primary_data: dict[str, Any] | None = None
        supplements: list[dict[str, Any]] = []
        failed_supplements: set[str] = set()
        warnings: list[str] = []

        for idx, sf in enumerate(target_storefronts):
            already = synced_map.get(sf, set())
            try:
                all_albums, to_fetch, fetched, failed_count = self._fetch_catalog_for_artist(
                    artist_id, sf, lang, already_synced=already
                )
            except Exception as exc:
                if idx == 0:
                    raise
                failed_supplements.add(sf)
                label = _storefront_cn_label(sf)
                msg = (
                    f"{label}目录读取失败，本次只同步了主区"
                    if len(target_storefronts) == 2
                    else f"{label}目录读取失败，下次同步将自动重试"
                )
                warnings.append(msg)
                logger.warning("Supplement storefront %s failed for artist %s: %s", sf, artist_id, exc)
                continue

            if not all_albums:
                if effective_primary is None and sf in existing_sfs:
                    raise SubscriptionError(
                        "primary_catalog_empty",
                        f"主区（{_storefront_cn_label(sf)}）未返回该歌手的专辑，但当前订阅已有主区曲目，已保留原有列表",
                        502,
                    )
                continue

            if effective_primary is None:
                effective_primary = sf
                primary_data = {
                    "storefront": sf,
                    "all_albums": all_albums,
                    "to_fetch": to_fetch,
                    "fetched": fetched,
                    "failed_count": failed_count,
                }
                if failed_count > 0 and idx < len(target_storefronts) - 1:
                    warnings.append(f"主区有 {failed_count} 张专辑没读到，补充区留到下次")
                    logger.warning(
                        "Primary storefront %s had %d failed album(s) for artist %s; deferring supplements",
                        sf,
                        failed_count,
                        artist_id,
                    )
                    break
            else:
                if failed_count > 0:
                    failed_supplements.add(sf)
                    label = _storefront_cn_label(sf)
                    if to_fetch and not fetched:
                        msg = (
                            f"{label}目录读取失败，本次只同步了主区"
                            if len(target_storefronts) == 2
                            else f"{label}目录读取失败，下次同步将自动重试"
                        )
                    else:
                        msg = f"{label}目录部分专辑读取失败（{failed_count} 张），下次同步将自动重试"
                    warnings.append(msg)
                    logger.warning(
                        "Supplement storefront %s had %d failed album(s) for artist %s",
                        sf,
                        failed_count,
                        artist_id,
                    )
                supplements.append(
                    {
                        "storefront": sf,
                        "all_albums": all_albums,
                        "to_fetch": to_fetch,
                        "fetched": fetched,
                        "failed_count": failed_count,
                    }
                )

        if effective_primary is None or primary_data is None:
            effective_primary = target_storefronts[0]
            primary_data = {
                "storefront": effective_primary,
                "all_albums": [],
                "to_fetch": [],
                "fetched": {},
                "failed_count": 0,
            }

        return {
            "effective_primary": effective_primary,
            "primary": primary_data,
            "supplements": supplements,
            "failed_supplements": failed_supplements,
            "warnings": warnings,
            "sync_warning": "；".join(warnings),
        }

    def _write_fetched_regions(
        self,
        conn: Any,
        *,
        aid: str,
        sub_name: str,
        bundle: dict[str, Any],
        now: int,
        update_existing: bool,
        cleanup_covered_supplements: bool,
        override_fn: Any,
    ) -> int:
        """Write fetched primary and supplement regions inside an active DB write transaction."""
        effective_primary: str = bundle["effective_primary"]
        primary: dict[str, Any] = bundle["primary"]
        supplements: list[dict[str, Any]] = bundle["supplements"]
        failed_supplements: set[str] = bundle["failed_supplements"]

        existing_refs = {
            str(r[0])
            for r in conn.execute("SELECT ref_id FROM subscription_items WHERE artist_id = ?", (aid,)).fetchall()
        }
        deleted_matcher = self.db.deleted_recording_matcher()
        added = 0

        def _upsert_track(alb: dict[str, Any], cid: str, tr: dict[str, Any], cats: list[str], is_single: int, is_comp: int) -> bool:
            nonlocal added
            title = clean_one_line(tr.get("title"), 300)
            artist = clean_one_line(tr.get("artist"), 200)
            album_name = clean_one_line(tr.get("album") or alb.get("name"), 300)
            ref_id = str(tr.get("ref_id") or "").strip()
            if not title or not ref_id:
                return False
            isrc = clean_one_line(tr.get("isrc"), 32).upper()
            genre = clean_one_line(tr.get("genre"), 80)
            release_date = str(tr.get("release_date") or alb.get("release_date") or "")
            cover_url = str(tr.get("cover_url") or alb.get("cover_url") or "")
            view_url = str(tr.get("view_url") or "")

            if ref_id in existing_refs:
                if update_existing:
                    # Backfill album metadata without touching state (imported/queued) or manual_override.
                    conn.execute(
                        """
                        UPDATE subscription_items
                        SET is_single = ?, is_compilation = ?, album_id = ?, album = ?,
                            isrc = COALESCE(NULLIF(isrc, ''), ?),
                            genre = COALESCE(NULLIF(genre, ''), ?),
                            release_date = COALESCE(NULLIF(release_date, ''), ?),
                            cover_url = COALESCE(NULLIF(cover_url, ''), ?),
                            view_url = COALESCE(NULLIF(view_url, ''), ?),
                            filter_categories_json = ?,
                            updated_at = ?
                        WHERE artist_id = ? AND ref_id = ?
                        """,
                        (
                            is_single,
                            is_comp,
                            cid,
                            album_name,
                            isrc,
                            genre,
                            release_date,
                            cover_url,
                            view_url,
                            json.dumps(cats, ensure_ascii=False),
                            now,
                            aid,
                            ref_id,
                        ),
                    )
                return False

            existing_refs.add(ref_id)
            init_ov = override_fn(cid, isrc, title, album_name, artist)
            if not init_ov and deleted_matcher(
                {
                    "isrc": isrc,
                    "apple_song_id": str(tr.get("apple_song_id") or ""),
                    "title": title,
                    "artist": artist,
                    "album_artist": sub_name or artist,
                    "album": album_name,
                }
            ):
                init_ov = "skip"
            conn.execute(
                """
                INSERT INTO subscription_items (
                    ref_id, artist_id, apple_song_id, isrc, title, artist, album, album_id,
                    genre, release_date, is_single, is_compilation, filter_categories_json,
                    manual_override, is_duplicate, duplicate_of, duration_ms, track_no, disc_no,
                    audio_traits_json, cover_url, view_url, state, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '', ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    ref_id,
                    aid,
                    str(tr.get("apple_song_id") or ""),
                    isrc,
                    title,
                    artist,
                    album_name,
                    cid,
                    genre,
                    release_date,
                    is_single,
                    is_comp,
                    json.dumps(cats, ensure_ascii=False),
                    init_ov,
                    int(tr.get("duration_ms") or 0),
                    int(tr.get("track_no") or 0),
                    int(tr.get("disc_no") or 1),
                    json.dumps(tr.get("audio_traits") or [], ensure_ascii=False),
                    cover_url,
                    view_url,
                    now,
                    now,
                ),
            )
            added += 1
            return True

        # 1) Primary region: insert/update all fetched albums and tracks as-is.
        for alb in primary["to_fetch"]:
            cid = str(alb["album_id"])
            if cid not in primary["fetched"]:
                continue
            is_single = 1 if alb.get("is_single") else 0
            is_comp = 1 if alb.get("is_compilation") else 0
            for tr in primary["fetched"][cid]:
                title = clean_one_line(tr.get("title"), 300)
                artist = clean_one_line(tr.get("artist"), 200)
                album_name = clean_one_line(tr.get("album") or alb.get("name"), 300)
                if not title or not str(tr.get("ref_id") or "").strip():
                    continue
                cats = ordered_filter_categories(
                    classify_filter_categories(
                        title=title,
                        album=album_name,
                        artist=artist,
                        sub_artist_name=sub_name,
                        is_single=bool(is_single),
                        is_compilation=bool(is_comp),
                    )
                )
                _upsert_track(alb, cid, tr, cats, is_single, is_comp)
            conn.execute(
                "INSERT OR REPLACE INTO synced_region_albums (artist_id, storefront, album_id, synced_at, synced_version) VALUES (?, ?, ?, ?, ?)",
                (aid, effective_primary, cid, now, CURRENT_CATALOG_VERSION),
            )
            # Keep legacy synced_albums updated for the primary storefront so v0.7.3 rollback works seamlessly.
            conn.execute(
                "INSERT OR REPLACE INTO synced_albums (artist_id, album_id, synced_at, synced_version) VALUES (?, ?, ?, ?)",
                (aid, cid, now, CURRENT_CATALOG_VERSION),
            )

        # 2) Clean up obsolete supplement / drifted items once the primary storefront has been read completely.
        if cleanup_covered_supplements and primary["failed_count"] == 0 and primary["all_albums"]:
            cur_rows = conn.execute(
                "SELECT ref_id, apple_song_id, isrc, title, artist, album, is_single, is_compilation, manual_override, state "
                "FROM subscription_items WHERE artist_id = ?",
                (aid,),
            ).fetchall()
            primary_cov = _RecordingCoverageIndex()
            for r in cur_rows:
                if _storefront_from_ref_id(r["ref_id"]) != effective_primary:
                    continue
                p_cats = classify_filter_categories(
                    title=str(r["title"] or ""),
                    album=str(r["album"] or ""),
                    artist=str(r["artist"] or ""),
                    sub_artist_name=sub_name,
                    is_single=bool(r["is_single"]),
                    is_compilation=bool(r["is_compilation"]),
                )
                p_keys = _recording_keys(
                    apple_song_id=r["apple_song_id"],
                    isrc=r["isrc"],
                    title=r["title"],
                    album=r["album"],
                    artist=r["artist"],
                    sub_artist_name=sub_name,
                )
                primary_cov.add(p_keys, p_cats)

            for r in cur_rows:
                ref_id = str(r["ref_id"])
                row_sf = _storefront_from_ref_id(ref_id)
                if row_sf == effective_primary or row_sf in failed_supplements:
                    continue
                if str(r["state"] or "") not in ("pending", "skipped"):
                    continue
                if str(r["manual_override"] or "") != "":
                    continue
                r_cats = classify_filter_categories(
                    title=str(r["title"] or ""),
                    album=str(r["album"] or ""),
                    artist=str(r["artist"] or ""),
                    sub_artist_name=sub_name,
                    is_single=bool(r["is_single"]),
                    is_compilation=bool(r["is_compilation"]),
                )
                r_keys = _recording_keys(
                    apple_song_id=r["apple_song_id"],
                    isrc=r["isrc"],
                    title=r["title"],
                    album=r["album"],
                    artist=r["artist"],
                    sub_artist_name=sub_name,
                )
                if primary_cov.is_covered(r_keys, r_cats):
                    conn.execute("DELETE FROM subscription_items WHERE artist_id = ? AND ref_id = ?", (aid, ref_id))
                    existing_refs.discard(ref_id)

        # 3) Supplement regions: only insert tracks not already covered by an existing recording with subset categories,
        #    and never write supplement tracks/synced state when the primary storefront had any failed albums.
        if supplements and primary["failed_count"] == 0:
            coverage = _RecordingCoverageIndex()
            for r in conn.execute(
                "SELECT ref_id, apple_song_id, isrc, title, artist, album, is_single, is_compilation "
                "FROM subscription_items WHERE artist_id = ?",
                (aid,),
            ).fetchall():
                e_cats = classify_filter_categories(
                    title=str(r["title"] or ""),
                    album=str(r["album"] or ""),
                    artist=str(r["artist"] or ""),
                    sub_artist_name=sub_name,
                    is_single=bool(r["is_single"]),
                    is_compilation=bool(r["is_compilation"]),
                )
                e_keys = _recording_keys(
                    apple_song_id=r["apple_song_id"],
                    isrc=r["isrc"],
                    title=r["title"],
                    album=r["album"],
                    artist=r["artist"],
                    sub_artist_name=sub_name,
                )
                coverage.add(e_keys, e_cats)

            for sup in supplements:
                sup_sf = sup["storefront"]
                ordered_albums = sorted(
                    sup["to_fetch"],
                    key=lambda a: (
                        1 if a.get("is_compilation") else 0,
                        1 if a.get("is_single") else 0,
                        str(a.get("release_date") or ""),
                        str(a["album_id"]),
                    ),
                )
                for alb in ordered_albums:
                    cid = str(alb["album_id"])
                    if cid not in sup["fetched"]:
                        continue
                    is_single = 1 if alb.get("is_single") else 0
                    is_comp = 1 if alb.get("is_compilation") else 0
                    for tr in sup["fetched"][cid]:
                        title = clean_one_line(tr.get("title"), 300)
                        artist = clean_one_line(tr.get("artist"), 200)
                        album_name = clean_one_line(tr.get("album") or alb.get("name"), 300)
                        ref_id = str(tr.get("ref_id") or "").strip()
                        if not title or not ref_id:
                            continue
                        cats = ordered_filter_categories(
                            classify_filter_categories(
                                title=title,
                                album=album_name,
                                artist=artist,
                                sub_artist_name=sub_name,
                                is_single=bool(is_single),
                                is_compilation=bool(is_comp),
                            )
                        )
                        cat_set = set(cats)
                        rec_keys = _recording_keys(
                            apple_song_id=tr.get("apple_song_id"),
                            isrc=tr.get("isrc"),
                            title=title,
                            album=album_name,
                            artist=artist,
                            sub_artist_name=sub_name,
                        )
                        if ref_id in existing_refs:
                            _upsert_track(alb, cid, tr, cats, is_single, is_comp)
                            coverage.add(rec_keys, cat_set)
                            continue
                        if coverage.is_covered(rec_keys, cat_set):
                            continue
                        _upsert_track(alb, cid, tr, cats, is_single, is_comp)
                        coverage.add(rec_keys, cat_set)
                    conn.execute(
                        "INSERT OR REPLACE INTO synced_region_albums (artist_id, storefront, album_id, synced_at, synced_version) VALUES (?, ?, ?, ?, ?)",
                        (aid, sup_sf, cid, now, CURRENT_CATALOG_VERSION),
                    )

        return added

    def update_subscription(
        self,
        artist_id: str,
        *,
        preferred_storefront: str | None = None,
        include_singles: bool | None = None,
        skip_soundtracks: bool | None = None,
        artist_match_only: bool | None = None,
        filter_rules: dict[str, Any] | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any]:
        aid = re.sub(r"\D", "", str(artist_id or ""))
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM subscriptions WHERE artist_id = ?", (aid,)).fetchone()
        if not row:
            raise SubscriptionError("not_found", "未找到该歌手订阅", 404)

        old_sf_pref = str(row["preferred_storefront"] or "")
        new_sf_pref = old_sf_pref if preferred_storefront is None else _validate_storefront(preferred_storefront)
        old_rules = _resolve_filter_rules_from_row(row)
        new_rules = _merge_and_validate_filter_rules(
            old_rules,
            filter_rules=filter_rules,
            include_singles=include_singles,
            skip_soundtracks=skip_soundtracks,
            artist_match_only=artist_match_only,
        )
        inc_singles, skip_ost, artist_only, rules_json = _legacy_columns_from_rules(new_rules)
        en = row["enabled"] if enabled is None else (1 if enabled else 0)

        old_sfs = self._target_storefronts(old_sf_pref)
        new_sfs = self._target_storefronts(new_sf_pref)
        storefront_changed = new_sf_pref != old_sf_pref and new_sfs != old_sfs
        if not storefront_changed and new_sf_pref and new_sf_pref != old_sf_pref:
            # Edge case: auto -> single storefront after supplement account was disabled; still prune stale supplement rows.
            with self.db.read() as conn:
                has_other_sf = any(
                    _storefront_from_ref_id(r[0]) not in ("", new_sf_pref)
                    for r in conn.execute(
                        "SELECT ref_id FROM subscription_items WHERE artist_id = ? AND state NOT IN ('imported', 'queued')",
                        (aid,),
                    ).fetchall()
                )
            if has_other_sf:
                storefront_changed = True

        now = int(time.time())
        if storefront_changed:
            lang = self._effective_lang()
            sf_display = "/".join(new_sfs)
            try:
                bundle = self._fetch_multi_region_catalog(aid, new_sfs, lang, synced_by_region={})
            except SubscriptionError:
                raise
            except Exception as exc:
                raise SubscriptionError(
                    "storefront_sync_failed",
                    f"切换区服 {sf_display} 同步失败，已保留原有列表：{clean_one_line(str(exc), 180) or type(exc).__name__}",
                    502,
                ) from exc

            primary = bundle["primary"]
            effective_primary = bundle["effective_primary"]
            if not primary["all_albums"]:
                if bundle["sync_warning"]:
                    raise SubscriptionError(
                        "storefront_sync_failed",
                        f"切换区服 {sf_display} 同步失败，已保留原有列表：{bundle['sync_warning']}",
                        502,
                    )
                raise SubscriptionError(
                    "storefront_sync_failed",
                    f"区服 {sf_display} 没有这位歌手的专辑，已保留原有列表",
                    400,
                )
            if primary["to_fetch"] and not primary["fetched"]:
                raise SubscriptionError(
                    "storefront_sync_failed",
                    f"区服 {effective_primary} 专辑曲目全部读取失败，已保留原有列表",
                    502,
                )

            sub_name = str(row["name"] or "")
            with self.db.write() as conn:
                # Re-check existence and storefront inside write lock
                cur = conn.execute(
                    "SELECT artist_id, preferred_storefront FROM subscriptions WHERE artist_id = ?",
                    (aid,),
                ).fetchone()
                if not cur:
                    raise SubscriptionError("not_found", "未找到该歌手订阅", 404)
                if str(cur["preferred_storefront"] or "") != old_sf_pref:
                    raise SubscriptionError("storefront_conflict", "订阅区服已被其他操作修改，请刷新后重试", 409)

                # Snapshot manual overrides before clearing old pending/skipped rows
                old_items = conn.execute(
                    "SELECT isrc, album_id, album, title, artist, manual_override FROM subscription_items WHERE artist_id = ?",
                    (aid,),
                ).fetchall()
                override_by_isrc: dict[str, str] = {}
                override_by_album_title: dict[tuple[str, str], str] = {}
                override_by_tv: dict[tuple[Any, ...], str] = {}
                album_ov_sets: dict[str, set[str]] = {}
                for it in old_items:
                    ov = str(it["manual_override"] or "")
                    albid = str(it["album_id"] or "")
                    if albid:
                        album_ov_sets.setdefault(albid, set()).add(ov)
                    if ov in ("allow", "skip"):
                        isrc_code = clean_one_line(it["isrc"], 32).upper()
                        if isrc_code:
                            override_by_isrc[isrc_code] = ov
                        tnorm = normalize_title(it["title"])
                        if albid and tnorm:
                            override_by_album_title[(albid, tnorm)] = ov
                        art_str = str(it["artist"] or "")
                        if tnorm and art_str.strip() and artist_matches(sub_name, art_str):
                            override_by_tv[(tnorm, track_version_flags(str(it["title"] or ""), str(it["album"] or "")))] = ov
                override_by_album: dict[str, str] = {
                    albid: next(iter(ovs))
                    for albid, ovs in album_ov_sets.items()
                    if len(ovs) == 1 and next(iter(ovs)) in ("allow", "skip")
                }

                new_cat_ver = CURRENT_CATALOG_VERSION if primary["failed_count"] == 0 else 0
                conn.execute(
                    """
                    UPDATE subscriptions
                    SET preferred_storefront = ?, include_singles = ?, skip_soundtracks = ?,
                        artist_match_only = ?, filter_rules_json = ?, catalog_version = ?,
                        enabled = ?, last_sync_at = ?, last_error = '', sync_warning = ?, updated_at = ?
                    WHERE artist_id = ?
                    """,
                    (
                        new_sf_pref,
                        inc_singles,
                        skip_ost,
                        artist_only,
                        rules_json,
                        new_cat_ver,
                        en,
                        now,
                        bundle["sync_warning"],
                        now,
                        aid,
                    ),
                )
                conn.execute(
                    "DELETE FROM subscription_items WHERE artist_id = ? AND state NOT IN ('imported', 'queued')",
                    (aid,),
                )
                conn.execute("DELETE FROM synced_albums WHERE artist_id = ?", (aid,))
                conn.execute("DELETE FROM synced_region_albums WHERE artist_id = ?", (aid,))

                def _migrate_ov(cid: str, isrc: str, title: str, album_name: str, artist: str) -> str:
                    tnorm = normalize_title(title)
                    tv_ov = ""
                    if tnorm and artist.strip() and artist_matches(sub_name, artist):
                        tv_ov = override_by_tv.get((tnorm, track_version_flags(title, album_name)), "")
                    return (
                        override_by_isrc.get(isrc)
                        or override_by_album_title.get((cid, tnorm))
                        or tv_ov
                        or override_by_album.get(cid)
                        or ""
                    )

                self._write_fetched_regions(
                    conn,
                    aid=aid,
                    sub_name=sub_name,
                    bundle=bundle,
                    now=now,
                    update_existing=False,
                    cleanup_covered_supplements=False,
                    override_fn=_migrate_ov,
                )
        else:
            with self.db.write() as conn:
                changed = conn.execute(
                    """
                    UPDATE subscriptions
                    SET preferred_storefront = ?, include_singles = ?, skip_soundtracks = ?,
                        artist_match_only = ?, filter_rules_json = ?, enabled = ?, updated_at = ?
                    WHERE artist_id = ?
                    """,
                    (new_sf_pref, inc_singles, skip_ost, artist_only, rules_json, en, now, aid),
                ).rowcount
                if not changed:
                    raise SubscriptionError("not_found", "未找到该歌手订阅", 404)

        self._prune_and_reconcile(aid)
        summary = self._get_subscription_summary(aid)
        summary["storefront_changed"] = storefront_changed
        return summary

    def remove_subscription(self, artist_id: str) -> None:
        aid = re.sub(r"\D", "", str(artist_id or ""))
        with self.db.write() as conn:
            changed = conn.execute("DELETE FROM subscriptions WHERE artist_id = ?", (aid,)).rowcount
        if not changed:
            raise SubscriptionError("not_found", "未找到该歌手订阅", 404)

    def set_item_overrides(self, artist_id: str, items: list[dict[str, Any]]) -> dict[str, Any]:
        aid = re.sub(r"\D", "", str(artist_id or ""))
        with self.db.read() as conn:
            if not conn.execute("SELECT 1 FROM subscriptions WHERE artist_id = ?", (aid,)).fetchone():
                raise SubscriptionError("not_found", "未找到该歌手订阅", 404)

        if not isinstance(items, list) or not items:
            raise SubscriptionError("invalid_overrides", "请至少指定一条要设置的曲目或专辑", 400)
        if len(items) > MAX_OVERRIDE_BATCH:
            raise SubscriptionError("too_many_overrides", f"单次最多设置 {MAX_OVERRIDE_BATCH} 条", 400)

        normalized: list[tuple[str, str, str]] = []
        for idx, entry in enumerate(items):
            if not isinstance(entry, dict):
                raise SubscriptionError("invalid_overrides", f"第 {idx + 1} 条格式无效", 400)
            ref_id = str(entry.get("ref_id") or "").strip()
            album_id = str(entry.get("album_id") or "").strip()
            if bool(ref_id) == bool(album_id):
                raise SubscriptionError("invalid_overrides", f"第 {idx + 1} 条必须且只能指定 ref_id 或 album_id", 400)
            raw_ov = entry.get("override")
            if not isinstance(raw_ov, str) or raw_ov not in ("allow", "skip", "default", ""):
                raise SubscriptionError("invalid_overrides", f"第 {idx + 1} 条 override 必须为 allow、skip 或 default", 400)
            ov = "" if raw_ov in ("default", "") else raw_ov
            if ref_id:
                normalized.append(("ref", ref_id, ov))
            else:
                normalized.append(("album", album_id, ov))

        now = int(time.time())
        updated = 0
        unskipped_items: list[dict[str, Any]] = []
        with self.db.write() as conn:
            for kind, target_id, ov in normalized:
                if ov in ("allow", ""):
                    if kind == "ref":
                        rows = conn.execute(
                            "SELECT isrc, apple_song_id, title, artist, album FROM subscription_items WHERE artist_id = ? AND ref_id = ?",
                            (aid, target_id),
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT isrc, apple_song_id, title, artist, album FROM subscription_items WHERE artist_id = ? AND album_id = ?",
                            (aid, target_id),
                        ).fetchall()
                    unskipped_items.extend(dict(r) for r in rows)
                if kind == "ref":
                    updated += conn.execute(
                        "UPDATE subscription_items SET manual_override = ?, updated_at = ? WHERE artist_id = ? AND ref_id = ?",
                        (ov, now, aid, target_id),
                    ).rowcount
                else:
                    updated += conn.execute(
                        "UPDATE subscription_items SET manual_override = ?, updated_at = ? WHERE artist_id = ? AND album_id = ?",
                        (ov, now, aid, target_id),
                    ).rowcount

        for it in unskipped_items:
            self.db.clear_deleted_recording(it)

        self._prune_and_reconcile(aid)
        return {"updated": int(updated), "subscription": self._get_subscription_summary(aid)}

    def sync_subscription(self, artist_id: str, *, force: bool = False) -> dict[str, Any]:
        aid = re.sub(r"\D", "", str(artist_id or ""))
        with self.db.read() as conn:
            sub = conn.execute("SELECT * FROM subscriptions WHERE artist_id = ?", (aid,)).fetchone()
        if not sub:
            raise SubscriptionError("not_found", "未找到该歌手订阅", 404)

        name = str(sub["name"] or "")
        old_sf_pref = str(sub["preferred_storefront"] or "")
        target_sfs = self._target_storefronts(old_sf_pref)
        lang = self._effective_lang()
        cat_ver = int(sub["catalog_version"] or 0) if "catalog_version" in sub.keys() else 0

        synced_by_region: dict[str, set[str]] = {}
        with self.db.read() as conn:
            existing_storefronts = {
                _storefront_from_ref_id(r[0])
                for r in conn.execute("SELECT ref_id FROM subscription_items WHERE artist_id = ?", (aid,)).fetchall()
            } - {""}
            if not force:
                for r in conn.execute(
                    "SELECT storefront, album_id FROM synced_region_albums WHERE artist_id = ? AND synced_version >= ?",
                    (aid, CURRENT_CATALOG_VERSION),
                ).fetchall():
                    synced_by_region.setdefault(str(r["storefront"]).upper(), set()).add(str(r["album_id"]))

        bundle = self._fetch_multi_region_catalog(
            aid,
            target_sfs,
            lang,
            synced_by_region=synced_by_region,
            existing_storefronts=existing_storefronts,
        )
        effective_primary = bundle["effective_primary"]
        primary = bundle["primary"]
        supplements = bundle["supplements"]

        now = int(time.time())
        with self.db.write() as conn:
            fresh_sub = conn.execute("SELECT * FROM subscriptions WHERE artist_id = ?", (aid,)).fetchone()
            if not fresh_sub:
                return {"artist_id": aid, "aborted": True, "reason": "unsubscribed", "new_tracks": 0}
            if str(fresh_sub["preferred_storefront"] or "") != old_sf_pref:
                summary = self._format_subscription(conn, fresh_sub)
                summary["aborted"] = True
                summary["reason"] = "storefront_changed"
                summary["new_tracks"] = 0
                return summary

            existing_rows = conn.execute(
                "SELECT album_id, manual_override FROM subscription_items WHERE artist_id = ?",
                (aid,),
            ).fetchall()
            album_ov_sets: dict[str, set[str]] = {}
            for r in existing_rows:
                albid = str(r["album_id"] or "")
                if albid:
                    album_ov_sets.setdefault(albid, set()).add(str(r["manual_override"] or ""))
            inherited_album_ov: dict[str, str] = {
                albid: next(iter(ovs))
                for albid, ovs in album_ov_sets.items()
                if len(ovs) == 1 and next(iter(ovs)) in ("allow", "skip")
            }

            added = self._write_fetched_regions(
                conn,
                aid=aid,
                sub_name=name,
                bundle=bundle,
                now=now,
                update_existing=True,
                cleanup_covered_supplements=True,
                override_fn=lambda cid, _isrc, _title, _album, _artist: inherited_album_ov.get(cid, ""),
            )

            new_cat_ver = CURRENT_CATALOG_VERSION if primary["failed_count"] == 0 else cat_ver
            conn.execute(
                "UPDATE subscriptions SET last_sync_at = ?, last_error = '', sync_warning = ?, catalog_version = ?, updated_at = ? WHERE artist_id = ?",
                (now, bundle["sync_warning"], new_cat_ver, now, aid),
            )

        self._prune_and_reconcile(aid)
        summary = self._get_subscription_summary(aid)
        albums_total = len(primary["all_albums"]) + sum(len(s["all_albums"]) for s in supplements)
        albums_fetched = len(primary["fetched"]) + sum(len(s["fetched"]) for s in supplements)
        albums_failed = int(primary["failed_count"]) + sum(int(s["failed_count"]) for s in supplements)
        summary["albums_total"] = albums_total
        summary["albums_fetched"] = albums_fetched
        summary["albums_failed"] = albums_failed
        summary["new_tracks"] = added
        summary["storefront"] = effective_primary
        if bundle["warnings"]:
            summary["warnings"] = list(bundle["warnings"])
        return summary

    def run_auto_sync(self, stop: threading.Event) -> None:
        """Sync every enabled subscription in turn; one artist failing is recorded and never stops the rest."""
        with self.db.read() as conn:
            artist_ids = [
                str(r[0]) for r in conn.execute("SELECT artist_id FROM subscriptions WHERE enabled = 1 ORDER BY created_at ASC")
            ]
        for idx, aid in enumerate(artist_ids):
            if stop.wait(1.0 if idx else 0):  # gentle pacing between artists
                return
            try:
                self.sync_subscription(aid)
                if self.queue.current_settings().get("auto_enqueue_synced"):
                    self.enqueue_pending(artist_id=aid)
            except Exception as exc:
                logger.warning("auto sync failed for artist %s: %s", aid, exc)
                with self.db.write() as conn:
                    conn.execute(
                        "UPDATE subscriptions SET last_error = ? WHERE artist_id = ?",
                        (clean_one_line(str(exc), 300) or type(exc).__name__, aid),
                    )

    def list_items(
        self,
        artist_id: str,
        *,
        state: str | None = None,
        limit: int = 1000,
        offset: int = 0,
    ) -> dict[str, Any]:
        aid = re.sub(r"\D", "", str(artist_id or ""))
        if state is not None and state != "" and state not in VALID_ITEM_STATES:
            raise SubscriptionError("invalid_state", f"无效的曲目状态：{state}", 400)

        self._prune_and_reconcile(aid)
        lim = max(1, min(5000, int(limit)))
        off = max(0, int(offset))

        where = "WHERE artist_id = ?"
        args: list[Any] = [aid]
        if state:
            where += " AND state = ?"
            args.append(state)

        with self.db.read() as conn:
            sub = conn.execute("SELECT * FROM subscriptions WHERE artist_id = ?", (aid,)).fetchone()
            rules = _resolve_filter_rules_from_row(sub) if sub else dict(DEFAULT_FILTER_RULES)
            sub_pref = normalize_storefront(sub["preferred_storefront"]) if sub else ""
            target_sfs = self._target_storefronts(sub_pref)
            present_sfs = {
                _storefront_from_ref_id(r[0])
                for r in conn.execute("SELECT ref_id FROM subscription_items WHERE artist_id = ?", (aid,)).fetchall()
            } - {""}
            effective_primary_sf = sub_pref or next((sf for sf in target_sfs if sf in present_sfs), target_sfs[0])
            total = int(conn.execute(f"SELECT COUNT(*) FROM subscription_items {where}", args).fetchone()[0])
            rows = conn.execute(
                f"SELECT * FROM subscription_items {where} "
                "ORDER BY is_compilation ASC, is_single ASC, release_date DESC, album ASC, disc_no ASC, track_no ASC, ref_id ASC "
                "LIMIT ? OFFSET ?",
                [*args, lim, off],
            ).fetchall()
            dup_refs = {str(r["duplicate_of"]) for r in rows if r["duplicate_of"]}
            dup_album_map: dict[str, str] = {}
            if dup_refs:
                placeholders = ",".join("?" for _ in dup_refs)
                for dr in conn.execute(
                    f"SELECT ref_id, album FROM subscription_items WHERE artist_id = ? AND ref_id IN ({placeholders})",
                    [aid, *dup_refs],
                ).fetchall():
                    dup_album_map[str(dr["ref_id"])] = str(dr["album"] or "")

        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                traits = json.loads(r["audio_traits_json"] or "[]")
            except Exception:
                traits = []
            cats = _parse_cats_json(r["filter_categories_json"])
            blocking = [c for c in cats if not rules.get(c, False)]
            dup_of = str(r["duplicate_of"] or "")
            item_sf = _storefront_from_ref_id(r["ref_id"]) or effective_primary_sf
            is_supplement = bool(not sub_pref and item_sf and item_sf != effective_primary_sf)
            out.append(
                {
                    "ref_id": r["ref_id"],
                    "artist_id": r["artist_id"],
                    "apple_song_id": r["apple_song_id"],
                    "storefront": item_sf,
                    "is_supplement": is_supplement,
                    "isrc": r["isrc"],
                    "title": r["title"],
                    "artist": r["artist"],
                    "album": r["album"],
                    "album_id": r["album_id"] or "",
                    "genre": r["genre"] or "",
                    "release_date": r["release_date"],
                    "is_single": bool(r["is_single"]),
                    "is_compilation": bool(r["is_compilation"]),
                    "filter_categories": cats,
                    "blocking_categories": blocking,
                    "manual_override": str(r["manual_override"] or ""),
                    "is_duplicate": bool(r["is_duplicate"]),
                    "duplicate_of": dup_of,
                    "duplicate_of_album": dup_album_map.get(dup_of, ""),
                    "duration_ms": int(r["duration_ms"]),
                    "track_no": int(r["track_no"]),
                    "disc_no": int(r["disc_no"]),
                    "audio_traits": traits,
                    "cover_url": r["cover_url"],
                    "view_url": r["view_url"],
                    "state": r["state"],
                }
            )
        return {
            "items": out,
            "total": total,
            "limit": lim,
            "offset": off,
            "has_more": off + len(out) < total,
        }

    def enqueue_pending(self, *, artist_id: str | None = None, user_id: str = "") -> dict[str, Any]:
        aid = re.sub(r"\D", "", str(artist_id or "")) if artist_id else None
        self._prune_and_reconcile(aid)
        sql = (
            "SELECT i.*, s.name AS sub_name, s.preferred_storefront AS sub_sf "
            "FROM subscription_items i JOIN subscriptions s ON s.artist_id = i.artist_id "
            "WHERE i.state = 'pending' AND i.is_duplicate = 0"
        )
        args: list[Any] = []
        if aid:
            sql += " AND i.artist_id = ?"
            args.append(aid)
        sql += " ORDER BY i.is_compilation ASC, i.is_single ASC, i.release_date ASC, i.disc_no ASC, i.track_no ASC"
        with self.db.read() as conn:
            rows = conn.execute(sql, args).fetchall()
        if not rows:
            return {"queued": 0, "skipped": 0, "job_ids": []}

        payloads: list[dict[str, Any]] = []
        refs: list[tuple[str, str]] = []
        for r in rows:
            ref = str(r["ref_id"])
            row_aid = str(r["artist_id"])
            sf = _storefront_from_ref_id(ref) or normalize_storefront(r["sub_sf"]) or self.pool.default_storefront()
            try:
                traits = json.loads(r["audio_traits_json"] or "[]")
                if not isinstance(traits, list):
                    traits = []
            except Exception:
                traits = []
            payloads.append(
                {
                    "ref_id": ref,
                    "apple_song_id": r["apple_song_id"],
                    "isrc": r["isrc"],
                    "title": r["title"],
                    "artist": r["artist"],
                    "artists": [r["artist"]],
                    "album": r["album"],
                    "album_artist": r["sub_name"] or r["artist"],
                    "genre": r["genre"] or "",
                    "release_date": r["release_date"],
                    "track_no": int(r["track_no"]),
                    "disc_no": int(r["disc_no"]),
                    "duration_ms": int(r["duration_ms"]),
                    "audio_traits": traits,
                    "cover_url": r["cover_url"],
                    "view_url": r["view_url"],
                    "storefront": sf,
                }
            )
            refs.append((row_aid, ref))

        res = self.queue.enqueue_batch(payloads, user_id=user_id)
        now = int(time.time())
        with self.db.write() as conn:
            for row_aid, ref in refs:
                conn.execute(
                    "UPDATE subscription_items SET state = 'queued', updated_at = ? WHERE artist_id = ? AND ref_id = ?",
                    (now, row_aid, ref),
                )
        self._prune_and_reconcile(aid)
        return res

    # ---- Apple Music URL importer (song / album / playlist / artist) ------

    def parse_url(self, url: str) -> dict[str, Any]:
        try:
            info = parse_apple_music_url(url)
        except ValueError as exc:
            raise SubscriptionError("invalid_url", str(exc), 400) from exc

        sf = info["storefront"] or self.pool.default_storefront()
        lang = self._effective_lang()
        kind = info["kind"]
        rid = info["id"]

        if kind == "song":
            song = self.amp.lookup_song(rid, sf, lang)
            if not song:
                raise SubscriptionError("not_found", f"在 {sf} 区找不到该单曲（ID: {rid}）", 404)
            items = [song]
            title = song["title"]
            subtitle = f"{song['artist']} · {song['album']}"
            cover_url = song["cover_url"]
        elif kind == "album":
            alb = self.amp.album_detail(rid, sf, lang)
            if not alb:
                raise SubscriptionError("not_found", f"在 {sf} 区找不到该专辑（ID: {rid}）", 404)
            items = alb["tracks"]
            title = alb["title"]
            subtitle = f"{alb['artist']} · {alb['release_date']} · {len(items)} 首"
            cover_url = alb["cover_url"]
        elif kind == "playlist":
            pl = self.amp.playlist_detail(rid, sf, lang)
            if not pl:
                raise SubscriptionError("not_found", f"在 {sf} 区找不到该歌单（ID: {rid}）", 404)
            items = pl["tracks"]
            title = pl["title"]
            subtitle = f"{pl['curator'] or 'Apple Music'} · {len(items)} 首"
            cover_url = pl["cover_url"]
        elif kind == "artist":
            art = self.amp.artist_detail(rid, sf, lang)
            if not art:
                raise SubscriptionError("not_found", f"在 {sf} 区找不到该歌手（ID: {rid}）", 404)
            return {
                "kind": "artist",
                "storefront": sf,
                "artist_id": art["artist_id"],
                "title": art["name"],
                "subtitle": art["genre"] or "Apple Music 艺人",
                "cover_url": art["cover_url"],
                "items": [],
            }
        else:
            raise SubscriptionError("invalid_url", "不支持的链接类型")

        return {
            "kind": kind,
            "storefront": sf,
            "resource_id": rid,
            "title": title,
            "subtitle": subtitle,
            "cover_url": cover_url,
            "items": self.queue.annotate_in_library(items),
        }
