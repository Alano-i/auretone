"""Offline tests for playlist imports: SSRF, sources, rate limiter, workflow, playlist sync, FK safety, and DB upgrade."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.config import AuretoneConfig
from backend.db import Database
from backend.imports import ImportServiceError
from backend.imports.itunes import (
    PRIORITY_CHART_SINGLE,
    PRIORITY_IMPORT,
    PRIORITY_INTERACTIVE,
    ItunesRateLimitedError,
    ItunesSearchClient,
    ItunesWaitTimeoutError,
)
from backend.imports.matcher import MatchDecision
from backend.imports.sources import ExternalSourceClient, is_allowed_source_url, parse_text_song_list

ADMIN = ("admin", "admin-password")


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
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
    # Isolate iTunes client per test app so tests run cleanly in parallel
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


def _insert_track(db: Database, tid: str, title: str, artist: str, *, album: str = "Album", duration_ms: int = 200_000, apple_id: str = "", isrc: str = "") -> None:
    now = int(time.time())
    with db.write() as conn:
        conn.execute(
            """
            INSERT INTO tracks (
                id, title, title_norm, artist, artists_json, album, album_artist, album_artist_norm,
                duration_ms, isrc, apple_song_id, file_path, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tid, title, title.lower(), artist, json.dumps([artist], ensure_ascii=False),
                album, artist, artist.lower(), duration_ms, isrc, apple_id, f"A/{tid}.flac", now, now,
            ),
        )


def _catalog_song(sid: str, title: str, artist: str, *, isrc: str = "", storefront: str = "CN", duration_ms: int = 200_000) -> dict[str, Any]:
    return {
        "ref_id": f"am:{storefront}:{sid}",
        "apple_song_id": sid,
        "storefront": storefront,
        "lang": "zh-Hans-CN",
        "title": title,
        "artist": artist,
        "artists": [artist],
        "artist_id": "10",
        "album": "Album",
        "album_id": "20",
        "album_artist": artist,
        "isrc": isrc,
        "release_date": "2020-01-01",
        "track_no": 1,
        "disc_no": 1,
        "duration_ms": duration_ms,
        "genre": "Pop",
        "audio_traits": ["lossless"],
        "has_lyrics": True,
        "cover_url": "",
        "view_url": f"https://music.apple.com/{storefront.lower()}/album/a/20?i={sid}",
    }


# ---- 1. SSRF, Short-Link Redirects & Source Parsing -----------------------


def test_ssrf_url_whitelist_and_redirect_validation() -> None:
    # Whitelist checks
    assert is_allowed_source_url("https://music.163.com/playlist?id=12345")
    assert is_allowed_source_url("https://163cn.tv/abc123")
    assert is_allowed_source_url("https://c6.y.qq.com/base/fcgi-bin/u?__=xyz")
    assert not is_allowed_source_url("file:///etc/passwd")
    assert not is_allowed_source_url("http://127.0.0.1/playlist?id=1")
    assert not is_allowed_source_url("https://169.254.169.254/latest/meta-data")
    assert not is_allowed_source_url("https://music.163.com.evil.com/playlist?id=1")
    assert not is_allowed_source_url("https://user:pass@music.163.com/playlist?id=1")

    # Multi-hop valid short link (2 hops)
    def ok_redirects(url: str, _data: Any, _hdrs: Any, _t: float, _m: int):
        if url == "https://163cn.tv/short1":
            return 302, {"location": "https://y.music.163.com/m/share?x=1"}, b""
        if url == "https://y.music.163.com/m/share?x=1":
            return 302, {"location": "https://music.163.com/#/playlist?id=13498529642"}, b""
        return 200, {}, b""

    client = ExternalSourceClient(http_fetch=ok_redirects)
    ref = client.resolve_playlist_url("分享歌单「精选」https://163cn.tv/short1 （来自@网易云音乐）")
    assert ref.provider == "netease" and ref.resource_id == "13498529642"

    # Redirect to disallowed host must be blocked immediately
    def bad_redirect(url: str, _data: Any, _hdrs: Any, _t: float, _m: int):
        return 302, {"location": "http://192.168.1.10/admin"}, b""

    with pytest.raises(ImportServiceError) as exc_bad:
        ExternalSourceClient(http_fetch=bad_redirect).resolve_playlist_url("https://163cn.tv/ssrf")
    assert exc_bad.value.code == "invalid_url"

    # More than 5 redirect hops must be rejected
    hop_count = 0

    def loop_redirect(url: str, _data: Any, _hdrs: Any, _t: float, _m: int):
        nonlocal hop_count
        hop_count += 1
        return 302, {"location": f"https://c6.y.qq.com/hop/{hop_count}"}, b""

    with pytest.raises(ImportServiceError) as exc_hops:
        ExternalSourceClient(http_fetch=loop_redirect).resolve_playlist_url("https://c6.y.qq.com/start")
    assert exc_hops.value.code == "invalid_url"
    assert "重定向" in exc_hops.value.message
    assert hop_count <= 6


def test_source_distinct_chinese_errors_and_1000_cap() -> None:
    # Private/empty playlist -> playlist_unavailable
    def private_ne(_u: str, _d: Any, _h: Any, _t: float, _m: int):
        return 200, {}, json.dumps({"code": 200, "playlist": {"name": "私密", "trackIds": []}}).encode()

    with pytest.raises(ImportServiceError) as exc_priv:
        ExternalSourceClient(http_fetch=private_ne).fetch_netease_playlist("12345")
    assert exc_priv.value.code == "playlist_unavailable"

    # Upstream API schema change -> provider_error
    def broken_api(_u: str, _d: Any, _h: Any, _t: float, _m: int):
        return 200, {}, b'{"unexpected": true}'

    with pytest.raises(ImportServiceError) as exc_api:
        ExternalSourceClient(http_fetch=broken_api).fetch_qq_playlist("7707261125")
    assert exc_api.value.code == "provider_error"

    # Netease > 1000 songs: truncated to 1000 with warning, batched by 200 in order
    detail_batches: list[int] = []

    def huge_ne(url: str, data: bytes | None, _h: Any, _t: float, _m: int):
        if "v6/playlist/detail" in url:
            return 200, {}, json.dumps({
                "code": 200,
                "playlist": {
                    "name": "大歌单",
                    "coverImgUrl": "http://p1.music.126.net/cover.jpg",
                    "trackCount": 1050,
                    "trackIds": [{"id": i} for i in range(1, 1051)],
                    "tracks": [],
                },
            }).encode()
        if "v3/song/detail" in url:
            assert data is not None
            import urllib.parse
            raw_c = urllib.parse.unquote(data.decode().split("c=", 1)[1])
            ids = [x["id"] for x in json.loads(raw_c)]
            detail_batches.append(len(ids))
            return 200, {}, json.dumps({
                "code": 200,
                "songs": [{"id": i, "name": f"Song {i}", "ar": [{"name": "Artist"}], "al": {"name": "Alb", "picUrl": ""}, "dt": 200000} for i in ids],
            }).encode()
        raise AssertionError(url)

    pl = ExternalSourceClient(http_fetch=huge_ne).fetch_netease_playlist("99999")
    assert len(pl.songs) == 1000
    assert detail_batches == [200, 200, 200, 200, 200]
    assert "1050" in pl.warning and "1000" in pl.warning
    assert pl.cover_url.startswith("https://")
    assert pl.songs[0]["title"] == "Song 1" and pl.songs[-1]["title"] == "Song 1000"

    # Text parser > 1000 lines truncated with warning
    txt = "\n".join(f"{i}. 歌曲{i} - 歌手{i}" for i in range(1, 1020))
    tpl = parse_text_song_list(txt, name="我的文本")
    assert len(tpl.songs) == 1000
    assert "1000" in tpl.warning
    assert tpl.songs[0]["title"] == "歌曲1" and tpl.songs[0]["artists"] == ["歌手1"]


# ---- 2. iTunes Rate Limiter, Cooldown & Priority --------------------------


def test_itunes_rate_limiter_cooldown_exponential_and_priority() -> None:
    clock = FakeClock(1000.0)
    statuses = [429, 403, 200]
    idx = 0

    def fake_http(_url: str, _timeout: float) -> tuple[int, bytes]:
        nonlocal idx
        st = statuses[idx]
        idx += 1
        return st, b'{"results":[]}'

    limiter = ItunesSearchClient(min_interval_secs=3.1, cooldown_base_secs=300.0, cooldown_max_secs=3600.0, clock=clock, http_get=fake_http)

    # First 429 -> 5 min (300s) cooldown
    with pytest.raises(ItunesRateLimitedError) as e1:
        limiter.search_songs("a", "TW")
    assert int(round(e1.value.retry_after)) == 300

    # Still inside cooldown -> immediately rejected without calling HTTP
    clock.advance(100.0)
    with pytest.raises(ItunesRateLimitedError):
        limiter.search_songs("b", "TW")
    assert idx == 1

    # Cooldown ends -> second 403 doubles to 10 min (600s)
    clock.advance(201.0)
    with pytest.raises(ItunesRateLimitedError) as e2:
        limiter.search_songs("c", "TW")
    assert int(round(e2.value.retry_after)) == 600

    # After 600s -> 200 resets cooldown streak
    clock.advance(601.0)
    assert limiter.search_songs("d", "TW") == []
    assert limiter.cooldown_remaining() == 0.0

    # max_wait budget rejected immediately when interval exceeds budget
    with pytest.raises(ItunesWaitTimeoutError):
        limiter.search_songs("e", "TW", priority=PRIORITY_INTERACTIVE, max_wait=1.0)


def test_itunes_priority_order_interactive_preempts_import() -> None:
    order: list[str] = []
    started_first = threading.Event()
    release_first = threading.Event()

    def slow_first(url: str, _t: float) -> tuple[int, bytes]:
        if "first" in url:
            started_first.set()
            release_first.wait(timeout=2.0)
            order.append("first")
        elif "interactive" in url:
            order.append("interactive")
        elif "chart" in url:
            order.append("chart")
        else:
            order.append("import")
        return 200, b'{"results":[]}'

    limiter = ItunesSearchClient(min_interval_secs=0.02, http_get=slow_first)
    t0 = threading.Thread(target=limiter.search_songs, args=("first", "TW"), kwargs={"priority": PRIORITY_IMPORT})
    t0.start()
    assert started_first.wait(timeout=2.0)

    t_imp = threading.Thread(target=limiter.search_songs, args=("import", "TW"), kwargs={"priority": PRIORITY_IMPORT})
    t_chart = threading.Thread(target=limiter.search_songs, args=("chart", "TW"), kwargs={"priority": PRIORITY_CHART_SINGLE})
    t_inter = threading.Thread(target=limiter.search_songs, args=("interactive", "TW"), kwargs={"priority": PRIORITY_INTERACTIVE})
    t_imp.start()
    time.sleep(0.02)
    t_chart.start()
    time.sleep(0.02)
    t_inter.start()
    time.sleep(0.03)

    release_first.set()
    for t in (t0, t_imp, t_chart, t_inter):
        t.join(timeout=3.0)

    assert order == ["first", "interactive", "chart", "import"]


# ---- 3. Full Import Lifecycle, Playlist Sync, Cleared Jobs & FK Safety ----


def test_playlist_import_full_lifecycle_dedupe_partial_confirm_and_playlist_sync(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    rt = app.state.rt
    _insert_track(rt.db, "trk_lib0", "已在库曲", "歌手A", duration_ms=200_000, apple_id="1000")

    # Mock Netease source returning 4 songs: pos 0 in_library, pos 1 matched, pos 2 review, pos 3 not_found
    def fake_ne(url: str, _d: Any, _h: Any, _t: float, _m: int):
        if "v6/playlist/detail" in url:
            return 200, {}, json.dumps({
                "code": 200,
                "playlist": {
                    "name": "我的最爱",
                    "coverImgUrl": "https://img.example/pl.jpg",
                    "trackIds": [{"id": 1}, {"id": 2}, {"id": 3}, {"id": 4}],
                    "tracks": [
                        {"id": 1, "name": "已在库曲", "ar": [{"name": "歌手A"}], "al": {"name": "Album", "picUrl": ""}, "dt": 200000},
                        {"id": 2, "name": "可匹配曲", "ar": [{"name": "歌手B"}], "al": {"name": "Album", "picUrl": ""}, "dt": 200000},
                        {"id": 3, "name": "需确认曲", "ar": [{"name": "歌手C"}], "al": {"name": "Album", "picUrl": ""}, "dt": 200000},
                        {"id": 4, "name": "找不到的歌", "ar": [{"name": "歌手D"}], "al": {"name": "Album", "picUrl": ""}, "dt": 200000},
                    ],
                },
            }).encode()
        raise AssertionError(url)

    rt.import_sources._http_fetch = fake_ne  # type: ignore[assignment]

    song_b = _catalog_song("2001", "可匹配曲", "歌手B", isrc="ISRC_B")
    song_c_live = _catalog_song("3001", "需确认曲 (Live)", "歌手C", isrc="ISRC_C")
    song_d_rematched = _catalog_song("4001", "找不到的歌", "歌手D", isrc="ISRC_D")

    rematch_mode = {"hit_d": False}

    def fake_match(song: dict[str, Any], **_kw: Any) -> MatchDecision:
        if song["title"] == "可匹配曲":
            return MatchDecision(state="matched", match=song_b, candidates=[song_b], reason="")
        if song["title"] == "需确认曲":
            return MatchDecision(state="review", match=None, candidates=[song_c_live], reason="现场版")
        if song["title"] == "找不到的歌" and rematch_mode["hit_d"]:
            return MatchDecision(state="matched", match=song_d_rematched, candidates=[song_d_rematched], reason="")
        return MatchDecision(state="not_found", match=None, candidates=[], reason="")

    rt.imports.matcher.match_song = fake_match  # type: ignore[method-assign]

    with _login(app) as admin:
        # 1. Create import: synchronous local match marks pos 0 in_library immediately
        r1 = admin.post("/api/playlist-imports", json={"url": "https://music.163.com/#/playlist?id=55555"})
        assert r1.status_code == 200, r1.text
        b1 = r1.json()
        assert b1["ok"] and not b1.get("existing")
        imp_id = b1["import"]["id"]
        assert b1["import"]["counts"]["in_library"] == 1
        assert b1["import"]["counts"]["pending"] == 3
        assert b1["import"]["status"] == "matching"

        # 2. Same unfinished source -> returns existing: true
        r_dup = admin.post("/api/playlist-imports", json={"url": "https://music.163.com/playlist?id=55555"})
        assert r_dup.status_code == 200
        assert r_dup.json()["existing"] is True
        assert r_dup.json()["import"]["id"] == imp_id

        # 3. Match only 1 pending item (pos 1) -> partial confirm while still matching!
        assert rt.imports.process_next_pending() is True
        # Record deleted recording for song_b to ensure playlist_import clears it (NOT automatic source!)
        rt.db.record_deleted_recording(song_b)
        assert rt.db.is_recording_deleted(song_b) is True

        c1 = admin.post(f"/api/playlist-imports/{imp_id}/confirm", json={"positions": None, "create_playlist": True, "playlist_name": "我的导入歌单"})
        assert c1.status_code == 200, c1.text
        cb1 = c1.json()
        assert cb1["queued"] == 1
        assert cb1["playlist_id"] is not None
        pl_id = cb1["playlist_id"]
        assert rt.db.is_recording_deleted(song_b) is False  # explicit user confirm cleared deletion suppression

        # Verify job payload has source="playlist_import" and import_id
        jobs = admin.get("/api/jobs").json()["items"]
        assert len(jobs) == 1
        assert jobs[0]["payload"]["source"] == "playlist_import"
        assert jobs[0]["payload"]["import_id"] == imp_id

        # Verify in_library song (pos 0) was immediately added to user_playlists
        with rt.db.read() as conn:
            pl_tracks = [r["track_id"] for r in conn.execute("SELECT track_id FROM user_playlist_items WHERE playlist_id = ? ORDER BY position", (pl_id,))]
        assert pl_tracks == ["trk_lib0"]

        # 4. Finish matching remaining items (pos 2 -> review, pos 3 -> not_found)
        assert rt.imports.process_next_pending() is True
        assert rt.imports.process_next_pending() is True
        assert rt.imports.process_next_pending() is False

        # Filter by state=review
        rev = admin.get(f"/api/playlist-imports/{imp_id}", params={"state": "review"}).json()
        assert len(rev["items"]) == 1 and rev["items"][0]["position"] == 2 and rev["items"][0]["reason"] == "现场版"

        # 5. PATCH item 2 to select candidate; PATCH item 3 skip & unskip
        p_sel = admin.patch(f"/api/playlist-imports/{imp_id}/items/2", json={"song": song_c_live}).json()
        assert p_sel["item"]["state"] == "matched"
        p_skip = admin.patch(f"/api/playlist-imports/{imp_id}/items/3", json={"skip": True}).json()
        assert p_skip["item"]["state"] == "skipped"
        p_unskip = admin.patch(f"/api/playlist-imports/{imp_id}/items/3", json={"skip": False}).json()
        assert p_unskip["item"]["state"] == "not_found"

        # 6. Repeat confirm: queues ONLY pos 2, does NOT create a second playlist!
        c2 = admin.post(f"/api/playlist-imports/{imp_id}/confirm", json={"positions": [2], "create_playlist": True, "playlist_name": "改名不应新建"})
        assert c2.status_code == 200
        assert c2.json()["queued"] == 1
        assert c2.json()["playlist_id"] == pl_id
        with rt.db.read() as conn:
            assert conn.execute("SELECT COUNT(*) FROM user_playlists").fetchone()[0] == 1

        # 7. Simulate user removing trk_lib0 from playlist & adding a custom track trk_custom
        _insert_track(rt.db, "trk_custom", "用户自加曲", "自定义", duration_ms=180_000)
        with rt.db.write() as conn:
            conn.execute("DELETE FROM user_playlist_items WHERE playlist_id = ?", (pl_id,))
            conn.execute("INSERT INTO user_playlist_items (playlist_id, position, track_id, added_at) VALUES (?, 0, 'trk_custom', 1)", (pl_id,))

        # 8. Simulate out-of-order downloads: pos 2 finishes FIRST, then pos 1 finishes AFTER job rows are cleared!
        _insert_track(rt.db, "trk_dl2", "需确认曲 (Live)", "歌手C", apple_id="3001", isrc="ISRC_C")
        all_jobs = {j["payload"]["import_position"]: j["id"] for j in admin.get("/api/jobs").json()["items"]}
        rt.queue._mark_succeeded(all_jobs[2], "acc1", {"track_id": "trk_dl2"})

        # Now clear ALL jobs from DB (simulating user clearing finished jobs) and install pos 1 track
        _insert_track(rt.db, "trk_dl1", "可匹配曲", "歌手B", apple_id="2001", isrc="ISRC_B")
        with rt.db.write() as conn:
            conn.execute("DELETE FROM jobs")

        # Reading the import reconciles cleared jobs by Apple ID / ISRC and syncs playlist!
        detail = admin.get(f"/api/playlist-imports/{imp_id}").json()
        states = {it["position"]: it["state"] for it in detail["items"]}
        assert states[1] == "downloaded" and states[2] == "downloaded"

        # Playlist check:
        # - trk_lib0 (removed by user) MUST NOT be re-added!
        # - trk_custom (user-added) MUST remain untouched!
        # - trk_dl1 (pos 1) inserted BEFORE trk_dl2 (pos 2) even though pos 2 finished first!
        with rt.db.read() as conn:
            pl_tracks = [r["track_id"] for r in conn.execute("SELECT track_id FROM user_playlist_items WHERE playlist_id = ? ORDER BY position", (pl_id,))]
        assert "trk_lib0" not in pl_tracks
        assert pl_tracks == ["trk_custom", "trk_dl1", "trk_dl2"]

        # 9. Deleting a downloaded track from tracks must NOT fail on FK constraint
        with rt.db.write() as conn:
            conn.execute("DELETE FROM tracks WHERE id = 'trk_dl1'")
        detail_after_del = admin.get(f"/api/playlist-imports/{imp_id}").json()
        pos1 = next(it for it in detail_after_del["items"] if it["position"] == 1)
        assert pos1["track_id"] is None and pos1["state"] == "downloaded"

        # 10. Rematch resets not_found item 3 and finds it
        rematch_mode["hit_d"] = True
        rm = admin.post(f"/api/playlist-imports/{imp_id}/rematch").json()
        assert rm["import"]["counts"]["pending"] == 1
        assert rt.imports.process_next_pending() is True
        detail2 = admin.get(f"/api/playlist-imports/{imp_id}").json()
        pos3 = next(it for it in detail2["items"] if it["position"] == 3)
        assert pos3["state"] == "matched"

        # 11. DELETE import keeps user_playlists and tracks untouched
        del_r = admin.delete(f"/api/playlist-imports/{imp_id}")
        assert del_r.status_code == 200
        assert admin.get(f"/api/playlist-imports/{imp_id}").status_code == 404
        with rt.db.read() as conn:
            assert conn.execute("SELECT COUNT(*) FROM user_playlists WHERE id = ?", (pl_id,)).fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM tracks WHERE id = 'trk_dl2'").fetchone()[0] == 1


def test_import_pauses_on_itunes_429_and_auto_resumes_and_api_token_owner(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    rt = app.state.rt
    clock = FakeClock(5000.0)
    calls = {"n": 0}

    def flaky_itunes(_url: str, _t: float) -> tuple[int, bytes]:
        calls["n"] += 1
        if calls["n"] == 1:
            return 429, b""
        return 200, json.dumps({
            "results": [{"trackId": 777, "trackName": "晴天", "artistName": "周杰伦", "collectionName": "叶惠美", "trackTimeMillis": 269000}]
        }).encode()

    rt.itunes = ItunesSearchClient(min_interval_secs=0.0, cooldown_base_secs=300.0, clock=clock, http_get=flaky_itunes)
    rt.imports.itunes = rt.itunes
    rt.imports.matcher.itunes = rt.itunes
    rt.amp._get_json = lambda path, params=None: (  # type: ignore[method-assign]
        {"data": [{"id": "777", "attributes": {"name": "晴天", "artistName": "周杰伦", "albumName": "叶惠美", "durationInMillis": 269000, "isrc": "TW777", "playParams": {"id": "777"}, "url": "https://music.apple.com/us/album/x/1?i=777"}}]}
        if "songs" in path else {"data": []}
    )

    with _login(app) as admin:
        # Create rw and ro API tokens
        rw_tok = admin.post("/api/api-tokens", json={"label": "rw", "scope": "library_write"}).json()["raw_token"]
        ro_tok = admin.post("/api/api-tokens", json={"label": "ro", "scope": "read_only"}).json()["raw_token"]
        # Create plain member
        admin.post("/api/users", json={"username": "m1", "password": "member-password", "role": "member"})

    with TestClient(app) as anon:
        # Permission checks
        assert anon.get("/api/playlist-imports").status_code == 401
        assert anon.post("/api/playlist-imports", json={"text": "晴天 - 周杰伦"}, headers={"Authorization": f"Bearer {ro_tok}"}).status_code == 403
        assert anon.get("/api/playlist-imports", headers={"Authorization": f"Bearer {ro_tok}"}).status_code == 200

        # Create via at_rw_ token
        r = anon.post(
            "/api/playlist-imports",
            json={"text": "晴天 - 周杰伦", "name": "令牌歌单"},
            headers={"Authorization": f"Bearer {rw_tok}"},
        )
        assert r.status_code == 200
        imp_id = r.json()["import"]["id"]

        # First matching attempt hits iTunes 429 -> paused + warning + NOT written to match cache!
        assert rt.imports.process_next_pending() is True
        st_paused = anon.get(f"/api/playlist-imports/{imp_id}", headers={"Authorization": f"Bearer {ro_tok}"}).json()["import"]
        assert st_paused["status"] == "paused"
        assert "限流" in st_paused["warning"]
        with rt.db.read() as conn:
            assert conn.execute("SELECT COUNT(*) FROM playlist_match_cache").fetchone()[0] == 0

        # After cooldown elapses -> auto-resumes, clears warning, matches!
        clock.advance(301.0)
        assert rt.imports.process_next_pending() is True
        st_ready = anon.get(f"/api/playlist-imports/{imp_id}", headers={"Authorization": f"Bearer {ro_tok}"}).json()["import"]
        assert st_ready["status"] == "ready"
        assert st_ready["warning"] == ""
        assert st_ready["counts"]["matched"] == 1

        # Confirm with API token creates playlist owned by token's creator (admin)
        c = anon.post(
            f"/api/playlist-imports/{imp_id}/confirm",
            json={"positions": None, "create_playlist": True, "playlist_name": "令牌建歌单"},
            headers={"Authorization": f"Bearer {rw_tok}"},
        )
        assert c.status_code == 200
        pl_id = c.json()["playlist_id"]
        assert pl_id is not None
        with rt.db.read() as conn:
            owner_role = conn.execute(
                "SELECT u.role FROM user_playlists p JOIN users u ON u.id = p.user_id WHERE p.id = ?",
                (pl_id,),
            ).fetchone()["role"]
        assert owner_role == "admin"

    # Plain member cannot view or create imports
    with _login(app, ("m1", "member-password")) as member:
        assert member.get("/api/playlist-imports").status_code == 403
        assert member.post("/api/playlist-imports", json={"text": "晴天 - 周杰伦"}).status_code == 403


def test_db_upgrade_from_v078_preserves_existing_tables_and_data(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    # Create minimal v0.7.8 schema (existing tables only, no new import/chart tables)
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE users (
            id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL DEFAULT '',
            password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'member', is_active INTEGER NOT NULL DEFAULT 1,
            can_ondemand_download INTEGER NOT NULL DEFAULT 0, can_web_login INTEGER NOT NULL DEFAULT 1,
            created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
        );
        INSERT INTO users VALUES ('u1', 'admin', 'Admin', 'hash', 'admin', 1, 1, 1, 1, 1);
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at INTEGER NOT NULL);
        """
    )
    conn.commit()
    conn.close()

    # Upgrading with Database adds new tables while keeping existing rows intact
    db = Database(db_path)
    with db.read() as c:
        tables = {r["name"] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        assert {"playlist_imports", "playlist_import_items", "playlist_match_cache", "external_charts"}.issubset(tables)
        assert c.execute("SELECT username FROM users WHERE id = 'u1'").fetchone()["username"] == "admin"


def test_match_cache_matched_permanent_and_not_found_expires_after_7_days(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    rt = app.state.rt
    clock = FakeClock(1_700_000_000.0)
    calls = {"hit": 0, "miss": 0}

    def fake_itunes(url: str, _t: float) -> tuple[int, bytes]:
        if "%E6%99%B4%E5%A4%A9" in url:
            calls["hit"] += 1
            return 200, json.dumps({
                "results": [{"trackId": 111, "trackName": "晴天", "artistName": "周杰伦", "collectionName": "叶惠美", "trackTimeMillis": 269000}]
            }).encode()
        calls["miss"] += 1
        return 200, b'{"results":[]}'

    rt.itunes = ItunesSearchClient(min_interval_secs=0.0, http_get=fake_itunes)
    rt.imports.matcher.itunes = rt.itunes
    rt.imports.matcher._clock = clock
    rt.amp._get_json = lambda path, params=None: (  # type: ignore[method-assign]
        {"data": [{"id": "111", "attributes": {"name": "晴天", "artistName": "周杰伦", "albumName": "叶惠美", "durationInMillis": 269000, "isrc": "TW111", "playParams": {"id": "111"}, "url": "https://music.apple.com/us/album/x/1?i=111"}}]}
        if "songs" in path else {"data": []}
    )

    hit_song = {"title": "晴天", "artists": ["周杰伦"], "album": "叶惠美", "duration_ms": 269000}
    miss_song = {"title": "完全不存在的冷门歌", "artists": ["无人"], "album": "", "duration_ms": 200000}

    # Initial queries populate cache
    assert rt.imports.matcher.match_song(hit_song, storefronts=["US"], lang="zh-Hans-CN").state == "matched"
    assert rt.imports.matcher.match_song(miss_song, storefronts=["US"], lang="zh-Hans-CN").state == "not_found"
    hit_calls_1, miss_calls_1 = calls["hit"], calls["miss"]

    # Within 7 days: both served from cache without calling iTunes
    clock.advance(6 * 86400)
    assert rt.imports.matcher.match_song(hit_song, storefronts=["US"], lang="zh-Hans-CN").state == "matched"
    assert rt.imports.matcher.match_song(miss_song, storefronts=["US"], lang="zh-Hans-CN").state == "not_found"
    assert calls["hit"] == hit_calls_1 and calls["miss"] == miss_calls_1

    # After 7 days: matched STILL cached permanently, not_found re-queried!
    clock.advance(2 * 86400)
    assert rt.imports.matcher.match_song(hit_song, storefronts=["US"], lang="zh-Hans-CN").state == "matched"
    assert rt.imports.matcher.match_song(miss_song, storefronts=["US"], lang="zh-Hans-CN").state == "not_found"
    assert calls["hit"] == hit_calls_1
    assert calls["miss"] > miss_calls_1


def test_retried_failed_download_updates_import_and_syncs_playlist(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    rt = app.state.rt
    song1 = _catalog_song("5101", "重试歌曲1", "歌手R", isrc="ISRC_R1")
    song2 = _catalog_song("5102", "重试歌曲2", "歌手R", isrc="ISRC_R2")

    def fake_match(song: dict[str, Any], **_kw: Any) -> MatchDecision:
        s = song1 if song["title"] == "重试歌曲1" else song2
        return MatchDecision(state="matched", match=s, candidates=[s])

    rt.imports.matcher.match_song = fake_match  # type: ignore[method-assign]

    with _login(app) as admin:
        imp_id = admin.post("/api/playlist-imports", json={"text": "重试歌曲1 - 歌手R\n重试歌曲2 - 歌手R", "name": "重试测试"}).json()["import"]["id"]
        assert rt.imports.process_next_pending() is True
        assert rt.imports.process_next_pending() is True

        conf = admin.post(f"/api/playlist-imports/{imp_id}/confirm", json={"positions": None, "create_playlist": True, "playlist_name": "重试歌单"}).json()
        pl_id = conf["playlist_id"]
        assert conf["queued"] == 2 and pl_id

        jobs = {j["payload"]["import_position"]: j["id"] for j in admin.get("/api/jobs").json()["items"]}
        # Both jobs fail initially
        rt.queue._mark_failed(jobs[0], "临时下载错误")
        rt.queue._mark_failed(jobs[1], "临时下载错误")
        d_fail = admin.get(f"/api/playlist-imports/{imp_id}").json()
        assert [it["state"] for it in d_fail["items"]] == ["failed", "failed"]

        # Case A: Retry job 0 via /api/jobs/{id}/retry -> reconciles back to queued, then succeeds -> downloaded + added to playlist!
        assert admin.post(f"/api/jobs/{jobs[0]}/retry").status_code == 200
        d_requeued = admin.get(f"/api/playlist-imports/{imp_id}").json()
        assert d_requeued["items"][0]["state"] == "queued"
        assert d_requeued["import"]["status"] == "downloading"

        _insert_track(rt.db, "trk_r1", "重试歌曲1", "歌手R", apple_id="5101", isrc="ISRC_R1")
        rt.queue._mark_succeeded(jobs[0], "acc1", {"track_id": "trk_r1"})
        d_ok0 = admin.get(f"/api/playlist-imports/{imp_id}").json()
        assert d_ok0["items"][0]["state"] == "downloaded"
        assert d_ok0["items"][0]["track_id"] == "trk_r1"

        # Case B: Retry job 1, job succeeds AND finished jobs are cleared without calling on_job_finished -> reconcile catches it!
        assert admin.post(f"/api/jobs/{jobs[1]}/retry").status_code == 200
        _insert_track(rt.db, "trk_r2", "重试歌曲2", "歌手R", apple_id="5102", isrc="ISRC_R2")
        with rt.db.write() as conn:
            conn.execute("UPDATE playlist_import_items SET state = 'failed' WHERE import_id = ? AND position = 1", (imp_id,))
            conn.execute("DELETE FROM jobs WHERE id = ?", (jobs[1],))
        d_ok1 = admin.get(f"/api/playlist-imports/{imp_id}").json()
        assert d_ok1["items"][1]["state"] == "downloaded"
        assert d_ok1["items"][1]["track_id"] == "trk_r2"

        # Both retried tracks are now in the playlist in source order!
        with rt.db.read() as conn:
            tids = [r["track_id"] for r in conn.execute("SELECT track_id FROM user_playlist_items WHERE playlist_id = ? ORDER BY position", (pl_id,))]
        assert tids == ["trk_r1", "trk_r2"]


def test_transient_network_error_backoff_and_unexpected_exception_isolation(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    rt = app.state.rt
    clock = FakeClock(20_000.0)
    rt.imports._clock = clock

    from backend.imports.itunes import ItunesSearchError

    calls = {"s0": 0, "s1": 0, "s2": 0}
    song2 = _catalog_song("5202", "正常歌曲", "歌手2", isrc="ISRC_5202")

    def flaky_match(song: dict[str, Any], **_kw: Any) -> MatchDecision:
        if song["title"] == "断网歌曲":
            calls["s0"] += 1
            raise ItunesSearchError("连接超时")
        if song["title"] == "异常歌曲":
            calls["s1"] += 1
            raise ValueError("unexpected parse crash")
        calls["s2"] += 1
        return MatchDecision(state="matched", match=song2, candidates=[song2])

    rt.imports.matcher.match_song = flaky_match  # type: ignore[method-assign]

    with _login(app) as admin:
        imp_id = admin.post(
            "/api/playlist-imports",
            json={"text": "断网歌曲 - 歌手0\n异常歌曲 - 歌手1\n正常歌曲 - 歌手2", "name": "容错测试"},
        ).json()["import"]["id"]

        # Attempt 1 -> transient error -> backoff 5s, paused, item STILL pending (not failed yet!)
        assert rt.imports.process_next_pending() is True
        d1 = admin.get(f"/api/playlist-imports/{imp_id}").json()
        assert d1["import"]["status"] == "paused"
        assert d1["import"]["warning"] != ""
        assert d1["items"][0]["state"] == "pending"

        # While item 0 is in 5s backoff, item 1 (unexpected error) and item 2 (healthy) are NOT blocked!
        clock.advance(2.0)
        assert rt.imports.process_next_pending() is True
        assert calls["s1"] == 1
        assert admin.get(f"/api/playlist-imports/{imp_id}").json()["items"][1]["state"] == "failed"

        assert rt.imports.process_next_pending() is True
        assert calls["s2"] == 1
        assert admin.get(f"/api/playlist-imports/{imp_id}").json()["items"][2]["state"] == "matched"

        # Now ONLY item 0 remains pending and is still in its 5s backoff -> returns False without retrying early!
        assert rt.imports.process_next_pending() is False
        assert calls["s0"] == 1

        # Attempt 2 (after 5s) -> backoff 30s, still pending
        clock.advance(4.0)
        assert rt.imports.process_next_pending() is True
        assert calls["s0"] == 2
        assert admin.get(f"/api/playlist-imports/{imp_id}").json()["items"][0]["state"] == "pending"

        # Attempt 3 (after 30s) -> backoff 120s, still pending
        clock.advance(31.0)
        assert rt.imports.process_next_pending() is True
        assert calls["s0"] == 3
        assert admin.get(f"/api/playlist-imports/{imp_id}").json()["items"][0]["state"] == "pending"

        # Attempt 4 (after 120s) -> retries exhausted -> marks item 0 failed!
        clock.advance(121.0)
        assert rt.imports.process_next_pending() is True
        assert calls["s0"] == 4
        final = admin.get(f"/api/playlist-imports/{imp_id}").json()
        assert [it["state"] for it in final["items"]] == ["failed", "failed", "matched"]
        assert final["import"]["status"] == "ready"


def test_reimport_same_playlist_reuses_and_appends_new_songs_and_empty_confirm(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    rt = app.state.rt
    _insert_track(rt.db, "trk_a", "歌A", "歌手A", duration_ms=200_000)
    _insert_track(rt.db, "trk_c", "歌C", "歌手C", duration_ms=200_000)

    playlist_tracks = [
        {"id": 1, "name": "歌A", "ar": [{"name": "歌手A"}], "al": {"name": "Album", "picUrl": ""}, "dt": 200000},
        {"id": 2, "name": "歌B", "ar": [{"name": "歌手B"}], "al": {"name": "Album", "picUrl": ""}, "dt": 200000},
    ]

    def fake_ne(url: str, _d: Any, _h: Any, _t: float, _m: int):
        if "v6/playlist/detail" in url:
            return 200, {}, json.dumps({
                "code": 200,
                "playlist": {
                    "name": "滚动歌单",
                    "coverImgUrl": "",
                    "trackIds": [{"id": t["id"]} for t in playlist_tracks],
                    "tracks": list(playlist_tracks),
                },
            }).encode()
        raise AssertionError(url)

    rt.import_sources._http_fetch = fake_ne  # type: ignore[assignment]
    rt.imports.matcher.match_song = lambda s, **_k: MatchDecision(state="not_found")  # type: ignore[method-assign]

    with _login(app) as admin:
        r1 = admin.post("/api/playlist-imports", json={"url": "https://music.163.com/playlist?id=88888"}).json()
        imp_id = r1["import"]["id"]
        assert rt.imports.process_next_pending() is True  # 歌B -> not_found, import status -> done!
        assert admin.get(f"/api/playlist-imports/{imp_id}").json()["import"]["status"] == "done"

        # Section 10.4: confirm with positions: [] and create_playlist: true builds playlist from in_library tracks only
        c0 = admin.post(f"/api/playlist-imports/{imp_id}/confirm", json={"positions": [], "create_playlist": True, "playlist_name": "滚动歌单"}).json()
        assert c0["queued"] == 0
        pl_id = c0["playlist_id"]
        assert pl_id is not None
        with rt.db.read() as conn:
            assert [r["track_id"] for r in conn.execute("SELECT track_id FROM user_playlist_items WHERE playlist_id = ? ORDER BY position", (pl_id,))] == ["trk_a"]

        # Section 10.3: Re-import SAME playlist AFTER status=='done' with 2 new songs added upstream (C in library, D new)
        playlist_tracks.extend([
            {"id": 3, "name": "歌C", "ar": [{"name": "歌手C"}], "al": {"name": "Album", "picUrl": ""}, "dt": 200000},
            {"id": 4, "name": "歌D", "ar": [{"name": "歌手D"}], "al": {"name": "Album", "picUrl": ""}, "dt": 200000},
        ])
        r2 = admin.post("/api/playlist-imports", json={"url": "https://music.163.com/playlist?id=88888"}).json()
        assert r2["existing"] is True
        assert r2["added"] == 2
        assert r2["import"]["id"] == imp_id
        assert r2["import"]["playlist_id"] == pl_id
        assert r2["import"]["total"] == 4
        assert r2["import"]["status"] == "matching"

        detail = admin.get(f"/api/playlist-imports/{imp_id}").json()
        assert [(it["position"], it["song"]["ref_id"], it["state"]) for it in detail["items"]] == [
            (0, "ne:1", "in_library"),
            (1, "ne:2", "not_found"),
            (2, "ne:3", "in_library"),
            (3, "ne:4", "pending"),
        ]
        # Existing playlist automatically picked up newly added in_library track C!
        with rt.db.read() as conn:
            assert [r["track_id"] for r in conn.execute("SELECT track_id FROM user_playlist_items WHERE playlist_id = ? ORDER BY position", (pl_id,))] == ["trk_a", "trk_c"]


def test_qq_playlist_pagination_uses_raw_count_not_parsed_count() -> None:
    seen_begins: list[int] = []

    def fake_qq(url: str, _d: Any, _h: Any, _t: float, _m: int):
        import urllib.parse
        data_param = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["data"][0]
        begin = json.loads(data_param)["t"]["param"]["song_begin"]
        seen_begins.append(begin)
        if begin == 0:
            # 3 raw items, middle one has blank title (unparseable) -> only 2 parsed!
            batch = [
                {"id": 1, "mid": "m1", "title": "Song 1", "singer": [{"name": "S1"}], "album": {"name": "A1"}, "interval": 200},
                {"id": 2, "mid": "m2", "title": "", "singer": [{"name": "S2"}], "album": {"name": "A2"}, "interval": 200},
                {"id": 3, "mid": "m3", "title": "Song 3", "singer": [{"name": "S3"}], "album": {"name": "A3"}, "interval": 200},
            ]
        elif begin == 3:
            batch = [
                {"id": 4, "mid": "m4", "title": "Song 4", "singer": [{"name": "S4"}], "album": {"name": "A4"}, "interval": 200},
                {"id": 5, "mid": "m5", "title": "Song 5", "singer": [{"name": "S5"}], "album": {"name": "A5"}, "interval": 200},
            ]
        else:
            raise AssertionError(f"Unexpected song_begin={begin}")
        return 200, {}, json.dumps({
            "t": {"code": 0, "data": {"dirinfo": {"title": "QQ翻页", "songnum": 5}, "songlist": batch}}
        }).encode()

    pl = ExternalSourceClient(http_fetch=fake_qq).fetch_qq_playlist("7707261125")
    assert seen_begins == [0, 3]
    assert [s["title"] for s in pl.songs] == ["Song 1", "Song 3", "Song 4", "Song 5"]


def test_backoff_skips_to_other_imports_and_returns_shortest_wait(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    rt = app.state.rt
    clock = FakeClock(50_000.0)
    rt.imports._clock = clock

    from backend.imports.itunes import ItunesSearchError

    song_ok = _catalog_song("6101", "正常曲B", "歌手B", isrc="ISRC_6101")
    fail_a = {"a": True, "c": True}

    def fake_match(song: dict[str, Any], **_kw: Any) -> MatchDecision:
        if song["title"] == "退避曲A" and fail_a["a"]:
            raise ItunesSearchError("连接超时A")
        if song["title"] == "退避曲C" and fail_a["c"]:
            raise ItunesSearchError("连接超时C")
        return MatchDecision(state="matched", match=song_ok, candidates=[song_ok])

    rt.imports.matcher.match_song = fake_match  # type: ignore[method-assign]

    with _login(app) as admin:
        imp_a = admin.post("/api/playlist-imports", json={"text": "退避曲A - 歌手A", "name": "导入A"}).json()["import"]["id"]
        imp_b = admin.post("/api/playlist-imports", json={"text": "正常曲B - 歌手B", "name": "导入B"}).json()["import"]["id"]
        imp_c = admin.post("/api/playlist-imports", json={"text": "退避曲C - 歌手C", "name": "导入C"}).json()["import"]["id"]

        # Import A item 0 enters 5s backoff
        assert rt.imports.process_next_pending() is True
        # Next call MUST NOT block on A: it skips to Import B item 0 and matches it immediately!
        assert rt.imports.process_next_pending() is True
        assert admin.get(f"/api/playlist-imports/{imp_b}").json()["items"][0]["state"] == "matched"

        # Advance 2s so A has 3s left, then C enters 5s backoff -> shortest wait must be ~3s (from A), not 5s (from C)
        clock.advance(2.0)
        assert rt.imports.process_next_pending() is True  # C enters 5s backoff
        work, wait_secs = rt.imports._next_pending_work()
        assert work is None
        assert 2.5 <= wait_secs <= 3.5

        # Cleanup reference
        assert imp_a and imp_c


def test_apple_429_cooldown_marks_all_pending_imports_paused_and_auto_recovers(tmp_path: Path) -> None:
    from backend.apple.amp_client import AmpHttpError

    app = _make_app(tmp_path)
    rt = app.state.rt
    clock = FakeClock(60_000.0)
    rt.imports._clock = clock

    def hit_429(_song: dict[str, Any], **_kw: Any) -> MatchDecision:
        raise AmpHttpError(429)

    rt.imports.matcher.match_song = hit_429  # type: ignore[method-assign]

    with _login(app) as admin:
        imp1 = admin.post("/api/playlist-imports", json={"text": "歌1 - 歌手1", "name": "歌单1"}).json()["import"]["id"]
        imp2 = admin.post("/api/playlist-imports", json={"text": "歌2 - 歌手2", "name": "歌单2"}).json()["import"]["id"]

        # Trigger Apple 429 on imp1
        assert rt.imports.process_next_pending() is True

        # BOTH imp1 and imp2 (every import with pending items) must report status="paused" + warning!
        listed = {it["id"]: it for it in admin.get("/api/playlist-imports").json()["items"]}
        assert listed[imp1]["status"] == "paused" and listed[imp1]["warning"] != ""
        assert listed[imp2]["status"] == "paused" and listed[imp2]["warning"] != ""
        assert admin.get(f"/api/playlist-imports/{imp2}").json()["import"]["status"] == "paused"

        # Once Apple 429 cooldown expires (60s), BOTH automatically report status="matching" and clear warning!
        clock.advance(61.0)
        listed_after = {it["id"]: it for it in admin.get("/api/playlist-imports").json()["items"]}
        assert listed_after[imp1]["status"] == "matching" and listed_after[imp1]["warning"] == ""
        assert listed_after[imp2]["status"] == "matching" and listed_after[imp2]["warning"] == ""


def test_decisions_cached_under_older_rules_are_not_reused(tmp_path: Path) -> None:
    import hashlib
    from backend.imports.matcher import base_album, base_title, extract_version_tags, split_artist_tokens

    app = _make_app(tmp_path)
    rt = app.state.rt

    def _v1_key(song: dict[str, Any], sfs: list[str], lang: str) -> str:
        tb = base_title(song["title"])
        arts = sorted(split_artist_tokens(song["artists"]))
        dur = str(round(int(song["duration_ms"]) / 1000))
        vtags = ",".join(sorted(extract_version_tags(song["title"], song["album"])))
        alb = base_album(song["album"])
        raw = f"v1|{','.join(sfs)}|{lang}|{tb}|{','.join(arts)}|{dur}|{vtags}|{alb}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    ghost_song = {"title": "到底要怎么样", "artists": ["Ghost (王琳凯)"], "album": "从M到W的高速公路", "duration_ms": 210000}

    now = int(time.time())
    with rt.db.write() as conn:
        conn.execute(
            "INSERT INTO playlist_match_cache (cache_key, outcome, match_json, candidates_json, reason, created_at, expires_at) "
            "VALUES (?, 'not_found', '', '[]', '仅找到同名不同歌手曲目', ?, ?)",
            (_v1_key(ghost_song, ["CN"], "zh-Hans-CN"), now, now + 86400 * 7),
        )

    itunes_calls = {"n": 0}

    def fake_itunes(url: str, _t: float) -> tuple[int, bytes]:
        itunes_calls["n"] += 1
        return 200, json.dumps({
            "results": [{"trackId": 9901, "trackName": "到底要怎么样", "artistName": "Lil Ghost小鬼", "collectionName": "从m到w的高速公路 - EP", "trackTimeMillis": 210000}]
        }).encode()

    rt.itunes = ItunesSearchClient(min_interval_secs=0.0, http_get=fake_itunes)
    rt.imports.matcher.itunes = rt.itunes
    rt.amp._get_json = lambda path, params=None: (  # type: ignore[method-assign]
        {"data": [{"id": "9901", "attributes": {"name": "到底要怎么样", "artistName": "Lil Ghost小鬼", "albumName": "从m到w的高速公路 - EP", "durationInMillis": 210000, "isrc": "CN_GHOST", "playParams": {"id": "9901"}, "url": "https://music.apple.com/cn/album/x/1?i=9901"}}]}
        if "songs" in path else {"data": []}
    )

    d_ghost = rt.imports.matcher.match_song(ghost_song, storefronts=["CN"], lang="zh-Hans-CN")
    assert itunes_calls["n"] >= 1
    assert d_ghost.state == "review"
    assert d_ghost.match is None
    assert d_ghost.reason == "歌手写法不同，请确认"


def test_imports_start_with_the_storefront_that_has_the_largest_quota(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    rt = app.state.rt

    def add(label: str, storefront: str, priority: int, daily_limit: int) -> str:
        state_dir = tmp_path / "accounts" / label
        state_dir.mkdir(parents=True)
        (state_dir / "session.json").write_text(json.dumps({"storefront": storefront}), encoding="utf-8")
        acc = rt.pool.add_account(
            label, storefront=storefront, priority=priority, daily_limit=daily_limit, state_dir=str(state_dir)
        )
        return str(acc["id"])

    assert rt.pool.import_storefronts() == ["US"]  # nobody is signed in yet
    us = add("us", "US", 50, 500)
    add("tw", "TW", 60, 500)
    add("cn", "CN", 100, 4000)

    assert rt.pool.subscription_storefronts() == ["US", "TW", "CN"]  # everything else keeps the account order
    assert rt.pool.import_storefronts() == ["CN", "US", "TW"]  # equal limits keep it too

    # Today's usage does not change the order, or the same playlist would match differently during the day.
    for _ in range(3):
        rt.pool.record_success(us)
    assert rt.pool.import_storefronts() == ["CN", "US", "TW"]

    asked: list[list[str]] = []

    def fake_match(_song: dict[str, Any], *, storefronts: list[str], **_kw: Any) -> MatchDecision:
        asked.append(list(storefronts))
        return MatchDecision(state="not_found")

    rt.imports.matcher.match_song = fake_match  # type: ignore[method-assign]
    with _login(app) as admin:
        assert admin.post("/api/playlist-imports", json={"text": "山河图 - 凤凰传奇"}).status_code == 200
        assert rt.imports.process_next_pending() is True
    assert asked == [["CN", "US", "TW"]]
