"""Artist subscriptions, configurable category filtering, recording dedup, library reconciliation, and Apple Music URL parser."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from backend.apple.account_pool import AccountPool
from backend.apple.amp_client import AmpCatalogClient, parse_apple_music_url
from backend.apple.storefronts import STOREFRONT_COUNTRY_CODES, normalize_storefront
from backend.db import Database
from backend.pipeline.filters import (
    DEFAULT_FILTER_RULES,
    FILTER_CATEGORIES,
    classify_filter_categories,
    clean_one_line,
    is_live,
    is_remix,
    normalize_artist_token,
    normalize_title,
    ordered_filter_categories,
)
from backend.workers.queue import JobQueueWorker


logger = logging.getLogger(__name__)

CURRENT_CATALOG_VERSION = 1
MAX_OVERRIDE_BATCH = 200
VALID_STOREFRONTS = frozenset(STOREFRONT_COUNTRY_CODES.values())
VALID_ITEM_STATES = frozenset({"pending", "queued", "imported", "skipped", "unavailable"})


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


def _dedup_rank(entry: dict[str, Any]) -> tuple[int, int, int, int, str, str]:
    """Lower tuple wins recording deduplication: regular studio album > single > compilation > non-studio."""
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
    rel = str(row["release_date"] or "")
    return (non_studio_penalty, album_tier, kind_tier, 0 if rel else 1, rel, entry["ref_id"])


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

    def _effective_storefront(self, preferred: str = "") -> str:
        sf = normalize_storefront(preferred)
        return sf or self.pool.default_storefront()

    def _build_library_matcher(self) -> Callable[[dict[str, Any]], bool]:
        """Match subscription items against local /music without collapsing distinct ISRCs or live vs studio."""
        by_isrc: set[str] = set()
        by_apple_id: set[str] = set()
        by_title_artist: dict[tuple[str, str], list[dict[str, str]]] = {}
        with self.db.read() as conn:
            for r in conn.execute(
                "SELECT UPPER(isrc) AS isrc, apple_song_id, title, title_norm, album, album_artist_norm FROM tracks"
            ):
                isrc = str(r["isrc"] or "").strip().upper()
                aid = str(r["apple_song_id"] or "").strip()
                if isrc:
                    by_isrc.add(isrc)
                if aid:
                    by_apple_id.add(aid)
                tn = str(r["title_norm"] or "")
                aan = str(r["album_artist_norm"] or "")
                if tn and aan:
                    by_title_artist.setdefault((tn, aan), []).append(
                        {
                            "isrc": isrc,
                            "title": str(r["title"] or ""),
                            "album": str(r["album"] or ""),
                        }
                    )

        def matches(item: dict[str, Any]) -> bool:
            isrc = clean_one_line(item.get("isrc"), 32).upper()
            apple_id = clean_one_line(item.get("apple_song_id"), 32)
            if isrc and isrc in by_isrc:
                return True
            if apple_id and apple_id in by_apple_id:
                return True
            tn = normalize_title(item.get("title"))
            aan = normalize_artist_token(item.get("album_artist") or item.get("artist"))
            if not (tn and aan):
                return False
            cands = by_title_artist.get((tn, aan))
            if not cands:
                return False
            item_title = str(item.get("title") or "")
            item_album = str(item.get("album") or "")
            item_live = is_live(item_title) or is_live(item_album)
            item_remix = is_remix(item_title) or is_remix(item_album)
            for c in cands:
                if isrc and c["isrc"] and isrc != c["isrc"]:
                    continue
                c_live = is_live(c["title"]) or is_live(c["album"])
                c_remix = is_remix(c["title"]) or is_remix(c["album"])
                if item_live == c_live and item_remix == c_remix:
                    return True
            return False

        return matches

    def _prune_and_reconcile(self, artist_id: str | None = None) -> int:
        """Bidirectionally re-evaluate all subscription item states, filter categories, and recording dedup.

        - Local library matches stay `imported` (never flipped back to `skipped` by rule toggles).
        - Already `queued` items stay `queued` regardless of rule toggles (unless now in local library).
        - `pending` <-> `skipped` transitions work both ways when rules or manual overrides change.
        - Recording deduplication runs only among eligible items, preferring studio album > single > compilation.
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

        sub_map: dict[str, tuple[str, dict[str, bool]]] = {
            str(r["artist_id"]): (str(r["name"] or ""), _resolve_filter_rules_from_row(r))
            for r in sub_rows
        }
        items_by_artist: dict[str, list[Any]] = {}
        for r in item_rows:
            items_by_artist.setdefault(str(r["artist_id"]), []).append(r)

        in_library = self._build_library_matcher()
        updates: list[tuple[str, str, int, str, str]] = []

        for aid, rows in items_by_artist.items():
            sub_name, rules = sub_map.get(aid, ("", dict(DEFAULT_FILTER_RULES)))
            groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}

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
                    }
                )
                entry = {
                    "row": r,
                    "ref_id": str(r["ref_id"]),
                    "cats": cats,
                    "cats_json": json.dumps(cats, ensure_ascii=False),
                    "eligible": eligible,
                    "in_lib": exists,
                    "is_queued": state == "queued",
                    "is_imported": state == "imported",
                    "is_unavail": state == "unavailable",
                }
                groups.setdefault(_dedup_key(r), []).append(entry)

            for entries in groups.values():
                in_lib_entries = [e for e in entries if e["in_lib"]]
                queued_entries = [e for e in entries if e["is_queued"]]
                eligible_entries = [e for e in entries if e["eligible"] and not e["is_queued"]]

                resolved: dict[str, tuple[str, int, str]] = {}

                if in_lib_entries:
                    preferred_lib = [e for e in in_lib_entries if e["eligible"] or e["is_queued"]]
                    pool_lib = preferred_lib or in_lib_entries
                    winner = min(pool_lib, key=lambda e: (0 if e["is_imported"] else 1, _dedup_rank(e)))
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
                    q_winner = min(queued_entries, key=_dedup_rank)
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
                    winner = min(eligible_entries, key=_dedup_rank)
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
                        updates.append((new_state, e["cats_json"], new_dup, new_dup_of, e["ref_id"]))

        if not updates:
            return 0
        now = int(time.time())
        with self.db.write() as conn:
            for new_state, cats_json, new_dup, new_dup_of, ref_id in updates:
                conn.execute(
                    """
                    UPDATE subscription_items
                    SET state = ?, filter_categories_json = ?, is_duplicate = ?, duplicate_of = ?, updated_at = ?
                    WHERE ref_id = ?
                    """,
                    (new_state, cats_json, new_dup, new_dup_of, now, ref_id),
                )
        return len(updates)

    def _format_subscription(self, conn: Any, sub: Any) -> dict[str, Any]:
        aid = str(sub["artist_id"])
        rules = _resolve_filter_rules_from_row(sub)
        rows = conn.execute(
            "SELECT state, filter_categories_json, manual_override, is_duplicate FROM subscription_items WHERE artist_id = ?",
            (aid,),
        ).fetchall()

        state_counts: dict[str, int] = {}
        filtered_counts: dict[str, int] = {k: 0 for k in FILTER_CATEGORIES}
        filtered_counts["manual_skip"] = 0
        filtered_counts["duplicate"] = 0
        category_counts: dict[str, int] = {k: 0 for k in FILTER_CATEGORIES}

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

        skipped = int(state_counts.get("skipped", 0))
        total = sum(int(v) for k, v in state_counts.items() if k != "skipped")
        catalog_version = int(sub["catalog_version"] or 0) if "catalog_version" in sub.keys() else 0

        return {
            "artist_id": aid,
            "name": sub["name"],
            "preferred_storefront": sub["preferred_storefront"],
            "include_singles": bool(rules["single"]),
            "skip_soundtracks": not bool(rules["ost"]),
            "artist_match_only": not bool(rules["other_artist"]),
            "filter_rules": rules,
            "filtered_counts": filtered_counts,
            "category_counts": category_counts,
            "enabled": bool(sub["enabled"]),
            "last_sync_at": int(sub["last_sync_at"] or 0),
            "last_error": sub["last_error"] or "",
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
            det = self.amp.artist_detail(aid, self._effective_storefront(sf), lang)
            clean_name = (det or {}).get("name") or aid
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
        albums = self.amp.artist_albums(artist_id, storefront, lang, limit=200)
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

        old_eff_sf = self._effective_storefront(old_sf_pref)
        new_eff_sf = self._effective_storefront(new_sf_pref)
        storefront_changed = new_sf_pref != old_sf_pref and new_eff_sf != old_eff_sf

        now = int(time.time())
        if storefront_changed:
            lang = self._effective_lang()
            try:
                all_albums, to_fetch, fetched, failed_count = self._fetch_catalog_for_artist(
                    aid, new_eff_sf, lang, already_synced=set()
                )
            except SubscriptionError:
                raise
            except Exception as exc:
                raise SubscriptionError(
                    "storefront_sync_failed",
                    f"切换区服 {new_eff_sf} 同步失败，已保留原有列表：{clean_one_line(str(exc), 180) or type(exc).__name__}",
                    502,
                ) from exc

            if all_albums and not fetched:
                raise SubscriptionError(
                    "storefront_sync_failed",
                    f"区服 {new_eff_sf} 专辑曲目全部读取失败，已保留原有列表",
                    502,
                )

            sub_name = str(row["name"] or "")
            with self.db.write() as conn:
                # Re-check existence inside write lock
                cur = conn.execute("SELECT artist_id FROM subscriptions WHERE artist_id = ?", (aid,)).fetchone()
                if not cur:
                    raise SubscriptionError("not_found", "未找到该歌手订阅", 404)

                # Snapshot manual overrides before clearing old pending/skipped rows
                old_items = conn.execute(
                    "SELECT isrc, album_id, title, manual_override FROM subscription_items WHERE artist_id = ?",
                    (aid,),
                ).fetchall()
                override_by_isrc: dict[str, str] = {}
                override_by_album_title: dict[tuple[str, str], str] = {}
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
                override_by_album: dict[str, str] = {
                    albid: next(iter(ovs))
                    for albid, ovs in album_ov_sets.items()
                    if len(ovs) == 1 and next(iter(ovs)) in ("allow", "skip")
                }

                new_cat_ver = CURRENT_CATALOG_VERSION if failed_count == 0 else 0
                conn.execute(
                    """
                    UPDATE subscriptions
                    SET preferred_storefront = ?, include_singles = ?, skip_soundtracks = ?,
                        artist_match_only = ?, filter_rules_json = ?, catalog_version = ?,
                        enabled = ?, last_sync_at = ?, last_error = '', updated_at = ?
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
                        now,
                        aid,
                    ),
                )
                conn.execute(
                    "DELETE FROM subscription_items WHERE artist_id = ? AND state NOT IN ('imported', 'queued')",
                    (aid,),
                )
                conn.execute("DELETE FROM synced_albums WHERE artist_id = ?", (aid,))

                kept_refs = {
                    str(r[0])
                    for r in conn.execute("SELECT ref_id FROM subscription_items WHERE artist_id = ?", (aid,)).fetchall()
                }
                for alb in to_fetch:
                    cid = str(alb["album_id"])
                    if cid not in fetched:
                        continue
                    is_single = 1 if alb.get("is_single") else 0
                    is_comp = 1 if alb.get("is_compilation") else 0
                    for tr in fetched[cid]:
                        title = clean_one_line(tr.get("title"), 300)
                        artist = clean_one_line(tr.get("artist"), 200)
                        album_name = clean_one_line(tr.get("album") or alb.get("name"), 300)
                        ref_id = str(tr.get("ref_id") or "").strip()
                        if not title or not ref_id or ref_id in kept_refs:
                            continue
                        kept_refs.add(ref_id)
                        isrc = clean_one_line(tr.get("isrc"), 32).upper()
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
                        migrated_ov = (
                            override_by_isrc.get(isrc)
                            or override_by_album_title.get((cid, normalize_title(title)))
                            or override_by_album.get(cid)
                            or ""
                        )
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
                                clean_one_line(tr.get("genre"), 80),
                                str(tr.get("release_date") or alb.get("release_date") or ""),
                                is_single,
                                is_comp,
                                json.dumps(cats, ensure_ascii=False),
                                migrated_ov,
                                int(tr.get("duration_ms") or 0),
                                int(tr.get("track_no") or 0),
                                int(tr.get("disc_no") or 1),
                                json.dumps(tr.get("audio_traits") or [], ensure_ascii=False),
                                str(tr.get("cover_url") or alb.get("cover_url") or ""),
                                str(tr.get("view_url") or ""),
                                now,
                                now,
                            ),
                        )
                    conn.execute(
                        "INSERT OR REPLACE INTO synced_albums (artist_id, album_id, synced_at, synced_version) VALUES (?, ?, ?, ?)",
                        (aid, cid, now, CURRENT_CATALOG_VERSION),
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
        with self.db.write() as conn:
            for kind, target_id, ov in normalized:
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

        self._prune_and_reconcile(aid)
        return {"updated": int(updated), "subscription": self._get_subscription_summary(aid)}

    def sync_subscription(self, artist_id: str, *, force: bool = False) -> dict[str, Any]:
        aid = re.sub(r"\D", "", str(artist_id or ""))
        with self.db.read() as conn:
            sub = conn.execute("SELECT * FROM subscriptions WHERE artist_id = ?", (aid,)).fetchone()
        if not sub:
            raise SubscriptionError("not_found", "未找到该歌手订阅", 404)

        name = str(sub["name"] or "")
        sf = self._effective_storefront(str(sub["preferred_storefront"] or ""))
        lang = self._effective_lang()
        cat_ver = int(sub["catalog_version"] or 0) if "catalog_version" in sub.keys() else 0

        if force:
            already_synced: set[str] = set()
        else:
            with self.db.read() as conn:
                already_synced = {
                    str(r[0])
                    for r in conn.execute(
                        "SELECT album_id FROM synced_albums WHERE artist_id = ? AND synced_version >= ?",
                        (aid, CURRENT_CATALOG_VERSION),
                    ).fetchall()
                }

        all_albums, to_fetch, fetched, failed_count = self._fetch_catalog_for_artist(
            aid, sf, lang, already_synced=already_synced
        )

        now = int(time.time())
        added = 0
        with self.db.write() as conn:
            existing_rows = conn.execute(
                "SELECT ref_id, album_id, manual_override FROM subscription_items WHERE artist_id = ?",
                (aid,),
            ).fetchall()
            existing_refs = {str(r["ref_id"]) for r in existing_rows}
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

            for alb in to_fetch:
                cid = str(alb["album_id"])
                if cid not in fetched:
                    continue
                is_single = 1 if alb.get("is_single") else 0
                is_comp = 1 if alb.get("is_compilation") else 0
                for tr in fetched[cid]:
                    title = clean_one_line(tr.get("title"), 300)
                    artist = clean_one_line(tr.get("artist"), 200)
                    album_name = clean_one_line(tr.get("album") or alb.get("name"), 300)
                    ref_id = str(tr.get("ref_id") or "").strip()
                    if not title or not ref_id:
                        continue
                    isrc = clean_one_line(tr.get("isrc"), 32).upper()
                    cats = ordered_filter_categories(
                        classify_filter_categories(
                            title=title,
                            album=album_name,
                            artist=artist,
                            sub_artist_name=name,
                            is_single=bool(is_single),
                            is_compilation=bool(is_comp),
                        )
                    )
                    genre = clean_one_line(tr.get("genre"), 80)
                    release_date = str(tr.get("release_date") or alb.get("release_date") or "")
                    cover_url = str(tr.get("cover_url") or alb.get("cover_url") or "")
                    view_url = str(tr.get("view_url") or "")

                    if ref_id in existing_refs:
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
                            WHERE ref_id = ?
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
                                ref_id,
                            ),
                        )
                        continue

                    existing_refs.add(ref_id)
                    init_ov = inherited_album_ov.get(cid, "")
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

                conn.execute(
                    "INSERT OR REPLACE INTO synced_albums (artist_id, album_id, synced_at, synced_version) VALUES (?, ?, ?, ?)",
                    (aid, cid, now, CURRENT_CATALOG_VERSION),
                )

            new_cat_ver = CURRENT_CATALOG_VERSION if failed_count == 0 else cat_ver
            conn.execute(
                "UPDATE subscriptions SET last_sync_at = ?, last_error = '', catalog_version = ?, updated_at = ? WHERE artist_id = ?",
                (now, new_cat_ver, now, aid),
            )

        self._prune_and_reconcile(aid)
        summary = self._get_subscription_summary(aid)
        summary["albums_total"] = len(all_albums)
        summary["albums_fetched"] = len(fetched)
        summary["albums_failed"] = failed_count
        summary["new_tracks"] = added
        summary["storefront"] = sf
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
                    f"SELECT ref_id, album FROM subscription_items WHERE ref_id IN ({placeholders})",
                    list(dup_refs),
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
            out.append(
                {
                    "ref_id": r["ref_id"],
                    "artist_id": r["artist_id"],
                    "apple_song_id": r["apple_song_id"],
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
        refs: list[str] = []
        for r in rows:
            ref = str(r["ref_id"])
            sf = ""
            parts = ref.split(":")
            if len(parts) == 3 and parts[0] == "am":
                sf = parts[1]
            sf = sf or str(r["sub_sf"] or "") or self.pool.default_storefront()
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
            refs.append(ref)

        res = self.queue.enqueue_batch(payloads, user_id=user_id, exists_fn=self._build_library_matcher())
        now = int(time.time())
        with self.db.write() as conn:
            for ref in refs:
                conn.execute(
                    "UPDATE subscription_items SET state = 'queued', updated_at = ? WHERE ref_id = ?",
                    (now, ref),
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
