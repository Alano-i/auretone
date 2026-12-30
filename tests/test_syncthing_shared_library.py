"""多实例通过 Syncthing 双向共享 `/music` 曲库目录的端到端集成测试：
1. 隐藏目录（`.stversions`、`.stfolder`、`.auretone`）与同步临时文件绝不被误扫入库。
2. `*.sync-conflict-*` 冲突副本按完整解码完好性、无损规格、内嵌元数据完整度自动择优裁决。
3. 后台自动增量扫盘通过目录指纹感知外部文件到达，自动索引展示到 WebUI 并对齐歌手订阅状态。
4. 下载前磁盘查重可在不调用 Hiro、不消耗日配额的情况下发现对端刚同步到磁盘的同曲文件（覆盖标准与自定义目录结构）。
5. 跨端单曲可逆删除墓碑既能阻止对端自动重下，又支持任意一端主动重下/取消跳过或拷入新文件自愈恢复。
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from backend.app import create_app
from backend.config import AuretoneConfig
from backend.pipeline.audio import write_tags_and_cover
from backend.pipeline.tombstones import tombstones_dir_for
from tests.test_region_upgrade import (
    MockCatalogServer,
    _make_alac,
    _make_flac,
)


def _build_peer_app(root_dir: Path, shared_music_dir: Path, peer_name: str, amp_base: str):
    peer_root = root_dir / peer_name
    cfg = AuretoneConfig(
        data_dir=peer_root / "data",
        music_dir=shared_music_dir,
        trash_dir=peer_root / "trash",
        admin_user="admin",
        admin_password="admin-password",
        hiro_bin=str(Path(__file__).resolve().parent / "fake_hiro.py"),
        amp_api_base=amp_base,
        amp_web_base=amp_base,
        amp_token_override="test-token",
        auto_scan_interval_secs=30.0,
        start_worker=False,
    )
    app = create_app(cfg)
    return cfg, app


def _write_tagged_flac(
    path: Path,
    *,
    title: str,
    artist: str = "周杰伦",
    album: str = "我很忙",
    track_no: int = 1,
    isrc: str = "TWK970701501",
    apple_song_id: str = "300001",
    storefront: str = "TW",
    bit_depth: int = 16,
    sample_rate: int = 44100,
    lyrics: str = "",
) -> None:
    _make_flac(path, bit_depth=bit_depth, sample_rate=sample_rate, duration=0.35)
    write_tags_and_cover(
        path,
        meta={
            "title": title,
            "artists": [artist],
            "album": album,
            "album_artist": artist,
            "track_no": track_no,
            "disc_no": 1,
            "release_date": "2007-11-02",
            "genre": "国语流行",
            "isrc": isrc,
            "apple_song_id": apple_song_id,
            "source_storefront": storefront,
        },
        lyrics_lrc=lyrics,
    )


def test_scanner_skips_syncthing_hidden_dirs_and_temp_files(tmp_path: Path) -> None:
    srv = MockCatalogServer()
    try:
        music_dir = tmp_path / "shared_music"
        _cfg, app = _build_peer_app(tmp_path, music_dir, "peer_a", srv.base)
        rt = app.state.rt

        # 真实曲库曲目
        real_track = music_dir / "周杰伦" / "2007 - 我很忙" / "01 - 青花瓷.flac"
        _write_tagged_flac(real_track, title="青花瓷")

        # Syncthing 隐藏目录与传输中的临时文件，严禁被扫盘入库
        st_ver = music_dir / ".stversions" / "周杰伦" / "2007 - 我很忙" / "01 - 青花瓷~20261230-120000.flac"
        _write_tagged_flac(st_ver, title="青花瓷旧版")
        st_folder_marker = music_dir / ".stfolder" / "marker.flac"
        _write_tagged_flac(st_folder_marker, title="隐藏标记")
        (music_dir / "周杰伦" / "2007 - 我很忙" / ".syncthing.02 - 彩虹.flac.tmp").write_bytes(b"partial")
        (music_dir / "周杰伦" / "2007 - 我很忙" / "~syncthing~02 - 彩虹.flac.tmp").write_bytes(b"partial")
        (music_dir / "周杰伦" / "2007 - 我很忙" / "03 - 阳光宅男.flac.part").write_bytes(b"partial")

        summary = rt.scanner.scan()
        assert summary["scanned"] == 1
        assert summary["added_or_updated"] == 1

        with rt.db.read() as conn:
            titles = [r["title"] for r in conn.execute("SELECT title FROM tracks").fetchall()]
        assert titles == ["青花瓷"]
    finally:
        srv.close()


def test_scanner_resolves_syncthing_conflict_copies_by_quality_metadata_and_integrity(tmp_path: Path) -> None:
    srv = MockCatalogServer()
    try:
        music_dir = tmp_path / "shared_music"
        cfg, app = _build_peer_app(tmp_path, music_dir, "peer_a", srv.base)
        rt = app.state.rt
        album_dir = music_dir / "周杰伦" / "2007 - 我很忙"

        # 场景 A：冲突副本音质与元数据更优（24-bit/96kHz + 内嵌歌词 > 原主文件 16-bit/44.1kHz 无内嵌歌词但带旧外置 .lrc）
        # -> 晋升替换原主文件，并自动清理会遮盖新内嵌歌词的旧残留 .lrc（旧音频与旧 .lrc 均已备份到回收站）
        canon_a = album_dir / "01 - 青花瓷.flac"
        stale_lrc_a = album_dir / "01 - 青花瓷.lrc"
        conflict_a = album_dir / "01 - 青花瓷.sync-conflict-20261230-140500-DEVBBBB.flac"
        _write_tagged_flac(canon_a, title="青花瓷", track_no=1, isrc="TWK970701501", bit_depth=16, sample_rate=44100, lyrics="")
        stale_lrc_a.write_text("[00:01.00]旧残缺外置歌词\n", encoding="utf-8")
        _write_tagged_flac(
            conflict_a,
            title="青花瓷",
            track_no=1,
            isrc="TWK970701501",
            bit_depth=24,
            sample_rate=96000,
            lyrics="[00:01.00]素胚勾勒出青花笔锋浓转淡\n",
        )

        # 场景 B：音质与元数据完全打平 -> 原主文件确定性胜出（防止多端来回覆盖乒乓同步），冲突副本移入回收站
        canon_b = album_dir / "02 - 彩虹.flac"
        conflict_b = album_dir / "02 - 彩虹.sync-conflict-20261230-140501-DEVBBBB.flac"
        _write_tagged_flac(canon_b, title="彩虹", track_no=2, isrc="TWK970701502", bit_depth=16, sample_rate=44100)
        canon_b_ino = canon_b.stat().st_ino
        _write_tagged_flac(conflict_b, title="彩虹", track_no=2, isrc="TWK970701502", bit_depth=16, sample_rate=44100)

        # 场景 C：冲突副本损坏/截断 -> 损坏副本移入回收站，原主文件完好保留
        canon_c = album_dir / "03 - 蒲公英的约定.flac"
        conflict_c = album_dir / "03 - 蒲公英的约定.sync-conflict-20261230-140502-DEVBBBB.flac"
        _write_tagged_flac(canon_c, title="蒲公英的约定", track_no=3, isrc="TWK970701503", bit_depth=16, sample_rate=44100)
        conflict_c.write_bytes(b"fLaC-truncated-corrupt-bytes")

        summary = rt.scanner.scan()
        assert summary["conflicts_resolved"] == 3
        assert summary["scanned"] == 3
        assert not conflict_a.exists()
        assert not conflict_b.exists()
        assert not conflict_c.exists()

        # 验证场景 A 已将 24/96 + 内嵌歌词版本晋升为原主文件名并入库
        with rt.db.read() as conn:
            rows = {
                r["title"]: dict(r)
                for r in conn.execute(
                    "SELECT title, bit_depth, sample_rate, quality_tier, has_embedded_lyrics FROM tracks"
                ).fetchall()
            }
        assert set(rows.keys()) == {"青花瓷", "彩虹", "蒲公英的约定"}
        assert rows["青花瓷"]["bit_depth"] == 24
        assert rows["青花瓷"]["sample_rate"] == 96000
        assert rows["青花瓷"]["quality_tier"] == "HIRES"
        assert rows["青花瓷"]["has_embedded_lyrics"] == 1
        assert not stale_lrc_a.exists()

        # 验证场景 B 原主文件 inode 未变，且回收站共收入 4 个文件（3 个被淘汰/备份音频 + 1 个场景 A 备份的旧 .lrc）
        assert canon_b.stat().st_ino == canon_b_ino
        assert cfg.trash_dir is not None
        trashed_files = list(cfg.trash_dir.iterdir())
        assert len(trashed_files) == 4
    finally:
        srv.close()


def test_two_peers_auto_scan_exhibits_synced_songs_and_pre_download_disk_dedup(
    tmp_path: Path, monkeypatch
) -> None:
    srv = MockCatalogServer()
    try:
        shared_music = tmp_path / "syncthing_music"
        _cfg_a, app_a = _build_peer_app(tmp_path, shared_music, "peer_a", srv.base)
        _cfg_b, app_b = _build_peer_app(tmp_path, shared_music, "peer_b", srv.base)
        rt_a = app_a.state.rt
        rt_b = app_b.state.rt

        # 在 Peer B 上初始化一个可用的 Apple 账号，以供订阅与下载队列运行
        acc_dir_b = _cfg_b.accounts_dir / "tw_main"
        acc_dir_b.mkdir(parents=True, exist_ok=True)
        (acc_dir_b / "session.json").write_text('{"storefront":"TW"}', encoding="utf-8")
        rt_b.pool.add_account(label="TW", storefront="TW", state_dir=str(acc_dir_b))

        srv.register_song(
            "TW",
            song_id="77001",
            isrc="TWK970701501",
            title="青花瓷",
            artist="周杰伦",
            album="我很忙",
            audio_traits=["lossless"],
            hls_groups=["audio-alac-stereo-44100-16"],
            duration_ms=350,
        )
        srv.register_song(
            "TW",
            song_id="77002",
            isrc="TWK970701502",
            title="彩虹",
            artist="周杰伦",
            album="我很忙",
            audio_traits=["lossless"],
            hls_groups=["audio-alac-stereo-44100-16"],
            duration_ms=350,
        )
        srv.register_song(
            "TW",
            song_id="77003",
            isrc="TWK970701503",
            title="阳光宅男",
            artist="周杰伦",
            album="我很忙",
            audio_traits=["lossless"],
            hls_groups=["audio-alac-stereo-44100-16"],
            duration_ms=350,
        )

        # 在 Peer B 上预置一条处于 `pending` 状态的歌手订阅曲目
        now = int(time.time())
        with rt_b.db.write() as conn:
            conn.execute(
                "INSERT INTO subscriptions (artist_id, name, preferred_storefront, enabled, created_at, updated_at) "
                "VALUES ('300117743', '周杰伦', 'TW', 1, ?, ?)",
                (now, now),
            )
            conn.execute(
                """
                INSERT INTO subscription_items (
                    artist_id, ref_id, apple_song_id, isrc, title, artist, album, album_id,
                    release_date, is_single, is_compilation, state, created_at, updated_at
                ) VALUES ('300117743', 'TW:77001', '77001', 'TWK970701501', '青花瓷', '周杰伦', '我很忙', 'alb1',
                          '2007-11-02', 0, 0, 'pending', ?, ?)
                """,
                (now, now),
            )

        # Peer B 首次自动扫盘建立基线指纹，空闲复查直接快速跳过
        init_res = rt_b.queue.run_auto_scan_once()
        assert init_res["scanned"] == 0
        assert rt_b.queue.run_auto_scan_once() == {"skipped": True, "reason": "unchanged"}

        # 1) Peer A 下载写入 `01 - 青花瓷.flac` 到共享 `/music`（模拟 Syncthing 同步到达 Peer B）
        track_1 = shared_music / "周杰伦" / "2007 - 我很忙" / "01 - 青花瓷.flac"
        _write_tagged_flac(track_1, title="青花瓷", track_no=1, isrc="TWK970701501", apple_song_id="77001")
        rt_a.scanner.scan()

        # Peer B 后台自动增量扫盘 -> 检测到目录变化，自动入库展示在 WebUI，并将订阅曲目更新为 `imported`
        auto_res = rt_b.queue.run_auto_scan_once()
        assert auto_res["added_or_updated"] == 1

        with TestClient(app_b) as cli_b:
            assert cli_b.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
            tracks_b = cli_b.get("/api/library/tracks").json()["items"]
            assert [t["title"] for t in tracks_b] == ["青花瓷"]

        with rt_b.db.read() as conn:
            sub_state = conn.execute(
                "SELECT state FROM subscription_items WHERE artist_id = '300117743' AND ref_id = 'TW:77001'"
            ).fetchone()["state"]
        assert sub_state == "imported"

        # 2) 下载前磁盘查重：在 Peer B 下一次定时扫盘触发前，Peer A 已同步来两首新歌（分别位于自定义目录与标准目录）
        track_2 = shared_music / "周杰伦" / "2007 - 我很忙" / "02 - 彩虹.flac"
        _write_tagged_flac(track_2, title="彩虹", track_no=2, isrc="TWK970701502", apple_song_id="77002")
        track_3 = shared_music / "Z" / "周杰伦" / "我很忙" / "周杰伦 - 阳光宅男.flac"
        _write_tagged_flac(track_3, title="阳光宅男", track_no=3, isrc="TWK970701503", apple_song_id="77003")

        # 禁用 Hiro 调用：一旦走到 Hiro 下载即断言失败，确保 0 配额消耗
        monkeypatch.delenv("FAKE_HIRO_AUDIO_FILE", raising=False)
        hiro_called = False

        def _forbid_hiro(*_a: Any, **_kw: Any):
            nonlocal hiro_called
            hiro_called = True
            raise AssertionError("对端已同步该曲到磁盘时，不应再调用 Hiro 消耗配额！")

        monkeypatch.setattr(rt_b.hiro, "download_track", _forbid_hiro)

        enq = rt_b.queue.enqueue_batch(
            [
                {
                    "apple_song_id": "77003",
                    "isrc": "TWK970701503",
                    "title": "阳光宅男",
                    "artist": "周杰伦",
                    "album": "我很忙",
                    "album_artist": "周杰伦",
                    "track_no": 3,
                    "release_date": "2007-11-02",
                    "storefront": "TW",
                    "duration_ms": 350,
                    "view_url": f"{srv.base}/tw/song/77003",
                },
                {
                    "apple_song_id": "77002",
                    "isrc": "TWK970701502",
                    "title": "彩虹",
                    "artist": "周杰伦",
                    "album": "我很忙",
                    "album_artist": "周杰伦",
                    "track_no": 2,
                    "release_date": "2007-11-02",
                    "storefront": "TW",
                    "duration_ms": 350,
                    "view_url": f"{srv.base}/tw/song/77002",
                },
            ]
        )
        assert enq["queued"] == 2
        for jid in enq["job_ids"]:
            outcome = rt_b.queue.process_job(jid)
            assert hiro_called is False
            assert outcome["ok"] is True
            assert outcome["action"] == "skipped_duplicate"
    finally:
        srv.close()


def test_cross_peer_reversible_deletion_tombstones_and_mtime_self_heal(
    tmp_path: Path, monkeypatch
) -> None:
    srv = MockCatalogServer()
    try:
        shared_music = tmp_path / "syncthing_music"
        _cfg_a, app_a = _build_peer_app(tmp_path, shared_music, "peer_a", srv.base)
        _cfg_b, app_b = _build_peer_app(tmp_path, shared_music, "peer_b", srv.base)
        rt_a = app_a.state.rt
        rt_b = app_b.state.rt

        song_path = shared_music / "周杰伦" / "2007 - 我很忙" / "01 - 青花瓷.flac"
        _write_tagged_flac(song_path, title="青花瓷", track_no=1, isrc="TWK970701501", apple_song_id="88001")

        # 两端各自入库该曲，并在各自的歌手订阅中含有该曲目
        rt_a.scanner.scan()
        rt_b.scanner.scan()
        now = int(time.time())
        for rt in (rt_a, rt_b):
            with rt.db.write() as conn:
                conn.execute(
                    "INSERT INTO subscriptions (artist_id, name, preferred_storefront, enabled, created_at, updated_at) "
                    "VALUES ('300117743', '周杰伦', 'TW', 1, ?, ?)",
                    (now, now),
                )
                conn.execute(
                    """
                    INSERT INTO subscription_items (
                        artist_id, ref_id, apple_song_id, isrc, title, artist, album, album_id,
                        release_date, is_single, is_compilation, state, created_at, updated_at
                    ) VALUES ('300117743', 'TW:88001', '88001', 'TWK970701501', '青花瓷', '周杰伦', '我很忙', 'alb1',
                              '2007-11-02', 0, 0, 'imported', ?, ?)
                    """,
                    (now, now),
                )

        with rt_a.db.read() as conn:
            tid_a = conn.execute("SELECT id FROM tracks WHERE title = '青花瓷'").fetchone()["id"]

        # 步骤 1：Peer A 在 WebUI 中删除该单曲 -> 音频移入本端回收站，共享目录写入删除墓碑，且内部状态不暴露到 /api/settings
        with TestClient(app_a) as cli_a:
            assert cli_a.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
            del_res = cli_a.delete(f"/api/library/tracks/{tid_a}")
            assert del_res.status_code == 200
            exposed_settings = cli_a.get("/api/settings").json()["settings"]
            assert "_synced_tombstones" not in exposed_settings
            assert "synced_tombstones" not in exposed_settings

        assert not song_path.exists()
        tdir = tombstones_dir_for(shared_music)
        tomb_files = [p for p in tdir.glob("*.json")]
        assert len(tomb_files) == 1

        # 步骤 2：Peer B 自动扫盘 -> 从 WebUI 移除已删曲目、写入本地删除抑制并将歌手订阅项标记为跳过
        scan_b = rt_b.queue.run_auto_scan_once(force=True)
        assert scan_b["removed"] == 1
        assert scan_b["tombstones_applied"] == 1
        assert rt_b.db.is_recording_deleted({"isrc": "TWK970701501"}) is True

        with rt_b.db.read() as conn:
            item_b = conn.execute(
                "SELECT state, manual_override FROM subscription_items WHERE ref_id = 'TW:88001'"
            ).fetchone()
        assert item_b["state"] == "skipped"
        assert item_b["manual_override"] == "skip"

        # Peer B 的自动补齐/后台自动下载源必须被拦截，不得把 Peer A 刚删掉的歌又自动下回来
        auto_enq = rt_b.queue.enqueue_batch(
            [
                {
                    "apple_song_id": "88001",
                    "isrc": "TWK970701501",
                    "title": "青花瓷",
                    "artist": "周杰伦",
                    "album": "我很忙",
                    "source": "album_autocomplete",
                }
            ]
        )
        assert auto_enq["queued"] == 0
        assert auto_enq["skipped"] == 1

        # 步骤 3：用户发现删错了，在任意一端（如 Peer B）显式点击重新下载（或在订阅页取消跳过）
        manual_enq = rt_b.queue.enqueue_batch(
            [
                {
                    "apple_song_id": "88001",
                    "isrc": "TWK970701501",
                    "title": "青花瓷",
                    "artist": "周杰伦",
                    "album": "我很忙",
                    "view_url": f"{srv.base}/tw/song/88001",
                }
            ]
        )
        assert manual_enq["queued"] == 1
        # 共享目录中的删除墓碑立即被移除！
        assert list(tdir.glob("*.json")) == []
        assert rt_b.db.is_recording_deleted({"isrc": "TWK970701501"}) is False

        # Syncthing 将墓碑文件的删除同步回 Peer A 后，Peer A 增量扫盘也自动解除删除抑制！
        scan_a_lift = rt_a.queue.run_auto_scan_once(force=True)
        assert scan_a_lift["tombstones_cleared"] == 1
        assert rt_a.db.is_recording_deleted({"isrc": "TWK970701501"}) is False
        with rt_a.db.read() as conn:
            item_a = conn.execute(
                "SELECT state, manual_override FROM subscription_items WHERE ref_id = 'TW:88001'"
            ).fetchone()
        assert item_a["manual_override"] == ""
        assert item_a["state"] == "pending"

        # 若因网络同步延迟导致早于手动重下任务的旧墓碑迟到写入磁盘，活跃的排队重下任务会自动保护并清理旧墓碑
        rt_a.db.record_deleted_recording({"isrc": "TWK970701501", "title": "青花瓷", "artist": "周杰伦", "deleted_at": now - 50})
        assert len(list(tdir.glob("*.json"))) == 1
        rt_b.queue.run_auto_scan_once(force=True)
        assert list(tdir.glob("*.json")) == []
        assert rt_b.db.is_recording_deleted({"isrc": "TWK970701501"}) is False
        rt_b.queue.cancel_job(manual_enq["job_ids"][0])

        # 步骤 4：验证新一轮删除后，在歌手订阅页「取消跳过（恢复默认）」同样能清除共享墓碑，且未扫盘窗口内手动重下不留残留墓碑
        rt_a.db.record_deleted_recording({"isrc": "TWK970701501", "title": "青花瓷", "artist": "周杰伦", "deleted_at": now + 5})
        assert len(list(tdir.glob("*.json"))) == 1
        rt_b.queue.run_auto_scan_once(force=True)
        assert rt_b.db.is_recording_deleted({"isrc": "TWK970701501"}) is True
        rt_b.subs.set_item_overrides("300117743", [{"ref_id": "TW:88001", "override": "default"}])
        assert list(tdir.glob("*.json")) == []
        assert rt_b.db.is_recording_deleted({"isrc": "TWK970701501"}) is False
        rt_a.queue.run_auto_scan_once(force=True)
        assert rt_a.db.is_recording_deleted({"isrc": "TWK970701501"}) is False

        # 未扫盘窗口：Peer A 刚写入墓碑，Peer B 尚未扫盘时用户直接在 Peer B 手动重下 -> 磁盘墓碑同样立即清除
        rt_a.db.record_deleted_recording({"isrc": "TWK970701501", "title": "青花瓷", "artist": "周杰伦", "deleted_at": now - 20})
        assert len(list(tdir.glob("*.json"))) == 1
        assert rt_b.db.is_recording_deleted({"isrc": "TWK970701501"}) is False
        rt_b.queue.clear_deleted_recordings([{"isrc": "TWK970701501", "title": "青花瓷", "artist": "周杰伦"}])
        assert list(tdir.glob("*.json")) == []

        # 步骤 5：时间戳自愈：若用户直接把更新的音频文件手动拷回 `/music`，扫盘自动清理过期墓碑并恢复入库
        rt_a.db.record_deleted_recording({"isrc": "TWK970701501", "title": "青花瓷", "artist": "周杰伦", "deleted_at": now - 100})
        assert len(list(tdir.glob("*.json"))) == 1
        _write_tagged_flac(song_path, title="青花瓷", track_no=1, isrc="TWK970701501", apple_song_id="88001")
        future_ts = now + 20
        os.utime(song_path, (future_ts, future_ts))

        heal_res = rt_b.scanner.scan()
        assert heal_res["added_or_updated"] == 1
        assert heal_res["tombstones_cleared"] >= 1
        assert list(tdir.glob("*.json")) == []
        assert rt_b.db.is_recording_deleted({"isrc": "TWK970701501"}) is False
    finally:
        srv.close()
