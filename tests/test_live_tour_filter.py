"""Tests for live/tour non-studio filtering, subscription sync backfill, and audit matching symmetry."""

from __future__ import annotations

import json
import re
import subprocess
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.config import AuretoneConfig
from backend.pipeline.audio import write_tags_and_cover
from backend.pipeline.filters import NON_STUDIO_WORDS, is_non_studio, normalize_title

STUDIO_FALSE_SAMPLES = [
    # Required samples
    "Alive",
    "ALIVE",
    "ALIVE -MONSTER EDITION-",
    "Special Edition 'Still Alive'",
    "빅뱅 미니앨범 5집 'ALIVE' - EP",
    "Intro (Alive)",
    "Stayin' Alive",
    "Olive",
    "Deliver",
    "Livin' on a Prayer",
    "Tour de France",
    "Tourist",
    "Detour",
    "Grand Tour",
    "MADE",
    "THE BEST OF BIGBANG 2006-2014",
    # Additional boundary / tour / accented Latin samples
    "Tour",
    "On Tour",
    "Contour",
    "Tourniquet",
    "Kalashnikov",
    "Álive",
    "Olivé",
    "Concerted",
    "Concerto",
    "ツアー",
    "グランドツアー",
    # R1 review samples: studio titles with tour / year / remaster / non-venue "in"
    "Tour in My Head",
    "Magical Mystery Tour",
    "Magical Mystery Tour in Stereo",
    "Magical Mystery Tour (Remastered in 2009)",
    "Magical Mystery Tour (2009 Remaster)",
    "1967 Magical Mystery Tour",
    "Tour de France (Remastered in 2009)",
    "Tour de France (2009 Remaster)",
    "2009 Remaster - Tour de France",
    "2003 Tour de France",
    "Tour de France 2003",
    "Tour de France (Final Mix)",
    "Tour de France in Paris",
    "Tour of Duty (Final Cut)",
    "Tour of Japan",
    "Grand Tour in Blue",
    "The Grand Tour (In Memory)",
    "1999 Grand Tour",
    "Tour (2009 Remaster)",
    "Tour (2009) Remaster",
    # Catalog audit samples: Tour Edition/Version and bare leading "<venue/scale> Tour" without year
    "In a World Like This (Deluxe World Tour Edition)",
    "Album (Japan Tour Version)",
    "アルバム (ワールドツアー版)",
    "World Tour",
    "WORLD TOUR - EP",
    "World Tour (feat. Nelly B) - Single",
    "World Tour (Radio Edit) - Single",
    "World Tour!",
    "DOME TOUR",
    "•world tour•",
]

NON_STUDIO_TRUE_SAMPLES = [
    # Required samples
    "Bigbang+Live.Tracks - EP",
    "2014 BIGBANG +α IN SEOUL (Live)",
    "2012 BIGBANG Live Concert: Alive Tour in Seoul",
    "2013 BIGBANG Alive Galaxy Tour - The Final In Seoul",
    "BIGBANG10 THE CONCERT : 0.TO.10 -THE FINAL-",
    "BIGBANG ALIVE TOUR 2012 IN JAPAN SPECIAL FINAL IN DOME -TOKYO DOME 2012.12.5-",
    "BIGBANG JAPAN DOME TOUR 2013~2014",
    'BIGBANG JAPAN DOME TOUR 2014~2015 "X"',
    "BIGBANG WORLD TOUR 2015~2016 [MADE] IN JAPAN",
    "BIGBANG JAPAN DOME TOUR 2017 -LAST DANCE-",
    "2016 BIGBANG WORLD TOUR [MADE] FINAL IN SEOUL LIVE",
    "BLUE -BIGBANG JAPAN DOME TOUR 2013~2014-",
    "SOBER [BIGBANG JAPAN DOME TOUR 2017 -LAST DANCE-]",
    "晴天 (Live)",
    "晴天Live版",
    "ＬＩＶＥ",
    "周杰伦2013魔天伦世界巡回演唱会",
    "轨迹 (Kala)",
    # R1 & catalog audit samples: explicit tour recordings
    "Speak Now World Tour",
    "reputation Stadium Tour",
    "WORLD TOUR 2015",
    "ARENA TOUR 2018",
    "Final Tour 2015",
    'TWICE DOME TOUR 2019 "#Dreamday"',
    "Alive Galaxy Tour - The Final In Seoul",
    "BIGBANG ALIVE TOUR 2012 IN JAPAN SPECIAL FINAL IN DOME",
    "=LOVE 全国ツアー「全部、内緒。」～横浜アリーナ～",
    "NEWS DOME TOUR 2018-2019 EPCOTIA -ENCORE-",
    "AAA DOME TOUR 15th ANNIVERSARY",
    "iKON JAPAN DOME TOUR 2017",
    "D-LITE JAPAN DOME TOUR 2017 ~D-Day~",
    # Additional plural / digit boundary / tour & Japanese ツアー combinations
    "Concerts in Tokyo",
    "2024Live",
    "Live2024",
    "BIGBANG Arena Tour",
    "BIGBANG Stadium Tour",
    "BIGBANG Hall Tour",
    "BIGBANG Asia Tour",
    "BIGBANG Japan Tour",
    "Alive Tour in Seoul",
    "Alive Tour - The Final",
    "嵐 ワールドツアー",
    "嵐 ドームツアー",
    "嵐 アリーナツアー",
    "乃木坂46 全国ツアー",
    "嵐 ライブツアー",
    "ツアー2015",
    "ツアー2018",
    "ツアーファイナル",
    "ツアー in 東京",
    "BIGBANG WORLDツアー",
]


@pytest.mark.parametrize("sample", STUDIO_FALSE_SAMPLES)
def test_is_non_studio_false_samples(sample: str) -> None:
    assert is_non_studio(sample) is False
    assert is_non_studio(normalize_title(sample)) is False


@pytest.mark.parametrize("sample", NON_STUDIO_TRUE_SAMPLES)
def test_is_non_studio_true_samples(sample: str) -> None:
    assert is_non_studio(sample) is True
    assert is_non_studio(normalize_title(sample)) is True


@pytest.mark.parametrize(
    "sample",
    [
        "ＬＩＶＥ",
        "晴天（ＬＩＶＥ）",
        "BIGBANG ALIVE TOUR 【2012】",
        "ALIVE -MONSTER EDITION-",
        "BLUE -BIGBANG JAPAN DOME TOUR 2013~2014-",
        "Tour de France",
    ],
)
def test_is_non_studio_matches_normalized_form(sample: str) -> None:
    assert is_non_studio(sample) == is_non_studio(normalize_title(sample))


class FakeBigbangCatalogAmp:
    """Fake Apple Music catalog serving BIGBANG studio (ALIVE, MADE) and live tour (DOME TOUR) albums."""

    def __init__(self) -> None:
        self.album_track_fetches: list[str] = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def _handler(self):
        parent = self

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
                if p == "/v1/catalog/us/artists/205367461":
                    return self._json(
                        200,
                        {"data": [{"id": "205367461", "attributes": {"name": "BIGBANG", "genreNames": ["K-Pop"]}}]},
                    )
                if p == "/v1/catalog/us/artists/205367461/albums":
                    return self._json(
                        200,
                        {
                            "data": [
                                {
                                    "id": "2001",
                                    "attributes": {
                                        "name": "ALIVE",
                                        "artistName": "BIGBANG",
                                        "releaseDate": "2012-02-29",
                                        "isSingle": False,
                                        "isCompilation": False,
                                    },
                                },
                                {
                                    "id": "2002",
                                    "attributes": {
                                        "name": "MADE",
                                        "artistName": "BIGBANG",
                                        "releaseDate": "2016-12-12",
                                        "isSingle": False,
                                        "isCompilation": False,
                                    },
                                },
                                {
                                    "id": "2003",
                                    "attributes": {
                                        "name": "BIGBANG JAPAN DOME TOUR 2013~2014",
                                        "artistName": "BIGBANG",
                                        "releaseDate": "2014-03-19",
                                        "isSingle": False,
                                        "isCompilation": False,
                                    },
                                },
                            ]
                        },
                    )
                if p == "/v1/catalog/us/albums/2001/tracks":
                    parent.album_track_fetches.append("2001")
                    return self._json(
                        200,
                        {
                            "data": [
                                {
                                    "id": "6001",
                                    "attributes": {
                                        "name": "Intro (Alive)",
                                        "artistName": "BIGBANG",
                                        "albumName": "ALIVE",
                                        "isrc": "KRA401200001",
                                        "trackNumber": 1,
                                        "durationInMillis": 48000,
                                        "url": "https://music.apple.com/us/album/alive/2001?i=6001",
                                    },
                                },
                                {
                                    "id": "6002",
                                    "attributes": {
                                        "name": "BLUE",
                                        "artistName": "BIGBANG",
                                        "albumName": "ALIVE",
                                        "isrc": "KRA401200002",
                                        "trackNumber": 2,
                                        "durationInMillis": 234000,
                                        "url": "https://music.apple.com/us/album/alive/2001?i=6002",
                                    },
                                },
                                {
                                    "id": "6003",
                                    "attributes": {
                                        "name": "Still Alive",
                                        "artistName": "BIGBANG",
                                        "albumName": "ALIVE",
                                        "isrc": "KRA401200003",
                                        "trackNumber": 3,
                                        "durationInMillis": 198000,
                                        "url": "https://music.apple.com/us/album/alive/2001?i=6003",
                                    },
                                },
                                {
                                    "id": "6004",
                                    "attributes": {
                                        "name": "BLUE -BIGBANG JAPAN DOME TOUR 2013~2014-",
                                        "artistName": "BIGBANG",
                                        "albumName": "ALIVE",
                                        "isrc": "KRA401400099",
                                        "trackNumber": 4,
                                        "durationInMillis": 250000,
                                        "url": "https://music.apple.com/us/album/alive/2001?i=6004",
                                    },
                                },
                            ]
                        },
                    )
                if p == "/v1/catalog/us/albums/2002/tracks":
                    parent.album_track_fetches.append("2002")
                    return self._json(
                        200,
                        {
                            "data": [
                                {
                                    "id": "6011",
                                    "attributes": {
                                        "name": "LOSER",
                                        "artistName": "BIGBANG",
                                        "albumName": "MADE",
                                        "isrc": "KRA401500001",
                                        "trackNumber": 1,
                                        "durationInMillis": 219000,
                                        "url": "https://music.apple.com/us/album/made/2002?i=6011",
                                    },
                                },
                                {
                                    "id": "6012",
                                    "attributes": {
                                        "name": "BAE BAE",
                                        "artistName": "BIGBANG",
                                        "albumName": "MADE",
                                        "isrc": "KRA401500002",
                                        "trackNumber": 2,
                                        "durationInMillis": 169000,
                                        "url": "https://music.apple.com/us/album/made/2002?i=6012",
                                    },
                                },
                            ]
                        },
                    )
                if p == "/v1/catalog/us/albums/2003/tracks":
                    parent.album_track_fetches.append("2003")
                    return self._json(
                        200,
                        {
                            "data": [
                                {
                                    "id": "6021",
                                    "attributes": {
                                        "name": "FANTASTIC BABY",
                                        "artistName": "BIGBANG",
                                        "albumName": "BIGBANG JAPAN DOME TOUR 2013~2014",
                                        "isrc": "JPB011400001",
                                        "trackNumber": 1,
                                        "durationInMillis": 232000,
                                        "url": "https://music.apple.com/us/album/dome/2003?i=6021",
                                    },
                                },
                            ]
                        },
                    )
                self._json(404, {"error": "not found"})

        return Handler

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


def _old_buggy_is_non_studio(text: str) -> bool:
    old_live = ("live", "演唱会", "演唱會", "concert", "巡演", "unplugged", "不插电", "不插電")
    low = (text or "").lower()
    return (
        any(w in low for w in old_live)
        or any(w in low for w in NON_STUDIO_WORDS)
        or bool(re.search(r"(?<![a-z])kala(?![a-z])", low))
    )


def test_subscription_sync_keeps_alive_and_skips_dome_tour(tmp_path: Path) -> None:
    amp = FakeBigbangCatalogAmp()
    try:
        cfg = AuretoneConfig(
            data_dir=tmp_path / "data",
            music_dir=tmp_path / "music",
            admin_user="admin",
            admin_password="admin-password",
            amp_api_base=amp.base,
            amp_token_override="fake-jwt",
            start_worker=False,
        )
        with TestClient(create_app(cfg)) as client:
            assert client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
            res = client.post(
                "/api/subscriptions",
                json={"artist_id": "205367461", "name": "BIGBANG", "preferred_storefront": "US"},
            )
            assert res.status_code == 200, res.text
            sub = res.json()["subscription"]
            assert sub["pending"] == 5

            rt = client.app.state.rt
            with rt.db.read() as conn:
                synced = {r[0] for r in conn.execute("SELECT album_id FROM synced_albums WHERE artist_id = '205367461'").fetchall()}
                pending = {
                    (r["album"], r["title"])
                    for r in conn.execute(
                        "SELECT album, title FROM subscription_items WHERE artist_id = '205367461' AND state = 'pending'"
                    ).fetchall()
                }
                skipped = {
                    (r["album"], r["title"])
                    for r in conn.execute(
                        "SELECT album, title FROM subscription_items WHERE artist_id = '205367461' AND state = 'skipped'"
                    ).fetchall()
                }
            # All albums are recorded; studio ALIVE & MADE tracks are pending, DOME TOUR tracks are recorded as skipped(live).
            assert synced == {"2001", "2002", "2003"}
            assert pending == {
                ("ALIVE", "Intro (Alive)"),
                ("ALIVE", "BLUE"),
                ("ALIVE", "Still Alive"),
                ("MADE", "LOSER"),
                ("MADE", "BAE BAE"),
            }
            assert skipped == {
                ("ALIVE", "BLUE -BIGBANG JAPAN DOME TOUR 2013~2014-"),
                ("BIGBANG JAPAN DOME TOUR 2013~2014", "FANTASTIC BABY"),
            }
            assert sub["filtered_counts"]["live"] == 2
    finally:
        amp.close()


def test_subscription_resync_without_force_backfills_previously_filtered_alive(
    tmp_path: Path,
) -> None:
    amp = FakeBigbangCatalogAmp()
    try:
        cfg = AuretoneConfig(
            data_dir=tmp_path / "data",
            music_dir=tmp_path / "music",
            admin_user="admin",
            admin_password="admin-password",
            amp_api_base=amp.base,
            amp_token_override="fake-jwt",
            start_worker=False,
        )
        with TestClient(create_app(cfg)) as client:
            rt = client.app.state.rt
            assert client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200

            # 1) Simulate a pre-upgrade subscription where ALIVE was skipped under the old substring bug
            #    while MADE (2002) and DOME TOUR (2003) were already in synced_albums (synced_version=0).
            client.post(
                "/api/subscriptions",
                json={"artist_id": "205367461", "name": "BIGBANG", "preferred_storefront": "US", "sync_now": False},
            )
            with rt.db.write() as conn:
                conn.execute("UPDATE subscriptions SET catalog_version = 0 WHERE artist_id = '205367461'")
                conn.execute(
                    "INSERT INTO synced_albums (artist_id, album_id, synced_at, synced_version) VALUES "
                    "('205367461', '2002', 100, 0), ('205367461', '2003', 100, 0)"
                )
                conn.execute(
                    """
                    INSERT INTO subscription_items (
                        ref_id, artist_id, apple_song_id, isrc, title, artist, album, album_id,
                        state, created_at, updated_at
                    ) VALUES
                        ('am:US:6011', '205367461', '6011', 'KRA401500001', 'LOSER', 'BIGBANG', 'MADE', '2002', 'pending', 100, 100),
                        ('am:US:6012', '205367461', '6012', 'KRA401500002', 'BAE BAE', 'BIGBANG', 'MADE', '2002', 'pending', 100, 100),
                        ('am:US:6021', '205367461', '6021', 'JPB011400001', 'FANTASTIC BABY', 'BIGBANG', 'BIGBANG JAPAN DOME TOUR 2013~2014', '2003', 'pending', 100, 100)
                    """
                )

            # 2) Run normal sync (force=False): catalog_version=0 triggers backfill so ALIVE is fetched
            #    without creating duplicates, and DOME TOUR is reconciled to skipped.
            amp.album_track_fetches.clear()
            res = rt.subs.sync_subscription("205367461", force=False)
            assert res["pending"] == 5
            assert set(amp.album_track_fetches) == {"2001", "2002", "2003"}

            with rt.db.read() as conn:
                rows = conn.execute(
                    "SELECT album, title, state FROM subscription_items WHERE artist_id = '205367461'"
                ).fetchall()
            by_state: dict[str, set[tuple[str, str]]] = {}
            for r in rows:
                by_state.setdefault(str(r["state"]), set()).add((str(r["album"]), str(r["title"])))

            assert by_state["pending"] == {
                ("ALIVE", "Intro (Alive)"),
                ("ALIVE", "BLUE"),
                ("ALIVE", "Still Alive"),
                ("MADE", "LOSER"),
                ("MADE", "BAE BAE"),
            }
            assert by_state["skipped"] == {
                ("ALIVE", "BLUE -BIGBANG JAPAN DOME TOUR 2013~2014-"),
                ("BIGBANG JAPAN DOME TOUR 2013~2014", "FANTASTIC BABY"),
            }
    finally:
        amp.close()


def _make_plain_flac(dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=44100:duration=0.25",
            "-c:a",
            "flac",
            str(dst),
        ],
        check=True,
    )


def _catalog_song(song_id: str, title: str, *, artist: str = "BIGBANG", album: str = "ALIVE", duration_ms: int = 200_000) -> dict:
    return {
        "apple_song_id": song_id,
        "title": title,
        "artist": artist,
        "album": album,
        "isrc": f"ISRC{song_id}",
        "genre": "K-Pop",
        "release_date": "2012-02-29",
        "track_no": 1,
        "disc_no": 1,
        "duration_ms": duration_ms,
        "audio_traits": ["lossless"],
        "has_lyrics": True,
        "cover_url": "",
    }


def test_audit_matching_symmetry_for_alive_and_tour_recordings(tmp_path: Path) -> None:
    music = tmp_path / "music"
    tracks_to_seed = [
        ("alive.flac", "Alive", "BIGBANG", "ALIVE"),
        ("blue.flac", "BLUE", "BIGBANG", "ALIVE"),
        ("live_fw.flac", "晴天 (ＬＩＶＥ)", "周杰伦", "2004无与伦比演唱会"),
    ]
    for fname, title, artist, album in tracks_to_seed:
        p = music / fname
        _make_plain_flac(p)
        write_tags_and_cover(p, meta={"title": title, "artists": [artist], "album": album, "album_artist": artist})

    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=music,
        admin_user="admin",
        admin_password="admin-password",
        start_worker=False,
    )
    with TestClient(create_app(cfg)) as client:
        assert client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
        assert client.post("/api/library/scan").json()["scan"]["added_or_updated"] == 3
        by_title = {t["title"]: t["id"] for t in client.get("/api/library/tracks").json()["items"]}
        audit = client.app.state.rt.audit

        # 1) _lookup_catalog_for_track symmetry (audit.py ~line 713)
        def lookup(local_title: str, cand_title: str, *, artist: str = "BIGBANG") -> str | None:
            audit.amp.search_songs = lambda *_a, **_k: [_catalog_song("1", cand_title, artist=artist)]
            tags = {
                "title": local_title,
                "artist": artist,
                "album_artist": artist,
                "album": "ALIVE",
                "isrc": "",
                "apple_song_id": "",
                "duration_ms": 200_000,
            }
            found = audit._lookup_catalog_for_track(tags, "US", "zh")
            return found["apple_song_id"] if found else None

        # Studio "Alive" must never cross-match live/tour variants, in either direction
        assert lookup("Alive", "Alive (from 2012 Live Concert)") is None
        assert lookup("Alive (from 2012 Live Concert)", "Alive") is None
        assert lookup("Alive", "Alive (from BIGBANG WORLD TOUR 2015)") is None
        assert lookup("Alive (from BIGBANG WORLD TOUR 2015)", "Alive") is None
        assert lookup("Alive", "Alive (feat. GD)") == "1"
        assert lookup("Alive (feat. GD)", "Alive") == "1"

        # Studio "BLUE" must never cross-match DOME TOUR variants, in either direction
        assert lookup("BLUE", "BLUE (from BIGBANG JAPAN DOME TOUR 2013~2014)") is None
        assert lookup("BLUE (from BIGBANG JAPAN DOME TOUR 2013~2014)", "BLUE") is None
        assert lookup("BLUE", "BLUE") == "1"

        # Full-width Live vs ASCII Live must match symmetrically, and never match studio
        assert lookup("晴天 (ＬＩＶＥ)", "晴天 (Live)", artist="周杰伦") == "1"
        assert lookup("晴天 (Live)", "晴天 (ＬＩＶＥ)", artist="周杰伦") == "1"
        assert lookup("晴天 (ＬＩＶＥ)", "晴天", artist="周杰伦") is None
        assert lookup("晴天", "晴天 (ＬＩＶＥ)", artist="周杰伦") is None

        # 2) match_apple_upgrades symmetry (audit.py ~line 472)
        audit.amp.search_songs = lambda *_a, **_k: [
            _catalog_song("10", "Alive (from 2012 Live Concert)", duration_ms=250),
            _catalog_song("11", "Alive (from BIGBANG WORLD TOUR 2015)", duration_ms=250),
        ]
        res_alive_reject = audit.match_apple_upgrades([by_title["Alive"]], storefront="US")
        assert len(res_alive_reject) == 1 and res_alive_reject[0]["matched"] is False

        audit.amp.search_songs = lambda *_a, **_k: [
            _catalog_song("12", "Alive (feat. GD)", duration_ms=250),
        ]
        res_alive_ok = audit.match_apple_upgrades([by_title["Alive"]], storefront="US")
        assert res_alive_ok[0]["matched"] is True and res_alive_ok[0]["match_by"] == "search_strict"

        audit.amp.search_songs = lambda *_a, **_k: [
            _catalog_song("20", "BLUE (from BIGBANG JAPAN DOME TOUR 2013~2014)", duration_ms=250),
        ]
        res_blue_reject = audit.match_apple_upgrades([by_title["BLUE"]], storefront="US")
        assert res_blue_reject[0]["matched"] is False

        audit.amp.search_songs = lambda *_a, **_k: [
            _catalog_song("30", "晴天", artist="周杰伦", duration_ms=250),
        ]
        res_live_reject = audit.match_apple_upgrades([by_title["晴天 (ＬＩＶＥ)"]], storefront="US")
        assert res_live_reject[0]["matched"] is False

        audit.amp.search_songs = lambda *_a, **_k: [
            _catalog_song("31", "晴天 (Live)", artist="周杰伦", duration_ms=250),
        ]
        res_live_ok = audit.match_apple_upgrades([by_title["晴天 (ＬＩＶＥ)"]], storefront="US")
        assert res_live_ok[0]["matched"] is True and res_live_ok[0]["match_by"] == "search_exact"
