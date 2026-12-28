"""Tests for existing /music scanning, cover extraction, lyrics reading, and HTTP Range streaming."""

from __future__ import annotations

import io
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from backend.app import create_app
from backend.config import AuretoneConfig
from backend.pipeline.audio import write_tags_and_cover


def _make_cover_jpeg() -> bytes:
    img = Image.new("RGB", (600, 600), color=(220, 45, 75))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def test_scan_existing_music_and_http_range_stream(tmp_path: Path) -> None:
    music_dir = tmp_path / "music"
    flac_path = music_dir / "Z" / "周杰伦" / "七里香" / "周杰伦 - 七里香.flac"
    alac_path = music_dir / "W" / "五月天" / "自传" / "五月天 - 派对动物.m4a"
    flac_path.parent.mkdir(parents=True, exist_ok=True)
    alac_path.parent.mkdir(parents=True, exist_ok=True)

    # Create real 24-bit/96kHz Hi-Res FLAC and 16-bit/44.1kHz ALAC M4A
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=96000:duration=0.4",
            "-sample_fmt", "s32", "-c:a", "flac", str(flac_path),
        ],
        check=True,
    )
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "sine=frequency=523:sample_rate=44100:duration=0.4",
            "-c:a", "alac", str(alac_path),
        ],
        check=True,
    )

    cover = _make_cover_jpeg()
    write_tags_and_cover(
        flac_path,
        meta={
            "title": "七里香",
            "artists": ["周杰伦"],
            "album": "七里香",
            "album_artist": "周杰伦",
            "genre": "Mandopop",
            "release_date": "2004-08-03",
            "track_no": 2,
            "isrc": "TWK970400702",
            "source_storefront": "US",
        },
        cover_bytes=cover,
        lyrics_lrc="[00:01.00]窗外的麻雀 在电线杆上多嘴\n",
    )
    write_tags_and_cover(
        alac_path,
        meta={
            "title": "派对动物",
            "artists": ["五月天"],
            "album": "自传",
            "album_artist": "五月天",
            "genre": "Chinese Rock",
            "release_date": "2016-07-21",
            "track_no": 3,
        },
        cover_bytes=cover,
    )
    alac_path.with_suffix(".lrc").write_text("[00:02.50]Let's go party party all night\n", encoding="utf-8")

    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=music_dir,
        admin_user="admin",
        admin_password="secret-password",
        start_worker=False,
    )
    with TestClient(create_app(cfg)) as client:
        assert client.post("/api/auth/login", json={"username": "admin", "password": "secret-password"}).status_code == 200

        # First scan indexes both tracks
        s1 = client.post("/api/library/scan").json()["scan"]
        assert s1["scanned"] == 2
        assert s1["added_or_updated"] == 2
        assert s1["skipped_unchanged"] == 0

        # Second scan skips unchanged files
        s2 = client.post("/api/library/scan").json()["scan"]
        assert s2["skipped_unchanged"] == 2
        assert s2["added_or_updated"] == 0

        stats = client.get("/api/library/stats").json()["stats"]
        assert stats["tracks"] == 2
        assert stats["artists"] == 2
        assert stats["quality_tiers"]["HIRES"] == 1
        assert stats["quality_tiers"]["LOSSLESS"] == 1

        tracks = client.get("/api/library/tracks").json()["items"]
        by_title = {t["title"]: t for t in tracks}
        qlx = by_title["七里香"]
        assert qlx["quality_tier"] == "HIRES"
        assert qlx["sample_rate"] == 96000
        assert qlx["has_cover"] is True
        assert qlx["cover_url"].startswith("/api/covers/")

        # Cover endpoint serves JPEG
        cov_resp = client.get(qlx["cover_url"])
        assert cov_resp.status_code == 200
        assert cov_resp.headers["content-type"] == "image/jpeg"

        # Lyrics endpoint serves embedded lyrics for FLAC and sidecar .lrc for ALAC
        lyr_qlx = client.get(f"/api/library/tracks/{qlx['id']}/lyrics").json()
        assert "窗外的麻雀" in lyr_qlx["lyrics"]
        party = by_title["派对动物"]
        lyr_party = client.get(f"/api/library/tracks/{party['id']}/lyrics").json()
        assert lyr_party["source"] == "sidecar_lrc"
        assert "party all night" in lyr_party["lyrics"]

        # HTTP Range streaming (full + 206 partial + 416 invalid)
        raw_bytes = flac_path.read_bytes()
        full = client.get(f"/api/stream/{qlx['id']}")
        assert full.status_code == 200
        assert full.content == raw_bytes

        part = client.get(f"/api/stream/{qlx['id']}", headers={"Range": "bytes=0-1023"})
        assert part.status_code == 206
        assert part.content == raw_bytes[:1024]
        assert part.headers["content-range"] == f"bytes 0-1023/{len(raw_bytes)}"

        bad = client.get(f"/api/stream/{qlx['id']}", headers={"Range": f"bytes={len(raw_bytes) + 10}-"})
        assert bad.status_code == 416

        # Deleting a file and re-scanning prunes DB cleanly
        alac_path.unlink()
        s3 = client.post("/api/library/scan").json()["scan"]
        assert s3["removed"] == 1
        assert client.get("/api/library/stats").json()["stats"]["tracks"] == 1
