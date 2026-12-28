"""Tests for the charts & curated playlists hub: AMP client, /api/apple/discover, playlist search, in_library flags."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.apple import amp_client
from backend.apple.amp_client import AmpCatalogClient, AmpHttpError
from backend.config import AuretoneConfig

ART = {"url": "https://img.example/a/{w}x{h}bb.jpg", "width": 3000, "height": 3000}


def _song(sid: str, title: str, artist: str = "周杰伦", *, isrc: str = "", album_artist: str = "") -> dict[str, Any]:
    attrs = {
        "name": title,
        "artistName": artist,
        "albumName": "专辑",
        "isrc": isrc,
        "artwork": ART,
        "audioTraits": ["hi-res-lossless", "lossless"],
        "durationInMillis": 200000,
        "url": f"https://music.apple.com/tw/album/x/1?i={sid}&l=zh-Hant-TW",
    }
    if album_artist:
        attrs["albumArtistName"] = album_artist
    return {"id": sid, "attributes": attrs}


def _playlist(pid: str, name: str, curator: str = "Apple Music", kind: str = "editorial", **attrs: Any) -> dict[str, Any]:
    return {
        "id": pid,
        "attributes": {
            "name": name,
            "curatorName": curator,
            "playlistType": kind,
            "description": {"standard": "<b>精选</b> &amp; 热门\n歌曲"},
            "artwork": ART,
            "url": f"https://music.apple.com/tw/playlist/x/{pid}?l=zh-Hant-TW",
            **attrs,
        },
    }


ALBUM = {
    "id": "900",
    "attributes": {"name": "你", "artistName": "A-Lin", "releaseDate": "2026-12-22", "trackCount": 9, "artwork": ART,
                   "url": "https://music.apple.com/tw/album/you/900"},
}
CHART_SONGS = [
    _song("5001", "晴天", isrc="TWK970300503"),
    _song("5002", "以父之名"),
    _song("5003", "合辑曲", album_artist="群星"),
    _song("5004", "全新歌曲"),
]


class FakeApple:
    """Stands in for AmpCatalogClient._get_json; records calls and can fail selected requests."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.playlist_charts = True
        self.charts_error: Exception | None = None
        self.search_errors: dict[str, Exception] = {}
        self.search_results: dict[str, list[dict[str, Any]]] = {}

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        self.calls.append((path, params))
        if path.endswith("/charts"):
            if self.charts_error:
                raise self.charts_error
            if "playlists" in params["types"] and not self.playlist_charts:
                raise AmpHttpError(400)
            results: dict[str, Any] = {
                "songs": [{"chart": "most-played", "data": CHART_SONGS}],
                "albums": [{"chart": "most-played", "data": [ALBUM]}],
            }
            if "playlists" in params["types"]:
                results["playlists"] = [{"chart": "most-played", "data": [_playlist("pl.chart1", "A-List")]}]
            return {"results": results}
        if path.endswith("/search"):
            term = params["term"]
            if term in self.search_errors:
                raise self.search_errors[term]
            if params["types"] == "songs":
                return {"results": {"songs": {"data": CHART_SONGS}}}
            default = [_playlist(f"pl.{term}", f"{term} 歌单"), _playlist("pl.shared", "共同命中")]
            return {"results": {"playlists": {"data": self.search_results.get(term, default)}}}
        if path.endswith("/playlists/pl.chart1"):
            return {"data": [_playlist("pl.chart1", "A-List")]}
        if path.endswith("/playlists/pl.chart1/tracks"):
            return {"data": [*CHART_SONGS, {**_song("7001", "晴天 MV"), "type": "music-videos"}]}
        return {}

    def count(self, suffix: str) -> int:
        return sum(path.endswith(suffix) for path, _ in self.calls)


@pytest.fixture
def apple() -> FakeApple:
    return FakeApple()


@pytest.fixture
def amp(tmp_path: Path, apple: FakeApple) -> AmpCatalogClient:
    client = AmpCatalogClient(AuretoneConfig(data_dir=tmp_path / "d", music_dir=tmp_path / "m"))
    client._get_json = apple.get_json  # type: ignore[method-assign]
    return client


@pytest.fixture
def anon(tmp_path: Path, apple: FakeApple):
    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        admin_user="admin",
        admin_password="admin-password",
        start_worker=False,
    )
    app = create_app(cfg)
    app.state.rt.amp._get_json = apple.get_json
    now = int(time.time())
    with app.state.rt.db.write() as conn:
        for tid, title, artist, album_artist, isrc, apple_id in (
            ("t1", "本地改名", "周杰伦", "周杰伦", "twk970300503", ""),  # ISRC match, case-insensitive
            ("t2", "别的名字", "周杰伦", "周杰伦", "", "5002"),  # Apple ID match
            ("t3", "合辑曲", "周杰伦", "Various Artists", "", ""),  # title + track artist match
        ):
            conn.execute(
                "INSERT INTO tracks (id, title, title_norm, artist, album_artist, album_artist_norm, isrc, apple_song_id,"
                " file_path, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (tid, title, title, artist, album_artist, album_artist.replace(" ", "").lower(), isrc, apple_id, f"{tid}.flac", now, now),
            )
    with TestClient(app) as client:
        yield client


@pytest.fixture
def admin(anon: TestClient) -> TestClient:
    assert anon.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
    return anon


EXPECTED_OWNED = {"晴天": True, "以父之名": True, "合辑曲": True, "全新歌曲": False}


# ---- AMP client -----------------------------------------------------------


def test_charts_normalizes_all_sections_and_caches(amp: AmpCatalogClient, apple: FakeApple) -> None:
    res = amp.charts("tw", "zh-Hans-CN")
    assert res["storefront"] == "TW"
    assert [(s["rank"], s["title"]) for s in res["songs"]] == [(1, "晴天"), (2, "以父之名"), (3, "合辑曲"), (4, "全新歌曲")]
    assert res["albums"] == [
        {
            "album_id": "900", "name": "你", "artist_name": "A-Lin", "release_date": "2026-12-22", "track_count": 9,
            "audio_traits": [], "cover_url": "https://img.example/a/500x500bb.jpg",
            "url": "https://music.apple.com/tw/album/you/900", "storefront": "TW",
        }
    ]
    pl = res["playlists"][0]
    assert (pl["playlist_id"], pl["name"], pl["curator_name"], pl["storefront"]) == ("pl.chart1", "A-List", "Apple Music", "TW")
    assert pl["description"] == "精选 & 热门 歌曲"
    assert pl["cover_url"] == "https://img.example/a/500x500bb.jpg"
    assert pl["url"] == "https://music.apple.com/tw/playlist/x/pl.chart1"

    amp.charts("TW", "zh-Hans-CN")
    assert apple.count("/charts") == 1


def test_charts_falls_back_when_playlists_are_unsupported(amp: AmpCatalogClient, apple: FakeApple) -> None:
    apple.playlist_charts = False
    res = amp.charts("tw", "zh-Hans-CN")
    assert [p["types"] for _, p in apple.calls] == ["songs,albums,playlists", "songs,albums"]
    assert len(res["songs"]) == 4 and len(res["albums"]) == 1 and res["playlists"] == []


def test_charts_does_not_mask_other_http_errors(amp: AmpCatalogClient, apple: FakeApple) -> None:
    apple.charts_error = AmpHttpError(429)
    with pytest.raises(AmpHttpError):
        amp.charts("tw", "zh-Hans-CN")
    assert apple.count("/charts") == 1


def test_search_playlists_prefers_official_and_deduplicates(amp: AmpCatalogClient, apple: FakeApple) -> None:
    apple.search_results["q"] = [
        _playlist("pl.u-user", "用户歌单", "Apple Music 粉丝"),
        _playlist("pl.label", "厂牌歌单", "Filtr", "external"),
        _playlist("pl.disney", "迪士尼", "Disney"),
        _playlist("pl.am1", "官方一", "Apple Music 国语流行"),
        _playlist("pl.am1", "官方一", "Apple Music 国语流行"),
        _playlist("pl.am2", "官方二"),
        {"id": "pl.noname", "attributes": {}},
    ]
    items = amp.search_playlists("q", "tw", "zh-Hans-CN")
    assert [p["playlist_id"] for p in items] == ["pl.am1", "pl.am2", "pl.disney", "pl.label", "pl.u-user"]
    assert [p["is_apple_music"] for p in items] == [True, True, False, False, False]


def test_expired_cache_is_served_when_apple_fails(
    amp: AmpCatalogClient, apple: FakeApple, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = amp.charts("tw", "zh-Hans-CN")
    monkeypatch.setattr(amp_client, "DISCOVER_TTL_SECS", -1.0)
    apple.charts_error = AmpHttpError(429)
    assert amp.charts("tw", "zh-Hans-CN") == first
    assert apple.count("/charts") == 2


def test_discover_gives_up_on_slow_requests(amp: AmpCatalogClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(amp_client, "DISCOVER_DEADLINE_SECS", 0.05)
    monkeypatch.setattr(amp, "search_playlists", lambda *a: time.sleep(0.4) or [])
    started = time.monotonic()
    res = amp.discover_catalog("mandopop", "TW", "zh-Hans-CN")
    assert time.monotonic() - started < 0.35
    assert res["playlists"] == [] and res["warning"]


# ---- /api/apple/discover --------------------------------------------------


def test_discover_requires_admin_session(anon: TestClient) -> None:
    assert anon.get("/api/apple/discover").status_code == 401

    creds = {"username": "guest1", "password": "guest1-password"}
    anon.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})
    assert anon.post("/api/users", json={**creds, "role": "member"}).status_code == 200
    raw_token = anon.post("/api/api-tokens", json={"label": "ro", "scope": "read_only"}).json()["raw_token"]
    anon.cookies.clear()
    assert anon.post("/api/auth/login", json=creds).status_code == 200
    assert anon.get("/api/apple/discover").status_code == 403

    anon.cookies.clear()
    assert anon.get("/api/apple/discover", headers={"Authorization": f"Bearer {raw_token}"}).status_code == 403


def test_discover_featured_marks_library_songs(admin: TestClient, apple: FakeApple) -> None:
    body = admin.get("/api/apple/discover", params={"storefront": "tw"}).json()
    assert body["ok"] and body["category"] == "featured" and body["storefront"] == "TW" and body["warning"] == ""
    assert [c["label"] for c in body["categories"]] == ["热门榜单", "华语金曲", "粤语港乐", "欧美流行", "日韩精选", "场景与原声"]
    assert {s["title"]: s["in_library"] for s in body["songs"]} == EXPECTED_OWNED
    assert len(body["albums"]) == 1 and body["playlists"][0]["playlist_id"] == "pl.chart1"

    # The library flag is recomputed even though the Apple response is cached.
    with admin.app.state.rt.db.write() as conn:  # type: ignore[attr-defined]
        conn.execute("DELETE FROM tracks")
    again = admin.get("/api/apple/discover", params={"storefront": "tw"}).json()
    assert not any(s["in_library"] for s in again["songs"])
    assert apple.count("/charts") == 1


@pytest.mark.parametrize("category", ["mandopop", "cantopop", "western", "jpop_kpop", "mood"])
@pytest.mark.parametrize("storefront", ["us", "tw", "hk", "cn", "jp"])
def test_discover_categories_merge_playlists(admin: TestClient, apple: FakeApple, category: str, storefront: str) -> None:
    body = admin.get("/api/apple/discover", params={"category": category, "storefront": storefront}).json()
    ids = [p["playlist_id"] for p in body["playlists"]]
    terms = amp_client.DISCOVER_CATEGORIES[category]["terms"]
    assert ids[0] == "pl.shared"  # returned by every search term
    assert len(ids) == len(set(ids)) == len(terms) + 1
    assert body["songs"] == [] and body["warning"] == ""
    assert {path for path, _ in apple.calls} == {f"/v1/catalog/{storefront}/search"}


def test_discover_defaults_and_language(admin: TestClient, apple: FakeApple) -> None:
    body = admin.get("/api/apple/discover").json()
    assert body["storefront"] == "US" and body["lang"] == "zh-Hans-CN"
    admin.get("/api/apple/discover", params={"storefront": "jp", "lang": "ja"})
    assert apple.calls[-1][1]["l"] == "ja"


@pytest.mark.parametrize("params", [{"category": "nope"}, {"storefront": "zz"}, {"storefront": "usa"}])
def test_discover_rejects_bad_parameters(admin: TestClient, apple: FakeApple, params: dict[str, str]) -> None:
    assert admin.get("/api/apple/discover", params=params).status_code == 400
    assert apple.calls == []


def test_discover_featured_fills_playlists_when_charts_lack_them(admin: TestClient, apple: FakeApple) -> None:
    apple.playlist_charts = False
    body = admin.get("/api/apple/discover", params={"storefront": "tw"}).json()
    assert len(body["songs"]) == 4 and body["warning"] == ""
    assert {p["playlist_id"] for p in body["playlists"]} == {"pl.Top 100", "pl.今日热门", "pl.shared"}


def test_discover_degrades_on_partial_failure(admin: TestClient, apple: FakeApple) -> None:
    apple.search_errors["国语流行"] = AmpHttpError(429)
    r = admin.get("/api/apple/discover", params={"category": "mandopop", "storefront": "tw"})
    assert r.status_code == 200
    assert {p["playlist_id"] for p in r.json()["playlists"]} == {"pl.Mandopop", "pl.华语金曲", "pl.shared"}
    assert "过于频繁" in r.json()["warning"]

    # Failures are not cached: the next visit recovers and only retries the failed term.
    apple.search_errors.clear()
    before = len(apple.calls)
    body = admin.get("/api/apple/discover", params={"category": "mandopop", "storefront": "tw"}).json()
    assert body["warning"] == "" and len(body["playlists"]) == 4
    assert len(apple.calls) == before + 1


def test_discover_survives_total_outage(admin: TestClient, apple: FakeApple) -> None:
    apple.charts_error = OSError("network down")
    apple.search_errors = {t: OSError("network down") for t in amp_client.DISCOVER_FEATURED_FALLBACK_TERMS}
    r = admin.get("/api/apple/discover")
    assert r.status_code == 200
    body = r.json()
    assert body["songs"] == body["albums"] == body["playlists"] == []
    assert "暂时不可达" in body["warning"]


# ---- Search & link parsing --------------------------------------------------


@pytest.mark.parametrize("param", ["kind", "type"])
def test_search_playlists_endpoint(admin: TestClient, param: str) -> None:
    body = admin.get("/api/apple/search", params={"q": "华语", param: "playlists", "storefront": "TW"}).json()
    assert {p["name"] for p in body["items"]} == {"华语 歌单", "共同命中"}


def test_search_defaults_to_songs_with_library_flags(admin: TestClient) -> None:
    items = admin.get("/api/apple/search", params={"q": "x", "storefront": "TW"}).json()["items"]
    assert {s["title"]: s["in_library"] for s in items} == EXPECTED_OWNED


def test_search_reports_apple_errors_cleanly(admin: TestClient, apple: FakeApple) -> None:
    apple.search_errors["x"] = AmpHttpError(429)
    r = admin.get("/api/apple/search", params={"q": "x", "kind": "playlists"})
    assert r.status_code == 502
    assert "过于频繁" in r.json()["error"]["message"]


def test_parse_playlist_url_marks_library_songs_and_skips_videos(admin: TestClient) -> None:
    r = admin.post("/api/apple/parse-url", json={"url": "https://music.apple.com/tw/playlist/x/pl.chart1"})
    assert r.status_code == 200, r.text
    assert {s["title"]: s["in_library"] for s in r.json()["items"]} == EXPECTED_OWNED


def test_library_flags_agree_with_enqueue_skips(admin: TestClient) -> None:
    items = admin.get("/api/apple/discover", params={"storefront": "tw"}).json()["songs"]
    fresh = [s for s in items if not s["in_library"]]
    res = admin.post("/api/jobs/download", json={"items": fresh}).json()
    assert (res["queued"], res["skipped"]) == (len(fresh), 0)
