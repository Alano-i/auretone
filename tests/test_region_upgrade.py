"""Comprehensive tests for cross-region automatic quality upgrade, manual audit spec comparison, security, and v0.7.3 DB compatibility."""

from __future__ import annotations

import importlib.util
import io
import json
import logging
import os
import subprocess
import threading
import time
from datetime import datetime, timedelta
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from mutagen.flac import FLAC
from PIL import Image

from backend.app import create_app
from backend.config import AuretoneConfig
from backend.db import Database
from backend.pipeline.audio import probe_audio_file, write_tags_and_cover
from backend.pipeline.region_upgrade import (
    REGION_UPGRADE_PRIORITY,
    AudioSpec,
    format_audio_spec,
    is_same_song,
    is_strictly_higher,
    parse_enhanced_hls_alac_specs,
    resolve_remote_spec,
)

FAKE_HIRO = Path(__file__).resolve().parent / "fake_hiro.py"
REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Audio & mock server helpers
# ---------------------------------------------------------------------------


def _make_flac(path: Path, *, bit_depth: int = 16, sample_rate: int = 44100, duration: float = 0.2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={sample_rate}:duration={duration}",
    ]
    if bit_depth >= 24:
        cmd.extend(["-sample_fmt", "s32", "-bits_per_raw_sample", "24"])
    else:
        cmd.extend(["-sample_fmt", "s16"])
    cmd.extend(["-c:a", "flac", str(path)])
    subprocess.run(cmd, check=True)


def _make_alac(path: Path, *, bit_depth: int = 24, sample_rate: int = 44100, duration: float = 0.2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"sine=frequency=520:sample_rate={sample_rate}:duration={duration}",
    ]
    if bit_depth >= 24:
        cmd.extend(["-sample_fmt", "s32p"])
    else:
        cmd.extend(["-sample_fmt", "s16p"])
    cmd.extend(["-c:a", "alac", str(path)])
    subprocess.run(cmd, check=True)


def _make_aac(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=0.2",
            "-c:a", "aac", "-b:a", "192k", str(path),
        ],
        check=True,
    )


def _cover_bytes(color: tuple[int, int, int] = (200, 40, 80)) -> bytes:
    img = Image.new("RGB", (300, 300), color=color)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88)
    return buf.getvalue()


def _m3u8_with_groups(*groups: str) -> str:
    lines = ["#EXTM3U"]
    for g in groups:
        lines.append(f'#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="{g}",NAME="Audio",CHANNELS="2",URI="seg.m3u8"')
    return "\n".join(lines) + "\n"


class MockCatalogServer:
    """Configurable local HTTP server emulating Apple catalog, extendedAssetUrls, and enhancedHls playlists."""

    def __init__(self) -> None:
        self.songs_by_isrc: dict[tuple[str, str], list[dict[str, Any]]] = {}
        self.extended_by_song: dict[tuple[str, str], dict[str, Any]] = {}
        self.playlists: dict[str, tuple[int, str, dict[str, str]]] = {}
        self.error_paths: dict[str, int] = {}
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.cover_bytes = _cover_bytes((20, 140, 220))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._make_handler())
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def register_song(
        self,
        storefront: str,
        *,
        song_id: str,
        isrc: str,
        title: str,
        artist: str = "测试艺人",
        album: str = "测试专辑",
        audio_traits: list[str] | None = None,
        hls_groups: list[str] | None = None,
        hls_url_override: str | None = None,
        duration_ms: int = 200,
    ) -> str:
        cc = storefront.lower()
        traits = list(audio_traits if audio_traits is not None else ["lossless"])
        song_obj = {
            "id": song_id,
            "type": "songs",
            "attributes": {
                "name": title,
                "artistName": artist,
                "albumName": album,
                "albumArtistName": artist,
                "isrc": isrc,
                "trackNumber": 1,
                "discNumber": 1,
                "durationInMillis": duration_ms,
                "releaseDate": "2023-05-01",
                "genreNames": ["Pop"],
                "audioTraits": traits,
                "url": f"https://music.apple.com/{cc}/album/test/100?i={song_id}",
                "artwork": {"width": 600, "height": 600, "url": f"{self.base}/cover.jpg"},
            },
        }
        self.songs_by_isrc.setdefault((cc, isrc.upper()), []).append(song_obj)
        hls_url = hls_url_override
        if hls_url is None and hls_groups is not None:
            path = f"/hls/{cc}/{song_id}.m3u8"
            self.playlists[path] = (200, _m3u8_with_groups(*hls_groups), {})
            hls_url = f"{self.base}{path}?token=secret-query-token"
        ext_attrs = dict(song_obj["attributes"])
        if hls_url is not None:
            ext_attrs["extendedAssetUrls"] = {"enhancedHls": hls_url}
        self.extended_by_song[(cc, song_id)] = {"id": song_id, "type": "songs", "attributes": ext_attrs}
        return song_id

    def _make_handler(self):
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _json(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                qs = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
                parent.requests.append((parsed.path, qs))

                if parsed.path in parent.error_paths:
                    self._json(parent.error_paths[parsed.path], {"error": "injected"})
                    return

                if parsed.path == "/cover.jpg":
                    self.send_response(200)
                    self.send_header("Content-Type", "image/jpeg")
                    self.send_header("Content-Length", str(len(parent.cover_bytes)))
                    self.end_headers()
                    self.wfile.write(parent.cover_bytes)
                    return

                if parsed.path in parent.playlists:
                    code, text, headers = parent.playlists[parsed.path]
                    raw = text.encode("utf-8")
                    self.send_response(code)
                    for k, v in headers.items():
                        self.send_header(k, v)
                    self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return

                parts = [p for p in parsed.path.split("/") if p]
                # /v1/catalog/{cc}/songs?filter[isrc]=...
                if len(parts) == 4 and parts[0] == "v1" and parts[1] == "catalog" and parts[3] == "songs":
                    cc = parts[2].lower()
                    isrc = (qs.get("filter[isrc]") or "").upper()
                    hits = parent.songs_by_isrc.get((cc, isrc), [])
                    self._json(200, {"data": hits})
                    return

                # /v1/catalog/{cc}/songs/{id}
                if len(parts) == 5 and parts[0] == "v1" and parts[1] == "catalog" and parts[3] == "songs":
                    cc, sid = parts[2].lower(), parts[4]
                    item = parent.extended_by_song.get((cc, sid))
                    if item:
                        self._json(200, {"data": [item]})
                        return

                self._json(404, {"errors": [{"status": "404"}]})

        return Handler

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)


def _setup_account(cfg: AuretoneConfig, name: str, storefront_id: str) -> Path:
    d = cfg.accounts_dir / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "session.json").write_text(json.dumps({"storefront": storefront_id}), encoding="utf-8")
    return d


def _make_runtime(
    tmp_path: Path,
    amp_base: str,
    *,
    with_us: bool = True,
    with_cn: bool = True,
    us_limit: int = 500,
    cn_limit: int = 500,
) -> tuple[AuretoneConfig, Any]:
    os.chmod(FAKE_HIRO, 0o755)
    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        admin_user="admin",
        admin_password="admin-password",
        hiro_bin=str(FAKE_HIRO),
        amp_api_base=amp_base,
        amp_token_override="fake-jwt",
        start_worker=False,
    )
    app = create_app(cfg)
    rt = app.state.rt
    if with_us:
        us_dir = _setup_account(cfg, "us-primary", "143441-1,31")
        rt.pool.add_account("美区主号", storefront="US", priority=10, daily_limit=us_limit, state_dir=str(us_dir))
    if with_cn:
        cn_dir = _setup_account(cfg, "cn-supp", "143465-19,31")
        rt.pool.add_account("国区补充", storefront="CN", priority=20, daily_limit=cn_limit, state_dir=str(cn_dir))
    return cfg, app


# ---------------------------------------------------------------------------
# 1. Pure spec parsing, hi-res-lossless merge, and comparison rules
# ---------------------------------------------------------------------------


def test_spec_parsing_hires_mismatch_and_comparison() -> None:
    m3u8 = _m3u8_with_groups("audio-alac-stereo-44100-16", "audio-alac-stereo-44100-24", "audio-stereo-256")
    assert parse_enhanced_hls_alac_specs(m3u8) == [(16, 44100), (24, 44100)]

    # 16/44.1 vs 24/44.1 (both labeled "lossless" in audioTraits!)
    remote_24 = resolve_remote_spec(["lossless"], m3u8)
    local_16 = AudioSpec(is_lossless=True, bit_depth=16, sample_rate=44100)
    assert remote_24.bit_depth == 24 and remote_24.sample_rate == 44100 and not remote_24.hi_res_lossless
    assert is_strictly_higher(remote_24, local_16) is True
    assert format_audio_spec(local_16) == "16-bit/44.1"
    assert format_audio_spec(remote_24) == "24-bit/44.1"

    # Same spec -> NOT higher
    local_24_44 = AudioSpec(is_lossless=True, bit_depth=24, sample_rate=44100)
    assert is_strictly_higher(remote_24, local_24_44) is False

    # Never downgrade bit depth even if sample rate is higher
    remote_16_48 = AudioSpec(is_lossless=True, bit_depth=16, sample_rate=48000)
    assert is_strictly_higher(remote_16_48, local_24_44) is False

    # Lossy -> Lossless is higher; Lossy -> Lossy is NOT higher
    local_lossy = AudioSpec(is_lossless=False, codec="aac")
    remote_16_44 = AudioSpec(is_lossless=True, bit_depth=16, sample_rate=44100)
    remote_lossy = AudioSpec(is_lossless=False, codec="aac")
    assert is_strictly_higher(remote_16_44, local_lossy) is True
    assert is_strictly_higher(remote_lossy, local_lossy) is False

    # hi-res-lossless in audioTraits while enhancedHls omits 96kHz (only lists 48000-24)
    m3u8_no_96 = _m3u8_with_groups("audio-alac-stereo-48000-24")
    remote_hires_hidden = resolve_remote_spec(["lossless", "hi-res-lossless"], m3u8_no_96)
    assert remote_hires_hidden.hi_res_lossless is True
    assert is_strictly_higher(remote_hires_hidden, AudioSpec(is_lossless=True, bit_depth=24, sample_rate=48000)) is True
    assert is_strictly_higher(remote_hires_hidden, AudioSpec(is_lossless=True, bit_depth=24, sample_rate=44100)) is True
    # Local 24/96 is already >48kHz, so hidden hi-res without explicit >96kHz must NOT trigger upgrade
    assert is_strictly_higher(remote_hires_hidden, AudioSpec(is_lossless=True, bit_depth=24, sample_rate=96000)) is False
    # Explicit 192kHz in playlist IS strictly higher than 96kHz
    remote_192 = resolve_remote_spec(["hi-res-lossless"], _m3u8_with_groups("audio-alac-stereo-192000-24"))
    assert is_strictly_higher(remote_192, AudioSpec(is_lossless=True, bit_depth=24, sample_rate=96000)) is True


# ---------------------------------------------------------------------------
# 2. Primary storefront determination & no-primary guard
# ---------------------------------------------------------------------------


def test_primary_storefront_ignores_quota_and_cooldown_and_disabled_when_none(tmp_path: Path) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base, with_us=False, with_cn=False)
        rt = app.state.rt
        assert rt.pool.primary_storefront() == ""
        assert rt.region_upgrade.run_once() == {"ran": False, "reason": "no_primary_storefront"}

        us_dir = _setup_account(cfg, "us-1", "143441-1,31")
        cn_dir = _setup_account(cfg, "cn-1", "143465-19,31")
        us = rt.pool.add_account("美区", storefront="US", priority=10, daily_limit=5, state_dir=str(us_dir))
        rt.pool.add_account("国区", storefront="CN", priority=20, daily_limit=500, state_dir=str(cn_dir))
        assert rt.pool.primary_storefront() == "US"
        # Exhaust US quota and put US into 429 cooldown -> primary_storefront MUST remain US!
        for _ in range(5):
            rt.pool.record_success(us["id"])
        rt.pool.record_failure(us["id"], "429", rate_limited=True)
        assert rt.pool.primary_storefront() == "US"
        assert rt.pool.default_storefront() == "CN"  # default_storefront() unchanged!
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# 3. End-to-end 16->24 upgrade, identity/userdata preservation, no loop, same-spec 0-quota, not-in-primary, legacy ignored
# ---------------------------------------------------------------------------


def test_auto_upgrade_16_to_24_preserves_identity_userdata_and_does_not_loop(tmp_path: Path, monkeypatch) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt
        rt.db.set_setting("delete_replaced_files", False)

        # Track 1: CN 16/44.1 -> US has 24/44.1 -> WILL upgrade
        f_upg = cfg.music_dir / "CustomDir" / "MyAlbum" / "custom-name.flac"
        _make_flac(f_upg, bit_depth=16, sample_rate=44100)
        custom_cover = _cover_bytes((15, 220, 90))
        write_tags_and_cover(
            f_upg,
            meta={
                "title": "手动改过的歌名",
                "artists": ["自定义艺人A", "自定义艺人B"],
                "album": "自定义专辑",
                "album_artist": "自定义专辑艺人",
                "genre": "Indie Folk",
                "release_date": "2019-11-11",
                "track_no": 7,
                "disc_no": 2,
                "isrc": "USUPG0000001",
                "source_storefront": "CN",
            },
            cover_bytes=custom_cover,
            lyrics_lrc="[00:01.00]用户保留歌词\n",
        )

        # Track 2: CN 16/44.1 -> US is ALSO 16/44.1 -> no_upgrade, 0 quota used
        f_same = cfg.music_dir / "T" / "测试艺人" / "测试专辑" / "测试艺人 - 同规格.flac"
        _make_flac(f_same, bit_depth=16, sample_rate=44100)
        write_tags_and_cover(
            f_same,
            meta={"title": "同规格", "artists": ["测试艺人"], "album": "测试专辑", "album_artist": "测试艺人", "isrc": "USSAME000001", "source_storefront": "CN"},
        )

        # Track 3: CN 16/44.1 -> US does NOT have this ISRC -> not_in_primary (30d)
        f_miss = cfg.music_dir / "T" / "测试艺人" / "测试专辑" / "测试艺人 - 国区独有.flac"
        _make_flac(f_miss, bit_depth=16, sample_rate=44100)
        write_tags_and_cover(
            f_miss,
            meta={"title": "国区独有", "artists": ["测试艺人"], "album": "测试专辑", "album_artist": "测试艺人", "isrc": "CNONLY000001", "source_storefront": "CN"},
        )

        # Track 4: Legacy import with empty source_storefront -> MUST be ignored by auto upgrade!
        f_legacy = cfg.music_dir / "T" / "测试艺人" / "测试专辑" / "测试艺人 - 老库无来源.flac"
        _make_flac(f_legacy, bit_depth=16, sample_rate=44100)
        write_tags_and_cover(
            f_legacy,
            meta={"title": "老库无来源", "artists": ["测试艺人"], "album": "测试专辑", "album_artist": "测试艺人", "isrc": "USUPG0000002"},
        )

        srv.register_song("US", song_id="9001", isrc="USUPG0000001", title="Apple US Title", artist="Apple Artist", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-16", "audio-alac-stereo-44100-24"])
        srv.register_song("US", song_id="9002", isrc="USSAME000001", title="Same Spec", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-16"])
        srv.register_song("US", song_id="9003", isrc="USUPG0000002", title="Legacy Track", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"])

        # Prepare real 24-bit ALAC download artifact for fake Hiro
        src_24 = tmp_path / "us-24bit.m4a"
        _make_alac(src_24, bit_depth=24, sample_rate=44100)
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_24))

        with TestClient(app) as client:
            assert client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
            assert client.post("/api/library/scan").json()["scan"]["added_or_updated"] == 4

            tracks = {t["title"]: t for t in client.get("/api/library/tracks").json()["items"]}
            upg_id = tracks["手动改过的歌名"]["id"]
            same_id = tracks["同规格"]["id"]
            miss_id = tracks["国区独有"]["id"]
            legacy_id = tracks["老库无来源"]["id"]

            # Attach favorite, play history, and playlist to Track 1 BEFORE upgrade
            assert client.post(f"/api/me/favorites/{upg_id}").status_code == 200
            assert client.post(f"/api/me/history/{upg_id}").status_code == 200
            admin_id = client.get("/api/auth/me").json()["user"]["id"]
            with rt.db.write() as conn:
                now = int(time.time())
                conn.execute("INSERT INTO user_playlists (id, user_id, name, created_at, updated_at) VALUES ('pl1', ?, '我的歌单', ?, ?)", (admin_id, now, now))
                conn.execute("INSERT INTO user_playlist_items (playlist_id, position, track_id, added_at) VALUES ('pl1', 0, ?, ?)", (upg_id, now))

            # Run first check cycle
            cycle = rt.region_upgrade.run_once()
            assert cycle["ran"] is True
            assert cycle["checked"] == 3  # legacy_id NOT checked!
            assert cycle["enqueued"] == 1  # only Track 1 enqueued!
            assert cycle["outcomes"] == {"ready": 1, "no_upgrade": 1, "not_in_primary": 1}

            # Same-spec check consumed ZERO download quota!
            us_acc = next(a for a in rt.pool.list_accounts() if a["storefront"] == "US")
            assert us_acc["daily_used"] == 0

            # Legacy track has no row in region_upgrade_checks
            with rt.db.read() as conn:
                assert conn.execute("SELECT 1 FROM region_upgrade_checks WHERE track_id = ?", (legacy_id,)).fetchone() is None
                miss_row = conn.execute("SELECT status, next_check_at FROM region_upgrade_checks WHERE track_id = ?", (miss_id,)).fetchone()
                assert miss_row["status"] == "not_in_primary"
                assert miss_row["next_check_at"] >= int(time.time()) + 29 * 86400

            # Execute queued auto upgrade job
            jobs = rt.queue.list_jobs(status="queued")
            assert len(jobs) == 1
            assert jobs[0]["priority"] == REGION_UPGRADE_PRIORITY
            assert jobs[0]["payload"]["source"] == "auto_region_upgrade"
            assert jobs[0]["payload"]["strict_storefront"] == "US"
            res = rt.queue.process_job(jobs[0]["id"])
            assert res["ok"] is True, res
            assert res["action"] == "upgraded"
            assert res["track_id"] == upg_id  # Same format (.flac -> .flac): path & track_id UNCHANGED!
            assert res["bit_depth"] == 24
            assert res["source_storefront"] == "US"

            # Verify user-edited tags, custom cover, custom lyrics, favorites, playlists & history all preserved!
            fl = FLAC(str(f_upg))
            assert fl["title"] == ["手动改过的歌名"]
            assert fl["artist"] == ["自定义艺人A", "自定义艺人B"]
            assert fl["album"] == ["自定义专辑"]
            assert fl["albumartist"] == ["自定义专辑艺人"]
            assert fl["genre"] == ["Indie Folk"]
            assert fl["date"] == ["2019-11-11"]
            assert fl["tracknumber"] == ["7"]
            assert fl["discnumber"] == ["2"]
            assert fl["source_storefront"] == ["US"]
            assert fl.pictures[0].data == custom_cover
            assert "用户保留歌词" in fl["lyrics"][0]
            assert len(list(cfg.trash_dir.glob("*custom-name.flac"))) == 1

            assert client.get("/api/me/favorites").json()["ids"] == [upg_id]
            assert client.get("/api/me/history").json()["items"][0]["id"] == upg_id
            with rt.db.read() as conn:
                pl_tid = conn.execute("SELECT track_id FROM user_playlist_items WHERE playlist_id = 'pl1'").fetchone()["track_id"]
                assert pl_tid == upg_id

            # Verify status summary in audit report
            rep = client.get("/api/audit/report").json()
            ru = rep["region_upgrade"]
            assert ru["enabled"] is True
            assert ru["primary_storefront"] == "US"
            assert ru["counts"] == {"pending": 0, "waiting": 0, "upgraded": 1, "no_upgrade": 1, "not_in_primary": 1}
            assert len(ru["recent_upgrades"]) == 1
            assert ru["recent_upgrades"][0]["prev_spec"] == "16-bit/44.1"
            assert ru["recent_upgrades"][0]["new_spec"] == "24-bit/44.1"
            assert ru["recent_upgrades"][0]["prev_storefront"] == "CN"
            assert ru["recent_upgrades"][0]["target_storefront"] == "US"

            # Second cycle: NO loop! 0 tracks checked, 0 enqueued, no extra catalog requests!
            reqs_before = len(srv.requests)
            cycle2 = rt.region_upgrade.run_once()
            assert cycle2["checked"] == 0
            assert cycle2["enqueued"] == 0
            assert len(srv.requests) == reqs_before

            # File change on same_id triggers re-evaluation!
            _make_flac(f_same, bit_depth=16, sample_rate=44100)
            write_tags_and_cover(
                f_same,
                meta={"title": "同规格", "artists": ["测试艺人"], "album": "测试专辑", "album_artist": "测试艺人", "isrc": "USSAME000001", "source_storefront": "CN", "genre": "Rock"},
            )
            os.utime(f_same, (time.time() + 10, time.time() + 10))
            rt.scanner.index_single_file(f_same)
            cycle3 = rt.region_upgrade.run_once()
            assert cycle3["checked"] == 1
            assert cycle3["outcomes"] == {"no_upgrade": 1}
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# 4. Format change (.m4a -> .flac) migrates favorites, playlists, history, and fills missing cover/lyrics
# ---------------------------------------------------------------------------


def test_format_change_migrates_userdata_and_fills_missing_cover_and_lyrics(tmp_path: Path, monkeypatch) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt
        rt.db.set_setting("delete_replaced_files", False)

        old_m4a = cfg.music_dir / "T" / "测试艺人" / "测试专辑" / "测试艺人 - 换格式.m4a"
        _make_aac(old_m4a)
        write_tags_and_cover(
            old_m4a,
            meta={"title": "换格式", "artists": ["测试艺人"], "album": "测试专辑", "album_artist": "测试艺人", "isrc": "USFMT0000001", "source_storefront": "CN"},
        )
        srv.register_song("US", song_id="9101", isrc="USFMT0000001", title="换格式", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"])

        src_24 = tmp_path / "src-24.m4a"
        _make_alac(src_24, bit_depth=24, sample_rate=44100)
        ttml = tmp_path / "new.ttml"
        ttml.write_text('<?xml version="1.0"?><tt><body><div><p begin="00:00:05.000">补缺新歌词</p></div></body></tt>', encoding="utf-8")
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_24))
        monkeypatch.setenv("FAKE_HIRO_TTML_FILE", str(ttml))

        with TestClient(app) as client:
            assert client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
            rt.scanner.scan()
            old_id = client.get("/api/library/tracks").json()["items"][0]["id"]
            admin_id = client.get("/api/auth/me").json()["user"]["id"]
            assert client.post(f"/api/me/favorites/{old_id}").status_code == 200
            assert client.post(f"/api/me/history/{old_id}").status_code == 200
            with rt.db.write() as conn:
                now = int(time.time())
                conn.execute("INSERT INTO user_playlists (id, user_id, name, created_at, updated_at) VALUES ('pl2', ?, '歌单2', ?, ?)", (admin_id, now, now))
                conn.execute("INSERT INTO user_playlist_items (playlist_id, position, track_id, added_at) VALUES ('pl2', 0, ?, ?)", (old_id, now))

            assert rt.region_upgrade.run_once()["enqueued"] == 1
            job = rt.queue.list_jobs(status="queued")[0]
            res = rt.queue.process_job(job["id"])
            assert res["ok"] is True, res
            new_id = res["track_id"]
            assert new_id != old_id
            assert not old_m4a.exists()
            new_flac = old_m4a.with_suffix(".flac")
            assert new_flac.is_file()
            assert len(list(cfg.trash_dir.glob("*换格式.m4a"))) == 1

            # Cover & lyrics were missing on old track -> filled from new download!
            probed = probe_audio_file(new_flac, cfg.music_dir)
            assert probed["has_cover"] is True
            assert "补缺新歌词" in probed["embedded_lyrics"]

            # All user data migrated to new_id!
            assert client.get("/api/me/favorites").json()["ids"] == [new_id]
            assert client.get("/api/me/history").json()["items"][0]["id"] == new_id
            with rt.db.read() as conn:
                assert conn.execute("SELECT track_id FROM user_playlist_items WHERE playlist_id = 'pl2'").fetchone()["track_id"] == new_id
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# 5. Strict storefront (no fallback), quota/cooldown deferral (0 attempts, not failed), primary quota reserve
# ---------------------------------------------------------------------------


def test_strict_storefront_never_falls_back_and_defers_without_failure(tmp_path: Path, monkeypatch) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base, us_limit=5, cn_limit=500)
        rt = app.state.rt
        rt.db.set_setting("auto_quota_reserve", 0)

        f = cfg.music_dir / "T" / "测试艺人" / "测试专辑" / "测试艺人 - 严格区服.flac"
        _make_flac(f, bit_depth=16, sample_rate=44100)
        write_tags_and_cover(
            f,
            meta={"title": "严格区服", "artists": ["测试艺人"], "album": "测试专辑", "album_artist": "测试艺人", "isrc": "USSTR0000001", "source_storefront": "CN"},
        )
        srv.register_song("US", song_id="9201", isrc="USSTR0000001", title="严格区服", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"])
        srv.register_song("CN", song_id="9202", isrc="USSTR0000001", title="严格区服", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"])
        rt.scanner.scan()

        # Enqueue while US still has quota
        assert rt.region_upgrade.run_once()["enqueued"] == 1
        job_id = rt.queue.list_jobs(status="queued")[0]["id"]

        # Now exhaust US account (while CN still has 500 remaining!)
        us_acc = next(a for a in rt.pool.list_accounts() if a["storefront"] == "US")
        for _ in range(5):
            rt.pool.record_success(us_acc["id"])

        src_24 = tmp_path / "src24.m4a"
        _make_alac(src_24, bit_depth=24, sample_rate=44100)
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_24))

        # Running the job MUST defer (NOT fall back to CN, NOT fail, NOT consume attempts!)
        res = rt.queue.process_job(job_id)
        assert res["ok"] is False
        assert res.get("deferred") is True
        job_after = rt.queue.list_jobs()[0]
        assert job_after["status"] == "queued"
        assert job_after["attempts"] == 0
        assert job_after["scheduled_at"] > int(time.time())
        cn_acc = next(a for a in rt.pool.list_accounts() if a["storefront"] == "CN")
        assert cn_acc["daily_used"] == 0  # CN was NEVER used!

        # Same check for cooldown on US account (reset daily_used to 0, put US in cooldown)
        with rt.db.write() as conn:
            conn.execute("UPDATE accounts SET daily_used = 0, cooldown_until = ? WHERE id = ?", (int(time.time()) + 600, us_acc["id"]))
        res_cd = rt.queue.process_job(job_id)
        assert res_cd.get("deferred") is True
        job_after_cd = rt.queue.list_jobs()[0]
        assert job_after_cd["status"] == "queued"
        assert job_after_cd["attempts"] == 0
        assert rt.pool.get_account(cn_acc["id"])["daily_used"] == 0

        # Manual upgrade with strict_storefront="US" also NEVER falls back to CN!
        tid = rt.db.connect().execute("SELECT id FROM tracks").fetchone()["id"]
        man_enq = rt.audit.enqueue_upgrades(
            [{"replace_track_id": tid, "candidate": {"title": "严格区服", "storefront": "US", "isrc": "USSTR0000001", "view_url": "https://music.apple.com/us/song/9201"}}]
        )
        # Cancel auto job first so dedupe doesn't block manual job
        rt.queue.cancel_job(job_id)
        man_enq = rt.audit.enqueue_upgrades(
            [{"replace_track_id": tid, "candidate": {"title": "严格区服", "storefront": "US", "isrc": "USSTR0000001", "view_url": "https://music.apple.com/us/song/9201"}}]
        )
        assert man_enq["queued"] == 1
        man_res = rt.queue.process_job(man_enq["job_ids"][0])
        assert man_res.get("deferred") is True
        assert rt.pool.get_account(cn_acc["id"])["daily_used"] == 0
    finally:
        srv.close()


def test_primary_quota_reserve_limits_enqueue_and_execution(tmp_path: Path, monkeypatch) -> None:
    srv = MockCatalogServer()
    try:
        # US daily_limit=52, CN daily_limit=500, default auto_quota_reserve=50 -> budget is ONLY 2!
        cfg, app = _make_runtime(tmp_path, srv.base, us_limit=52, cn_limit=500)
        rt = app.state.rt

        for i in range(4):
            f = cfg.music_dir / "T" / "测试艺人" / "保底测试" / f"测试艺人 - 曲目{i}.flac"
            _make_flac(f, bit_depth=16, sample_rate=44100)
            write_tags_and_cover(
                f,
                meta={"title": f"曲目{i}", "artists": ["测试艺人"], "album": "保底测试", "album_artist": "测试艺人", "isrc": f"USRSV000000{i}", "source_storefront": "CN"},
            )
            srv.register_song("US", song_id=f"930{i}", isrc=f"USRSV000000{i}", title=f"曲目{i}", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"])
        rt.scanner.scan()

        # Round 1: checks all 4, but enqueues ONLY 2 (52 - 50 = 2)!
        c1 = rt.region_upgrade.run_once()
        assert c1["checked"] == 4
        assert c1["enqueued"] == 2
        assert rt.region_upgrade.status_summary()["counts"]["waiting"] == 4

        src_24 = tmp_path / "src24.m4a"
        _make_alac(src_24, bit_depth=24, sample_rate=44100)
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_24))

        queued_jobs = rt.queue.list_jobs(status="queued")
        assert len(queued_jobs) == 2
        for j in queued_jobs:
            r = rt.queue.process_job(j["id"])
            assert r["ok"] is True and r["action"] == "upgraded"

        # Now US remaining == 50 == reserve (while CN still has 500!) -> MUST enqueue 0!
        us_acc = next(a for a in rt.pool.list_accounts() if a["storefront"] == "US")
        assert us_acc["daily_remaining"] == 50
        c2 = rt.region_upgrade.run_once()
        assert c2["enqueued"] == 0

        # Even if an upgrade job were already queued while US remaining == 50, execution MUST defer!
        remaining_tid = rt.db.connect().execute("SELECT id FROM tracks WHERE source_storefront = 'CN' LIMIT 1").fetchone()["id"]
        enq = rt.queue.enqueue_batch(
            [{"source": "auto_region_upgrade", "replace_track_id": remaining_tid, "storefront": "US", "strict_storefront": "US", "preserve_existing_identity": True, "require_higher_quality": True, "title": "曲目2", "view_url": "https://music.apple.com/us/song/9302"}],
            priority=REGION_UPGRADE_PRIORITY,
        )
        res_defer = rt.queue.process_job(enq["job_ids"][0])
        assert res_defer.get("deferred") is True
        assert rt.pool.get_account(us_acc["id"])["daily_remaining"] == 50
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# 6. Foreground/manual priority, pre-install quality guard, trash failure safety
# ---------------------------------------------------------------------------


def test_manual_and_ondemand_jobs_block_upgrade_enqueue_and_claim(tmp_path: Path) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt

        f = cfg.music_dir / "T" / "测试艺人" / "优先级" / "测试艺人 - 优先测试.flac"
        _make_flac(f, bit_depth=16, sample_rate=44100)
        write_tags_and_cover(
            f,
            meta={"title": "优先测试", "artists": ["测试艺人"], "album": "优先级", "album_artist": "测试艺人", "isrc": "USPRI0000001", "source_storefront": "CN"},
        )
        srv.register_song("US", song_id="9401", isrc="USPRI0000001", title="优先测试", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"])
        rt.scanner.scan()

        # Enqueue a manual download job -> run_once MUST NOT enqueue upgrade!
        man = rt.queue.enqueue_batch([{"title": "手动歌", "storefront": "US", "view_url": "https://music.apple.com/us/song/1"}], priority=100)
        assert man["queued"] == 1
        c1 = rt.region_upgrade.run_once()
        assert c1["checked"] == 1
        assert c1["enqueued"] == 0
        assert rt.region_upgrade.status_summary()["counts"]["waiting"] == 1

        # Cancel manual job -> now run_once enqueues upgrade!
        rt.queue.cancel_job(man["job_ids"][0])
        c2 = rt.region_upgrade.run_once()
        assert c2["enqueued"] == 1
        upg_job_id = rt.queue.list_jobs(status="queued")[0]["id"]

        # While an on-demand job is running, _claim_queued MUST defer the queued upgrade job!
        od_id, _ = rt.queue.claim_song({"title": "点播歌", "apple_song_id": "88888", "source": "ondemand"}, user_id="u1", priority=0)
        assert rt.queue._claim_queued(upg_job_id) is False
        # Clean up ondemand job -> now upgrade job can be claimed
        rt.queue._mark_succeeded(od_id, "", {"action": "imported"})
        with rt.db.write() as conn:
            conn.execute("UPDATE jobs SET scheduled_at = 0 WHERE id = ?", (upg_job_id,))
        assert rt.queue._claim_queued(upg_job_id) is True
    finally:
        srv.close()


def test_pre_install_quality_check_rejects_non_higher_download_and_marks_no_upgrade(tmp_path: Path, monkeypatch) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt

        f = cfg.music_dir / "T" / "测试艺人" / "核对" / "测试艺人 - 假高配.flac"
        _make_flac(f, bit_depth=16, sample_rate=44100)
        write_tags_and_cover(
            f,
            meta={"title": "假高配", "artists": ["测试艺人"], "album": "核对", "album_artist": "测试艺人", "isrc": "USCHK0000001", "source_storefront": "CN"},
        )
        orig_bytes = f.read_bytes()
        srv.register_song("US", song_id="9501", isrc="USCHK0000001", title="假高配", audio_traits=["lossless", "hi-res-lossless"], hls_groups=["audio-alac-stereo-44100-24"])
        rt.scanner.scan()

        # Hiro actually returns 16-bit/44.1 (NOT higher than existing 16-bit/44.1)!
        src_16 = tmp_path / "actual-16bit.m4a"
        _make_alac(src_16, bit_depth=16, sample_rate=44100)
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_16))

        assert rt.region_upgrade.run_once()["enqueued"] == 1
        job = rt.queue.list_jobs(status="queued")[0]
        res = rt.queue.process_job(job["id"])
        assert res["ok"] is True
        assert res["action"] == "skipped_not_higher"
        # Original file is completely untouched, nothing moved to trash!
        assert f.read_bytes() == orig_bytes
        assert list(cfg.trash_dir.glob("*")) == []
        # Marked no_upgrade so it will NOT loop!
        assert rt.region_upgrade.status_summary()["counts"]["no_upgrade"] == 1
        assert rt.region_upgrade.run_once()["checked"] == 0
    finally:
        srv.close()


def test_trash_backup_failure_preserves_original_file(tmp_path: Path, monkeypatch) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt

        f = cfg.music_dir / "T" / "测试艺人" / "回收站" / "测试艺人 - 回收站失败.flac"
        _make_flac(f, bit_depth=16, sample_rate=44100)
        write_tags_and_cover(
            f,
            meta={"title": "回收站失败", "artists": ["测试艺人"], "album": "回收站", "album_artist": "测试艺人", "isrc": "USTRS0000001", "source_storefront": "CN"},
        )
        orig_bytes = f.read_bytes()
        srv.register_song("US", song_id="9502", isrc="USTRS0000001", title="回收站失败", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"])
        rt.scanner.scan()

        src_24 = tmp_path / "src24.m4a"
        _make_alac(src_24, bit_depth=24, sample_rate=44100)
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_24))

        def _boom(*_a, **_k):
            raise OSError("trash filesystem full")

        monkeypatch.setattr(rt.queue, "_backup_file_to_trash", _boom)

        assert rt.region_upgrade.run_once()["enqueued"] == 1
        job = rt.queue.list_jobs(status="queued")[0]
        res = rt.queue.process_job(job["id"])
        assert res["ok"] is False
        # Original file is 100% intact & playable, DB still points to CN 16-bit!
        assert f.is_file() and f.read_bytes() == orig_bytes
        probed = probe_audio_file(f, cfg.music_dir)
        assert probed["bit_depth"] == 16 and probed["source_storefront"] == "CN"
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# 7. Cancel 30d pause, 3-failure backoff, toggle OFF, restart persistence, target deleted mid-download
# ---------------------------------------------------------------------------


def test_cancel_pause_failure_backoff_toggle_off_and_restart_persistence(tmp_path: Path, monkeypatch) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt

        f_cancel = cfg.music_dir / "T" / "测试艺人" / "控制" / "测试艺人 - 取消测试.flac"
        f_fail = cfg.music_dir / "T" / "测试艺人" / "控制" / "测试艺人 - 失败退避.flac"
        f_off = cfg.music_dir / "T" / "测试艺人" / "控制" / "测试艺人 - 开关关闭.flac"
        for f, title, isrc in (
            (f_cancel, "取消测试", "USCTL0000001"),
            (f_fail, "失败退避", "USCTL0000002"),
            (f_off, "开关关闭", "USCTL0000003"),
        ):
            _make_flac(f, bit_depth=16, sample_rate=44100)
            write_tags_and_cover(f, meta={"title": title, "artists": ["测试艺人"], "album": "控制", "album_artist": "测试艺人", "isrc": isrc, "source_storefront": "CN"})

        srv.register_song("US", song_id="9601", isrc="USCTL0000001", title="取消测试", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"])
        srv.register_song("US", song_id="9602", isrc="USCTL0000002", title="失败退避", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"])
        srv.register_song("US", song_id="9603", isrc="USCTL0000003", title="开关关闭", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"])
        # Inject HTTP 500 on song 9602 extended assets to test check-failure backoff
        srv.error_paths["/v1/catalog/us/songs/9602"] = 500
        rt.scanner.scan()

        with TestClient(app) as client:
            assert client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
            c1 = rt.region_upgrade.run_once()
            assert c1["enqueued"] == 2  # 9601 and 9603 enqueued; 9602 errored (attempt 1)

            jobs = {j["payload"]["title"]: j for j in rt.queue.list_jobs(status="queued")}
            # 1) User cancels 取消测试 via API -> paused for 30 days!
            assert client.post(f"/api/jobs/{jobs['取消测试']['id']}/cancel").status_code == 200
            cancel_tid = jobs["取消测试"]["payload"]["replace_track_id"]
            with rt.db.read() as conn:
                crow = conn.execute("SELECT status, next_check_at FROM region_upgrade_checks WHERE track_id = ?", (cancel_tid,)).fetchone()
                assert crow["status"] == "cancelled"
                assert crow["next_check_at"] >= int(time.time()) + 29 * 86400

            # 2) Toggle auto_region_upgrade OFF -> queued job MUST NOT run, run_once MUST NOT run!
            assert client.patch("/api/settings", json={"auto_region_upgrade": False}).status_code == 200
            assert rt.region_upgrade.run_once() == {"ran": False, "reason": "disabled"}
            off_job_id = jobs["开关关闭"]["id"]
            assert rt.queue._claim_queued(off_job_id) is False
            res_off = rt.queue.process_job(off_job_id)
            assert res_off.get("deferred") is True and res_off.get("reason") == "auto_region_upgrade_disabled"
            assert rt.queue.list_jobs(status="queued")[0]["attempts"] == 0

            # 3) Turn back ON and verify 3 consecutive failures pause 9602 for 30 days
            assert client.patch("/api/settings", json={"auto_region_upgrade": True}).status_code == 200
            fail_tid = rt.db.connect().execute("SELECT id FROM tracks WHERE title = '失败退避'").fetchone()["id"]
            for expected_attempt in (2, 3):
                with rt.db.write() as conn:
                    conn.execute("UPDATE region_upgrade_checks SET next_check_at = 0 WHERE track_id = ?", (fail_tid,))
                rt.region_upgrade.run_once()
                with rt.db.read() as conn:
                    frow = conn.execute("SELECT status, attempts, next_check_at FROM region_upgrade_checks WHERE track_id = ?", (fail_tid,)).fetchone()
                    assert frow["status"] == "error"
                    assert frow["attempts"] == expected_attempt
            assert frow["next_check_at"] >= int(time.time()) + 29 * 86400
            # Re-running now must NOT re-check 取消测试 or 失败退避
            assert rt.region_upgrade.run_once()["checked"] == 0

        # 4) Restart app on same data_dir & music_dir -> state persists!
        app2 = create_app(cfg)
        rt2 = app2.state.rt
        assert rt2.region_upgrade.run_once()["checked"] == 0  # cancelled & 3-fail paused stay skipped after restart!
        with rt2.db.read() as conn:
            assert conn.execute("SELECT status FROM region_upgrade_checks WHERE track_id = ?", (cancel_tid,)).fetchone()["status"] == "cancelled"
            assert conn.execute("SELECT attempts FROM region_upgrade_checks WHERE track_id = ?", (fail_tid,)).fetchone()["attempts"] == 3
    finally:
        srv.close()


def test_target_deleted_during_download_aborts_safely_without_creating_files(tmp_path: Path, monkeypatch) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt

        f = cfg.music_dir / "T" / "测试艺人" / "删除" / "测试艺人 - 中途被删.flac"
        _make_flac(f, bit_depth=16, sample_rate=44100)
        write_tags_and_cover(
            f,
            meta={"title": "中途被删", "artists": ["测试艺人"], "album": "删除", "album_artist": "测试艺人", "isrc": "USDEL0000001", "source_storefront": "CN"},
        )
        srv.register_song("US", song_id="9701", isrc="USDEL0000001", title="中途被删", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"])
        rt.scanner.scan()

        src_24 = tmp_path / "src24.m4a"
        _make_alac(src_24, bit_depth=24, sample_rate=44100)
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_24))

        assert rt.region_upgrade.run_once()["enqueued"] == 1
        job_id = rt.queue.list_jobs(status="queued")[0]["id"]

        # Fetch succeeds, THEN original file & track row are deleted before archive_source!
        fetched = rt.queue.fetch_source(job_id)
        assert not isinstance(fetched, dict)
        f.unlink()
        with rt.db.write() as conn:
            conn.execute("DELETE FROM tracks")

        res = rt.queue.archive_source(fetched)
        assert res["ok"] is True
        assert res["action"] == "aborted_missing_target"
        assert list(cfg.music_dir.rglob("*.flac")) == []
        assert list(cfg.music_dir.rglob("*.m4a")) == []
    finally:
        srv.close()


def test_target_manually_upgraded_during_download_and_download_failure_backoff(tmp_path: Path, monkeypatch) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt

        f1 = cfg.music_dir / "T" / "测试艺人" / "并发" / "测试艺人 - 并发手动升级.flac"
        f2 = cfg.music_dir / "T" / "测试艺人" / "并发" / "测试艺人 - 下载失败退避.flac"
        _make_flac(f1, bit_depth=16, sample_rate=44100)
        _make_flac(f2, bit_depth=16, sample_rate=44100)
        write_tags_and_cover(f1, meta={"title": "并发手动升级", "artists": ["测试艺人"], "album": "并发", "album_artist": "测试艺人", "isrc": "USCON0000001", "source_storefront": "CN"})
        write_tags_and_cover(f2, meta={"title": "下载失败退避", "artists": ["测试艺人"], "album": "并发", "album_artist": "测试艺人", "isrc": "USCON0000002", "source_storefront": "CN"})
        srv.register_song("US", song_id="9711", isrc="USCON0000001", title="并发手动升级", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"])
        srv.register_song("US", song_id="9712", isrc="USCON0000002", title="下载失败退避", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"])
        rt.scanner.scan()

        # 1) During download of f1, track is manually upgraded to US -> archive_source aborts without overwriting!
        src_24 = tmp_path / "src24.m4a"
        _make_alac(src_24, bit_depth=24, sample_rate=44100)
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_24))

        assert rt.region_upgrade.run_once()["enqueued"] == 2
        jobs = {j["payload"]["title"]: j for j in rt.queue.list_jobs(status="queued")}
        fetched1 = rt.queue.fetch_source(jobs["并发手动升级"]["id"])
        assert not isinstance(fetched1, dict)

        # Simulate manual upgrade completing while auto upgrade was downloading
        _make_flac(f1, bit_depth=24, sample_rate=96000)
        write_tags_and_cover(f1, meta={"title": "并发手动升级", "artists": ["测试艺人"], "album": "并发", "album_artist": "测试艺人", "isrc": "USCON0000001", "source_storefront": "US"})
        rt.scanner.index_single_file(f1)
        manual_bytes = f1.read_bytes()

        res1 = rt.queue.archive_source(fetched1)
        assert res1["ok"] is True and res1["action"] == "aborted_already_upgraded"
        assert f1.read_bytes() == manual_bytes  # 24/96 manual upgrade untouched!

        # 2) Three consecutive download failures on f2 -> paused for 30 days!
        rules = tmp_path / "rules.json"
        rules.write_text(json.dumps([{"url_contains": "9712", "action": "unavailable"}]), encoding="utf-8")
        monkeypatch.setenv("FAKE_HIRO_RULES", str(rules))
        f2_tid = jobs["下载失败退避"]["payload"]["replace_track_id"]

        for attempt_idx in (1, 2, 3):
            if attempt_idx == 1:
                jid = jobs["下载失败退避"]["id"]
            else:
                with rt.db.write() as conn:
                    conn.execute("UPDATE region_upgrade_checks SET next_check_at = 0 WHERE track_id = ?", (f2_tid,))
                assert rt.region_upgrade.run_once()["enqueued"] == 1
                jid = rt.queue.list_jobs(status="queued")[0]["id"]
            r = rt.queue.process_job(jid)
            assert r["ok"] is False
            with rt.db.read() as conn:
                chk = conn.execute("SELECT status, attempts, next_check_at FROM region_upgrade_checks WHERE track_id = ?", (f2_tid,)).fetchone()
                assert chk["status"] == "error"
                assert chk["attempts"] == attempt_idx
        assert chk["next_check_at"] >= int(time.time()) + 29 * 86400
    finally:
        srv.close()


def test_manual_audit_upgrade_allows_same_spec_and_rejects_downgrade(tmp_path: Path, monkeypatch) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt

        # 1) Non-Apple 16-bit FLAC -> manual upgrade with 16-bit Apple ALAC (same spec) MUST be allowed!
        f_same = cfg.music_dir / "T" / "测试艺人" / "手动" / "测试艺人 - 同规格洗版.flac"
        _make_flac(f_same, bit_depth=16, sample_rate=44100)
        write_tags_and_cover(f_same, meta={"title": "同规格洗版", "artists": ["测试艺人"], "album": "手动", "album_artist": "测试艺人", "isrc": "USMAN0000001"})
        srv.register_song("US", song_id="9851", isrc="USMAN0000001", title="同规格洗版", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-16"])

        # 2) Non-Apple 24-bit FLAC -> manual upgrade where Hiro delivers 16-bit (downgrade) MUST be rejected!
        f_down = cfg.music_dir / "T" / "测试艺人" / "手动" / "测试艺人 - 拒绝降级.flac"
        _make_flac(f_down, bit_depth=24, sample_rate=44100)
        write_tags_and_cover(f_down, meta={"title": "拒绝降级", "artists": ["测试艺人"], "album": "手动", "album_artist": "测试艺人", "isrc": "USMAN0000002"})
        down_orig = f_down.read_bytes()
        srv.register_song("US", song_id="9852", isrc="USMAN0000002", title="拒绝降级", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"])

        # 3) Lossless 16-bit FLAC -> manual upgrade where Hiro delivers lossy AAC (downgrade) MUST be rejected!
        f_lossy = cfg.music_dir / "T" / "测试艺人" / "手动" / "测试艺人 - 拒绝有损降级.flac"
        _make_flac(f_lossy, bit_depth=16, sample_rate=44100)
        write_tags_and_cover(f_lossy, meta={"title": "拒绝有损降级", "artists": ["测试艺人"], "album": "手动", "album_artist": "测试艺人", "isrc": "USMAN0000003"})
        lossy_orig = f_lossy.read_bytes()
        srv.register_song("US", song_id="9853", isrc="USMAN0000003", title="拒绝有损降级", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-16"])
        rt.scanner.scan()

        by_title = {r["title"]: r["id"] for r in rt.db.connect().execute("SELECT id, title FROM tracks").fetchall()}

        src_16 = tmp_path / "m16.m4a"
        _make_alac(src_16, bit_depth=16, sample_rate=44100)
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_16))

        # Same spec manual upgrade succeeds
        m_same = rt.audit.match_apple_upgrades([by_title["同规格洗版"]], storefront="US")[0]
        assert m_same["is_higher"] is False
        enq_same = rt.audit.enqueue_upgrades([{"replace_track_id": by_title["同规格洗版"], "candidate": m_same["candidate"]}])
        res_same = rt.queue.process_job(enq_same["job_ids"][0])
        assert res_same["ok"] is True and res_same["action"] == "upgraded"
        assert res_same["source_storefront"] == "US"

        # 24-bit -> 16-bit downgrade is rejected and original preserved
        m_down = rt.audit.match_apple_upgrades([by_title["拒绝降级"]], storefront="US")[0]
        enq_down = rt.audit.enqueue_upgrades([{"replace_track_id": by_title["拒绝降级"], "candidate": m_down["candidate"]}])
        res_down = rt.queue.process_job(enq_down["job_ids"][0])
        assert res_down["ok"] is True and res_down["action"] == "skipped_lower_quality"
        assert f_down.read_bytes() == down_orig

        # 16-bit lossless -> lossy AAC downgrade is rejected and original preserved
        src_aac = tmp_path / "lossy.m4a"
        _make_aac(src_aac)
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_aac))
        m_lossy = rt.audit.match_apple_upgrades([by_title["拒绝有损降级"]], storefront="US")[0]
        enq_lossy = rt.audit.enqueue_upgrades([{"replace_track_id": by_title["拒绝有损降级"], "candidate": m_lossy["candidate"]}])
        res_lossy = rt.queue.process_job(enq_lossy["job_ids"][0])
        assert res_lossy["ok"] is True and res_lossy["action"] == "skipped_lower_quality"
        assert f_lossy.read_bytes() == lossy_orig
    finally:
        srv.close()


def test_normal_enqueue_must_not_hijack_queued_upgrade_job(tmp_path: Path) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt

        f = cfg.music_dir / "T" / "测试艺人" / "劫持" / "测试艺人 - 升级任务.flac"
        _make_flac(f, bit_depth=16, sample_rate=44100)
        write_tags_and_cover(f, meta={"title": "升级任务", "artists": ["测试艺人"], "album": "劫持", "album_artist": "测试艺人", "isrc": "USHIJ0000001", "source_storefront": "CN"})
        srv.register_song("US", song_id="8801", isrc="USHIJ0000001", title="升级任务", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"])
        rt.scanner.scan()

        assert rt.region_upgrade.run_once()["enqueued"] == 1
        # A normal album/playlist enqueue containing this already-in-library song must NOT promote or overwrite the upgrade job!
        r = rt.queue.enqueue_batch(
            [{"apple_song_id": "8801", "isrc": "USHIJ0000001", "title": "升级任务", "artist": "测试艺人", "storefront": "US"}],
            priority=100,
        )
        assert r["queued"] == 0 and r["skipped"] == 1
        queued = rt.queue.list_jobs(status="queued")
        assert len(queued) == 1
        assert queued[0]["payload"].get("source") == "auto_region_upgrade"
        assert queued[0]["priority"] == REGION_UPGRADE_PRIORITY
        assert rt.region_upgrade.has_foreground_jobs() is False
    finally:
        srv.close()


def test_target_changed_and_orphan_queued_are_reevaluated_without_tight_loop(tmp_path: Path, monkeypatch) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt

        f = cfg.music_dir / "T" / "测试艺人" / "孤儿" / "测试艺人 - 改标签.flac"
        _make_flac(f, bit_depth=16, sample_rate=44100)
        write_tags_and_cover(f, meta={"title": "改标签", "artists": ["测试艺人"], "album": "孤儿", "album_artist": "测试艺人", "isrc": "USORP0000001", "source_storefront": "CN"})
        srv.register_song("US", song_id="8810", isrc="USORP0000001", title="改标签", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"])
        rt.scanner.scan()

        # 1) Target edited & re-indexed mid-download -> aborted_target_changed releases 'queued' so next round re-evaluates!
        assert rt.region_upgrade.run_once()["enqueued"] == 1
        src_24 = tmp_path / "s24.m4a"
        _make_alac(src_24, bit_depth=24, sample_rate=44100)
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_24))

        jid = rt.queue.list_jobs(status="queued")[0]["id"]
        fetched = rt.queue.fetch_source(jid)
        assert not isinstance(fetched, dict)
        write_tags_and_cover(f, meta={"title": "改标签", "artists": ["测试艺人"], "album": "孤儿", "album_artist": "测试艺人", "isrc": "USORP0000001", "source_storefront": "CN", "genre": "Pop"})
        rt.scanner.index_single_file(f)
        arch = rt.queue.archive_source(fetched)
        assert arch["action"] == "aborted_target_changed"
        assert rt.region_upgrade.status_summary()["counts"]["waiting"] == 0

        # Next run_once re-checks and enqueues again!
        c2 = rt.region_upgrade.run_once()
        assert c2["enqueued"] == 1

        # 2) Even if the job row is purged directly from DB (orphan 'queued' check row), status_summary does NOT stay stuck and next round recovers!
        with rt.db.write() as conn:
            conn.execute("DELETE FROM jobs")
        assert rt.region_upgrade.status_summary()["counts"]["waiting"] == 0
        assert rt.region_upgrade.status_summary()["counts"]["pending"] == 1
        c3 = rt.region_upgrade.run_once()
        assert c3["enqueued"] == 1
    finally:
        srv.close()


def test_stale_disk_mtime_aborts_before_download_with_zero_quota_and_no_tight_loop(tmp_path: Path, monkeypatch) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt

        f = cfg.music_dir / "T" / "测试艺人" / "磁盘" / "测试艺人 - 磁盘改动.flac"
        _make_flac(f, bit_depth=16, sample_rate=44100)
        write_tags_and_cover(f, meta={"title": "磁盘改动", "artists": ["测试艺人"], "album": "磁盘", "album_artist": "测试艺人", "isrc": "USDSK0000001", "source_storefront": "CN"})
        srv.register_song("US", song_id="8820", isrc="USDSK0000001", title="磁盘改动", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"])
        rt.scanner.scan()

        assert rt.region_upgrade.run_once()["enqueued"] == 1
        src_24 = tmp_path / "s24.m4a"
        _make_alac(src_24, bit_depth=24, sample_rate=44100)
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_24))

        # Touch mtime on disk without scanning DB
        os.utime(f, ns=(1, time.time_ns() + 5_000_000_000))
        us_before = next(a for a in rt.pool.list_accounts() if a["storefront"] == "US")["daily_remaining"]

        jid = rt.queue.list_jobs(status="queued")[0]["id"]
        res = rt.queue.process_job(jid)
        assert res["ok"] is True and res["action"] == "aborted_target_changed"
        us_after = next(a for a in rt.pool.list_accounts() if a["storefront"] == "US")["daily_remaining"]
        assert us_after == us_before  # ZERO primary quota consumed!

        # Immediate subsequent run_once does NOT spin in a tight loop while disk is still unscanned!
        assert rt.region_upgrade.run_once()["enqueued"] == 0
        # Once scanner updates DB mtime, next run_once immediately picks it up!
        rt.scanner.scan()
        assert rt.region_upgrade.run_once()["enqueued"] == 1
    finally:
        srv.close()


def test_active_playback_defers_auto_upgrade_only_and_ignores_head(tmp_path: Path, monkeypatch) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt

        f1 = cfg.music_dir / "T" / "测试艺人" / "播放保护" / "测试艺人 - 网页播.flac"
        f2 = cfg.music_dir / "T" / "测试艺人" / "播放保护" / "测试艺人 - 客户端播.flac"
        f3 = cfg.music_dir / "T" / "测试艺人" / "播放保护" / "测试艺人 - 转码播.flac"
        for f, title, isrc, sid in (
            (f1, "网页播", "USPLY0000001", "8831"),
            (f2, "客户端播", "USPLY0000002", "8832"),
            (f3, "转码播", "USPLY0000003", "8833"),
        ):
            _make_flac(f, bit_depth=16, sample_rate=44100)
            write_tags_and_cover(f, meta={"title": title, "artists": ["测试艺人"], "album": "播放保护", "album_artist": "测试艺人", "isrc": isrc, "source_storefront": "CN"})
            srv.register_song("US", song_id=sid, isrc=isrc, title=title, audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"])
        rt.scanner.scan()

        src_24 = tmp_path / "s24.m4a"
        _make_alac(src_24, bit_depth=24, sample_rate=44100)
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_24))

        with TestClient(app) as client:
            assert client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
            cred = client.get("/api/me/subsonic").json()["credential"]
            sub_q = {"u": cred["username"], "p": cred["password"], "v": "1.16.1", "c": "probe", "f": "json"}
            tracks = {t["title"]: t["id"] for t in client.get("/api/library/tracks").json()["items"]}

            assert rt.region_upgrade.run_once()["enqueued"] == 3
            jobs = {j["payload"]["title"]: j["id"] for j in rt.queue.list_jobs(status="queued")}

            # 1) HEAD /rest/stream MUST NOT mark track as played
            r_head = client.head("/rest/stream", params={**sub_q, "id": tracks["客户端播"]})
            assert r_head.status_code == 200
            assert rt.queue.play_protection_remaining_secs(tracks["客户端播"]) == 0

            # 2) Web GET /api/stream/{id} protects track for ~15 min (defers without failure or attempts)
            r_web = client.get(f"/api/stream/{tracks['网页播']}")
            assert r_web.status_code == 200
            assert rt.queue.play_protection_remaining_secs(tracks["网页播"]) > 0
            assert rt.queue._claim_queued(jobs["网页播"]) is False
            res_web = rt.queue.process_job(jobs["网页播"])
            assert res_web.get("deferred") is True and res_web.get("reason") == "recently_played"
            j_web = next(j for j in rt.queue.list_jobs() if j["id"] == jobs["网页播"])
            assert j_web["status"] == "queued" and j_web["attempts"] == 0
            assert j_web["scheduled_at"] >= int(time.time()) + 14 * 60

            # 3) Subsonic GET /rest/stream (raw) AND transcoded MP3 both record playback protection
            r_sub = client.get("/rest/stream", params={**sub_q, "id": tracks["客户端播"]})
            assert r_sub.status_code == 200
            assert rt.queue.play_protection_remaining_secs(tracks["客户端播"]) > 0
            assert rt.queue.process_job(jobs["客户端播"]).get("reason") == "recently_played"

            r_trans = client.get("/rest/stream", params={**sub_q, "id": tracks["转码播"], "format": "mp3", "maxBitRate": "192"})
            assert r_trans.status_code == 200
            assert rt.queue.play_protection_remaining_secs(tracks["转码播"]) > 0
            assert rt.queue.process_job(jobs["转码播"]).get("reason") == "recently_played"

            # 4) Manual upgrade is NOT blocked by playback protection!
            rt.queue.cancel_job(jobs["网页播"])
            m = rt.audit.match_apple_upgrades([tracks["网页播"]], storefront="US")[0]
            man = rt.audit.enqueue_upgrades([{"replace_track_id": tracks["网页播"], "candidate": m["candidate"]}])
            res_man = rt.queue.process_job(man["job_ids"][0])
            assert res_man["ok"] is True and res_man["action"] == "upgraded"

            # 5) In-memory tracker has bounded capacity (never grows unbounded)
            for idx in range(2100):
                rt.queue.note_track_played(f"trk_cap_{idx}")
            assert len(rt.queue._recent_plays) <= 2048
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# 8. Playlist URL whitelist, redirect block, size limit, no secret logging
# ---------------------------------------------------------------------------


def test_playlist_url_whitelist_redirect_size_and_log_hygiene(tmp_path: Path, caplog) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        amp = app.state.rt.amp

        assert amp.is_playlist_url("https://play.itunes.apple.com/WebObjects/MZPlay.woa/hls/playlist.m3u8?a=1") is True
        assert amp.is_playlist_url("https://audio.apple.com/hls/master.m3u8") is True
        assert amp.is_playlist_url(f"{srv.base}/hls/us/1.m3u8") is True

        # Disallowed schemes, hosts, credentials, SSRF IPs
        assert amp.is_playlist_url("http://play.itunes.apple.com/hls/playlist.m3u8") is False
        assert amp.is_playlist_url("https://evil.example.com/playlist.m3u8") is False
        assert amp.is_playlist_url("https://apple.com.evil.com/playlist.m3u8") is False
        assert amp.is_playlist_url("https://user:pass@play.itunes.apple.com/playlist.m3u8") is False
        assert amp.is_playlist_url("http://169.254.169.254/latest/meta-data/") is False

        with pytest.raises(ValueError):
            amp.fetch_hls_playlist("https://evil.example.com/a.m3u8?secret=TOPSECRET")

        # Cross-domain redirect must be blocked
        srv.playlists["/hls/redir.m3u8"] = (302, "", {"Location": "https://evil.example.com/steal.m3u8"})
        with caplog.at_level(logging.WARNING):
            with pytest.raises(Exception):
                amp.fetch_hls_playlist(f"{srv.base}/hls/redir.m3u8?secret=SUPERSECRETTOKEN123")
        assert "SUPERSECRETTOKEN123" not in caplog.text

        # Oversized playlist must be rejected
        srv.playlists["/hls/huge.m3u8"] = (200, "A" * (600 * 1024), {})
        with pytest.raises(RuntimeError, match="上限"):
            amp.fetch_hls_playlist(f"{srv.base}/hls/huge.m3u8")
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# 9. Manual audit upgrade-match spec comparison & permissions
# ---------------------------------------------------------------------------


def test_manual_audit_match_spec_comparison_and_permissions(tmp_path: Path) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt

        f_hi = cfg.music_dir / "T" / "测试艺人" / "体检" / "测试艺人 - 可升级.flac"
        f_eq = cfg.music_dir / "T" / "测试艺人" / "体检" / "测试艺人 - 已最高.flac"
        _make_flac(f_hi, bit_depth=16, sample_rate=44100)
        _make_flac(f_eq, bit_depth=16, sample_rate=44100)
        write_tags_and_cover(f_hi, meta={"title": "可升级", "artists": ["测试艺人"], "album": "体检", "album_artist": "测试艺人", "isrc": "USAUD0000001"})
        write_tags_and_cover(f_eq, meta={"title": "已最高", "artists": ["测试艺人"], "album": "体检", "album_artist": "测试艺人", "isrc": "USAUD0000002"})
        srv.register_song("US", song_id="9801", isrc="USAUD0000001", title="可升级", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"])
        srv.register_song("US", song_id="9802", isrc="USAUD0000002", title="已最高", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-16"])
        rt.scanner.scan()

        with TestClient(app) as admin_cli, TestClient(app) as member_cli, TestClient(app) as tok_cli:
            assert admin_cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
            assert admin_cli.post("/api/users", json={"username": "bob", "password": "bob-password", "role": "member", "can_web_login": True}).status_code == 200
            assert member_cli.post("/api/auth/login", json={"username": "bob", "password": "bob-password"}).status_code == 200
            ro_tok = admin_cli.post("/api/api-tokens", json={"label": "ro", "scope": "read_only"}).json()["raw_token"]
            rw_tok = admin_cli.post("/api/api-tokens", json={"label": "rw", "scope": "library_write"}).json()["raw_token"]

            # Permissions for auto_region_upgrade setting & region-upgrade status
            assert member_cli.patch("/api/settings", json={"auto_region_upgrade": False}).status_code == 403
            assert tok_cli.patch("/api/settings", json={"auto_region_upgrade": False}, headers={"Authorization": f"Bearer {ro_tok}"}).status_code == 403
            assert tok_cli.patch("/api/settings", json={"auto_region_upgrade": False}, headers={"Authorization": f"Bearer {rw_tok}"}).status_code == 403
            assert admin_cli.patch("/api/settings", json={"auto_region_upgrade": False}).status_code == 200
            assert admin_cli.get("/api/settings").json()["settings"]["auto_region_upgrade"] is False
            assert admin_cli.patch("/api/settings", json={"auto_region_upgrade": True}).status_code == 200

            assert member_cli.get("/api/audit/region-upgrade").status_code == 403
            assert tok_cli.get("/api/audit/region-upgrade", headers={"Authorization": f"Bearer {ro_tok}"}).status_code == 200
            assert admin_cli.get("/api/audit/region-upgrade").status_code == 200

            # Manual upgrade-match returns spec comparison & is_higher accurately
            tracks = {t["title"]: t["id"] for t in admin_cli.get("/api/library/tracks").json()["items"]}
            matched = admin_cli.post("/api/audit/upgrade-match", json={"track_ids": [tracks["可升级"], tracks["已最高"]]}).json()["items"]
            by_title = {m["title"]: m for m in matched}
            assert by_title["可升级"]["matched"] is True
            assert by_title["可升级"]["is_higher"] is True
            assert by_title["可升级"]["spec_comparison"] == "16-bit/44.1 → 24-bit/44.1"
            assert by_title["已最高"]["matched"] is True
            assert by_title["已最高"]["is_higher"] is False
            assert by_title["已最高"]["target_spec"] == "16-bit/44.1"
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# 10. Real v0.7.3 database upgrade & rollback compatibility
# ---------------------------------------------------------------------------


def test_v073_db_upgrade_and_rollback_compatibility(tmp_path: Path) -> None:
    proc = subprocess.run(
        ["git", "show", "v0.7.3:backend/db.py"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        pytest.skip("v0.7.3 tag not available in git history")

    v073_mod_path = tmp_path / "db_v073.py"
    v073_mod_path.write_text(proc.stdout, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("db_v073", str(v073_mod_path))
    assert spec and spec.loader
    v073_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(v073_mod)

    db_path = tmp_path / "compat.db"
    # 1) Create DB using real v0.7.3 Database code and insert a track + setting
    old_db = v073_mod.Database(db_path)
    now = int(time.time())
    with old_db.write() as conn:
        conn.execute(
            """
            INSERT INTO tracks (
                id, title, title_norm, artist, file_path, isrc, source_storefront,
                codec, bit_depth, sample_rate, quality_tier, created_at, updated_at
            ) VALUES ('trk_old1', '老歌', '老歌', '艺人', 'A/艺人/专辑/老歌.flac', 'CN0001', 'CN',
                      'flac', 16, 44100, 'LOSSLESS', ?, ?)
            """,
            (now, now),
        )
    old_db.set_setting("output_format", "flac")

    # 2) Upgrade to current schema & write a region_upgrade_checks row + new setting
    new_db = Database(db_path)
    new_db.set_setting("auto_region_upgrade", True)
    with new_db.write() as conn:
        conn.execute(
            """
            INSERT INTO region_upgrade_checks (
                track_id, target_storefront, status, primary_song_id,
                primary_bit_depth, primary_sample_rate, checked_at, updated_at
            ) VALUES ('trk_old1', 'US', 'no_upgrade', '12345', 16, 44100, ?, ?)
            """,
            (now, now),
        )

    # 3) Roll back to real v0.7.3 Database code: must open, init_schema, query, and delete tracks cleanly!
    rolled_back_db = v073_mod.Database(db_path)
    assert rolled_back_db.get_setting("output_format") == "flac"
    with rolled_back_db.read() as conn:
        tr = conn.execute("SELECT id, title, source_storefront FROM tracks WHERE id = 'trk_old1'").fetchone()
        assert tr is not None and tr["title"] == "老歌" and tr["source_storefront"] == "CN"
    with rolled_back_db.write() as conn:
        conn.execute("DELETE FROM tracks WHERE id = 'trk_old1'")
    # FK cascade in SQLite automatically cleaned up region_upgrade_checks!
    with new_db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM region_upgrade_checks").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# 11. Requirement A: auto_region_upgrade_unknown_source toggle, priority, deferral & status_summary
# ---------------------------------------------------------------------------


def test_unknown_source_toggle_priority_deferral_and_status_summary(tmp_path: Path, monkeypatch) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base, us_limit=51)
        rt = app.state.rt
        # US remaining = 51, default reserve = 50 -> budget = 1

        # Track 1: unknown source WITH ISRC
        f_unk1 = cfg.music_dir / "T" / "测试艺人" / "老库" / "测试艺人 - 未知来源1.flac"
        # Track 2: unknown source WITHOUT ISRC (never eligible even when switch is ON)
        f_unk_noisrc = cfg.music_dir / "T" / "测试艺人" / "老库" / "测试艺人 - 未知无ISRC.flac"
        # Track 3: explicit CN source WITH ISRC (must always take priority over unknown source)
        f_cn = cfg.music_dir / "T" / "测试艺人" / "老库" / "测试艺人 - 明确国区.flac"

        for f, title, isrc, sf in (
            (f_unk1, "未知来源1", "USUNK0000001", ""),
            (f_unk_noisrc, "未知无ISRC", "", ""),
            (f_cn, "明确国区", "USCN00000001", "CN"),
        ):
            _make_flac(f, bit_depth=16, sample_rate=44100, duration=0.5)
            meta = {"title": title, "artists": ["测试艺人"], "album": "老库", "album_artist": "测试艺人"}
            if isrc:
                meta["isrc"] = isrc
            if sf:
                meta["source_storefront"] = sf
            write_tags_and_cover(f, meta=meta)

        srv.register_song("US", song_id="7001", isrc="USUNK0000001", title="未知来源1", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"], duration_ms=500)
        srv.register_song("US", song_id="7002", isrc="USCN00000001", title="明确国区", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"], duration_ms=500)

        src_24 = tmp_path / "src24_500ms.m4a"
        _make_alac(src_24, bit_depth=24, sample_rate=44100, duration=0.5)
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_24))

        rt.scanner.scan()

        with TestClient(app) as client, TestClient(app) as member_cli:
            assert client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
            assert client.post("/api/users", json={"username": "bob", "password": "bob-password", "role": "member", "can_web_login": True}).status_code == 200
            assert member_cli.post("/api/auth/login", json={"username": "bob", "password": "bob-password"}).status_code == 200

            # 1) Default is False; unknown-source tracks excluded from status_summary & run_once
            settings = client.get("/api/settings").json()["settings"]
            assert settings["auto_region_upgrade_unknown_source"] is False
            assert member_cli.patch("/api/settings", json={"auto_region_upgrade_unknown_source": True}).status_code == 403
            assert rt.region_upgrade.status_summary()["counts"]["pending"] == 1  # ONLY 明确国区

            # 2) Turn ON via settings API -> unknown WITH ISRC counted (still excluding no-ISRC)
            upd = client.patch("/api/settings", json={"auto_region_upgrade_unknown_source": True})
            assert upd.status_code == 200
            assert upd.json()["settings"]["auto_region_upgrade_unknown_source"] is True
            assert rt.region_upgrade.status_summary()["counts"]["pending"] == 2  # 明确国区 + 未知来源1

            # 3) Batch size = 1: explicit CN track MUST be checked BEFORE unknown-source track
            c1 = rt.region_upgrade.run_once(batch_size=1)
            assert c1["checked"] == 1
            assert c1["enqueued"] == 1
            jobs = rt.queue.list_jobs(status="queued")
            assert len(jobs) == 1
            assert jobs[0]["payload"]["title"] == "明确国区"

            # Finish CN upgrade (increase US limit so next budget is 1)
            us_acc = next(a for a in rt.pool.list_accounts() if a["storefront"] == "US")
            with rt.db.write() as conn:
                conn.execute("UPDATE accounts SET daily_limit = 52 WHERE id = ?", (us_acc["id"],))
            res_cn = rt.queue.process_job(jobs[0]["id"])
            assert res_cn["ok"] is True and res_cn["action"] == "upgraded"

            # 4) Next cycle checks & enqueues unknown-source track (still ignoring no-ISRC track!)
            c2 = rt.region_upgrade.run_once()
            assert c2["checked"] == 1
            assert c2["enqueued"] == 1
            unk_jobs = rt.queue.list_jobs(status="queued")
            assert len(unk_jobs) == 1 and unk_jobs[0]["payload"]["title"] == "未知来源1"
            unk_job_id = unk_jobs[0]["id"]

            # 5) Turn switch OFF while unknown-source job is already queued -> defers, 0 attempts, 0 quota!
            assert client.patch("/api/settings", json={"auto_region_upgrade_unknown_source": False}).status_code == 200
            assert rt.region_upgrade.status_summary()["counts"]["waiting"] == 0
            assert rt.region_upgrade.status_summary()["counts"]["pending"] == 0

            rem_before = rt.pool.remaining_quota_for_storefront("US")
            assert rt.queue._claim_queued(unk_job_id) is False
            res_def = rt.queue.process_job(unk_job_id)
            assert res_def.get("deferred") is True
            assert res_def.get("reason") == "auto_region_upgrade_unknown_source_disabled"
            assert rt.pool.remaining_quota_for_storefront("US") == rem_before
            j_after = next(j for j in rt.queue.list_jobs() if j["id"] == unk_job_id)
            assert j_after["status"] == "queued" and j_after["attempts"] == 0
            assert j_after["scheduled_at"] > int(time.time())

            # 6) Turn switch back ON -> unknown-source track completes full upgrade!
            assert client.patch("/api/settings", json={"auto_region_upgrade_unknown_source": True}).status_code == 200
            with rt.db.write() as conn:
                conn.execute("UPDATE jobs SET scheduled_at = 0 WHERE id = ?", (unk_job_id,))
            res_unk = rt.queue.process_job(unk_job_id)
            assert res_unk["ok"] is True and res_unk["action"] == "upgraded"
            assert res_unk["bit_depth"] == 24
            assert res_unk["source_storefront"] == "US"
            assert probe_audio_file(f_unk1, cfg.music_dir)["bit_depth"] == 24
            assert probe_audio_file(f_unk1, cfg.music_dir)["source_storefront"] == "US"
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# 12. Requirement B: duration-guarded version selection, 4th+ candidate, unknown duration, legacy ready/queued protection
# ---------------------------------------------------------------------------


def test_auto_upgrade_duration_selection_multi_edition_and_fourth_candidate(tmp_path: Path) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt

        # Track A: local 5000ms (5s). US has:
        #  - #1: 24/96 hi-res, duration 10000ms (+5s, MISMATCH)
        #  - #2: 24/44.1 lossless, duration 5800ms (+0.8s, MATCH)
        #  - #3: 24/44.1 lossless, duration 5100ms (+0.1s, MATCH CLOSER -> MUST WIN!)
        f_a = cfg.music_dir / "T" / "测试艺人" / "多版本" / "测试艺人 - 选同时长最近.flac"
        # Track B: local 5000ms. US ONLY has higher spec in mismatched duration (8700ms, diff 3.7s) -> no_upgrade with reason
        f_b = cfg.music_dir / "T" / "测试艺人" / "多版本" / "测试艺人 - 仅不同时长高配.flac"
        # Track C: local 5000ms. US has 3 mismatched hi-res editions first, then 4th is matching 24/44.1 -> MUST pick 4th!
        f_c = cfg.music_dir / "T" / "测试艺人" / "多版本" / "测试艺人 - 第四候选匹配.flac"
        # Track D: candidate missing duration (durationInMillis=0) -> no_upgrade with reason
        f_d = cfg.music_dir / "T" / "测试艺人" / "多版本" / "测试艺人 - 候选无时长.flac"
        # Track E: local duration unknown (DB duration_ms=0) -> no_upgrade with reason
        f_e = cfg.music_dir / "T" / "测试艺人" / "多版本" / "测试艺人 - 本地无时长.flac"

        for f, title, isrc in (
            (f_a, "选同时长最近", "USDUR0000001"),
            (f_b, "仅不同时长高配", "USDUR0000002"),
            (f_c, "第四候选匹配", "USDUR0000003"),
            (f_d, "候选无时长", "USDUR0000004"),
            (f_e, "本地无时长", "USDUR0000005"),
        ):
            _make_flac(f, bit_depth=16, sample_rate=44100, duration=5.0)
            write_tags_and_cover(f, meta={"title": title, "artists": ["测试艺人"], "album": "多版本", "album_artist": "测试艺人", "isrc": isrc, "source_storefront": "CN"})

        # Register Track A editions
        srv.register_song("US", song_id="7101", isrc="USDUR0000001", title="选同时长最近", audio_traits=["hi-res-lossless", "lossless"], hls_groups=["audio-alac-stereo-96000-24"], duration_ms=10000)
        srv.register_song("US", song_id="7102", isrc="USDUR0000001", title="选同时长最近", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"], duration_ms=5800)
        srv.register_song("US", song_id="7103", isrc="USDUR0000001", title="选同时长最近", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"], duration_ms=5100)

        # Register Track B editions (matching is 16-bit, higher 24-bit differs by 3.7s)
        srv.register_song("US", song_id="7111", isrc="USDUR0000002", title="仅不同时长高配", audio_traits=["hi-res-lossless", "lossless"], hls_groups=["audio-alac-stereo-96000-24"], duration_ms=8700)
        srv.register_song("US", song_id="7112", isrc="USDUR0000002", title="仅不同时长高配", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-16"], duration_ms=5000)

        # Register Track C editions (3 mismatched hi-res editions before the 4th valid 24-bit edition!)
        for idx, dur in enumerate((12000, 15000, 20000), start=1):
            srv.register_song("US", song_id=f"712{idx}", isrc="USDUR0000003", title="第四候选匹配", audio_traits=["hi-res-lossless", "lossless"], hls_groups=["audio-alac-stereo-96000-24"], duration_ms=dur)
        srv.register_song("US", song_id="7124", isrc="USDUR0000003", title="第四候选匹配", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"], duration_ms=5200)

        # Register Track D edition (missing duration)
        srv.register_song("US", song_id="7131", isrc="USDUR0000004", title="候选无时长", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"], duration_ms=0)
        # Register Track E edition (valid duration, but local DB duration_ms will be set to 0)
        srv.register_song("US", song_id="7141", isrc="USDUR0000005", title="本地无时长", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"], duration_ms=5000)

        rt.scanner.scan()
        by_title = {r["title"]: r["id"] for r in rt.db.connect().execute("SELECT id, title FROM tracks").fetchall()}
        with rt.db.write() as conn:
            conn.execute("UPDATE tracks SET duration_ms = 0 WHERE id = ?", (by_title["本地无时长"],))

        c = rt.region_upgrade.run_once()
        assert c["checked"] == 5
        assert c["enqueued"] == 2  # ONLY Track A and Track C!
        assert c["outcomes"] == {"ready": 2, "no_upgrade": 3}

        jobs = {j["payload"]["title"]: j["payload"] for j in rt.queue.list_jobs(status="queued")}
        assert jobs["选同时长最近"]["apple_song_id"] == "7103"  # closer matching 24-bit, NOT 7101 or 7102!
        assert jobs["第四候选匹配"]["apple_song_id"] == "7124"  # 4th edition picked after duration filtering!

        with rt.db.read() as conn:
            chk_b = conn.execute("SELECT status, note FROM region_upgrade_checks WHERE track_id = ?", (by_title["仅不同时长高配"],)).fetchone()
            assert chk_b["status"] == "no_upgrade"
            assert "时长不同" in chk_b["note"] and "3.7" in chk_b["note"]

            chk_d = conn.execute("SELECT status, note FROM region_upgrade_checks WHERE track_id = ?", (by_title["候选无时长"],)).fetchone()
            assert chk_d["status"] == "no_upgrade"
            assert "时长" in chk_d["note"]

            chk_e = conn.execute("SELECT status, note FROM region_upgrade_checks WHERE track_id = ?", (by_title["本地无时长"],)).fetchone()
            assert chk_e["status"] == "no_upgrade"
            assert "时长未知" in chk_e["note"]
    finally:
        srv.close()


def test_legacy_v075_ready_and_queued_records_are_protected_by_duration_guard(tmp_path: Path, monkeypatch) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt

        f_ready = cfg.music_dir / "T" / "测试艺人" / "遗留" / "测试艺人 - 遗留ready.flac"
        f_queued = cfg.music_dir / "T" / "测试艺人" / "遗留" / "测试艺人 - 遗留queued.flac"
        for f, title, isrc in (
            (f_ready, "遗留ready", "USLEG0000001"),
            (f_queued, "遗留queued", "USLEG0000002"),
        ):
            _make_flac(f, bit_depth=16, sample_rate=44100, duration=1.0)
            write_tags_and_cover(f, meta={"title": title, "artists": ["测试艺人"], "album": "遗留", "album_artist": "测试艺人", "isrc": isrc, "source_storefront": "CN"})

        # Both point to US 24-bit songs with wildly different duration (8000ms vs local 1000ms)
        srv.register_song("US", song_id="7201", isrc="USLEG0000001", title="遗留ready", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"], duration_ms=8000)
        srv.register_song("US", song_id="7202", isrc="USLEG0000002", title="遗留queued", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"], duration_ms=8000)
        rt.scanner.scan()

        rows = {r["title"]: dict(r) for r in rt.db.connect().execute("SELECT * FROM tracks").fetchall()}
        r_ready, r_queued = rows["遗留ready"], rows["遗留queued"]
        now = int(time.time())

        # Simulate v0.7.5 ready row (note has NO duration verification tag)
        with rt.db.write() as conn:
            conn.execute(
                """
                INSERT INTO region_upgrade_checks (
                    track_id, target_storefront, status, primary_song_id, primary_view_url,
                    primary_bit_depth, primary_sample_rate, primary_hi_res, primary_is_lossless,
                    file_mtime_ns, file_size, checked_at, next_check_at, attempts, note, updated_at
                ) VALUES (?, 'US', 'ready', '7201', 'https://music.apple.com/us/song/7201',
                          24, 44100, 0, 1, ?, ?, ?, 0, 0, '16-bit/44.1 → 24-bit/44.1', ?)
                """,
                (r_ready["id"], r_ready["mtime_ns"], r_ready["file_size"], now, now),
            )

        # Direct _enqueue_ready_tracks MUST NOT enqueue the unverified legacy ready row!
        assert rt.region_upgrade._enqueue_ready_tracks("US", rt.queue.current_settings()) == 0
        # Full run_once re-inspects it under the new rules and marks no_upgrade!
        c = rt.region_upgrade.run_once()
        assert c["enqueued"] == 0
        with rt.db.read() as conn:
            chk = conn.execute("SELECT status, note FROM region_upgrade_checks WHERE track_id = ?", (r_ready["id"],)).fetchone()
            assert chk["status"] == "no_upgrade" and "时长不同" in chk["note"]

        # Simulate v0.7.5 already-queued job (no duration_verified flag in payload)
        enq = rt.queue.enqueue_batch(
            [{
                "source": "auto_region_upgrade",
                "replace_track_id": r_queued["id"],
                "storefront": "US",
                "strict_storefront": "US",
                "preserve_existing_identity": True,
                "require_higher_quality": True,
                "apple_song_id": "7202",
                "isrc": "USLEG0000002",
                "title": "遗留queued",
                "view_url": "https://music.apple.com/us/song/7202",
            }],
            priority=REGION_UPGRADE_PRIORITY,
        )
        orig_bytes = f_queued.read_bytes()
        rem_before = rt.pool.remaining_quota_for_storefront("US")
        res = rt.queue.process_job(enq["job_ids"][0])
        assert res["ok"] is True
        assert res["action"] == "aborted_duration_mismatch"
        assert f_queued.read_bytes() == orig_bytes
        assert rt.pool.remaining_quota_for_storefront("US") == rem_before  # ZERO download quota consumed!
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# 13b. One ISRC filed under two different songs
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("local", "local_ms", "remote", "remote_ms", "same"),
    [
        # Real library songs whose ISRC Apple also filed under another song
        ("光耀亚洲", 251347, "脚本 (Live)", 251804, False),
        ("最佳歌手", 240000, "摄影艺术", 240459, False),
        ("大开眼戒", 220000, "打回原形", 220961, False),
        ("从头到尾", 230000, "烟丝万缕 (feat. 张学友)", 230693, False),
        # The same title apart from notes, punctuation, traditional characters and 妳
        ("唯一", 262733, "唯一", 262867, True),
        ("妳在何地", 200000, "你在何地", 199480, True),
        ("灰色化妆", 200000, "灰色化妝", 201205, True),
        ("何去何从-阿飞正传", 200000, "何去何从 阿飞正传", 200334, True),
        ("你,好不好? (TVBS连续剧《遗憾拼图》片尾曲)", 280000, "你,好不好? (TVBS连续剧【遗憾拼图】片尾曲)", 280900, True),
        ("我未惊过 (电影「新最佳拍檔」主题曲)", 200000, "我未惊过 (电影《新最佳拍檔之兵马俑风云》歌曲)", 199707, True),
        # Another language or spelling is fine for the same master only
        ("你是我的眼", 300000, "You Are My Eyes", 300000, True),
        ("Eyes, Nose, Lips", 229000, "눈,코,입", 229018, True),
        ("雨下一整晩", 254000, "雨下一整晚", 254000, True),
        ("我答应你", 200000, "Say Yes", 200707, False),
        # Titles made of punctuation only, and unknown durations
        ("!!!", 200000, "???", 201000, False),
        ("唯一", 0, "唯一", 262867, True),
        ("光耀亚洲", 0, "脚本 (Live)", 251804, False),
    ],
)
def test_same_song_needs_a_matching_title_or_an_identical_master(local: str, local_ms: int, remote: str, remote_ms: int, same: bool) -> None:
    assert is_same_song({"title": remote, "duration_ms": remote_ms}, local, local_ms) is same


def test_isrc_shared_by_another_song_is_never_used_for_an_upgrade(tmp_path: Path) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt
        for title, isrc in (("光耀亚洲", "USTTL0000001"), ("两首都有", "USTTL0000002"), ("눈,코,입", "USTTL0000003"), ("旧记录", "USTTL0000004")):
            f = cfg.music_dir / "T" / "测试艺人" / "编码" / f"测试艺人 - {title}.flac"
            _make_flac(f, bit_depth=16, sample_rate=44100, duration=5.0)
            write_tags_and_cover(f, meta={"title": title, "artists": ["测试艺人"], "album": "编码", "album_artist": "测试艺人", "isrc": isrc, "source_storefront": "CN"})
        hires = {"audio_traits": ["hi-res-lossless", "lossless"], "hls_groups": ["audio-alac-stereo-96000-24"]}
        cd24 = {"audio_traits": ["lossless"], "hls_groups": ["audio-alac-stereo-44100-24"]}
        srv.register_song("US", song_id="7501", isrc="USTTL0000001", title="脚本 (Live)", duration_ms=5457, **hires)
        # The other song looks better in every way, yet the right one must be chosen
        srv.register_song("US", song_id="7511", isrc="USTTL0000002", title="另一首歌", duration_ms=5300, **hires)
        srv.register_song("US", song_id="7512", isrc="USTTL0000002", title="两首都有 (电影主题曲)", duration_ms=5600, **cd24)
        srv.register_song("US", song_id="7521", isrc="USTTL0000003", title="Eyes, Nose, Lips", duration_ms=5000, **cd24)
        srv.register_song("US", song_id="7531", isrc="USTTL0000004", title="另一首歌", duration_ms=5400, **cd24)
        rt.scanner.scan()
        rows = {r["title"]: dict(r) for r in rt.db.connect().execute("SELECT * FROM tracks").fetchall()}

        # Accepted by an earlier version, which looked at the duration only
        now, old = int(time.time()), rows["旧记录"]
        with rt.db.write() as conn:
            conn.execute(
                """
                INSERT INTO region_upgrade_checks (
                    track_id, target_storefront, status, primary_song_id, primary_view_url,
                    primary_bit_depth, primary_sample_rate, primary_hi_res, primary_is_lossless,
                    file_mtime_ns, file_size, checked_at, next_check_at, attempts, note, updated_at
                ) VALUES (?, 'US', 'ready', '7531', '', 24, 44100, 0, 1, ?, ?, ?, 0, 0, '16-bit/44.1 → 24-bit/44.1（时长一致）', ?)
                """,
                (old["id"], old["mtime_ns"], old["file_size"], now, now),
            )
        assert rt.region_upgrade._enqueue_ready_tracks("US", rt.queue.current_settings()) == 0

        c = rt.region_upgrade.run_once()
        assert c["outcomes"] == {"ready": 2, "no_upgrade": 2} and c["enqueued"] == 2
        assert {j["payload"]["title"]: j["payload"]["apple_song_id"] for j in rt.queue.list_jobs(status="queued")} == {"两首都有": "7512", "눈,코,입": "7521"}
        with rt.db.read() as conn:
            notes = {r["track_id"]: r["note"] for r in conn.execute("SELECT track_id, note FROM region_upgrade_checks")}
        assert notes[rows["光耀亚洲"]["id"]] == "US 区同 ISRC 的是另一首歌《脚本 (Live)》，未自动替换"
        assert "另一首歌" in notes[old["id"]]

        # The manual comparison does not offer the other song either
        m = {x["title"]: x for x in rt.audit.match_apple_upgrades([rows["光耀亚洲"]["id"], rows["两首都有"]["id"]], storefront="US")}
        assert m["光耀亚洲"]["matched"] is False
        assert m["两首都有"]["candidate"]["apple_song_id"] == "7512"
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# 13. Requirement C: pre-install actual duration guard
# ---------------------------------------------------------------------------


def test_pre_install_duration_guard_aborts_replacement_and_prevents_loop(tmp_path: Path, monkeypatch) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt

        f = cfg.music_dir / "T" / "测试艺人" / "时长兜底" / "测试艺人 - 实际时长不符.flac"
        _make_flac(f, bit_depth=16, sample_rate=44100, duration=0.5)
        write_tags_and_cover(
            f,
            meta={"title": "实际时长不符", "artists": ["测试艺人"], "album": "时长兜底", "album_artist": "测试艺人", "isrc": "USGD00000001", "source_storefront": "CN"},
        )
        orig_bytes = f.read_bytes()

        # Catalog CLAIMS duration is 500ms (matches local), so auto check approves & enqueues it
        srv.register_song("US", song_id="7301", isrc="USGD00000001", title="实际时长不符", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"], duration_ms=500)
        rt.scanner.scan()

        # Hiro actually delivers a 3.0s 24-bit file (diff = +2.5s > 1.5s tolerance!)
        src_long = tmp_path / "actual-3s-24bit.m4a"
        _make_alac(src_long, bit_depth=24, sample_rate=44100, duration=3.0)
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_long))

        assert rt.region_upgrade.run_once()["enqueued"] == 1
        job = rt.queue.list_jobs(status="queued")[0]
        res = rt.queue.process_job(job["id"])
        assert res["ok"] is True
        assert res["action"] == "skipped_duration_mismatch"
        assert f.read_bytes() == orig_bytes
        assert list(cfg.trash_dir.glob("*")) == []

        tid = rt.db.connect().execute("SELECT id FROM tracks").fetchone()["id"]
        with rt.db.read() as conn:
            chk = conn.execute("SELECT status, note FROM region_upgrade_checks WHERE track_id = ?", (tid,)).fetchone()
            assert chk["status"] == "no_upgrade"
            assert "时长不同" in chk["note"]

        # Must NOT re-check or re-download on next cycle!
        c2 = rt.region_upgrade.run_once()
        assert c2["checked"] == 0 and c2["enqueued"] == 0
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# 14. Requirement D: manual upgrade match duration priority, duration_diff_ms, and manual override allowed
# ---------------------------------------------------------------------------


def test_manual_match_duration_priority_diff_and_allows_different_duration_install(tmp_path: Path, monkeypatch) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt

        # Track 1: local 5s 16-bit. US has 24/96 (+8s mismatch) AND 24/44.1 (+0.3s match) -> picks 24/44.1!
        f1 = cfg.music_dir / "T" / "测试艺人" / "手洗" / "测试艺人 - 优先同时长高配.flac"
        # Track 2: local 5s 16-bit. US has 24/96 (+8s mismatch) AND 16/44.1 (+0.2s same spec) -> falls back to 24/96!
        f2 = cfg.music_dir / "T" / "测试艺人" / "手洗" / "测试艺人 - 回退最高配.flac"
        # Track 3: local duration_ms=0 -> duration_diff_ms is None
        f3 = cfg.music_dir / "T" / "测试艺人" / "手洗" / "测试艺人 - 未知本地时长.flac"

        for f, title, isrc in (
            (f1, "优先同时长高配", "USMD00000001"),
            (f2, "回退最高配", "USMD00000002"),
            (f3, "未知本地时长", "USMD00000003"),
        ):
            _make_flac(f, bit_depth=16, sample_rate=44100, duration=5.0)
            write_tags_and_cover(f, meta={"title": title, "artists": ["测试艺人"], "album": "手洗", "album_artist": "测试艺人", "isrc": isrc})

        srv.register_song("US", song_id="7401", isrc="USMD00000001", title="优先同时长高配", audio_traits=["hi-res-lossless", "lossless"], hls_groups=["audio-alac-stereo-96000-24"], duration_ms=13000)
        srv.register_song("US", song_id="7402", isrc="USMD00000001", title="优先同时长高配", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"], duration_ms=5300)

        srv.register_song("US", song_id="7411", isrc="USMD00000002", title="回退最高配", audio_traits=["hi-res-lossless", "lossless"], hls_groups=["audio-alac-stereo-96000-24"], duration_ms=13000)
        srv.register_song("US", song_id="7412", isrc="USMD00000002", title="回退最高配", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-16"], duration_ms=5200)

        srv.register_song("US", song_id="7421", isrc="USMD00000003", title="未知本地时长", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"], duration_ms=5000)

        rt.scanner.scan()
        by_title = {r["title"]: r["id"] for r in rt.db.connect().execute("SELECT id, title FROM tracks").fetchall()}
        with rt.db.write() as conn:
            conn.execute("UPDATE tracks SET duration_ms = 0 WHERE id = ?", (by_title["未知本地时长"],))

        matched = rt.audit.match_apple_upgrades(list(by_title.values()), storefront="US")
        m_by_title = {m["title"]: m for m in matched}

        assert m_by_title["优先同时长高配"]["candidate"]["apple_song_id"] == "7402"
        assert m_by_title["优先同时长高配"]["duration_diff_ms"] == 300
        assert m_by_title["优先同时长高配"]["is_higher"] is True

        assert m_by_title["回退最高配"]["candidate"]["apple_song_id"] == "7411"
        assert m_by_title["回退最高配"]["duration_diff_ms"] == 8000
        assert m_by_title["回退最高配"]["is_higher"] is True

        assert m_by_title["未知本地时长"]["duration_diff_ms"] is None

        # Manual upgrade with different duration (5.0s -> 8.0s) MUST NOT be rejected!
        src_diff = tmp_path / "manual-8s-24bit.m4a"
        _make_alac(src_diff, bit_depth=24, sample_rate=44100, duration=8.0)
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_diff))

        enq = rt.audit.enqueue_upgrades([{"replace_track_id": by_title["回退最高配"], "candidate": m_by_title["回退最高配"]["candidate"]}])
        res = rt.queue.process_job(enq["job_ids"][0])
        assert res["ok"] is True and res["action"] == "upgraded"
        assert probe_audio_file(cfg.music_dir / res["file_path"], cfg.music_dir)["duration_ms"] >= 7500
    finally:
        srv.close()


# ---------------------------------------------------------------------------
# 15. Requirement E: preserve_existing_identity lyrics selection on duration mismatch vs match
# ---------------------------------------------------------------------------


def test_preserve_identity_lyrics_replaced_only_on_duration_mismatch_with_new_lyrics(tmp_path: Path, monkeypatch) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt

        f_diff_new = cfg.music_dir / "T" / "测试艺人" / "歌词" / "测试艺人 - 不同时长有新词.flac"
        f_diff_none = cfg.music_dir / "T" / "测试艺人" / "歌词" / "测试艺人 - 不同时长无新词.flac"
        f_same_new = cfg.music_dir / "T" / "测试艺人" / "歌词" / "测试艺人 - 同时长有新词.flac"
        for f, title, isrc in (
            (f_diff_new, "不同时长有新词", "USLYR0000001"),
            (f_diff_none, "不同时长无新词", "USLYR0000002"),
            (f_same_new, "同时长有新词", "USLYR0000003"),
        ):
            _make_flac(f, bit_depth=16, sample_rate=44100, duration=0.5)
            write_tags_and_cover(
                f,
                meta={"title": title, "artists": ["测试艺人"], "album": "歌词", "album_artist": "测试艺人", "isrc": isrc, "source_storefront": "CN"},
                lyrics_lrc="[00:00.10]旧版本歌词\n",
            )
            srv.register_song("US", song_id=f"750{isrc[-1]}", isrc=isrc, title=title, audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"], duration_ms=500)
        rt.scanner.scan()
        by_title = {r["title"]: r["id"] for r in rt.db.connect().execute("SELECT id, title FROM tracks").fetchall()}

        ttml = tmp_path / "new_lyrics.ttml"
        ttml.write_text('<?xml version="1.0"?><tt><body><div><p begin="00:00:01.000">新版本对轴歌词</p></div></body></tt>', encoding="utf-8")

        # 1) Duration mismatch (0.5s -> 3.0s) + new lyrics present -> MUST use new lyrics!
        src_long = tmp_path / "long_24.m4a"
        _make_alac(src_long, bit_depth=24, sample_rate=44100, duration=3.0)
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_long))
        monkeypatch.setenv("FAKE_HIRO_TTML_FILE", str(ttml))
        enq1 = rt.queue.enqueue_batch([{
            "replace_track_id": by_title["不同时长有新词"],
            "preserve_existing_identity": True,
            "storefront": "US",
            "title": "不同时长有新词",
            "isrc": "USLYR0000001",
            "view_url": "https://music.apple.com/us/song/7501",
        }], priority=80)
        res1 = rt.queue.process_job(enq1["job_ids"][0])
        assert res1["ok"] is True
        assert "新版本对轴歌词" in probe_audio_file(f_diff_new, cfg.music_dir)["embedded_lyrics"]

        # 2) Duration mismatch (0.5s -> 3.0s) + NO new lyrics -> MUST keep old lyrics!
        monkeypatch.delenv("FAKE_HIRO_TTML_FILE", raising=False)
        enq2 = rt.queue.enqueue_batch([{
            "replace_track_id": by_title["不同时长无新词"],
            "preserve_existing_identity": True,
            "storefront": "US",
            "title": "不同时长无新词",
            "isrc": "USLYR0000002",
            "view_url": "https://music.apple.com/us/song/7502",
        }], priority=80)
        res2 = rt.queue.process_job(enq2["job_ids"][0])
        assert res2["ok"] is True
        assert "旧版本歌词" in probe_audio_file(f_diff_none, cfg.music_dir)["embedded_lyrics"]

        # 3) Same duration (0.5s -> 0.5s) + new lyrics present -> MUST keep old lyrics!
        src_same = tmp_path / "same_24.m4a"
        _make_alac(src_same, bit_depth=24, sample_rate=44100, duration=0.5)
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_same))
        monkeypatch.setenv("FAKE_HIRO_TTML_FILE", str(ttml))
        enq3 = rt.queue.enqueue_batch([{
            "replace_track_id": by_title["同时长有新词"],
            "preserve_existing_identity": True,
            "storefront": "US",
            "title": "同时长有新词",
            "isrc": "USLYR0000003",
            "view_url": "https://music.apple.com/us/song/7503",
        }], priority=80)
        res3 = rt.queue.process_job(enq3["job_ids"][0])
        assert res3["ok"] is True
        assert "旧版本歌词" in probe_audio_file(f_same_new, cfg.music_dir)["embedded_lyrics"]
    finally:
        srv.close()


def test_cross_region_download_picks_the_edition_with_the_requested_duration(tmp_path: Path, monkeypatch) -> None:
    srv = MockCatalogServer()
    try:
        _cfg, app = _make_runtime(tmp_path, srv.base, with_us=False)
        rt = app.state.rt
        # Same ISRC in CN: an extended hi-res cut on a compilation, the original album release and a re-issue of it.
        srv.register_song("CN", song_id="9001", isrc="TWEDT0000001", title="冻住", album="精选集", audio_traits=["hi-res-lossless", "lossless"], duration_ms=490_000)
        srv.register_song("CN", song_id="9003", isrc="TWEDT0000001", title="冻住", album="再版", audio_traits=["lossless"], duration_ms=287_600)
        srv.register_song("CN", song_id="9002", isrc="TWEDT0000001", title="冻住", album="原专辑", audio_traits=["lossless"], duration_ms=287_000)
        wanted = {
            "apple_song_id": "9002",
            "isrc": "TWEDT0000001",
            "title": "冻住",
            "artist": "测试艺人",
            "album": "原专辑",
            "storefront": "US",
            "view_url": "https://music.apple.com/us/album/test/100?i=9002",
            "duration_ms": 287_138,
        }

        def _pick(**changes: Any) -> str:
            url, song = rt.queue._resolve_target_for_storefront({**wanted, **changes}, "CN", "zh-Hans-CN")
            assert song is not None and url.endswith(f"?i={song['apple_song_id']}")
            return str(song["apple_song_id"])

        assert _pick() == "9002"  # the very same release, although the longer cut has the higher quality
        assert _pick(apple_song_id="5555", duration_ms=287_590) == "9003"  # otherwise the closest length
        assert _pick(duration_ms=480_000) == "9001"  # nothing within tolerance: the least different one
        assert _pick(duration_ms=0) == "9001"  # unknown length: quality decides, as before

        urls: list[str] = []

        def _capture(url: str, *_a: Any, **_k: Any) -> Any:
            urls.append(url)
            raise RuntimeError("stop here")

        monkeypatch.setattr(rt.hiro, "download_track", _capture)
        job_id = rt.queue.enqueue_batch([dict(wanted)], user_id="u")["job_ids"][0]
        assert rt.queue.process_job(job_id)["ok"] is False
        assert [u.rsplit("=", 1)[1] for u in urls] == ["9002"]
    finally:
        srv.close()


def test_queued_downloads_wait_for_cooling_or_exhausted_accounts_instead_of_failing(tmp_path: Path, monkeypatch) -> None:
    srv = MockCatalogServer()
    try:
        _cfg, app = _make_runtime(tmp_path, srv.base, us_limit=1, cn_limit=5)
        rt = app.state.rt
        accounts = {a["storefront"]: a["id"] for a in rt.pool.list_accounts()}
        songs = []
        for i in range(3):
            isrc = f"USWAIT00000{i}"
            for sf in ("US", "CN"):
                srv.register_song(sf, song_id=f"930{i}", isrc=isrc, title=f"等待{i}", duration_ms=200)
            songs.append({
                "apple_song_id": f"930{i}", "isrc": isrc, "title": f"等待{i}", "artist": "测试艺人", "album": "测试专辑",
                "storefront": "US", "view_url": f"https://music.apple.com/us/album/test/100?i=930{i}", "duration_ms": 200,
            })
        src = tmp_path / "src.m4a"
        _make_alac(src, bit_depth=16, sample_rate=44100, duration=0.2)
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src))
        jobs = rt.queue.enqueue_batch(songs, user_id="u")["job_ids"]

        # The only US song of the day is used up, and three network errors in a row send CN into a cooldown.
        assert rt.queue.process_job(jobs[0])["ok"] is True
        for _ in range(3):
            rt.pool.record_failure(accounts["CN"], "transport failure")
        now = int(time.time())

        def _job(job_id: str) -> dict[str, Any]:
            return next(j for j in rt.queue.list_jobs() if j["id"] == job_id)

        res = rt.queue.process_job(jobs[1])
        assert res["deferred"] is True and res["reason"] == "accounts_unavailable"
        waiting = _job(jobs[1])
        assert waiting["status"] == "queued" and waiting["attempts"] == 0 and waiting["error"] == ""
        assert now + 240 <= waiting["scheduled_at"] <= now + 310  # when CN is back, not at midnight when US is

        with rt.db.write() as conn:
            conn.execute("UPDATE accounts SET cooldown_until = 0 WHERE id = ?", (accounts["CN"],))
        assert rt.queue.process_job(jobs[1])["ok"] is True
        assert _job(jobs[1])["result"]["source_storefront"] == "CN"

        # Both used up: continue tomorrow.
        with rt.db.write() as conn:
            conn.execute("UPDATE accounts SET daily_limit = 1")
        res = rt.queue.process_job(jobs[2])
        midnight = (datetime.now() + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        assert res["deferred"] is True and 0 <= res["scheduled_at"] - midnight <= 65

        # No account that could come back by itself: say so right away, as before.
        with rt.db.write() as conn:
            conn.execute("UPDATE accounts SET enabled = 0")
        res = rt.queue.process_job(jobs[2])
        assert res["ok"] is False and "没有可用的已登录" in res["error"]
        assert _job(jobs[2])["status"] == "failed"
    finally:
        srv.close()
