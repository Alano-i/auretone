"""Browsing the Apple Music catalog from an OpenSubsonic client: artists, albums, artwork and official playlists."""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest

from backend.apple.amp_client import AmpHttpError
from backend.subsonic import featured
from backend.subsonic import library as subsonic_library
from backend.subsonic.featured import CURATED_SIZE, OfficialPlaylists, mix_playlists
from tests.test_opensubsonic_and_ondemand import ADMIN, ARTWORK, MEMBER, Env, _song, audio_sources, env  # noqa: F401

ARTIST_LINK = "https://music.apple.com/us/artist/x/{}"


def _artist(aid: str, name: str, albums: int = 0) -> dict[str, Any]:
    return {
        "id": aid,
        "type": "artists",
        "attributes": {"name": name, "genreNames": ["Mandopop"], "artwork": {"url": ARTWORK.format(f"artist{aid}")}},
        "relationships": {"albums": {"data": [{"id": str(i), "type": "albums"} for i in range(albums)]}},
    }


def _album(aid: str, name: str, artist: str, artist_apple_id: str, tracks: int, date: str = "2005-12-30") -> dict[str, Any]:
    return {
        "id": aid,
        "type": "albums",
        "attributes": {
            "name": name, "artistName": artist, "artistUrl": ARTIST_LINK.format(artist_apple_id), "releaseDate": date,
            "trackCount": tracks, "genreNames": ["Mandopop"], "artwork": {"url": ARTWORK.format(f"album{aid}")},
            "url": f"https://music.apple.com/us/album/x/{aid}", "editorialNotes": {"standard": "<b>经典</b>"},
        },
    }


def _track(sid: str, title: str, artist: str, album: str, album_apple_id: str, artist_apple_id: str, **kwargs: Any) -> dict[str, Any]:
    song = _song(sid, title, artist, album=album, **kwargs)
    song["attributes"] |= {
        "url": f"https://music.apple.com/us/album/x/{album_apple_id}?i={sid}",
        "artistUrl": ARTIST_LINK.format(artist_apple_id),
    }
    return song


ARTISTS = {"501": _artist("501", "王力宏", 3), "502": _artist("502", "周杰伦", 2), "503": _artist("503", "周杰倫 ")}
ALBUMS = {
    "601": _album("601", "盖世英雄", "王力宏", "501", 2),
    "602": _album("602", "心跳", "王力宏", "501", 1, "2008-07-11"),
    "701": _album("701", "叶惠美", "周杰伦", "502", 2, "2003-07-31"),  # the library has both songs
    "702": _album("702", "七里香", "周杰伦", "502", 10, "2004-08-03"),  # the library has one of ten
    "703": _album("703", "范特西", "周杰伦", "502", 10, "2001-09-14"),
}
DISCOGRAPHY = {"501": ["601", "602", "602"], "502": ["701", "702", "703"]}
TRACKS = {
    "601": [
        _track("9101", "Kiss Goodbye", "王力宏", "盖世英雄", "601", "501", isrc="TW0000000001"),
        _track("9102", "大城小爱", "王力宏", "盖世英雄", "601", "501", isrc="TW0000000002"),
    ],
    "702": [
        _track("9103", "七里香", "周杰伦", "七里香", "702", "502"),  # local by title and artist
        _track("9104", "借口", "周杰伦", "七里香", "702", "502"),
    ],
}


def _playlist(pid: str, name: str, curator: str = "Apple Music") -> dict[str, Any]:
    return {
        "id": pid,
        "attributes": {
            "name": name, "curatorName": curator, "artwork": {"url": ARTWORK.format(pid)},
            "url": f"https://music.apple.com/us/playlist/x/{pid}",
        },
    }


class Catalog:
    """Answers amp-api requests; ``hits`` maps a search term to its results."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.error: Exception | None = None
        self.block: threading.Event | None = None
        self.block_on = ""
        self.hits: dict[str, dict[str, list[dict[str, Any]]]] = {}
        self.chart_playlists = [_playlist(f"pl.hot{i}", f"热榜{i}") for i in range(12)]

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        self.calls.append((path, params))
        if self.block and self.block_on in path:
            self.block.wait(10)
        if self.error:
            raise self.error
        _, _, _, sf, kind, *rest = path.split("/")
        if kind == "charts":
            count = int(params["limit"])
            songs = [_song(f"{sf_base(sf)}{i:03}", f"{sf} 第{i}名", "歌手") for i in range(1, count + 1)]
            return {"results": {"songs": [{"data": songs}], "playlists": [{"data": self.chart_playlists}]}}
        if kind == "search":
            if params["types"] == "playlists":
                term = params["term"]
                found = [_playlist(f"pl.{term}{i}".replace(" ", ""), f"{term} 精选{chr(65 + i)}") for i in range(8)]
                return {"results": {"playlists": {"data": [*found, _playlist("pl.u-x", "用户歌单", "某人")]}}}
            hits = self.hits.get(params["term"], {})
            return {"results": {k: {"data": v} for k, v in hits.items() if k in params["types"].split(",")}}
        if kind == "artists":
            if rest[1:] == ["albums"]:
                return {"data": [ALBUMS[a] for a in DISCOGRAPHY.get(rest[0], [])]}
            artist = ARTISTS.get(rest[0])
            return {"data": [{**artist, "attributes": {**artist["attributes"], "artistBio": "简介<br>第一行"}}]} if artist else {}
        if kind == "albums":
            album = ALBUMS.get(rest[0])
            return {"data": [{**album, "relationships": {"tracks": {"data": TRACKS[rest[0]]}}}]} if album else {}
        if kind == "playlists":
            if rest[1:]:
                return {"data": [_song(f"8{i:03}", f"歌{i}", "歌手") for i in range(3)]}
            return {"data": [_playlist(rest[0], "歌单")]} if rest[0] != "pl.none" else {}
        if kind == "songs":
            songs = {s["id"]: s for tracks in TRACKS.values() for s in tracks}
            return {"data": [songs[rest[0]]]} if rest and rest[0] in songs else {}
        raise AssertionError(path)

    def count(self, part: str) -> int:
        return sum(part in path for path, _ in self.calls)


def sf_base(sf: str) -> str:
    return "7" + str(["us", "tw", "hk", "jp", "cn"].index(sf))


@pytest.fixture
def catalog(env: Env) -> Catalog:  # noqa: F811
    fake = Catalog()
    env.rt.amp._get_json = fake.get_json
    fake.hits["王力宏"] = {
        "artists": [ARTISTS["501"]],
        "albums": [ALBUMS["601"], ALBUMS["602"], ALBUMS["602"]],
        "songs": TRACKS["601"],
    }
    fake.hits["周杰伦"] = {
        "artists": [ARTISTS["502"]],
        "albums": [ALBUMS["701"], ALBUMS["702"], ALBUMS["703"]],
        "songs": TRACKS["702"],
    }
    return fake


def ids(items: list[dict[str, Any]]) -> list[str]:
    return [i["id"] for i in items]


# ---- Search -----------------------------------------------------------------


def test_search_finds_online_artists_albums_and_songs(env: Env, catalog: Catalog) -> None:  # noqa: F811
    result = env.call("search3", "family", query="王力宏")["searchResult3"]
    assert ids(result["artist"]) == ["am-artist-us-501"]
    assert ids(result["album"]) == ["am-album-us-601", "am-album-us-602"]
    assert ids(result["song"]) == ["am-song-9101", "am-song-9102"]
    assert catalog.count("/search") == len(catalog.calls) == 1  # one request for all three
    assert result["artist"][0] == {
        "id": "am-artist-us-501", "name": "王力宏", "coverArt": "am-artist-art-us-501", "albumCount": 3,
    }
    assert {
        "name": "盖世英雄", "artist": "王力宏", "artistId": "am-artist-us-501", "coverArt": "am-album-art-us-601",
        "songCount": 2, "year": 2005, "genre": "Mandopop", "created": "2005-12-30T00:00:00Z",
    }.items() <= result["album"][0].items()
    # A song leads on to its album and artist.
    assert (result["song"][0]["albumId"], result["song"][0]["artistId"]) == ("am-album-us-601", "am-artist-us-501")

    folders = env.call("search2", query="王力宏")["searchResult2"]
    assert ids(folders["artist"]) == ["am-artist-us-501"]
    assert [(a["id"], a["isDir"], a["title"], a["parent"]) for a in folders["album"]][0] == (
        "am-album-us-601", True, "盖世英雄", "am-artist-us-501",
    )


def test_search_does_not_repeat_what_the_library_has(env: Env, catalog: Catalog) -> None:  # noqa: F811
    result = env.call("search3", query="周杰伦")["searchResult3"]
    # The local artist comes first; the online one leads to the albums that are not in the library.
    local_artist = result["artist"][0]["id"]
    assert local_artist.startswith("ar-")
    assert [(a["id"], a["name"]) for a in result["artist"]] == [(local_artist, "周杰伦"), ("am-artist-us-502", "周杰伦 (Apple Music)")]
    # 叶惠美 is complete in the library; of 七里香 it has one song of ten.
    assert [(a["name"], a["id"][:3], a["songCount"]) for a in result["album"]] == [
        ("七里香", "al-", 1), ("叶惠美", "al-", 2), ("七里香", "am-", 10), ("范特西", "am-", 10),
    ]

    # Found under another spelling: the catalog hits lead to the local artist, album and song, each listed once.
    # 周杰倫 is another entry of the same artist.
    catalog.hits["Jay Chou"] = catalog.hits["周杰伦"] | {"artists": [ARTISTS["502"], ARTISTS["503"]]}
    alias = _track("9105", "七里香", "周杰倫", "七里香", "702", "503")
    alias["attributes"]["isrc"] = "TWK970300503"  # 晴天 in the library
    catalog.hits["Jay Chou"]["songs"] = [alias]
    result = env.call("search3", query="Jay Chou")["searchResult3"]
    assert ids(result["artist"]) == [local_artist, "am-artist-us-502"]
    assert [(a["name"], a["id"][:3]) for a in result["album"]] == [("叶惠美", "al-"), ("七里香", "am-"), ("范特西", "am-")]
    assert ids(result["song"]) == [env.track_id("晴天")]


def test_playing_one_song_does_not_hide_the_catalog(env: Env, catalog: Catalog) -> None:  # noqa: F811
    env.raw("stream", id="am-song-9101")
    result = env.call("search3", query="王力宏")["searchResult3"]
    assert [a["name"] for a in result["artist"]] == ["王力宏", "王力宏 (Apple Music)"]
    assert [(a["name"], a["id"][:3]) for a in result["album"]] == [("盖世英雄", "al-"), ("盖世英雄", "am-"), ("心跳", "am-")]
    assert ids(result["song"]) == [env.track_id("Kiss Goodbye"), "am-song-9102"]
    folders = env.call("search2", query="王力宏")["searchResult2"]
    assert (ids(folders["artist"]), ids(folders["album"])) == (ids(result["artist"]), ids(result["album"]))

    # Through the online entries the whole discography and the whole album remain within reach.
    artist = env.call("getArtist", id=result["artist"][1]["id"])["artist"]
    assert artist["name"] == "王力宏" and ids(artist["album"]) == ["am-album-us-602", "am-album-us-601"]
    assert ids(env.call("getAlbum", id="am-album-us-601")["album"]["song"]) == [env.track_id("Kiss Goodbye"), "am-song-9102"]

    # Browsing the library itself stays local.
    calls = len(catalog.calls)
    names = [a["name"] for index in env.call("getArtists")["artists"]["index"] for a in index["artist"]]
    assert "王力宏" in names and not any("Apple Music" in n for n in names) and len(catalog.calls) == calls

    # With its last song the album is complete and the online copy disappears.
    env.raw("stream", id="am-song-9102")
    albums = env.call("search3", query="王力宏")["searchResult3"]["album"]
    assert [(a["name"], a["id"][:3]) for a in albums] == [("盖世英雄", "al-"), ("心跳", "am-")]


def test_search_paging_and_full_sync(env: Env, catalog: Catalog) -> None:  # noqa: F811
    for query in ("", '""', "  "):
        assert len(env.call("search3", query=query, artistCount=500, albumCount=500, songCount=500)["searchResult3"]["song"]) == 4
    later = env.call("search3", query="王力宏", artistOffset=20, albumOffset=20, songOffset=20)["searchResult3"]
    none = env.call("search3", query="王力宏", artistCount=0, albumCount=0, songCount=0)["searchResult3"]
    assert later == none == {"artist": [], "album": [], "song": []}
    assert catalog.calls == []

    # Each kind has its own offset and limit.
    page = env.call("search3", query="王力宏", artistOffset=1, albumCount=1, songCount=0)["searchResult3"]
    assert (ids(page["artist"]), ids(page["album"]), page["song"]) == ([], ["am-album-us-601"], [])
    assert catalog.calls[-1][1]["types"] == "albums"


# ---- Drilling down ----------------------------------------------------------


def test_browse_from_search_to_playback(env: Env, catalog: Catalog) -> None:  # noqa: F811
    found = env.call("search3", query="王力宏")["searchResult3"]["artist"][0]
    artist = env.call("getArtist", id=found["id"])["artist"]
    assert (artist["name"], artist["albumCount"]) == ("王力宏", 2)
    assert ids(artist["album"]) == ["am-album-us-602", "am-album-us-601"]  # newest first, repeated edition dropped
    info = env.call("getArtistInfo2", id=found["id"])["artistInfo2"]
    assert info["biography"] == "简介第一行" and info["similarArtist"] == []
    assert info["largeImageUrl"] == "https://is1-ssl.mzstatic.com/image/thumb/artist501/1200x1200bb.jpg"
    assert env.call("getArtistInfo", id=found["id"])["artistInfo"] == info

    album = env.call("getAlbum", id=artist["album"][1]["id"])["album"]
    assert (album["name"], album["songCount"], album["duration"]) == ("盖世英雄", 2, 446)
    assert ids(album["song"]) == ["am-song-9101", "am-song-9102"]
    notes = env.call("getAlbumInfo2", id=album["id"])["albumInfo"]
    assert notes["notes"] == "经典" and notes["smallImageUrl"].endswith("/160x160bb.jpg")
    assert env.call("getAlbumInfo", id=album["id"])["albumInfo"] == notes

    # The same tree folder-style.
    folder = env.call("getMusicDirectory", id=artist["id"])["directory"]
    assert folder["name"] == "王力宏" and ids(folder["child"]) == ids(artist["album"]) and all(c["isDir"] for c in folder["child"])
    leaf = env.call("getMusicDirectory", id=album["id"])["directory"]
    assert (leaf["parent"], leaf["child"]) == (artist["id"], album["song"])

    # Playing needs no further song lookup; afterwards the album shows the local track.
    lookups = catalog.count("/songs/")
    assert env.raw("stream", id="am-song-9101").content.startswith(b"fLaC")
    assert len(env.downloads) == 1 and catalog.count("/songs/") == lookups
    tid = env.track_id("Kiss Goodbye")
    assert ids(env.call("getAlbum", id=album["id"])["album"]["song"]) == [tid, "am-song-9102"]


def test_only_complete_local_albums_replace_catalog_albums(env: Env, catalog: Catalog) -> None:  # noqa: F811
    albums = env.call("getArtist", id="am-artist-us-502")["artist"]["album"]
    by_name = {a["name"]: a["id"] for a in albums}
    assert by_name["叶惠美"].startswith("al-")
    # With one of ten songs in the library, the album must still lead to the other nine.
    assert (by_name["七里香"], by_name["范特西"]) == ("am-album-us-702", "am-album-us-703")
    songs = env.call("getAlbum", id="am-album-us-702")["album"]["song"]
    assert ids(songs) == [env.track_id("七里香"), "am-song-9104"]
    folder = env.call("getMusicDirectory", id="am-artist-us-502")["directory"]["child"]
    assert ids(folder) == ids(albums) and all(c["isDir"] for c in folder)


def test_browsing_is_open_but_fetching_is_not(env: Env, catalog: Catalog) -> None:  # noqa: F811
    assert env.call("getArtist", "family", id="am-artist-us-501")["artist"]["album"]
    assert env.call("getAlbum", "family", id="am-album-us-601")["album"]["song"]
    assert env.error("stream", "family", id="am-song-9101") == 50
    assert env.downloads == []
    env.allow_member()
    assert env.raw("stream", "family", id="am-song-9101").content.startswith(b"fLaC")


@pytest.mark.parametrize(
    "bad", ["am-artist-us-", "am-artist-xx-1", "am-artist-US-501", "am-artist-us-1/../2", "am-artist-us-1?x=1", "am-artist-us-501\n"]
)
def test_malformed_ids_never_reach_apple(env: Env, catalog: Catalog, bad: str) -> None:  # noqa: F811
    album = bad.replace("artist", "album")
    for endpoint, id_ in (
        ("getArtist", bad), ("getArtistInfo2", bad), ("getMusicDirectory", bad), ("getAlbum", album), ("getAlbumInfo2", album),
        ("getMusicDirectory", album), ("getCoverArt", bad), ("getCoverArt", album.replace("-album-", "-album-art-")),
    ):
        assert env.error(endpoint, id=id_) == 70, (endpoint, id_)
    assert catalog.calls == []


def test_unknown_ids_and_outage_are_told_apart(env: Env, catalog: Catalog) -> None:  # noqa: F811
    assert env.error("getArtist", id="am-artist-us-404") == env.error("getAlbum", id="am-album-us-404") == 70
    assert env.call("getArtist", id="am-artist-us-501")
    catalog.error = AmpHttpError(503)
    assert env.error("getArtist", id="am-artist-us-502") == env.error("getAlbum", id="am-album-us-601") == 0
    assert env.call("getArtist", id="am-artist-us-501")  # cached
    local = env.call("search3", query="周杰伦")["searchResult3"]
    assert (len(local["artist"]), len(local["album"]), len(local["song"])) == (1, 2, 3)


def test_online_artwork(env: Env, catalog: Catalog) -> None:  # noqa: F811
    result = env.call("search3", query="王力宏")["searchResult3"]
    calls = len(catalog.calls)
    for item in (result["artist"][0], result["album"][0]):
        assert env.raw("getCoverArt", id=item["coverArt"], size=300).headers["content-type"] == "image/jpeg"
    assert env.apple.covers == [
        "https://is1-ssl.mzstatic.com/image/thumb/artist501/300x300bb.jpg",
        "https://is1-ssl.mzstatic.com/image/thumb/album601/300x300bb.jpg",
    ]
    assert len(catalog.calls) == calls  # the search already told where the images are
    env.raw("getCoverArt", id="am-album-art-us-601", size=300)
    assert len(env.apple.covers) == 2  # cached

    # After a restart the client still has the IDs; some clients also ask by the ID of the artist or album itself.
    env.rt.subsonic._artwork.clear()
    env.rt.subsonic._covers.clear()
    assert env.raw("getCoverArt", id="am-artist-us-501").headers["content-type"] == "image/jpeg"
    assert env.raw("getCoverArt", id="am-album-art-us-601").headers["content-type"] == "image/jpeg"
    assert env.error("getCoverArt", id="am-artist-art-us-404") == 70


# ---- Charts and curated playlists -------------------------------------------


def test_playlists_offer_top_50_and_a_mix_of_curated_ones(env: Env, catalog: Catalog) -> None:  # noqa: F811
    playlists = env.call("getPlaylists", "family")["playlists"]["playlist"]
    assert [p["name"] for p in playlists[:2]] == ["[榜单] 热门单曲 Top 50 (US)", "[精选] 热榜0"]
    assert playlists[0]["songCount"] == 50 and len(playlists) == 1 + CURATED_SIZE == 20
    assert len(set(ids(playlists))) == 20 and all(p["songCount"] and p["duration"] and p["readonly"] for p in playlists)
    names = " ".join(p["name"] for p in playlists)
    assert all(word in names for word in ("热榜", "Mandopop", "Pop Hits", "J-Pop")) and "用户歌单" not in names
    assert len(env.call("getPlaylist", id="am-chart-top-us")["playlist"]["entry"]) == 50

    calls = len(catalog.calls)
    again = env.call("getPlaylists")["playlists"]["playlist"]
    assert ids(again) == ids(playlists) and len(catalog.calls) == calls


def test_curated_mix_keeps_one_edition_and_fills_up() -> None:
    def group(*names: str, official: bool = True) -> list[dict[str, Any]]:
        return [{"playlist_id": f"pl.{n}", "name": n, "is_apple_music": official} for n in names]

    mixed = mix_playlists(
        {
            "featured": group("A-List：流行 2024", "A-List：流行 2026", "今日热门", "今日热门：2026 年度最佳", "流行乐视频"),
            "mandopop": group("今日热门", *(f"国语{c}" for c in "abcdefghijklmnopqrstuvwxyz")),
            "western": group("厂牌", official=False),
            "jpop_kpop": group("K-Pop 2025", "90 年代 J-Pop"),
        }
    )
    names = [p["name"] for p in mixed]
    assert names[:3] == ["A-List：流行 2026", "今日热门", "国语a"]
    assert names[-2:] == ["K-Pop 2025", "90 年代 J-Pop"]
    assert len(names) == len(set(names)) == CURATED_SIZE and not {"厂牌", "流行乐视频"} & set(names)


def test_chart_storefronts_setting(env: Env, catalog: Catalog) -> None:  # noqa: F811
    admin = env.web(ADMIN)

    def charts() -> list[str]:
        return [p["name"][-3:-1] for p in env.call("getPlaylists")["playlists"]["playlist"] if p["name"].startswith("[榜单]")]

    assert admin.get("/api/settings").json()["settings"]["subsonic_chart_storefronts"] == []
    assert charts() == ["US"]
    saved = admin.patch("/api/settings", json={"subsonic_chart_storefronts": ["tw", "US", "JP", "TW"]}).json()["settings"]
    assert saved["subsonic_chart_storefronts"] == ["TW", "US", "JP"] == charts()
    curated = [p for p in ids(env.call("getPlaylists")["playlists"]["playlist"]) if p.startswith("am-pl-")]
    assert len(curated) == CURATED_SIZE and all(p.startswith("am-pl-us-") for p in curated)  # still from one storefront
    assert env.raw("getCoverArt", id="am-plart-chart-jp").headers["content-type"] == "image/jpeg"

    assert admin.patch("/api/settings", json={"subsonic_chart_storefronts": ["TW", "XX"]}).status_code == 400
    assert env.web(MEMBER).patch("/api/settings", json={"subsonic_chart_storefronts": ["TW"]}).status_code == 403
    assert admin.patch("/api/settings", json={"theme": "auto"}).json()["settings"]["subsonic_chart_storefronts"] == ["TW", "US", "JP"]
    admin.patch("/api/settings", json={"subsonic_chart_storefronts": [], "subsonic_storefront": "HK"})
    assert charts() == ["HK"]


def test_slow_details_do_not_hold_up_the_list(env: Env, catalog: Catalog, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setattr(subsonic_library, "APPLE_DEADLINE_SECS", 0.5)
    catalog.block, catalog.block_on = threading.Event(), "/playlists/"
    started = time.monotonic()
    first = env.call("getPlaylists")["playlists"]["playlist"]
    assert time.monotonic() - started < 1.5
    assert len(first) == 20 and first[0]["songCount"] == 50
    assert all(p["songCount"] == 0 and p["duration"] == 0 and p["changed"] and p["name"] for p in first[1:])

    # Loading went on in the background, and the changed timestamps tell the client to fetch the songs.
    catalog.block.set()
    deadline = time.monotonic() + 5
    while any(slot.pending for slot in env.rt.featured._slots.values()) and time.monotonic() < deadline:
        time.sleep(0.02)
    calls = len(catalog.calls)
    second = env.call("getPlaylists")["playlists"]["playlist"]
    assert ids(second) == ids(first) and all(p["songCount"] for p in second) and len(catalog.calls) == calls
    assert all(b["changed"] > a["changed"] for a, b in zip(first[1:], second[1:]))


def test_one_late_chart_is_listed_and_a_failed_one_is_not(env: Env, catalog: Catalog, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    env.rt.db.set_setting("subsonic_chart_storefronts", ["US", "JP"])
    monkeypatch.setattr(subsonic_library, "APPLE_DEADLINE_SECS", 0.5)
    catalog.block, catalog.block_on = threading.Event(), "/jp/charts"
    charts = [p for p in env.call("getPlaylists")["playlists"]["playlist"] if p["id"].startswith("am-chart-")]
    assert [(p["id"], p["songCount"]) for p in charts] == [("am-chart-top-us", 50), ("am-chart-top-jp", 0)]
    catalog.error = AmpHttpError(500)
    catalog.block.set()
    slot = env.rt.featured._slots[("chart", "JP", env.rt.ondemand.metadata_lang())]
    while slot.pending:
        time.sleep(0.01)
    assert "am-chart-top-jp" not in ids(env.call("getPlaylists")["playlists"]["playlist"])


def test_expired_playlists_are_served_while_they_are_renewed(monkeypatch: pytest.MonkeyPatch) -> None:
    class Amp:
        songs = [{"title": "old"}]
        gate = threading.Event()

        def charts(self, *_a: Any) -> dict[str, Any]:
            self.gate.wait(5)
            if isinstance(self.songs, Exception):
                raise self.songs
            return {"songs": self.songs}

    amp = Amp()
    amp.gate.set()
    lists = OfficialPlaylists(amp)  # type: ignore[arg-type]

    def chart(wait: float) -> Any:
        return lists.chart("US", "zh", time.monotonic() + wait)

    assert chart(5).value == [{"title": "old"}]

    # Expired: the old chart is shown at once, the new one on the next request.
    slot = chart(5)
    slot.fresh_until, amp.songs = 0, [{"title": "new"}]
    amp.gate.clear()
    started = time.monotonic()
    assert chart(5).value == [{"title": "old"}] and time.monotonic() - started < 0.5
    pending = slot.pending
    amp.gate.set()
    assert pending is not None
    pending.result(5)
    assert chart(0).value == [{"title": "new"}]

    # Older than a day: worth waiting for the new one, but if Apple fails the old one is still better than nothing.
    slot.fresh_until = 0
    slot.loaded_at -= featured.MAX_STALE_SECS + 1
    amp.songs = AmpHttpError(500)  # type: ignore[assignment]
    assert chart(5).value == [{"title": "new"}] and slot.error is not None


def test_playlists_are_loaded_ahead_only_for_client_users(env: Env, catalog: Catalog) -> None:  # noqa: F811
    # Newly created members now receive Subsonic credentials automatically; clear the fixture member's row to test an instance with no client users yet.
    with env.rt.db.write() as conn:
        conn.execute("DELETE FROM subsonic_credentials")
    env.rt.cfg.start_worker = True
    env.rt.warm_subsonic_playlists()
    assert not env.rt.auth.has_subsonic_users() and env.rt.featured._slots == {}
    env.web(ADMIN).get("/api/me/subsonic")  # opening the client panel
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        slots = list(env.rt.featured._slots.values())
        if len(slots) == 2 + CURATED_SIZE and not any(s.pending for s in slots):
            break
        time.sleep(0.02)
    calls = len(catalog.calls)
    assert len(env.call("getPlaylists")["playlists"]["playlist"]) == 20 and len(catalog.calls) == calls
