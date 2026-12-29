"""Tests for pypinyin-powered initials & full-pinyin search across WebUI and OpenSubsonic endpoints."""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path
from urllib.parse import quote

from fastapi.testclient import TestClient

from backend.app import create_app
from backend.config import AuretoneConfig
from backend.pipeline.audio import write_tags_and_cover
from backend.pipeline.pinyin_search import parse_search_query, pinyin_keys, score_entity_search, track_secondary_fields


def _make_flac(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=0.2",
            "-c:a", "flac", str(path),
        ],
        check=True,
    )


def _add_tagged_song(
    music_dir: Path,
    rel: str,
    *,
    title: str,
    artist: str,
    album: str,
    album_artist: str = "",
) -> Path:
    p = music_dir / rel
    _make_flac(p)
    write_tags_and_cover(
        p,
        meta={
            "title": title,
            "artists": [a.strip() for a in artist.split(";") if a.strip()],
            "album": album,
            "album_artist": album_artist or artist.split(";")[0].strip(),
        },
    )
    return p


def test_pinyin_keys_mixed_alnum_phrase_disambiguation_and_polyphones() -> None:
    qhc = pinyin_keys("青花瓷")
    assert qhc.initials == "qhc"
    assert qhc.full == "qinghuaci"

    # Mixed English + Chinese + digits (aligned with PodSuite-dev _pinyin_keys)
    mixed = pinyin_keys("iOS播客2")
    assert mixed.initials == "iosbk2"
    assert mixed.full == "iosboke2"

    # Word-level disambiguation + heteronym initial fallback (单依纯 -> both syc and dyc)
    syc = pinyin_keys("单依纯")
    assert {"syc", "dyc"} <= set(syc.all_initials)

    cxs = pinyin_keys("长相思")
    assert {"cxs", "zxs"} <= set(cxs.all_initials)

    # Traditional Chinese characters work out of the box
    trad = pinyin_keys("陳奕迅")
    assert trad.initials == "cyx"
    assert trad.full == "chenyixun"


def test_webui_and_subsonic_pinyin_search_ime_separators_and_counts(tmp_path: Path) -> None:
    music = tmp_path / "music"
    _add_tagged_song(music, "Z/周杰伦/我很忙/周杰伦 - 青花瓷.flac", title="青花瓷", artist="周杰伦", album="我很忙")
    _add_tagged_song(music, "Z/周杰伦/合辑/周杰伦 - 青花瓷外传.flac", title="青花瓷外传", artist="周杰伦", album="最新特辑")
    _add_tagged_song(music, "Z/周杰伦/单曲/周杰伦 - 说好不哭.flac", title="说好不哭", artist="周杰伦; 五月天阿信", album="说好不哭", album_artist="周杰伦")
    _add_tagged_song(music, "Z/周杰伦/七里香/周杰伦 - 七里香.flac", title="七里香", artist="周杰伦", album="七里香")
    _add_tagged_song(music, "M/莫文蔚/回蔚/莫文蔚 - 爱情.flac", title="爱情", artist="莫文蔚", album="回蔚")
    _add_tagged_song(music, "S/单依纯/勇敢额度/单依纯 - 续写.flac", title="续写", artist="单依纯", album="勇敢额度")
    _add_tagged_song(music, "C/陳奕迅/認了吧/陳奕迅 - 富士山下.flac", title="富士山下", artist="陳奕迅", album="認了吧")
    _add_tagged_song(music, "O/Oasis/WTSMG/Oasis - Don't Look Back in Anger.flac", title="Don't Look Back in Anger", artist="Oasis", album="Morning Glory")

    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=music,
        admin_user="admin",
        admin_password="admin-password",
        amp_api_base="http://127.0.0.1:9",  # offline catalog so Subsonic tests pure local hits quickly
        amp_token_override="fake-jwt",
        start_worker=False,
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
        assert client.post("/api/library/scan").json()["scan"]["added_or_updated"] == 8

        # 1) Exact initials ("qhc") outrank longer prefix matches ("青花瓷外传" -> qhcwz), across all IME styles
        for q in ("qhc", "QHC", "q'h'c", "q h c", "qinghuaci", "qing'hua'ci", "qing hua ci", "青花瓷"):
            items = client.get(f"/api/library/tracks?q={quote(q)}").json()["items"]
            assert items and items[0]["title"] == "青花瓷", f"failed for query={q!r}: {items}"

        # 2) Multi-term cross-field query, including Chinese + space-separated IME pinyin ("周杰伦 q h c")
        for q in ("zjl qhc", "周杰伦 qhc", "周杰伦 q h c", "zhoujielun qlx"):
            items = client.get(f"/api/library/tracks?q={quote(q)}").json()["items"]
            assert items and items[0]["artist"].startswith("周杰伦")
            if "qhc" in q or "q h c" in q:
                assert items[0]["title"] == "青花瓷"

        # 2b) Secondary co-artist ("周杰伦; 五月天阿信") matches single-letter 'w' and prefix 'wyt'
        co_w = [t["title"] for t in client.get("/api/library/tracks?q=w").json()["items"]]
        assert "说好不哭" in co_w
        co_wyt = [t["title"] for t in client.get("/api/library/tracks?q=wytax").json()["items"]]
        assert co_wyt == ["说好不哭"]

        # 2c) Wildcard characters '%' and '_' are properly escaped and do not match the whole library
        assert client.get(f"/api/library/tracks?q={quote('100%')}").json()["total"] == 0

        # 3) Single-letter query ("q") matches tracks starting with 'q' (青花瓷, 七里香) and NEVER floods with 爱情 (aiqing)
        q_single = [t["title"] for t in client.get("/api/library/tracks?q=q").json()["items"]]
        assert {"青花瓷", "七里香"} <= set(q_single)
        assert "爱情" not in q_single

        # 4) Polyphone artist search & intact aggregate track_count (周杰伦 must keep full track_count == 4!)
        zjl_artists = client.get("/api/library/artists?q=zjl").json()["items"]
        assert len(zjl_artists) == 1
        assert zjl_artists[0]["name"] == "周杰伦"
        assert zjl_artists[0]["track_count"] == 4
        assert zjl_artists[0]["album_count"] == 4

        for q in ("syc", "dyc", "shanyichun"):
            ar = client.get(f"/api/library/artists?q={q}").json()["items"]
            assert len(ar) == 1 and ar[0]["name"] == "单依纯"

        # 5) Album pinyin search & Traditional Chinese artist/song search + English apostrophe tolerance
        whm_albums = client.get("/api/library/albums?q=whm").json()["items"]
        assert len(whm_albums) == 1 and whm_albums[0]["album"] == "我很忙"

        fssx = client.get("/api/library/tracks?q=fssx").json()["items"]
        assert len(fssx) == 1 and fssx[0]["title"] == "富士山下"
        cyx = client.get("/api/library/tracks?q=cyx").json()["items"]
        assert len(cyx) == 1 and cyx[0]["artist"] == "陳奕迅"

        for q in ("don't", "dont"):
            oasis = client.get(f"/api/library/tracks?q={quote(q)}").json()["items"]
            assert len(oasis) == 1 and "Don't Look Back" in oasis[0]["title"]

        # 6) Tag edit updates search_pinyin immediately
        qlx_id = client.get("/api/library/tracks?q=qlx").json()["items"][0]["id"]
        assert client.patch(f"/api/library/tracks/{qlx_id}", json={"title": "花海"}).status_code == 200
        assert client.get("/api/library/tracks?q=hh").json()["items"][0]["title"] == "花海"

        # 7) OpenSubsonic search2 & search3 also support pinyin initials, IME apostrophes, and polyphones!
        sub_cred = client.post("/api/me/subsonic/reset").json()["credential"]
        sub_pw = sub_cred["password"]

        def sub_search(endpoint: str, query: str) -> dict:
            resp = client.get(
                f"/rest/{endpoint}",
                params={"u": "admin", "p": sub_pw, "v": "1.16.1", "c": "pytest", "f": "json", "query": query},
            )
            assert resp.status_code == 200
            return resp.json()["subsonic-response"]

        s3_qhc = sub_search("search3", "q'h'c")["searchResult3"]
        assert s3_qhc["song"] and s3_qhc["song"][0]["title"] == "青花瓷"

        s3_dyc = sub_search("search3", "dyc")["searchResult3"]
        assert s3_dyc["artist"] and s3_dyc["artist"][0]["name"] == "单依纯"
        assert s3_dyc["song"] and s3_dyc["song"][0]["title"] == "续写"

        s2_whm = sub_search("search2", "whm")["searchResult2"]
        assert s2_whm["album"] and s2_whm["album"][0]["name"] == "我很忙"


def _ranked_titles(query: str, songs: list[tuple[str, str, str]]) -> list[str]:
    parsed = parse_search_query(query)
    scored = [
        (rank, title)
        for title, artist, album in songs
        if (rank := score_entity_search(title, track_secondary_fields(artist, album, artist), parsed)) is not None
    ]
    scored.sort(key=lambda pair: pair[0])
    return [title for _, title in scored]


def test_artist_name_outranks_titles_whose_pinyin_only_contains_the_letters() -> None:
    songs = [
        ("秋", "甲", "专辑"),  # qiu
        ("流", "甲", "专辑"),  # liu
        ("Ordinary", "Darius", "Album"),  # "iu" only inside a word
        ("Through the Night Sky", "IU; SUGA", "Palette"),
        ("生", "乙", "专辑"),  # sheng
        ("蛇", "乙", "专辑"),  # she (whole title)
        ("热带雨林之歌", "S.H.E", "青春株式会社"),
        ("青花瓷", "周杰伦", "我很忙"),
        ("青花瓷外传", "周杰伦", "最新特辑"),
        ("夜曲", "青花瓷", "同名歌手"),  # an artist called qhc must not beat the song itself
        ("Shake It Off", "Taylor Swift", "1989"),
    ]
    # Literal artist name first; a partial-word hit ranks below the pinyin titles but is still found
    iu = _ranked_titles("iu", songs)
    assert iu[0] == "Through the Night Sky"
    assert set(iu[1:3]) == {"秋", "流"} and iu[-1] == "Ordinary"

    # Artist written with separators is matched through its initials
    she = _ranked_titles("she", songs)
    assert she[0] == "热带雨林之歌"
    assert she.index("蛇") < she.index("生")

    # Song title initials keep the top spot, and typing the whole artist name in pinyin lists that artist's songs
    assert _ranked_titles("qhc", songs) == ["青花瓷", "夜曲", "青花瓷外传"]
    assert _ranked_titles("zhoujielun", songs) == ["青花瓷", "青花瓷外传"]
    assert _ranked_titles("swift", songs) == ["Shake It Off"]

    # A longer English word in the album name must not push down a title that really reads "wo"
    words = [("Soda Pop", "Saja Boys", "World Tour"), ("我", "五月天", "专辑"), ("蜗牛", "周杰伦", "专辑")]
    assert _ranked_titles("wo", words) == ["我", "蜗牛", "Soda Pop"]

    # A single letter still means "titles starting with it", not "any artist name containing it"
    singles = [("Ordinary", "Queen", "Jazz"), ("七里香", "周杰伦", "七里香")]
    assert _ranked_titles("q", singles)[0] == "七里香"


def test_artist_first_order_reaches_webui_and_subsonic(tmp_path: Path) -> None:
    music = tmp_path / "music"
    _add_tagged_song(music, "A/甲/专辑/秋.flac", title="秋", artist="甲", album="专辑")
    _add_tagged_song(music, "A/甲/专辑/流.flac", title="流", artist="甲", album="专辑")
    _add_tagged_song(music, "I/IU/Palette/Palette.flac", title="Night Letter", artist="IU", album="Palette")
    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=music,
        admin_user="admin",
        admin_password="admin-password",
        amp_api_base="http://127.0.0.1:9",
        amp_token_override="fake-jwt",
        start_worker=False,
    )
    with TestClient(create_app(cfg)) as client:
        assert client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
        assert client.post("/api/library/scan").json()["scan"]["added_or_updated"] == 3

        web = [t["title"] for t in client.get("/api/library/tracks?q=iu").json()["items"]]
        assert web[0] == "Night Letter" and set(web[1:]) == {"秋", "流"}

        password = client.post("/api/me/subsonic/reset").json()["credential"]["password"]
        params = {"u": "admin", "p": password, "v": "1.16.1", "c": "pytest", "f": "json", "query": "iu"}
        found = client.get("/rest/search3", params=params).json()["subsonic-response"]["searchResult3"]
        assert found["song"][0]["title"] == "Night Letter"


def test_legacy_database_backfills_search_pinyin_in_memory_on_boot(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(data_dir / "auretone.db"))
    conn.executescript(
        """
        CREATE TABLE tracks (
            id TEXT PRIMARY KEY, title TEXT NOT NULL, title_norm TEXT NOT NULL,
            artist TEXT NOT NULL, artists_json TEXT NOT NULL DEFAULT '[]',
            album TEXT NOT NULL DEFAULT '', album_artist TEXT NOT NULL DEFAULT '',
            album_artist_norm TEXT NOT NULL DEFAULT '', initial TEXT NOT NULL DEFAULT 'Z',
            genre TEXT NOT NULL DEFAULT '', release_date TEXT NOT NULL DEFAULT '',
            track_no INTEGER NOT NULL DEFAULT 1, disc_no INTEGER NOT NULL DEFAULT 1,
            duration_ms INTEGER NOT NULL DEFAULT 200000, isrc TEXT NOT NULL DEFAULT '',
            apple_song_id TEXT NOT NULL DEFAULT '', source_storefront TEXT NOT NULL DEFAULT '',
            codec TEXT NOT NULL DEFAULT 'flac', bit_depth INTEGER NOT NULL DEFAULT 24,
            sample_rate INTEGER NOT NULL DEFAULT 44100, bitrate_bps INTEGER NOT NULL DEFAULT 1000000,
            channels INTEGER NOT NULL DEFAULT 2, quality_tier TEXT NOT NULL DEFAULT 'HIRES',
            file_path TEXT NOT NULL UNIQUE, file_size INTEGER NOT NULL DEFAULT 1024,
            mtime_ns INTEGER NOT NULL DEFAULT 1, has_cover INTEGER NOT NULL DEFAULT 0,
            cover_hash TEXT NOT NULL DEFAULT '', has_lyrics INTEGER NOT NULL DEFAULT 0,
            has_embedded_lyrics INTEGER NOT NULL DEFAULT 0, has_lrc INTEGER NOT NULL DEFAULT 0,
            lrc_path TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL DEFAULT 1,
            updated_at INTEGER NOT NULL DEFAULT 1
        );
        INSERT INTO tracks (id, title, title_norm, artist, artists_json, album, album_artist, album_artist_norm, file_path)
        VALUES
          ('trk_legacy1', '青花瓷', '青花瓷', '周杰伦', '["周杰伦"]', '我很忙', '周杰伦', '周杰伦', 'Z/周杰伦/我很忙/周杰伦 - 青花瓷.flac'),
          ('trk_punct', '...', '...', '???', '["???"]', '---', '???', '', '#/.../track.flac');
        """
    )
    conn.close()

    cfg = AuretoneConfig(
        data_dir=data_dir,
        music_dir=tmp_path / "music",
        admin_user="admin",
        admin_password="admin-password",
        start_worker=False,
    )
    with TestClient(create_app(cfg)) as client:
        assert client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
        # WITHOUT running /api/library/scan, boot migration already populated search_pinyin in memory!
        res = client.get("/api/library/tracks?q=qhc").json()
        assert res["total"] == 1
        assert res["items"][0]["title"] == "青花瓷"

    # Re-opening Database must find 0 unindexed rows (punctuation-only track has sentinel " ", not "")
    from backend.db import Database

    db2 = Database(cfg.db_path)
    with db2.read() as c2:
        empty_cnt = c2.execute("SELECT COUNT(*) FROM tracks WHERE search_pinyin = ''").fetchone()[0]
    assert empty_cnt == 0
