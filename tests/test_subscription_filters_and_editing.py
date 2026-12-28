"""Comprehensive unit, integration, and BIGBANG-style E2E tests for editable subscription filters."""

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
from backend.apple.subscriptions import CURRENT_CATALOG_VERSION, MAX_OVERRIDE_BATCH
from backend.config import AuretoneConfig
from backend.db import Database
from backend.pipeline.audio import write_tags_and_cover
from backend.pipeline.filters import (
    FILTER_CATEGORIES,
    artist_matches,
    classify_filter_categories,
    is_non_studio,
    is_remix,
    is_soundtrack,
)
from tests.test_live_tour_filter import NON_STUDIO_TRUE_SAMPLES, STUDIO_FALSE_SAMPLES


# ---------------------------------------------------------------------------
# Helpers: Flexible local fake Apple Music Catalog Server
# ---------------------------------------------------------------------------


def _mk_album(
    album_id: str,
    name: str,
    *,
    artist: str = "BIGBANG",
    release_date: str = "2015-05-01",
    is_single: bool = False,
    is_compilation: bool = False,
    cover_url: str = "",
) -> dict[str, Any]:
    attrs: dict[str, Any] = {
        "name": name,
        "artistName": artist,
        "releaseDate": release_date,
        "isSingle": is_single,
        "isCompilation": is_compilation,
    }
    if cover_url:
        attrs["artwork"] = {"url": cover_url, "width": 600, "height": 600}
    return {"id": album_id, "attributes": attrs}


def _mk_track(
    song_id: str,
    title: str,
    album_name: str,
    album_id: str,
    *,
    artist: str = "BIGBANG",
    isrc: str = "",
    track_no: int = 1,
    disc_no: int = 1,
    duration_ms: int = 210_000,
    storefront: str = "us",
) -> dict[str, Any]:
    return {
        "id": song_id,
        "attributes": {
            "name": title,
            "artistName": artist,
            "albumName": album_name,
            "isrc": isrc,
            "trackNumber": track_no,
            "discNumber": disc_no,
            "durationInMillis": duration_ms,
            "url": f"https://music.apple.com/{storefront}/album/a/{album_id}?i={song_id}",
        },
    }


class MockCatalogServer:
    """Configurable local HTTP server standing in for Apple's amp-api catalog."""

    def __init__(self) -> None:
        self.artists: dict[tuple[str, str], dict[str, Any]] = {}
        self.albums_by_artist: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.tracks_by_album: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.fail_artist_albums: set[tuple[str, str]] = set()
        self.fail_album_tracks: set[tuple[str, str]] = set()
        self.album_track_calls: list[tuple[str, str]] = []
        self.artist_album_calls: list[tuple[str, str]] = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def register_artist(self, sf: str, artist_id: str, name: str, albums: list[dict[str, Any]]) -> None:
        key = (sf.lower(), artist_id)
        self.artists[key] = {"id": artist_id, "attributes": {"name": name, "genreNames": ["K-Pop"]}}
        self.albums_by_artist[key] = albums

    def register_tracks(self, sf: str, album_id: str, tracks: list[dict[str, Any]]) -> None:
        self.tracks_by_album[(sf.lower(), album_id)] = tracks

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
                parsed = urllib.parse.urlsplit(self.path)
                parts = [s for s in parsed.path.split("/") if s]
                qs = urllib.parse.parse_qs(parsed.query)
                offset = int((qs.get("offset") or ["0"])[0])
                limit = int((qs.get("limit") or ["100"])[0])

                if len(parts) == 5 and parts[0] == "v1" and parts[1] == "catalog" and parts[3] == "artists":
                    key = (parts[2].lower(), parts[4])
                    art = parent.artists.get(key)
                    return self._json(200, {"data": [art]}) if art else self._json(404, {"error": "not found"})

                if len(parts) == 6 and parts[0] == "v1" and parts[1] == "catalog" and parts[3] == "artists" and parts[5] == "albums":
                    key = (parts[2].lower(), parts[4])
                    parent.artist_album_calls.append(key)
                    if key in parent.fail_artist_albums:
                        return self._json(500, {"error": "upstream failure"})
                    albs = parent.albums_by_artist.get(key)
                    if albs is None:
                        return self._json(404, {"error": "not found"})
                    page = albs[offset : offset + limit]
                    body: dict[str, Any] = {"data": page}
                    if offset + limit < len(albs):
                        body["next"] = f"{parsed.path}?offset={offset + limit}&limit={limit}"
                    return self._json(200, body)

                if len(parts) == 6 and parts[0] == "v1" and parts[1] == "catalog" and parts[3] == "albums" and parts[5] == "tracks":
                    key = (parts[2].lower(), parts[4])
                    parent.album_track_calls.append(key)
                    if key in parent.fail_album_tracks:
                        return self._json(500, {"error": "album fetch failed"})
                    trs = parent.tracks_by_album.get(key)
                    if trs is None:
                        return self._json(404, {"error": "not found"})
                    page = trs[offset : offset + limit]
                    body = {"data": page}
                    if offset + limit < len(trs):
                        body["next"] = f"{parsed.path}?offset={offset + limit}&limit={limit}"
                    return self._json(200, body)

                self._json(404, {"error": "not found"})

        return Handler

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


def _make_flac(dst: Path, *, title: str, artist: str, album: str, isrc: str) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "anullsrc=r=44100:cl=stereo", "-t", "0.2",
            "-c:a", "flac", str(dst),
        ],
        check=True,
    )
    write_tags_and_cover(
        dst,
        meta={"title": title, "artists": [artist], "album": album, "album_artist": artist, "isrc": isrc},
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
# 1. Classification equivalence with existing filter functions
# ---------------------------------------------------------------------------


def test_classify_filter_categories_equivalent_to_legacy_predicates() -> None:
    # Every #766 studio sample must have NO non-studio category
    for sample in STUDIO_FALSE_SAMPLES:
        cats = classify_filter_categories(title=sample, album=sample)
        assert not (cats & {"live", "instrumental", "demo"}), f"False positive for {sample!r}: {cats}"
        assert is_non_studio(sample) is False

    # Every #766 non-studio sample must hit at least one of {live, instrumental, demo}
    for sample in NON_STUDIO_TRUE_SAMPLES:
        cats = classify_filter_categories(title=sample, album="")
        assert bool(cats & {"live", "instrumental", "demo"}) == is_non_studio(sample), f"Mismatch for {sample!r}: {cats}"
        assert is_non_studio(sample) is True

    # Verify individual category mappings and equivalence with is_remix / is_soundtrack / artist_matches
    cases = [
        ("晴天 (Live)", "2004演唱会", "周杰伦", "周杰伦", False, False, {"live"}),
        ("轨迹 (Kala)", "叶惠美", "周杰伦", "周杰伦", False, False, {"instrumental"}),
        ("夜曲 (钢琴版)", "十一月的萧邦", "周杰伦", "周杰伦", False, False, {"instrumental"}),
        ("简单爱 (Demo)", "范特西", "周杰伦", "周杰伦", False, False, {"demo"}),
        ("稻香 翻唱", "翻唱集", "周杰伦", "周杰伦", False, False, {"demo"}),
        ("双截棍 (DJ版)", "叶惠美", "周杰伦", "周杰伦", False, False, {"remix"}),
        ("不能说的秘密", "不能说的秘密电影原声带", "周杰伦", "周杰伦", False, False, {"ost"}),
        ("BLUE", "THE BEST OF BIGBANG", "BIGBANG", "BIGBANG", False, True, {"compilation"}),
        ("Still Life", "Still Life - Single", "BIGBANG", "BIGBANG", True, False, {"single"}),
        ("Opening", "叶惠美", "Other Guy", "周杰伦", False, False, {"other_artist"}),
        ("Hero (Live Remix)", "Movie OST", "Guest", "周杰伦", True, True, {"live", "remix", "ost", "compilation", "single", "other_artist"}),
    ]
    for title, album, artist, sub_name, is_s, is_c, expected in cases:
        cats = classify_filter_categories(
            title=title,
            album=album,
            artist=artist,
            sub_artist_name=sub_name,
            is_single=is_s,
            is_compilation=is_c,
        )
        assert cats == expected
        assert bool(cats & {"live", "instrumental", "demo"}) == (is_non_studio(title) or is_non_studio(album))
        assert ("remix" in cats) == (is_remix(title) or is_remix(album))
        assert ("ost" in cats) == (is_soundtrack(title) or is_soundtrack(album))
        assert ("other_artist" in cats) == (bool(sub_name) and not artist_matches(sub_name, artist))


# ---------------------------------------------------------------------------
# 2. Bidirectional re-evaluation, multi-category blocking, no auto-download
# ---------------------------------------------------------------------------


def test_bidirectional_ost_toggle_multi_category_and_protected_states(tmp_path: Path) -> None:
    amp = MockCatalogServer()
    try:
        amp.register_artist(
            "us",
            "100",
            "TestArtist",
            [
                _mk_album("1001", "Studio Album", artist="TestArtist"),
                _mk_album("1002", "Epic Movie OST", artist="TestArtist"),
                _mk_album("1003", "Epic Movie OST Live Concert", artist="TestArtist"),
            ],
        )
        amp.register_tracks(
            "us",
            "1001",
            [
                _mk_track("1", "Studio Song", "Studio Album", "1001", artist="TestArtist", isrc="US0001", track_no=1),
            ],
        )
        amp.register_tracks(
            "us",
            "1002",
            [
                _mk_track("2", "OST Theme", "Epic Movie OST", "1002", artist="TestArtist", isrc="US0002", track_no=1),
                _mk_track("3", "OST Already Imported", "Epic Movie OST", "1002", artist="TestArtist", isrc="US0003", track_no=2),
            ],
        )
        amp.register_tracks(
            "us",
            "1003",
            [
                _mk_track("4", "OST Live Ballad", "Epic Movie OST Live Concert", "1003", artist="TestArtist", isrc="US0004", track_no=1),
            ],
        )

        # Put track 3 in local library before subscribing
        _make_flac(
            tmp_path / "music" / "T" / "TestArtist" / "Epic Movie OST" / "TestArtist - OST Already Imported.flac",
            title="OST Already Imported",
            artist="TestArtist",
            album="Epic Movie OST",
            isrc="US0003",
        )

        cli, _ = _make_client(tmp_path, amp.base)
        with cli:
            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})
            cli.post("/api/library/scan")

            res = cli.post("/api/subscriptions", json={"artist_id": "100", "name": "TestArtist", "preferred_storefront": "US"})
            assert res.status_code == 200
            sub = res.json()["subscription"]
            assert sub["pending"] == 1
            assert sub["imported"] == 1  # track 3 is in library even though OST is skipped
            assert sub["skipped"] == 2  # track 2 (ost) and track 4 (live + ost)
            assert sub["filtered_counts"]["ost"] == 2
            assert sub["filtered_counts"]["live"] == 1
            assert cli.get("/api/jobs").json()["items"] == []

            # Clear call log to prove PATCH re-evaluates locally without touching Apple
            amp.artist_album_calls.clear()
            amp.album_track_calls.clear()

            # Enable OST -> track 2 becomes pending immediately; track 4 STILL skipped because 'live' is off!
            p1 = cli.patch("/api/subscriptions/100", json={"filter_rules": {"ost": True}})
            assert p1.status_code == 200
            sub1 = p1.json()["subscription"]
            assert sub1["pending"] == 2
            assert sub1["skipped"] == 1
            assert sub1["skip_soundtracks"] is False
            assert sub1["filtered_counts"]["ost"] == 0
            assert sub1["filtered_counts"]["live"] == 1
            assert amp.artist_album_calls == []
            assert amp.album_track_calls == []
            # NEVER auto-enqueues downloads!
            assert cli.get("/api/jobs").json()["items"] == []

            # Verify multi-category item reports both matched categories and only 'live' as remaining blocker
            items_map = {it["apple_song_id"]: it for it in cli.get("/api/subscriptions/100/items").json()["items"]}
            assert set(items_map["4"]["filter_categories"]) == {"live", "ost"}
            assert items_map["4"]["blocking_categories"] == ["live"]
            assert items_map["4"]["state"] == "skipped"

            # Enqueue track 2 (now queued), then turn OST back OFF -> queued & imported MUST NOT be reverted!
            # First turn live ON so track 4 enters pending, then turn both OFF
            p2 = cli.patch("/api/subscriptions/100", json={"filter_rules": {"live": True}})
            assert p2.json()["subscription"]["pending"] == 3
            assert p2.json()["subscription"]["skipped"] == 0

            # Turn live back OFF -> track 4 immediately goes back to skipped
            p3 = cli.patch("/api/subscriptions/100", json={"filter_rules": {"live": False}})
            assert p3.json()["subscription"]["pending"] == 2
            assert p3.json()["subscription"]["skipped"] == 1

            # Enqueue pending (tracks 1 & 2 become queued), then turn OST OFF
            enq = cli.post("/api/subscriptions/100/enqueue").json()
            assert enq["queued"] == 2
            p4 = cli.patch("/api/subscriptions/100", json={"filter_rules": {"ost": False}})
            sub4 = p4.json()["subscription"]
            assert sub4["queued"] == 2  # track 2 stays queued!
            assert sub4["imported"] == 1  # track 3 stays imported!
            assert sub4["skipped"] == 1  # track 4 stays skipped
    finally:
        amp.close()


# ---------------------------------------------------------------------------
# 3. Recording dedup priority & live different-ISRC inclusion
# ---------------------------------------------------------------------------


def test_dedup_priority_compilation_before_studio_and_live_distinct_isrc(tmp_path: Path) -> None:
    amp = MockCatalogServer()
    try:
        # Deliberately put Compilation FIRST, Single SECOND, Studio Album THIRD, Live FOURTH
        amp.register_artist(
            "us",
            "200",
            "DedupStar",
            [
                _mk_album("901", "Greatest Hits", artist="DedupStar", release_date="2020-01-01", is_compilation=True),
                _mk_album("902", "Hit Song - Single", artist="DedupStar", release_date="2018-01-01", is_single=True),
                _mk_album("903", "Main Studio Album", artist="DedupStar", release_date="2018-06-01"),
                _mk_album("904", "World Tour 2019", artist="DedupStar", release_date="2019-10-01"),
            ],
        )
        amp.register_tracks(
            "us",
            "901",
            [
                _mk_track("101", "Hit Song", "Greatest Hits", "901", artist="DedupStar", isrc="ISRC_HIT", track_no=1),
                _mk_track("102", "Comp Only Bonus", "Greatest Hits", "901", artist="DedupStar", isrc="ISRC_COMP", track_no=2),
            ],
        )
        amp.register_tracks(
            "us",
            "902",
            [
                _mk_track("201", "Hit Song", "Hit Song - Single", "902", artist="DedupStar", isrc="ISRC_HIT", track_no=1),
            ],
        )
        amp.register_tracks(
            "us",
            "903",
            [
                _mk_track("301", "Hit Song", "Main Studio Album", "903", artist="DedupStar", isrc="ISRC_HIT", track_no=1),
            ],
        )
        amp.register_tracks(
            "us",
            "904",
            [
                # Same title, DIFFERENT ISRC -> live recording
                _mk_track("401", "Hit Song", "World Tour 2019", "904", artist="DedupStar", isrc="ISRC_HIT_LIVE", track_no=1),
            ],
        )

        # Even if studio Hit Song is already imported locally, live Hit Song with different ISRC must enter pending when live=True
        _make_flac(
            tmp_path / "music" / "D" / "DedupStar" / "Main Studio Album" / "DedupStar - Hit Song.flac",
            title="Hit Song",
            artist="DedupStar",
            album="Main Studio Album",
            isrc="ISRC_HIT",
        )

        cli, _ = _make_client(tmp_path, amp.base)
        with cli:
            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})

            # First test WITHOUT local file -> studio album wins over single & compilation!
            (tmp_path / "music" / "D" / "DedupStar" / "Main Studio Album" / "DedupStar - Hit Song.flac").unlink()
            res = cli.post("/api/subscriptions", json={"artist_id": "200", "name": "DedupStar", "preferred_storefront": "US"})
            assert res.status_code == 200
            items = {it["apple_song_id"]: it for it in cli.get("/api/subscriptions/200/items").json()["items"]}
            # Studio (301) MUST win over Single (201), while Compilation (101, 102) is filtered by compilation rule
            assert items["301"]["state"] == "pending"
            assert items["301"]["is_duplicate"] is False
            assert items["201"]["state"] == "skipped"
            assert items["201"]["is_duplicate"] is True
            assert items["201"]["duplicate_of"] == items["301"]["ref_id"]
            assert items["101"]["state"] == "skipped"
            assert items["101"]["is_duplicate"] is False  # filtered by compilation, not duplicate yet

            # Enable compilation -> Comp Only Bonus (102) becomes pending; Comp Hit Song (101) becomes duplicate (NOT pending!)
            p = cli.patch("/api/subscriptions/200", json={"filter_rules": {"compilation": True}})
            sub = p.json()["subscription"]
            assert sub["pending"] == 2  # 301 (studio Hit Song) + 102 (Comp Only Bonus)
            assert sub["duplicates"] == 2  # 201 (single) + 101 (compilation)
            items = {it["apple_song_id"]: it for it in cli.get("/api/subscriptions/200/items").json()["items"]}
            assert items["301"]["state"] == "pending"
            assert items["101"]["state"] == "skipped" and items["101"]["is_duplicate"] is True
            assert items["201"]["state"] == "skipped" and items["201"]["is_duplicate"] is True
            assert items["102"]["state"] == "pending" and items["102"]["is_duplicate"] is False

            # Manually skip studio 301 -> Single 201 beats Compilation 101 and becomes the new pending winner!
            ov = cli.post("/api/subscriptions/200/overrides", json={"items": [{"ref_id": items["301"]["ref_id"], "override": "skip"}]})
            assert ov.status_code == 200
            items = {it["apple_song_id"]: it for it in cli.get("/api/subscriptions/200/items").json()["items"]}
            assert items["301"]["state"] == "skipped" and items["301"]["is_duplicate"] is False
            assert items["201"]["state"] == "pending" and items["201"]["is_duplicate"] is False
            assert items["101"]["state"] == "skipped" and items["101"]["is_duplicate"] is True

            # Reset 301 back to default -> Studio 301 wins again
            cli.post("/api/subscriptions/200/overrides", json={"items": [{"ref_id": items["301"]["ref_id"], "override": "default"}]})
            items = {it["apple_song_id"]: it for it in cli.get("/api/subscriptions/200/items").json()["items"]}
            assert items["301"]["state"] == "pending"
            assert items["201"]["is_duplicate"] is True

            # Import studio Hit Song locally and enable live -> Live Hit Song (401, distinct ISRC) MUST enter pending!
            _make_flac(
                tmp_path / "music" / "D" / "DedupStar" / "Main Studio Album" / "DedupStar - Hit Song.flac",
                title="Hit Song",
                artist="DedupStar",
                album="Main Studio Album",
                isrc="ISRC_HIT",
            )
            cli.post("/api/library/scan")
            p_live = cli.patch("/api/subscriptions/200", json={"filter_rules": {"live": True}})
            assert p_live.status_code == 200
            items = {it["apple_song_id"]: it for it in cli.get("/api/subscriptions/200/items").json()["items"]}
            assert items["301"]["state"] == "imported"
            assert items["401"]["state"] == "pending"
            assert items["401"]["is_duplicate"] is False

            # Enqueue pending -> only 102 and 401 queued; duplicates 101 & 201 are NEVER enqueued
            enq = cli.post("/api/subscriptions/200/enqueue").json()
            assert enq["queued"] == 2
            job_titles = {(j["payload"]["album"], j["payload"]["title"]) for j in cli.get("/api/jobs").json()["items"]}
            assert job_titles == {("Greatest Hits", "Comp Only Bonus"), ("World Tour 2019", "Hit Song")}
    finally:
        amp.close()


# ---------------------------------------------------------------------------
# 4. Single-track & whole-album manual overrides survive sync and rule toggles
# ---------------------------------------------------------------------------


def test_manual_overrides_single_and_album_persist_across_sync_and_toggles(tmp_path: Path) -> None:
    amp = MockCatalogServer()
    try:
        amp.register_artist(
            "us",
            "300",
            "OverrideArtist",
            [
                _mk_album("301", "Studio One", artist="OverrideArtist"),
                _mk_album("302", "Secret Movie OST", artist="OverrideArtist"),
            ],
        )
        amp.register_tracks(
            "us",
            "301",
            [
                _mk_track("1", "Normal A", "Studio One", "301", artist="OverrideArtist", isrc="OV01", track_no=1),
                _mk_track("2", "Normal B (Kala)", "Studio One", "301", artist="OverrideArtist", isrc="OV02", track_no=2),
            ],
        )
        amp.register_tracks(
            "us",
            "302",
            [
                _mk_track("3", "OST Track 1", "Secret Movie OST", "302", artist="OverrideArtist", isrc="OV03", track_no=1),
                _mk_track("4", "OST Track 2", "Secret Movie OST", "302", artist="OverrideArtist", isrc="OV04", track_no=2),
            ],
        )

        cli, _ = _make_client(tmp_path, amp.base)
        with cli:
            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})
            cli.post("/api/subscriptions", json={"artist_id": "300", "name": "OverrideArtist", "preferred_storefront": "US"})

            # Validation: empty, > MAX_OVERRIDE_BATCH, invalid override, both ref_id & album_id -> 400
            assert cli.post("/api/subscriptions/300/overrides", json={"items": []}).status_code == 400
            assert cli.post(
                "/api/subscriptions/300/overrides",
                json={"items": [{"ref_id": f"am:US:{i}", "override": "allow"} for i in range(MAX_OVERRIDE_BATCH + 1)]},
            ).status_code == 400
            assert cli.post(
                "/api/subscriptions/300/overrides",
                json={"items": [{"ref_id": "am:US:1", "album_id": "301", "override": "allow"}]},
            ).status_code == 400
            assert cli.post(
                "/api/subscriptions/300/overrides",
                json={"items": [{"ref_id": "am:US:1", "override": "invalid"}]},
            ).status_code == 400

            # Batch override: skip Normal A, allow Kala track, allow whole OST album 302
            ov = cli.post(
                "/api/subscriptions/300/overrides",
                json={
                    "items": [
                        {"ref_id": "am:US:1", "override": "skip"},
                        {"ref_id": "am:US:2", "override": "allow"},
                        {"album_id": "302", "override": "allow"},
                    ]
                },
            )
            assert ov.status_code == 200
            sub = ov.json()["subscription"]
            assert sub["pending"] == 3  # tracks 2, 3, 4
            assert sub["skipped"] == 1  # track 1 manually skipped
            assert sub["filtered_counts"]["manual_skip"] == 1
            assert cli.get("/api/jobs").json()["items"] == []

            # Toggle OST on and off, and force re-sync -> all manual overrides MUST persist!
            cli.patch("/api/subscriptions/300", json={"filter_rules": {"ost": True}})
            cli.patch("/api/subscriptions/300", json={"filter_rules": {"ost": False}})
            cli.post("/api/subscriptions/300/sync?force=true")

            items = {it["apple_song_id"]: it for it in cli.get("/api/subscriptions/300/items").json()["items"]}
            assert items["1"]["manual_override"] == "skip" and items["1"]["state"] == "skipped"
            assert items["2"]["manual_override"] == "allow" and items["2"]["state"] == "pending"
            assert items["3"]["manual_override"] == "allow" and items["3"]["state"] == "pending"
            assert items["4"]["manual_override"] == "allow" and items["4"]["state"] == "pending"

            # Reset album 302 and track 1 to default -> follows rules again
            cli.post(
                "/api/subscriptions/300/overrides",
                json={"items": [{"album_id": "302", "override": "default"}, {"ref_id": "am:US:1", "override": "default"}]},
            )
            items = {it["apple_song_id"]: it for it in cli.get("/api/subscriptions/300/items").json()["items"]}
            assert items["1"]["manual_override"] == "" and items["1"]["state"] == "pending"
            assert items["3"]["manual_override"] == "" and items["3"]["state"] == "skipped"
            assert items["4"]["manual_override"] == "" and items["4"]["state"] == "skipped"
    finally:
        amp.close()


# ---------------------------------------------------------------------------
# 5. Storefront switching: preserve imported/queued, migrate overrides, safe rollback on failure
# ---------------------------------------------------------------------------


def test_storefront_switch_preserves_imported_queued_migrates_overrides_and_survives_failure(tmp_path: Path) -> None:
    amp = MockCatalogServer()
    try:
        # US catalog
        amp.register_artist(
            "us",
            "400",
            "RegionStar",
            [
                _mk_album("401", "First Album", artist="RegionStar"),
                _mk_album("402", "Movie OST", artist="RegionStar"),
            ],
        )
        amp.register_tracks(
            "us",
            "401",
            [
                _mk_track("11", "Imported Song", "First Album", "401", artist="RegionStar", isrc="REG01", track_no=1, storefront="us"),
                _mk_track("12", "Queued Song", "First Album", "401", artist="RegionStar", isrc="REG02", track_no=2, storefront="us"),
                _mk_track("13", "US Only Pending", "First Album", "401", artist="RegionStar", isrc="REG03", track_no=3, storefront="us"),
            ],
        )
        amp.register_tracks(
            "us",
            "402",
            [
                _mk_track("14", "OST Allowed By ISRC", "Movie OST", "402", artist="RegionStar", isrc="REG04", track_no=1, storefront="us"),
                _mk_track("15", "OST Allowed By Album", "Movie OST", "402", artist="RegionStar", isrc="", track_no=2, storefront="us"),
            ],
        )

        # TW catalog (different song IDs, plus TW exclusive track)
        amp.register_artist(
            "tw",
            "400",
            "RegionStar",
            [
                _mk_album("401", "First Album (TW)", artist="RegionStar"),
                _mk_album("402", "Movie OST (TW)", artist="RegionStar"),
            ],
        )
        amp.register_tracks(
            "tw",
            "401",
            [
                _mk_track("21", "Imported Song", "First Album (TW)", "401", artist="RegionStar", isrc="REG01", track_no=1, storefront="tw"),
                _mk_track("22", "Queued Song", "First Album (TW)", "401", artist="RegionStar", isrc="REG02", track_no=2, storefront="tw"),
                _mk_track("23", "TW Exclusive Song", "First Album (TW)", "401", artist="RegionStar", isrc="REG_TW", track_no=3, storefront="tw"),
            ],
        )
        amp.register_tracks(
            "tw",
            "402",
            [
                _mk_track("24", "OST Allowed By ISRC", "Movie OST (TW)", "402", artist="RegionStar", isrc="REG04", track_no=1, storefront="tw"),
                _mk_track("25", "OST Allowed By Album", "Movie OST (TW)", "402", artist="RegionStar", isrc="", track_no=2, storefront="tw"),
            ],
        )

        # JP catalog fails with HTTP 500
        amp.fail_artist_albums.add(("jp", "400"))

        _make_flac(
            tmp_path / "music" / "R" / "RegionStar" / "First Album" / "RegionStar - Imported Song.flac",
            title="Imported Song",
            artist="RegionStar",
            album="First Album",
            isrc="REG01",
        )

        cli, _ = _make_client(tmp_path, amp.base)
        with cli:
            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})
            cli.post("/api/library/scan")
            cli.post("/api/subscriptions", json={"artist_id": "400", "name": "RegionStar", "preferred_storefront": "US"})

            # Mark track 12 as queued directly via enqueue (temporarily skip 13 so only 12 is queued)
            cli.post("/api/subscriptions/400/overrides", json={"items": [{"ref_id": "am:US:13", "override": "skip"}]})
            assert cli.post("/api/subscriptions/400/enqueue").json()["queued"] == 1
            cli.post("/api/subscriptions/400/overrides", json={"items": [{"ref_id": "am:US:13", "override": "default"}]})

            # Allow whole OST album 402 (covers both ISRC track 14 and non-ISRC track 15)
            cli.post("/api/subscriptions/400/overrides", json={"items": [{"album_id": "402", "override": "allow"}]})

            before_refs = {it["ref_id"] for it in cli.get("/api/subscriptions/400/items").json()["items"]}

            # 1) Failing switch to JP MUST NOT lose existing list or alter preferred_storefront!
            fail_res = cli.patch("/api/subscriptions/400", json={"preferred_storefront": "JP", "filter_rules": {"ost": True}})
            assert fail_res.status_code == 502
            [sub_after_fail] = cli.get("/api/subscriptions").json()["items"]
            assert sub_after_fail["preferred_storefront"] == "US"
            assert sub_after_fail["filter_rules"]["ost"] is False
            after_fail_refs = {it["ref_id"] for it in cli.get("/api/subscriptions/400/items").json()["items"]}
            assert after_fail_refs == before_refs

            # 2) Successful switch to TW -> old pending/skipped cleared, imported & queued preserved, overrides migrated!
            ok_res = cli.patch("/api/subscriptions/400", json={"preferred_storefront": "TW"})
            assert ok_res.status_code == 200
            sub_tw = ok_res.json()["subscription"]
            assert sub_tw["preferred_storefront"] == "TW"
            assert sub_tw["storefront_changed"] is True

            tw_items = {it["ref_id"]: it for it in cli.get("/api/subscriptions/400/items").json()["items"]}
            # Old US pending track 13 is gone
            assert "am:US:13" not in tw_items
            # Old US imported (11) & queued (12) are preserved
            assert tw_items["am:US:11"]["state"] == "imported"
            assert tw_items["am:US:12"]["state"] == "queued"
            # TW copies of already-imported/queued ISRCs are deduplicated, NOT pending
            assert tw_items["am:TW:21"]["state"] == "skipped" and tw_items["am:TW:21"]["is_duplicate"] is True
            assert tw_items["am:TW:22"]["state"] == "skipped" and tw_items["am:TW:22"]["is_duplicate"] is True
            # TW exclusive track is pending
            assert tw_items["am:TW:23"]["state"] == "pending"
            # Migrated overrides on OST album 402 (both ISRC and album_id fallback) stay allowed -> pending!
            assert tw_items["am:TW:24"]["manual_override"] == "allow" and tw_items["am:TW:24"]["state"] == "pending"
            assert tw_items["am:TW:25"]["manual_override"] == "allow" and tw_items["am:TW:25"]["state"] == "pending"
    finally:
        amp.close()


# ---------------------------------------------------------------------------
# 6. Legacy DB upgrade & v0.7.2 rollback schema compatibility
# ---------------------------------------------------------------------------


def test_legacy_db_upgrade_backfill_idempotent_and_v072_compatible(tmp_path: Path) -> None:
    amp = MockCatalogServer()
    try:
        amp.register_artist(
            "us",
            "500",
            "LegacyArtist",
            [
                _mk_album("501", "Studio Classic", artist="LegacyArtist"),
                _mk_album("502", "Old Movie OST", artist="LegacyArtist"),
            ],
        )
        amp.register_tracks(
            "us",
            "501",
            [
                _mk_track("51", "Classic Imported", "Studio Classic", "501", artist="LegacyArtist", isrc="LEG01", track_no=1),
                _mk_track("52", "Classic Queued", "Studio Classic", "501", artist="LegacyArtist", isrc="LEG02", track_no=2),
                _mk_track("53", "Classic Kala", "Studio Classic", "501", artist="LegacyArtist", isrc="LEG03", track_no=3),
            ],
        )
        amp.register_tracks(
            "us",
            "502",
            [
                _mk_track("54", "Classic OST", "Old Movie OST", "502", artist="LegacyArtist", isrc="LEG04", track_no=1),
            ],
        )

        # Pre-seed a v0.7.2 database WITHOUT the new columns
        data_dir = tmp_path / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        db_path = data_dir / "auretone.db"
        conn = sqlite3.connect(str(db_path))
        conn.executescript(
            """
            CREATE TABLE subscriptions (
                artist_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                preferred_storefront TEXT NOT NULL DEFAULT '',
                include_singles INTEGER NOT NULL DEFAULT 1,
                skip_soundtracks INTEGER NOT NULL DEFAULT 1,
                artist_match_only INTEGER NOT NULL DEFAULT 1,
                enabled INTEGER NOT NULL DEFAULT 1,
                last_sync_at INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE subscription_items (
                ref_id TEXT PRIMARY KEY,
                artist_id TEXT NOT NULL REFERENCES subscriptions(artist_id) ON DELETE CASCADE,
                apple_song_id TEXT NOT NULL DEFAULT '',
                isrc TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL,
                artist TEXT NOT NULL,
                album TEXT NOT NULL DEFAULT '',
                album_id TEXT NOT NULL DEFAULT '',
                genre TEXT NOT NULL DEFAULT '',
                release_date TEXT NOT NULL DEFAULT '',
                is_single INTEGER NOT NULL DEFAULT 0,
                duration_ms INTEGER NOT NULL DEFAULT 0,
                track_no INTEGER NOT NULL DEFAULT 0,
                disc_no INTEGER NOT NULL DEFAULT 1,
                audio_traits_json TEXT NOT NULL DEFAULT '[]',
                cover_url TEXT NOT NULL DEFAULT '',
                view_url TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL DEFAULT 'pending',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE synced_albums (
                artist_id TEXT NOT NULL REFERENCES subscriptions(artist_id) ON DELETE CASCADE,
                album_id TEXT NOT NULL,
                synced_at INTEGER NOT NULL,
                PRIMARY KEY (artist_id, album_id)
            );
            INSERT INTO subscriptions VALUES ('500', 'LegacyArtist', 'US', 1, 1, 1, 1, 100, '', 100, 100);
            INSERT INTO synced_albums VALUES ('500', '501', 100);
            INSERT INTO subscription_items
                (ref_id, artist_id, apple_song_id, isrc, title, artist, album, album_id, state, created_at, updated_at)
            VALUES
                ('am:US:51', '500', '51', 'LEG01', 'Classic Imported', 'LegacyArtist', 'Studio Classic', '501', 'imported', 100, 100),
                ('am:US:52', '500', '52', 'LEG02', 'Classic Queued', 'LegacyArtist', 'Studio Classic', '501', 'queued', 100, 100);
            """
        )
        conn.close()

        # Put Classic Imported in local /music
        _make_flac(
            tmp_path / "music" / "L" / "LegacyArtist" / "Studio Classic" / "LegacyArtist - Classic Imported.flac",
            title="Classic Imported",
            artist="LegacyArtist",
            album="Studio Classic",
            isrc="LEG01",
        )

        # Idempotent migration check: run init_schema twice
        db_check = Database(db_path)
        db_check.init_schema()

        cli, _ = _make_client(tmp_path, amp.base)
        with cli:
            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})
            cli.post("/api/library/scan")

            [sub_before] = cli.get("/api/subscriptions").json()["items"]
            assert sub_before["catalog_version"] == 0
            assert sub_before["needs_backfill"] is True

            # First sync after upgrade re-visits album 501 (to backfill Kala track 53) AND album 502 (OST track 54)
            sync_res = cli.post("/api/subscriptions/500/sync")
            assert sync_res.status_code == 200
            sub_after = sync_res.json()["subscription"]
            assert sub_after["catalog_version"] == CURRENT_CATALOG_VERSION
            assert sub_after["needs_backfill"] is False
            assert sub_after["imported"] == 1
            assert sub_after["queued"] == 1
            assert sub_after["pending"] == 0
            assert sub_after["skipped"] == 2
            assert sub_after["filtered_counts"]["instrumental"] == 1
            assert sub_after["filtered_counts"]["ost"] == 1

            items = cli.get("/api/subscriptions/500/items").json()["items"]
            assert len(items) == 4  # zero duplicates!
            by_ref = {it["ref_id"]: it for it in items}
            assert by_ref["am:US:51"]["state"] == "imported"
            assert by_ref["am:US:52"]["state"] == "queued"

            # Second sync without force does NOT re-fetch already-synced albums
            amp.album_track_calls.clear()
            cli.post("/api/subscriptions/500/sync")
            assert amp.album_track_calls == []

            # v0.7.2 rollback compatibility: legacy INSERT/SELECT statements succeed against migrated DB
            with cli.app.state.rt.db.write() as c2:
                c2.execute(
                    "INSERT OR REPLACE INTO synced_albums (artist_id, album_id, synced_at) VALUES ('500', '999', 200)"
                )
                c2.execute(
                    "INSERT INTO subscription_items (ref_id, artist_id, title, artist, state, created_at, updated_at) "
                    "VALUES ('am:US:999', '500', 'Old Style Row', 'LegacyArtist', 'pending', 200, 200)"
                )
                row = c2.execute(
                    "SELECT include_singles, skip_soundtracks, artist_match_only FROM subscriptions WHERE artist_id = '500'"
                ).fetchone()
                assert tuple(row) == (1, 1, 1)
    finally:
        amp.close()


# ---------------------------------------------------------------------------
# 7. Pagination > 1000 items, permissions, legacy API compatibility, partial failure retry
# ---------------------------------------------------------------------------


def test_over_1000_items_pagination(tmp_path: Path) -> None:
    amp = MockCatalogServer()
    try:
        # 13 albums x 95 tracks = 1235 tracks (> 1000)
        albums = [_mk_album(str(7000 + i), f"Album {i:02d}", artist="Prolific") for i in range(13)]
        amp.register_artist("us", "600", "Prolific", albums)
        sid = 1
        for i in range(13):
            aid = str(7000 + i)
            trs = []
            for t in range(1, 96):
                trs.append(
                    _mk_track(str(sid), f"Song {sid:04d}", f"Album {i:02d}", aid, artist="Prolific", isrc=f"PROL{sid:06d}", track_no=t)
                )
                sid += 1
            amp.register_tracks("us", aid, trs)

        cli, _ = _make_client(tmp_path, amp.base)
        with cli:
            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})
            res = cli.post("/api/subscriptions", json={"artist_id": "600", "name": "Prolific", "preferred_storefront": "US"})
            assert res.status_code == 200
            assert res.json()["subscription"]["pending"] == 1235

            # Paginate with limit=500 -> retrieve all 1235 unique items
            collected: list[dict[str, Any]] = []
            offset = 0
            while True:
                page = cli.get(f"/api/subscriptions/600/items?limit=500&offset={offset}").json()
                assert page["total"] == 1235
                collected.extend(page["items"])
                if not page["has_more"]:
                    break
                offset += len(page["items"])
            assert len(collected) == 1235
            assert len({it["ref_id"] for it in collected}) == 1235
    finally:
        amp.close()


def test_permissions_legacy_api_validation_and_failed_album_retry(tmp_path: Path) -> None:
    amp = MockCatalogServer()
    try:
        amp.register_artist(
            "us",
            "700",
            "RetryArtist",
            [
                _mk_album("701", "Good Album", artist="RetryArtist"),
                _mk_album("702", "Flaky Album", artist="RetryArtist"),
            ],
        )
        amp.register_tracks("us", "701", [_mk_track("71", "Good Song", "Good Album", "701", artist="RetryArtist", isrc="RT01")])
        amp.register_tracks("us", "702", [_mk_track("72", "Recovered Song", "Flaky Album", "702", artist="RetryArtist", isrc="RT02")])
        amp.fail_album_tracks.add(("us", "702"))

        cli, app = _make_client(tmp_path, amp.base)
        with cli, TestClient(app) as member_cli:
            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})
            cli.post("/api/users", json={"username": "m1", "password": "member-password", "role": "member"})
            member_cli.post("/api/auth/login", json={"username": "m1", "password": "member-password"})

            # Create read_only and library_write API tokens
            ro_tok = cli.post("/api/api-tokens", json={"label": "ro", "scope": "read_only"}).json()["raw_token"]
            rw_tok = cli.post("/api/api-tokens", json={"label": "rw", "scope": "library_write"}).json()["raw_token"]

            # 1) Failed album 702 must NOT be marked synced, and must be retried on next sync
            sub_res = cli.post(
                "/api/subscriptions",
                json={"artist_id": "700", "name": "RetryArtist", "preferred_storefront": "US", "skip_soundtracks": False},
            )
            assert sub_res.status_code == 200
            sd = sub_res.json()["subscription"]
            assert sd["pending"] == 1
            assert sd["albums_failed"] == 1
            assert sd["filter_rules"]["ost"] is True  # legacy field skip_soundtracks=False -> ost=True
            assert sd["skip_soundtracks"] is False
            with cli.app.state.rt.db.read() as conn:
                synced_ids = {r[0] for r in conn.execute("SELECT album_id FROM synced_albums WHERE artist_id = '700'").fetchall()}
            assert synced_ids == {"701"}  # 702 NOT marked synced!

            # Now heal 702 and sync again (without force) -> only 702 is fetched and added!
            amp.fail_album_tracks.discard(("us", "702"))
            amp.album_track_calls.clear()
            retry = cli.post("/api/subscriptions/700/sync").json()["subscription"]
            assert retry["pending"] == 2
            assert retry["albums_failed"] == 0
            assert amp.album_track_calls == [("us", "702")]

            # 2) Legacy PATCH fields & invalid input validation (4xx, no partial writes)
            assert cli.patch("/api/subscriptions/700", json={"filter_rules": {"unknown_cat": True}}).status_code == 400
            assert cli.patch("/api/subscriptions/700", json={"filter_rules": {"ost": "yes"}}).status_code == 400
            assert cli.patch("/api/subscriptions/700", json={"preferred_storefront": "ZZ"}).status_code == 400
            assert cli.patch(
                "/api/subscriptions/700",
                json={"filter_rules": {"ost": True}, "skip_soundtracks": True},
            ).status_code == 400
            # Legacy PATCH updates both legacy column and filter_rules consistently
            p_leg = cli.patch("/api/subscriptions/700", json={"include_singles": False, "skip_soundtracks": True, "artist_match_only": False})
            assert p_leg.status_code == 200
            s_leg = p_leg.json()["subscription"]
            assert s_leg["filter_rules"]["single"] is False and s_leg["include_singles"] is False
            assert s_leg["filter_rules"]["ost"] is False and s_leg["skip_soundtracks"] is True
            assert s_leg["filter_rules"]["other_artist"] is True and s_leg["artist_match_only"] is False

            # 3) Permissions: member gets 403 on all; ro token gets 200 on GET, 403 on PATCH/POST; rw token gets 200 on all
            assert member_cli.get("/api/subscriptions").status_code == 403
            assert member_cli.get("/api/subscriptions/700/items").status_code == 403
            assert member_cli.patch("/api/subscriptions/700", json={"filter_rules": {"ost": True}}).status_code == 403
            assert member_cli.post("/api/subscriptions/700/overrides", json={"items": [{"ref_id": "am:US:71", "override": "skip"}]}).status_code == 403

            with TestClient(app) as anon:
                ro_hdr = {"Authorization": f"Bearer {ro_tok}"}
                rw_hdr = {"Authorization": f"Bearer {rw_tok}"}
                assert anon.get("/api/subscriptions", headers=ro_hdr).status_code == 200
                assert anon.get("/api/subscriptions/700/items", headers=ro_hdr).status_code == 200
                assert anon.patch("/api/subscriptions/700", json={"filter_rules": {"ost": True}}, headers=ro_hdr).status_code == 403
                assert anon.post("/api/subscriptions/700/overrides", json={"items": [{"ref_id": "am:US:71", "override": "skip"}]}, headers=ro_hdr).status_code == 403

                assert anon.patch("/api/subscriptions/700", json={"filter_rules": {"ost": True}}, headers=rw_hdr).status_code == 200
                assert anon.post("/api/subscriptions/700/overrides", json={"items": [{"ref_id": "am:US:71", "override": "skip"}]}, headers=rw_hdr).status_code == 200
    finally:
        amp.close()


# ---------------------------------------------------------------------------
# 8. End-to-End BIGBANG-inspired catalog test
# ---------------------------------------------------------------------------


def test_bigbang_e2e_catalog_filters_dedup_and_overrides(tmp_path: Path) -> None:
    """E2E: 2 studio albums, ALIVE, 2 DOME TOUR, 1 OST, 1 compilation, several singles, 1 other_artist."""
    amp = MockCatalogServer()
    try:
        # Order compilation BEFORE studio albums to also stress-test dedup priority in E2E
        amp.register_artist(
            "us",
            "205367461",
            "BIGBANG",
            [
                _mk_album("9001", "THE BEST OF BIGBANG 2006-2014", release_date="2014-11-26", is_compilation=True),
                _mk_album("9002", "Remember", release_date="2008-11-05"),
                _mk_album("9003", "MADE", release_date="2016-12-12"),
                _mk_album("9004", "ALIVE", release_date="2012-02-29"),
                _mk_album("9005", "BIGBANG JAPAN DOME TOUR 2013~2014", release_date="2014-03-19"),
                _mk_album("9006", "BIGBANG JAPAN DOME TOUR 2017 -LAST DANCE-", release_date="2018-03-14"),
                _mk_album("9007", "IRIS (Original Television Soundtrack)", release_date="2009-11-18"),
                _mk_album("9008", "LOSER - Single", release_date="2015-05-01", is_single=True),
                _mk_album("9009", "Still Life - Single", release_date="2022-04-05", is_single=True),
                _mk_album("9010", "Haru Haru (Live) - Single", release_date="2013-01-01", is_single=True),
            ],
        )
        # Compilation (shares ISRCs with studio albums + 1 compilation-exclusive)
        amp.register_tracks(
            "us",
            "9001",
            [
                _mk_track("1001", "Sunset Glow", "THE BEST OF BIGBANG 2006-2014", "9001", isrc="KR_SUNSET", track_no=1),
                _mk_track("1002", "BLUE", "THE BEST OF BIGBANG 2006-2014", "9001", isrc="KR_BLUE", track_no=2),
                _mk_track("1003", "My Heaven (Best Exclusive)", "THE BEST OF BIGBANG 2006-2014", "9001", isrc="KR_HEAVEN", track_no=3),
            ],
        )
        # Studio 1: Remember
        amp.register_tracks(
            "us",
            "9002",
            [
                _mk_track("2001", "Sunset Glow", "Remember", "9002", isrc="KR_SUNSET", track_no=1),
                _mk_track("2002", "Strong Baby", "Remember", "9002", isrc="KR_STRONG", track_no=2),
                _mk_track("2003", "Intro (Guest Interlude)", "Remember", "9002", artist="Guest DJ", isrc="KR_OTHER", track_no=3),
            ],
        )
        # Studio 2: MADE
        amp.register_tracks(
            "us",
            "9003",
            [
                _mk_track("3001", "LOSER", "MADE", "9003", isrc="KR_LOSER", track_no=1),
                _mk_track("3002", "BAE BAE", "MADE", "9003", isrc="KR_BAEBAE", track_no=2),
                _mk_track("3003", "BANG BANG BANG (Remix)", "MADE", "9003", isrc="KR_BBB_RMX", track_no=3),
            ],
        )
        # ALIVE (must NOT be filtered as live!)
        amp.register_tracks(
            "us",
            "9004",
            [
                _mk_track("4001", "Intro (Alive)", "ALIVE", "9004", isrc="KR_INTRO", track_no=1),
                _mk_track("4002", "BLUE", "ALIVE", "9004", isrc="KR_BLUE", track_no=2),
                _mk_track("4003", "FANTASTIC BABY", "ALIVE", "9004", isrc="KR_FB", track_no=3),
            ],
        )
        # DOME TOUR 1 (live, distinct ISRCs)
        amp.register_tracks(
            "us",
            "9005",
            [
                _mk_track("5001", "FANTASTIC BABY", "BIGBANG JAPAN DOME TOUR 2013~2014", "9005", isrc="JP_LIVE_FB1", track_no=1),
                _mk_track("5002", "BLUE", "BIGBANG JAPAN DOME TOUR 2013~2014", "9005", isrc="JP_LIVE_BLUE1", track_no=2),
            ],
        )
        # DOME TOUR 2 (live, distinct ISRCs)
        amp.register_tracks(
            "us",
            "9006",
            [
                _mk_track("6001", "LAST DANCE", "BIGBANG JAPAN DOME TOUR 2017 -LAST DANCE-", "9006", isrc="JP_LIVE_LD2", track_no=1),
            ],
        )
        # OST
        amp.register_tracks(
            "us",
            "9007",
            [
                _mk_track("7001", "Hallelujah", "IRIS (Original Television Soundtrack)", "9007", isrc="KR_OST_HAL", track_no=1),
            ],
        )
        # Singles: 9008 duplicates MADE's LOSER; 9009 standalone studio single; 9010 live single (hits live + single)
        amp.register_tracks(
            "us",
            "9008",
            [_mk_track("8001", "LOSER", "LOSER - Single", "9008", isrc="KR_LOSER", track_no=1)],
        )
        amp.register_tracks(
            "us",
            "9009",
            [_mk_track("90010", "Still Life", "Still Life - Single", "9009", isrc="KR_STILLLIFE", track_no=1)],
        )
        amp.register_tracks(
            "us",
            "9010",
            [_mk_track("90100", "Haru Haru (Live)", "Haru Haru (Live) - Single", "9010", isrc="KR_HH_LIVE", track_no=1)],
        )

        cli, _ = _make_client(tmp_path, amp.base)
        with cli:
            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})
            res = cli.post("/api/subscriptions", json={"artist_id": "205367461", "name": "BIGBANG", "preferred_storefront": "US"})
            assert res.status_code == 200
            sub = res.json()["subscription"]

            # Pending under defaults:
            # Remember(2: Sunset Glow, Strong Baby) + MADE(2: LOSER, BAE BAE) + ALIVE(3: Intro, BLUE, FANTASTIC BABY) + Still Life(1) = 8
            assert sub["pending"] == 8
            # Filtered/skipped:
            # compilation(3) + other_artist(1) + remix(1) + live(3 from dome tours + 1 live single = 4) + ost(1) + duplicate(1: LOSER single) = 11
            assert sub["skipped"] == 11
            assert sub["filtered_counts"]["compilation"] == 3
            assert sub["filtered_counts"]["live"] == 4
            assert sub["filtered_counts"]["ost"] == 1
            assert sub["filtered_counts"]["remix"] == 1
            assert sub["filtered_counts"]["other_artist"] == 1
            assert sub["filtered_counts"]["duplicate"] == 1

            # Verify LOSER studio (MADE) beat LOSER single
            items = {it["apple_song_id"]: it for it in cli.get("/api/subscriptions/205367461/items").json()["items"]}
            assert items["3001"]["state"] == "pending"
            assert items["8001"]["state"] == "skipped" and items["8001"]["is_duplicate"] is True
            assert items["8001"]["duplicate_of_album"] == "MADE"

            # Enable OST -> Hallelujah immediately becomes pending (+1 => 9), no jobs created
            s_ost = cli.patch("/api/subscriptions/205367461", json={"filter_rules": {"ost": True}}).json()["subscription"]
            assert s_ost["pending"] == 9
            assert cli.get("/api/jobs").json()["items"] == []

            # Enable compilation -> only compilation-exclusive My Heaven becomes pending (+1 => 10); Sunset Glow & BLUE deduplicated!
            s_comp = cli.patch("/api/subscriptions/205367461", json={"filter_rules": {"compilation": True}}).json()["subscription"]
            assert s_comp["pending"] == 10
            assert s_comp["duplicates"] == 3  # LOSER single + Sunset Glow comp + BLUE comp

            # Enable live -> 3 DOME TOUR tracks + 1 live single (since single is on) enter pending (+4 => 14)
            s_live = cli.patch("/api/subscriptions/205367461", json={"filter_rules": {"live": True}}).json()["subscription"]
            assert s_live["pending"] == 14

            # Manually allow Guest Interlude & skip Still Life -> net 0 change (still 14), both reflect overrides
            cli.post(
                "/api/subscriptions/205367461/overrides",
                json={"items": [{"ref_id": "am:US:2003", "override": "allow"}, {"ref_id": "am:US:90010", "override": "skip"}]},
            )
            items2 = {it["apple_song_id"]: it for it in cli.get("/api/subscriptions/205367461/items").json()["items"]}
            assert items2["2003"]["state"] == "pending" and items2["2003"]["manual_override"] == "allow"
            assert items2["90010"]["state"] == "skipped" and items2["90010"]["manual_override"] == "skip"
            assert cli.get("/api/jobs").json()["items"] == []

            # Enqueue pending -> exactly 14 unique jobs, zero duplicate ISRCs
            enq = cli.post("/api/subscriptions/205367461/enqueue").json()
            assert enq["queued"] == 14
            jobs = cli.get("/api/jobs").json()["items"]
            isrcs = [j["payload"]["isrc"] for j in jobs]
            assert len(isrcs) == len(set(isrcs)) == 14
    finally:
        amp.close()


# ---------------------------------------------------------------------------
# 9. Rework 1: Shared tracks across artists (composite PK), atomic migration & real v0.7.2 compatibility
# ---------------------------------------------------------------------------


def test_shared_album_across_two_artists_isolated_state_dedup_enqueue_and_cascade_delete(tmp_path: Path) -> None:
    amp = MockCatalogServer()
    try:
        shared_ost = _mk_album("900", "Shared Movie OST", artist="ArtistAlpha & ArtistBeta")
        for aid, name in (("1", "ArtistAlpha"), ("2", "ArtistBeta")):
            own = _mk_album(f"9{aid}", f"Own {name}", artist=name)
            amp.register_artist("us", aid, name, [own, shared_ost])
            amp.register_tracks("us", f"9{aid}", [_mk_track(f"70{aid}", f"Own {name}", f"Own {name}", f"9{aid}", artist=name, isrc=f"OWN{aid}")])
        amp.register_tracks(
            "us",
            "900",
            [
                _mk_track("801", "Song A", "Shared Movie OST", "900", artist="ArtistAlpha", isrc="SA", track_no=1),
                _mk_track("802", "Song B", "Shared Movie OST", "900", artist="ArtistBeta", isrc="SB", track_no=2),
                _mk_track("803", "Duet Theme", "Shared Movie OST", "900", artist="ArtistAlpha & ArtistBeta", isrc="SDUET", track_no=3),
            ],
        )

        # Also register TW catalog for ArtistAlpha to verify storefront switch works with shared ref_id still in ArtistBeta
        amp.register_artist("tw", "1", "ArtistAlpha", [_mk_album("91", "Own ArtistAlpha TW", artist="ArtistAlpha")])
        amp.register_tracks("tw", "91", [_mk_track("711", "Own ArtistAlpha TW", "Own ArtistAlpha TW", "91", artist="ArtistAlpha", isrc="OWN1TW", storefront="tw")])

        cli, _ = _make_client(tmp_path, amp.base)
        with cli:
            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})

            # Both artists subscribe cleanly without UNIQUE constraint failure
            r1 = cli.post("/api/subscriptions", json={"artist_id": "1", "name": "ArtistAlpha", "preferred_storefront": "US", "filter_rules": {"ost": True}})
            r2 = cli.post("/api/subscriptions", json={"artist_id": "2", "name": "ArtistBeta", "preferred_storefront": "US", "filter_rules": {"ost": True}})
            assert r1.status_code == 200, r1.text
            assert r2.status_code == 200, r2.text

            # Each artist has its own row for shared ref_id am:US:803; manual override on artist 1 does NOT leak to artist 2
            cli.post("/api/subscriptions/1/overrides", json={"items": [{"ref_id": "am:US:803", "override": "skip"}]})
            it1 = {i["ref_id"]: i for i in cli.get("/api/subscriptions/1/items").json()["items"]}
            it2 = {i["ref_id"]: i for i in cli.get("/api/subscriptions/2/items").json()["items"]}
            assert it1["am:US:803"]["manual_override"] == "skip" and it1["am:US:803"]["state"] == "skipped"
            assert it2["am:US:803"]["manual_override"] == "" and it2["am:US:803"]["state"] == "pending"

            # Re-allow on artist 1, then enqueue-all -> shared song am:US:803 produces ONLY ONE download job!
            cli.post("/api/subscriptions/1/overrides", json={"items": [{"ref_id": "am:US:803", "override": "default"}]})
            enq = cli.post("/api/subscriptions/enqueue-all").json()
            jobs = cli.get("/api/jobs").json()["items"]
            duet_jobs = [j for j in jobs if j["payload"]["isrc"] == "SDUET"]
            assert len(duet_jobs) == 1
            assert enq["queued"] == 5  # Own1, Own2, SongA, SongB, Duet(x1)

            # Both artists show am:US:803 as queued
            it1 = {i["ref_id"]: i for i in cli.get("/api/subscriptions/1/items").json()["items"]}
            it2 = {i["ref_id"]: i for i in cli.get("/api/subscriptions/2/items").json()["items"]}
            assert it1["am:US:803"]["state"] == "queued"
            assert it2["am:US:803"]["state"] == "queued"

            # Once Duet Theme is imported into /music, BOTH artists show it as imported!
            _make_flac(
                tmp_path / "music" / "A" / "ArtistAlpha" / "Shared Movie OST" / "ArtistAlpha - Duet Theme.flac",
                title="Duet Theme",
                artist="ArtistAlpha & ArtistBeta",
                album="Shared Movie OST",
                isrc="SDUET",
            )
            cli.post("/api/library/scan")
            it1 = {i["ref_id"]: i for i in cli.get("/api/subscriptions/1/items").json()["items"]}
            it2 = {i["ref_id"]: i for i in cli.get("/api/subscriptions/2/items").json()["items"]}
            assert it1["am:US:803"]["state"] == "imported"
            assert it2["am:US:803"]["state"] == "imported"

            # Storefront switch on ArtistAlpha works without disturbing ArtistBeta
            sw = cli.patch("/api/subscriptions/1", json={"preferred_storefront": "TW"})
            assert sw.status_code == 200, sw.text

            # Deleting ArtistAlpha cascades ONLY ArtistAlpha's rows; ArtistBeta keeps all its shared rows!
            assert cli.delete("/api/subscriptions/1").status_code == 200
            it2_after = {i["ref_id"]: i for i in cli.get("/api/subscriptions/2/items").json()["items"]}
            assert "am:US:803" in it2_after and it2_after["am:US:803"]["state"] == "imported"
            assert "am:US:802" in it2_after
    finally:
        amp.close()


def test_subscription_items_pk_migration_atomic_rollback_and_real_v072_compatibility(tmp_path: Path) -> None:
    db_path = tmp_path / "data" / "auretone.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)

    # 1) Seed an authentic v0.7.2 database with single-column ref_id PRIMARY KEY
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        PRAGMA foreign_keys = ON;
        CREATE TABLE subscriptions (
            artist_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            preferred_storefront TEXT NOT NULL DEFAULT '',
            include_singles INTEGER NOT NULL DEFAULT 1,
            skip_soundtracks INTEGER NOT NULL DEFAULT 1,
            artist_match_only INTEGER NOT NULL DEFAULT 1,
            enabled INTEGER NOT NULL DEFAULT 1,
            last_sync_at INTEGER NOT NULL DEFAULT 0,
            last_error TEXT NOT NULL DEFAULT '',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE TABLE subscription_items (
            ref_id TEXT PRIMARY KEY,
            artist_id TEXT NOT NULL REFERENCES subscriptions(artist_id) ON DELETE CASCADE,
            apple_song_id TEXT NOT NULL DEFAULT '',
            isrc TEXT NOT NULL DEFAULT '',
            title TEXT NOT NULL,
            artist TEXT NOT NULL,
            album TEXT NOT NULL DEFAULT '',
            album_id TEXT NOT NULL DEFAULT '',
            genre TEXT NOT NULL DEFAULT '',
            release_date TEXT NOT NULL DEFAULT '',
            is_single INTEGER NOT NULL DEFAULT 0,
            duration_ms INTEGER NOT NULL DEFAULT 0,
            track_no INTEGER NOT NULL DEFAULT 0,
            disc_no INTEGER NOT NULL DEFAULT 1,
            audio_traits_json TEXT NOT NULL DEFAULT '[]',
            cover_url TEXT NOT NULL DEFAULT '',
            view_url TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT 'pending',
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE TABLE synced_albums (
            artist_id TEXT NOT NULL REFERENCES subscriptions(artist_id) ON DELETE CASCADE,
            album_id TEXT NOT NULL,
            synced_at INTEGER NOT NULL,
            PRIMARY KEY (artist_id, album_id)
        );
        INSERT INTO subscriptions VALUES ('10', 'OldSingerA', 'US', 1, 1, 1, 1, 100, '', 100, 100);
        INSERT INTO subscriptions VALUES ('20', 'OldSingerB', 'US', 1, 1, 1, 1, 100, '', 100, 100);
        INSERT INTO subscription_items (ref_id, artist_id, apple_song_id, isrc, title, artist, album, album_id, state, created_at, updated_at)
        VALUES
            ('am:US:1001', '10', '1001', 'ISRC1001', 'Legacy Song 1', 'OldSingerA', 'Album A', '501', 'pending', 100, 100),
            ('am:US:1002', '20', '1002', 'ISRC1002', 'Legacy Song 2', 'OldSingerB', 'Album B', '502', 'imported', 100, 100);
        """
    )
    conn.close()

    # 2) Simulate mid-migration failure: transaction MUST roll back with zero data loss and no leftover v2 table
    class FailingDatabase(Database):
        def _after_sub_items_copy_hook(self, _conn: sqlite3.Connection) -> None:
            raise RuntimeError("simulated mid-migration crash")

    with pytest.raises(RuntimeError, match="simulated mid-migration crash"):
        FailingDatabase(db_path)

    chk = sqlite3.connect(str(db_path))
    tables = {r[0] for r in chk.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    assert "subscription_items" in tables
    assert "subscription_items_v2" not in tables
    rows_after_fail = chk.execute("SELECT artist_id, ref_id FROM subscription_items ORDER BY artist_id").fetchall()
    assert rows_after_fail == [("10", "am:US:1001"), ("20", "am:US:1002")]
    pk_after_fail = [r[1] for r in chk.execute("PRAGMA table_info(subscription_items)").fetchall() if r[5] > 0]
    assert pk_after_fail == ["ref_id"]  # rolled back cleanly!
    chk.close()

    # 3) Run real migration twice (idempotent), verify composite PK & FK cascade
    db = Database(db_path)
    db.init_schema()
    with db.read() as c:
        pk_cols = [
            r["name"]
            for r in sorted(
                (r for r in c.execute("PRAGMA table_info(subscription_items)").fetchall() if r["pk"] > 0),
                key=lambda r: r["pk"],
            )
        ]
        assert pk_cols == ["artist_id", "ref_id"]
        assert c.execute("SELECT COUNT(*) FROM subscription_items").fetchone()[0] == 2
        fks = c.execute("PRAGMA foreign_key_list(subscription_items)").fetchall()
        assert any(fk["table"] == "subscriptions" and fk["on_delete"].upper() == "CASCADE" for fk in fks)

    # 4) Real v0.7.2 rollback compatibility: load actual git show v0.7.2:backend/{db,apple/subscriptions}.py and run list/sync/enqueue!
    v072_dir = tmp_path / "v072_pkg"
    for rel in ("backend/db.py", "backend/apple/subscriptions.py"):
        shown = subprocess.run(["git", "show", f"v0.7.2:{rel}"], capture_output=True, text=True, check=False)
        if shown.returncode != 0:
            pytest.skip("the v0.7.2 tag is not available in this checkout")
        src = shown.stdout
        out = v072_dir / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(src, encoding="utf-8")

    amp = MockCatalogServer()
    try:
        amp.register_artist("us", "10", "OldSingerA", [_mk_album("503", "New Album A", artist="OldSingerA")])
        amp.register_tracks("us", "503", [_mk_track("1003", "New Track A", "New Album A", "503", artist="OldSingerA", isrc="ISRC1003")])
        # Execute real v0.7.2 Database & SubscriptionService in an isolated subprocess with v0.7.2 modules loaded first
        code = f"""
import importlib.util, sys
from pathlib import Path

def load_mod(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod

v_db = load_mod("v072_db", {str(v072_dir / "backend/db.py")!r})
sys.modules["backend.db"] = v_db
v_sub = load_mod("v072_subs", {str(v072_dir / "backend/apple/subscriptions.py")!r})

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
amp_cli = AmpCatalogClient(cfg)
hiro = HiroRunner(cfg)
scanner = LibraryScanner(db, cfg)
queue = JobQueueWorker(db, cfg, pool, amp_cli, hiro, scanner)
subs = v_sub.SubscriptionService(db, pool, amp_cli, queue)

listed = subs.list_subscriptions()
assert len(listed) == 2, listed
synced = subs.sync_subscription("10")
assert synced["pending"] == 2, synced
enq = subs.enqueue_pending(artist_id="10")
assert enq["queued"] == 2, enq
print("V072_COMPAT_OK")
"""
        proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"v0.7.2 compat failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"
        assert "V072_COMPAT_OK" in proc.stdout
    finally:
        amp.close()


# ---------------------------------------------------------------------------
# 10. Rework 1: Unified library matcher (live reaches download; studio vs single ISRC stays imported)
# ---------------------------------------------------------------------------


def test_live_song_reaches_download_and_becomes_imported_and_reverse_studio_pending(tmp_path: Path) -> None:
    from backend.apple.hiro_runner import HiroDownloadResult

    amp = MockCatalogServer()
    try:
        amp.register_artist(
            "us",
            "810",
            "StageArtist",
            [
                _mk_album("811", "Studio LP", artist="StageArtist"),
                _mk_album("812", "World Tour 2024 Live", artist="StageArtist"),
            ],
        )
        amp.register_tracks("us", "811", [_mk_track("8101", "Hit", "Studio LP", "811", artist="StageArtist", isrc="ISRC_STUDIO")])
        amp.register_tracks("us", "812", [_mk_track("8102", "Hit", "World Tour 2024 Live", "812", artist="StageArtist", isrc="ISRC_LIVE")])

        # Put studio "Hit" in /music before subscribing
        _make_flac(
            tmp_path / "music" / "S" / "StageArtist" / "Studio LP" / "StageArtist - Hit.flac",
            title="Hit",
            artist="StageArtist",
            album="Studio LP",
            isrc="ISRC_STUDIO",
        )

        cli, app = _make_client(tmp_path, amp.base)
        with cli:
            rt = app.state.rt
            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})
            cli.post("/api/library/scan")

            # Add a fake ready account & fake hiro downloader that writes a real FLAC file
            state_dir = tmp_path / "data" / "accounts" / "us_acc"
            state_dir.mkdir(parents=True, exist_ok=True)
            (state_dir / "session.json").write_text('{"storefront": "US"}', encoding="utf-8")
            rt.pool.add_account(label="US Test", storefront="US", state_dir=str(state_dir))

            downloaded_urls: list[str] = []

            def fake_download(url: str, _sdir: Path, out_dir: Path, quality_chain=None) -> HiroDownloadResult:
                downloaded_urls.append(url)
                out_dir.mkdir(parents=True, exist_ok=True)
                raw = out_dir / "downloaded.flac"
                _make_flac(raw, title="Hit", artist="StageArtist", album="World Tour 2024 Live", isrc="ISRC_LIVE")
                return HiroDownloadResult(audio_path=raw, effective_quality="alac")

            rt.hiro.download_track = fake_download

            # Subscribe with live=True -> studio Hit is imported, live Hit is pending
            r = cli.post(
                "/api/subscriptions",
                json={"artist_id": "810", "name": "StageArtist", "preferred_storefront": "US", "filter_rules": {"live": True}},
            )
            assert r.status_code == 200
            sub = r.json()["subscription"]
            assert (sub["imported"], sub["pending"]) == (1, 1)

            # Enqueue & actually process the job -> MUST reach download (NOT skipped_duplicate!) and become imported!
            enq = cli.post("/api/subscriptions/810/enqueue").json()
            assert enq["queued"] == 1
            job_res = rt.queue.process_job(enq["job_ids"][0])
            assert job_res.get("ok") is True
            assert job_res.get("action") != "skipped_duplicate"
            assert len(downloaded_urls) == 1

            [sub_after] = cli.get("/api/subscriptions").json()["items"]
            assert (sub_after["imported"], sub_after["queued"], sub_after["pending"]) == (2, 0, 0)

            # Verify find_existing_track doesn't stop at LIMIT 1 when both live and studio exist in tracks
            assert rt.queue.find_existing_track({"title": "Hit", "artist": "StageArtist", "album": "Studio LP"}) is not None
            assert rt.queue.find_existing_track({"title": "Hit", "artist": "StageArtist", "album": "World Tour 2024 Live"}) is not None
            assert rt.queue.find_existing_track({"title": "Hit (Instrumental)", "artist": "StageArtist", "album": "Studio LP"}) is None
            assert rt.queue.find_existing_track({"title": "Hit (Demo)", "artist": "StageArtist", "album": "Studio LP"}) is None
            assert rt.queue.find_existing_track({"title": "Hit (Remix)", "artist": "StageArtist", "album": "Studio LP"}) is None

            # Reverse case: ONLY live version in /music -> studio version MUST remain pending!
            studio_file = tmp_path / "music" / "S" / "StageArtist" / "Studio LP" / "StageArtist - Hit.flac"
            studio_file.unlink()
            cli.post("/api/library/scan")
            [sub_rev] = cli.get("/api/subscriptions").json()["items"]
            assert (sub_rev["imported"], sub_rev["pending"]) == (1, 1)
            by_id = {it["apple_song_id"]: it for it in cli.get("/api/subscriptions/810/items").json()["items"]}
            assert by_id["8102"]["state"] == "imported"
            assert by_id["8101"]["state"] == "pending"
    finally:
        amp.close()


def test_single_vs_album_distinct_isrc_stays_imported_across_upgrade(tmp_path: Path) -> None:
    amp = MockCatalogServer()
    try:
        amp.register_artist(
            "us",
            "820",
            "ReissueArtist",
            [
                _mk_album("821", "Starlight - Single", artist="ReissueArtist", is_single=True),
                _mk_album("822", "Starlight Album", artist="ReissueArtist"),
            ],
        )
        # Single and Album editions have DIFFERENT ISRCs (common in Apple Music catalog)
        amp.register_tracks("us", "821", [_mk_track("8201", "Starlight", "Starlight - Single", "821", artist="ReissueArtist", isrc="ISRC_SINGLE")])
        amp.register_tracks("us", "822", [_mk_track("8202", "Starlight", "Starlight Album", "822", artist="ReissueArtist", isrc="ISRC_ALBUM")])

        # Local library holds the Album edition (ISRC_ALBUM)
        _make_flac(
            tmp_path / "music" / "R" / "ReissueArtist" / "Starlight Album" / "ReissueArtist - Starlight.flac",
            title="Starlight",
            artist="ReissueArtist",
            album="Starlight Album",
            isrc="ISRC_ALBUM",
        )

        # Pre-seed an old DB where the Single (ISRC_SINGLE) was recorded as imported
        data_dir = tmp_path / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(data_dir / "auretone.db"))
        conn.executescript(
            """
            CREATE TABLE subscriptions (
                artist_id TEXT PRIMARY KEY, name TEXT NOT NULL, preferred_storefront TEXT NOT NULL DEFAULT '',
                include_singles INTEGER NOT NULL DEFAULT 1, skip_soundtracks INTEGER NOT NULL DEFAULT 1,
                artist_match_only INTEGER NOT NULL DEFAULT 1, enabled INTEGER NOT NULL DEFAULT 1,
                last_sync_at INTEGER NOT NULL DEFAULT 0, last_error TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
            );
            CREATE TABLE subscription_items (
                ref_id TEXT PRIMARY KEY, artist_id TEXT NOT NULL REFERENCES subscriptions(artist_id) ON DELETE CASCADE,
                apple_song_id TEXT NOT NULL DEFAULT '', isrc TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL, artist TEXT NOT NULL, album TEXT NOT NULL DEFAULT '',
                album_id TEXT NOT NULL DEFAULT '', genre TEXT NOT NULL DEFAULT '',
                release_date TEXT NOT NULL DEFAULT '', is_single INTEGER NOT NULL DEFAULT 0,
                duration_ms INTEGER NOT NULL DEFAULT 0, track_no INTEGER NOT NULL DEFAULT 0,
                disc_no INTEGER NOT NULL DEFAULT 1, audio_traits_json TEXT NOT NULL DEFAULT '[]',
                cover_url TEXT NOT NULL DEFAULT '', view_url TEXT NOT NULL DEFAULT '',
                state TEXT NOT NULL DEFAULT 'pending', created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
            );
            CREATE TABLE synced_albums (
                artist_id TEXT NOT NULL REFERENCES subscriptions(artist_id) ON DELETE CASCADE,
                album_id TEXT NOT NULL, synced_at INTEGER NOT NULL, PRIMARY KEY (artist_id, album_id)
            );
            INSERT INTO subscriptions VALUES ('820', 'ReissueArtist', 'US', 1, 1, 1, 1, 100, '', 100, 100);
            INSERT INTO synced_albums VALUES ('820', '821', 100);
            INSERT INTO subscription_items
                (ref_id, artist_id, apple_song_id, isrc, title, artist, album, album_id, is_single, state, created_at, updated_at)
            VALUES
                ('am:US:8201', '820', '8201', 'ISRC_SINGLE', 'Starlight', 'ReissueArtist', 'Starlight - Single', '821', 1, 'imported', 100, 100);
            """
        )
        conn.close()

        cli, app = _make_client(tmp_path, amp.base)
        with cli:
            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})
            cli.post("/api/library/scan")

            # Immediately after upgrade, imported single MUST stay imported (NOT flip to pending!)
            [sub_before] = cli.get("/api/subscriptions").json()["items"]
            assert sub_before["imported"] == 1
            assert sub_before["pending"] == 0

            # Verify library_matcher and find_existing_track agree across studio/single/live/instrumental/demo/remix
            q = app.state.rt.queue
            matcher = q.library_matcher()
            probes = [
                {"title": "Starlight", "artist": "ReissueArtist", "album": "Starlight - Single", "isrc": "ISRC_SINGLE"},
                {"title": "Starlight", "artist": "ReissueArtist", "album": "Starlight Album", "isrc": "ISRC_ALBUM"},
                {"title": "Starlight", "artist": "ReissueArtist", "album": "World Tour 2024 Live", "isrc": "ISRC_LIVE"},
                {"title": "Starlight (Instrumental)", "artist": "ReissueArtist", "album": "Starlight Album", "isrc": "ISRC_INST"},
                {"title": "Starlight (Demo)", "artist": "ReissueArtist", "album": "Starlight Album", "isrc": "ISRC_DEMO"},
                {"title": "Starlight (Remix)", "artist": "ReissueArtist", "album": "Starlight Album", "isrc": "ISRC_RMX"},
            ]
            assert [matcher(p) for p in probes] == [q.find_existing_track(p) is not None for p in probes]
            assert [matcher(p) for p in probes] == [True, True, False, False, False, False]

            # Sync after upgrade: still 0 pending (no imported reverted!)
            sync_res = cli.post("/api/subscriptions/820/sync").json()["subscription"]
            assert sync_res["pending"] == 0
            assert sync_res["imported"] >= 1
    finally:
        amp.close()


# ---------------------------------------------------------------------------
# 11. Rework 1: Storefront switch empty catalog & sync mid-flight race guards
# ---------------------------------------------------------------------------


def test_storefront_switch_empty_catalog_preserves_existing_list(tmp_path: Path) -> None:
    amp = MockCatalogServer()
    try:
        amp.register_artist("us", "830", "GeoArtist", [_mk_album("831", "US Album", artist="GeoArtist")])
        amp.register_tracks("us", "831", [_mk_track("8301", "US Track", "US Album", "831", artist="GeoArtist", isrc="GEO01")])
        # KR storefront has empty album list for this artist
        amp.register_artist("kr", "830", "GeoArtist", [])

        cli, _ = _make_client(tmp_path, amp.base)
        with cli:
            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})
            cli.post("/api/subscriptions", json={"artist_id": "830", "name": "GeoArtist", "preferred_storefront": "US"})

            res = cli.patch("/api/subscriptions/830", json={"preferred_storefront": "KR"})
            assert res.status_code == 400
            assert "区服 KR 没有这位歌手的专辑，已保留原有列表" in res.text

            [sub] = cli.get("/api/subscriptions").json()["items"]
            assert sub["preferred_storefront"] == "US"
            assert sub["pending"] == 1
            items = cli.get("/api/subscriptions/830/items").json()["items"]
            assert [it["ref_id"] for it in items] == ["am:US:8301"]
    finally:
        amp.close()


def test_sync_aborts_cleanly_if_unsubscribed_or_storefront_changed_mid_fetch(tmp_path: Path) -> None:
    amp = MockCatalogServer()
    try:
        amp.register_artist("us", "840", "RaceArtist", [_mk_album("841", "US Album", artist="RaceArtist")])
        amp.register_tracks("us", "841", [_mk_track("8401", "US Song", "US Album", "841", artist="RaceArtist", isrc="RC01")])
        amp.register_artist("tw", "840", "RaceArtist", [_mk_album("842", "TW Album", artist="RaceArtist")])
        amp.register_tracks("tw", "842", [_mk_track("8402", "TW Song", "TW Album", "842", artist="RaceArtist", isrc="RC02", storefront="tw")])

        cli, app = _make_client(tmp_path, amp.base)
        with cli:
            rt = app.state.rt
            cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})

            # Case A: subscription deleted while sync is fetching album tracks -> aborts cleanly, no 500 / FK error!
            cli.post("/api/subscriptions", json={"artist_id": "840", "name": "RaceArtist", "preferred_storefront": "US", "sync_now": False})
            orig_album_tracks = rt.amp.album_tracks

            def delete_mid_fetch(album_id: str, sf: str, lang: str):
                trs = orig_album_tracks(album_id, sf, lang)
                rt.subs.remove_subscription("840")
                return trs

            rt.amp.album_tracks = delete_mid_fetch
            res_a = cli.post("/api/subscriptions/840/sync")
            assert res_a.status_code == 200, res_a.text
            assert res_a.json()["subscription"].get("aborted") is True
            assert cli.get("/api/subscriptions").json()["items"] == []
            with rt.db.read() as c:
                assert c.execute("SELECT COUNT(*) FROM subscription_items WHERE artist_id = '840'").fetchone()[0] == 0

            # Case B: storefront switched to TW while US sync is fetching -> US tracks are NOT written into TW list!
            rt.amp.album_tracks = orig_album_tracks
            cli.post("/api/subscriptions", json={"artist_id": "840", "name": "RaceArtist", "preferred_storefront": "US", "sync_now": False})
            switched = False

            def switch_sf_mid_fetch(album_id: str, sf: str, lang: str):
                nonlocal switched
                trs = orig_album_tracks(album_id, sf, lang)
                if not switched and sf == "US":
                    switched = True
                    rt.subs.update_subscription("840", preferred_storefront="TW")
                return trs

            rt.amp.album_tracks = switch_sf_mid_fetch
            res_b = cli.post("/api/subscriptions/840/sync")
            assert res_b.status_code == 200, res_b.text
            assert res_b.json()["subscription"].get("aborted") is True
            assert res_b.json()["subscription"].get("reason") == "storefront_changed"
            items_b = cli.get("/api/subscriptions/840/items").json()["items"]
            assert [it["ref_id"] for it in items_b] == ["am:TW:8402"]
    finally:
        amp.close()
