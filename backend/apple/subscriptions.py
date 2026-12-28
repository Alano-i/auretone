"""Artist subscriptions, smart studio filtering, library reconciliation, and Apple Music URL parser."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from backend.apple.account_pool import AccountPool
from backend.apple.amp_client import AmpCatalogClient, parse_apple_music_url
from backend.apple.storefronts import normalize_storefront
from backend.db import Database
from backend.pipeline.filters import (
    artist_matches,
    clean_one_line,
    is_non_studio,
    is_remix,
    is_soundtrack,
)
from backend.workers.queue import JobQueueWorker


logger = logging.getLogger(__name__)


class SubscriptionError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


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

    def _prune_and_reconcile(self, artist_id: str | None = None) -> int:
        """Reconcile item states with the local library, both ways.

        Open items found in the tracks table become imported; imported items whose file is gone become pending
        again; whatever ends up pending but hits a filter switch becomes skipped.
        """
        with self.db.read() as conn:
            sub_rows = conn.execute(
                "SELECT artist_id, name, skip_soundtracks, artist_match_only FROM subscriptions"
            ).fetchall()
            sub_map = {
                str(r["artist_id"]): (
                    str(r["name"] or ""),
                    bool(r["skip_soundtracks"]),
                    bool(r["artist_match_only"]),
                )
                for r in sub_rows
            }
            sql = "SELECT * FROM subscription_items WHERE state IN ('pending', 'queued', 'imported')"
            args: list[Any] = []
            if artist_id:
                sql += " AND artist_id = ?"
                args.append(artist_id)
            rows = conn.execute(sql, args).fetchall()

        if not rows:
            return 0
        in_library = self.queue.library_matcher()
        updates: list[tuple[str, str, str]] = []
        for r in rows:
            ref_id = str(r["ref_id"])
            state = str(r["state"])
            sub_name, skip_ost, match_artist = sub_map.get(str(r["artist_id"]), ("", True, True))
            # Check if already present in local /music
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
            if exists:
                new_state = "imported"
            elif state == "queued":
                new_state = "queued"
            elif (
                is_non_studio(r["title"])
                or is_non_studio(r["album"])
                or is_remix(r["title"])
                or (skip_ost and (is_soundtrack(r["album"]) or is_soundtrack(r["title"])))
                or (match_artist and sub_name and not artist_matches(sub_name, r["artist"]))
            ):
                new_state = "skipped"
            else:
                new_state = "pending"
            if new_state != state:
                updates.append((new_state, ref_id, state))

        if not updates:
            return 0
        now = int(time.time())
        with self.db.write() as conn:
            for new_state, ref_id, old_state in updates:
                conn.execute(
                    "UPDATE subscription_items SET state = ?, updated_at = ? WHERE ref_id = ? AND state = ?",
                    (new_state, now, ref_id, old_state),
                )
        return len(updates)

    def list_subscriptions(self) -> list[dict[str, Any]]:
        self._prune_and_reconcile()
        with self.db.read() as conn:
            subs = conn.execute("SELECT * FROM subscriptions ORDER BY created_at DESC").fetchall()
            out: list[dict[str, Any]] = []
            for sub in subs:
                aid = str(sub["artist_id"])
                counts = dict(
                    conn.execute(
                        "SELECT state, COUNT(*) FROM subscription_items WHERE artist_id = ? GROUP BY state",
                        (aid,),
                    ).fetchall()
                )
                skipped = int(counts.get("skipped", 0))
                total = sum(int(v) for k, v in counts.items() if k != "skipped")
                out.append(
                    {
                        "artist_id": aid,
                        "name": sub["name"],
                        "preferred_storefront": sub["preferred_storefront"],
                        "include_singles": bool(sub["include_singles"]),
                        "skip_soundtracks": bool(sub["skip_soundtracks"]),
                        "artist_match_only": bool(sub["artist_match_only"]),
                        "enabled": bool(sub["enabled"]),
                        "last_sync_at": int(sub["last_sync_at"] or 0),
                        "last_error": sub["last_error"] or "",
                        "total": total,
                        "pending": int(counts.get("pending", 0)),
                        "queued": int(counts.get("queued", 0)),
                        "imported": int(counts.get("imported", 0)),
                        "skipped": skipped,
                        "unavailable": int(counts.get("unavailable", 0)),
                    }
                )
        return out

    def add_subscription(
        self,
        artist_id: str,
        *,
        name: str = "",
        preferred_storefront: str = "",
        include_singles: bool = True,
        skip_soundtracks: bool = True,
        artist_match_only: bool = True,
        sync_now: bool = True,
    ) -> dict[str, Any]:
        aid = re.sub(r"\D", "", str(artist_id or ""))
        if not aid or len(aid) > 18:
            raise SubscriptionError("invalid_artist_id", "无效的 Apple Music 歌手 ID")
        sf = normalize_storefront(preferred_storefront)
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
                    skip_soundtracks, artist_match_only, enabled, last_sync_at, last_error, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, 0, '', ?, ?)
                ON CONFLICT(artist_id) DO UPDATE SET
                    name = excluded.name,
                    preferred_storefront = excluded.preferred_storefront,
                    include_singles = excluded.include_singles,
                    skip_soundtracks = excluded.skip_soundtracks,
                    artist_match_only = excluded.artist_match_only,
                    enabled = 1,
                    updated_at = excluded.updated_at
                """,
                (
                    aid,
                    clean_name,
                    sf,
                    1 if include_singles else 0,
                    1 if skip_soundtracks else 0,
                    1 if artist_match_only else 0,
                    now,
                    now,
                ),
            )
        if sync_now:
            return self.sync_subscription(aid, force=False)
        return {"artist_id": aid, "name": clean_name, "synced": False}

    def update_subscription(
        self,
        artist_id: str,
        *,
        preferred_storefront: str | None = None,
        include_singles: bool | None = None,
        skip_soundtracks: bool | None = None,
        artist_match_only: bool | None = None,
        enabled: bool | None = None,
    ) -> dict[str, Any]:
        aid = re.sub(r"\D", "", str(artist_id or ""))
        now = int(time.time())
        with self.db.write() as conn:
            row = conn.execute("SELECT * FROM subscriptions WHERE artist_id = ?", (aid,)).fetchone()
            if not row:
                raise SubscriptionError("not_found", "未找到该歌手订阅", 404)
            sf = row["preferred_storefront"] if preferred_storefront is None else normalize_storefront(preferred_storefront)
            inc = row["include_singles"] if include_singles is None else (1 if include_singles else 0)
            ost = row["skip_soundtracks"] if skip_soundtracks is None else (1 if skip_soundtracks else 0)
            amo = row["artist_match_only"] if artist_match_only is None else (1 if artist_match_only else 0)
            en = row["enabled"] if enabled is None else (1 if enabled else 0)
            conn.execute(
                """
                UPDATE subscriptions
                SET preferred_storefront = ?, include_singles = ?, skip_soundtracks = ?,
                    artist_match_only = ?, enabled = ?, updated_at = ?
                WHERE artist_id = ?
                """,
                (sf, inc, ost, amo, en, now, aid),
            )
        self._prune_and_reconcile(aid)
        return next((s for s in self.list_subscriptions() if s["artist_id"] == aid), {"artist_id": aid})

    def remove_subscription(self, artist_id: str) -> None:
        aid = re.sub(r"\D", "", str(artist_id or ""))
        with self.db.write() as conn:
            changed = conn.execute("DELETE FROM subscriptions WHERE artist_id = ?", (aid,)).rowcount
        if not changed:
            raise SubscriptionError("not_found", "未找到该歌手订阅", 404)

    def sync_subscription(self, artist_id: str, *, force: bool = False) -> dict[str, Any]:
        aid = re.sub(r"\D", "", str(artist_id or ""))
        with self.db.read() as conn:
            sub = conn.execute("SELECT * FROM subscriptions WHERE artist_id = ?", (aid,)).fetchone()
        if not sub:
            raise SubscriptionError("not_found", "未找到该歌手订阅", 404)

        name = str(sub["name"] or "")
        sf = self._effective_storefront(str(sub["preferred_storefront"] or ""))
        lang = self._effective_lang()
        include_singles = bool(sub["include_singles"])
        skip_soundtracks = bool(sub["skip_soundtracks"])
        artist_match_only = bool(sub["artist_match_only"])

        albums = self.amp.artist_albums(aid, sf, lang, limit=200)
        kept_albums: list[dict[str, Any]] = []
        seen_aids: set[str] = set()
        for alb in albums:
            cid = str(alb.get("album_id") or "").strip()
            aname = clean_one_line(alb.get("name"), 300)
            if not cid or cid in seen_aids or not aname or is_non_studio(aname):
                continue
            if skip_soundtracks and is_soundtrack(aname):
                continue
            if alb.get("is_compilation"):
                continue
            if alb.get("is_single") and not include_singles:
                continue
            seen_aids.add(cid)
            kept_albums.append(alb)

        if force:
            already_synced: set[str] = set()
        else:
            with self.db.read() as conn:
                already_synced = {
                    str(r[0])
                    for r in conn.execute("SELECT album_id FROM synced_albums WHERE artist_id = ?", (aid,)).fetchall()
                }
        to_fetch = [a for a in kept_albums if str(a["album_id"]) not in already_synced]

        fetched: dict[str, list[dict[str, Any]]] = {}
        if to_fetch:
            with ThreadPoolExecutor(max_workers=min(6, len(to_fetch))) as pool:
                futs = {pool.submit(self.amp.album_tracks, str(a["album_id"]), sf, lang): str(a["album_id"]) for a in to_fetch}
                for fut, cid in futs.items():
                    try:
                        fetched[cid] = fut.result()
                    except Exception:
                        continue

        now = int(time.time())
        added = 0
        with self.db.write() as conn:
            existing_rows = conn.execute(
                "SELECT ref_id, isrc, title, album FROM subscription_items WHERE artist_id = ?", (aid,)
            ).fetchall()
            existing_refs = {str(r["ref_id"]) for r in existing_rows}
            seen_isrc = {str(r["isrc"]).upper() for r in existing_rows if r["isrc"]}
            seen_tk = {f"{str(r['title']).lower()}|{str(r['album']).lower()}" for r in existing_rows if not r["isrc"]}

            for alb in to_fetch:
                cid = str(alb["album_id"])
                if cid not in fetched:
                    continue
                for tr in fetched[cid]:
                    title = clean_one_line(tr.get("title"), 300)
                    artist = clean_one_line(tr.get("artist"), 200)
                    album_name = clean_one_line(tr.get("album") or alb.get("name"), 300)
                    if not title or is_non_studio(title) or is_remix(title):
                        continue
                    if skip_soundtracks and is_soundtrack(title):
                        continue
                    if artist_match_only and name and not artist_matches(name, artist):
                        continue
                    ref_id = str(tr.get("ref_id") or "")
                    if not ref_id or ref_id in existing_refs:
                        continue
                    isrc = clean_one_line(tr.get("isrc"), 32).upper()
                    tkey = f"{title.lower()}|{album_name.lower()}"
                    if isrc and isrc in seen_isrc:
                        continue
                    if not isrc and tkey in seen_tk:
                        continue
                    if isrc:
                        seen_isrc.add(isrc)
                    else:
                        seen_tk.add(tkey)
                    existing_refs.add(ref_id)

                    already_local = self.queue.find_existing_track(
                        {
                            "isrc": isrc,
                            "apple_song_id": tr.get("apple_song_id"),
                            "title": title,
                            "artist": artist,
                            "album_artist": name or artist,
                            "album": album_name,
                        }
                    )
                    init_state = "imported" if already_local else "pending"
                    conn.execute(
                        """
                        INSERT INTO subscription_items (
                            ref_id, artist_id, apple_song_id, isrc, title, artist, album, album_id,
                            genre, release_date, is_single, duration_ms, track_no, disc_no,
                            audio_traits_json, cover_url, view_url, state, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                            1 if alb.get("is_single") else 0,
                            int(tr.get("duration_ms") or 0),
                            int(tr.get("track_no") or 0),
                            int(tr.get("disc_no") or 1),
                            json.dumps(tr.get("audio_traits") or [], ensure_ascii=False),
                            str(tr.get("cover_url") or alb.get("cover_url") or ""),
                            str(tr.get("view_url") or ""),
                            init_state,
                            now,
                            now,
                        ),
                    )
                    added += 1
                conn.execute(
                    "INSERT OR REPLACE INTO synced_albums (artist_id, album_id, synced_at) VALUES (?, ?, ?)",
                    (aid, cid, now),
                )
            conn.execute(
                "UPDATE subscriptions SET last_sync_at = ?, last_error = '', updated_at = ? WHERE artist_id = ?",
                (now, now, aid),
            )

        self._prune_and_reconcile(aid)
        summary = next((s for s in self.list_subscriptions() if s["artist_id"] == aid), {"artist_id": aid})
        summary["albums_total"] = len(kept_albums)
        summary["albums_fetched"] = len(fetched)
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

    def list_items(self, artist_id: str, *, state: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        aid = re.sub(r"\D", "", str(artist_id or ""))
        self._prune_and_reconcile(aid)
        sql = "SELECT * FROM subscription_items WHERE artist_id = ?"
        args: list[Any] = [aid]
        if state:
            sql += " AND state = ?"
            args.append(state)
        sql += " ORDER BY is_single ASC, release_date DESC, album ASC, disc_no ASC, track_no ASC LIMIT ?"
        args.append(max(1, min(1000, int(limit))))
        with self.db.read() as conn:
            rows = conn.execute(sql, args).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                traits = json.loads(r["audio_traits_json"] or "[]")
            except Exception:
                traits = []
            out.append(
                {
                    "ref_id": r["ref_id"],
                    "artist_id": r["artist_id"],
                    "apple_song_id": r["apple_song_id"],
                    "isrc": r["isrc"],
                    "title": r["title"],
                    "artist": r["artist"],
                    "album": r["album"],
                    "genre": r["genre"] or "",
                    "release_date": r["release_date"],
                    "is_single": bool(r["is_single"]),
                    "duration_ms": int(r["duration_ms"]),
                    "track_no": int(r["track_no"]),
                    "disc_no": int(r["disc_no"]),
                    "audio_traits": traits,
                    "cover_url": r["cover_url"],
                    "view_url": r["view_url"],
                    "state": r["state"],
                }
            )
        return out

    def enqueue_pending(self, *, artist_id: str | None = None, user_id: str = "") -> dict[str, Any]:
        aid = re.sub(r"\D", "", str(artist_id or "")) if artist_id else None
        self._prune_and_reconcile(aid)
        sql = (
            "SELECT i.*, s.name AS sub_name, s.preferred_storefront AS sub_sf "
            "FROM subscription_items i JOIN subscriptions s ON s.artist_id = i.artist_id "
            "WHERE i.state = 'pending'"
        )
        args: list[Any] = []
        if aid:
            sql += " AND i.artist_id = ?"
            args.append(aid)
        sql += " ORDER BY i.is_single ASC, i.release_date ASC, i.disc_no ASC, i.track_no ASC"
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

        res = self.queue.enqueue_batch(payloads, user_id=user_id)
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
