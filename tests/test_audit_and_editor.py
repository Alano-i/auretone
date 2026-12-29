"""Tests for v0.2.0 Library Audit Center: health report, duplicate trash, tag editor + path fix, and Apple upgrade."""

from __future__ import annotations

import io
import json
import os
import subprocess
from pathlib import Path

from fastapi.testclient import TestClient
from mutagen.flac import FLAC
from PIL import Image

from backend.app import create_app
from backend.config import AuretoneConfig
from backend.pipeline.audio import write_tags_and_cover
from tests.test_multi_region_pipeline import FAKE_HIRO, FakeAmpServer, _generate_english_alac


def _make_flac(path: Path, *, sample_rate: int = 44100, hires: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={sample_rate}:duration=0.25",
    ]
    if hires:
        cmd.extend(["-sample_fmt", "s32"])
    cmd.extend(["-c:a", "flac", str(path)])
    subprocess.run(cmd, check=True)


def _sample_cover() -> bytes:
    img = Image.new("RGB", (400, 400), color=(240, 60, 80))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=88)
    return buf.getvalue()


def test_audit_duplicates_trash_and_light_tag_editor_with_path_normalization(tmp_path: Path) -> None:
    music = tmp_path / "music"
    hires_file = music / "L" / "李志" / "1701" / "李志 - 定西.flac"
    low_dup = music / "L" / "Li Zhi" / "1701" / "Li Zhi - 定西.flac"
    wedding = music / "L" / "Li Zhi" / "我爱南京" / "Li Zhi - 结婚.flac"

    _make_flac(hires_file, sample_rate=96000, hires=True)
    _make_flac(low_dup, sample_rate=44100, hires=False)
    _make_flac(wedding, sample_rate=44100, hires=False)

    cov = _sample_cover()
    write_tags_and_cover(
        hires_file,
        meta={"title": "定西", "artists": ["李志"], "album": "1701", "album_artist": "李志", "genre": "Mandopop", "track_no": 2, "isrc": "CNL001", "source_storefront": "US"},
        cover_bytes=cov,
    )
    write_tags_and_cover(
        low_dup,
        meta={"title": "定西", "artists": ["Li Zhi"], "album": "1701", "album_artist": "Li Zhi", "isrc": "CNL001"},
    )
    low_dup.with_suffix(".lrc").write_text("[00:01.00]test\n", encoding="utf-8")
    write_tags_and_cover(
        wedding,
        meta={"title": "结婚", "artists": ["Li Zhi"], "album": "我爱南京", "album_artist": "Li Zhi", "track_no": 3},
        cover_bytes=cov,
        lyrics_lrc="[00:05.00]结婚歌词\n",
    )

    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=music,
        admin_user="admin",
        admin_password="admin-password",
        start_worker=False,
    )
    app = create_app(cfg)
    with TestClient(app) as admin_cli, TestClient(app) as bot_cli:
        assert admin_cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
        assert admin_cli.post("/api/library/scan").json()["scan"]["added_or_updated"] == 3

        # 1) Audit report finds duplicate group (ranking 24-bit/96kHz Hi-Res first)
        rep = admin_cli.get("/api/audit/report").json()
        assert rep["summary"]["duplicate_groups_count"] == 1
        grp = rep["duplicate_groups"][0]
        assert grp["items"][0]["quality_tier"] == "HIRES"
        assert grp["items"][0]["recommended_keep"] is True
        assert grp["items"][1]["recommended_trash"] is True
        low_id = grp["items"][1]["id"]

        # API tokens (even at_rw_) must NOT be allowed to trash files or edit metadata
        rw_tok = admin_cli.post("/api/api-tokens", json={"label": "bot", "scope": "library_write"}).json()["raw_token"]
        hdrs = {"Authorization": f"Bearer {rw_tok}"}
        assert bot_cli.post("/api/audit/trash", json={"track_ids": [low_id]}, headers=hdrs).status_code == 403

        # 2) Admin safely moves low-res duplicate to /data/trash (never hard-deleted!)
        tr = admin_cli.post("/api/audit/trash", json={"track_ids": [low_id]})
        assert tr.status_code == 200, tr.text
        assert tr.json()["trashed"] == 1
        assert not low_dup.exists()
        assert len(list(cfg.trash_dir.glob("*定西.flac"))) == 1
        assert len(list(cfg.trash_dir.glob("*定西.lrc"))) == 1
        assert hires_file.is_file()

        # 3) Light tag editor: fix Li Zhi -> 李志; 老狼; 万晓利 + normalize_path=True
        tracks = admin_cli.get("/api/library/tracks").json()["items"]
        wed_id = next(t["id"] for t in tracks if t["title"] == "结婚")
        assert bot_cli.patch(f"/api/library/tracks/{wed_id}", json={"artist": "李志"}, headers=hdrs).status_code == 403

        edited = admin_cli.patch(
            f"/api/library/tracks/{wed_id}",
            json={
                "artist": "李志; 老狼; 万晓利",
                "album_artist": "李志",
                "genre": "Mandopop",
                "normalize_path": True,
            },
        )
        assert edited.status_code == 200, edited.text
        assert edited.json()["moved"] is True
        new_rel = edited.json()["track"]["file_path"]
        assert new_rel.startswith("L/李志/我爱南京/")
        new_abs = music / new_rel
        assert new_abs.is_file()
        assert not wedding.exists()
        # Old empty 'L/Li Zhi' directory tree was pruned cleanly!
        assert not (music / "L" / "Li Zhi").exists()

        # Embedded tags, cover art, and lyrics are all intact!
        fl = FLAC(str(new_abs))
        assert fl["artist"] == ["李志", "老狼", "万晓利"]
        assert fl["albumartist"] == ["李志"]
        assert fl["genre"] == ["Mandopop"]
        assert len(fl.pictures) == 1
        assert "结婚歌词" in fl["lyrics"][0]

        # 4) Batch path normalization skips conflicts gracefully while moving valid files
        mis1 = music / "Q" / "七叔" / "踏山河" / "01 - 七叔 - 踏山河.flac"
        conflict_src = music / "L" / "Old" / "1701" / "李志 - 定西.flac"
        _make_flac(mis1)
        _make_flac(conflict_src)
        write_tags_and_cover(mis1, meta={"title": "踏山河", "artists": ["七叔"], "album": "踏山河", "album_artist": "七叔"})
        write_tags_and_cover(conflict_src, meta={"title": "定西", "artists": ["李志"], "album": "1701", "album_artist": "李志"})
        admin_cli.post("/api/library/scan")
        rep_batch = admin_cli.get("/api/audit/report").json()
        m_ids = [m["id"] for m in rep_batch["path_mismatches"]]
        assert len(m_ids) == 2
        assert bot_cli.post("/api/audit/normalize-paths", json={"track_ids": m_ids}, headers=hdrs).status_code == 403
        bres = admin_cli.post("/api/audit/normalize-paths", json={"track_ids": m_ids}).json()
        assert bres["moved"] == 1
        assert len(bres["conflicts"]) == 1
        assert (music / "Q" / "七叔" / "踏山河" / "七叔 - 踏山河.flac").is_file()


def test_apple_upgrade_match_and_in_place_replacement_job(tmp_path: Path, monkeypatch) -> None:
    os.chmod(FAKE_HIRO, 0o755)
    amp_srv = FakeAmpServer()
    try:
        music = tmp_path / "music"
        legacy = music / "Z" / "周杰伦" / "七里香" / "周杰伦 - 七里香.flac"
        _make_flac(legacy, sample_rate=44100, hires=False)
        write_tags_and_cover(
            legacy,
            meta={"title": "七里香", "artists": ["周杰伦"], "album": "七里香", "album_artist": "周杰伦", "isrc": "TWK970400702"},
        )

        src_alac = tmp_path / "src.m4a"
        subprocess.run(
            [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=0.3",
                "-sample_fmt", "s32p", "-c:a", "alac",
                "-metadata", "title=Common Jasmin Orange",
                "-metadata", "artist=Jay Chou",
                "-metadata", "album=Common Jasmin Orange",
                "-metadata", "album_artist=Jay Chou",
                str(src_alac),
            ],
            check=True,
        )
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_alac))

        cfg = AuretoneConfig(
            data_dir=tmp_path / "data",
            music_dir=music,
            admin_user="admin",
            admin_password="admin-password",
            hiro_bin=str(FAKE_HIRO),
            amp_api_base=amp_srv.base,
            amp_token_override="fake-jwt",
            start_worker=False,
        )
        tw_dir = cfg.accounts_dir / "tw-main"
        tw_dir.mkdir(parents=True, exist_ok=True)
        (tw_dir / "session.json").write_text(json.dumps({"storefront": "143470-1,31"}), encoding="utf-8")

        app = create_app(cfg)
        rt = app.state.rt
        rt.db.set_setting("delete_replaced_files", False)
        with TestClient(app) as client:
            assert client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
            assert client.post("/api/library/scan").json()["scan"]["added_or_updated"] == 1

            rep = client.get("/api/audit/report").json()
            assert rep["summary"]["upgrade_candidates_count"] == 1
            tid = rep["non_apple_items"][0]["id"]

            # Match against Apple Music (TW storefront has hi-res-lossless for ISRC TWK970400702)
            matched = client.post("/api/audit/upgrade-match", json={"track_ids": [tid], "storefront": "TW"}).json()["items"]
            assert len(matched) == 1
            assert matched[0]["matched"] is True
            assert matched[0]["apple_hires"] is True

            # Enqueue & process in-place upgrade job
            enq = client.post(
                "/api/audit/upgrade-enqueue",
                json={"items": [{"replace_track_id": tid, "candidate": matched[0]["candidate"]}]},
            ).json()
            assert enq["queued"] == 1
            res = rt.queue.process_job(enq["job_ids"][0])
            assert res["ok"] is True, res
            assert res["action"] == "upgraded"
            assert res["source_storefront"] == "TW"
            # Old legacy file was backed up to /data/trash before overwrite!
            assert len(list(cfg.trash_dir.glob("*七里香.flac"))) == 1
            # Upgraded track in DB now carries Apple genre + storefront!
            rep2 = client.get("/api/audit/report").json()
            assert rep2["summary"]["upgrade_candidates_count"] == 0
    finally:
        amp_srv.close()
