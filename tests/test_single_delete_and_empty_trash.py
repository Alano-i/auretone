"""Tests for Requirement I: single-track delete, deleted-recording suppression across all auto sources, empty trash, permissions, and v0.7.5 DB compatibility."""

from __future__ import annotations

import importlib.util
import os
import stat
import subprocess
import time
from pathlib import Path

from fastapi.testclient import TestClient

from backend.app import create_app
from backend.config import AuretoneConfig
from backend.db import Database
from backend.pipeline.audio import write_tags_and_cover
from backend.pipeline.playcontext import PlayContext
from tests.test_region_upgrade import (
    REPO_ROOT,
    MockCatalogServer,
    _make_alac,
    _make_flac,
    _make_runtime,
)


def test_single_track_delete_moves_file_cancels_jobs_and_handles_missing_and_unwritable(
    tmp_path: Path, monkeypatch
) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt

        f_live = cfg.music_dir / "T" / "测试艺人" / "删除测试" / "测试艺人 - 正常删除.flac"
        f_gone = cfg.music_dir / "T" / "测试艺人" / "删除测试" / "测试艺人 - 文件已丢失.flac"
        f_inflight = cfg.music_dir / "T" / "测试艺人" / "删除测试" / "测试艺人 - 下载中被删.flac"
        for f, title, isrc, sid in (
            (f_live, "正常删除", "USDEL1000001", "6001"),
            (f_gone, "文件已丢失", "USDEL1000002", "6002"),
            (f_inflight, "下载中被删", "USDEL1000003", "6003"),
        ):
            _make_flac(f, bit_depth=16, sample_rate=44100, duration=0.3)
            write_tags_and_cover(
                f,
                meta={"title": title, "artists": ["测试艺人"], "album": "删除测试", "album_artist": "测试艺人", "isrc": isrc, "source_storefront": "CN"},
            )
            srv.register_song("US", song_id=sid, isrc=isrc, title=title, audio_traits=["lossless"], hls_groups=["audio-alac-stereo-44100-24"], duration_ms=300)

        rt.scanner.scan()
        by_title = {r["title"]: r["id"] for r in rt.db.connect().execute("SELECT id, title FROM tracks").fetchall()}

        with TestClient(app) as admin_cli, TestClient(app) as member_cli, TestClient(app) as tok_cli:
            assert admin_cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
            assert admin_cli.post("/api/users", json={"username": "bob", "password": "bob-password", "role": "member", "can_web_login": True}).status_code == 200
            assert member_cli.post("/api/auth/login", json={"username": "bob", "password": "bob-password"}).status_code == 200
            ro_tok = admin_cli.post("/api/api-tokens", json={"label": "ro", "scope": "read_only"}).json()["raw_token"]
            rw_tok = admin_cli.post("/api/api-tokens", json={"label": "rw", "scope": "library_write"}).json()["raw_token"]

            # Permissions: member and API tokens get 403
            tid_live = by_title["正常删除"]
            assert member_cli.get(f"/api/library/tracks/{tid_live}/delete-info").status_code == 403
            assert member_cli.delete(f"/api/library/tracks/{tid_live}").status_code == 403
            assert tok_cli.delete(f"/api/library/tracks/{tid_live}", headers={"Authorization": f"Bearer {ro_tok}"}).status_code == 403
            assert tok_cli.delete(f"/api/library/tracks/{tid_live}", headers={"Authorization": f"Bearer {rw_tok}"}).status_code == 403

            # Favorite & queued replacement job on f_live
            assert admin_cli.post(f"/api/me/favorites/{tid_live}").status_code == 200
            enq_q = rt.audit.enqueue_upgrades([{
                "replace_track_id": tid_live,
                "candidate": {"title": "正常删除", "artist": "测试艺人", "album": "删除测试", "storefront": "US", "isrc": "USDEL1000001", "view_url": "https://music.apple.com/us/song/6001"},
            }])
            queued_job_id = enq_q["job_ids"][0]

            # 1) Unwritable trash -> delete fails (500) and keeps BOTH file and DB row!
            os.chmod(cfg.trash_dir, stat.S_IRUSR | stat.S_IXUSR)
            try:
                r_fail = admin_cli.delete(f"/api/library/tracks/{tid_live}")
                assert r_fail.status_code == 500
                assert "回收站" in r_fail.text
                assert f_live.is_file()
                assert rt.db.connect().execute("SELECT 1 FROM tracks WHERE id = ?", (tid_live,)).fetchone() is not None
            finally:
                os.chmod(cfg.trash_dir, stat.S_IRWXU)

            # 2) Normal single delete -> moves to trash, removes DB row & favorite, cancels queued replacement job!
            info = admin_cli.get(f"/api/library/tracks/{tid_live}/delete-info").json()
            assert info["in_album"] is True and info["suppresses_redownload"] is True
            r_del = admin_cli.delete(f"/api/library/tracks/{tid_live}")
            assert r_del.status_code == 200 and r_del.json()["trashed"] == 1
            assert not f_live.exists()
            assert len(list(cfg.trash_dir.glob("*正常删除.flac"))) == 1
            assert rt.db.connect().execute("SELECT 1 FROM tracks WHERE id = ?", (tid_live,)).fetchone() is None
            assert admin_cli.get("/api/me/favorites").json()["ids"] == []
            j_cancelled = next(j for j in rt.queue.list_jobs() if j["id"] == queued_job_id)
            assert j_cancelled["status"] == "cancelled"

            # 3) Already-missing disk file -> delete still cleans up DB row cleanly!
            f_gone.unlink()
            r_gone = admin_cli.delete(f"/api/library/tracks/{by_title['文件已丢失']}")
            assert r_gone.status_code == 200 and r_gone.json()["trashed"] == 1
            assert rt.db.connect().execute("SELECT 1 FROM tracks WHERE id = ?", (by_title["文件已丢失"],)).fetchone() is None

            # 4) In-flight manual replacement job aborts cleanly if target is deleted mid-download!
            src_24 = tmp_path / "src24.m4a"
            _make_alac(src_24, bit_depth=24, sample_rate=44100, duration=0.3)
            monkeypatch.setenv("FAKE_HIRO_AUDIO_FILE", str(src_24))
            tid_inf = by_title["下载中被删"]
            enq_inf = rt.audit.enqueue_upgrades([{
                "replace_track_id": tid_inf,
                "candidate": {"title": "下载中被删", "artist": "测试艺人", "album": "删除测试", "storefront": "US", "isrc": "USDEL1000003", "view_url": "https://music.apple.com/us/song/6003"},
            }])
            fetched = rt.queue.fetch_source(enq_inf["job_ids"][0])
            assert not isinstance(fetched, dict)
            # Delete track while replacement download is archiving
            assert admin_cli.delete(f"/api/library/tracks/{tid_inf}").status_code == 200
            arch_res = rt.queue.archive_source(fetched)
            assert arch_res["ok"] is True and arch_res["action"] == "aborted_missing_target"
            assert rt.db.connect().execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 0
            assert list(cfg.music_dir.rglob("*.flac")) == []
    finally:
        srv.close()


def test_deleted_recording_suppressed_across_subscriptions_autocomplete_album_open_prefetch_and_cleared_on_manual(
    tmp_path: Path, monkeypatch
) -> None:
    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt

        f1 = cfg.music_dir / "T" / "测试艺人" / "专辑A" / "测试艺人 - 删后不回.flac"
        _make_flac(f1, bit_depth=16, sample_rate=44100, duration=0.3)
        write_tags_and_cover(
            f1,
            meta={
                "title": "删后不回",
                "artists": ["测试艺人"],
                "album": "专辑A",
                "album_artist": "测试艺人",
                "isrc": "USSUP0000001",
                "apple_song_id": "6101",
                "source_storefront": "US",
            },
        )
        # Also a duplicate group: keep Hi-Res, trash Lo-Res -> MUST NOT suppress!
        f_hi = cfg.music_dir / "T" / "测试艺人" / "专辑B" / "测试艺人 - 去重保留.flac"
        f_lo = cfg.music_dir / "T" / "测试艺人" / "专辑B2" / "测试艺人 - 去重保留.flac"
        _make_flac(f_hi, bit_depth=24, sample_rate=96000, duration=0.3)
        _make_flac(f_lo, bit_depth=16, sample_rate=44100, duration=0.3)
        write_tags_and_cover(f_hi, meta={"title": "去重保留", "artists": ["测试艺人"], "album": "专辑B", "album_artist": "测试艺人", "isrc": "USDUP0000001", "apple_song_id": "6201", "source_storefront": "US"})
        write_tags_and_cover(f_lo, meta={"title": "去重保留", "artists": ["测试艺人"], "album": "专辑B2", "album_artist": "测试艺人", "isrc": "USDUP0000001", "source_storefront": "CN"})

        rt.scanner.scan()
        by_path = {r["file_path"]: r["id"] for r in rt.db.connect().execute("SELECT id, file_path FROM tracks").fetchall()}
        tid_del = next(v for k, v in by_path.items() if "删后不回" in k)
        tid_lo = next(v for k, v in by_path.items() if "专辑B2" in k)

        # Seed a subscription with 2 multi-region entries for "删后不回" (US by ISRC + JP cross-region different ISRC same title!)
        # plus 1 entry for "去重保留"
        now = int(time.time())
        with rt.db.write() as conn:
            conn.execute(
                "INSERT INTO subscriptions (artist_id, name, preferred_storefront, enabled, created_at, updated_at) VALUES ('999', '测试艺人', '', 1, ?, ?)",
                (now, now),
            )
            conn.execute(
                """
                INSERT INTO subscription_items (
                    ref_id, artist_id, apple_song_id, isrc, title, artist, album, album_id,
                    manual_override, state, created_at, updated_at
                ) VALUES
                    ('am:US:6101', '999', '6101', 'USSUP0000001', '删后不回', '测试艺人', '专辑A', 'alb1', '', 'imported', ?, ?),
                    ('am:JP:6199', '999', '6199', 'JPDIF0000099', '删后不回', '测试艺人', '专辑A (JP)', 'alb2', '', 'skipped', ?, ?),
                    ('am:US:6201', '999', '6201', 'USDUP0000001', '去重保留', '测试艺人', '专辑B', 'alb3', '', 'imported', ?, ?)
                """,
                (now, now, now, now, now, now),
            )

        # 1) Dedupe: trash low-res copy while Hi-Res remains -> NO deleted_recordings row, NO manual_override='skip'!
        rt.audit.trash_tracks([tid_lo])
        assert rt.db.is_recording_deleted({"isrc": "USDUP0000001", "apple_song_id": "6201"}) is False
        with rt.db.read() as conn:
            ov_dup = conn.execute("SELECT manual_override FROM subscription_items WHERE ref_id = 'am:US:6201'").fetchone()["manual_override"]
            assert ov_dup == ""

        # 2) Real single delete of "删后不回" -> records deleted_recordings & marks ALL multi-region subscription items skip!
        res_del = rt.audit.trash_tracks([tid_del])
        assert res_del["suppressed_recordings"] == 1
        assert rt.db.is_recording_deleted({"isrc": "USSUP0000001", "apple_song_id": "6101", "title": "删后不回", "artist": "测试艺人"}) is True

        with rt.db.read() as conn:
            sub_rows = {
                r["ref_id"]: (r["manual_override"], r["state"])
                for r in conn.execute("SELECT ref_id, manual_override, state FROM subscription_items WHERE artist_id = '999'").fetchall()
            }
        assert sub_rows["am:US:6101"] == ("skip", "skipped")
        assert sub_rows["am:JP:6199"] == ("skip", "skipped")

        # Re-running _prune_and_reconcile must NOT revert them to pending!
        rt.subs._prune_and_reconcile("999")
        with rt.db.read() as conn:
            states = {r["ref_id"]: r["state"] for r in conn.execute("SELECT ref_id, state FROM subscription_items WHERE artist_id = '999'").fetchall()}
        assert states["am:US:6101"] == "skipped"
        assert states["am:JP:6199"] == "skipped"

        # 3) Automatic enqueue (album_autocomplete) MUST skip the deleted recording!
        deleted_song = {
            "apple_song_id": "6101",
            "isrc": "USSUP0000001",
            "title": "删后不回",
            "artist": "测试艺人",
            "album_artist": "测试艺人",
            "album": "专辑A",
            "disc_no": 1,
            "track_no": 1,
            "storefront": "US",
            "lang": "zh-Hans-CN",
            "view_url": "https://music.apple.com/us/song/6101",
        }
        other_song = {
            "apple_song_id": "6102",
            "isrc": "USOK00000002",
            "title": "正常歌曲",
            "artist": "测试艺人",
            "album_artist": "测试艺人",
            "album": "专辑A",
            "disc_no": 1,
            "track_no": 2,
            "storefront": "US",
            "lang": "zh-Hans-CN",
            "view_url": "https://music.apple.com/us/song/6102",
        }
        rt.db.set_setting("auto_complete_album_mode", "all")
        rt.db.set_setting("auto_quota_reserve", 0)
        monkeypatch.setattr(
            rt.amp,
            "cached_album",
            lambda *_a, **_k: {
                "album_id": "alb1",
                "name": "专辑A",
                "artist": "测试艺人",
                "is_compilation": False,
                "track_count": 2,
                "tracks": [deleted_song, other_song],
            },
        )
        admin_user = {"id": "u_admin", "role": "admin"}
        rt.ondemand._enqueue_album(admin_user, other_song, "alb1", "US", "zh-Hans-CN", 20)
        queued_titles = [j["payload"]["title"] for j in rt.queue.list_jobs(status="queued")]
        assert "删后不回" not in queued_titles

        # 4) album_open (_prepare_album_first) MUST skip the deleted recording!
        fetched_calls = []
        monkeypatch.setattr(rt.ondemand, "_fetch_remote", lambda *a, **k: fetched_calls.append((a, k)))
        monkeypatch.setattr(rt.ondemand, "lookup_song", lambda sid, *_a, **_k: deleted_song if sid == "6101" else other_song)
        rt.ondemand._prepare_album_first(admin_user, "US:alb1", "6101", "US")
        assert fetched_calls == []

        # 5) prefetch (_prefetch_after & _prefetch) MUST skip the deleted recording!
        ctx = PlayContext(
            kind="album",
            key="US:alb1",
            storefront="US",
            song_ids=("am-song-6102", "am-song-6101"),
            aliases=(("am-song-6102",), ("am-song-6101",)),
            album_id="alb1",
        )
        submitted = []
        monkeypatch.setattr(rt.ondemand._prefetcher, "submit", lambda fn, *a: submitted.append((fn, a)))
        rt.ondemand._prefetch_after(admin_user, ctx, 0)
        assert submitted == []
        rt.ondemand._prefetch(deleted_song, admin_user)
        assert fetched_calls == []

        # 6) Explicit manual download clears deleted_recordings AND clears subscription manual_override='skip'!
        enq_manual = rt.queue.enqueue_batch([deleted_song], user_id="u_admin", priority=100)
        assert enq_manual["queued"] == 1
        assert rt.db.is_recording_deleted(deleted_song) is False
        with rt.db.read() as conn:
            ov_after = {
                r["ref_id"]: r["manual_override"]
                for r in conn.execute("SELECT ref_id, manual_override FROM subscription_items WHERE artist_id = '999'").fetchall()
            }
        assert ov_after["am:US:6101"] == ""
        assert ov_after["am:JP:6199"] == ""

        # Explicit on-demand claim_song also clears deleted_recordings!
        rt.db.record_deleted_recording(deleted_song)
        assert rt.db.is_recording_deleted(deleted_song) is True
        rt.queue.claim_song({**deleted_song, "source": "ondemand"}, user_id="u_admin", priority=0)
        assert rt.db.is_recording_deleted(deleted_song) is False
    finally:
        srv.close()


def test_empty_trash_safety_symlink_foreign_files_running_job_and_permissions(tmp_path: Path) -> None:
    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        admin_user="admin",
        admin_password="admin-password",
        start_worker=False,
    )
    app = create_app(cfg)
    rt = app.state.rt

    # Create a real library track so we verify empty_trash never touches library
    f_lib = cfg.music_dir / "T" / "艺人" / "专辑" / "歌.flac"
    _make_flac(f_lib, duration=0.2)
    write_tags_and_cover(f_lib, meta={"title": "歌", "artists": ["艺人"], "album": "专辑", "album_artist": "艺人"})
    rt.scanner.scan()

    # Populate trash_dir with:
    # 1) Auretone-generated audio + lrc + legacy lrc -> MUST be deleted
    a1 = cfg.trash_dir / "20261229-120000-upg-abc123-old.flac"
    a2 = cfg.trash_dir / "20261229-120000-abc123-dup.lrc"
    a3 = cfg.trash_dir / "upg-abc123-stale.lrc"
    a1.write_bytes(b"a" * 1000)
    a2.write_bytes(b"b" * 200)
    a3.write_bytes(b"c" * 100)
    # 2) Foreign user file & subdir -> MUST stay untouched!
    foreign = cfg.trash_dir / "my-personal-notes.txt"
    foreign.write_bytes(b"keep-this")
    subdir = cfg.trash_dir / "custom_folder"
    subdir.mkdir()
    (subdir / "20261229-120000-abc-inside.flac").write_bytes(b"nested-keep")
    # 3) Symlink with Auretone-like name pointing to an external file -> MUST NOT be followed or deleted!
    ext_target = tmp_path / "external_precious.flac"
    ext_target.write_bytes(b"external-precious-data")
    sym = cfg.trash_dir / "20261229-120000-abc123-symlink.flac"
    sym.symlink_to(ext_target)

    with TestClient(app) as admin_cli, TestClient(app) as member_cli, TestClient(app) as tok_cli:
        assert admin_cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
        assert admin_cli.post("/api/users", json={"username": "bob", "password": "bob-password", "role": "member", "can_web_login": True}).status_code == 200
        assert member_cli.post("/api/auth/login", json={"username": "bob", "password": "bob-password"}).status_code == 200
        ro_tok = admin_cli.post("/api/api-tokens", json={"label": "ro", "scope": "read_only"}).json()["raw_token"]
        rw_tok = admin_cli.post("/api/api-tokens", json={"label": "rw", "scope": "library_write"}).json()["raw_token"]

        # Permissions: member & API tokens get 403
        assert member_cli.post("/api/system/trash/empty").status_code == 403
        assert tok_cli.post("/api/system/trash/empty", headers={"Authorization": f"Bearer {ro_tok}"}).status_code == 403
        assert tok_cli.post("/api/system/trash/empty", headers={"Authorization": f"Bearer {rw_tok}"}).status_code == 403

        # Stats show exact clearable count (3) and bytes (1300)
        st = admin_cli.get("/api/system/trash").json()
        assert st["clearable_count"] == 3
        assert st["clearable_bytes"] == 1300

        # Refused (409) while a replacement job is running!
        now = int(time.time())
        with rt.db.write() as conn:
            conn.execute(
                """
                INSERT INTO jobs (id, kind, status, priority, payload_json, created_at, updated_at)
                VALUES ('job_rep_run', 'download', 'running', 80, '{"replace_track_id":"trk_1"}', ?, ?)
                """,
                (now, now),
            )
        r_busy = admin_cli.post("/api/system/trash/empty")
        assert r_busy.status_code == 409
        assert a1.is_file()

        # Once replacement job is no longer running -> empties ONLY Auretone top-level files!
        with rt.db.write() as conn:
            conn.execute("UPDATE jobs SET status = 'succeeded' WHERE id = 'job_rep_run'")
        r_ok = admin_cli.post("/api/system/trash/empty")
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["deleted_files"] == 3
        assert body["freed_bytes"] == 1300

        assert cfg.trash_dir.is_dir()
        assert not a1.exists() and not a2.exists() and not a3.exists()
        assert foreign.is_file() and foreign.read_bytes() == b"keep-this"
        assert (subdir / "20261229-120000-abc-inside.flac").is_file()
        assert sym.is_symlink() and ext_target.is_file() and ext_target.read_bytes() == b"external-precious-data"
        assert f_lib.is_file()
        assert rt.db.connect().execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 1

    # Verify Subsonic router exposes NO delete endpoint
    subsonic_paths = [getattr(r, "path", "") for r in app.routes if "/rest/" in getattr(r, "path", "")]
    assert not any("delete" in p.lower() for p in subsonic_paths)


def test_v075_db_opens_upgraded_schema_with_deleted_recordings_cleanly(tmp_path: Path) -> None:
    proc = subprocess.run(
        ["git", "show", "v0.7.5:backend/db.py"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0 and proc.stdout.strip()
    mod_path = tmp_path / "db_v075_compat.py"
    mod_path.write_text(proc.stdout, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("db_v075_compat", str(mod_path))
    assert spec and spec.loader
    v075_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(v075_mod)

    db_path = tmp_path / "v075_compat.db"
    # 1) Create DB with real v0.7.5 code
    old_db = v075_mod.Database(db_path)
    now = int(time.time())
    with old_db.write() as conn:
        conn.execute(
            """
            INSERT INTO tracks (
                id, title, title_norm, artist, file_path, isrc, source_storefront,
                codec, bit_depth, sample_rate, quality_tier, created_at, updated_at
            ) VALUES ('trk_v75', '兼容曲', '兼容曲', '歌手', 'G/歌手/专辑/兼容曲.flac', 'USV7500001', 'US',
                      'flac', 24, 44100, 'HIRES', ?, ?)
            """,
            (now, now),
        )

    # 2) Open with current Database -> creates deleted_recordings & writes a record
    new_db = Database(db_path)
    assert new_db.record_deleted_recording({"isrc": "USDEL75001", "apple_song_id": "5555", "title": "已删歌", "artist": "歌手"}) is True
    assert new_db.is_recording_deleted({"isrc": "USDEL75001"}) is True

    # 3) Re-open upgraded DB with real v0.7.5 code -> must init, read, and write cleanly!
    reopened = v075_mod.Database(db_path)
    with reopened.read() as conn:
        row = conn.execute("SELECT id, title, source_storefront FROM tracks WHERE id = 'trk_v75'").fetchone()
        assert row is not None and row["title"] == "兼容曲"
    reopened.set_setting("output_format", "alac")
    assert reopened.get_setting("output_format") == "alac"


def test_batch_download_restores_deleted_songs_without_regrouping_subscriptions_per_song(tmp_path: Path, monkeypatch) -> None:
    from backend.apple import subscriptions as subs_mod

    srv = MockCatalogServer()
    try:
        _cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt
        now = int(time.time())
        songs = [
            {"apple_song_id": f"71{i:02d}", "isrc": f"USBAT10000{i:02d}", "title": f"批量歌曲{i}", "artist": "批量艺人", "album": "批量专辑"}
            for i in range(12)
        ]
        with rt.db.write() as conn:
            for aid, name in (("81", "批量艺人"), ("82", "没有跳过的艺人")):
                conn.execute("INSERT INTO subscriptions (artist_id, name, created_at, updated_at) VALUES (?, ?, ?, ?)", (aid, name, now, now))
            for s in songs:
                for aid, artist in (("81", "批量艺人"), ("82", "没有跳过的艺人")):
                    conn.execute(
                        "INSERT INTO subscription_items (ref_id, artist_id, apple_song_id, isrc, title, artist, album, album_id, state, created_at, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, 'al1', 'pending', ?, ?)",
                        (f"US:{aid}:{s['apple_song_id']}", aid, f"{aid}{s['apple_song_id']}", f"{s['isrc']}{aid}", s["title"], artist, s["album"], now, now),
                    )

        grouped: list[str] = []
        real_groups = subs_mod._subscription_recording_groups

        def _counting(rows, sub_name):
            grouped.append(sub_name)
            return real_groups(rows, sub_name)

        def _skipped() -> set[str]:
            return {
                r["title"]
                for r in rt.db.connect().execute("SELECT title FROM subscription_items WHERE manual_override = 'skip'").fetchall()
            }

        for s in (songs[3], songs[7], songs[9]):
            rt.db.record_deleted_recording(s)
            assert subs_mod.mark_subscription_recording_skipped(rt.db, s) == ["81"]
        assert _skipped() == {"批量歌曲3", "批量歌曲7", "批量歌曲9"}

        monkeypatch.setattr(subs_mod, "_subscription_recording_groups", _counting)
        # Songs 0-7 are asked for: both deleted ones among them come back, song 9 stays deleted.
        assert rt.queue.enqueue_batch([dict(s) for s in songs[:8]], user_id="u", priority=100)["queued"] == 8
        assert _skipped() == {"批量歌曲9"}
        assert [rt.db.is_recording_deleted(songs[i]) for i in (3, 7, 9)] == [False, False, True]
        assert grouped == ["批量艺人"]  # once for the whole batch, and never for an artist without skipped songs

        grouped.clear()
        rt.queue.clear_deleted_recordings([dict(songs[9])])
        assert _skipped() == set()
        grouped.clear()
        rt.queue.clear_deleted_recordings([dict(s) for s in songs])
        assert grouped == []  # nothing is skipped any more, so nothing has to be compared
    finally:
        srv.close()


def test_partly_failed_batch_and_compilation_deletes_still_block_redownload(tmp_path: Path, monkeypatch) -> None:
    from backend.pipeline import audit as audit_mod

    srv = MockCatalogServer()
    try:
        cfg, app = _make_runtime(tmp_path, srv.base)
        rt = app.state.rt
        for title in ("合集歌曲甲", "合集歌曲乙"):
            f = cfg.music_dir / "Q" / "群星" / "合集" / f"测试艺人 - {title}.flac"
            _make_flac(f, bit_depth=16, sample_rate=44100, duration=0.3)
            write_tags_and_cover(f, meta={"title": title, "artists": ["测试艺人"], "album": "合集", "album_artist": "群星"})
        rt.scanner.scan()

        def _library() -> dict[str, str]:
            return {r["title"]: r["id"] for r in rt.db.connect().execute("SELECT id, title FROM tracks").fetchall()}

        before = _library()
        assert len(before) == 2
        real_move = audit_mod.move_file_to_trash
        calls: list[str] = []

        def _fail_second(path, *args, **kwargs):
            calls.append(path.name)
            if len(calls) == 2:
                raise OSError("disk full")
            return real_move(path, *args, **kwargs)

        monkeypatch.setattr(audit_mod, "move_file_to_trash", _fail_second)
        with TestClient(app) as cli:
            assert cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
            assert cli.post("/api/audit/trash", json={"track_ids": list(before.values())}).status_code == 500
        assert len(calls) == 2
        (kept,) = _library()
        (gone,) = set(before) - {kept}

        # The song was only filed under a compilation, yet its own album must not bring it back ...
        own_album = {"title": gone, "artist": "测试艺人", "album_artist": "测试艺人", "album": "原专辑"}
        assert rt.db.is_recording_deleted(own_album)
        # ... while another singer's song of the same name on some compilation is a different recording.
        assert not rt.db.is_recording_deleted({"title": gone, "artist": "别的歌手", "album_artist": "群星", "album": "别的合集"})
        assert not rt.db.is_recording_deleted({"title": kept, "artist": "测试艺人", "album_artist": "群星", "album": "合集"})
        assert rt.db.clear_deleted_recording(own_album) == 1
    finally:
        srv.close()
