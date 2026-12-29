"""Tests for Requirement H: delete_replaced_files defaults (fresh vs upgrade), full decode verification, rollback, and safety."""

from __future__ import annotations

import importlib.util
import logging
import subprocess
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.config import AuretoneConfig
from backend.db import Database
from backend.pipeline.audio import probe_audio_file, verify_audio_full_decode, write_tags_and_cover
from backend.workers import queue as queue_mod
from tests.test_region_upgrade import (
    REPO_ROOT,
    MockCatalogServer,
    _make_aac,
    _make_alac,
    _make_flac,
    _make_runtime,
)


def test_delete_replaced_files_default_fresh_vs_existing_db_upgrade(tmp_path: Path) -> None:
    # 1) Fresh install defaults to True and stays True across restarts
    fresh_cfg = AuretoneConfig(
        data_dir=tmp_path / "fresh_data",
        music_dir=tmp_path / "fresh_music",
        admin_user="admin",
        admin_password="admin-password",
        start_worker=False,
    )
    app_fresh = create_app(fresh_cfg)
    assert app_fresh.state.rt.queue.current_settings()["delete_replaced_files"] is True
    # Restart on the same fresh DB -> must STAY True (not flipped to False!)
    app_fresh_restarted = create_app(fresh_cfg)
    assert app_fresh_restarted.state.rt.queue.current_settings()["delete_replaced_files"] is True

    # 2) Existing v0.7.5 DB upgraded -> defaults to False (preserves keep-in-trash behavior) and stays False!
    proc = subprocess.run(
        ["git", "show", "v0.7.5:backend/db.py"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0 and proc.stdout.strip()
    old_mod_path = tmp_path / "db_v075.py"
    old_mod_path.write_text(proc.stdout, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("db_v075", str(old_mod_path))
    assert spec and spec.loader
    v075_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(v075_mod)

    upg_data = tmp_path / "upg_data"
    upg_data.mkdir(parents=True)
    old_db = v075_mod.Database(upg_data / "auretone.db")
    old_db.set_setting("output_format", "flac")
    assert old_db.get_setting("delete_replaced_files") is None

    upg_cfg = AuretoneConfig(
        data_dir=upg_data,
        music_dir=tmp_path / "upg_music",
        admin_user="admin",
        admin_password="admin-password",
        start_worker=False,
    )
    app_upg = create_app(upg_cfg)
    assert app_upg.state.rt.queue.current_settings()["delete_replaced_files"] is False
    # Restart keeps False
    app_upg2 = create_app(upg_cfg)
    assert app_upg2.state.rt.queue.current_settings()["delete_replaced_files"] is False

    # Settings API allows admin to toggle and blocks members
    with TestClient(app_upg2) as admin_cli, TestClient(app_upg2) as member_cli:
        assert admin_cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
        assert admin_cli.post("/api/users", json={"username": "bob", "password": "bob-password", "role": "member", "can_web_login": True}).status_code == 200
        assert member_cli.post("/api/auth/login", json={"username": "bob", "password": "bob-password"}).status_code == 200
        assert member_cli.patch("/api/settings", json={"delete_replaced_files": True}).status_code == 403
        r = admin_cli.patch("/api/settings", json={"delete_replaced_files": True})
        assert r.status_code == 200 and r.json()["settings"]["delete_replaced_files"] is True


def test_delete_replaced_files_on_verified_upgrade_keeps_other_trash_files_and_deletes_lrc_backup(
    tmp_path: Path, monkeypatch
) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt
        assert rt.queue.current_settings()["delete_replaced_files"] is True

        # Pre-existing unrelated file in trash -> MUST stay byte-identical!
        unrelated = cfg.trash_dir / "keep-me-forever.flac"
        unrelated.write_bytes(b"precious-unrelated-trash-bytes")

        f_auto = cfg.music_dir / "T" / "测试艺人" / "核对删" / "测试艺人 - 自动核对.flac"
        _make_flac(f_auto, bit_depth=16, sample_rate=44100, duration=0.4)
        write_tags_and_cover(
            f_auto,
            meta={"title": "自动核对", "artists": ["测试艺人"], "album": "核对删", "album_artist": "测试艺人", "isrc": "USDEL0000010", "source_storefront": "CN"},
            lyrics_lrc="[00:00.10]老词\n",
        )
        f_auto.with_suffix(".lrc").write_text("[00:00.10]老外置词\n", encoding="utf-8")

        srv.register_song("US", song_id="7801", isrc="USDEL0000010", title="自动核对", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"], duration_ms=400)
        src_24 = tmp_path / "src24_400ms.m4a"
        _make_alac(src_24, bit_depth=24, sample_rate=44100, duration=0.4)
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_24))

        rt.scanner.scan()
        assert rt.region_upgrade.run_once()["enqueued"] == 1
        jid = rt.queue.list_jobs(status="queued")[0]["id"]
        res = rt.queue.process_job(jid)
        assert res["ok"] is True and res["action"] == "upgraded"
        assert res["backup_deleted"] is True

        # This job's backup (both .flac and .lrc) was deleted, while unrelated trash file is untouched!
        assert list(cfg.trash_dir.glob("*自动核对*")) == []
        assert unrelated.is_file() and unrelated.read_bytes() == b"precious-unrelated-trash-bytes"
        assert probe_audio_file(f_auto, cfg.music_dir)["bit_depth"] == 24
    finally:
        srv.close()


def test_corrupt_decode_rolls_back_old_file_and_db_record_and_keeps_backup(tmp_path: Path, monkeypatch) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt
        assert rt.queue.current_settings()["delete_replaced_files"] is True

        # Format change (.m4a -> .flac) tests BOTH file restore and userdata/track_id rollback!
        old_m4a = cfg.music_dir / "T" / "测试艺人" / "损坏回滚" / "测试艺人 - 损坏回滚.m4a"
        _make_aac(old_m4a)
        write_tags_and_cover(
            old_m4a,
            meta={"title": "损坏回滚", "artists": ["测试艺人"], "album": "损坏回滚", "album_artist": "测试艺人", "isrc": "USCOR0000001", "source_storefront": "CN"},
        )
        orig_bytes = old_m4a.read_bytes()
        srv.register_song("US", song_id="7811", isrc="USCOR0000001", title="损坏回滚", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"], duration_ms=200)

        src_24 = tmp_path / "src24_200ms.m4a"
        _make_alac(src_24, bit_depth=24, sample_rate=44100, duration=0.2)
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_24))

        with TestClient(app) as client:
            assert client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
            rt.scanner.scan()
            old_id = client.get("/api/library/tracks").json()["items"][0]["id"]
            assert client.post(f"/api/me/favorites/{old_id}").status_code == 200

            # Real verify_audio_full_decode detects corrupted audio bytes!
            bad_flac = tmp_path / "corrupt.flac"
            bad_flac.write_bytes(b"fLaC-not-a-valid-stream-at-all")
            st, _ = verify_audio_full_decode(bad_flac, ffmpeg_bin=cfg.ffmpeg_bin)
            assert st == "corrupt"

            # Inject decode corruption during replacement verification
            monkeypatch.setattr(queue_mod, "verify_audio_full_decode", lambda *_a, **_k: ("corrupt", "CRC mismatch"))

            assert rt.region_upgrade.run_once()["enqueued"] == 1
            jid = rt.queue.list_jobs(status="queued")[0]["id"]
            res = rt.queue.process_job(jid)
            assert res["ok"] is False
            assert "已从回收站恢复原文件" in res["error"]

            # Original .m4a file, DB track row, and user favorite were restored; new .flac removed; backup kept in trash!
            assert old_m4a.is_file() and old_m4a.read_bytes() == orig_bytes
            assert not old_m4a.with_suffix(".flac").exists()
            assert len(list(cfg.trash_dir.glob("*损坏回滚.m4a"))) == 1
            tracks = client.get("/api/library/tracks").json()["items"]
            assert len(tracks) == 1 and tracks[0]["id"] == old_id
            assert client.get("/api/me/favorites").json()["ids"] == [old_id]
    finally:
        srv.close()


def test_duration_mismatch_timeout_toggle_off_and_unlink_error_keep_backup_safely(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt

        f_diff = cfg.music_dir / "T" / "测试艺人" / "H边界" / "测试艺人 - 时长不同.flac"
        f_to = cfg.music_dir / "T" / "测试艺人" / "H边界" / "测试艺人 - 解码超时.flac"
        f_off = cfg.music_dir / "T" / "测试艺人" / "H边界" / "测试艺人 - 开关关闭.flac"
        for f, title, isrc, sid in (
            (f_diff, "时长不同", "USHB0000001", "7821"),
            (f_to, "解码超时", "USHB0000002", "7822"),
            (f_off, "开关关闭", "USHB0000003", "7823"),
        ):
            _make_flac(f, bit_depth=16, sample_rate=44100, duration=0.4)
            write_tags_and_cover(f, meta={"title": title, "artists": ["测试艺人"], "album": "H边界", "album_artist": "测试艺人", "isrc": isrc, "source_storefront": "CN"})
            srv.register_song("US", song_id=sid, isrc=isrc, title=title, audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"], duration_ms=400)
        rt.scanner.scan()
        by_title = {r["title"]: r["id"] for r in rt.db.connect().execute("SELECT id, title FROM tracks").fetchall()}

        # 1) Manual upgrade with duration diff (0.4s -> 3.0s) & delete_replaced_files=True:
        #    keeps new file AND keeps old backup in trash with reason!
        src_long = tmp_path / "long_3s.m4a"
        _make_alac(src_long, bit_depth=24, sample_rate=44100, duration=3.0)
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_long))
        enq1 = rt.audit.enqueue_upgrades([{
            "replace_track_id": by_title["时长不同"],
            "candidate": {"title": "时长不同", "artist": "测试艺人", "album": "H边界", "storefront": "US", "isrc": "USHB0000001", "view_url": "https://music.apple.com/us/song/7821"},
        }])
        r1 = rt.queue.process_job(enq1["job_ids"][0])
        assert r1["ok"] is True and r1["action"] == "upgraded"
        assert r1["backup_deleted"] is False
        assert "时长相差" in r1["backup_kept_reason"]
        assert len(list(cfg.trash_dir.glob("*时长不同.flac"))) == 1

        # 2) Full decode timeout -> treated as unverified, new file kept, backup stays in trash!
        src_400 = tmp_path / "same_400ms.m4a"
        _make_alac(src_400, bit_depth=24, sample_rate=44100, duration=0.4)
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_400))
        monkeypatch.setattr(queue_mod, "verify_audio_full_decode", lambda *_a, **_k: ("timeout", "完整解码核对超时"))
        enq2 = rt.audit.enqueue_upgrades([{
            "replace_track_id": by_title["解码超时"],
            "candidate": {"title": "解码超时", "artist": "测试艺人", "album": "H边界", "storefront": "US", "isrc": "USHB0000002", "view_url": "https://music.apple.com/us/song/7822"},
        }])
        r2 = rt.queue.process_job(enq2["job_ids"][0])
        assert r2["ok"] is True and r2["backup_deleted"] is False
        assert "超时" in r2["backup_kept_reason"]
        assert len(list(cfg.trash_dir.glob("*解码超时.flac"))) == 1

        # 3) delete_replaced_files=False -> verify_audio_full_decode is NOT even called, backup stays in trash!
        rt.db.set_setting("delete_replaced_files", False)
        decode_calls = []
        monkeypatch.setattr(queue_mod, "verify_audio_full_decode", lambda *a, **k: (decode_calls.append(a), ("ok", ""))[1])
        enq3 = rt.audit.enqueue_upgrades([{
            "replace_track_id": by_title["开关关闭"],
            "candidate": {"title": "开关关闭", "artist": "测试艺人", "album": "H边界", "storefront": "US", "isrc": "USHB0000003", "view_url": "https://music.apple.com/us/song/7823"},
        }])
        r3 = rt.queue.process_job(enq3["job_ids"][0])
        assert r3["ok"] is True and r3["backup_deleted"] is False
        assert decode_calls == []
        assert len(list(cfg.trash_dir.glob("*开关关闭.flac"))) == 1
    finally:
        srv.close()


def test_lyrics_refresh_deletes_backup_and_unlink_failure_still_succeeds(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt
        assert rt.queue.current_settings()["delete_replaced_files"] is True

        f1 = cfg.music_dir / "T" / "测试艺人" / "歌词刷新" / "测试艺人 - 刷词成功删.flac"
        f2 = cfg.music_dir / "T" / "测试艺人" / "歌词刷新" / "测试艺人 - 删备份失败.flac"
        for f, title, isrc, sid in (
            (f1, "刷词成功删", "USLYD0000001", "7831"),
            (f2, "删备份失败", "USLYD0000002", "7832"),
        ):
            _make_flac(f, bit_depth=16, sample_rate=44100, duration=0.4)
            write_tags_and_cover(f, meta={"title": title, "artists": ["测试艺人"], "album": "歌词刷新", "album_artist": "测试艺人", "isrc": isrc})
            srv.register_song("US", song_id=sid, isrc=isrc, title=title, audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-16"], duration_ms=400)
        rt.scanner.scan()
        by_title = {r["title"]: r["id"] for r in rt.db.connect().execute("SELECT id, title FROM tracks").fetchall()}

        src_16 = tmp_path / "src16_400ms.m4a"
        _make_alac(src_16, bit_depth=16, sample_rate=44100, duration=0.4)
        ttml = tmp_path / "fresh.ttml"
        ttml.write_text('<?xml version="1.0"?><tt><body><div><p begin="00:00:00.100">新歌词</p></div></body></tt>', encoding="utf-8")
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_16))
        monkeypatch.setenv("FAKE_HIRO_TTML_FILE", str(ttml))

        # 1) Lyrics refresh replacement deletes its own backup when verified
        enq1 = rt.audit.enqueue_upgrades([{
            "replace_track_id": by_title["刷词成功删"],
            "reason": "lyrics",
            "candidate": {"title": "刷词成功删", "artist": "测试艺人", "album": "歌词刷新", "storefront": "US", "isrc": "USLYD0000001", "view_url": "https://music.apple.com/us/song/7831"},
        }])
        r1 = rt.queue.process_job(enq1["job_ids"][0])
        assert r1["ok"] is True and r1["backup_deleted"] is True
        assert list(cfg.trash_dir.glob("*刷词成功删*")) == []

        # 2) Unlink failure on backup only logs a warning and does NOT fail the job!
        orig_unlink = Path.unlink

        def _flaky_unlink(self_path: Path, *args, **kwargs):
            if self_path.parent.resolve() == cfg.trash_dir.resolve() and "删备份失败" in self_path.name:
                raise OSError("EACCES deleting backup")
            return orig_unlink(self_path, *args, **kwargs)

        monkeypatch.setattr(Path, "unlink", _flaky_unlink)
        enq2 = rt.audit.enqueue_upgrades([{
            "replace_track_id": by_title["删备份失败"],
            "reason": "lyrics",
            "candidate": {"title": "删备份失败", "artist": "测试艺人", "album": "歌词刷新", "storefront": "US", "isrc": "USLYD0000002", "view_url": "https://music.apple.com/us/song/7832"},
        }])
        with caplog.at_level(logging.WARNING):
            r2 = rt.queue.process_job(enq2["job_ids"][0])
        assert r2["ok"] is True
        assert r2["backup_deleted"] is False
        assert any("删除本次回收站备份失败" in rec.message for rec in caplog.records)
    finally:
        srv.close()


def test_unreadable_embedded_cover_is_not_mistaken_for_corrupt_audio(tmp_path: Path) -> None:
    from mutagen.flac import FLAC, Picture

    audio = tmp_path / "cover.flac"
    _make_flac(audio, bit_depth=16, sample_rate=44100, duration=0.3)
    flac = FLAC(str(audio))
    pic = Picture()
    pic.type, pic.mime, pic.data = 3, "image/jpeg", b"<html>not an image</html>" * 40
    pic.width = pic.height = 300
    pic.depth = 24
    flac.add_picture(pic)
    flac.save()

    assert verify_audio_full_decode(audio) == ("ok", "")
    # The audio itself is still checked end to end.
    data = audio.read_bytes()
    audio.write_bytes(data[: len(data) - 2000])
    assert verify_audio_full_decode(audio)[0] == "corrupt"
