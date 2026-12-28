"""Tests for M3: Apple Music URL parser, artist subscriptions, and multi-user favorites/history."""

from __future__ import annotations

import json
import subprocess
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.apple.amp_client import parse_apple_music_url
from backend.config import AuretoneConfig
from backend.pipeline.audio import write_tags_and_cover


class FakeCatalogAmp:
    def __init__(self) -> None:
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def _handler(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _json(self, code: int, obj: dict) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):  # noqa: N802
                p = urllib.parse.urlsplit(self.path).path
                if p == "/v1/catalog/us/artists/300117743":
                    return self._json(200, {"data": [{"id": "300117743", "attributes": {"name": "周杰伦", "genreNames": ["Mandopop"]}}]})
                if p == "/v1/catalog/us/artists/300117743/albums":
                    return self._json(
                        200,
                        {
                            "data": [
                                {"id": "1001", "attributes": {"name": "叶惠美", "artistName": "周杰伦", "releaseDate": "2003-07-31", "isSingle": False, "isCompilation": False}},
                                {"id": "1002", "attributes": {"name": "2004无与伦比演唱会 (Live)", "artistName": "周杰伦", "releaseDate": "2004-11-01", "isSingle": False, "isCompilation": False}},
                                {"id": "1003", "attributes": {"name": "不能说的秘密电影原声带", "artistName": "周杰伦", "releaseDate": "2007-08-13", "isSingle": False, "isCompilation": False}},
                            ]
                        },
                    )
                if p == "/v1/catalog/us/albums/1001/tracks":
                    return self._json(
                        200,
                        {
                            "data": [
                                {"id": "5001", "attributes": {"name": "晴天", "artistName": "周杰伦", "albumName": "叶惠美", "isrc": "TWK970300503", "trackNumber": 3, "durationInMillis": 269000, "url": "https://music.apple.com/us/album/yhm/1001?i=5001"}},
                                {"id": "5002", "attributes": {"name": "以父之名", "artistName": "周杰伦", "albumName": "叶惠美", "isrc": "TWK970300501", "trackNumber": 1, "durationInMillis": 342000, "url": "https://music.apple.com/us/album/yhm/1001?i=5002"}},
                                {"id": "5003", "attributes": {"name": "轨迹 (Kala)", "artistName": "周杰伦", "albumName": "叶惠美", "isrc": "TWK970300599", "trackNumber": 9, "durationInMillis": 300000, "url": "https://music.apple.com/us/album/yhm/1001?i=5003"}},
                                {"id": "5004", "attributes": {"name": "Opening", "artistName": "เทิดศักดิ์ จันทร์ปาน", "albumName": "叶惠美", "isrc": "TH9999999", "trackNumber": 10, "durationInMillis": 120000, "url": "https://music.apple.com/us/album/yhm/1001?i=5004"}},
                            ]
                        },
                    )
                if p == "/v1/catalog/tw/albums/1001":
                    return self._json(
                        200,
                        {
                            "data": [
                                {
                                    "id": "1001",
                                    "attributes": {"name": "叶惠美", "artistName": "周杰伦", "releaseDate": "2003-07-31"},
                                    "relationships": {
                                        "tracks": {
                                            "data": [
                                                {"id": "5001", "attributes": {"name": "晴天", "artistName": "周杰伦", "albumName": "叶惠美", "isrc": "TWK970300503", "trackNumber": 3, "durationInMillis": 269000, "url": "https://music.apple.com/tw/album/yhm/1001?i=5001"}},
                                                {"id": "5002", "attributes": {"name": "以父之名", "artistName": "周杰伦", "albumName": "叶惠美", "isrc": "TWK970300501", "trackNumber": 1, "durationInMillis": 342000, "url": "https://music.apple.com/tw/album/yhm/1001?i=5002"}},
                                            ]
                                        }
                                    },
                                }
                            ]
                        },
                    )
                if p == "/v1/catalog/us/playlists/pl.u-abc123":
                    return self._json(200, {"data": [{"id": "pl.u-abc123", "attributes": {"name": "华语精选", "curatorName": "Apple Music"}}]})
                if p == "/v1/catalog/us/playlists/pl.u-abc123/tracks":
                    return self._json(
                        200,
                        {
                            "data": [
                                {"id": "5001", "attributes": {"name": "晴天", "artistName": "周杰伦", "albumName": "叶惠美", "isrc": "TWK970300503", "trackNumber": 3, "durationInMillis": 269000, "url": "https://music.apple.com/us/album/yhm/1001?i=5001"}},
                            ]
                        },
                    )
                if p == "/v1/catalog/us/artists/500/albums":
                    return self._json(500, {"error": "boom"})
                self._json(404, {"error": "not found"})

        return Handler

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


def test_parse_apple_music_url_variants() -> None:
    assert parse_apple_music_url("https://music.apple.com/us/album/qi-li-xiang/1721450027?i=1721450037") == {
        "storefront": "US", "kind": "song", "id": "1721450037", "album_id": "1721450027"
    }
    assert parse_apple_music_url("https://music.apple.com/tw/album/1721450027") == {
        "storefront": "TW", "kind": "album", "id": "1721450027", "album_id": "1721450027"
    }
    assert parse_apple_music_url("https://music.apple.com/us/playlist/essentials/pl.u-abc123") == {
        "storefront": "US", "kind": "playlist", "id": "pl.u-abc123", "album_id": ""
    }
    assert parse_apple_music_url("https://music.apple.com/cn/artist/jay-chou/300117743") == {
        "storefront": "CN", "kind": "artist", "id": "300117743", "album_id": ""
    }
    with pytest.raises(ValueError):
        parse_apple_music_url("https://evil.example/us/album/123")


def test_subscriptions_url_parse_and_multi_user_favorites(tmp_path: Path) -> None:
    amp = FakeCatalogAmp()
    try:
        music_dir = tmp_path / "music"
        existing_song = music_dir / "Z" / "周杰伦" / "叶惠美" / "周杰伦 - 晴天.flac"
        existing_song.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", "0.2",
                "-c:a", "flac", str(existing_song),
            ],
            check=True,
        )
        write_tags_and_cover(
            existing_song,
            meta={"title": "晴天", "artists": ["周杰伦"], "album": "叶惠美", "album_artist": "周杰伦", "isrc": "TWK970300503"},
        )

        cfg = AuretoneConfig(
            data_dir=tmp_path / "data",
            music_dir=music_dir,
            admin_user="admin",
            admin_password="admin-password",
            amp_api_base=amp.base,
            amp_token_override="fake-jwt",
            start_worker=False,
        )
        app = create_app(cfg)
        with TestClient(app) as admin_cli, TestClient(app) as member_cli:
            assert admin_cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
            assert admin_cli.post("/api/library/scan").json()["scan"]["added_or_updated"] == 1
            track_id = admin_cli.get("/api/library/tracks").json()["items"][0]["id"]

            # 1) Subscribe Jay Chou: Live album, OST album, Kala track, and non-artist track must ALL be filtered;
            #    晴天 is already in /music -> marked imported; only 以父之名 is pending!
            sub = admin_cli.post(
                "/api/subscriptions",
                json={"artist_id": "300117743", "name": "周杰伦", "preferred_storefront": "US"},
            )
            assert sub.status_code == 200, sub.text
            sd = sub.json()["subscription"]
            assert sd["total"] == 2
            assert sd["imported"] == 1
            assert sd["pending"] == 1

            # Enqueue pending -> pushes only 以父之名 into persistent SQLite jobs queue
            enq = admin_cli.post("/api/subscriptions/300117743/enqueue").json()
            assert enq["queued"] == 1
            jobs = admin_cli.get("/api/jobs").json()["items"]
            assert len(jobs) == 1
            assert jobs[0]["payload"]["title"] == "以父之名"

            # 2) Parse album & playlist URLs with in_library flags
            alb_res = admin_cli.post("/api/apple/parse-url", json={"url": "https://music.apple.com/tw/album/yhm/1001"}).json()
            assert alb_res["kind"] == "album"
            assert alb_res["storefront"] == "TW"
            in_lib_map = {it["title"]: it["in_library"] for it in alb_res["items"]}
            assert in_lib_map == {"晴天": True, "以父之名": False}

            pl_res = admin_cli.post("/api/apple/parse-url", json={"url": "https://music.apple.com/us/playlist/best/pl.u-abc123"}).json()
            assert pl_res["kind"] == "playlist"
            assert pl_res["title"] == "华语精选"
            assert len(pl_res["items"]) == 1

            # 3) Multi-user favorites & play history isolation
            assert admin_cli.post("/api/users", json={"username": "guest1", "password": "guest1-password", "role": "member"}).status_code == 200
            assert member_cli.post("/api/auth/login", json={"username": "guest1", "password": "guest1-password"}).status_code == 200

            assert admin_cli.post(f"/api/me/favorites/{track_id}").status_code == 200
            assert admin_cli.post(f"/api/me/history/{track_id}").status_code == 200
            assert admin_cli.get("/api/me/favorites").json()["ids"] == [track_id]
            assert len(admin_cli.get("/api/me/history").json()["items"]) == 1

            # Member's favorites & history are completely isolated from admin's
            assert member_cli.get("/api/me/favorites").json()["ids"] == []
            assert member_cli.get("/api/me/history").json()["items"] == []
    finally:
        amp.close()


@pytest.fixture
def subs_env(tmp_path: Path):
    amp = FakeCatalogAmp()
    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        admin_user="admin",
        admin_password="admin-password",
        amp_api_base=amp.base,
        amp_token_override="fake-jwt",
        start_worker=False,
    )
    try:
        with TestClient(create_app(cfg)) as client:
            client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})
            yield client
    finally:
        amp.close()


def _add_song(client: TestClient, title: str, isrc: str) -> Path:
    path = client.app.state.rt.cfg.music_dir / f"{title}.flac"
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", "0.2", str(path)],
        check=True,
    )
    write_tags_and_cover(
        path, meta={"title": title, "artists": ["周杰伦"], "album": "叶惠美", "album_artist": "周杰伦", "isrc": isrc}
    )
    client.post("/api/library/scan")
    return path


def test_reconcile_reverts_imported_items_when_files_disappear(subs_env: TestClient) -> None:
    client = subs_env
    songs = [_add_song(client, "晴天", "TWK970300503"), _add_song(client, "以父之名", "TWK970300501")]
    sub = client.post(
        "/api/subscriptions", json={"artist_id": "300117743", "name": "周杰伦", "preferred_storefront": "US"}
    ).json()["subscription"]
    assert (sub["imported"], sub["pending"]) == (2, 0)
    # An imported item that today's filters would reject must not come back as a gap once its file is gone.
    with client.app.state.rt.db.write() as conn:
        conn.execute(
            "INSERT INTO subscription_items (ref_id, artist_id, title, artist, state, created_at, updated_at) "
            "VALUES ('am:US:9', '300117743', '晴天 (Live)', '周杰伦', 'imported', 0, 0)"
        )

    songs[0].unlink()
    assert client.post("/api/library/scan").json()["scan"]["removed"] == 1
    [now] = client.get("/api/subscriptions").json()["items"]
    # 2 originally filtered tracks from 叶惠美 (Kala + other_artist) + reverted '晴天 (Live)' = 3 skipped
    assert (now["imported"], now["pending"], now["skipped"]) == (1, 1, 3)
    assert now["filtered_counts"]["live"] == 1
    assert now["filtered_counts"]["instrumental"] == 1
    assert now["filtered_counts"]["other_artist"] == 1

    assert client.post("/api/subscriptions/enqueue-all").json()["queued"] == 1
    assert [j["payload"]["title"] for j in client.get("/api/jobs").json()["items"]] == ["晴天"]
    [now] = client.get("/api/subscriptions").json()["items"]
    assert (now["imported"], now["queued"], now["pending"]) == (1, 1, 0)


def test_library_matcher_agrees_with_find_existing_track(subs_env: TestClient) -> None:
    _add_song(subs_env, "晴天", "TWK970300503")
    queue = subs_env.app.state.rt.queue
    with queue.db.write() as conn:
        conn.execute("UPDATE tracks SET apple_song_id = '5001'")
    matches = queue.library_matcher()
    items = [
        {"isrc": "twk970300503"},
        {"isrc": "NOPE", "apple_song_id": "5001"},
        {"title": "晴天", "artist": "周杰伦", "album": "别的专辑"},
        {"title": "晴天", "artist": "林俊杰"},
        {"title": "晴天"},
        {"isrc": "", "apple_song_id": "", "title": ""},
    ]
    assert [matches(i) for i in items] == [queue.find_existing_track(i) is not None for i in items]
    assert [matches(i) for i in items] == [True, True, True, False, False, False]


def test_auto_sync_settings_roundtrip(subs_env: TestClient) -> None:
    keys = ("auto_sync_subscriptions", "auto_sync_interval_hours", "auto_enqueue_synced")

    def current() -> tuple:
        got = subs_env.get("/api/settings").json()["settings"]
        return tuple(got[k] for k in keys)

    assert current() == (False, 24, False)
    subs_env.patch("/api/settings", json=dict(zip(keys, (True, 48, True))))
    assert current() == (True, 48, True)
    for raw, stored in ((1, 6), (999, 168)):
        subs_env.patch("/api/settings", json={"auto_sync_interval_hours": raw})
        assert current() == (True, stored, True)


def test_auto_sync_runs_when_due_and_isolates_failures(subs_env: TestClient) -> None:
    client, rt = subs_env, subs_env.app.state.rt
    # The first artist makes the catalog fail (HTTP 500); the disabled one must not be touched.
    for aid, name in (("500", "失败歌手"), ("300117743", "周杰伦"), ("405", "停用歌手")):
        client.post("/api/subscriptions", json={"artist_id": aid, "name": name, "preferred_storefront": "US", "sync_now": False})
    client.patch("/api/subscriptions/405", json={"enabled": False})
    with rt.db.write() as conn:
        conn.execute("UPDATE subscriptions SET created_at = 0 WHERE artist_id = '500'")

    def tick() -> bool:
        started = rt.queue.maybe_start_auto_sync(rt.queue.current_settings())
        if started:
            rt.queue._auto_sync_thread.join(timeout=20)
            assert not rt.queue._auto_sync_thread.is_alive()
        return started

    assert tick() is False  # off by default
    client.patch("/api/settings", json={"auto_sync_subscriptions": True, "auto_sync_interval_hours": 6})
    assert tick() is True
    subs = {s["artist_id"]: s for s in client.get("/api/subscriptions").json()["items"]}
    assert subs["500"]["last_error"] and subs["500"]["last_sync_at"] == 0
    assert (subs["300117743"]["pending"], subs["300117743"]["last_error"]) == (2, "")
    assert (subs["405"]["last_sync_at"], subs["405"]["last_error"]) == (0, "")
    assert client.get("/api/jobs").json()["items"] == []  # discovering gaps does not download by itself

    assert tick() is False  # not due again yet
    client.patch("/api/settings", json={"auto_enqueue_synced": True})
    rt.db.set_setting("last_auto_sync_at", int(time.time()) - 6 * 3600)
    assert tick() is True
    assert len(client.get("/api/jobs").json()["items"]) == 2


def test_worker_loop_triggers_auto_sync(subs_env: TestClient) -> None:
    queue = subs_env.app.state.rt.queue
    ran = threading.Event()
    queue.auto_sync = lambda _stop: ran.set()
    subs_env.patch("/api/settings", json={"auto_sync_subscriptions": True})
    queue.start()
    try:
        assert ran.wait(5)
    finally:
        queue.stop()
