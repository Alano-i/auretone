"""Offline tests for Netease/QQ charts service, chart downloads, priority over playlists, and Apple 429 search fallback."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from backend.app import create_app
from backend.apple.amp_client import AmpCatalogClient, AmpHttpError
from backend.config import AuretoneConfig
from backend.imports.itunes import ItunesSearchClient
from backend.imports.matcher import MatchDecision

ADMIN = ("admin", "admin-password")


class FakeClock:
    def __init__(self, start: float = 2000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, secs: float) -> None:
        self.now += secs


def _make_app(tmp_path: Path):
    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        admin_user=ADMIN[0],
        admin_password=ADMIN[1],
        start_worker=False,
    )
    app = create_app(cfg)
    rt = app.state.rt
    rt.itunes = ItunesSearchClient(min_interval_secs=0.0, http_get=lambda _u, _t: (200, b'{"results":[]}'))
    rt.amp.itunes_client = rt.itunes
    rt.imports.itunes = rt.itunes
    rt.imports.matcher.itunes = rt.itunes
    return app


def _login(app: Any, creds: tuple[str, str] = ADMIN) -> TestClient:
    cli = TestClient(app)
    resp = cli.post("/api/auth/login", json={"username": creds[0], "password": creds[1]})
    assert resp.status_code == 200, resp.text
    return cli


def _mock_charts_http(fail: dict[str, bool]):
    def fetch(url: str, _data: Any, _hdrs: Any, _t: float, _m: int):
        if fail.get("all"):
            return 503, {}, b""
        if "api/toplist" in url:
            return 200, {}, json.dumps({
                "code": 200,
                "list": [
                    {"id": 19723756, "name": "飙升榜", "coverImgUrl": "http://img/ne1.jpg", "updateTime": 1700000000000},
                    {"id": 3779629, "name": "新歌榜", "coverImgUrl": "http://img/ne2.jpg", "updateTime": 1700000000000},
                    {"id": 3778678, "name": "热歌榜", "coverImgUrl": "http://img/ne3.jpg", "updateTime": 1700000000000},
                    {"id": 2884035, "name": "原创榜", "coverImgUrl": "http://img/ne4.jpg", "updateTime": 1700000000000},
                    {"id": 60198, "name": "欧美热歌榜", "coverImgUrl": "http://img/ne5.jpg", "updateTime": 1700000000000},
                ],
            }).encode()
        if "v6/playlist/detail" in url:
            return 200, {}, json.dumps({
                "code": 200,
                "playlist": {
                    "name": "热歌榜",
                    "coverImgUrl": "http://img/ne3.jpg",
                    "trackIds": [{"id": 101}, {"id": 102}, {"id": 103}],
                    "tracks": [
                        {"id": 101, "name": "库里已有歌", "ar": [{"name": "歌手1"}], "al": {"name": "A1", "picUrl": ""}, "dt": 200000},
                        {"id": 102, "name": "热歌A", "ar": [{"name": "歌手2"}], "al": {"name": "A2", "picUrl": ""}, "dt": 210000},
                        {"id": 103, "name": "热歌B", "ar": [{"name": "歌手3"}], "al": {"name": "A3", "picUrl": ""}, "dt": 220000},
                    ],
                },
            }).encode()
        if "musicu.fcg" in url:
            if "GetAll" in url:
                return 200, {}, json.dumps({
                    "t": {
                        "code": 0,
                        "data": {
                            "group": [
                                {
                                    "toplist": [
                                        {"topId": 62, "title": "飙升榜", "frontPicUrl": "https://img/qq62.jpg"},
                                        {"topId": 26, "title": "热歌榜", "frontPicUrl": "https://img/qq26.jpg"},
                                    ]
                                }
                            ]
                        },
                    }
                }).encode()
            if "GetDetail" in url:
                return 200, {}, json.dumps({
                    "t": {
                        "code": 0,
                        "data": {
                            "data": {"title": "热歌榜", "frontPicUrl": "https://img/qq26.jpg"},
                            "songInfoList": [
                                {"id": 201, "mid": "qqm1", "title": "QQ热曲", "singer": [{"name": "歌手Q"}], "album": {"name": "QA", "mid": "albmid1"}, "interval": 195},
                            ],
                        },
                    }
                }).encode()
        raise AssertionError(f"Unexpected URL: {url}")

    return fetch


# ---- 1. Charts Persistence, Stale Warning, Permissions & Download ---------


def test_charts_lazy_load_stale_warning_permissions_and_download_priority(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    rt = app.state.rt
    fail = {"all": False}
    rt.import_sources._http_fetch = _mock_charts_http(fail)  # type: ignore[assignment]

    # Ensure browsing charts NEVER calls Apple catalog
    def forbid_apple(*_a: Any, **_k: Any):
        raise AssertionError("Charts browsing must not call Apple catalog")

    rt.amp._get_json = forbid_apple  # type: ignore[method-assign]

    # Seed one local library track matching chart song #1
    now = int(time.time())
    with rt.db.write() as conn:
        conn.execute(
            "INSERT INTO tracks (id, title, title_norm, artist, artists_json, album, album_artist, album_artist_norm, duration_ms, file_path, created_at, updated_at) "
            "VALUES ('trk_chart1', '库里已有歌', '库里已有歌', '歌手1', '[\"歌手1\"]', 'A1', '歌手1', '歌手1', 200000, 'A/c1.flac', ?, ?)",
            (now, now),
        )

    with _login(app) as admin:
        # Create member with ondemand (can view discover/charts, cannot download) and plain member (403)
        admin.post("/api/users", json={"username": "od_mem", "password": "member-password", "role": "member", "can_ondemand_download": True})
        admin.post("/api/users", json={"username": "plain_mem", "password": "member-password", "role": "member", "can_ondemand_download": False})
        ro_tok = admin.post("/api/api-tokens", json={"label": "ro", "scope": "read_only"}).json()["raw_token"]

        # GET /api/charts loads Netease + QQ lazily and persists to DB
        r_list = admin.get("/api/charts")
        assert r_list.status_code == 200
        providers = {p["id"]: p for p in r_list.json()["providers"]}
        assert set(providers.keys()) == {"netease", "qq"}
        assert len(providers["netease"]["charts"]) >= 4
        assert len(providers["qq"]["charts"]) == 10

        # GET /api/charts/netease/3778678 marks local library track without calling Apple
        r_ch = admin.get("/api/charts/netease/3778678")
        assert r_ch.status_code == 200
        ch = r_ch.json()
        assert ch["chart"]["id"] == "3778678" and ch["warning"] == ""
        assert len(ch["songs"]) == 3
        assert ch["songs"][0]["rank"] == 1 and ch["songs"][0]["in_library"] is True and ch["songs"][0]["track_id"] == "trk_chart1"
        assert ch["songs"][1]["in_library"] is False and ch["songs"][1]["download_state"] == ""

        # Simulate stale chart + upstream failure -> serves old DB data with warning!
        with rt.db.write() as conn:
            conn.execute("UPDATE external_charts SET updated_at = 1 WHERE provider = 'netease' AND chart_id = '3778678'")
        fail["all"] = True
        r_stale = admin.get("/api/charts/netease/3778678")
        assert r_stale.status_code == 200
        assert len(r_stale.json()["songs"]) == 3
        assert r_stale.json()["warning"] != ""
        fail["all"] = False

        # Create a bulk playlist import FIRST, then a single-song chart download:
        # Chart single-song download MUST be matched BEFORE the bulk playlist import!
        r_pl = admin.post("/api/playlist-imports", json={"text": "普通歌1 - 歌手X\n普通歌2 - 歌手Y", "name": "整份导入"})
        pl_imp_id = r_pl.json()["import"]["id"]

        r_dl = admin.post("/api/charts/netease/3778678/download", json={"ref_ids": ["ne:102"]})
        assert r_dl.status_code == 200
        ch_imp = r_dl.json()["import"]
        assert ch_imp["kind"] == "chart"
        assert ch_imp["playlist_id"] is None

        # Verify chart song shows download_state="pending"
        ch_after = admin.get("/api/charts/netease/3778678").json()
        assert ch_after["songs"][1]["download_state"] == "pending"

        # Match 1 item -> MUST pick the chart single download (ne:102) before bulk playlist!
        matched_titles: list[str] = []

        def fake_match(song: dict[str, Any], **_kw: Any) -> MatchDecision:
            matched_titles.append(song["title"])
            if song["title"] == "热歌A":
                return MatchDecision(
                    state="matched",
                    match={
                        "ref_id": "am:CN:9001", "apple_song_id": "9001", "storefront": "CN", "lang": "zh-Hans-CN",
                        "title": "热歌A", "artist": "歌手2", "artists": ["歌手2"], "album": "A2", "album_artist": "歌手2",
                        "isrc": "ISRC9001", "duration_ms": 210000, "view_url": "https://music.apple.com/cn/album/a/1?i=9001",
                    },
                    candidates=[],
                )
            return MatchDecision(state="review", match=None, candidates=[{"title": song["title"], "apple_song_id": "9002"}], reason="现场版")

        rt.imports.matcher.match_song = fake_match  # type: ignore[method-assign]
        assert rt.imports.process_next_pending() is True
        assert matched_titles == ["热歌A"]

        # Chart matched item was AUTO-ENQUEUED and no playlist was created!
        ch_detail = admin.get(f"/api/playlist-imports/{ch_imp['id']}").json()
        assert ch_detail["import"]["playlist_id"] is None
        assert ch_detail["items"][0]["state"] == "queued"
        ch_view2 = admin.get("/api/charts/netease/3778678").json()
        assert ch_view2["songs"][1]["download_state"] == "queued"

        # Chart review item is NOT auto-enqueued (appended to the SAME chart import at pos 1)
        r_dl2 = admin.post("/api/charts/netease/3778678/download", json={"ref_ids": ["ne:103"]})
        ch_imp2 = r_dl2.json()["import"]
        assert ch_imp2["id"] == ch_imp["id"]
        assert rt.imports.process_next_pending() is True
        assert matched_titles[-1] == "热歌B"
        ch_detail2 = admin.get(f"/api/playlist-imports/{ch_imp2['id']}").json()
        assert ch_detail2["items"][1]["state"] == "review"
        assert admin.get("/api/charts/netease/3778678").json()["songs"][2]["download_state"] == "review"

        # Next pending item now moves to bulk playlist
        assert rt.imports.process_next_pending() is True
        assert matched_titles[-1] == "普通歌1"
        assert admin.get(f"/api/playlist-imports/{pl_imp_id}").status_code == 200

    # Permissions check
    with _login(app, ("od_mem", "member-password")) as od_mem:
        assert od_mem.get("/api/charts").status_code == 200
        assert od_mem.get("/api/charts/netease/3778678").status_code == 200
        assert od_mem.post("/api/charts/netease/3778678/download", json={"ref_ids": ["ne:102"]}).status_code == 403

    with _login(app, ("plain_mem", "member-password")) as plain_mem:
        assert plain_mem.get("/api/charts").status_code == 403
        assert plain_mem.get("/api/charts/netease/3778678").status_code == 403

    with TestClient(app) as anon:
        assert anon.get("/api/charts", headers={"Authorization": f"Bearer {ro_tok}"}).status_code == 200
        assert anon.get("/api/charts/netease/3778678", headers={"Authorization": f"Bearer {ro_tok}"}).status_code == 200
        assert anon.post("/api/charts/netease/3778678/download", json={"ref_ids": ["ne:102"]}, headers={"Authorization": f"Bearer {ro_tok}"}).status_code == 403


# ---- 2. Apple 429 Search Fallback (5-min memory, probe, OpenSubsonic) -----


def test_apple_429_search_fallback_memory_probe_and_subsonic_search3(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    rt = app.state.rt
    clock = FakeClock(10_000.0)
    rt.amp._search_clock = clock

    apple_search_hits: list[str] = []
    apple_state = {"throttled": True}

    def fake_amp_get(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        if path.endswith("/search"):
            apple_search_hits.append(params.get("term", ""))
            if apple_state["throttled"]:
                raise AmpHttpError(429)
            return {
                "results": {
                    "songs": {
                        "data": [
                            {
                                "id": "88801",
                                "attributes": {
                                    "name": "主接口恢复曲",
                                    "artistName": "周杰伦",
                                    "albumName": "叶惠美",
                                    "durationInMillis": 269000,
                                    "isrc": "CN_MAIN",
                                    "url": "https://music.apple.com/cn/album/x/1?i=88801",
                                    "artistUrl": "https://music.apple.com/cn/artist/x/10",
                                    "playParams": {"id": "88801"},
                                },
                            }
                        ]
                    }
                }
            }
        if path == "/v1/catalog/tw/songs" and params.get("ids"):
            return {
                "data": [
                    {
                        "id": "55501",
                        "attributes": {
                            "name": "晴天",
                            "artistName": "周杰倫",
                            "albumName": "葉惠美",
                            "durationInMillis": 269000,
                            "isrc": "TWK970300503",
                            "url": "https://music.apple.com/tw/album/x/20?i=55501",
                            "artistUrl": "https://music.apple.com/tw/artist/x/10",
                            "playParams": {"id": "55501"},
                        },
                        "relationships": {"artists": {"data": [{"id": "10"}]}},
                    }
                ]
            }
        if path == "/v1/catalog/cn/songs" and params.get("filter[isrc]") == "TWK970300503":
            return {
                "data": [
                    {
                        "id": "66601",
                        "attributes": {
                            "name": "晴天",
                            "artistName": "周杰伦",
                            "albumName": "叶惠美",
                            "durationInMillis": 269000,
                            "isrc": "TWK970300503",
                            "url": "https://music.apple.com/cn/album/x/20?i=66601",
                            "artistUrl": "https://music.apple.com/cn/artist/x/10",
                            "playParams": {"id": "66601"},
                        },
                    }
                ]
            }
        return {"data": []}

    rt.amp._get_json = fake_amp_get  # type: ignore[method-assign]

    itunes_calls: list[str] = []

    def fake_itunes(url: str, _t: float) -> tuple[int, bytes]:
        itunes_calls.append(url)
        return 200, json.dumps({
            "results": [
                {"trackId": 55501, "trackName": "晴天", "artistName": "周杰倫", "collectionName": "葉惠美", "trackTimeMillis": 269000}
            ]
        }).encode()

    rt.itunes = ItunesSearchClient(min_interval_secs=0.0, http_get=fake_itunes)
    rt.amp.itunes_client = rt.itunes

    # 1. First search_songs hits Apple 429 -> falls back to iTunes & maps to CN song ID 66601!
    res1 = rt.amp.search_songs("晴天", "CN", "zh-Hans-CN", limit=10)
    assert len(apple_search_hits) == 1
    assert len(res1) == 1 and res1[0]["apple_song_id"] == "66601" and res1[0]["storefront"] == "CN"

    # 2. Second query within 5 minutes skips Apple /search completely and goes straight to iTunes fallback!
    clock.advance(120.0)
    res2 = rt.amp.search_catalog("七里香", "CN", "zh-Hans-CN", artist_limit=5, album_limit=5, song_limit=5)
    assert len(apple_search_hits) == 1  # did NOT hit Apple /search again!
    assert len(res2["songs"]) == 1 and res2["songs"][0]["apple_song_id"] == "66601"
    assert len(res2["artists"]) == 1 and len(res2["albums"]) == 1

    # 3. OpenSubsonic search3 also uses search_catalog fallback during 5-min window!
    # Configure CN default storefront via account
    acc_dir = tmp_path / "data" / "accounts" / "acc_cn"
    acc_dir.mkdir(parents=True, exist_ok=True)
    (acc_dir / "session.json").write_text('{"storefront": "CN"}', encoding="utf-8")
    rt.pool.add_account("CN主号", storefront="CN", priority=10, state_dir=str(acc_dir))
    with _login(app) as admin:
        sub_pw = admin.get("/api/me/subsonic").json()["credential"]["password"]
    with TestClient(app) as anon:
        salt = "s123"
        tok = hashlib.md5((sub_pw + salt).encode()).hexdigest()
        sr = anon.get("/rest/search3", params={"u": "admin", "t": tok, "s": salt, "v": "1.16.1", "c": "test", "f": "json", "query": "夜曲"})
        assert sr.status_code == 200
        songs3 = sr.json()["subsonic-response"]["searchResult3"]["song"]
        assert any(s["id"] == "am-song-66601" for s in songs3)
        assert len(apple_search_hits) == 1  # STILL did not hammer Apple /search!

    # 4. After 5 minutes (300s), one probe hits Apple /search; when 200, resumes primary!
    apple_state["throttled"] = False
    clock.advance(200.0)  # total 320s > 300s
    res3 = rt.amp.search_songs("恢复测试", "CN", "zh-Hans-CN", limit=10)
    assert len(apple_search_hits) == 2
    assert len(res3) == 1 and res3[0]["apple_song_id"] == "88801"


def test_chart_single_import_reused_appended_and_import_id_returned(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    rt = app.state.rt
    rt.import_sources._http_fetch = _mock_charts_http({"all": False})  # type: ignore[assignment]
    rt.imports.matcher.match_song = lambda s, **_k: MatchDecision(state="not_found")  # type: ignore[method-assign]

    with _login(app) as admin:
        # Before any download: import_id is None
        ch0 = admin.get("/api/charts/netease/3778678").json()
        assert ch0["import_id"] is None

        # First download creates one chart import
        imp1 = admin.post("/api/charts/netease/3778678/download", json={"ref_ids": ["ne:102"]}).json()["import"]
        assert admin.get("/api/charts/netease/3778678").json()["import_id"] == imp1["id"]

        # Match ne:102 -> not_found
        assert rt.imports.process_next_pending() is True
        assert admin.get(f"/api/playlist-imports/{imp1['id']}").json()["items"][0]["state"] == "not_found"

        # Second download on same chart with ne:102 (not_found) + ne:103 (new):
        # MUST reuse the SAME import, append ne:103 at pos 1, and reset ne:102 to pending!
        imp2 = admin.post("/api/charts/netease/3778678/download", json={"ref_ids": ["ne:102", "ne:103"]}).json()["import"]
        assert imp2["id"] == imp1["id"]
        assert imp2["total"] == 2
        detail = admin.get(f"/api/playlist-imports/{imp1['id']}").json()
        assert [(it["position"], it["song"]["ref_id"], it["state"]) for it in detail["items"]] == [
            (0, "ne:102", "pending"),
            (1, "ne:103", "pending"),
        ]
        # Still only 1 import row in DB
        assert len(admin.get("/api/playlist-imports").json()["items"]) == 1


def test_charts_error_backoff_5_minutes_skips_upstream_retries(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    rt = app.state.rt
    clock = FakeClock(30_000.0)
    rt.charts._clock = clock

    fail = {"all": False}
    upstream_detail_calls = {"n": 0}
    base_fetch = _mock_charts_http(fail)

    def counting_fetch(url: str, data: Any, hdrs: Any, t: float, m: int):
        if "v6/playlist/detail" in url:
            upstream_detail_calls["n"] += 1
        return base_fetch(url, data, hdrs, t, m)

    rt.import_sources._http_fetch = counting_fetch  # type: ignore[assignment]

    with _login(app) as admin:
        assert admin.get("/api/charts/netease/3778678").status_code == 200
        assert upstream_detail_calls["n"] == 1

        # Expire chart and fail upstream once
        with rt.db.write() as conn:
            conn.execute("UPDATE external_charts SET updated_at = 1 WHERE provider = 'netease' AND chart_id = '3778678'")
        fail["all"] = True
        r1 = admin.get("/api/charts/netease/3778678").json()
        assert r1["warning"] != "" and len(r1["songs"]) == 3
        assert upstream_detail_calls["n"] == 2

        # Within 5 minutes: MUST NOT retry upstream, serves cached data + warning directly!
        clock.advance(120.0)
        r2 = admin.get("/api/charts/netease/3778678").json()
        assert r2["warning"] != "" and len(r2["songs"]) == 3
        assert upstream_detail_calls["n"] == 2

        # After 5 minutes: retries upstream and recovers
        fail["all"] = False
        clock.advance(200.0)
        r3 = admin.get("/api/charts/netease/3778678").json()
        assert r3["warning"] == "" and len(r3["songs"]) == 3
        assert upstream_detail_calls["n"] == 3


def test_search_fallback_unavailable_raises_429_and_subsonic_keeps_local_tracks(tmp_path: Path) -> None:
    import pytest

    app = _make_app(tmp_path)
    rt = app.state.rt
    clock = FakeClock(40_000.0)
    rt.amp._search_clock = clock

    # Seed one local track matching "晴天"
    now = int(time.time())
    with rt.db.write() as conn:
        conn.execute(
            "INSERT INTO tracks (id, title, title_norm, artist, artists_json, album, album_artist, album_artist_norm, duration_ms, file_path, created_at, updated_at) "
            "VALUES ('trk_local_qt', '晴天', '晴天', '周杰伦', '[\"周杰伦\"]', '叶惠美', '周杰伦', '周杰伦', 269000, 'Z/qt.flac', ?, ?)",
            (now, now),
        )

    def amp_429_search(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if path.endswith("/search"):
            raise AmpHttpError(429)
        raise AmpHttpError(500)

    rt.amp._get_json = amp_429_search  # type: ignore[method-assign]

    # Case 1: iTunes is in 429 cooldown -> fallback unavailable -> MUST raise AmpHttpError(429)!
    rt.itunes = ItunesSearchClient(min_interval_secs=0.0, http_get=lambda _u, _t: (429, b""))
    rt.amp.itunes_client = rt.itunes

    with pytest.raises(AmpHttpError) as exc1:
        rt.amp.search_songs("晴天", "CN", "zh-Hans-CN")
    assert exc1.value.status == 429

    # REST /api/apple/search returns 502 with Chinese rate-limit message (not empty 200!)
    with _login(app) as admin:
        r_api = admin.get("/api/apple/search", params={"q": "晴天"})
        assert r_api.status_code == 502
        assert "频繁" in r_api.json()["error"]["message"]

        # OpenSubsonic search3 STILL returns local library track even when online fallback raises 429!
        sub_pw = admin.get("/api/me/subsonic").json()["credential"]["password"]
    with TestClient(app) as anon:
        salt = "s429"
        tok = hashlib.md5((sub_pw + salt).encode()).hexdigest()
        sr = anon.get("/rest/search3", params={"u": "admin", "t": tok, "s": salt, "v": "1.16.1", "c": "test", "f": "json", "query": "晴天"})
        assert sr.status_code == 200
        songs3 = sr.json()["subsonic-response"]["searchResult3"]["song"]
        assert any(s["id"] == "trk_local_qt" for s in songs3)

    # Case 2: iTunes returns 200 with results, but Apple catalog ID lookup raises 500 -> MUST raise 429, NOT []!
    rt.itunes = ItunesSearchClient(
        min_interval_secs=0.0,
        http_get=lambda _u, _t: (200, json.dumps({"results": [{"trackId": 1, "trackName": "晴天", "artistName": "周杰伦", "collectionName": "A", "trackTimeMillis": 269000}]}).encode()),
    )
    rt.amp.itunes_client = rt.itunes
    with pytest.raises(AmpHttpError) as exc2:
        rt.amp.search_songs("晴天2", "CN", "zh-Hans-CN")
    assert exc2.value.status == 429

    # Case 3: iTunes genuinely returns 200 with 0 results -> returns [] cleanly!
    rt.itunes = ItunesSearchClient(min_interval_secs=0.0, http_get=lambda _u, _t: (200, b'{"results":[]}'))
    rt.amp.itunes_client = rt.itunes
    assert rt.amp.search_songs("根本不存在的歌名xyz", "CN", "zh-Hans-CN") == []


def test_amp_search_cache_eviction_caps_size(tmp_path: Path) -> None:
    cfg = AuretoneConfig(data_dir=tmp_path / "d", music_dir=tmp_path / "m", start_worker=False)
    amp = AmpCatalogClient(cfg)
    amp._get_json = lambda _p, _q=None: {"results": {"songs": {"data": []}, "artists": {"data": []}, "albums": {"data": []}}}  # type: ignore[method-assign]

    for i in range(1100):
        amp.search_songs(f"query_{i}", "US", "zh-Hans-CN", limit=5)
    assert len(amp._cache) <= 1024


def test_default_external_fetchers_block_real_network_in_tests(monkeypatch: Any) -> None:
    import urllib.request
    import pytest
    from backend.imports import ImportServiceError
    from backend.imports.itunes import ItunesSearchError, get_global_itunes_client
    from backend.imports.sources import ExternalSourceClient

    urlopen_called = False

    def fail_urlopen(*_a: Any, **_k: Any):
        nonlocal urlopen_called
        urlopen_called = True
        raise AssertionError("Real urllib.request.urlopen must never be called in tests")

    monkeypatch.setattr(urllib.request, "urlopen", fail_urlopen)

    with pytest.raises(ItunesSearchError):
        ItunesSearchClient(min_interval_secs=0.0).search_songs("晴天", "TW")

    with pytest.raises(ItunesSearchError):
        get_global_itunes_client().search_songs("晴天", "TW")

    with pytest.raises(ImportServiceError) as exc_src:
        ExternalSourceClient().fetch_netease_playlist("3778678")
    assert exc_src.value.code == "provider_error"

    with pytest.raises(ImportServiceError) as exc_qq:
        ExternalSourceClient().fetch_qq_playlist("7707261125")
    assert exc_qq.value.code == "provider_error"

    assert urlopen_called is False


def test_search_fallback_preserves_itunes_order_and_prefers_matching_album(tmp_path: Path) -> None:
    cfg = AuretoneConfig(data_dir=tmp_path / "d", music_dir=tmp_path / "m", start_worker=False)
    amp = AmpCatalogClient(cfg)

    # iTunes returns hits in relevance order: #1 晴天 (叶惠美), #2 七里香 (七里香), #3 夜曲 (十一月的萧邦)
    itunes_hits = [
        {"trackId": 1001, "trackName": "晴天", "artistName": "周杰倫", "collectionName": "葉惠美", "trackTimeMillis": 269000},
        {"trackId": 1002, "trackName": "七里香", "artistName": "周杰倫", "collectionName": "七里香", "trackTimeMillis": 299000},
        {"trackId": 1003, "trackName": "夜曲", "artistName": "周杰倫", "collectionName": "十一月的蕭邦", "trackTimeMillis": 226000},
    ]

    def fake_amp_get(path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        if path.endswith("/search"):
            raise AmpHttpError(429)
        if path == "/v1/catalog/tw/songs" and params.get("ids"):
            # Return in scrambled order to prove we follow iTunes rank order, not API return order!
            return {
                "data": [
                    {"id": "1003", "attributes": {"name": "夜曲", "artistName": "周杰倫", "albumName": "十一月的蕭邦", "durationInMillis": 226000, "isrc": "ISRC_3", "url": "https://music.apple.com/tw/album/x/3?i=1003", "playParams": {"id": "1003"}}},
                    {"id": "1001", "attributes": {"name": "晴天", "artistName": "周杰倫", "albumName": "葉惠美", "durationInMillis": 269000, "isrc": "ISRC_1", "url": "https://music.apple.com/tw/album/x/1?i=1001", "playParams": {"id": "1001"}}},
                    {"id": "1002", "attributes": {"name": "七里香", "artistName": "周杰倫", "albumName": "七里香", "durationInMillis": 299000, "isrc": "ISRC_2", "url": "https://music.apple.com/tw/album/x/2?i=1002", "playParams": {"id": "1002"}}},
                ]
            }
        if path == "/v1/catalog/cn/songs" and params.get("filter[isrc]"):
            # Return reversed ISRC order AND put a compilation album BEFORE the matching album for ISRC_1!
            return {
                "data": [
                    {"id": "2003", "attributes": {"name": "夜曲", "artistName": "周杰伦", "albumName": "十一月的萧邦", "durationInMillis": 226000, "isrc": "ISRC_3", "releaseDate": "2005-11-01", "url": "https://music.apple.com/cn/album/x/3?i=2003", "playParams": {"id": "2003"}}},
                    {"id": "2002", "attributes": {"name": "七里香", "artistName": "周杰伦", "albumName": "七里香", "durationInMillis": 299000, "isrc": "ISRC_2", "releaseDate": "2004-08-03", "url": "https://music.apple.com/cn/album/x/2?i=2002", "playParams": {"id": "2002"}}},
                    {"id": "2001_comp", "attributes": {"name": "晴天", "artistName": "周杰伦", "albumName": "华语精选合辑", "albumArtistName": "群星", "durationInMillis": 269000, "isrc": "ISRC_1", "releaseDate": "2010-01-01", "url": "https://music.apple.com/cn/album/x/99?i=2001", "playParams": {"id": "2001_comp"}}},
                    {"id": "2001", "attributes": {"name": "晴天", "artistName": "周杰伦", "albumName": "叶惠美", "durationInMillis": 269000, "isrc": "ISRC_1", "releaseDate": "2003-07-31", "url": "https://music.apple.com/cn/album/x/1?i=2001", "playParams": {"id": "2001"}}},
                ]
            }
        return {"data": []}

    amp._get_json = fake_amp_get  # type: ignore[method-assign]
    amp.itunes_client = ItunesSearchClient(
        min_interval_secs=0.0,
        http_get=lambda _u, _t: (200, json.dumps({"results": itunes_hits}).encode()),
    )

    songs = amp.search_songs("周杰伦", "CN", "zh-Hans-CN", limit=10)
    assert [s["apple_song_id"] for s in songs] == ["2001", "2002", "2003"]
    assert songs[0]["album"] == "叶惠美"


def test_amp_and_itunes_streaming_gzip_decompression_size_cap_and_corrupt_handling(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import gzip
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import pytest
    from backend.apple import amp_client
    from backend.imports import itunes as itunes_mod
    from backend.imports.itunes import ItunesSearchError

    seen_encodings: dict[str, str] = {}
    big_plain = b"A" * 100_000  # compresses to ~200 bytes in gzip!
    big_gzip = gzip.compress(big_plain)
    assert len(big_gzip) < 1024

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: Any) -> None:
            return

        def do_GET(self) -> None:  # noqa: N802
            seen_encodings[self.path] = str(self.headers.get("Accept-Encoding") or "")
            if self.path == "/gzip-text":
                body = gzip.compress("<html>token-script</html>".encode("utf-8"))
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/plain-text":
                body = b"<html>plain-ok</html>"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/v1/catalog/us/songs/1":
                body = gzip.compress(json.dumps({"data": [{"id": "1", "ok": True}]}).encode("utf-8"))
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/v1/catalog/us/songs/2":
                body = json.dumps({"data": [{"id": "2", "plain": True}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/v1/catalog/us/songs/bomb":
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(big_gzip)))
                self.end_headers()
                self.wfile.write(big_gzip)
            elif self.path == "/v1/catalog/us/songs/corrupt":
                body = b"\x1f\x8b\x08\x00not-valid-gzip-stream"
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            elif self.path == "/itunes-gzip":
                body = gzip.compress(json.dumps({"results": [{"trackId": 42}]}).encode("utf-8"))
                self.send_response(200)
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_response(404)
                self.end_headers()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        cfg = AuretoneConfig(
            data_dir=tmp_path / "d",
            music_dir=tmp_path / "m",
            amp_api_base=base,
            amp_web_base=base,
            amp_token_override="test-token",
            start_worker=False,
        )
        amp = AmpCatalogClient(cfg)

        # 1. _get_text handles both gzip and uncompressed, sending Accept-Encoding: gzip
        assert amp._get_text(f"{base}/gzip-text") == "<html>token-script</html>"
        assert "gzip" in seen_encodings["/gzip-text"]
        assert amp._get_text(f"{base}/plain-text") == "<html>plain-ok</html>"

        # 2. _get_json handles both gzip and uncompressed, sending Accept-Encoding: gzip
        assert amp._get_json("/v1/catalog/us/songs/1") == {"data": [{"id": "1", "ok": True}]}
        assert "gzip" in seen_encodings["/v1/catalog/us/songs/1"]
        assert amp._get_json("/v1/catalog/us/songs/2") == {"data": [{"id": "2", "plain": True}]}

        # 3. Decompressed size strictly enforced against MAX_AMP_BYTES even when compressed body is tiny
        monkeypatch.setattr(amp_client, "MAX_AMP_BYTES", 2048)
        with pytest.raises(RuntimeError, match="上限"):
            amp._get_json("/v1/catalog/us/songs/bomb")

        # 4. Corrupt gzip stream surfaces as OSError (network error)
        with pytest.raises(OSError):
            amp._get_json("/v1/catalog/us/songs/corrupt")

        # 5. itunes real default HTTP helper also sends Accept-Encoding: gzip, decompresses, enforces cap & corrupt error
        # Restore the real function temporarily for loopback server only
        real_itunes_get = itunes_mod._real_default_http_get
        status, raw = real_itunes_get(f"{base}/itunes-gzip", 5.0)
        assert status == 200 and json.loads(raw.decode("utf-8")) == {"results": [{"trackId": 42}]}
        assert "gzip" in seen_encodings["/itunes-gzip"]
        with pytest.raises(ItunesSearchError):
            real_itunes_get(f"{base}/v1/catalog/us/songs/corrupt", 5.0)
    finally:
        server.shutdown()
        server.server_close()
