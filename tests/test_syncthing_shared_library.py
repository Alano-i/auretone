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
    duration: float = 0.35,
    lyrics: str = "",
) -> None:
    _make_flac(path, bit_depth=bit_depth, sample_rate=sample_rate, duration=duration)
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


def test_auto_scan_guards_favorites_history_playlists_and_tombstones_when_music_dir_temporarily_empty(
    tmp_path: Path,
) -> None:
    """复现并验证审核问题 1：当 `/music` 临时变为空目录（如硬盘脱挂）时，自动扫描绝不清空收藏、播放记录、歌单与删除记录。"""
    srv = MockCatalogServer()
    try:
        music_dir = tmp_path / "mounted_music"
        _cfg, app = _build_peer_app(tmp_path, music_dir, "peer_a", srv.base)
        rt = app.state.rt
        album_dir = music_dir / "周杰伦" / "2007 - 我很忙"

        _write_tagged_flac(album_dir / "01 - 牛仔很忙.flac", title="牛仔很忙", track_no=1, isrc="TWK970701500", apple_song_id="91001")
        _write_tagged_flac(album_dir / "02 - 彩虹.flac", title="彩虹", track_no=2, isrc="TWK970701502", apple_song_id="91002")
        _write_tagged_flac(album_dir / "03 - 青花瓷.flac", title="青花瓷", track_no=3, isrc="TWK970701501", apple_song_id="91003")

        rt.scanner.scan()
        now = int(time.time())
        with rt.db.read() as conn:
            admin_id = conn.execute("SELECT id FROM users WHERE username = 'admin'").fetchone()["id"]
            tids = [r["id"] for r in conn.execute("SELECT id FROM tracks ORDER BY track_no ASC").fetchall()]
        assert len(tids) == 3

        # 收藏其中 2 首、写入 1 条播放记录、建歌单加入 1 首，并建立订阅与 1 条已删除抑制记录
        with rt.db.write() as conn:
            conn.execute("INSERT INTO user_favorites (user_id, track_id, created_at) VALUES (?, ?, ?)", (admin_id, tids[0], now))
            conn.execute("INSERT INTO user_favorites (user_id, track_id, created_at) VALUES (?, ?, ?)", (admin_id, tids[1], now))
            conn.execute("INSERT INTO user_play_history (user_id, track_id, played_at) VALUES (?, ?, ?)", (admin_id, tids[0], now))
            conn.execute(
                "INSERT INTO user_playlists (id, user_id, name, created_at, updated_at) VALUES ('pl1', ?, '最爱', ?, ?)",
                (admin_id, now, now),
            )
            conn.execute(
                "INSERT INTO user_playlist_items (playlist_id, position, track_id, added_at) VALUES ('pl1', 1, ?, ?)",
                (tids[2], now),
            )
            conn.execute(
                "INSERT INTO subscriptions (artist_id, name, preferred_storefront, enabled, created_at, updated_at) "
                "VALUES ('300117743', '周杰伦', 'TW', 1, ?, ?)",
                (now, now),
            )
            conn.execute(
                """
                INSERT INTO subscription_items (
                    artist_id, ref_id, apple_song_id, isrc, title, artist, album, album_id,
                    release_date, is_single, is_compilation, state, manual_override, created_at, updated_at
                ) VALUES
                    ('300117743', 'TW:91001', '91001', 'TWK970701500', '牛仔很忙', '周杰伦', '我很忙', 'alb1', '2007-11-02', 0, 0, 'imported', '', ?, ?),
                    ('300117743', 'TW:91099', '91099', 'TWK970701599', '已删曲', '周杰伦', '我很忙', 'alb1', '2007-11-02', 0, 0, 'skipped', 'skip', ?, ?)
                """,
                (now, now, now, now),
            )
        rt.db.record_deleted_recording({"isrc": "TWK970701599", "apple_song_id": "91099", "title": "已删曲", "artist": "周杰伦"})

        # 模拟硬盘未挂载：将 `/music` 移走并替换为空目录（挂载点本身仍在）
        detached_backup = tmp_path / "detached_real_disk"
        music_dir.rename(detached_backup)
        music_dir.mkdir(parents=True)

        auto_empty = rt.queue.run_auto_scan_once()
        assert auto_empty["removed"] == 0
        assert auto_empty["guarded_missing"] == 3
        assert auto_empty["tombstones_cleared"] == 0

        # 空目录期间：收藏、播放记录、歌单、删除抑制与订阅状态必须 100% 保持不变
        with rt.db.read() as conn:
            assert conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0] == 3
            assert conn.execute("SELECT COUNT(*) FROM user_favorites").fetchone()[0] == 2
            assert conn.execute("SELECT COUNT(*) FROM user_play_history").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM user_playlist_items").fetchone()[0] == 1
            sub_states = dict(
                conn.execute("SELECT ref_id, state FROM subscription_items WHERE artist_id = '300117743'").fetchall()
            )
        assert sub_states == {"TW:91001": "imported", "TW:91099": "skipped"}
        assert rt.db.is_recording_deleted({"isrc": "TWK970701599"}) is True

        # 硬盘重新挂载回来 -> 自动扫描恢复正常且用户数据毫发无损
        music_dir.rmdir()
        detached_backup.rename(music_dir)
        auto_restored = rt.queue.run_auto_scan_once()
        assert auto_restored["guarded_missing"] == 0
        assert auto_restored["scanned"] == 3
        with rt.db.read() as conn:
            assert conn.execute("SELECT COUNT(*) FROM user_favorites").fetchone()[0] == 2
            assert conn.execute("SELECT COUNT(*) FROM user_play_history").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM user_playlist_items").fetchone()[0] == 1
        assert rt.db.is_recording_deleted({"isrc": "TWK970701599"}) is True

        # 若用户确实清空目录并在网页主动点击「手动扫描」，则尊重用户确认执行清理
        music_dir.rename(detached_backup)
        music_dir.mkdir(parents=True)
        with TestClient(app) as cli:
            assert cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
            manual_scan = cli.post("/api/library/scan").json()["scan"]
        assert manual_scan["removed"] == 3
    finally:
        srv.close()


def test_same_title_different_recordings_never_falsely_heal_deleted_short_version_and_corrupt_tombstone_skipped(
    tmp_path: Path,
) -> None:
    """复现并验证审核问题 2 与损坏 deleted_at 容错：更新同名完整版绝不会误清短版删除记录，损坏墓碑跳过不报错。"""
    srv = MockCatalogServer()
    try:
        music_dir = tmp_path / "shared_music"
        _cfg, app = _build_peer_app(tmp_path, music_dir, "peer_a", srv.base)
        rt = app.state.rt
        album_dir = music_dir / "测试歌手" / "测试专辑"

        # 同名完整版（16s）与短版（2s），分别测试「有不同 ISRC」与「均无 ISRC 仅靠歌名+时长区分」两组曲目
        full_isrc_path = album_dir / "01 - 同名主打.flac"
        short_isrc_path = album_dir / "02 - 同名主打 (2).flac"
        _write_tagged_flac(
            full_isrc_path, title="同名主打", artist="测试歌手", album="测试专辑",
            track_no=1, isrc="TESTISRCFULL", apple_song_id="92001", duration=16.0,
        )
        _write_tagged_flac(
            short_isrc_path, title="同名主打", artist="测试歌手", album="测试专辑",
            track_no=2, isrc="TESTISRCSHRT", apple_song_id="92002", duration=2.0,
        )

        full_noisrc_path = album_dir / "03 - 无码同名.flac"
        short_noisrc_path = album_dir / "04 - 无码同名 (2).flac"
        _write_tagged_flac(
            full_noisrc_path, title="无码同名", artist="测试歌手", album="测试专辑",
            track_no=3, isrc="", apple_song_id="", duration=16.0,
        )
        _write_tagged_flac(
            short_noisrc_path, title="无码同名", artist="测试歌手", album="测试专辑",
            track_no=4, isrc="", apple_song_id="", duration=2.0,
        )

        rt.scanner.scan()
        now = int(time.time())
        with rt.db.write() as conn:
            conn.execute(
                "INSERT INTO subscriptions (artist_id, name, preferred_storefront, enabled, created_at, updated_at) "
                "VALUES ('555', '测试歌手', 'TW', 1, ?, ?)",
                (now, now),
            )
            conn.execute(
                """
                INSERT INTO subscription_items (
                    artist_id, ref_id, apple_song_id, isrc, title, artist, album, album_id,
                    duration_ms, state, created_at, updated_at
                ) VALUES
                    ('555', 'TW:92001', '92001', 'TESTISRCFULL', '同名主打', '测试歌手', '测试专辑', 'alb1', 16000, 'imported', ?, ?),
                    ('555', 'TW:92002', '92002', 'TESTISRCSHRT', '同名主打', '测试歌手', '测试专辑', 'alb1', 2000, 'imported', ?, ?)
                """,
                (now, now, now, now),
            )

        with rt.db.read() as conn:
            id_by_path = {Path(r["file_path"]).name: r["id"] for r in conn.execute("SELECT id, file_path FROM tracks").fetchall()}

        # 删除两首短版
        with TestClient(app) as cli:
            assert cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
            assert cli.delete(f"/api/library/tracks/{id_by_path['02 - 同名主打 (2).flac']}").status_code == 200
            assert cli.delete(f"/api/library/tracks/{id_by_path['04 - 无码同名 (2).flac']}").status_code == 200

        assert rt.db.is_recording_deleted({"isrc": "TESTISRCSHRT"}) is True
        assert rt.db.is_recording_deleted({"title": "无码同名", "artist": "测试歌手"}) is True

        # 之后两首完整版文件都被更新（模拟音质升级或修改标签导致 mtime 大幅变新），并塞入一条损坏 deleted_at 的墓碑文件
        future_ts = now + 120
        _write_tagged_flac(
            full_isrc_path, title="同名主打", artist="测试歌手", album="测试专辑",
            track_no=1, isrc="TESTISRCFULL", apple_song_id="92001", bit_depth=24, sample_rate=96000, duration=16.0,
        )
        _write_tagged_flac(
            full_noisrc_path, title="无码同名", artist="测试歌手", album="测试专辑",
            track_no=3, isrc="", apple_song_id="", bit_depth=24, sample_rate=96000, duration=16.0,
        )
        os.utime(full_isrc_path, (future_ts, future_ts))
        os.utime(full_noisrc_path, (future_ts, future_ts))

        bad_tomb = tombstones_dir_for(music_dir) / "corrupt_date.json"
        bad_tomb.write_text(
            '{"v": 1, "id": "corrupt_date", "isrc": "BAD001", "title": "坏记录", "deleted_at": "2026-12-30"}\n',
            encoding="utf-8",
        )

        scan_res = rt.queue.run_auto_scan_once(force=True)
        assert scan_res["tombstones_cleared"] == 0

        # 短版的删除记录与订阅 skipped 状态必须完好保留，绝不被同名完整版误自愈清除！
        assert rt.db.is_recording_deleted({"isrc": "TESTISRCSHRT"}) is True
        assert rt.db.is_recording_deleted({"title": "无码同名", "artist": "测试歌手"}) is True
        with rt.db.read() as conn:
            short_sub = conn.execute(
                "SELECT state, manual_override FROM subscription_items WHERE ref_id = 'TW:92002'"
            ).fetchone()
        assert short_sub["state"] == "skipped"
        assert short_sub["manual_override"] == "skip"
    finally:
        srv.close()


def test_sync_conflict_with_different_recordings_keeps_both_with_identical_filenames_across_peers(
    tmp_path: Path,
) -> None:
    """复现并验证审核问题 3：当 `.sync-conflict-` 副本与原文件名是不同录音时，两首都保留且两端独立重命名结果完全一致。"""
    srv = MockCatalogServer()
    try:
        # 模拟两个独立目录（在 Syncthing 把冲突副本同步到两边后，甚至故意让两边谁占原名、谁占 conflict 相反）
        music_a = tmp_path / "music_peer_a"
        music_b = tmp_path / "music_peer_b"
        cfg_a, app_a = _build_peer_app(tmp_path, music_a, "peer_a", srv.base)
        cfg_b, app_b = _build_peer_app(tmp_path, music_b, "peer_b", srv.base)
        rt_a = app_a.state.rt
        rt_b = app_b.state.rt

        dir_a = music_a / "周杰伦" / "2007 - 我很忙"
        dir_b = music_b / "周杰伦" / "2007 - 我很忙"

        # Peer A 上：原文件是短版（2s, ISRC_2, track 14, 16-bit），冲突副本是完整版（16s, ISRC_1, track 9, 24-bit Hi-Res）
        _write_tagged_flac(
            dir_a / "01 - 青花瓷.flac",
            title="青花瓷", track_no=14, isrc="TWK970701599", apple_song_id="93002",
            bit_depth=16, sample_rate=44100, duration=2.0,
        )
        # 先让 Peer A 入库并收藏原短版，验证稍后短版让位退居 `(2)` 时用户收藏跟着短版走而不张冠李戴
        rt_a.scanner.scan()
        now = int(time.time())
        with rt_a.db.read() as conn:
            admin_a = conn.execute("SELECT id FROM users WHERE username = 'admin'").fetchone()["id"]
            short_old_tid = conn.execute("SELECT id FROM tracks").fetchone()["id"]
        with rt_a.db.write() as conn:
            conn.execute("INSERT INTO user_favorites (user_id, track_id, created_at) VALUES (?, ?, ?)", (admin_a, short_old_tid, now))

        _write_tagged_flac(
            dir_a / "01 - 青花瓷.sync-conflict-20261230-150000-DEVBBBB.flac",
            title="青花瓷", track_no=9, isrc="TWK970701501", apple_song_id="93001",
            bit_depth=24, sample_rate=96000, duration=16.0,
        )

        # Peer B 上：原文件是完整版，冲突副本是短版
        _write_tagged_flac(
            dir_b / "01 - 青花瓷.flac",
            title="青花瓷", track_no=9, isrc="TWK970701501", apple_song_id="93001",
            bit_depth=24, sample_rate=96000, duration=16.0,
        )
        _write_tagged_flac(
            dir_b / "01 - 青花瓷.sync-conflict-20261230-150000-DEVAAAA.flac",
            title="青花瓷", track_no=14, isrc="TWK970701599", apple_song_id="93002",
            bit_depth=16, sample_rate=44100, duration=2.0,
        )

        res_a = rt_a.scanner.scan()
        res_b = rt_b.scanner.scan()
        assert res_a["scanned"] == 2
        assert res_b["scanned"] == 2

        # 两边的回收站都必须是空的（两首歌全部保留，0 误删）！
        assert cfg_a.trash_dir is not None and list(cfg_a.trash_dir.iterdir()) == []
        assert cfg_b.trash_dir is not None and list(cfg_b.trash_dir.iterdir()) == []

        with rt_a.db.read() as conn:
            map_a = {Path(r["file_path"]).name: r["isrc"] for r in conn.execute("SELECT file_path, isrc FROM tracks").fetchall()}
            fav_isrcs_a = [
                r["isrc"]
                for r in conn.execute(
                    "SELECT t.isrc FROM user_favorites f JOIN tracks t ON t.id = f.track_id"
                ).fetchall()
            ]
        with rt_b.db.read() as conn:
            map_b = {Path(r["file_path"]).name: r["isrc"] for r in conn.execute("SELECT file_path, isrc FROM tracks").fetchall()}

        # 两端独立计算出的文件名 -> ISRC 映射完全一致！
        expected_map = {
            "01 - 青花瓷.flac": "TWK970701501",
            "01 - 青花瓷 (2).flac": "TWK970701599",
        }
        assert map_a == expected_map
        assert map_b == expected_map
        # Peer A 上原来对短版的收藏精准跟随短版迁移到了 `01 - 青花瓷 (2).flac`！
        assert fav_isrcs_a == ["TWK970701599"]
    finally:
        srv.close()


def test_peer_rename_format_migration_mid_scan_arrival_and_batch_tombstone_clear_efficiency(
    tmp_path: Path, monkeypatch
) -> None:
    """验证建议修改项：
    1) 对端改了文件名或转格式（.flac -> .m4a）后，本端自动扫描迁移原收藏与播放历史不丢失；
    2) 扫描进行途中到达已遍历目录的新文件，因指纹在扫描开始前采集，扫描结束后立即识别为有外部变更；
    3) 批量清理删除记录时整批仅扫描读取一次墓碑文件，避免 O(N×M) 重复读盘。
    """
    srv = MockCatalogServer()
    try:
        music_dir = tmp_path / "shared_music"
        _cfg, app = _build_peer_app(tmp_path, music_dir, "peer_a", srv.base)
        rt = app.state.rt

        # 1) 对端改文件名 + 转格式（.flac -> .m4a）保留收藏与播放记录
        old_flac = music_dir / "周杰伦" / "旧目录" / "青花瓷.flac"
        _write_tagged_flac(old_flac, title="青花瓷", track_no=1, isrc="TWK970701501", apple_song_id="94001")
        rt.scanner.scan()

        now = int(time.time())
        with rt.db.read() as conn:
            admin_id = conn.execute("SELECT id FROM users WHERE username = 'admin'").fetchone()["id"]
            old_tid = conn.execute("SELECT id FROM tracks").fetchone()["id"]
        with rt.db.write() as conn:
            conn.execute("INSERT INTO user_favorites (user_id, track_id, created_at) VALUES (?, ?, ?)", (admin_id, old_tid, now))
            conn.execute("INSERT INTO user_play_history (user_id, track_id, played_at) VALUES (?, ?, ?)", (admin_id, old_tid, now))

        # 模拟对端整理目录并换成了 ALAC .m4a，删掉旧 .flac
        old_flac.unlink()
        new_m4a = music_dir / "Z" / "周杰伦" / "我很忙" / "周杰伦 - 青花瓷.m4a"
        _make_alac(new_m4a, sample_rate=44100, duration=0.35)
        write_tags_and_cover(
            new_m4a,
            meta={
                "title": "青花瓷",
                "artists": ["周杰伦"],
                "album": "我很忙",
                "album_artist": "周杰伦",
                "track_no": 1,
                "disc_no": 1,
                "isrc": "TWK970701501",
                "apple_song_id": "94001",
                "source_storefront": "TW",
            },
        )
        mig_res = rt.queue.run_auto_scan_once()
        assert mig_res["migrated"] == 1
        assert mig_res["removed"] == 0
        with rt.db.read() as conn:
            new_tid = conn.execute("SELECT id FROM tracks").fetchone()["id"]
            assert new_tid != old_tid
            fav_tids = [r["track_id"] for r in conn.execute("SELECT track_id FROM user_favorites").fetchall()]
            hist_tids = [r["track_id"] for r in conn.execute("SELECT track_id FROM user_play_history").fetchall()]
        assert fav_tids == [new_tid]
        assert hist_tids == [new_tid]

        # 2) 扫描途中新文件到达已遍历完的目录 -> 扫描刚结束时 has_external_changes() 必须立刻为 True
        dir_early = music_dir / "A_先遍历目录"
        dir_late = music_dir / "Z_后遍历目录"
        dir_early.mkdir(parents=True, exist_ok=True)
        late_song = dir_late / "01 - 触发扫描曲.flac"
        _write_tagged_flac(late_song, title="触发扫描曲", track_no=1, isrc="TWK970701601", apple_song_id="94002")

        import backend.pipeline.scanner as scanner_mod

        real_probe = scanner_mod.probe_audio_file
        injected = False

        def _hook_probe(path: Path, root: Path):
            nonlocal injected
            res = real_probe(path, root)
            if not injected and path.name == "01 - 触发扫描曲.flac":
                injected = True
                # 此时 A_先遍历目录 早已在 os.walk 中走过，模拟 Syncthing 在此刻写入新歌
                _write_tagged_flac(
                    dir_early / "02 - 途中到达曲.flac",
                    title="途中到达曲",
                    track_no=2,
                    isrc="TWK970701602",
                    apple_song_id="94003",
                )
            return res

        monkeypatch.setattr(scanner_mod, "probe_audio_file", _hook_probe)
        first_scan = rt.queue.run_auto_scan_once()
        monkeypatch.setattr(scanner_mod, "probe_audio_file", real_probe)
        assert injected is True
        assert first_scan["added_or_updated"] == 1
        assert rt.scanner.has_external_changes(full_recheck_secs=600.0) is True

        second_scan = rt.queue.run_auto_scan_once()
        assert second_scan["added_or_updated"] == 1
        with rt.db.read() as conn:
            all_titles = {r["title"] for r in conn.execute("SELECT title FROM tracks").fetchall()}
        assert "途中到达曲" in all_titles

        # 3) 批量清理 150 首导入曲目 × 15 条磁盘墓碑时，每个墓碑文件最多只读 1 次（<= 15 次，绝非 2250 次）
        for i in range(15):
            rt.db.record_deleted_recording(
                {"isrc": f"BATCHTOMB{i:04d}", "title": f"墓碑曲{i}", "artist": "测试歌手"}
            )
        tdir = tombstones_dir_for(music_dir)
        assert len(list(tdir.glob("*.json"))) == 15

        read_calls = 0
        orig_read_text = Path.read_text

        def _counting_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
            nonlocal read_calls
            if self.parent == tdir and self.suffix == ".json":
                read_calls += 1
            return orig_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", _counting_read_text)
        batch_items = [
            {"title": f"批量导入曲{j}", "artist": "其他歌手"} for j in range(145)
        ] + [
            {"title": f"墓碑曲{k}", "artist": "测试歌手"} for k in range(5)
        ]
        rt.queue.clear_deleted_recordings(batch_items)
        assert read_calls <= 15
        assert len(list(tdir.glob("*.json"))) == 10
    finally:
        srv.close()
