"""Tests for Requirement G: configurable AURETONE_TRASH_DIR, validation, scanner skip, safe cross-FS move, and admin-only trash API."""

from __future__ import annotations

import json
import logging
import os
import shutil
import stat
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.config import AuretoneConfig
from backend.pipeline.audio import write_tags_and_cover
from backend.pipeline.trash import move_file_to_trash, prune_empty_parents, trash_dir_stats
from tests.test_region_upgrade import FAKE_HIRO, MockCatalogServer, _make_alac, _make_flac, _setup_account


def test_trash_dir_default_and_env_override_and_validation(tmp_path: Path, monkeypatch) -> None:
    data = tmp_path / "data"
    music = tmp_path / "music"

    # 1) Unset AURETONE_TRASH_DIR keeps data_dir / "trash"
    monkeypatch.delenv("AURETONE_TRASH_DIR", raising=False)
    cfg_default = AuretoneConfig(data_dir=data, music_dir=music, start_worker=False)
    assert cfg_default.trash_dir == (data / "trash").resolve()

    # 2) Set AURETONE_TRASH_DIR uses the configured path
    custom_trash = tmp_path / "bigdisk" / "trash"
    monkeypatch.setenv("AURETONE_TRASH_DIR", str(custom_trash))
    cfg_custom = AuretoneConfig(data_dir=data, music_dir=music, start_worker=False)
    assert cfg_custom.trash_dir == custom_trash.resolve()

    # 3) trash_dir == music_dir -> clear Chinese ValueError
    with pytest.raises(ValueError, match="不能与曲库目录.*相同"):
        AuretoneConfig(data_dir=data, music_dir=music, trash_dir=music, start_worker=False)

    # 4) trash_dir contains music_dir -> clear Chinese ValueError
    with pytest.raises(ValueError, match="不能包含曲库目录"):
        AuretoneConfig(data_dir=data, music_dir=music, trash_dir=tmp_path, start_worker=False)

    # 5) trash_dir INSIDE music_dir -> allowed!
    inside_trash = music / ".auretone_trash"
    cfg_inside = AuretoneConfig(data_dir=data, music_dir=music, trash_dir=inside_trash, start_worker=False)
    assert cfg_inside.trash_dir == inside_trash.resolve()


def test_custom_trash_receives_dedupe_and_upgrade_backups(tmp_path: Path, monkeypatch) -> None:
    srv = MockCatalogServer()
    try:
        os.chmod(FAKE_HIRO, 0o755)
        custom_trash = tmp_path / "bigdisk_trash"
        monkeypatch.setenv("AURETONE_TRASH_DIR", str(custom_trash))

        cfg = AuretoneConfig(
            data_dir=tmp_path / "data",
            music_dir=tmp_path / "music",
            admin_user="admin",
            admin_password="admin-password",
            hiro_bin=str(FAKE_HIRO),
            amp_api_base=srv.base,
            amp_token_override="fake-jwt",
            start_worker=False,
        )
        assert cfg.trash_dir == custom_trash.resolve()
        app = create_app(cfg)
        rt = app.state.rt
        rt.db.set_setting("delete_replaced_files", False)
        us_dir = _setup_account(cfg, "us-primary", "143441-1,31")
        rt.pool.add_account("美区主号", storefront="US", priority=10, daily_limit=500, state_dir=str(us_dir))

        f_dup_hi = cfg.music_dir / "T" / "测试艺人" / "专辑" / "测试艺人 - 重复歌.flac"
        f_dup_lo = cfg.music_dir / "T" / "测试艺人" / "专辑2" / "测试艺人 - 重复歌.flac"
        f_upg = cfg.music_dir / "T" / "测试艺人" / "升级" / "测试艺人 - 升级歌.flac"
        _make_flac(f_dup_hi, bit_depth=24, sample_rate=96000, duration=0.3)
        _make_flac(f_dup_lo, bit_depth=16, sample_rate=44100, duration=0.3)
        _make_flac(f_upg, bit_depth=16, sample_rate=44100, duration=0.3)
        write_tags_and_cover(f_dup_hi, meta={"title": "重复歌", "artists": ["测试艺人"], "album": "专辑", "album_artist": "测试艺人", "isrc": "USTR0000001", "source_storefront": "US"})
        write_tags_and_cover(f_dup_lo, meta={"title": "重复歌", "artists": ["测试艺人"], "album": "专辑2", "album_artist": "测试艺人", "isrc": "USTR0000001", "source_storefront": "CN"})
        write_tags_and_cover(f_upg, meta={"title": "升级歌", "artists": ["测试艺人"], "album": "升级", "album_artist": "测试艺人", "isrc": "USTR0000002", "source_storefront": "CN"})

        srv.register_song("US", song_id="7601", isrc="USTR0000002", title="升级歌", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"], duration_ms=300)
        src_24 = tmp_path / "src24.m4a"
        _make_alac(src_24, bit_depth=24, sample_rate=44100, duration=0.3)
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_24))

        rt.scanner.scan()

        # 1) Dedupe trash goes to custom_trash
        lo_id = rt.db.connect().execute("SELECT id FROM tracks WHERE album = '专辑2'").fetchone()["id"]
        tr = rt.audit.trash_tracks([lo_id])
        assert tr["trashed"] == 1
        assert len(list(custom_trash.glob("*重复歌.flac"))) == 1
        assert not (cfg.data_dir / "trash").exists()

        # 2) Auto upgrade backup goes to custom_trash
        assert rt.region_upgrade.run_once()["enqueued"] == 1
        jid = rt.queue.list_jobs(status="queued")[0]["id"]
        res = rt.queue.process_job(jid)
        assert res["ok"] is True and res["action"] == "upgraded"
        assert len(list(custom_trash.glob("*升级歌.flac"))) == 1
        assert not (cfg.data_dir / "trash").exists()
    finally:
        srv.close()


def test_trash_inside_music_dir_is_skipped_by_scanner_and_protected_from_prune(tmp_path: Path) -> None:
    music = tmp_path / "music"
    trash = music / ".trash"
    cfg = AuretoneConfig(data_dir=tmp_path / "data", music_dir=music, trash_dir=trash, start_worker=False)
    app = create_app(cfg)
    rt = app.state.rt

    live_song = music / "T" / "测试艺人" / "专辑" / "测试艺人 - 正常歌.flac"
    trashed_song = trash / "20261229-测试艺人 - 正常歌.flac"
    trashed_nested = trash / "sub" / "old.flac"
    _make_flac(live_song, duration=0.2)
    _make_flac(trashed_song, duration=0.2)
    _make_flac(trashed_nested, duration=0.2)
    write_tags_and_cover(live_song, meta={"title": "正常歌", "artists": ["测试艺人"], "album": "专辑", "album_artist": "测试艺人", "isrc": "USIN0000001"})
    write_tags_and_cover(trashed_song, meta={"title": "正常歌", "artists": ["测试艺人"], "album": "专辑", "album_artist": "测试艺人", "isrc": "USIN0000001"})

    scan = rt.scanner.scan()
    assert scan["scanned"] == 1
    tracks = rt.db.connect().execute("SELECT file_path FROM tracks").fetchall()
    assert [r["file_path"] for r in tracks] == ["T/测试艺人/专辑/测试艺人 - 正常歌.flac"]

    # Empty trash dir inside music_dir must NOT be deleted by prune_empty_parents!
    empty_trash = music / "nested" / "trash_keep"
    empty_trash.mkdir(parents=True)
    prune_empty_parents(empty_trash, music, keep_dirs=(empty_trash,))
    assert empty_trash.is_dir()


def test_unwritable_trash_logs_warning_at_startup_and_aborts_replacement_preserving_source(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    srv = MockCatalogServer()
    ro_trash = tmp_path / "ro_trash"
    ro_trash.mkdir(parents=True)
    os.chmod(ro_trash, stat.S_IRUSR | stat.S_IXUSR)
    try:
        os.chmod(FAKE_HIRO, 0o755)
        cfg = AuretoneConfig(
            data_dir=tmp_path / "data",
            music_dir=tmp_path / "music",
            trash_dir=ro_trash,
            admin_user="admin",
            admin_password="admin-password",
            hiro_bin=str(FAKE_HIRO),
            amp_api_base=srv.base,
            amp_token_override="fake-jwt",
            start_worker=False,
        )
        # Startup MUST NOT fail, and MUST log a warning!
        with caplog.at_level(logging.WARNING):
            app = create_app(cfg)
        assert any("回收站目录不可写" in r.message for r in caplog.records)

        rt = app.state.rt
        us_dir = _setup_account(cfg, "us-primary", "143441-1,31")
        rt.pool.add_account("美区主号", storefront="US", priority=10, daily_limit=500, state_dir=str(us_dir))

        f = cfg.music_dir / "T" / "测试艺人" / "只读" / "测试艺人 - 不可写回收站.flac"
        _make_flac(f, bit_depth=16, sample_rate=44100, duration=0.3)
        write_tags_and_cover(f, meta={"title": "不可写回收站", "artists": ["测试艺人"], "album": "只读", "album_artist": "测试艺人", "isrc": "USRO0000001", "source_storefront": "CN"})
        orig_bytes = f.read_bytes()
        srv.register_song("US", song_id="7701", isrc="USRO0000001", title="不可写回收站", audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"], duration_ms=300)
        rt.scanner.scan()

        src_24 = tmp_path / "src24.m4a"
        _make_alac(src_24, bit_depth=24, sample_rate=44100, duration=0.3)
        monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_24))

        assert rt.region_upgrade.run_once()["enqueued"] == 1
        jid = rt.queue.list_jobs(status="queued")[0]["id"]
        res = rt.queue.process_job(jid)
        assert res["ok"] is False
        assert "回收站" in res["error"]
        assert f.read_bytes() == orig_bytes

        # Duplicate trash_tracks also fails cleanly and preserves source file + DB row!
        tid = rt.db.connect().execute("SELECT id FROM tracks").fetchone()["id"]
        with TestClient(app) as client:
            assert client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
            r = client.post("/api/audit/trash", json={"track_ids": [tid]})
            assert r.status_code == 500
            assert "回收站" in r.text
            assert f.read_bytes() == orig_bytes
            assert rt.db.connect().execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 1
    finally:
        os.chmod(ro_trash, stat.S_IRWXU)
        srv.close()


def test_cross_fs_move_mid_failure_keeps_source_and_cleans_temp_file(tmp_path: Path, monkeypatch) -> None:
    music = tmp_path / "music"
    trash = tmp_path / "other_disk_trash"
    src = music / "T" / "艺人" / "专辑" / "歌.flac"
    lrc = src.with_suffix(".lrc")
    src.parent.mkdir(parents=True)
    src.write_bytes(b"original-flac-bytes-123456")
    lrc.write_text("[00:01.00]lyric\n", encoding="utf-8")

    # 1) Simulate os.replace failing mid-move -> source & lrc stay intact, temp file removed!
    def _fail_replace(*_a, **_k):
        raise OSError("EXDEV / disk full on rename")

    monkeypatch.setattr(os, "replace", _fail_replace)
    with pytest.raises(OSError, match="回收站"):
        move_file_to_trash(src, trash, music, tag="t1")
    assert src.is_file() and src.read_bytes() == b"original-flac-bytes-123456"
    assert lrc.is_file()
    assert list(trash.glob("*.part")) == []
    assert list(trash.glob("*歌.flac")) == []

    # 2) Simulate shutil.copy2 failing mid-copy -> source stays intact, temp file removed!
    monkeypatch.undo()

    def _fail_copy(s, d, *a, **k):
        Path(d).write_bytes(b"partial")
        raise OSError("I/O error mid copy")

    monkeypatch.setattr(shutil, "copy2", _fail_copy)
    with pytest.raises(OSError, match="回收站"):
        move_file_to_trash(src, trash, music, tag="t2")
    assert src.is_file() and src.read_bytes() == b"original-flac-bytes-123456"
    assert list(trash.glob("*.part")) == []


def test_trash_info_api_permissions_and_bounded_stats(tmp_path: Path) -> None:
    custom_trash = tmp_path / "secret_trash_mount"
    custom_trash.mkdir(parents=True)
    (custom_trash / "a.flac").write_bytes(b"x" * 1024)
    (custom_trash / "b.flac").write_bytes(b"y" * 2048)

    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        trash_dir=custom_trash,
        admin_user="admin",
        admin_password="admin-password",
        start_worker=False,
    )
    app = create_app(cfg)
    with TestClient(app) as admin_cli, TestClient(app) as member_cli, TestClient(app) as tok_cli:
        assert admin_cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
        assert admin_cli.post("/api/users", json={"username": "bob", "password": "bob-password", "role": "member", "can_web_login": True}).status_code == 200
        assert member_cli.post("/api/auth/login", json={"username": "bob", "password": "bob-password"}).status_code == 200
        ro_tok = admin_cli.post("/api/api-tokens", json={"label": "ro", "scope": "read_only"}).json()["raw_token"]
        rw_tok = admin_cli.post("/api/api-tokens", json={"label": "rw", "scope": "library_write"}).json()["raw_token"]

        # Admin sees path and size
        r_admin = admin_cli.get("/api/system/trash")
        assert r_admin.status_code == 200
        data = r_admin.json()
        assert data["path"] == str(custom_trash.resolve())
        assert data["file_count"] == 2
        assert data["total_bytes"] == 3072
        assert data["writable"] is True
        assert data["truncated"] is False

        # Normal member & API tokens get 403 and cannot see trash path anywhere!
        assert member_cli.get("/api/system/trash").status_code == 403
        assert tok_cli.get("/api/system/trash", headers={"Authorization": f"Bearer {ro_tok}"}).status_code == 403
        assert tok_cli.get("/api/system/trash", headers={"Authorization": f"Bearer {rw_tok}"}).status_code == 403
        assert "secret_trash_mount" not in json.dumps(member_cli.get("/api/settings").json())
        assert "secret_trash_mount" not in json.dumps(member_cli.get("/api/health").json())

    # Bounded stats cap works when max_files is exceeded
    bounded = trash_dir_stats(custom_trash, max_files=1)
    assert bounded["truncated"] is True
    assert bounded["file_count"] == 1
