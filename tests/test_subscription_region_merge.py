"""Tests for multi-region automatic artist subscription merging, subset coverage, failover, and v0.7.3 upgrade/rollback."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.config import AuretoneConfig
from backend.db import Database
from backend.pipeline.audio import write_tags_and_cover


def _mk_album(
    album_id: str,
    name: str,
    *,
    artist: str = "Nova Quartet",
    release_date: str = "2022-06-01",
    is_single: bool = False,
    is_compilation: bool = False,
) -> dict[str, Any]:
    return {
        "id": album_id,
        "attributes": {
            "name": name,
            "artistName": artist,
            "releaseDate": release_date,
            "isSingle": is_single,
            "isCompilation": is_compilation,
            "trackCount": 1,
            "genreNames": ["Pop"],
            "artwork": {"url": f"https://is1-ssl.mzstatic.com/image/thumb/{album_id}/{{w}}x{{h}}bb.jpg", "width": 1200, "height": 1200},
            "url": f"https://music.apple.com/us/album/{album_id}",
        },
    }


def _mk_track(
    song_id: str,
    title: str,
    album: str,
    album_id: str,
    *,
    artist: str = "Nova Quartet",
    isrc: str = "",
    storefront: str = "us",
    release_date: str = "2022-06-01",
    track_no: int = 1,
    disc_no: int = 1,
    duration_ms: int = 215000,
) -> dict[str, Any]:
    return {
        "id": song_id,
        "type": "songs",
        "attributes": {
            "name": title,
            "artistName": artist,
            "albumName": album,
            "albumArtistName": artist,
            "isrc": isrc,
            "releaseDate": release_date,
            "trackNumber": track_no,
            "discNumber": disc_no,
            "durationInMillis": duration_ms,
            "genreNames": ["Pop"],
            "audioTraits": ["lossless"],
            "artwork": {"url": f"https://is1-ssl.mzstatic.com/image/thumb/{album_id}/{{w}}x{{h}}bb.jpg", "width": 1200, "height": 1200},
            "url": f"https://music.apple.com/{storefront.lower()}/album/{album_id}?i={song_id}",
        },
    }


class MultiRegionMockCatalog:
    """In-memory multi-storefront Apple Music catalog mock with request counters and fault injection."""

    def __init__(self) -> None:
        self.artists: dict[tuple[str, str], dict[str, Any]] = {}
        self.albums: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.tracks: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.search_hits: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.fail_artist_albums: set[tuple[str, str]] = set()
        self.fail_albums: set[tuple[str, str]] = set()
        self.fail_search: set[str] = set()
        self.album_track_hits: list[tuple[str, str]] = []
        self.artist_album_hits: list[tuple[str, str]] = []
        self.search_requests: list[tuple[str, str]] = []
        self._lock = threading.Lock()

        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _json(self, code: int, obj: dict[str, Any]) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                segs = [s for s in parsed.path.split("/") if s]
                qs = urllib.parse.parse_qs(parsed.query)
                if len(segs) == 4 and segs[:2] == ["v1", "catalog"] and segs[3] == "search":
                    sf = segs[2].lower()
                    term = (qs.get("term") or [""])[0]
                    with parent._lock:
                        parent.search_requests.append((sf, term))
                        if sf in parent.fail_search:
                            return self._json(500, {"error": "search boom"})
                        found = list(parent.search_hits.get((sf, term), []))
                    return self._json(200, {"results": {"artists": {"data": found}}})

                if len(segs) >= 5 and segs[:2] == ["v1", "catalog"]:
                    sf = segs[2].lower()
                    kind = segs[3]
                    rid = segs[4]
                    if kind == "artists" and len(segs) == 5:
                        with parent._lock:
                            art = parent.artists.get((sf, rid))
                        if not art:
                            return self._json(404, {"error": "not found"})
                        return self._json(200, {"data": [art]})
                    if kind == "artists" and len(segs) == 6 and segs[5] == "albums":
                        with parent._lock:
                            parent.artist_album_hits.append((sf, rid))
                            if (sf, rid) in parent.fail_artist_albums:
                                return self._json(500, {"error": "upstream artist error"})
                            albs = parent.albums.get((sf, rid))
                        if albs is None:
                            return self._json(404, {"error": "artist not in region"})
                        return self._json(200, {"data": list(albs)})
                    if kind == "albums" and len(segs) == 6 and segs[5] == "tracks":
                        with parent._lock:
                            parent.album_track_hits.append((sf, rid))
                            if (sf, rid) in parent.fail_albums:
                                return self._json(500, {"error": "album boom"})
                            trs = parent.tracks.get((sf, rid))
                        if trs is None:
                            return self._json(404, {"error": "album not found"})
                        return self._json(200, {"data": list(trs)})
                return self._json(404, {"error": "not found"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def register_artist(self, sf: str, artist_id: str, name: str, albums: list[dict[str, Any]]) -> None:
        cc = sf.lower()
        with self._lock:
            self.artists[(cc, artist_id)] = {
                "id": artist_id,
                "attributes": {"name": name, "genreNames": ["Pop"]},
            }
            self.albums[(cc, artist_id)] = list(albums)

    def register_tracks(self, sf: str, album_id: str, tracks: list[dict[str, Any]]) -> None:
        with self._lock:
            self.tracks[(sf.lower(), album_id)] = list(tracks)

    def register_search(self, sf: str, term: str, artists: list[dict[str, Any]]) -> None:
        with self._lock:
            self.search_hits[(sf.lower(), term)] = list(artists)

    def reset_hits(self) -> None:
        with self._lock:
            self.album_track_hits.clear()
            self.artist_album_hits.clear()
            self.search_requests.clear()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


def _add_ready_account(
    app: Any,
    label: str,
    storefront: str,
    *,
    priority: int = 10,
    daily_limit: int = 500,
    enabled: bool = True,
    ready: bool = True,
) -> dict[str, Any]:
    rt = app.state.rt
    acc = rt.pool.add_account(label, storefront=storefront, priority=priority, daily_limit=daily_limit)
    if ready:
        sf_dir = Path(acc["state_dir"])
        (sf_dir / "session.json").write_text(json.dumps({"storefront": storefront}), encoding="utf-8")
    if not enabled:
        rt.pool.update_account(acc["id"], enabled=False)
    return rt.pool.get_account(acc["id"])


def _make_flac(path: Path, *, title: str, artist: str, album: str, isrc: str = "", album_artist: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", "0.15",
            "-c:a", "flac", str(path),
        ],
        check=True,
    )
    write_tags_and_cover(
        path,
        meta={
            "title": title,
            "artists": [artist],
            "album": album,
            "album_artist": album_artist or artist,
            "isrc": isrc,
        },
    )


def _make_client(tmp_path: Path, amp_base: str) -> tuple[TestClient, Any]:
    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        admin_user="admin",
        admin_password="admin-password",
        amp_api_base=amp_base,
        amp_token_override="fake-jwt",
        start_worker=False,
    )
    app = create_app(cfg)
    return TestClient(app), app


# ---------------------------------------------------------------------------
# 1. Core merge rules: ISRC dedup, title+version dedup, live preserved, subset coverage, _dedup_rank
# ---------------------------------------------------------------------------


def test_multi_region_merge_rules_isrc_title_version_live_and_subset_coverage(tmp_path: Path) -> None:
    amp = MultiRegionMockCatalog()
    try:
        # Primary (US):
        # - Regular album 101:
        #     "Dawn Light" (song 1001, ISRC_DAWN) -> CN has different song_id 9001, same ISRC -> MUST NOT insert CN copy
        #     "Paper Plane" (song 1002, ISRC_US_PP) -> CN has DIFFERENT ISRC_CN_PP, same title+version -> MUST NOT insert CN copy
        # - Compilation album 102 (is_compilation=True):
        #     "Velvet Sky" (song 1003, ISRC_VELVET) -> CN has it on a REGULAR album -> subset {"compilation"} <= set() is FALSE -> MUST KEEP CN copy!
        amp.register_artist(
            "us",
            "10001",
            "Nova Quartet",
            [
                _mk_album("101", "First Horizon", artist="Nova Quartet", release_date="2021-05-01"),
                _mk_album("102", "Selected Works", artist="Nova Quartet", release_date="2023-01-01", is_compilation=True),
            ],
        )
        amp.register_tracks(
            "us",
            "101",
            [
                _mk_track("1001", "Dawn Light", "First Horizon", "101", artist="Nova Quartet", isrc="ISRC_DAWN", storefront="us", track_no=1),
                _mk_track("1002", "Paper Plane", "First Horizon", "101", artist="Nova Quartet", isrc="ISRC_US_PP", storefront="us", track_no=2),
            ],
        )
        amp.register_tracks(
            "us",
            "102",
            [
                _mk_track("1003", "Velvet Sky", "Selected Works", "102", artist="Nova Quartet", isrc="ISRC_VELVET", storefront="us", track_no=1),
            ],
        )

        # Supplement (CN):
        # - Regular album 901:
        #     "晨光" (song 9001, ISRC_DAWN) -> different Apple ID & localized title, SAME ISRC -> covered, NOT inserted!
        #     "Paper Plane" (song 9002, ISRC_CN_PP) -> different Apple ID & DIFFERENT ISRC, same normalized title + studio flags -> covered, NOT inserted!
        #     "Harbor Mist" (song 9003, ISRC_CN_ONLY) -> CN-exclusive -> INSERTED (is_supplement=True)!
        # - Regular album 902:
        #     "Velvet Sky" (song 9004, ISRC_VELVET) -> primary only had compilation, CN has regular studio -> INSERTED (is_supplement=True)!
        # - Live tour album 903:
        #     "Dawn Light" (song 9005, ISRC_CN_LIVE) -> same title, LIVE version flags -> NOT same recording -> INSERTED (skipped by live filter, becomes pending when live=True)!
        amp.register_artist(
            "cn",
            "10001",
            "Nova Quartet",
            [
                _mk_album("901", "First Horizon CN", artist="Nova Quartet", release_date="2021-05-01"),
                _mk_album("902", "Velvet Album", artist="Nova Quartet", release_date="2020-08-01"),
                _mk_album("903", "World Tour 2022", artist="Nova Quartet", release_date="2022-10-01"),
            ],
        )
        amp.register_tracks(
            "cn",
            "901",
            [
                _mk_track("9001", "晨光", "First Horizon CN", "901", artist="Nova Quartet", isrc="ISRC_DAWN", storefront="cn", track_no=1),
                _mk_track("9002", "Paper Plane", "First Horizon CN", "901", artist="Nova Quartet", isrc="ISRC_CN_PP", storefront="cn", track_no=2),
                _mk_track("9003", "Harbor Mist", "First Horizon CN", "901", artist="Nova Quartet", isrc="ISRC_CN_ONLY", storefront="cn", track_no=3),
            ],
        )
        amp.register_tracks(
            "cn",
            "902",
            [
                _mk_track("9004", "Velvet Sky", "Velvet Album", "902", artist="Nova Quartet", isrc="ISRC_VELVET", storefront="cn", track_no=1),
            ],
        )
        amp.register_tracks(
            "cn",
            "903",
            [
                _mk_track("9005", "Dawn Light", "World Tour 2022", "903", artist="Nova Quartet", isrc="ISRC_CN_LIVE", storefront="cn", track_no=1),
            ],
        )

        cli, app = _make_client(tmp_path, amp.base)
        with cli:
            _add_ready_account(app, "US Primary", "US", priority=10)
            _add_ready_account(app, "CN Supplement", "CN", priority=20)
            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})

            res = cli.post("/api/subscriptions", json={"artist_id": "10001", "name": "Nova Quartet", "preferred_storefront": ""})
            assert res.status_code == 200, res.text
            sub = res.json()["subscription"]

            assert sub["storefronts"] == ["US", "CN"]
            assert sub["total"] == 4  # Dawn Light (US), Paper Plane (US), Harbor Mist (CN), Velvet Sky (CN)
            assert sub["pending"] == 4
            assert sub["supplement_total"] == 2  # Harbor Mist + Velvet Sky (live Dawn Light is skipped -> NOT counted!)
            assert sub["supplement_counts"] == {"CN": 2}
            assert sub["duplicates"] == 0  # covered CN copies were NOT inserted into subscription_items!

            items = {it["ref_id"]: it for it in cli.get("/api/subscriptions/10001/items").json()["items"]}
            assert "am:CN:9001" not in items  # different song_id, same ISRC -> not inserted
            assert "am:CN:9002" not in items  # different ISRC, same title+version -> not inserted
            assert "am:CN:9003" in items and items["am:CN:9003"]["state"] == "pending" and items["am:CN:9003"]["is_supplement"] is True
            assert items["am:CN:9003"]["storefront"] == "CN"
            assert "am:CN:9004" in items and items["am:CN:9004"]["state"] == "pending" and items["am:CN:9004"]["is_supplement"] is True
            assert "am:US:1003" in items and items["am:US:1003"]["state"] == "skipped" and items["am:US:1003"]["is_supplement"] is False
            assert "am:CN:9005" in items and items["am:CN:9005"]["state"] == "skipped"  # live track kept as skipped, not dropped as duplicate!

            # Enabling live makes CN live Dawn Light enter pending (NOT deduplicated against studio Dawn Light)
            p_live = cli.patch("/api/subscriptions/10001", json={"filter_rules": {"live": True}}).json()["subscription"]
            assert p_live["pending"] == 5
            assert p_live["supplement_total"] == 3  # now includes CN live Dawn Light
            items_live = {it["ref_id"]: it for it in cli.get("/api/subscriptions/10001/items").json()["items"]}
            assert items_live["am:CN:9005"]["state"] == "pending"
            assert items_live["am:CN:9005"]["is_duplicate"] is False

            # Enabling compilation: both US compilation and CN studio Velvet Sky are now eligible ->
            # primary storefront (US) wins over supplement (CN) even across album tiers!
            p_comp = cli.patch("/api/subscriptions/10001", json={"filter_rules": {"compilation": True}}).json()["subscription"]
            assert p_comp["pending"] == 5  # still 5, NOT 6
            items_comp = {it["ref_id"]: it for it in cli.get("/api/subscriptions/10001/items").json()["items"]}
            assert items_comp["am:US:1003"]["state"] == "pending" and items_comp["am:US:1003"]["is_duplicate"] is False
            assert items_comp["am:CN:9004"]["state"] == "skipped" and items_comp["am:CN:9004"]["is_duplicate"] is True
            assert items_comp["am:CN:9004"]["duplicate_of"] == "am:US:1003"

            # No jobs auto-created by sync or rule edits
            assert cli.get("/api/jobs").json()["items"] == []
    finally:
        amp.close()


# ---------------------------------------------------------------------------
# 2. Primary region unaffected by daily quota exhaustion or 429 cooldown
# ---------------------------------------------------------------------------


def test_subscription_storefronts_unaffected_by_quota_exhaustion_or_cooldown(tmp_path: Path) -> None:
    amp = MultiRegionMockCatalog()
    try:
        amp.register_artist("us", "10002", "Lumen Echo", [_mk_album("201", "US LP", artist="Lumen Echo")])
        amp.register_tracks("us", "201", [_mk_track("2001", "Signal", "US LP", "201", artist="Lumen Echo", isrc="ISRC_SIG", storefront="us")])
        amp.register_artist("cn", "10002", "Lumen Echo", [_mk_album("202", "CN LP", artist="Lumen Echo")])
        amp.register_tracks(
            "cn",
            "202",
            [
                _mk_track("2901", "Signal", "CN LP", "202", artist="Lumen Echo", isrc="ISRC_SIG", storefront="cn", track_no=1),
                _mk_track("2902", "Lantern", "CN LP", "202", artist="Lumen Echo", isrc="ISRC_LAN", storefront="cn", track_no=2),
            ],
        )

        cli, app = _make_client(tmp_path, amp.base)
        with cli:
            rt = app.state.rt
            us_acc = _add_ready_account(app, "US Main", "US", priority=10, daily_limit=1)
            _add_ready_account(app, "CN Backup", "CN", priority=20, daily_limit=500)
            _add_ready_account(app, "JP Disabled", "JP", priority=5, enabled=False)
            _add_ready_account(app, "TW NotReady", "TW", priority=6, ready=False)

            # Exhaust US quota AND put US into 429 cooldown!
            rt.pool.record_success(us_acc["id"])
            rt.pool.record_failure(us_acc["id"], "HTTP 429", rate_limited=True)

            # default_storefront() still shifts to CN (for search/discover/playback), untouched!
            assert rt.pool.default_storefront() == "CN"
            # subscription_storefronts() MUST still put US first, CN second, ignoring disabled/not-ready accounts!
            assert rt.pool.subscription_storefronts() == ["US", "CN"]

            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})
            res = cli.post("/api/subscriptions", json={"artist_id": "10002", "name": "Lumen Echo", "preferred_storefront": ""})
            assert res.status_code == 200
            sub = res.json()["subscription"]
            assert sub["storefronts"] == ["US", "CN"]
            assert sub["storefront"] == "US"
            assert sub["supplement_total"] == 1

            items = {it["ref_id"]: it for it in cli.get("/api/subscriptions/10002/items").json()["items"]}
            assert "am:US:2001" in items and items["am:US:2001"]["is_supplement"] is False
            assert "am:CN:2901" not in items  # covered by US primary
            assert "am:CN:2902" in items and items["am:CN:2902"]["is_supplement"] is True
    finally:
        amp.close()


# ---------------------------------------------------------------------------
# 3. Supplement failure (network & partial), supplement 404, primary missing artist, primary failure
# ---------------------------------------------------------------------------


def test_supplement_failure_preserves_items_404_is_normal_and_primary_missing_fallback(tmp_path: Path) -> None:
    amp = MultiRegionMockCatalog()
    try:
        # Artist A (10003): in both US and CN
        amp.register_artist("us", "10003", "Velvet Harbor", [_mk_album("301", "Harbor I", artist="Velvet Harbor")])
        amp.register_tracks("us", "301", [_mk_track("3001", "Tide", "Harbor I", "301", artist="Velvet Harbor", isrc="VH_01", storefront="us")])
        amp.register_artist(
            "cn",
            "10003",
            "Velvet Harbor",
            [
                _mk_album("302", "Harbor Bonus", artist="Velvet Harbor"),
                _mk_album("303", "Harbor Extra", artist="Velvet Harbor"),
            ],
        )
        amp.register_tracks("cn", "302", [_mk_track("3901", "Anchor", "Harbor Bonus", "302", artist="Velvet Harbor", isrc="VH_CN1", storefront="cn")])
        amp.register_tracks("cn", "303", [_mk_track("3902", "Beacon", "Harbor Extra", "303", artist="Velvet Harbor", isrc="VH_CN2", storefront="cn")])

        # Artist B (10004): in US only, 404 in CN
        amp.register_artist("us", "10004", "Solstice Duo", [_mk_album("401", "Equinox", artist="Solstice Duo")])
        amp.register_tracks("us", "401", [_mk_track("4001", "Zenith", "Equinox", "401", artist="Solstice Duo", isrc="SD_01", storefront="us")])

        # Artist C (10005): NOT in US (404), ONLY in CN
        amp.register_artist("cn", "10005", "Jade Pavilion", [_mk_album("501", "Bamboo Wind", artist="Jade Pavilion")])
        amp.register_tracks("cn", "501", [_mk_track("5901", "Cloud Tea", "Bamboo Wind", "501", artist="Jade Pavilion", isrc="JP_CN1", storefront="cn")])

        cli, app = _make_client(tmp_path, amp.base)
        with cli:
            _add_ready_account(app, "US Main", "US", priority=10)
            _add_ready_account(app, "CN Sup", "CN", priority=20)
            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})

            # --- Case 1: Initial sync of Artist A with CN partial album failure (303 fails, 302 succeeds) ---
            amp.fail_albums.add(("cn", "303"))
            s1 = cli.post("/api/subscriptions", json={"artist_id": "10003", "name": "Velvet Harbor"}).json()["subscription"]
            assert s1["pending"] == 2  # Tide (US) + Anchor (CN 302)
            assert s1["supplement_total"] == 1
            assert "国区" in s1["sync_warning"] and "1" in s1["sync_warning"]
            assert s1["last_error"] == ""

            # Next sync: CN completely down (500 on artist albums) while US adds a new album containing Drift AND Anchor ->
            # US commits new tracks, warning recorded, AND previously supplemented Anchor (am:CN:3901) MUST NOT be cleared while CN is failing!
            amp.albums[("us", "10003")].append(_mk_album("304", "Harbor II", artist="Velvet Harbor"))
            amp.register_tracks(
                "us",
                "304",
                [
                    _mk_track("3002", "Drift", "Harbor II", "304", artist="Velvet Harbor", isrc="VH_02", storefront="us", track_no=1),
                    _mk_track("3003", "Anchor", "Harbor II", "304", artist="Velvet Harbor", isrc="VH_CN1", storefront="us", track_no=2),
                ],
            )
            amp.fail_artist_albums.add(("cn", "10003"))
            s2 = cli.post("/api/subscriptions/10003/sync").json()["subscription"]
            assert s2["pending"] == 3  # Tide + Drift + Anchor (US primary wins dedup, CN Anchor still preserved in table!)
            assert "国区目录读取失败" in s2["sync_warning"]
            items_s2 = {it["ref_id"] for it in cli.get("/api/subscriptions/10003/items").json()["items"]}
            assert {"am:US:3001", "am:US:3002", "am:US:3003", "am:CN:3901"} == items_s2

            # CN recovers (both artist_albums and album 303 work) -> failed album 303 auto-retried, covered CN Anchor cleaned up, warning cleared!
            amp.fail_artist_albums.discard(("cn", "10003"))
            amp.fail_albums.discard(("cn", "303"))
            s3 = cli.post("/api/subscriptions/10003/sync").json()["subscription"]
            assert s3["pending"] == 4  # Tide + Drift + Anchor (US) + Beacon (CN)
            assert s3["supplement_total"] == 1  # Beacon (CN)
            assert s3["sync_warning"] == ""
            items_s3 = {it["ref_id"] for it in cli.get("/api/subscriptions/10003/items").json()["items"]}
            assert {"am:US:3001", "am:US:3002", "am:US:3003", "am:CN:3902"} == items_s3

            # Primary failure: US fails (500) -> whole sync fails, existing items preserved!
            amp.fail_artist_albums.add(("us", "10003"))
            r_fail = cli.post("/api/subscriptions/10003/sync")
            assert r_fail.status_code >= 500
            items_after_fail = {it["ref_id"] for it in cli.get("/api/subscriptions/10003/items").json()["items"]}
            assert len(items_after_fail) == 4
            amp.fail_artist_albums.discard(("us", "10003"))

            # --- Case 2: Supplement 404 (Artist B not in CN) is completely normal, zero warning ---
            sb = cli.post("/api/subscriptions", json={"artist_id": "10004", "name": "Solstice Duo"}).json()["subscription"]
            assert sb["pending"] == 1
            assert sb["sync_warning"] == ""
            assert sb["last_error"] == ""
            assert sb["supplement_total"] == 0

            # --- Case 3: Primary (US) has no artist (404), CN has content -> CN promoted to effective primary ---
            sc = cli.post("/api/subscriptions", json={"artist_id": "10005"}).json()["subscription"]
            assert sc["name"] == "Jade Pavilion"  # name auto-resolved from CN fallback!
            assert sc["storefront"] == "CN"
            assert sc["pending"] == 1
            assert sc["sync_warning"] == ""
            assert sc["supplement_total"] == 0  # CN acted as primary, not supplement
            c_items = cli.get("/api/subscriptions/10005/items").json()["items"]
            assert len(c_items) == 1
            assert c_items[0]["storefront"] == "CN" and c_items[0]["is_supplement"] is False
    finally:
        amp.close()


# ---------------------------------------------------------------------------
# 4. Switching between single storefront <-> auto (including failure rollback & override migration)
# ---------------------------------------------------------------------------


def test_switch_single_storefront_and_auto_bidirectional_and_failure_safe(tmp_path: Path) -> None:
    amp = MultiRegionMockCatalog()
    try:
        amp.register_artist("us", "10006", "Cobalt Rain", [_mk_album("601", "Rain I", artist="Cobalt Rain")])
        amp.register_tracks(
            "us",
            "601",
            [
                _mk_track("6001", "Drop", "Rain I", "601", artist="Cobalt Rain", isrc="CR_01", storefront="us", track_no=1),
                _mk_track("6002", "Storm (Remix)", "Rain I", "601", artist="Cobalt Rain", isrc="CR_RMX", storefront="us", track_no=2),
            ],
        )
        amp.register_artist("cn", "10006", "Cobalt Rain", [_mk_album("602", "Rain CN", artist="Cobalt Rain")])
        amp.register_tracks(
            "cn",
            "602",
            [
                _mk_track("6901", "Drop", "Rain CN", "602", artist="Cobalt Rain", isrc="CR_01", storefront="cn", track_no=1),
                _mk_track("6902", "Mist", "Rain CN", "602", artist="Cobalt Rain", isrc="CR_CN1", storefront="cn", track_no=2),
                _mk_track("6903", "Frost", "Rain CN", "602", artist="Cobalt Rain", isrc="CR_CN2", storefront="cn", track_no=3),
            ],
        )

        # Put CN Mist in local library so it becomes imported after switching to auto
        _make_flac(
            tmp_path / "music" / "C" / "Cobalt Rain" / "Rain CN" / "Cobalt Rain - Mist.flac",
            title="Mist",
            artist="Cobalt Rain",
            album="Rain CN",
            isrc="CR_CN1",
        )

        cli, app = _make_client(tmp_path, amp.base)
        with cli:
            _add_ready_account(app, "US Main", "US", priority=10)
            _add_ready_account(app, "CN Sup", "CN", priority=20)
            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})
            cli.post("/api/library/scan")

            # Start as single storefront US
            s0 = cli.post("/api/subscriptions", json={"artist_id": "10006", "name": "Cobalt Rain", "preferred_storefront": "US"}).json()["subscription"]
            assert s0["storefronts"] == ["US"]
            assert s0["pending"] == 1
            assert s0["supplement_total"] == 0

            # Manually allow the Remix track
            cli.post("/api/subscriptions/10006/overrides", json={"items": [{"ref_id": "am:US:6002", "override": "allow"}]})
            assert cli.get("/api/subscriptions").json()["items"][0]["pending"] == 2

            # Switch US -> Auto: MUST fetch CN supplement AND migrate manual override!
            s1 = cli.patch("/api/subscriptions/10006", json={"preferred_storefront": ""}).json()["subscription"]
            assert s1["storefront_changed"] is True
            assert s1["storefronts"] == ["US", "CN"]
            assert s1["imported"] == 1  # Mist (CN)
            assert s1["pending"] == 3  # Drop (US) + Storm Remix (US, override migrated!) + Frost (CN)
            assert s1["supplement_total"] == 2  # Mist (imported) + Frost (pending)

            # Switch Auto -> US when US fetch FAILS -> must keep existing list & setting!
            amp.fail_artist_albums.add(("us", "10006"))
            r_fail = cli.patch("/api/subscriptions/10006", json={"preferred_storefront": "US"})
            assert r_fail.status_code == 502
            sub_after_fail = cli.get("/api/subscriptions").json()["items"][0]
            assert sub_after_fail["preferred_storefront"] == ""
            assert sub_after_fail["pending"] == 3
            assert sub_after_fail["imported"] == 1
            amp.fail_artist_albums.discard(("us", "10006"))

            # Switch Auto -> US succeeds: drops pending CN Frost, KEEPS imported CN Mist and US manual override!
            s2 = cli.patch("/api/subscriptions/10006", json={"preferred_storefront": "US"}).json()["subscription"]
            assert s2["storefront_changed"] is True
            assert s2["storefronts"] == ["US"]
            assert s2["pending"] == 2  # Drop + Storm Remix (Frost removed!)
            assert s2["imported"] == 1  # Mist preserved!
            items_s2 = {it["ref_id"]: it for it in cli.get("/api/subscriptions/10006/items").json()["items"]}
            assert "am:CN:6903" not in items_s2
            assert "am:CN:6902" in items_s2 and items_s2["am:CN:6902"]["state"] == "imported"
            assert items_s2["am:US:6002"]["manual_override"] == "allow"
            # Zero auto-enqueued downloads throughout all switches
            assert cli.get("/api/jobs").json()["items"] == []
    finally:
        amp.close()


# ---------------------------------------------------------------------------
# 5. Primary later adds song -> cleanup supplement pending/skipped, preserve imported/queued/overrides
# ---------------------------------------------------------------------------


def test_primary_catchup_cleans_supplement_and_preserves_protected_states(tmp_path: Path) -> None:
    amp = MultiRegionMockCatalog()
    try:
        amp.register_artist("us", "10007", "Amber Glass", [_mk_album("701", "US Base", artist="Amber Glass")])
        amp.register_tracks("us", "701", [_mk_track("7001", "Base Song", "US Base", "701", artist="Amber Glass", isrc="AG_BASE", storefront="us")])

        # Initially CN has 4 extra tracks that US doesn't have yet:
        # 1) CleanPending (pending, no override) -> should be cleaned up once US adds it
        # 2) ImportedSong (imported) -> MUST be preserved
        # 3) QueuedSong (queued) -> MUST be preserved
        # 4) ManualSkipSong (skipped + manual_override='skip') -> MUST be preserved
        amp.register_artist("cn", "10007", "Amber Glass", [_mk_album("702", "CN Full", artist="Amber Glass")])
        amp.register_tracks(
            "cn",
            "702",
            [
                _mk_track("7901", "CleanPending", "CN Full", "702", artist="Amber Glass", isrc="AG_01", storefront="cn", track_no=1),
                _mk_track("7902", "ImportedSong", "CN Full", "702", artist="Amber Glass", isrc="AG_02", storefront="cn", track_no=2),
                _mk_track("7903", "QueuedSong", "CN Full", "702", artist="Amber Glass", isrc="AG_03", storefront="cn", track_no=3),
                _mk_track("7904", "ManualSkipSong", "CN Full", "702", artist="Amber Glass", isrc="AG_04", storefront="cn", track_no=4),
            ],
        )

        _make_flac(
            tmp_path / "music" / "A" / "Amber Glass" / "CN Full" / "Amber Glass - ImportedSong.flac",
            title="ImportedSong",
            artist="Amber Glass",
            album="CN Full",
            isrc="AG_02",
        )

        cli, app = _make_client(tmp_path, amp.base)
        with cli:
            _add_ready_account(app, "US Main", "US", priority=10)
            _add_ready_account(app, "CN Sup", "CN", priority=20)
            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})
            cli.post("/api/library/scan")

            cli.post("/api/subscriptions", json={"artist_id": "10007", "name": "Amber Glass"})
            # Set ManualSkipSong override = 'skip', and mark QueuedSong as queued in DB
            cli.post("/api/subscriptions/10007/overrides", json={"items": [{"ref_id": "am:CN:7904", "override": "skip"}]})
            with app.state.rt.db.write() as conn:
                conn.execute("UPDATE subscription_items SET state = 'queued' WHERE artist_id = '10007' AND ref_id = 'am:CN:7903'")

            # Now US adds all 4 songs in a new US album 703!
            amp.albums[("us", "10007")].append(_mk_album("703", "US Reissue", artist="Amber Glass"))
            amp.register_tracks(
                "us",
                "703",
                [
                    _mk_track("7101", "CleanPending", "US Reissue", "703", artist="Amber Glass", isrc="AG_01", storefront="us", track_no=1),
                    _mk_track("7102", "ImportedSong", "US Reissue", "703", artist="Amber Glass", isrc="AG_02", storefront="us", track_no=2),
                    _mk_track("7103", "QueuedSong", "US Reissue", "703", artist="Amber Glass", isrc="AG_03", storefront="us", track_no=3),
                    _mk_track("7104", "ManualSkipSong", "US Reissue", "703", artist="Amber Glass", isrc="AG_04", storefront="us", track_no=4),
                ],
            )

            s_after = cli.post("/api/subscriptions/10007/sync").json()["subscription"]
            assert s_after["sync_warning"] == ""
            items = {it["ref_id"]: it for it in cli.get("/api/subscriptions/10007/items").json()["items"]}

            # CleanPending CN copy deleted, replaced by US copy!
            assert "am:CN:7901" not in items
            assert "am:US:7101" in items and items["am:US:7101"]["state"] == "pending"
            # ImportedSong CN copy preserved as imported, US copy deduplicated!
            assert "am:CN:7902" in items and items["am:CN:7902"]["state"] == "imported"
            assert items["am:US:7102"]["state"] == "skipped" and items["am:US:7102"]["is_duplicate"] is True
            # QueuedSong CN copy preserved as queued, US copy deduplicated!
            assert "am:CN:7903" in items and items["am:CN:7903"]["state"] == "queued"
            assert items["am:US:7103"]["state"] == "skipped" and items["am:US:7103"]["is_duplicate"] is True
            # ManualSkipSong CN copy preserved with its manual_override!
            assert "am:CN:7904" in items and items["am:CN:7904"]["manual_override"] == "skip"
    finally:
        amp.close()


# ---------------------------------------------------------------------------
# 6. Enqueue storefront accuracy, single job, idempotent re-sync, region changes, shared tracks, search fallback, permissions
# ---------------------------------------------------------------------------


def test_enqueue_storefront_idempotent_sync_region_changes_shared_tracks_search_and_permissions(tmp_path: Path) -> None:
    amp = MultiRegionMockCatalog()
    try:
        # Artist 1 (10008) & Artist 2 (10009) share a duet song on CN!
        amp.register_artist("us", "10008", "Echo Vale", [_mk_album("801", "Vale US", artist="Echo Vale")])
        amp.register_tracks("us", "801", [_mk_track("8001", "North Wind", "Vale US", "801", artist="Echo Vale", isrc="EV_US1", storefront="us")])
        amp.register_artist("cn", "10008", "Echo Vale", [_mk_album("802", "Vale CN", artist="Echo Vale")])
        amp.register_tracks(
            "cn",
            "802",
            [
                _mk_track("8901", "South Lantern", "Vale CN", "802", artist="Echo Vale", isrc="EV_CN1", storefront="cn", track_no=1),
                _mk_track("8902", "Shared Star", "Vale CN", "802", artist="Echo Vale & Cedar Mint", isrc="DUET_01", storefront="cn", track_no=2),
            ],
        )

        amp.register_artist("us", "10009", "Cedar Mint", [_mk_album("803", "Mint US", artist="Cedar Mint")])
        amp.register_tracks("us", "803", [_mk_track("8101", "Pine Dew", "Mint US", "803", artist="Cedar Mint", isrc="CM_US1", storefront="us")])
        amp.register_artist("cn", "10009", "Cedar Mint", [_mk_album("802", "Vale CN", artist="Echo Vale & Cedar Mint")])

        # TW region (added later!)
        amp.register_artist("tw", "10008", "Echo Vale", [_mk_album("804", "Vale TW", artist="Echo Vale")])
        amp.register_tracks("tw", "804", [_mk_track("8801", "Island Breeze", "Vale TW", "804", artist="Echo Vale", isrc="EV_TW1", storefront="tw")])

        # Artist search: US has no hits for "JadeQuery", CN has hit!
        amp.register_search("us", "JadeQuery", [])
        amp.register_search(
            "cn",
            "JadeQuery",
            [{"id": "10008", "attributes": {"name": "Echo Vale", "genreNames": ["Pop"]}}],
        )

        cli, app = _make_client(tmp_path, amp.base)
        with cli:
            _add_ready_account(app, "US Main", "US", priority=10)
            cn_acc = _add_ready_account(app, "CN Sup", "CN", priority=20)
            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})

            # Artist search fallback: empty storefront tries US then CN!
            sr = cli.get("/api/apple/search", params={"q": "JadeQuery", "type": "artists", "storefront": ""})
            assert sr.status_code == 200
            assert sr.json()["storefront"] == "CN"
            assert [a["artist_id"] for a in sr.json()["items"]] == ["10008"]
            assert amp.search_requests == [("us", "JadeQuery"), ("cn", "JadeQuery")]

            # Explicit storefront US does NOT fall back to CN
            amp.reset_hits()
            sr_us = cli.get("/api/apple/search", params={"q": "JadeQuery", "type": "artists", "storefront": "US"})
            assert sr_us.json()["items"] == []
            assert amp.search_requests == [("us", "JadeQuery")]

            # A failing supplement region must not turn an empty primary answer into an error, a failing primary must show
            amp.fail_search = {"cn"}
            empty = cli.get("/api/apple/search", params={"q": "NobodyQuery", "type": "artists"})
            assert (empty.status_code, empty.json().get("items")) == (200, [])
            amp.fail_search = {"us"}
            assert cli.get("/api/apple/search", params={"q": "NobodyQuery", "type": "artists"}).status_code >= 500
            amp.fail_search = set()

            # Subscribe both artists (sharing CN track am:CN:8902)
            s1 = cli.post("/api/subscriptions", json={"artist_id": "10008", "name": "Echo Vale"}).json()["subscription"]
            s2 = cli.post("/api/subscriptions", json={"artist_id": "10009", "name": "Cedar Mint"}).json()["subscription"]
            assert s1["pending"] == 3  # North Wind (US) + South Lantern (CN) + Shared Star (CN)
            assert s2["pending"] == 2  # Pine Dew (US) + Shared Star (CN)

            # Second sync MUST be 100% idempotent: 0 album track fetches, 0 new tracks, identical states!
            amp.reset_hits()
            s1_again = cli.post("/api/subscriptions/10008/sync").json()["subscription"]
            assert s1_again["albums_fetched"] == 0
            assert s1_again["new_tracks"] == 0
            assert s1_again["pending"] == 3
            assert amp.album_track_hits == []

            # Participating regions change: add TW account -> next sync picks up TW without refetching US/CN!
            tw_acc = _add_ready_account(app, "TW Sup", "TW", priority=30)
            amp.reset_hits()
            s1_tw = cli.post("/api/subscriptions/10008/sync").json()["subscription"]
            assert s1_tw["storefronts"] == ["US", "CN", "TW"]
            assert s1_tw["pending"] == 4
            assert s1_tw["supplement_total"] == 3
            assert s1_tw["supplement_counts"] == {"CN": 2, "TW": 1}
            assert amp.album_track_hits == [("tw", "804")]

            # Disable TW account -> existing TW item MUST NOT be deleted on next sync!
            app.state.rt.pool.update_account(tw_acc["id"], enabled=False)
            s1_no_tw = cli.post("/api/subscriptions/10008/sync").json()["subscription"]
            assert s1_no_tw["storefronts"] == ["US", "CN"]
            assert s1_no_tw["pending"] == 4
            assert "am:TW:8801" in {it["ref_id"] for it in cli.get("/api/subscriptions/10008/items").json()["items"]}

            # Enqueue Echo Vale -> CN tracks get storefront='CN', US gets 'US', exactly 1 job per song!
            enq = cli.post("/api/subscriptions/10008/enqueue").json()
            assert enq["queued"] == 4
            jobs = cli.get("/api/jobs").json()["items"]
            assert len(jobs) == 4
            sf_by_title = {j["payload"]["title"]: j["payload"]["storefront"] for j in jobs}
            assert sf_by_title == {
                "North Wind": "US",
                "South Lantern": "CN",
                "Shared Star": "CN",
                "Island Breeze": "TW",
            }
            # Enqueue Cedar Mint -> Shared Star already active in jobs -> only 1 NEW job for Pine Dew (not 2 for Shared Star!)
            enq2 = cli.post("/api/subscriptions/10009/enqueue").json()
            assert enq2["queued"] == 1
            jobs_all = cli.get("/api/jobs").json()["items"]
            assert len(jobs_all) == 5
            assert sum(1 for j in jobs_all if j["payload"]["isrc"] == "DUET_01") == 1

            # Verify account selection for CN job picks CN account first
            cands = app.state.rt.pool.select_candidates(preferred_storefront="CN")
            assert cands[0]["id"] == cn_acc["id"]

            # Permissions unchanged: regular member cannot list/add/patch/sync/enqueue subscriptions (403)
            assert cli.post("/api/users", json={"username": "member1", "password": "member1-password", "role": "member"}).status_code == 200
            with TestClient(app) as mcli:
                assert mcli.post("/api/auth/login", json={"username": "member1", "password": "member1-password"}).status_code == 200
                assert mcli.get("/api/subscriptions").status_code == 403
                assert mcli.post("/api/subscriptions", json={"artist_id": "10008"}).status_code == 403
                assert mcli.patch("/api/subscriptions/10008", json={"preferred_storefront": "US"}).status_code == 403
                assert mcli.post("/api/subscriptions/10008/sync").status_code == 403
                assert mcli.post("/api/subscriptions/10008/enqueue").status_code == 403
    finally:
        amp.close()


# ---------------------------------------------------------------------------
# 7. _dedup_rank: primary region wins over supplement when album_tier & kind_tier tie (even if supplement has earlier release_date)
# ---------------------------------------------------------------------------


def test_dedup_rank_prefers_primary_storefront_over_earlier_supplement(tmp_path: Path) -> None:
    amp = MultiRegionMockCatalog()
    try:
        amp.register_artist("us", "10010", "Prism Drift", [_mk_album("1010", "Prism US", artist="Prism Drift", release_date="2023-06-01")])
        amp.register_tracks("us", "1010", [_mk_track("10101", "Glass", "Prism US", "1010", artist="Prism Drift", isrc="PD_01", storefront="us", release_date="2023-06-01")])

        cli, app = _make_client(tmp_path, amp.base)
        with cli:
            _add_ready_account(app, "US Main", "US", priority=10)
            _add_ready_account(app, "CN Sup", "CN", priority=20)
            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})
            cli.post("/api/subscriptions", json={"artist_id": "10010", "name": "Prism Drift"})

            # Simulate a preserved/existing CN studio track with an EARLIER release_date (2022-01-01) alongside US (2023-06-01)
            with app.state.rt.db.write() as conn:
                conn.execute(
                    """
                    INSERT INTO subscription_items (
                        ref_id, artist_id, apple_song_id, isrc, title, artist, album, album_id,
                        genre, release_date, is_single, is_compilation, filter_categories_json,
                        manual_override, is_duplicate, duplicate_of, duration_ms, track_no, disc_no,
                        audio_traits_json, cover_url, view_url, state, created_at, updated_at
                    ) VALUES (
                        'am:CN:10901', '10010', '10901', 'PD_01', 'Glass', 'Prism Drift', 'Prism CN', '1090',
                        'Pop', '2022-01-01', 0, 0, '[]', 'allow', 0, '', 200000, 1, 1, '[]', '', '', 'pending', 100, 100
                    )
                    """
                )
            app.state.rt.subs._prune_and_reconcile("10010")
            items = {it["ref_id"]: it for it in cli.get("/api/subscriptions/10010/items").json()["items"]}
            assert items["am:US:10101"]["state"] == "pending" and items["am:US:10101"]["is_duplicate"] is False
            assert items["am:CN:10901"]["state"] == "skipped" and items["am:CN:10901"]["is_duplicate"] is True
            assert items["am:CN:10901"]["duplicate_of"] == "am:US:10101"
    finally:
        amp.close()


# ---------------------------------------------------------------------------
# 8. Real v0.7.3 DB creation -> upgrade to current -> clean drift & merge -> rollback to real v0.7.3
# ---------------------------------------------------------------------------


def test_real_v073_upgrade_and_rollback_compatibility(tmp_path: Path) -> None:
    v073_dir = tmp_path / "v073_pkg"
    for rel in ("backend/db.py", "backend/apple/subscriptions.py"):
        shown = subprocess.run(["git", "show", f"v0.7.3:{rel}"], capture_output=True, text=True, check=False)
        if shown.returncode != 0:
            pytest.skip("the v0.7.3 tag is not available in this checkout")
        out = v073_dir / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(shown.stdout, encoding="utf-8")

    amp = MultiRegionMockCatalog()
    try:
        # US has Album 1 (Song 1 imported, Song 2 pending)
        amp.register_artist("us", "20001", "Mariner Band", [_mk_album("2101", "Voyage US", artist="Mariner Band")])
        amp.register_tracks(
            "us",
            "2101",
            [
                _mk_track("21001", "Compass", "Voyage US", "2101", artist="Mariner Band", isrc="MB_01", storefront="us", track_no=1),
                _mk_track("21002", "Horizon", "Voyage US", "2101", artist="Mariner Band", isrc="MB_02", storefront="us", track_no=2),
            ],
        )
        # CN has Album 2 (same Horizon + CN-exclusive Song 3 "Lighthouse")
        amp.register_artist("cn", "20001", "Mariner Band", [_mk_album("2201", "Voyage CN", artist="Mariner Band")])
        amp.register_tracks(
            "cn",
            "2201",
            [
                _mk_track("22001", "Compass", "Voyage CN", "2201", artist="Mariner Band", isrc="MB_01", storefront="cn", track_no=1),
                _mk_track("22002", "Horizon", "Voyage CN", "2201", artist="Mariner Band", isrc="MB_02", storefront="cn", track_no=2),
                _mk_track("22003", "Lighthouse", "Voyage CN", "2201", artist="Mariner Band", isrc="MB_CN3", storefront="cn", track_no=3),
            ],
        )

        # Put Compass in local music library
        _make_flac(
            tmp_path / "music" / "M" / "Mariner Band" / "Voyage US" / "Mariner Band - Compass.flac",
            title="Compass",
            artist="Mariner Band",
            album="Voyage US",
            isrc="MB_01",
        )

        # Step 1: Seed real v0.7.3 database using actual git show v0.7.3 code
        seed_code = f"""
import importlib.util, json, sys
from pathlib import Path

def load_mod(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod

v_db = load_mod("v073_db", {str(v073_dir / "backend/db.py")!r})
sys.modules["backend.db"] = v_db
v_sub = load_mod("v073_subs", {str(v073_dir / "backend/apple/subscriptions.py")!r})

from backend.config import AuretoneConfig
from backend.apple.account_pool import AccountPool
from backend.apple.amp_client import AmpCatalogClient
from backend.apple.hiro_runner import HiroRunner
from backend.pipeline.scanner import LibraryScanner
from backend.workers.queue import JobQueueWorker

cfg = AuretoneConfig(
    data_dir=Path({str(tmp_path / "data")!r}),
    music_dir=Path({str(tmp_path / "music")!r}),
    amp_api_base={amp.base!r},
    amp_token_override="fake-jwt",
    start_worker=False,
)
cfg.ensure_dirs()
db = v_db.Database(cfg.db_path)
pool = AccountPool(db, cfg)
us = pool.add_account("US Main", storefront="US", priority=10)
(Path(us["state_dir"]) / "session.json").write_text(json.dumps({{"storefront": "US"}}), encoding="utf-8")
cn = pool.add_account("CN Sup", storefront="CN", priority=20)
(Path(cn["state_dir"]) / "session.json").write_text(json.dumps({{"storefront": "CN"}}), encoding="utf-8")

amp_cli = AmpCatalogClient(cfg)
hiro = HiroRunner(cfg)
scanner = LibraryScanner(db, cfg)
scanner.scan()
queue = JobQueueWorker(db, cfg, pool, amp_cli, hiro, scanner)
subs = v_sub.SubscriptionService(db, pool, amp_cli, queue)

sub = subs.add_subscription("20001", name="Mariner Band", preferred_storefront="")
assert sub["imported"] == 1 and sub["pending"] == 1, sub
# Simulate a pre-upgrade auto-drift leftover CN duplicate row (pending, no override)
with db.write() as conn:
    conn.execute(
        \"\"\"
        INSERT INTO subscription_items (
            ref_id, artist_id, apple_song_id, isrc, title, artist, album, album_id,
            genre, release_date, is_single, is_compilation, filter_categories_json,
            manual_override, is_duplicate, duplicate_of, duration_ms, track_no, disc_no,
            audio_traits_json, cover_url, view_url, state, created_at, updated_at
        ) VALUES (
            'am:CN:22002', '20001', '22002', 'MB_02', 'Horizon', 'Mariner Band', 'Voyage CN', '2201',
            'Pop', '2022-06-01', 0, 0, '[]', '', 0, '', 215000, 2, 1, '[]', '', '', 'pending', 100, 100
        )
        \"\"\"
    )
print("V073_SEED_OK")
"""
        seed_proc = subprocess.run([sys.executable, "-c", seed_code], capture_output=True, text=True, check=False)
        assert seed_proc.returncode == 0, f"v0.7.3 seed failed:\nstdout={seed_proc.stdout}\nstderr={seed_proc.stderr}"
        assert "V073_SEED_OK" in seed_proc.stdout

        # Step 2: Upgrade with current code!
        # Immediately on list: imported stays imported (NEVER flips to pending!)
        cli, app = _make_client(tmp_path, amp.base)
        with cli:
            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})
            [sub_before] = cli.get("/api/subscriptions").json()["items"]
            assert sub_before["imported"] == 1
            assert sub_before["storefronts"] == ["US", "CN"]

            # First sync after upgrade: re-reads US & CN once (synced_region_albums was empty),
            # cleans up drifted CN duplicate am:CN:22002, adds CN-exclusive Lighthouse am:CN:22003,
            # and Compass STAYS imported!
            amp.reset_hits()
            sub_up = cli.post("/api/subscriptions/20001/sync").json()["subscription"]
            assert sub_up["imported"] == 1
            assert sub_up["pending"] == 2  # Horizon (US) + Lighthouse (CN)
            assert sub_up["supplement_total"] == 1
            assert ("us", "2101") in amp.album_track_hits
            assert ("cn", "2201") in amp.album_track_hits

            items_up = {it["ref_id"]: it for it in cli.get("/api/subscriptions/20001/items").json()["items"]}
            assert items_up["am:US:21001"]["state"] == "imported"
            assert "am:CN:22002" not in items_up  # drifted duplicate cleaned up!
            assert items_up["am:CN:22003"]["state"] == "pending" and items_up["am:CN:22003"]["is_supplement"] is True

            # Second sync: 0 albums fetched (idempotent!)
            amp.reset_hits()
            sub_idemp = cli.post("/api/subscriptions/20001/sync").json()["subscription"]
            assert sub_idemp["albums_fetched"] == 0
            assert sub_idemp["imported"] == 1
            assert sub_idemp["pending"] == 2
            assert amp.album_track_hits == []

        # Step 3: Rollback — open the upgraded DB with actual v0.7.3 code and list / sync / enqueue!
        amp.albums[("us", "20001")].append(_mk_album("2102", "Voyage II", artist="Mariner Band"))
        amp.register_tracks("us", "2102", [_mk_track("21003", "Harbor Bell", "Voyage II", "2102", artist="Mariner Band", isrc="MB_03", storefront="us")])
        rollback_code = f"""
import importlib.util, sys
from pathlib import Path

def load_mod(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod

v_db = load_mod("v073_db_rb", {str(v073_dir / "backend/db.py")!r})
sys.modules["backend.db"] = v_db
v_sub = load_mod("v073_subs_rb", {str(v073_dir / "backend/apple/subscriptions.py")!r})

from backend.config import AuretoneConfig
from backend.apple.account_pool import AccountPool
from backend.apple.amp_client import AmpCatalogClient
from backend.apple.hiro_runner import HiroRunner
from backend.pipeline.scanner import LibraryScanner
from backend.workers.queue import JobQueueWorker

cfg = AuretoneConfig(
    data_dir=Path({str(tmp_path / "data")!r}),
    music_dir=Path({str(tmp_path / "music")!r}),
    amp_api_base={amp.base!r},
    amp_token_override="fake-jwt",
    start_worker=False,
)
db = v_db.Database(cfg.db_path)
pool = AccountPool(db, cfg)
amp_cli = AmpCatalogClient(cfg)
hiro = HiroRunner(cfg)
scanner = LibraryScanner(db, cfg)
queue = JobQueueWorker(db, cfg, pool, amp_cli, hiro, scanner)
subs = v_sub.SubscriptionService(db, pool, amp_cli, queue)

listed = subs.list_subscriptions()
assert len(listed) == 1 and listed[0]["imported"] == 1 and listed[0]["pending"] == 2, listed
synced = subs.sync_subscription("20001")
assert synced["imported"] == 1 and synced["pending"] == 3, synced
enq = subs.enqueue_pending(artist_id="20001")
assert enq["queued"] == 3, enq
print("V073_ROLLBACK_OK")
"""
        rb_proc = subprocess.run([sys.executable, "-c", rollback_code], capture_output=True, text=True, check=False)
        assert rb_proc.returncode == 0, f"v0.7.3 rollback failed:\nstdout={rb_proc.stdout}\nstderr={rb_proc.stderr}"
        assert "V073_ROLLBACK_OK" in rb_proc.stdout
    finally:
        amp.close()


# ---------------------------------------------------------------------------
# 9. Rework 1: Primary region beats album tier; filtered primary still falls back to supplement
# ---------------------------------------------------------------------------


def test_primary_storefront_beats_album_tier_while_filtered_primary_falls_back_to_supplement(tmp_path: Path) -> None:
    amp = MultiRegionMockCatalog()
    try:
        # US (primary) has "Solar Flare" on a Single, plus "Orbit" on both US Single and US Studio Album.
        amp.register_artist(
            "us",
            "30001",
            "Quartz Wave",
            [
                _mk_album("3101", "Solar Flare - Single", artist="Quartz Wave", release_date="2023-03-01", is_single=True),
                _mk_album("3102", "Orbit - Single", artist="Quartz Wave", release_date="2023-01-01", is_single=True),
                _mk_album("3103", "Orbit LP", artist="Quartz Wave", release_date="2023-06-01"),
            ],
        )
        amp.register_tracks(
            "us",
            "3101",
            [_mk_track("31001", "Solar Flare", "Solar Flare - Single", "3101", artist="Quartz Wave", isrc="QW_SOLAR", storefront="us")],
        )
        amp.register_tracks(
            "us",
            "3102",
            [_mk_track("31002", "Orbit", "Orbit - Single", "3102", artist="Quartz Wave", isrc="QW_ORBIT", storefront="us")],
        )
        amp.register_tracks(
            "us",
            "3103",
            [_mk_track("31003", "Orbit", "Orbit LP", "3103", artist="Quartz Wave", isrc="QW_ORBIT", storefront="us")],
        )

        # CN (supplement) has "Solar Flare" on a REGULAR Studio Album (not single -> not covered by US single {"single"} <= set() is False!)
        amp.register_artist(
            "cn",
            "30001",
            "Quartz Wave",
            [_mk_album("3201", "Solar Album CN", artist="Quartz Wave", release_date="2023-05-01")],
        )
        amp.register_tracks(
            "cn",
            "3201",
            [_mk_track("32001", "Solar Flare", "Solar Album CN", "3201", artist="Quartz Wave", isrc="QW_SOLAR", storefront="cn")],
        )

        cli, app = _make_client(tmp_path, amp.base)
        with cli:
            _add_ready_account(app, "US Main", "US", priority=10)
            _add_ready_account(app, "CN Sup", "CN", priority=20)
            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})

            sub = cli.post("/api/subscriptions", json={"artist_id": "30001", "name": "Quartz Wave"}).json()["subscription"]
            assert sub["pending"] == 2  # Solar Flare (US Single) + Orbit (US Studio LP)
            assert sub["supplement_total"] == 0

            items = {it["ref_id"]: it for it in cli.get("/api/subscriptions/30001/items").json()["items"]}
            # Across regions: US Single wins over CN Studio Album when both are eligible!
            assert items["am:US:31001"]["state"] == "pending" and items["am:US:31001"]["is_duplicate"] is False
            assert items["am:CN:32001"]["state"] == "skipped" and items["am:CN:32001"]["is_duplicate"] is True
            assert items["am:CN:32001"]["duplicate_of"] == "am:US:31001"
            # Within the same region (US): Studio LP STILL beats Single!
            assert items["am:US:31003"]["state"] == "pending" and items["am:US:31003"]["is_duplicate"] is False
            assert items["am:US:31002"]["state"] == "skipped" and items["am:US:31002"]["is_duplicate"] is True
            assert items["am:US:31002"]["duplicate_of"] == "am:US:31003"

            # Disable singles -> US Single becomes filtered, so CN Studio Album automatically becomes pending!
            sub_nosingle = cli.patch("/api/subscriptions/30001", json={"filter_rules": {"single": False}}).json()["subscription"]
            assert sub_nosingle["pending"] == 2
            assert sub_nosingle["supplement_total"] == 1
            items2 = {it["ref_id"]: it for it in cli.get("/api/subscriptions/30001/items").json()["items"]}
            assert items2["am:US:31001"]["state"] == "skipped" and items2["am:US:31001"]["is_duplicate"] is False
            assert items2["am:CN:32001"]["state"] == "pending" and items2["am:CN:32001"]["is_supplement"] is True
    finally:
        amp.close()


# ---------------------------------------------------------------------------
# 10. Rework 1: Primary partial/total album failure defers supplements until next sync
# ---------------------------------------------------------------------------


def test_primary_partial_or_total_album_failure_defers_supplements_until_next_sync(tmp_path: Path) -> None:
    amp = MultiRegionMockCatalog()
    try:
        # Artist A (30002): US has 2 albums (3301 OK, 3302 fails first); CN has 3302's song + CN-exclusive song
        amp.register_artist(
            "us",
            "30002",
            "Boreal Drift",
            [
                _mk_album("3301", "North I", artist="Boreal Drift"),
                _mk_album("3302", "North II", artist="Boreal Drift"),
            ],
        )
        amp.register_tracks("us", "3301", [_mk_track("33001", "Frostline", "North I", "3301", artist="Boreal Drift", isrc="BD_01", storefront="us")])
        amp.register_tracks("us", "3302", [_mk_track("33002", "Glacier", "North II", "3302", artist="Boreal Drift", isrc="BD_02", storefront="us")])

        amp.register_artist("cn", "30002", "Boreal Drift", [_mk_album("3401", "North CN", artist="Boreal Drift")])
        amp.register_tracks(
            "cn",
            "3401",
            [
                _mk_track("34002", "Glacier", "North CN", "3401", artist="Boreal Drift", isrc="BD_02", storefront="cn", track_no=1),
                _mk_track("34003", "Snow Bell", "North CN", "3401", artist="Boreal Drift", isrc="BD_CN3", storefront="cn", track_no=2),
            ],
        )

        # Artist B (30003): US has 1 album whose tracks fail completely (failed_count=1, fetched={})
        amp.register_artist("us", "30003", "Tidal Loom", [_mk_album("3501", "Loom US", artist="Tidal Loom")])
        amp.register_tracks("us", "3501", [_mk_track("35001", "Current", "Loom US", "3501", artist="Tidal Loom", isrc="TL_01", storefront="us")])
        amp.register_artist("cn", "30003", "Tidal Loom", [_mk_album("3601", "Loom CN", artist="Tidal Loom")])
        amp.register_tracks("cn", "3601", [_mk_track("36001", "Current", "Loom CN", "3601", artist="Tidal Loom", isrc="TL_01", storefront="cn")])

        cli, app = _make_client(tmp_path, amp.base)
        with cli:
            _add_ready_account(app, "US Main", "US", priority=10)
            _add_ready_account(app, "CN Sup", "CN", priority=20)
            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})

            # Case A: partial failure in US (album 3302 fails) -> NO CN tracks written, NO CN synced_region_albums recorded!
            amp.fail_albums.add(("us", "3302"))
            s1 = cli.post("/api/subscriptions", json={"artist_id": "30002", "name": "Boreal Drift"}).json()["subscription"]
            assert s1["pending"] == 1  # only Frostline from US 3301
            assert s1["supplement_total"] == 0
            assert "主区有 1 张专辑没读到，补充区留到下次" in s1["sync_warning"]
            items1 = {it["ref_id"] for it in cli.get("/api/subscriptions/30002/items").json()["items"]}
            assert items1 == {"am:US:33001"}
            with app.state.rt.db.read() as conn:
                cn_synced = conn.execute(
                    "SELECT album_id FROM synced_region_albums WHERE artist_id = '30002' AND storefront = 'CN'"
                ).fetchall()
                assert cn_synced == []

            # Next sync after US 3302 recovers -> US Glacier saved first, CN synced, only CN-exclusive Snow Bell added!
            amp.fail_albums.discard(("us", "3302"))
            s2 = cli.post("/api/subscriptions/30002/sync").json()["subscription"]
            assert s2["pending"] == 3  # Frostline (US) + Glacier (US) + Snow Bell (CN)
            assert s2["supplement_total"] == 1
            assert s2["sync_warning"] == ""
            items2 = {it["ref_id"] for it in cli.get("/api/subscriptions/30002/items").json()["items"]}
            assert items2 == {"am:US:33001", "am:US:33002", "am:CN:34003"}

            # Case B: all US album tracks fail (3501 fails) -> CN MUST NOT be written or marked synced!
            amp.fail_albums.add(("us", "3501"))
            sb = cli.post("/api/subscriptions", json={"artist_id": "30003", "name": "Tidal Loom"}).json()["subscription"]
            assert sb["pending"] == 0
            assert "主区有 1 张专辑没读到，补充区留到下次" in sb["sync_warning"]
            assert cli.get("/api/subscriptions/30003/items").json()["items"] == []
            with app.state.rt.db.read() as conn:
                cn_synced_b = conn.execute(
                    "SELECT album_id FROM synced_region_albums WHERE artist_id = '30003' AND storefront = 'CN'"
                ).fetchall()
                assert cn_synced_b == []
    finally:
        amp.close()


# ---------------------------------------------------------------------------
# 11. Rework 1: Primary suddenly empty/404 when primary items already exist -> error, keep list, no promotion
# ---------------------------------------------------------------------------


def test_primary_suddenly_empty_or_404_with_existing_primary_items_fails_and_preserves_list(tmp_path: Path) -> None:
    amp = MultiRegionMockCatalog()
    try:
        amp.register_artist("us", "30004", "Silver Spire", [_mk_album("3701", "Spire US", artist="Silver Spire")])
        amp.register_tracks(
            "us",
            "3701",
            [
                _mk_track("37001", "Bell Tower", "Spire US", "3701", artist="Silver Spire", isrc="SS_01", storefront="us", track_no=1),
                _mk_track("37002", "Clockwork", "Spire US", "3701", artist="Silver Spire", isrc="SS_02", storefront="us", track_no=2),
            ],
        )
        amp.register_artist("cn", "30004", "Silver Spire", [_mk_album("3801", "Spire CN", artist="Silver Spire")])
        amp.register_tracks(
            "cn",
            "3801",
            [
                _mk_track("38001", "Bell Tower", "Spire CN", "3801", artist="Silver Spire", isrc="SS_01", storefront="cn", track_no=1),
                _mk_track("38003", "Night Chime", "Spire CN", "3801", artist="Silver Spire", isrc="SS_CN3", storefront="cn", track_no=2),
            ],
        )

        cli, app = _make_client(tmp_path, amp.base)
        with cli:
            _add_ready_account(app, "US Main", "US", priority=10)
            _add_ready_account(app, "CN Sup", "CN", priority=20)
            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})

            s1 = cli.post("/api/subscriptions", json={"artist_id": "30004", "name": "Silver Spire"}).json()["subscription"]
            assert s1["pending"] == 3  # Bell Tower (US) + Clockwork (US) + Night Chime (CN)
            before_refs = {it["ref_id"] for it in cli.get("/api/subscriptions/30004/items").json()["items"]}
            assert before_refs == {"am:US:37001", "am:US:37002", "am:CN:38003"}

            # Now US suddenly returns 404 (artist vanished transiently) -> MUST fail with clear error, NOT promote CN or delete US items!
            del amp.albums[("us", "30004")]
            amp.reset_hits()
            r_404 = cli.post("/api/subscriptions/30004/sync")
            assert r_404.status_code == 502, r_404.text
            assert r_404.json()["error"]["code"] == "primary_catalog_empty"
            assert "主区" in r_404.json()["error"]["message"]
            assert ("cn", "30004") not in amp.artist_album_hits  # did not even promote/fetch CN!
            after_404_refs = {it["ref_id"] for it in cli.get("/api/subscriptions/30004/items").json()["items"]}
            assert after_404_refs == before_refs

            # Also test US returning empty list [] -> same protection!
            amp.albums[("us", "30004")] = []
            r_empty = cli.post("/api/subscriptions/30004/sync")
            assert r_empty.status_code == 502
            assert r_empty.json()["error"]["code"] == "primary_catalog_empty"
            assert {it["ref_id"] for it in cli.get("/api/subscriptions/30004/items").json()["items"]} == before_refs
    finally:
        amp.close()


# ---------------------------------------------------------------------------
# 12. Rework 1: Primary OST (other_artist) already in library stays imported as primary, not CN supplement
# ---------------------------------------------------------------------------


def test_imported_ost_credited_to_other_artist_in_primary_stays_primary_not_supplement(tmp_path: Path) -> None:
    amp = MultiRegionMockCatalog()
    try:
        # US (primary): OST track credited to "Film Orchestra" (other_artist + ost -> eligible=False under defaults)
        amp.register_artist(
            "us",
            "30005",
            "Lunar Tide",
            [
                _mk_album("3901", "Lunar LP", artist="Lunar Tide"),
                _mk_album("3902", "Moonlight (Original Motion Picture Soundtrack)", artist="Various Artists"),
            ],
        )
        amp.register_tracks(
            "us",
            "3901",
            [_mk_track("39001", "High Water", "Lunar LP", "3901", artist="Lunar Tide", isrc="LT_01", storefront="us")],
        )
        amp.register_tracks(
            "us",
            "3902",
            [
                _mk_track(
                    "39002",
                    "Cinema Theme",
                    "Moonlight (Original Motion Picture Soundtrack)",
                    "3902",
                    artist="Film Orchestra",
                    isrc="LT_OST_THEME",
                    storefront="us",
                )
            ],
        )

        # CN (supplement): SAME recording (ISRC LT_OST_THEME) on a Regular album credited to "Lunar Tide" (eligible=True!)
        amp.register_artist("cn", "30005", "Lunar Tide", [_mk_album("3951", "Lunar Collection CN", artist="Lunar Tide")])
        amp.register_tracks(
            "cn",
            "3951",
            [
                _mk_track(
                    "39502",
                    "Cinema Theme",
                    "Lunar Collection CN",
                    "3951",
                    artist="Lunar Tide",
                    isrc="LT_OST_THEME",
                    storefront="cn",
                )
            ],
        )

        # Put "Cinema Theme" in local library!
        _make_flac(
            tmp_path / "music" / "L" / "Lunar Tide" / "Moonlight OST" / "Lunar Tide - Cinema Theme.flac",
            title="Cinema Theme",
            artist="Lunar Tide",
            album="Moonlight OST",
            isrc="LT_OST_THEME",
        )

        cli, app = _make_client(tmp_path, amp.base)
        with cli:
            _add_ready_account(app, "US Main", "US", priority=10)
            _add_ready_account(app, "CN Sup", "CN", priority=20)
            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})
            cli.post("/api/library/scan")

            sub = cli.post("/api/subscriptions", json={"artist_id": "30005", "name": "Lunar Tide"}).json()["subscription"]
            assert sub["imported"] == 1
            assert sub["pending"] == 1  # High Water (US)
            # Supplement count MUST be 0 — Cinema Theme is owned via US primary, NOT a CN supplement!
            assert sub["supplement_total"] == 0
            assert sub["supplement_counts"] == {}

            imported_items = cli.get("/api/subscriptions/30005/items", params={"state": "imported"}).json()["items"]
            assert len(imported_items) == 1
            assert imported_items[0]["ref_id"] == "am:US:39002"
            assert imported_items[0]["storefront"] == "US"
            assert imported_items[0]["is_supplement"] is False

            all_items = {it["ref_id"]: it for it in cli.get("/api/subscriptions/30005/items").json()["items"]}
            assert all_items["am:CN:39502"]["state"] == "skipped"
            assert all_items["am:CN:39502"]["is_duplicate"] is True
            assert all_items["am:CN:39502"]["duplicate_of"] == "am:US:39002"
    finally:
        amp.close()


# ---------------------------------------------------------------------------
# 13. Rework 1: Frontend first-sync duration hint & disabled guard
# ---------------------------------------------------------------------------


def test_frontend_first_sync_progress_copy_and_syntax() -> None:
    app_js = Path(__file__).resolve().parents[1] / "frontend" / "app.js"
    src = app_js.read_text(encoding="utf-8")
    assert src.count("首次约需 1 分钟") >= 3
    assert "syncingSubs" in src
    proc = subprocess.run(["node", "--check", str(app_js)], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr

