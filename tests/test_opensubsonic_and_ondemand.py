"""Tests for the OpenSubsonic API, the on-demand engine, their permissions, and the WebUI switch to full playback."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import sqlite3
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend import __version__
from backend.app import create_app
from backend.apple.amp_client import AmpHttpError
from backend.config import AuretoneConfig
from backend.db import Database
from backend.pipeline.audio import write_tags_and_cover
from backend.pipeline.lyrics import parse_lrc
from backend.pipeline.ondemand import OnDemandError, SingleFlight
from backend.subsonic import library as subsonic_library
from backend.subsonic.protocol import RedactCredentials

ROOT = Path(__file__).resolve().parent.parent
FAKE_HIRO = ROOT / "tests" / "fake_hiro.py"
NS = "{http://subsonic.org/restapi}"
ARTWORK = "https://is1-ssl.mzstatic.com/image/thumb/{}/{{w}}x{{h}}bb.jpg"
ADMIN = ("admin", "admin-password")
MEMBER = ("family", "family-password")
TTML = (
    '<tt xmlns="http://www.w3.org/ns/ttml"><body><div>'
    '<p begin="00:00:01.500" end="00:00:02">对这个世界</p><p begin="00:00:02.250" end="00:00:03">如果你有太多的抱怨</p>'
    "</div></body></tt>"
)


def _jpeg(color: tuple[int, int, int], px: int = 700) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (px, px), color).save(buf, format="JPEG")
    return buf.getvalue()


def _song(
    sid: str,
    title: str,
    artist: str = "周杰伦",
    *,
    isrc: str = "",
    album: str = "魔杰座",
    duration_ms: int = 223000,
) -> dict[str, Any]:
    return {
        "id": sid,
        "type": "songs",
        "attributes": {
            "name": title, "artistName": artist, "albumName": album, "isrc": isrc, "genreNames": ["Mandopop"],
            "durationInMillis": duration_ms, "releaseDate": "2008-10-14", "trackNumber": 7, "discNumber": 1,
            "audioTraits": ["lossless"], "url": f"https://music.apple.com/us/album/x/1?i={sid}",
            "artwork": {"url": ARTWORK.format(sid), "width": 3000, "height": 3000},
        },
    }


SONGS = {
    "9001": _song("9001", "晴天 (Remastered)", isrc="TWK970300503"),  # local by ISRC
    "9002": _song("9002", "稻香", isrc="TWK970800101"),
    "9003": _song("9003", "七里香", album="七里香"),  # local by title and artist
    "9004": _song("9004", "青花瓷", isrc="TWK970700201"),
    "9005": _song("9005", "稻香", isrc="TWK970800101", album="精选"),  # another edition of 9002
}


class FakeApple:
    """Stands in for AmpCatalogClient._get_json and .fetch_cover."""

    def __init__(self) -> None:
        self.error: Exception | None = None
        self.calls: list[str] = []
        self.covers: list[str] = []

    def get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls.append(path)
        if self.error:
            raise self.error
        playlist = {
            "id": "pl.hot-1",
            "attributes": {"name": "今日热门", "curatorName": "Apple Music", "artwork": {"url": ARTWORK.format("pl")},
                           "url": "https://music.apple.com/tw/playlist/x/pl.hot-1"},
        }
        if path.endswith("/charts"):
            return {"results": {"songs": [{"data": [SONGS["9001"], SONGS["9002"]]}], "playlists": [{"data": [playlist]}]}}
        if path.endswith("/search"):
            return {"results": {"songs": {"data": list(SONGS.values())}}}
        if path.endswith("/playlists/pl.hot-1"):
            return {"data": [playlist]}
        if path.endswith("/playlists/pl.hot-1/tracks"):
            return {"data": [SONGS["9003"], SONGS["9004"]]}
        song = SONGS.get(path.rsplit("/", 1)[-1])
        return {"data": [song]} if song and "/songs/" in path else {}

    def fetch_cover(self, url: str) -> bytes:
        self.covers.append(url)
        return _jpeg((200, 40, 60))


@pytest.fixture(scope="session")
def audio_sources(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("audio")
    out = {"alac": root / "song.m4a", "flac": root / "song.flac"}
    for codec, path in out.items():
        subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=3", "-c:a", codec, str(path)],
            check=True,
        )
    return out


class Env:
    def __init__(self, client: TestClient, apple: FakeApple) -> None:
        self.client = client
        self.apple = apple
        self.rt = client.app.state.rt  # type: ignore[attr-defined]
        self.downloads: list[str] = []
        self.before_download: Callable[[], None] = lambda: None
        original = self.rt.hiro.download_track

        def counted(url: str, *args: Any, **kwargs: Any) -> Any:
            self.downloads.append(url)
            self.before_download()
            return original(url, *args, **kwargs)

        self.rt.hiro.download_track = counted

    def user(self, name: str) -> dict[str, Any]:
        return next(u for u in self.rt.auth.list_users() if u["username"] == name)

    def password(self, name: str) -> str:
        cred = self.rt.auth.get_or_create_subsonic_credential(self.user(name)["id"])
        if cred["password"] is not None:
            return cred["password"]
        return MEMBER[1] if name == MEMBER[0] else ADMIN[1]

    def web(self, creds: tuple[str, str]) -> TestClient:
        client = TestClient(self.client.app)
        assert client.post("/api/auth/login", json={"username": creds[0], "password": creds[1]}).status_code == 200
        return client

    def raw(self, endpoint: str, who: str = "admin", *, headers: dict[str, str] | None = None, **params: Any) -> Any:
        salt = "c19b2d"
        token = hashlib.md5((self.password(who) + salt).encode()).hexdigest()
        query = {"u": who, "t": token, "s": salt, "v": "1.16.1", "c": "Arpeggi", "f": "json", **params}
        return self.client.get(f"/rest/{endpoint}", params=query, headers=headers)

    def call(self, endpoint: str, who: str = "admin", **params: Any) -> dict[str, Any]:
        """Successful JSON call; returns the envelope."""
        resp = self.raw(endpoint, who, **params)
        body = resp.json()["subsonic-response"]
        assert resp.status_code == 200 and body["status"] == "ok", body
        return body

    def error(self, endpoint: str, who: str = "admin", **params: Any) -> int:
        body = self.raw(endpoint, who, **params).json()["subsonic-response"]
        assert body["status"] == "failed", body
        return body["error"]["code"]

    def track_id(self, title: str) -> str:
        with self.rt.db.read() as conn:
            return conn.execute("SELECT id FROM tracks WHERE title = ?", (title,)).fetchone()["id"]

    def allow_member(self, allowed: bool = True) -> None:
        resp = self.web(ADMIN).patch(f"/api/users/{self.user('family')['id']}", json={"can_ondemand_download": allowed})
        assert resp.status_code == 200 and resp.json()["user"]["can_ondemand_download"] is allowed


@pytest.fixture
def env(tmp_path: Path, audio_sources: dict[str, Path], monkeypatch: pytest.MonkeyPatch):
    os.chmod(FAKE_HIRO, 0o755)
    (tmp_path / "lyrics.ttml").write_text(TTML, encoding="utf-8")
    monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(audio_sources["alac"]))
    monkeypatch.setenv("FAKE_HIRO_TTML_FILE", str(tmp_path / "lyrics.ttml"))

    music = tmp_path / "music"
    for i, (title, artist, album, date, isrc, color) in enumerate(
        (
            ("晴天", "周杰伦", "叶惠美", "2003-07-31", "TWK970300503", (10, 90, 200)),
            ("以父之名", "周杰伦", "叶惠美", "2003-07-31", "", (10, 90, 200)),
            ("七里香", "周杰伦", "七里香", "2004-08-03", "", (90, 160, 40)),
            ("派对动物", "五月天", "自传", "2016-07-21", "", (30, 30, 30)),
        ),
        1,
    ):
        path = music / f"{i}.flac"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(audio_sources["flac"].read_bytes())
        write_tags_and_cover(
            path,
            meta={"title": title, "artist": artist, "album": album, "release_date": date, "isrc": isrc, "track_no": i, "genre": "Mandopop"},
            cover_bytes=_jpeg(color),
        )
    (music / "1.lrc").write_text("[ti:晴天]\n[00:01.20]故事的小黄花\n[00:03.456][00:09.00]从出生那年就飘着\n", encoding="utf-8")

    app = create_app(
        AuretoneConfig(
            data_dir=tmp_path / "data", music_dir=music, admin_user=ADMIN[0], admin_password=ADMIN[1],
            hiro_bin=str(FAKE_HIRO), start_worker=False,
        )
    )
    rt = app.state.rt
    apple = FakeApple()
    rt.amp._get_json, rt.amp.fetch_cover = apple.get_json, apple.fetch_cover
    rt.auth.create_user(*MEMBER)
    session = rt.cfg.accounts_dir / "us-main"
    session.mkdir()
    (session / "session.json").write_text(json.dumps({"storefront": "143441-1,31"}), encoding="utf-8")
    rt.pool.discover_existing_state_dirs()
    rt.scanner.scan()
    # Align the synthetic 3s sample's duration with the catalog fixture (223s) for the title+artist-matched track.
    with rt.db.write() as conn:
        conn.execute("UPDATE tracks SET duration_ms = 223000 WHERE title = '七里香'")
    with TestClient(app) as client:
        yield Env(client, apple)


# ---- Schema migration and credentials ---------------------------------------


def test_legacy_database_is_migrated_idempotently(tmp_path: Path) -> None:
    path = tmp_path / "auretone.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE users (
            id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE, display_name TEXT NOT NULL DEFAULT '',
            password_hash TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'member', is_active INTEGER NOT NULL DEFAULT 1,
            created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
        );
        INSERT INTO users VALUES ('u1', 'old', 'Old', 'x', 'member', 1, 1, 1), ('u2', 'boss', 'Boss', 'x', 'admin', 1, 1, 1);
        """
    )
    conn.close()
    for _ in range(2):
        db = Database(path)
    with db.read() as conn:
        assert [tuple(r) for r in conn.execute("SELECT id, can_ondemand_download FROM users ORDER BY id")] == [("u1", 0), ("u2", 0)]
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"subsonic_credentials", "user_playlists", "user_playlist_items"} <= tables


def test_subsonic_authentication(env: Env) -> None:
    password = env.password("admin")
    assert re.fullmatch(r"[A-Za-z0-9]{20,24}", password)

    def ping(**params: str) -> int:
        """0 on success, otherwise the error code."""
        body = env.client.get("/rest/ping", params={"f": "json", **params}).json()["subsonic-response"]
        return body["error"]["code"] if body["status"] == "failed" else 0

    def token(secret: str, salt: str = "abc123") -> dict[str, str]:
        return {"u": "admin", "t": hashlib.md5((secret + salt).encode()).hexdigest(), "s": salt}

    assert ping(**token(password)) == 0
    assert ping(u="ADMIN", p=password) == 0
    assert ping(u="admin", p="enc:" + password.encode().hex()) == 0

    assert ping(u="admin", p="wrong") == ping(u="nobody", p=password) == ping(u="admin", p="enc:zz") == 40
    assert ping(u="admin", p="错误口令") == 40
    assert ping(**token("wrong")) == 40
    # When sync_web_password is off (default), the web password is not accepted in any form.
    assert ping(u="admin", p=ADMIN[1]) == ping(**token(ADMIN[1])) == 40
    assert ping(u="admin") == ping(p=password) == ping(u="admin", t="x") == 10
    assert ping(u="admin", apiKey="x") == 42
    # A newly created member's initial password works directly for players without opening the client panel,
    # whereas a newly created admin does NOT store their web password in plaintext automatically.
    assert ping(u="family", p=MEMBER[1]) == 0
    env.rt.auth.create_user("boss2", "boss2-password", role="admin")
    assert ping(u="boss2", p="boss2-password") == 40

    # Resetting invalidates the old password at once; so does disabling the user.
    fresh = env.rt.auth.reset_subsonic_credential(env.user("admin")["id"])["password"]
    assert fresh != password
    assert ping(**token(password)) == 40 and ping(**token(fresh)) == 0
    member_pw = env.password("family")
    assert ping(u="family", p=member_pw) == 0
    env.rt.auth.update_user_admin(env.user("family")["id"], is_active=False)
    assert ping(u="family", p=member_pw) == 40


def test_client_credential_api_is_private(env: Env) -> None:
    admin, member = env.web(ADMIN), env.web(MEMBER)
    mine = member.get("/api/me/subsonic")
    assert mine.headers["cache-control"] == "no-store"
    cred = mine.json()["credential"]
    assert cred["username"] == "family" and cred["password"] == member.get("/api/me/subsonic").json()["credential"]["password"]
    assert cred["password"] != admin.get("/api/me/subsonic").json()["credential"]["password"]
    assert member.post("/api/me/subsonic/reset").json()["credential"]["password"] != cred["password"]
    assert TestClient(env.client.app).get("/api/me/subsonic").status_code == 401
    assert "password" not in json.dumps(admin.get("/api/users").json())

    raw = admin.post("/api/api-tokens", json={"label": "bot", "scope": "library_write"}).json()["raw_token"]
    bot, headers = TestClient(env.client.app), {"Authorization": f"Bearer {raw}"}
    assert bot.get("/api/me/subsonic", headers=headers).status_code == 403
    assert bot.post("/api/me/subsonic/reset", headers=headers).status_code == 403
    assert bot.post("/api/apple/ondemand/9002", headers=headers).status_code == 403


# ---- Protocol ---------------------------------------------------------------


def test_response_formats(env: Env) -> None:
    root = ET.fromstring(env.raw("ping.view", f="xml").text)
    assert root.tag == f"{NS}subsonic-response"
    assert root.attrib == {"status": "ok", "version": "1.16.1", "type": "auretone", "serverVersion": __version__, "openSubsonic": "true"}

    default = env.client.get("/rest/ping", params={"u": "admin", "p": "bad"})
    assert default.headers["content-type"].startswith("text/xml")
    assert ET.fromstring(default.text).find(f"{NS}error").attrib["code"] == "40"  # type: ignore[union-attr]

    body = env.call("ping")
    assert body == {"status": "ok", "version": "1.16.1", "type": "auretone", "serverVersion": __version__, "openSubsonic": True}

    jsonp = env.raw("ping", f="jsonp", callback="cb.x")
    assert jsonp.headers["content-type"].startswith("application/javascript")
    assert json.loads(re.fullmatch(r"cb\.x\((.*)\);", jsonp.text).group(1))["subsonic-response"]["status"] == "ok"  # type: ignore[union-attr]
    assert "alert" not in env.raw("ping", f="jsonp", callback="alert(1)//").text

    # Text content and nested lists survive in XML.
    genres = ET.fromstring(env.raw("getGenres.view", f="xml").text).findall(f".//{NS}genre")
    assert [(g.text, g.attrib["songCount"]) for g in genres] == [("Mandopop", "4")]


def test_form_post_and_unknown_endpoint(env: Env) -> None:
    form = {"u": "admin", "p": env.password("admin"), "f": "json", "query": "晴天", "songCount": "5"}
    songs = env.client.post("/rest/search3.view", data=form).json()["subsonic-response"]["searchResult3"]["song"]
    assert songs[0]["title"] == "晴天"
    missing = env.raw("getVideos")
    assert missing.status_code == 404 and missing.json()["subsonic-response"]["status"] == "failed"
    assert env.error("getAlbum") == 10
    assert env.error("getAlbum", id="al-nope") == env.error("getSong", id="trk_nope") == env.error("stream", id="trk_nope") == 70


def test_extensions_are_public(env: Env) -> None:
    body = env.client.get("/rest/getOpenSubsonicExtensions", params={"f": "json"}).json()["subsonic-response"]
    assert {e["name"]: e["versions"] for e in body["openSubsonicExtensions"]} == {"formPost": [1], "songLyrics": [1], "transcodeOffset": [1]}
    root = ET.fromstring(env.client.get("/rest/getOpenSubsonicExtensions.view").text)
    assert root[0].attrib == {"name": "formPost"} and root[0][0].text == "1"


def test_credentials_are_redacted_from_access_log() -> None:
    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4", "GET", "/rest/ping?u=a&p=secret1&t=secret2&s=secret3&f=json", "1.1", 200), None,
    )
    assert RedactCredentials().filter(record)
    assert "secret" not in record.getMessage() and "u=a" in record.getMessage() and "f=json" in record.getMessage()


# ---- Browsing ---------------------------------------------------------------


def test_system_and_browsing(env: Env) -> None:
    assert env.call("getLicense")["license"]["valid"] is True
    assert env.call("getMusicFolders")["musicFolders"]["musicFolder"] == [{"id": 1, "name": "Music"}]
    assert env.call("getUser")["user"]["adminRole"] is True
    assert env.call("getUser", "family")["user"]["adminRole"] is False
    assert env.error("getUser", "family", username="admin") == 50
    assert env.call("getScanStatus")["scanStatus"]["count"] == 4

    index = env.call("getArtists")["artists"]["index"]
    artists = {a["name"]: a for group in index for a in group["artist"]}
    assert [g["name"] for g in index] == ["W", "Z"] and artists["周杰伦"]["albumCount"] == 2
    indexes = env.call("getIndexes")["indexes"]
    assert indexes["index"] == index
    assert env.call("getIndexes", ifModifiedSince=indexes["lastModified"])["indexes"]["index"] == []

    artist = env.call("getArtist", id=artists["周杰伦"]["id"])["artist"]
    assert [a["name"] for a in artist["album"]] == ["七里香", "叶惠美"]
    album = env.call("getAlbum", id=artist["album"][1]["id"])["album"]
    assert (album["songCount"], album["year"], album["artistId"]) == (2, 2003, artist["id"])
    song = album["song"][0]
    assert (song["title"], song["track"], song["suffix"], song["contentType"], song["duration"]) == ("晴天", 1, "flac", "audio/flac", 3)
    assert (song["albumId"], song["samplingRate"], song["isrc"], song["isDir"]) == (album["id"], 44100, ["TWK970300503"], False)
    assert env.call("getSong", id=song["id"])["song"] == song

    folder = env.call("getMusicDirectory", id=artist["id"])["directory"]["child"]
    assert all(c["isDir"] for c in folder)
    assert env.call("getMusicDirectory", id=folder[1]["id"])["directory"]["child"] == album["song"]
    assert env.call("getArtistInfo2", id=artist["id"])["artistInfo2"] == {"similarArtist": []}
    assert env.call("getAlbumInfo2", id=album["id"])["albumInfo"] == {}
    assert len(env.call("getRandomSongs", size=3)["randomSongs"]["song"]) == 3
    assert [s["title"] for s in env.call("getRandomSongs", fromYear=2010)["randomSongs"]["song"]] == ["派对动物"]
    assert len(env.call("getSongsByGenre", genre="Mandopop")["songsByGenre"]["song"]) == 4
    assert {s["title"] for s in env.call("getTopSongs", artist="周杰伦")["topSongs"]["song"]} == {"晴天", "以父之名", "七里香"}


def test_album_lists(env: Env) -> None:
    def names(**params: Any) -> list[str]:
        return [a["name"] for a in env.call("getAlbumList2", **params)["albumList2"]["album"]]

    assert set(names(type="newest")) == set(names(type="random")) == {"叶惠美", "七里香", "自传"}
    assert names(type="alphabeticalByArtist") == ["自传", "七里香", "叶惠美"]
    assert names(type="alphabeticalByName", size=1, offset=1) == [sorted(["叶惠美", "七里香", "自传"])[1]]
    assert names(type="byYear", fromYear=2000, toYear=2010) == ["叶惠美", "七里香"]
    assert names(type="byYear", fromYear=2010, toYear=2000) == ["七里香", "叶惠美"]
    assert names(type="recent") == names(type="frequent") == names(type="starred") == []
    assert env.error("getAlbumList2", type="bogus") == 0 and env.error("getAlbumList2") == 10
    assert env.call("getAlbumList", type="newest")["albumList"]["album"][0]["isDir"] is True


def test_star_and_scrobble_are_per_user(env: Env) -> None:
    song = env.call("getSong", id=env.track_id("晴天"))["song"]
    env.call("star", id=song["id"])
    starred = env.call("getStarred2")["starred2"]
    assert [s["title"] for s in starred["song"]] == ["晴天"] and starred["album"] == []
    assert env.call("getStarred2", "family")["starred2"]["song"] == []
    assert env.web(ADMIN).get("/api/me/favorites").json()["ids"] == [song["id"]]  # same favorites as the WebUI

    env.call("star", albumId=song["albumId"])
    starred = env.call("getStarred")["starred"]
    assert len(starred["song"]) == 2 and [a["name"] for a in starred["album"]] == ["叶惠美"] and starred["artist"] == []
    env.call("star", artistId=song["artistId"])
    assert [a["name"] for a in env.call("getStarred2")["starred2"]["artist"]] == ["周杰伦"]
    env.call("unstar", id=song["artistId"])
    assert env.call("getStarred2")["starred2"] == {"artist": [], "album": [], "song": []}
    assert env.error("star") == 10 and env.error("star", id="am-song-9002") == 70

    env.call("scrobble", id=song["id"], submission="false")
    assert env.call("getSong", id=song["id"])["song"]["playCount"] == 0
    env.call("scrobble", id=[song["id"], song["id"]], time=["1700000000000", "1700000300000"])
    played = env.call("getSong", id=song["id"])["song"]
    assert (played["playCount"], played["played"]) == (2, "2023-11-14T22:18:20Z")
    assert env.call("getSong", "family", id=song["id"])["song"]["playCount"] == 0
    assert [a["name"] for a in env.call("getAlbumList2", type="recent")["albumList2"]["album"]] == ["叶惠美"]


# ---- Media ------------------------------------------------------------------


def test_stream_ranges_and_transcoding(env: Env) -> None:
    tid = env.track_id("晴天")
    data = (env.rt.cfg.music_dir / "1.flac").read_bytes()
    full = env.raw("stream", id=tid, maxBitRate=128)  # a bit rate limit alone still gets the lossless original
    assert full.content == data and full.headers["content-type"] == "audio/flac"
    part = env.raw("stream.view", id=tid, format="raw", headers={"Range": "bytes=100-199"})
    assert part.status_code == 206 and part.content == data[100:200]
    assert part.headers["content-range"] == f"bytes 100-199/{len(data)}"
    assert env.raw("download", id=tid, headers={"Range": "bytes=-50"}).content == data[-50:]
    assert env.raw("stream", id=tid, headers={"Range": f"bytes={len(data)}-"}).status_code == 416
    head = env.client.head("/rest/stream", params={"u": "admin", "p": env.password("admin"), "id": tid})
    assert head.headers["content-length"] == str(len(data)) and head.content == b""

    mp3 = env.raw("stream", id=tid, format="mp3", maxBitRate=128)
    assert mp3.headers["content-type"] == "audio/mpeg" and 0 < len(mp3.content)
    probe = subprocess.run(["ffmpeg", "-v", "error", "-i", "-", "-f", "s16le", "-ac", "1", "-"], input=env.raw("stream", id=tid, timeOffset=2).content, capture_output=True)
    assert len(probe.stdout) / 2 / 44100 == pytest.approx(1.0, abs=0.1)  # the last of three seconds


def test_cover_art(env: Env) -> None:
    song = env.call("getSong", id=env.track_id("晴天"))["song"]
    for cover_id in (song["id"], song["albumId"], song["artistId"], song["coverArt"]):
        resp = env.raw("getCoverArt", id=cover_id)
        assert resp.headers["content-type"] == "image/jpeg" and Image.open(io.BytesIO(resp.content)).size == (700, 700)
    small = env.raw("getCoverArt", id=song["id"], size=250)
    assert Image.open(io.BytesIO(small.content)).size == (300, 300)

    for _ in range(2):  # the second request comes from the cache
        assert env.raw("getCoverArt", id="am-art-9002", size=300).headers["content-type"] == "image/jpeg"
    assert env.apple.covers == ["https://is1-ssl.mzstatic.com/image/thumb/9002/300x300bb.jpg"]
    for playlist in env.call("getPlaylists")["playlists"]["playlist"]:
        assert env.raw("getCoverArt", id=playlist["coverArt"], size=600).headers["content-type"] == "image/jpeg"
    assert env.error("getCoverArt", id="am-art-404404") == env.error("getCoverArt", id="al-nope") == 70


def test_artwork_proxy_only_contacts_apple(tmp_path: Path) -> None:
    amp = create_app(AuretoneConfig(data_dir=tmp_path / "d", music_dir=tmp_path / "m", start_worker=False)).state.rt.amp
    assert amp.is_artwork_url("https://is1-ssl.mzstatic.com/image/a.jpg")
    for url in (
        "http://is1-ssl.mzstatic.com/a.jpg", "https://mzstatic.com.evil.test/a.jpg", "https://evilmzstatic.com/a.jpg",
        "http://10.0.0.1/", "http://127.0.0.1:8780/api/health", "file:///etc/passwd", "https://mzstatic.com@evil.test/a", "",
    ):
        assert not amp.is_artwork_url(url), url
        assert amp.fetch_cover(url) == b""


def test_lyrics(env: Env) -> None:
    lyrics = env.call("getLyricsBySongId", id=env.track_id("晴天"))["lyricsList"]["structuredLyrics"]
    assert len(lyrics) == 1 and lyrics[0]["synced"] is True and lyrics[0]["displayTitle"] == "晴天"
    assert lyrics[0]["line"] == [
        {"start": 1200, "value": "故事的小黄花"}, {"start": 3456, "value": "从出生那年就飘着"}, {"start": 9000, "value": "从出生那年就飘着"},
    ]
    root = ET.fromstring(env.raw("getLyricsBySongId", id=env.track_id("晴天"), f="xml").text)
    line = root.find(f".//{NS}line")
    assert line is not None and (line.attrib, line.text) == ({"start": "1200"}, "故事的小黄花")
    assert env.call("getLyricsBySongId", id=env.track_id("七里香"))["lyricsList"]["structuredLyrics"] == []
    assert env.call("getLyricsBySongId", id="am-song-9002")["lyricsList"]["structuredLyrics"] == []
    old = env.call("getLyrics", artist="周杰伦", title="晴天")["lyrics"]
    assert old["value"].startswith("故事的小黄花\n")
    assert env.call("getLyrics", artist="五月天", title="晴天")["lyrics"] == {}


def test_parse_lrc_variants() -> None:
    assert parse_lrc("[offset:500]\n[01:02.5]a\n[00:00.1]b") == (True, [(0, "b"), (62000, "a")])
    assert parse_lrc("plain\n\ntext") == (False, [(0, "plain"), (0, "text")])
    assert parse_lrc("") == (False, [])


# ---- User playlists ---------------------------------------------------------


def test_playlists_are_isolated_between_users(env: Env) -> None:
    a, b, c = (env.track_id(t) for t in ("晴天", "以父之名", "七里香"))
    created = env.call("createPlaylist", name="通勤", songId=[a, b, a])["playlist"]
    pid = created["id"]
    assert (created["owner"], created["songCount"], created["public"]) == ("admin", 3, False)
    env.call("updatePlaylist", playlistId=pid, name="上班", comment="早高峰", songIdToAdd=c, songIndexToRemove=[0, 1])
    playlist = env.call("getPlaylist", id=pid)["playlist"]
    assert (playlist["name"], playlist["comment"]) == ("上班", "早高峰")
    assert [s["id"] for s in playlist["entry"]] == [a, c]

    def visible(who: str) -> list[str]:
        return [p["name"] for p in env.call("getPlaylists", who)["playlists"]["playlist"] if p["owner"] != "Apple Music"]

    # Private playlists are invisible to others; public ones are readable but not editable.
    assert visible("admin") == ["上班"] and visible("family") == []
    assert env.error("getPlaylist", "family", id=pid) == env.error("updatePlaylist", "family", playlistId=pid, name="x") == 70
    env.call("updatePlaylist", playlistId=pid, public="true")
    assert visible("family") == ["上班"]
    assert env.call("getPlaylist", "family", id=pid)["playlist"]["readonly"] is True
    assert env.error("updatePlaylist", "family", playlistId=pid, name="x") == env.error("deletePlaylist", "family", id=pid) == 50
    assert env.error("createPlaylist", "family", playlistId=pid, songId=b) == 50

    # Virtual playlists are read-only, and songs outside the library cannot be added.
    for vid in ("am-chart-top-us", "am-pl-us-pl.hot-1"):
        assert env.error("updatePlaylist", playlistId=vid, name="x") == env.error("deletePlaylist", id=vid) == 50
    assert env.error("updatePlaylist", playlistId=pid, songIdToAdd="am-song-9002") == 70

    env.call("createPlaylist", playlistId=pid, songId=b)
    assert [s["id"] for s in env.call("getPlaylist", id=pid)["playlist"]["entry"]] == [b]
    env.call("deletePlaylist", id=pid)
    assert env.error("getPlaylist", id=pid) == 70


def test_moving_a_file_keeps_favorites_and_playlists(env: Env) -> None:
    old = env.track_id("晴天")
    env.call("star", id=old)
    pid = env.call("createPlaylist", name="保留", songId=old)["playlist"]["id"]
    assert env.web(ADMIN).patch(f"/api/library/tracks/{old}", json={"normalize_path": True}).json()["moved"] is True
    new = env.track_id("晴天")
    assert new != old
    assert [s["id"] for s in env.call("getPlaylist", id=pid)["playlist"]["entry"]] == [new]
    assert [s["id"] for s in env.call("getStarred2")["starred2"]["song"]] == [new]


# ---- Hybrid search and virtual playlists ------------------------------------


def test_search3_merges_library_and_catalog(env: Env) -> None:
    result = env.call("search3", query="周杰伦", songCount=20)["searchResult3"]
    assert [a["name"] for a in result["artist"]] == ["周杰伦"] and len(result["album"]) == 2
    local = [s for s in result["song"] if not s["id"].startswith("am-song-")]
    online = result["song"][len(local):]
    assert {s["title"] for s in local} == {"晴天", "以父之名", "七里香"}
    # 9001 (ISRC) and 9003 (title + artist) are in the library; 9005 is the same recording as 9002.
    assert [s["id"] for s in online] == ["am-song-9002", "am-song-9004"]
    assert {
        "title": "稻香", "artist": "周杰伦", "album": "魔杰座", "duration": 223, "suffix": "flac",
        "contentType": "audio/flac", "coverArt": "am-art-9002", "isDir": False, "year": 2008,
    }.items() <= online[0].items()
    assert env.call("getSong", id="am-song-9002")["song"] == online[0]
    assert env.call("getSong", id="am-song-9001")["song"]["id"] == env.track_id("晴天")

    # Paging and "list everything" stay local; search2 has the folder-style albums.
    assert all(not s["id"].startswith("am-") for s in env.call("search3", query="周杰伦", songOffset=1)["searchResult3"]["song"])
    calls = len(env.apple.calls)
    assert len(env.call("search3", query='""', songCount=500)["searchResult3"]["song"]) == 4
    assert len(env.apple.calls) == calls
    assert env.call("search2", query="周杰伦 叶惠美")["searchResult2"]["album"][0]["isDir"] is True


def test_search3_keeps_same_title_catalog_song_with_different_duration(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Add a distinct recording with the same title + artist as local "七里香" (223s) but a much longer duration (291s).
    monkeypatch.setitem(SONGS, "9006", _song("9006", "七里香", album="Jazz Channel", duration_ms=291000))
    songs = env.call("search3", query="周杰伦", songCount=20)["searchResult3"]["song"]
    online = [s["id"] for s in songs if s["id"].startswith("am-song-")]
    assert "am-song-9006" in online
    assert "am-song-9003" not in online


def test_search3_returns_library_track_found_only_by_catalog(env: Env) -> None:
    # The local title lacks "Remastered", so only the catalog hit leads to the local track. It must appear once.
    songs = env.call("search3", query="Remastered")["searchResult3"]["song"]
    assert [s["id"] for s in songs].count(env.track_id("晴天")) == 1


@pytest.mark.parametrize("failure", [AmpHttpError(429), OSError("network down"), "slow"])
def test_catalog_outage_degrades_to_local_results(env: Env, monkeypatch: pytest.MonkeyPatch, failure: Any) -> None:
    if failure == "slow":
        monkeypatch.setattr(subsonic_library, "APPLE_DEADLINE_SECS", 0.1)
        monkeypatch.setattr(env.rt.amp, "_get_json", lambda *_a: time.sleep(1) or {})
    else:
        env.apple.error = failure
    started = time.monotonic()
    assert {s["title"] for s in env.call("search3", query="周杰伦")["searchResult3"]["song"]} == {"晴天", "以父之名", "七里香"}
    assert env.call("getPlaylists")["playlists"]["playlist"] == []
    assert time.monotonic() - started < 2
    if failure != "slow":
        assert env.error("getPlaylist", id="am-chart-top-us") == 0


def test_virtual_playlists(env: Env) -> None:
    playlists = {p["id"]: p for p in env.call("getPlaylists", "family")["playlists"]["playlist"]}
    assert {k: v["name"] for k, v in playlists.items()} == {
        "am-chart-top-us": "[榜单] 热门单曲 Top 50 (US)", "am-pl-us-pl.hot-1": "[精选] 今日热门",
    }
    assert all(p["songCount"] == 2 and p["readonly"] and p["duration"] == 446 for p in playlists.values())
    chart = env.call("getPlaylist", "family", id="am-chart-top-us")["playlist"]
    assert [s["id"] for s in chart["entry"]] == [env.track_id("晴天"), "am-song-9002"]
    curated = env.call("getPlaylist", "family", id="am-pl-us-pl.hot-1")["playlist"]
    assert [s["id"] for s in curated["entry"]] == [env.track_id("七里香"), "am-song-9004"]
    assert curated["name"] == "[精选] 今日热门"
    before = len(env.apple.calls)
    env.call("getPlaylists")
    assert len(env.apple.calls) == before  # cached
    assert env.error("getPlaylist", id="am-pl-us-pl.none") == env.error("getPlaylist", id="am-pl-../x") == 70

    # The admin chooses the storefront clients see.
    admin = env.web(ADMIN)
    assert admin.get("/api/settings").json()["settings"]["subsonic_storefront"] == ""
    assert admin.patch("/api/settings", json={"subsonic_storefront": "tw"}).json()["settings"]["subsonic_storefront"] == "TW"
    assert admin.patch("/api/settings", json={"subsonic_storefront": "XX"}).status_code == 400
    assert env.web(MEMBER).patch("/api/settings", json={"subsonic_storefront": "US"}).status_code == 403
    assert "am-chart-top-tw" in {p["id"] for p in env.call("getPlaylists")["playlists"]["playlist"]}


# ---- On-demand engine -------------------------------------------------------


def test_concurrent_requests_share_one_download(env: Env) -> None:
    env.before_download = lambda: time.sleep(0.5)
    barrier = threading.Barrier(4)

    def subsonic(rng: str | None) -> Any:
        barrier.wait()
        return env.raw("stream", id="am-song-9002", headers={"Range": rng} if rng else None)

    def other_edition() -> Any:
        barrier.wait()
        return env.rt.ondemand.resolve_and_fetch_song("9005", user=env.user("admin"))

    env.password("admin")
    with ThreadPoolExecutor(4) as pool:
        streams = [pool.submit(subsonic, r) for r in (None, "bytes=0-", "bytes=100-299")]
        edition = pool.submit(other_edition)
        full, ranged, part = (f.result() for f in streams)
    assert len(env.downloads) == 1  # three streams, plus the same recording under another Apple ID

    track = env.call("getSong", id="am-song-9002")["song"]
    data = (env.rt.cfg.music_dir / track["path"]).read_bytes()
    assert data.startswith(b"fLaC") and edition.result()["id"] == track["id"]
    assert (full.status_code, full.content) == (200, data)
    assert (ranged.status_code, ranged.content) == (206, data)
    assert (part.status_code, part.content, part.headers["content-range"]) == (206, data[100:300], f"bytes 100-299/{len(data)}")

    # Fully tagged and indexed, with cover and synced lyrics; audited and counted against the account's quota.
    assert (track["title"], track["artist"]) == ("稻香", "周杰伦")
    assert track["album"] in ("魔杰座", "精选")  # whichever edition was requested first
    assert env.raw("getCoverArt", id=track["id"]).headers["content-type"] == "image/jpeg"
    assert env.call("getLyricsBySongId", id=track["id"])["lyricsList"]["structuredLyrics"][0]["line"][0] == {"start": 1500, "value": "对这个世界"}
    jobs = env.rt.queue.list_jobs()
    assert [(j["kind"], j["status"], j["payload"]["source"]) for j in jobs] == [("ondemand", "succeeded", "ondemand")]
    assert env.rt.pool.list_accounts()[0]["daily_used"] == 1

    # Now it is a library track everywhere, and playing it again fetches nothing.
    assert env.raw("stream", id="am-song-9002").content == data and len(env.downloads) == 1
    chart = env.call("getPlaylist", id="am-chart-top-us")["playlist"]["entry"]
    assert chart[1]["id"] == track["id"]
    assert [s["id"] for s in env.call("search3", query="稻香")["searchResult3"]["song"]][0] == track["id"]


def test_webui_ondemand_endpoints(env: Env) -> None:
    admin = env.web(ADMIN)
    first = admin.post("/api/apple/ondemand/9004?storefront=US").json()
    assert first["fetched"] is True and first["track"]["title"] == "青花瓷" and first["track"]["quality_tier"] == "LOSSLESS"
    # Lyrics are embedded by default, without a sidecar .lrc, and every reader finds them there.
    assert first["track"]["cover_url"] and first["track"]["has_embedded_lyrics"] and not first["track"]["has_lrc"]
    tid = first["track"]["id"]
    assert not (env.rt.cfg.music_dir / first["track"]["file_path"]).with_suffix(".lrc").exists()
    lyrics = admin.get(f"/api/library/tracks/{tid}/lyrics").json()
    assert lyrics["source"] == "embedded" and "[00:01.50]对这个世界" in lyrics["lyrics"]
    synced = env.call("getLyricsBySongId", id=tid)["lyricsList"]["structuredLyrics"][0]
    assert synced["synced"] is True and synced["line"][0] == {"start": 1500, "value": "对这个世界"}
    assert env.call("getLyrics", artist="周杰伦", title="青花瓷")["lyrics"]["value"].startswith("对这个世界\n")
    again = admin.post("/api/apple/ondemand/9004").json()
    assert again["fetched"] is False and again["track"] == first["track"]

    data = (env.rt.cfg.music_dir / first["track"]["file_path"]).read_bytes()
    direct = admin.get("/api/apple/stream/9004", headers={"Range": "bytes=0-9"})
    assert direct.status_code == 206 and direct.content == data[:10]
    assert admin.get(f"/api/tracks/{first['track']['id']}/stream").content == data
    assert len(env.downloads) == 1
    assert admin.get("/api/apple/stream/9001").status_code == 200  # in the library under its ISRC
    assert len(env.downloads) == 1

    assert admin.post("/api/apple/ondemand/abc").status_code == 400
    assert admin.post("/api/apple/ondemand/404404").status_code == 404
    assert env.error("stream", id="am-song-404404") == 70
    assert TestClient(env.client.app).get("/api/apple/stream/9004").status_code == 401


def test_ondemand_permission(env: Env) -> None:
    member = env.web(MEMBER)
    me = member.get("/api/auth/me").json()["user"]
    assert me["can_ondemand_download"] is me["effective_can_ondemand_download"] is False
    denied = member.post("/api/apple/ondemand/9002")
    assert denied.status_code == 403 and "仅管理员或已授权成员" in denied.json()["error"]["message"]
    assert member.get("/api/apple/stream/9002").status_code == 403
    assert env.error("stream", "family", id="am-song-9002") == env.error("download", "family", id="am-song-9002") == 50
    assert member.get("/api/apple/search", params={"q": "x"}).status_code == 403
    assert env.downloads == []
    # Songs that are in the library, even under another Apple ID, are open to everyone.
    assert env.raw("stream", "family", id="am-song-9001").content.startswith(b"fLaC")

    env.allow_member()
    assert member.get("/api/auth/me").json()["user"]["effective_can_ondemand_download"] is True
    assert member.get("/api/apple/discover").status_code == member.get("/api/apple/search", params={"q": "x"}).status_code == 200
    assert env.raw("stream", "family", id="am-song-9002").content.startswith(b"fLaC")
    assert member.post("/api/jobs/download", json={"items": []}).status_code == 403  # bulk downloads stay with the admin

    env.allow_member(False)
    assert member.post("/api/apple/ondemand/9004").status_code == 403
    admin = env.user("admin")
    assert admin["can_ondemand_download"] is False and admin["effective_can_ondemand_download"] is True


def test_failed_fetch_releases_the_lock(env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps([{"url_contains": "9002", "action": "unavailable"}]), encoding="utf-8")
    monkeypatch.setenv("FAKE_HIRO_RULES", str(rules))
    admin = env.web(ADMIN)
    failed = admin.post("/api/apple/ondemand/9002")
    assert failed.status_code == 502 and failed.json()["error"]["code"] == "fetch_failed"
    assert env.error("stream", id="am-song-9002") == 0
    assert {j["status"] for j in env.rt.queue.list_jobs()} == {"failed"}

    rules.write_text("[]", encoding="utf-8")
    assert admin.post("/api/apple/ondemand/9002").json()["fetched"] is True

    for acc in env.rt.pool.list_accounts():
        env.rt.pool.update_account(acc["id"], enabled=False)
    assert admin.post("/api/apple/ondemand/9004").json()["error"]["code"] == "no_account"


def test_missing_file_is_fetched_again(env: Env) -> None:
    track = env.rt.ondemand.resolve_and_fetch_song("9002", user=env.user("admin"))
    env.call("star", id=track["id"])
    (env.rt.cfg.music_dir / track["file_path"]).unlink()
    again, fetched = env.rt.ondemand.fetch("9002", user=env.user("admin"))
    assert fetched and again["id"] == track["id"] and len(env.downloads) == 2
    assert [s["id"] for s in env.call("getStarred2")["starred2"]["song"]] == [track["id"]]


def test_single_flight_shares_errors_and_recovers() -> None:
    flight, calls, started = SingleFlight(), [], threading.Event()

    def fail() -> None:
        calls.append(1)
        started.set()
        time.sleep(0.2)
        raise OnDemandError("x", "boom", 502)

    with ThreadPoolExecutor(3) as pool:
        leader = pool.submit(flight.run, "k", fail)
        started.wait()
        followers = [pool.submit(flight.run, "k", fail) for _ in range(2)]
        for future in (leader, *followers):
            with pytest.raises(OnDemandError, match="boom"):
                future.result()
    assert len(calls) == 1
    assert flight.run("k", lambda: 42) == 42


# ---- WebUI ------------------------------------------------------------------


def test_webui_uses_full_playback_instead_of_previews() -> None:
    app, player, html = ((ROOT / "frontend" / f).read_text(encoding="utf-8") for f in ("app.js", "player.js", "index.html"))
    for source in (app, player, html):
        assert not re.search(r"preview_url|previewUrl|playPreview|previewAudio|isPreview|试听|30\s?s\b", source)
    assert "/api/apple/ondemand/" in app and "player.playNow(res.track)" in app
    assert "正在获取无损音频并入库…" in app and "仅管理员或已授权成员可点播库外歌曲" in app
    assert "允许库外点播入库" in app and "can_ondemand_download: allowed" in app
    assert 'id="cfgSubsonicSf"' in app and 'subsonic_storefront: $("cfgSubsonicSf").value' in app
    for element in ("subServer", "subServerCopy", "subUser", "subUserCopy", "subPass", "subPassToggle", "subPassCopy", "subReset"):
        assert f'id="{element}"' in html and f'"{element}"' in app
    assert "OpenSubsonic / Arpeggi 客户端接入" in html


# ---- Hardening (R1 review advisories) ---------------------------------------


def test_password_change_and_reset_revoke_subsonic_credentials(env: Env) -> None:
    member_user = env.user("family")
    # Member starts synced; switching to a dedicated password and then having admin reset replaces it with the new web password.
    dedicated_pass = env.rt.auth.reset_subsonic_credential(member_user["id"])["password"]
    assert dedicated_pass and env.rt.auth.authenticate_subsonic("family", password=dedicated_pass) is not None

    # Admin password reset for a member invalidates the old dedicated password and makes the new password work immediately.
    env.rt.auth.update_user_admin(member_user["id"], reset_password="new-member-pass-1")
    assert env.rt.auth.authenticate_subsonic("family", password=dedicated_pass) is None
    assert env.rt.auth.authenticate_subsonic("family", password="new-member-pass-1") is not None

    # Switching back to a dedicated password and changing own web password revokes that dedicated password.
    second_pass = env.rt.auth.reset_subsonic_credential(member_user["id"])["password"]
    assert second_pass != dedicated_pass
    assert env.rt.auth.authenticate_subsonic("family", password=second_pass) is not None
    env.rt.auth.update_self(member_user["id"], current_password="new-member-pass-1", new_password="new-member-pass-2")
    assert env.rt.auth.authenticate_subsonic("family", password=second_pass) is None

    # Admin password reset for another unsynced admin still revokes the old dedicated password and does NOT store plaintext.
    admin2 = env.rt.auth.create_user("boss2", "boss2-pass-1", role="admin")
    admin2_sub = env.rt.auth.get_or_create_subsonic_credential(admin2["id"])["password"]
    assert admin2_sub and env.rt.auth.authenticate_subsonic("boss2", password=admin2_sub) is not None
    env.rt.auth.update_user_admin(admin2["id"], reset_password="boss2-pass-2")
    assert env.rt.auth.authenticate_subsonic("boss2", password=admin2_sub) is None
    assert env.rt.auth.authenticate_subsonic("boss2", password="boss2-pass-2") is None


def test_head_on_unowned_virtual_song_does_not_trigger_download(env: Env) -> None:
    auth_params = {"u": "admin", "p": env.password("admin"), "v": "1.16.1", "c": "Arpeggi", "f": "json"}
    resp = env.client.head("/rest/stream", params={**auth_params, "id": "am-song-9002"})
    assert resp.status_code == 404
    assert env.downloads == []

    # Already-owned song (matched via ISRC/local library) still answers HEAD 200 without downloading
    owned_head = env.client.head("/rest/stream", params={**auth_params, "id": "am-song-9001"})
    assert owned_head.status_code == 200
    assert env.downloads == []


def test_fetch_async_fast_path_bypasses_download_executor(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("download executor should not be used for local hits or forbidden checks")

    monkeypatch.setattr(env.rt.ondemand._executor, "submit", _boom)

    # Local hit succeeds without touching _executor
    local_resp = env.raw("stream", "admin", id="am-song-9001")
    assert local_resp.status_code == 200 and local_resp.content.startswith(b"fLaC")

    # Unauthorized member is rejected without touching _executor
    assert env.error("stream", "family", id="am-song-9002") == 50
    assert env.downloads == []
