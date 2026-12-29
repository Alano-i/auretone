"""Tests for metadata completeness fallbacks, embedded-first lyrics, subscription genre, and Audit Tab 4 enrichment."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from fastapi.testclient import TestClient
from mutagen.flac import FLAC
from mutagen.mp4 import MP4, MP4Cover
from PIL import Image

from backend.app import create_app
from backend.config import AuretoneConfig
from backend.pipeline.audio import ttml_to_lrc, write_tags_and_cover
from tests.test_multi_region_pipeline import FAKE_HIRO


def _make_cover_bytes(color: tuple[int, int, int] = (40, 140, 220)) -> bytes:
    img = Image.new("RGB", (600, 600), color=color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _make_alac_with_embedded_media(dst: Path, *, lyrics_text: str, cover_bytes: bytes) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=0.25",
            "-c:a", "alac",
            "-metadata", "title=Foreign Dirty Title",
            "-metadata", "genre=Wrong Foreign Genre",
            "-metadata", "comment=Unwanted Dirty Comment",
            str(dst),
        ],
        check=True,
    )
    mp4 = MP4(str(dst))
    if lyrics_text:
        mp4["\xa9lyr"] = [lyrics_text]
    if cover_bytes:
        mp4["covr"] = [MP4Cover(cover_bytes, imageformat=MP4Cover.FORMAT_JPEG)]
    mp4.save()


def _make_plain_flac(dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=0.25",
            "-c:a", "flac",
            str(dst),
        ],
        check=True,
    )


class FlakyAndRichAmpServer:
    """Mock Apple Music Catalog & CDN server testing cover retries, minimal-payload enrichment, and audit backfill."""

    def __init__(self) -> None:
        self.cover_bytes = _make_cover_bytes((220, 60, 90))
        self.cover_attempts = 0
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
                parsed = urllib.parse.urlsplit(self.path)
                p = parsed.path
                qs = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}

                # 1200x1200 fails once (simulating transient CDN error) and succeeds on retry
                if p == "/art/1200x1200bb.jpg":
                    parent.cover_attempts += 1
                    if parent.cover_attempts == 1:
                        self.send_response(503)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(parent.cover_bytes)))
                    self.end_headers()
                    self.wfile.write(parent.cover_bytes)
                    return

                # Artist subscription endpoints (with genre populated!)
                if p == "/v1/catalog/us/artists/300117743":
                    return self._json(200, {"data": [{"id": "300117743", "attributes": {"name": "周杰伦", "genreNames": ["国语流行"]}}]})
                if p == "/v1/catalog/us/artists/300117743/albums":
                    return self._json(
                        200,
                        {"data": [{"id": "9001", "attributes": {"name": "范特西", "artistName": "周杰伦", "releaseDate": "2001-09-14"}}]},
                    )
                if p == "/v1/catalog/us/albums/9001/tracks":
                    return self._json(
                        200,
                        {
                            "data": [
                                {
                                    "id": "777001",
                                    "attributes": {
                                        "name": "爱在西元前",
                                        "artistName": "周杰伦",
                                        "albumName": "范特西",
                                        "albumArtistName": "周杰伦",
                                        "isrc": "TWK970100101",
                                        "genreNames": ["国语流行"],
                                        "releaseDate": "2001-09-14",
                                        "trackNumber": 1,
                                        "discNumber": 1,
                                        "durationInMillis": 234000,
                                        "hasLyrics": True,
                                        "url": "https://music.apple.com/us/album/fantasy/9001?i=777001",
                                        "artwork": {"width": 1200, "height": 1200, "url": f"{parent.base}/art/{{w}}x{{h}}bb.jpg"},
                                    },
                                }
                            ]
                        },
                    )

                # Direct song lookup for minimal payload enrichment (only view_url / song_id given)
                if p == "/v1/catalog/us/songs/777002":
                    return self._json(
                        200,
                        {
                            "data": [
                                {
                                    "id": "777002",
                                    "attributes": {
                                        "name": "简单爱",
                                        "artistName": "周杰伦",
                                        "albumName": "范特西",
                                        "albumArtistName": "周杰伦",
                                        "isrc": "TWK970100103",
                                        "genreNames": ["国语流行"],
                                        "releaseDate": "2001-09-14",
                                        "trackNumber": 3,
                                        "discNumber": 1,
                                        "durationInMillis": 270000,
                                        "hasLyrics": True,
                                        "url": "https://music.apple.com/us/album/fantasy/9001?i=777002",
                                        "artwork": {"width": 1200, "height": 1200, "url": f"{parent.base}/art/{{w}}x{{h}}bb.jpg"},
                                    },
                                }
                            ]
                        },
                    )

                # ISRC lookups for Library Audit enrichment
                if p == "/v1/catalog/us/songs" and qs.get("filter[isrc]") == "ISRC_HAS_LYRICS":
                    return self._json(
                        200,
                        {
                            "data": [
                                {
                                    "id": "888001",
                                    "attributes": {
                                        "name": "夜曲",
                                        "artistName": "周杰伦",
                                        "albumName": "十一月的萧邦",
                                        "albumArtistName": "周杰伦",
                                        "isrc": "ISRC_HAS_LYRICS",
                                        "genreNames": ["国语流行"],
                                        "releaseDate": "2005-11-01",
                                        "trackNumber": 1,
                                        "discNumber": 1,
                                        "hasLyrics": True,
                                        "audioTraits": ["hi-res-lossless"],
                                        "url": "https://music.apple.com/us/album/nov/8800?i=888001",
                                        "artwork": {"width": 1200, "height": 1200, "url": f"{parent.base}/art/{{w}}x{{h}}bb.jpg"},
                                    },
                                }
                            ]
                        },
                    )

                if p == "/v1/catalog/us/songs" and qs.get("filter[isrc]") == "ISRC_NO_LYRICS":
                    return self._json(
                        200,
                        {
                            "data": [
                                {
                                    "id": "888002",
                                    "attributes": {
                                        "name": "海角七号序曲",
                                        "artistName": "吕圣斐",
                                        "albumName": "配乐集",
                                        "albumArtistName": "吕圣斐",
                                        "isrc": "ISRC_NO_LYRICS",
                                        "genreNames": ["Instrumental"],
                                        "releaseDate": "2008-10-01",
                                        "trackNumber": 2,
                                        "discNumber": 1,
                                        "hasLyrics": False,
                                        "url": "https://music.apple.com/us/album/inst/8801?i=888002",
                                        "artwork": {"width": 1200, "height": 1200, "url": f"{parent.base}/art/{{w}}x{{h}}bb.jpg"},
                                    },
                                }
                            ]
                        },
                    )

                self._json(404, {"errors": [{"status": "404"}]})

        return Handler

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


def test_ttml_to_lrc_supports_milliseconds_and_untimed_plain_lyrics() -> None:
    ms_ttml = """<tt xmlns="http://www.w3.org/ns/ttml"><body><div>
      <p begin="12500ms">第一句毫秒时间轴</p>
      <p begin="00:00:18.05">第二句标准时间轴</p>
    </div></body></tt>"""
    out_timed = ttml_to_lrc(ms_ttml)
    assert "[00:12.50]第一句毫秒时间轴" in out_timed
    assert "[00:18.05]第二句标准时间轴" in out_timed

    untimed_ttml = """<tt xmlns="http://www.w3.org/ns/ttml"><body><div>
      <p>没有时间戳的第一行静态歌词</p>
      <p>没有时间戳的第二行静态歌词</p>
    </div></body></tt>"""
    out_plain = ttml_to_lrc(untimed_ttml)
    assert "没有时间戳的第一行静态歌词\n没有时间戳的第二行静态歌词\n" == out_plain


def test_embedded_m4a_lyrics_cover_fallback_subscription_genre_and_minimal_payload(
    tmp_path: Path,
    monkeypatch,
) -> None:
    os.chmod(FAKE_HIRO, 0o755)
    amp = FlakyAndRichAmpServer()
    try:
        # Hiro outputs an M4A with NO sidecar .ttml/.lrc/.jpg, ONLY embedded ©lyr (TTML XML) and covr!
        embedded_ttml = """<tt xmlns="http://www.w3.org/ns/ttml"><body><div>
          <p begin="00:00:08.200">古巴比伦王颁布了汉谟拉比法典</p>
        </div></body></tt>"""
        src_m4a = tmp_path / "hiro_embedded_only.m4a"
        _make_alac_with_embedded_media(src_m4a, lyrics_text=embedded_ttml, cover_bytes=_make_cover_bytes())
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_m4a))
        monkeypatch.delenv("FAKE_HIRO_TTML_FILE", raising=False)

        cfg = AuretoneConfig(
            data_dir=tmp_path / "data",
            music_dir=tmp_path / "music",
            admin_user="admin",
            admin_password="admin-password",
            hiro_bin=str(FAKE_HIRO),
            amp_api_base=amp.base,
            amp_token_override="fake-jwt",
            start_worker=False,
        )
        us_dir = cfg.accounts_dir / "us-main"
        us_dir.mkdir(parents=True, exist_ok=True)
        (us_dir / "session.json").write_text(json.dumps({"storefront": "143441-1,31"}), encoding="utf-8")

        app = create_app(cfg)
        rt = app.state.rt
        with TestClient(app) as client:
            assert client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200

            # Case A: Artist subscription preserves `genre` and extracts embedded TTML -> embedded LRC in FLAC (no sidecar .lrc)
            sub = client.post("/api/subscriptions", json={"artist_id": "300117743", "name": "周杰伦", "preferred_storefront": "US"})
            assert sub.status_code == 200
            items = client.get("/api/subscriptions/300117743/items").json()["items"]
            assert len(items) == 1
            assert items[0]["genre"] == "国语流行"

            enq = client.post("/api/subscriptions/300117743/enqueue").json()
            assert enq["queued"] == 1
            r1 = rt.queue.process_job(enq["job_ids"][0])
            assert r1["ok"] is True, r1
            assert r1["has_cover"] is True
            assert r1["has_embedded_lyrics"] is True
            assert r1["has_lrc"] is False

            flac1 = cfg.music_dir / r1["file_path"]
            assert not flac1.with_suffix(".lrc").exists()
            fl1 = FLAC(str(flac1))
            assert fl1["genre"] == ["国语流行"]
            assert "[00:08.20]古巴比伦王颁布了汉谟拉比法典" in fl1["lyrics"][0]
            assert "comment" not in fl1  # Foreign dirty tags stripped cleanly!
            assert len(fl1.pictures) == 1

            # Case B: Minimal payload (only title + view_url, Hiro source has NO embedded cover, CDN fails once then succeeds on retry)
            no_cov_m4a = tmp_path / "hiro_no_cover.m4a"
            _make_alac_with_embedded_media(no_cov_m4a, lyrics_text="纯文本无时间轴歌词第一行\n第二行", cover_bytes=b"")
            monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(no_cov_m4a))
            rt.queue._cover_cache.clear()  # Case A already cached this album's cover without asking the CDN

            enq2 = client.post(
                "/api/jobs/download",
                json={"items": [{"title": "简单爱", "view_url": "https://music.apple.com/us/album/fantasy/9001?i=777002"}]},
            ).json()
            assert enq2["queued"] == 1
            r2 = rt.queue.process_job(enq2["job_ids"][0])
            assert r2["ok"] is True, r2
            assert r2["has_cover"] is True
            assert r2["has_embedded_lyrics"] is True
            assert amp.cover_attempts >= 2  # Retried after initial 503!

            flac2 = FLAC(str(cfg.music_dir / r2["file_path"]))
            assert flac2["album"] == ["范特西"]
            assert flac2["artist"] == ["周杰伦"]
            assert flac2["genre"] == ["国语流行"]
            assert flac2["tracknumber"] == ["3"]
            assert flac2["isrc"] == ["TWK970100103"]
            assert "纯文本无时间轴歌词第一行" in flac2["lyrics"][0]
    finally:
        amp.close()


def test_audit_metadata_report_and_in_place_enrichment_with_legacy_db_migration(tmp_path: Path) -> None:
    amp = FlakyAndRichAmpServer()
    try:
        # Pre-seed legacy schema WITHOUT has_embedded_lyrics or subscription_items.genre to verify migration
        data_dir = tmp_path / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(data_dir / "auretone.db"))
        conn.executescript(
            """
            CREATE TABLE tracks (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, title_norm TEXT NOT NULL,
                artist TEXT NOT NULL, artists_json TEXT NOT NULL DEFAULT '[]',
                album TEXT NOT NULL DEFAULT '', album_artist TEXT NOT NULL DEFAULT '',
                album_artist_norm TEXT NOT NULL DEFAULT '', initial TEXT NOT NULL DEFAULT '#',
                genre TEXT NOT NULL DEFAULT '', release_date TEXT NOT NULL DEFAULT '',
                track_no INTEGER NOT NULL DEFAULT 0, disc_no INTEGER NOT NULL DEFAULT 1,
                duration_ms INTEGER NOT NULL DEFAULT 0, isrc TEXT NOT NULL DEFAULT '',
                apple_song_id TEXT NOT NULL DEFAULT '', source_storefront TEXT NOT NULL DEFAULT '',
                codec TEXT NOT NULL DEFAULT '', bit_depth INTEGER NOT NULL DEFAULT 0,
                sample_rate INTEGER NOT NULL DEFAULT 0, bitrate_bps INTEGER NOT NULL DEFAULT 0,
                channels INTEGER NOT NULL DEFAULT 2, quality_tier TEXT NOT NULL DEFAULT 'UNKNOWN',
                file_path TEXT NOT NULL UNIQUE, file_size INTEGER NOT NULL DEFAULT 0,
                mtime_ns INTEGER NOT NULL DEFAULT 0, has_cover INTEGER NOT NULL DEFAULT 0,
                cover_hash TEXT NOT NULL DEFAULT '', has_lyrics INTEGER NOT NULL DEFAULT 0,
                has_lrc INTEGER NOT NULL DEFAULT 0, lrc_path TEXT NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
            );
            CREATE TABLE subscription_items (
                ref_id TEXT PRIMARY KEY, artist_id TEXT NOT NULL,
                apple_song_id TEXT NOT NULL DEFAULT '', isrc TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL, artist TEXT NOT NULL, album TEXT NOT NULL DEFAULT '',
                album_id TEXT NOT NULL DEFAULT '', release_date TEXT NOT NULL DEFAULT '',
                is_single INTEGER NOT NULL DEFAULT 0, duration_ms INTEGER NOT NULL DEFAULT 0,
                track_no INTEGER NOT NULL DEFAULT 0, disc_no INTEGER NOT NULL DEFAULT 1,
                audio_traits_json TEXT NOT NULL DEFAULT '[]', cover_url TEXT NOT NULL DEFAULT '',
                view_url TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'pending',
                created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
            );
            """
        )
        conn.close()

        music = tmp_path / "music"
        # Track A: missing cover, missing genre/date/track_no, has sidecar .lrc only (not embedded yet!)
        trk_a = music / "Z" / "周杰伦" / "范特西" / "周杰伦 - 简单爱.flac"
        _make_plain_flac(trk_a)
        write_tags_and_cover(
            trk_a,
            meta={"title": "简单爱", "artists": ["周杰伦"], "album": "范特西", "album_artist": "周杰伦", "apple_song_id": "777002"},
        )
        trk_a.with_suffix(".lrc").write_text("[00:05.00]我想就这样牵着你的手不放开\n", encoding="utf-8")

        # Track B: missing cover & missing lyrics, Apple Catalog says hasLyrics=True
        trk_b = music / "Z" / "周杰伦" / "十一月的萧邦" / "周杰伦 - 夜曲.flac"
        _make_plain_flac(trk_b)
        write_tags_and_cover(
            trk_b,
            meta={"title": "夜曲", "artists": ["周杰伦"], "album": "十一月的萧邦", "album_artist": "周杰伦", "isrc": "ISRC_HAS_LYRICS"},
        )

        # Track C: instrumental track with cover & tags, missing lyrics, Apple Catalog says hasLyrics=False
        trk_c = music / "L" / "吕圣斐" / "配乐集" / "吕圣斐 - 海角七号序曲.flac"
        _make_plain_flac(trk_c)
        write_tags_and_cover(
            trk_c,
            meta={
                "title": "海角七号序曲",
                "artists": ["吕圣斐"],
                "album": "配乐集",
                "album_artist": "吕圣斐",
                "genre": "Instrumental",
                "release_date": "2008-10-01",
                "track_no": 2,
                "isrc": "ISRC_NO_LYRICS",
            },
            cover_bytes=_make_cover_bytes(),
        )

        cfg = AuretoneConfig(
            data_dir=data_dir,
            music_dir=music,
            admin_user="admin",
            admin_password="admin-password",
            amp_api_base=amp.base,
            amp_token_override="fake-jwt",
            start_worker=False,
        )
        app = create_app(cfg)
        with TestClient(app) as admin_cli, TestClient(app) as bot_cli:
            assert admin_cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
            assert admin_cli.post("/api/library/scan").json()["scan"]["added_or_updated"] == 3

            rep = admin_cli.get("/api/audit/report").json()
            sm = rep["summary"]
            assert sm["missing_metadata_count"] == 3
            assert sm["missing_cover_count"] == 2
            assert sm["missing_lyrics_count"] == 3  # None of the 3 has embedded lyrics yet!
            assert sm["missing_tags_count"] == 2

            # Server-side meta_filter filters BEFORE limit truncation
            only_tags = admin_cli.get("/api/audit/report?limit=1&meta_filter=tags").json()
            assert only_tags["summary"]["missing_metadata_count"] == 3
            assert len(only_tags["incomplete_items"]) == 1
            assert any(k not in ("cover", "lyrics") for k in only_tags["incomplete_items"][0]["missing_fields"])

            by_title = {it["title"]: it for it in rep["incomplete_items"]}
            assert by_title["简单爱"]["sidecar_lrc_available"] is True
            assert set(by_title["简单爱"]["missing_fields"]) >= {"cover", "lyrics", "genre", "release_date", "track_no", "isrc"}

            # API tokens must not be permitted to mutate disk tags via enrich-metadata
            rw_tok = admin_cli.post("/api/api-tokens", json={"label": "bot", "scope": "library_write"}).json()["raw_token"]
            all_ids = [it["id"] for it in rep["incomplete_items"]]
            assert bot_cli.post(
                "/api/audit/enrich-metadata",
                json={"track_ids": all_ids},
                headers={"Authorization": f"Bearer {rw_tok}"},
            ).status_code == 403

            # Admin triggers in-place enrichment without re-downloading audio!
            enriched = admin_cli.post("/api/audit/enrich-metadata", json={"track_ids": all_ids, "storefront": "US"})
            assert enriched.status_code == 200, enriched.text
            eb = enriched.json()
            assert eb["updated"] == 3  # Track A & B filled cover+tags+lrc; Track C backfilled missing apple_song_id
            assert eb["covers_filled"] == 2
            assert eb["lyrics_embedded_from_lrc"] == 1  # Track A absorbed sidecar .lrc into FLAC!
            assert eb["tags_filled"] == 3
            assert eb["apple_no_lyrics_ids"] == [by_title["海角七号序曲"]["id"]]
            assert [c["track_id"] for c in eb["lyrics_upgrade_candidates"]] == [by_title["夜曲"]["id"]]

            # Re-running enrichment on the remaining items is strictly idempotent (0 disk writes)
            again = admin_cli.post("/api/audit/enrich-metadata", json={"track_ids": all_ids, "storefront": "US"}).json()
            assert again["updated"] == 0
            assert again["covers_filled"] == 0
            assert again["tags_filled"] == 0

            # Verify Track A on disk is now 100% complete (cover + embedded lyrics + tags) and removed from incomplete_items!
            fl_a = FLAC(str(trk_a))
            assert len(fl_a.pictures) == 1
            assert "我想就这样牵着你的手不放开" in fl_a["lyrics"][0]
            assert fl_a["genre"] == ["国语流行"]
            assert fl_a["tracknumber"] == ["3"]
            assert fl_a["isrc"] == ["TWK970100103"]

            rep2 = admin_cli.get("/api/audit/report").json()
            assert rep2["summary"]["missing_cover_count"] == 0
            assert rep2["summary"]["missing_tags_count"] == 0
            remaining_titles = {it["title"] for it in rep2["incomplete_items"]}
            assert "简单爱" not in remaining_titles
            assert remaining_titles == {"夜曲", "海角七号序曲"}
    finally:
        amp.close()


def test_audit_hardening_png_mime_userdata_preservation_stale_lrc_and_ssrf_guard(
    tmp_path: Path,
    monkeypatch,
) -> None:
    os.chmod(FAKE_HIRO, 0o755)

    # Generate a real PNG cover
    png_img = Image.new("RGB", (300, 300), color=(30, 200, 120))
    png_buf = io.BytesIO()
    png_img.save(png_buf, format="PNG")
    png_bytes = png_buf.getvalue()

    music = tmp_path / "music"
    m4a_song = music / "L" / "Li Zhi" / "F" / "Li Zhi - 天空之城.m4a"
    _make_alac_with_embedded_media(m4a_song, lyrics_text="[00:01.00]旧内嵌词\n", cover_bytes=png_bytes)
    write_tags_and_cover(
        m4a_song,
        meta={"title": "天空之城", "artists": ["Li Zhi"], "album": "F", "album_artist": "Li Zhi"},
        cover_bytes=png_bytes,
        cover_mime="image/png",
        lyrics_lrc="[00:01.00]旧内嵌词\n",
    )

    # Same-path upgrade target with a stale sidecar .lrc that should be retired to /data/trash
    same_path_song = music / "Z" / "周杰伦" / "范特西" / "周杰伦 - 安静.flac"
    _make_plain_flac(same_path_song)
    write_tags_and_cover(
        same_path_song,
        meta={"title": "安静", "artists": ["周杰伦"], "album": "范特西", "album_artist": "周杰伦"},
    )
    same_path_song.with_suffix(".lrc").write_text("[00:01.00]错误的旧外置歌词\n", encoding="utf-8")

    # Hiro replacement source carries fresh embedded lyrics
    fresh_m4a = tmp_path / "fresh_hiro.m4a"
    _make_alac_with_embedded_media(fresh_m4a, lyrics_text="[00:02.00]全新苹果内嵌同步歌词\n", cover_bytes=png_bytes)
    monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(fresh_m4a))
    monkeypatch.delenv("FAKE_HIRO_TTML_FILE", raising=False)

    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=music,
        admin_user="admin",
        admin_password="admin-password",
        hiro_bin=str(FAKE_HIRO),
        amp_token_override="fake-jwt",
        start_worker=False,
    )
    us_dir = cfg.accounts_dir / "us-main"
    us_dir.mkdir(parents=True, exist_ok=True)
    (us_dir / "session.json").write_text(json.dumps({"storefront": "143441-1,31"}), encoding="utf-8")

    app = create_app(cfg)
    rt = app.state.rt

    # 1) SSRF guard: arbitrary internal/non-Apple cover hosts are rejected without network calls
    assert rt.amp._is_allowed_cover_url("https://is1-ssl.mzstatic.com/image/thumb/Music/v4/1200x1200bb.jpg") is True
    assert rt.amp._is_allowed_cover_url("http://is1-ssl.mzstatic.com/image/thumb/1200x1200bb.jpg") is False
    assert rt.amp._is_allowed_cover_url("http://169.254.169.254/latest/meta-data/") is False
    assert rt.amp._is_allowed_cover_url("https://192.168.1.1/cover.jpg") is False
    assert rt.amp.fetch_cover("http://169.254.169.254/cover.jpg") == b""

    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
        assert client.post("/api/library/scan").json()["scan"]["added_or_updated"] == 2

        tracks = {t["title"]: t for t in client.get("/api/library/tracks").json()["items"]}
        tk_old_id = tracks["天空之城"]["id"]
        aj_id = tracks["安静"]["id"]

        # Favorite & record play history on 天空之城 BEFORE path-moving tag edit
        assert client.post(f"/api/me/favorites/{tk_old_id}").status_code == 200
        assert client.post(f"/api/me/history/{tk_old_id}").status_code == 200

        # 2) Edit track + normalize_path=True: moves M4A to new path (new track_id), preserves PNG format & user favorites/history!
        ed = client.patch(
            f"/api/library/tracks/{tk_old_id}",
            json={"artist": "李志", "album_artist": "李志", "genre": "Folk", "normalize_path": True},
        )
        assert ed.status_code == 200, ed.text
        tk_new_id = ed.json()["track"]["id"]
        assert tk_new_id != tk_old_id

        moved_m4a = music / ed.json()["track"]["file_path"]
        mp4 = MP4(str(moved_m4a))
        assert mp4["covr"][0].imageformat == MP4Cover.FORMAT_PNG  # PNG header strictly preserved!
        assert client.get("/api/me/favorites").json()["ids"] == [tk_new_id]
        assert client.get("/api/me/history").json()["items"][0]["id"] == tk_new_id

        # 3) Same-path upgrade with default write_lrc=False retires stale sidecar .lrc so new embedded lyrics take effect!
        rt.db.set_setting("delete_replaced_files", False)
        enq = rt.audit.enqueue_upgrades(
            [
                {
                    "replace_track_id": aj_id,
                    "reason": "lyrics",
                    "candidate": {
                        "title": "安静",
                        "artist": "周杰伦",
                        "artists": ["周杰伦"],
                        "album": "范特西",
                        "album_artist": "周杰伦",
                        "storefront": "US",
                        "view_url": "https://music.apple.com/us/album/fantasy/9001?i=999010",
                    },
                }
            ]
        )
        queued = next(j for j in rt.queue.list_jobs() if j["id"] == enq["job_ids"][0])
        assert queued["payload"]["reason"] == "lyrics"  # the job list must not call this a quality upgrade
        res = rt.queue.process_job(enq["job_ids"][0])
        assert res["ok"] is True, res
        assert not same_path_song.with_suffix(".lrc").exists()
        assert len(list(cfg.trash_dir.glob("*安静.lrc"))) == 1
        lyr = client.get(f"/api/library/tracks/{res['track_id']}/lyrics").json()
        assert lyr["source"] == "embedded"
        assert "全新苹果内嵌同步歌词" in lyr["lyrics"]


# ---- Integration with v0.5.0: playlists, one lyrics reader, large and mixed libraries ----


def _library(tmp_path: Path, amp_base: str = "http://127.0.0.1:9") -> TestClient:
    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        admin_user="admin",
        admin_password="admin-password",
        amp_api_base=amp_base,
        amp_token_override="fake-jwt",
        start_worker=False,
    )
    client = TestClient(create_app(cfg))
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
    return client


def _scan(client: TestClient) -> dict[str, dict]:
    assert client.post("/api/library/scan").status_code == 200
    return {t["title"]: t for t in client.get("/api/library/tracks?limit=200").json()["items"]}


def test_replacing_a_track_keeps_favorites_history_and_playlists(tmp_path: Path) -> None:
    for name in ("old", "new"):
        _make_plain_flac(tmp_path / "music" / f"{name}.flac")
    client = _library(tmp_path)
    tracks = _scan(client)
    old, new, db = tracks["old"]["id"], tracks["new"]["id"], client.app.state.rt.db
    uid = client.get("/api/auth/me").json()["user"]["id"]
    for tid in (old, new):  # a favorite both tracks have must not break the move
        client.post(f"/api/me/favorites/{tid}")
    client.post(f"/api/me/history/{old}")
    with db.write() as conn:
        conn.execute("INSERT INTO user_playlists (id, user_id, name, created_at, updated_at) VALUES ('pl-1', ?, 'x', 1, 1)", (uid,))
        conn.executemany("INSERT INTO user_playlist_items VALUES ('pl-1', ?, ?, 1)", [(0, new), (1, old)])

    def rows(sql: str) -> list[tuple]:
        with db.read() as conn:
            return [tuple(r) for r in conn.execute(sql)]

    db.replace_track_preserve_userdata(old, "trk_missing")  # nowhere to move the data to: keep everything
    assert (1, old) in rows("SELECT position, track_id FROM user_playlist_items")

    db.replace_track_preserve_userdata(old, new)
    assert rows("SELECT track_id FROM user_favorites") == rows("SELECT track_id FROM user_play_history") == [(new,)]
    assert rows("SELECT position, track_id FROM user_playlist_items ORDER BY position") == [(0, new), (1, new)]
    assert rows("SELECT id FROM tracks") == [(new,)]


def test_blank_sidecar_falls_back_to_embedded_lyrics(tmp_path: Path) -> None:
    path = tmp_path / "music" / "a.flac"
    _make_plain_flac(path)
    write_tags_and_cover(path, meta={"title": "a", "artist": "b"}, lyrics_lrc="[00:01.00]内嵌歌词\n")
    path.with_suffix(".lrc").write_text(" \n\n", encoding="utf-8")
    client = _library(tmp_path)
    tid = _scan(client)["a"]["id"]
    assert client.get(f"/api/library/tracks/{tid}/lyrics").json() == {"ok": True, "source": "embedded", "lyrics": "[00:01.00]内嵌歌词\n"}
    password = client.get("/api/me/subsonic").json()["credential"]["password"]
    auth = {"u": "admin", "p": password, "f": "json", "id": tid}
    body = client.get("/rest/getLyricsBySongId", params=auth).json()["subsonic-response"]
    assert body["lyricsList"]["structuredLyrics"][0]["line"] == [{"start": 1000, "value": "内嵌歌词"}]


def test_migrated_rows_with_sidecar_are_probed_once(tmp_path: Path) -> None:
    music = tmp_path / "music"
    for name, lyrics in (("both", "[00:01.00]x\n"), ("sidecar", "")):
        _make_plain_flac(music / f"{name}.flac")
        write_tags_and_cover(music / f"{name}.flac", meta={"title": name, "artist": "b"}, lyrics_lrc=lyrics)
        (music / f"{name}.lrc").write_text("[00:01.00]x\n", encoding="utf-8")
    first = _library(tmp_path)
    _scan(first)
    with first.app.state.rt.db.write() as conn:  # back to the v0.5.0 schema
        conn.execute("ALTER TABLE tracks DROP COLUMN has_embedded_lyrics")

    client = _library(tmp_path)
    assert {t["has_embedded_lyrics"] for t in client.get("/api/library/tracks").json()["items"]} == {False}
    report = client.get("/api/audit/report?meta_filter=lyrics").json()
    assert [it["title"] for it in report["incomplete_items"]] == ["sidecar"]
    with client.app.state.rt.db.read() as conn:
        assert dict(conn.execute("SELECT title, has_embedded_lyrics FROM tracks").fetchall()) == {"both": 1, "sidecar": 0}


def test_missing_metadata_is_filtered_and_paged_on_the_server(tmp_path: Path) -> None:
    for i in range(5):
        path = tmp_path / "music" / f"{i}.flac"
        _make_plain_flac(path)
        write_tags_and_cover(path, meta={"title": f"t{i}", "artist": "b"}, cover_bytes=_make_cover_bytes() if i < 2 else None)
    client = _library(tmp_path)
    _scan(client)

    def page(query: str) -> tuple[int, list[str]]:
        body = client.get(f"/api/audit/report?{query}").json()
        return body["incomplete_total"], [it["title"] for it in body["incomplete_items"]]

    assert page("meta_filter=cover&meta_limit=2") == (3, ["t2", "t3"])
    assert page("meta_filter=cover&meta_limit=2&meta_offset=2") == (3, ["t4"])
    assert page("meta_limit=2&meta_offset=4") == (5, ["t1"])
    assert client.get("/api/audit/report?meta_filter=bogus").status_code == 422


def test_enrichment_survives_unsupported_files_and_catalog_outage(tmp_path: Path) -> None:
    music = tmp_path / "music"
    _make_plain_flac(music / "ok.flac")
    write_tags_and_cover(music / "ok.flac", meta={"title": "ok", "artist": "b", "album": "Original"})
    (music / "ok.lrc").write_text("[00:01.00]x\n", encoding="utf-8")
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=duration=0.2", "-metadata", "title=old", "-metadata", "artist=b",
         str(music / "old.mp3")],
        check=True,
    )
    client = _library(tmp_path)
    tracks = _scan(client)
    amp = client.app.state.rt.amp
    ids = [tracks["old"]["id"], tracks["ok"]["id"]]

    def enrich() -> dict:
        return client.post("/api/audit/enrich-metadata", json={"track_ids": ids, "storefront": "US"}).json()

    # Apple unreachable: the sidecar is still absorbed, and nothing is reported as "no lyrics" or "no match".
    res = enrich()
    assert (res["updated"], res["lyrics_embedded_from_lrc"], res["lookup_failed_ids"]) == (1, 1, ids)
    assert res["apple_no_lyrics_ids"] == res["unmatched_ids"] == res["lyrics_upgrade_candidates"] == res["errors"] == []

    live = {
        "apple_song_id": "1", "title": "old (Live)", "artist": "b", "album": "live", "isrc": "X", "genre": "Pop",
        "release_date": "2001-01-01", "track_no": 9, "disc_no": 1, "audio_traits": [], "has_lyrics": True, "cover_url": "",
    }
    studio = {**live, "title": "old", "album": "Greatest Hits"}
    amp.search_songs = lambda query, *_a, **_k: [live, studio] if query.startswith("old") else [{**studio, "title": "ok"}]
    res = enrich()
    # An MP3 cannot be tagged here, but it is still offered for replacement, with the studio recording.
    assert [e["track_id"] for e in res["errors"]] == [ids[0]] and ".mp3" in res["errors"][0]["reason"]
    assert [(c["track_id"], c["candidate"]["title"]) for c in res["lyrics_upgrade_candidates"]] == [(ids[0], "old")]
    # The match is from another album, so its track number says nothing about this file.
    tags = FLAC(str(music / "ok.flac"))
    assert tags["genre"] == ["Pop"] and "tracknumber" not in tags


def test_cover_download_retries_and_falls_back(tmp_path: Path) -> None:
    amp = FlakyAndRichAmpServer()
    try:
        client = _library(tmp_path, amp.base)
        catalog, asked = client.app.state.rt.amp, []
        handler = amp.server.RequestHandlerClass
        original = handler.do_GET

        def logged(self) -> None:  # type: ignore[no-untyped-def]
            asked.append(self.path)
            if self.path == "/art/600x600bb.jpg":
                self.path = "/art/1200x1200bb.jpg"
            original(self)

        handler.do_GET = logged
        assert catalog.fetch_cover(f"{amp.base}/art/1200x1200bb.jpg") == amp.cover_bytes
        assert asked == ["/art/1200x1200bb.jpg"] * 2  # 503, then a retry
        asked.clear()
        assert catalog.fetch_cover(f"{amp.base}/art/3000x3000bb.jpg") == amp.cover_bytes
        assert asked == ["/art/3000x3000bb.jpg", "/art/600x600bb.jpg"]  # a 404 is not retried
    finally:
        amp.close()


def _catalog_song(sid: str, title: str, **kwargs) -> dict:
    return {
        "apple_song_id": sid, "title": title, "artist": "莫文蔚", "album": "爱", "isrc": f"ISRC{sid}", "genre": "国语流行",
        "release_date": "2002-01-01", "track_no": 2, "disc_no": 1, "duration_ms": 200_000, "audio_traits": [], "has_lyrics": False,
        "cover_url": "", **kwargs,
    }


def test_title_search_only_accepts_the_same_song(tmp_path: Path) -> None:
    client = _library(tmp_path)
    audit = client.app.state.rt.audit
    local = {"title": "爱", "artist": "莫文蔚", "album_artist": "莫文蔚", "album": "爱", "isrc": "", "apple_song_id": "", "duration_ms": 200_000}

    def match(*found: dict, **tags) -> str | None:
        audit.amp.search_songs = lambda *_a, **_k: list(found)
        song = audit._lookup_catalog_for_track({**local, **tags}, "US", "zh")
        return song and song["apple_song_id"]

    for title in ("简单爱", "爱情", "爱 爱 爱", "爱 (Live)", "爱 (粤语版)", "爱 (Remix)", "爱 (钢琴版)"):
        assert match(_catalog_song("1", title)) is None, title
    assert match(_catalog_song("1", "简单爱"), _catalog_song("2", "爱")) == "2"
    assert match(_catalog_song("1", "爱"), title="简单爱") is None

    # Guests and "theme song of …" notes are not part of the title, on either side.
    for title in ("爱 (feat. 张洪量)", "爱（Feat. 张洪量）", "爱 feat. 张洪量", "爱 [with 张洪量]", "爱 (电影《爱》主题曲) [feat. 张洪量]"):
        assert match(_catalog_song("1", title)) == match(_catalog_song("1", "爱"), title=title) == "1", title
    assert match(_catalog_song("1", "爱 (feat. 张洪量)"), _catalog_song("2", "爱")) == "2"

    # Same title, but clearly another recording. An unknown duration says nothing.
    assert match(_catalog_song("1", "爱", duration_ms=210_000)) == "1"
    assert match(_catalog_song("1", "爱", duration_ms=211_000)) is None
    assert match(_catalog_song("1", "爱", duration_ms=189_000), _catalog_song("2", "爱", duration_ms=201_000)) == "2"
    assert match(_catalog_song("1", "爱", duration_ms=0)) == match(_catalog_song("1", "爱"), duration_ms=0) == "1"


def test_enrichment_never_writes_a_similar_songs_ids(tmp_path: Path) -> None:
    path = tmp_path / "music" / "a.flac"
    _make_plain_flac(path)
    write_tags_and_cover(path, meta={"title": "爱", "artist": "莫文蔚", "album": "爱"})
    client = _library(tmp_path)
    tid = _scan(client)["爱"]["id"]
    before = path.read_bytes()
    client.app.state.rt.amp.search_songs = lambda *_a, **_k: [_catalog_song("1", "简单爱"), _catalog_song("2", "爱")]  # 200 s, not 0.25 s
    res = client.post("/api/audit/enrich-metadata", json={"track_ids": [tid], "storefront": "US"}).json()
    assert (res["updated"], res["unmatched_ids"], res["lyrics_upgrade_candidates"]) == (0, [tid], [])
    assert path.read_bytes() == before


def test_enrichment_only_adds_to_what_is_in_the_file(tmp_path: Path) -> None:
    music = tmp_path / "music"
    flac_path, m4a_path = music / "X" / "a.flac", music / "X" / "b.m4a"
    _make_plain_flac(flac_path)
    _make_alac_with_embedded_media(m4a_path, lyrics_text="", cover_bytes=b"")
    for path, title in ((flac_path, "旧标题"), (m4a_path, "旧标题二")):
        write_tags_and_cover(path, meta={"title": title, "artist": "旧艺人", "album": "旧专辑", "genre": "旧流派", "track_no": 9})
    client = _library(tmp_path)
    tracks = _scan(client)
    ids = [tracks["旧标题"]["id"], tracks["旧标题二"]["id"]]

    # Another program edits the files, and nobody scans the library.
    flac = FLAC(str(flac_path))
    flac.update({
        "title": ["爱"], "artist": ["莫文蔚", "张洪量"], "albumartist": ["莫文蔚"], "album": ["爱"], "genre": ["Mandopop", "Ballad"],
        "date": ["2002-01-15T00:00:00Z"], "tracknumber": ["2/11"], "discnumber": ["1/2"], "comment": ["mine"],
    })
    flac.save()
    mp4 = MP4(str(m4a_path))
    mp4.update({
        "\xa9nam": ["爱"], "\xa9ART": ["莫文蔚"], "aART": ["莫文蔚"], "\xa9alb": ["爱"], "\xa9gen": ["Mandopop", "Ballad"],
        "\xa9day": ["2002-01-15T00:00:00Z"], "trkn": [(0, 11)], "disk": [(1, 2)],
    })
    mp4.save()
    flac_before, mp4_before = dict(FLAC(str(flac_path)).tags.as_dict()), dict(MP4(str(m4a_path)).tags)

    asked: list[str] = []
    song = _catalog_song("7", "爱", duration_ms=250)
    client.app.state.rt.amp.search_songs = lambda query, *_a, **_k: asked.append(query) or [song]
    res = client.post("/api/audit/enrich-metadata", json={"track_ids": ids, "storefront": "US"}).json()
    assert (res["updated"], res["tags_filled"], res["errors"]) == (2, 2, [])
    assert asked == ["爱 莫文蔚"] * 2  # the search goes by the tags in the file as well

    assert FLAC(str(flac_path)).tags.as_dict() == {**flac_before, "isrc": ["ISRC7"], "apple_song_id": ["7"]}
    after = dict(MP4(str(m4a_path)).tags)
    assert after.pop("trkn") == [(2, 11)] and mp4_before.pop("trkn") == [(0, 11)]
    assert {k: after[k] for k in mp4_before} == mp4_before
    assert [bytes(after[k][0]) for k in sorted(after.keys() - mp4_before.keys())] == [b"ISRC7", b"7"]

    # The library now shows what is in the files, and a second run finds nothing to add.
    rows = client.get("/api/library/tracks").json()["items"]
    assert {(r["title"], r["album"], r["track_no"], r["isrc"]) for r in rows} == {("爱", "爱", 2, "ISRC7")}
    assert client.post("/api/audit/enrich-metadata", json={"track_ids": ids, "storefront": "US"}).json()["updated"] == 0


def test_enrichment_fills_track_numbers_only_from_the_same_disc(tmp_path: Path) -> None:
    for name, meta in (("disc2", {"disc_no": 2}), ("none", {})):
        _make_plain_flac(tmp_path / "music" / f"{name}.flac")
        write_tags_and_cover(tmp_path / "music" / f"{name}.flac", meta={"title": name, "artist": "莫文蔚", "album": "爱", **meta})
    client = _library(tmp_path)
    ids = [t["id"] for t in _scan(client).values()]
    client.app.state.rt.amp.search_songs = lambda q, *_a, **_k: [_catalog_song("1", q.split()[0], duration_ms=0, track_no=5, disc_no=1)]
    client.post("/api/audit/enrich-metadata", json={"track_ids": ids, "storefront": "US"})
    disc2, none = (FLAC(str(tmp_path / "music" / f"{n}.flac")) for n in ("disc2", "none"))
    assert "tracknumber" not in disc2 and disc2["discnumber"] == ["2"]
    assert (none["tracknumber"], none["discnumber"]) == (["5"], ["1"])


def test_apple_upgrade_matching_rejects_substring_and_duration_mismatch(tmp_path: Path) -> None:
    _make_plain_flac(tmp_path / "music" / "love.flac")
    write_tags_and_cover(tmp_path / "music" / "love.flac", meta={"title": "爱", "artist": "莫文蔚", "album": "爱"})
    client = _library(tmp_path)
    tid = _scan(client)["爱"]["id"]

    # Substring title ("简单爱") and wrong-duration ("爱" with 4min vs 0.25s) must be rejected
    client.app.state.rt.amp.search_songs = lambda *_a, **_k: [
        _catalog_song("1", "简单爱", duration_ms=250),
        _catalog_song("2", "爱", duration_ms=240_000),
        _catalog_song("3", "爱 (Live)", duration_ms=250),
    ]
    res = client.app.state.rt.audit.match_apple_upgrades([tid], storefront="US")
    assert len(res) == 1 and res[0]["matched"] is False

    # Same title with feat. suffix and compatible duration matches strictly
    client.app.state.rt.amp.search_songs = lambda *_a, **_k: [
        _catalog_song("4", "爱 (feat. 张洪量)", duration_ms=250),
    ]
    res_ok = client.app.state.rt.audit.match_apple_upgrades([tid], storefront="US")
    assert len(res_ok) == 1 and res_ok[0]["matched"] is True and res_ok[0]["match_by"] == "search_strict"
    assert res_ok[0]["candidate"]["apple_song_id"] == "4"
