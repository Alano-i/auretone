"""Tests for multi-region account pool, ISRC cross-region fallback, FLAC/ALAC switch, cover & TTML->LRC."""

from __future__ import annotations

import io
import json
import os
import subprocess
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from fastapi.testclient import TestClient
from mutagen.flac import FLAC
from mutagen.mp4 import MP4
from PIL import Image

from backend.app import create_app
from backend.config import AuretoneConfig
from backend.pipeline.filters import artist_matches, is_non_studio, is_soundtrack

FAKE_HIRO = Path(__file__).resolve().parent / "fake_hiro.py"

SAMPLE_TTML = """<?xml version="1.0" encoding="UTF-8"?>
<tt xmlns="http://www.w3.org/ns/ttml">
  <body>
    <div>
      <p begin="00:00:12.500" end="00:00:16.000">窗外的麻雀 在电线杆上多嘴</p>
      <p begin="00:00:16.200" end="00:00:20.000">你说这一句 很有夏天的感觉</p>
    </div>
  </body>
</tt>
"""


class FakeAmpServer:
    def __init__(self) -> None:
        img = Image.new("RGB", (800, 800), color=(30, 120, 210))
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=90)
        self.cover_bytes = buf.getvalue()
        self.requests: list[tuple[str, dict[str, str]]] = []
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
                qs = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
                parent.requests.append((parsed.path, qs))

                if parsed.path == "/cover.jpg":
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(parent.cover_bytes)))
                    self.end_headers()
                    self.wfile.write(parent.cover_bytes)
                    return

                # Cross-region ISRC lookup on TW storefront
                if parsed.path == "/v1/catalog/tw/songs" and qs.get("filter[isrc]") == "TWD951601313":
                    self._json(
                        200,
                        {
                            "data": [
                                {
                                    "id": "2000099999",
                                    "type": "songs",
                                    "attributes": {
                                        "name": "你说那C和弦就是...",
                                        "artistName": "五月天",
                                        "albumName": "自传",
                                        "albumArtistName": "五月天",
                                        "isrc": "TWD951601313",
                                        "trackNumber": 13,
                                        "discNumber": 1,
                                        "durationInMillis": 136000,
                                        "releaseDate": "2016-07-21",
                                        "genreNames": ["Chinese Rock"],
                                        "audioTraits": ["hi-res-lossless", "lossless"],
                                        "url": "https://music.apple.com/tw/album/history-of-tomorrow/2000099000?i=2000099999",
                                        "artwork": {"width": 800, "height": 800, "url": f"{parent.base}/cover.jpg"},
                                    },
                                }
                            ]
                        },
                    )
                    return

                if parsed.path == "/v1/catalog/tw/songs" and qs.get("filter[isrc]") == "TWK970400702":
                    self._json(
                        200,
                        {
                            "data": [
                                {
                                    "id": "2000077777",
                                    "type": "songs",
                                    "attributes": {
                                        "name": "七里香",
                                        "artistName": "周杰伦",
                                        "albumName": "七里香",
                                        "albumArtistName": "周杰伦",
                                        "isrc": "TWK970400702",
                                        "trackNumber": 2,
                                        "discNumber": 1,
                                        "durationInMillis": 297200,
                                        "releaseDate": "2004-08-03",
                                        "genreNames": ["Mandopop"],
                                        "audioTraits": ["hi-res-lossless"],
                                        "url": "https://music.apple.com/tw/album/qi-li-xiang/2000077000?i=2000077777",
                                        "artwork": {"width": 800, "height": 800, "url": f"{parent.base}/cover.jpg"},
                                    },
                                }
                            ]
                        },
                    )
                    return

                self._json(404, {"errors": [{"status": "404"}]})

        return Handler

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


def _generate_english_alac(dst: Path) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=0.3",
            "-c:a", "alac",
            "-metadata", "title=Common Jasmin Orange",
            "-metadata", "artist=Jay Chou",
            "-metadata", "album=Common Jasmin Orange",
            "-metadata", "album_artist=Jay Chou",
            str(dst),
        ],
        check=True,
    )


def test_multi_region_isrc_fallback_flac_and_alac_pipeline(tmp_path: Path, monkeypatch) -> None:
    os.chmod(FAKE_HIRO, 0o755)
    amp_srv = FakeAmpServer()
    try:
        src_alac = tmp_path / "us-english-alac.m4a"
        _generate_english_alac(src_alac)
        ttml_file = tmp_path / "lyrics.ttml"
        ttml_file.write_text(SAMPLE_TTML, encoding="utf-8")
        rules_file = tmp_path / "hiro-rules.json"
        rules_file.write_text(
            json.dumps(
                [
                    # Mayday track is unavailable on US storefront -> forces ISRC cross-region fallback to TW!
                    {"storefront": "143441", "url_contains": "1111111111", "action": "unavailable"},
                ]
            ),
            encoding="utf-8",
        )

        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_alac))
        monkeypatch.setenv("FAKE_HIRO_TTML_FILE", str(ttml_file))
        monkeypatch.setenv("FAKE_HIRO_RULES", str(rules_file))

        cfg = AuretoneConfig(
            data_dir=tmp_path / "data",
            music_dir=tmp_path / "music",
            admin_user="admin",
            admin_password="secret-password",
            hiro_bin=str(FAKE_HIRO),
            amp_api_base=amp_srv.base,
            amp_token_override="fake-jwt-token",
            start_worker=False,
        )
        app = create_app(cfg)
        rt = app.state.rt

        with TestClient(app) as client:
            assert client.post("/api/auth/login", json={"username": "admin", "password": "secret-password"}).status_code == 200

            # Register two accounts: US (priority 10) and TW (priority 20), both with Hiro session.json
            us_acc = client.post("/api/accounts", json={"label": "美区主号", "priority": 10, "daily_limit": 500}).json()["account"]
            tw_acc = client.post("/api/accounts", json={"label": "台区备用", "priority": 20, "daily_limit": 500}).json()["account"]
            (Path(us_acc["state_dir"]) / "session.json").write_text(json.dumps({"storefront": "143441-1,31"}), encoding="utf-8")
            (Path(tw_acc["state_dir"]) / "session.json").write_text(json.dumps({"storefront": "143470-1,31"}), encoding="utf-8")

            accs = client.get("/api/accounts").json()["accounts"]
            assert [(a["label"], a["storefront"], a["state_ready"]) for a in accs] == [
                ("美区主号", "US", True),
                ("台区备用", "TW", True),
            ]

            # 1) US direct download -> FLAC with Chinese tags (overwriting US English ALAC tags) + cover + sidecar .lrc
            enq1 = client.post(
                "/api/jobs/download",
                json={
                    "items": [
                        {
                            "title": "七里香",
                            "artist": "周杰伦",
                            "artists": ["周杰伦"],
                            "album": "七里香",
                            "album_artist": "周杰伦",
                            "isrc": "TWK970400702",
                            "apple_song_id": "1721450037",
                            "storefront": "US",
                            "genre": "Mandopop",
                            "release_date": "2004-08-03",
                            "track_no": 2,
                            "view_url": "https://music.apple.com/us/album/qi-li-xiang/1721450027?i=1721450037",
                            "cover_url": f"{amp_srv.base}/cover.jpg",
                        }
                    ]
                },
            ).json()
            assert enq1["queued"] == 1
            res1 = rt.queue.process_job(enq1["job_ids"][0])
            assert res1["ok"] is True, res1
            assert res1["source_storefront"] == "US"
            assert res1["cross_region_fallback"] is False
            assert res1["has_cover"] is True
            assert res1["has_embedded_lyrics"] is True
            assert res1["has_lrc"] is False

            flac_dest = cfg.music_dir / res1["file_path"]
            assert flac_dest.suffix == ".flac"
            assert flac_dest.is_file()
            assert not flac_dest.with_suffix(".lrc").exists()

            fl = FLAC(str(flac_dest))
            assert fl["title"] == ["七里香"]
            assert fl["artist"] == ["周杰伦"]
            assert fl["album"] == ["七里香"]
            assert fl["albumartist"] == ["周杰伦"]
            assert fl["source_storefront"] == ["US"]
            assert "[00:12.50]窗外的麻雀 在电线杆上多嘴" in fl["lyrics"][0]
            assert len(fl.pictures) == 1

            # 2) Cross-region ISRC fallback: US returns unavailable -> automatically routes to TW via ISRC!
            enq2 = client.post(
                "/api/jobs/download",
                json={
                    "items": [
                        {
                            "title": "你说那C和弦就是...",
                            "artist": "五月天",
                            "artists": ["五月天"],
                            "album": "自传",
                            "album_artist": "五月天",
                            "isrc": "TWD951601313",
                            "apple_song_id": "1111111111",
                            "storefront": "US",
                            "genre": "Chinese Rock",
                            "release_date": "2016-07-21",
                            "track_no": 13,
                            "view_url": "https://music.apple.com/us/album/history-of-tomorrow/1111110000?i=1111111111",
                            "cover_url": f"{amp_srv.base}/cover.jpg",
                        }
                    ]
                },
            ).json()
            res2 = rt.queue.process_job(enq2["job_ids"][0])
            assert res2["ok"] is True, res2
            assert res2["source_storefront"] == "TW"
            assert res2["cross_region_fallback"] is True
            assert res2["tried_storefronts"] == ["US", "TW"]

            # US account was NOT penalized into cooldown for territory unavailability
            us_after = rt.pool.get_account(us_acc["id"])
            assert us_after["in_cooldown"] is False
            assert us_after["daily_used"] == 1
            tw_after = rt.pool.get_account(tw_acc["id"])
            assert tw_after["daily_used"] == 1

            # 3) Switch output_format to native ALAC M4A + opt-in write_lrc=True + test 429 rate-limit failover (US 429 -> TW)
            assert client.patch("/api/settings", json={"output_format": "alac", "write_lrc": True}).status_code == 200
            rules_file.write_text(
                json.dumps([{"storefront": "143441", "action": "rate_limit"}]),
                encoding="utf-8",
            )
            enq3 = client.post(
                "/api/jobs/download",
                json={
                    "items": [
                        {
                            "title": "七里香 (ALAC测试)",
                            "artist": "周杰伦",
                            "artists": ["周杰伦"],
                            "album": "七里香 ALAC",
                            "album_artist": "周杰伦",
                            "isrc": "TWK970400702-ALT",
                            "storefront": "US",
                            "view_url": "https://music.apple.com/us/album/test/999?i=888",
                            "cover_url": f"{amp_srv.base}/cover.jpg",
                        }
                    ]
                },
            ).json()
            # Override ISRC to TWK970400702 for lookup while avoiding local track dedupe by removing old track first
            with rt.db.write() as conn:
                conn.execute("DELETE FROM tracks WHERE title = '七里香'")
                conn.execute(
                    "UPDATE jobs SET payload_json = ? WHERE id = ?",
                    (
                        json.dumps(
                            {
                                "title": "七里香",
                                "artist": "周杰伦",
                                "artists": ["周杰伦"],
                                "album": "七里香 ALAC",
                                "album_artist": "周杰伦",
                                "isrc": "TWK970400702",
                                "storefront": "US",
                                "view_url": "https://music.apple.com/us/album/test/999?i=888",
                                "cover_url": f"{amp_srv.base}/cover.jpg",
                            },
                            ensure_ascii=False,
                        ),
                        enq3["job_ids"][0],
                    ),
                )
            res3 = rt.queue.process_job(enq3["job_ids"][0])
            assert res3["ok"] is True, res3
            assert res3["source_storefront"] == "TW"
            assert res3["codec"] == "alac"
            assert res3["has_embedded_lyrics"] is True
            assert res3["has_lrc"] is True
            m4a_dest = cfg.music_dir / res3["file_path"]
            assert m4a_dest.suffix == ".m4a"
            assert m4a_dest.with_suffix(".lrc").is_file()
            mp4 = MP4(str(m4a_dest))
            assert mp4["\xa9nam"] == ["七里香"]
            assert mp4["\xa9ART"] == ["周杰伦"]
            assert "窗外的麻雀" in mp4["\xa9lyr"][0]
            assert len(mp4["covr"]) == 1

            # US account MUST now be in 429 cooldown
            us_cd = rt.pool.get_account(us_acc["id"])
            assert us_cd["in_cooldown"] is True
            assert us_cd["cooldown_remaining_secs"] > 0
    finally:
        amp_srv.close()


def test_filter_rules_precision() -> None:
    from backend.pipeline.filters import sanitize_path_segment

    assert is_non_studio("轨迹 (Kala)") is True
    assert is_non_studio("Kalashnikov") is False
    assert is_soundtrack("不能说的秘密电影原声带") is True
    assert is_soundtrack("Movie OST") is True
    assert is_soundtrack("Ghost Stories") is False
    assert artist_matches("周杰伦", "周杰伦 & 阿信") is True
    assert artist_matches("周杰伦", "เทิดศักดิ์ จันทร์ปาน") is False
    assert sanitize_path_segment("Do You Ever Shine? - EP") == "Do You Ever Shine - EP"
    assert sanitize_path_segment('"微光"') == "微光"
    assert sanitize_path_segment("i/O") == "i O"
    assert sanitize_path_segment("seen 11:23 pm") == "seen 11 23 pm"


def test_auto_discover_existing_hiro_state_dirs(tmp_path: Path) -> None:
    us_dir = tmp_path / "data" / "accounts" / "us-main"
    us_dir.mkdir(parents=True, exist_ok=True)
    (us_dir / "session.json").write_text(json.dumps({"storefront": "143441-1,31"}), encoding="utf-8")

    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        admin_user="admin",
        admin_password="secret-password",
        start_worker=False,
    )
    with TestClient(create_app(cfg)) as client:
        assert client.post("/api/auth/login", json={"username": "admin", "password": "secret-password"}).status_code == 200
        # Boot auto-discovered us-main automatically!
        accs = client.get("/api/accounts").json()["accounts"]
        assert len(accs) == 1
        assert accs[0]["storefront"] == "US"
        assert accs[0]["state_ready"] is True
        assert accs[0]["label"] == "US · us-main"

        # Drop a second region folder (hk-alt) later and trigger POST /api/accounts/discover
        hk_dir = tmp_path / "data" / "accounts" / "hk-alt"
        hk_dir.mkdir(parents=True, exist_ok=True)
        (hk_dir / "session.json").write_text(json.dumps({"storefront": "143463-1,31"}), encoding="utf-8")
        disc = client.post("/api/accounts/discover").json()
        assert len(disc["discovered"]) == 1
        assert disc["discovered"][0]["storefront"] == "HK"
        assert len(disc["accounts"]) == 2

        # Idempotent: calling discover again finds 0 new
        disc2 = client.post("/api/accounts/discover").json()
        assert disc2["discovered"] == []
        assert len(disc2["accounts"]) == 2


def test_speed_optimizations_skip_hires_for_lossless_and_cache_album_cover(tmp_path: Path, monkeypatch) -> None:
    os.chmod(FAKE_HIRO, 0o755)
    amp_srv = FakeAmpServer()
    try:
        src_alac = tmp_path / "alac.m4a"
        _generate_english_alac(src_alac)
        rules_file = tmp_path / "rules.json"
        # If Hiro is erroneously called with --quality hi-res on a lossless-only track, fail loudly!
        rules_file.write_text(
            json.dumps([{"quality": "hi-res", "action": "unavailable"}]),
            encoding="utf-8",
        )
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_alac))
        monkeypatch.setenv("FAKE_HIRO_RULES", str(rules_file))

        cfg = AuretoneConfig(
            data_dir=tmp_path / "data",
            music_dir=tmp_path / "music",
            admin_user="admin",
            admin_password="secret-password",
            hiro_bin=str(FAKE_HIRO),
            amp_api_base=amp_srv.base,
            amp_token_override="fake-jwt",
            start_worker=False,
        )
        us_dir = cfg.accounts_dir / "us-main"
        us_dir.mkdir(parents=True, exist_ok=True)
        (us_dir / "session.json").write_text(json.dumps({"storefront": "143441-1,31"}), encoding="utf-8")

        app = create_app(cfg)
        rt = app.state.rt
        cover_url = f"{amp_srv.base}/cover.jpg"

        enq = rt.queue.enqueue_batch(
            [
                {
                    "title": "演员",
                    "artist": "薛之谦",
                    "artists": ["薛之谦"],
                    "album": "绅士",
                    "album_artist": "薛之谦",
                    "isrc": "CNX00001",
                    "storefront": "US",
                    "audio_traits": ["lossless"],
                    "view_url": "https://music.apple.com/us/album/shenshi/1?i=11",
                    "cover_url": cover_url,
                },
                {
                    "title": "绅士",
                    "artist": "薛之谦",
                    "artists": ["薛之谦"],
                    "album": "绅士",
                    "album_artist": "薛之谦",
                    "isrc": "CNX00002",
                    "storefront": "US",
                    "audio_traits": ["lossless"],
                    "view_url": "https://music.apple.com/us/album/shenshi/1?i=12",
                    "cover_url": cover_url,
                },
            ]
        )
        assert enq["queued"] == 2
        r1 = rt.queue.process_job(enq["job_ids"][0])
        r2 = rt.queue.process_job(enq["job_ids"][1])
        assert r1["ok"] is True, r1
        assert r2["ok"] is True, r2
        # Both completed with file_size and elapsed_secs populated
        assert r1["file_size"] > 0 and r1["elapsed_secs"] > 0
        assert r2["file_size"] > 0 and r2["elapsed_secs"] > 0
        # Album cover was fetched from HTTP CDN ONLY ONCE across both tracks!
        cover_hits = [req for req in amp_srv.requests if req[0] == "/cover.jpg"]
        assert len(cover_hits) == 1
    finally:
        amp_srv.close()


