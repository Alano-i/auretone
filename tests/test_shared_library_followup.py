"""PR #9（多实例共享曲库）合并后的补充回归测试：改名分两次扫描到齐、冲突改名中途出错、删除记录乱码。"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any, Iterator

import pytest

import backend.pipeline.scanner as scanner_mod
from backend.pipeline.tombstones import tombstones_dir_for
from tests.test_region_upgrade import MockCatalogServer
from tests.test_syncthing_shared_library import _build_peer_app, _write_tagged_flac

CONFLICT = "{stem}.sync-conflict-20261230-140500-DEVBBBB.flac"


@pytest.fixture
def lib(tmp_path: Path) -> Iterator[tuple[Any, Path]]:
    srv = MockCatalogServer()
    try:
        _cfg, app = _build_peer_app(tmp_path, tmp_path / "music", "peer", srv.base)
        yield app.state.rt, tmp_path / "music" / "周杰伦" / "我很忙"
    finally:
        srv.close()


def _add_songs(album_dir: Path, count: int = 5) -> None:
    for i in range(1, count + 1):
        _write_tagged_flac(album_dir / f"0{i} - 歌{i}.flac", title=f"歌{i}", track_no=i, isrc=f"TWK97070150{i}", apple_song_id=f"8800{i}")


def _attach_userdata(rt: Any, title: str) -> None:
    with rt.db.write() as conn:
        uid = conn.execute("SELECT id FROM users").fetchone()["id"]
        tid = conn.execute("SELECT id FROM tracks WHERE title = ?", (title,)).fetchone()["id"]
        conn.execute("INSERT INTO user_favorites (user_id, track_id, created_at) VALUES (?, ?, 1)", (uid, tid))
        conn.execute("INSERT INTO user_play_history (user_id, track_id, played_at) VALUES (?, ?, 1)", (uid, tid))
        conn.execute("INSERT INTO user_playlists (id, user_id, name, created_at, updated_at) VALUES ('p1', ?, '歌单', 1, 1)", (uid,))
        conn.execute("INSERT INTO user_playlist_items (playlist_id, position, track_id, added_at) VALUES ('p1', 0, ?, 1)", (tid,))


def _userdata_files(rt: Any) -> list[str]:
    """收藏、播放记录、歌单各自指向的文件名。"""
    with rt.db.read() as conn:
        return [
            Path(r["file_path"]).name
            for table in ("user_favorites", "user_play_history", "user_playlist_items")
            for r in conn.execute(f"SELECT t.file_path FROM {table} u JOIN tracks t ON t.id = u.track_id").fetchall()
        ]


def _track_files(rt: Any) -> list[str]:
    with rt.db.read() as conn:
        return sorted(Path(r["file_path"]).name for r in conn.execute("SELECT file_path FROM tracks").fetchall())


def _pass_grace(monkeypatch: pytest.MonkeyPatch) -> None:
    real = scanner_mod.time.monotonic
    monkeypatch.setattr(scanner_mod.time, "monotonic", lambda: real() + scanner_mod.MISSING_GRACE_SECS + 1)


@pytest.mark.parametrize("new_file_first", [True, False])
def test_rename_arriving_over_two_scans_keeps_userdata(lib: tuple[Any, Path], tmp_path: Path, new_file_first: bool) -> None:
    rt, album = lib
    _add_songs(album)
    rt.scanner.scan()
    _attach_userdata(rt, "歌1")
    old, new, spare = album / "01 - 歌1.flac", album / "01. 歌1.flac", tmp_path / "spare.flac"
    shutil.copy2(old, spare)

    for step in ("add", "remove") if new_file_first else ("remove", "add"):
        if step == "add":
            shutil.copy2(spare, new)
        else:
            old.unlink()
        rt.queue.run_auto_scan_once(force=True)

    assert _userdata_files(rt) == [new.name] * 3
    assert len(_track_files(rt)) == 5 and old.name not in _track_files(rt)


def test_same_song_on_two_albums_keeps_userdata_on_its_own_album(lib: tuple[Any, Path]) -> None:
    rt, album = lib
    hits = album.parent / "精选集"
    for folder, name in ((album, "我很忙"), (hits, "精选集")):
        _write_tagged_flac(folder / "01 - 歌1.flac", title="歌1", album=name)
    rt.scanner.scan()
    with rt.db.write() as conn:
        uid = conn.execute("SELECT id FROM users").fetchone()["id"]
        tid = conn.execute("SELECT id FROM tracks WHERE album = '我很忙'").fetchone()["id"]
        conn.execute("INSERT INTO user_favorites (user_id, track_id, created_at) VALUES (?, ?, 1)", (uid, tid))
    # 改名后的扫描顺序与原来相反：精选集排到前面
    album.rename(album.parent / "Z 我很忙")
    hits.rename(album.parent / "A 精选集")
    rt.queue.run_auto_scan_once(force=True)
    with rt.db.read() as conn:
        rows = conn.execute("SELECT t.album FROM user_favorites f JOIN tracks t ON t.id = f.track_id").fetchall()
    assert [r["album"] for r in rows] == ["我很忙"]


def test_file_removed_on_disk_is_dropped_after_grace_but_manual_scan_drops_it_at_once(
    lib: tuple[Any, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, album = lib
    _add_songs(album)
    rt.scanner.scan()
    (album / "01 - 歌1.flac").unlink()
    assert rt.queue.run_auto_scan_once(force=True)["removed"] == 0
    assert len(_track_files(rt)) == 5
    assert rt.scanner.scan()["removed"] == 1  # 手动扫描不等待

    (album / "02 - 歌2.flac").unlink()
    rt.queue.run_auto_scan_once(force=True)
    assert len(_track_files(rt)) == 4
    _pass_grace(monkeypatch)
    assert rt.queue.run_auto_scan_once(force=True)["removed"] == 1
    assert _track_files(rt) == ["03 - 歌3.flac", "04 - 歌4.flac", "05 - 歌5.flac"]


def test_file_that_comes_back_restarts_the_grace_period(lib: tuple[Any, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt, album = lib
    _add_songs(album)
    rt.scanner.scan()
    song = album / "01 - 歌1.flac"
    song.rename(tmp_path / "away.flac")
    rt.queue.run_auto_scan_once(force=True)
    (tmp_path / "away.flac").rename(song)
    rt.queue.run_auto_scan_once(force=True)
    _pass_grace(monkeypatch)
    song.unlink()
    assert rt.queue.run_auto_scan_once(force=True)["removed"] == 0


@pytest.mark.parametrize("fail_at", [1, 2, 3, 4, 5, 6])
def test_conflict_rename_interrupted_midway_recovers_on_next_scan(
    lib: tuple[Any, Path], monkeypatch: pytest.MonkeyPatch, fail_at: int
) -> None:
    rt, album = lib
    _add_songs(album)
    song = album / "01 - 歌1.flac"
    _write_tagged_flac(song, title="歌1", isrc="TWK970799999", apple_song_id="88999")
    song.with_suffix(".lrc").write_text("[00:01.00]原来的录音\n", encoding="utf-8")
    rt.scanner.scan()
    _attach_userdata(rt, "歌1")
    _write_tagged_flac(album / CONFLICT.format(stem=song.stem), title="歌1", isrc="TWK970701501", apple_song_id="88001")

    real, calls = os.replace, []

    def flaky(src: Any, dst: Any, **kwargs: Any) -> None:
        if Path(dst).parent == album:
            calls.append(dst)
            if len(calls) >= fail_at:
                raise OSError(5, "I/O error")
        real(src, dst, **kwargs)

    monkeypatch.setattr(scanner_mod.os, "replace", flaky)
    rt.queue.run_auto_scan_once(force=True)
    monkeypatch.setattr(scanner_mod.os, "replace", real)
    assert len(calls) == fail_at
    assert rt.scanner.has_external_changes() or fail_at == 1
    rt.queue.run_auto_scan_once(force=True)

    left = sorted(p.name for p in album.iterdir() if "歌1" in p.name or p.name.startswith("."))
    assert [n for n in left if n.endswith(".flac")] == ["01 - 歌1 (2).flac", "01 - 歌1.flac"]
    # 外置歌词跟着原来的录音，最差进回收站，绝不会配到另一首上
    lrc = [n for n in left if not n.endswith(".flac")] or [p.name for p in rt.cfg.trash_dir.rglob("*.lrc")]
    assert len(lrc) == 1 and lrc[0] != "01 - 歌1.lrc"
    assert len(_track_files(rt)) == 6
    assert _userdata_files(rt) == ["01 - 歌1 (2).flac"] * 3  # 收藏跟着原来的录音走


def test_unreadable_deletion_records_do_not_stop_scans_or_downloads(lib: tuple[Any, Path]) -> None:
    rt, album = lib
    _add_songs(album, 1)
    tdir = tombstones_dir_for(rt.cfg.music_dir)
    tdir.mkdir(parents=True)
    (tdir / "bad.json").write_bytes(b"\xff\xfe\x00bad")
    (tdir / "good.json").write_text(json.dumps({"id": "good", "isrc": "DDDD00000001", "deleted_at": 100}), encoding="utf-8")

    summary = rt.queue.run_auto_scan_once()
    assert (summary["added_or_updated"], summary["tombstones_applied"]) == (1, 1)
    rt.queue.clear_deleted_recordings([{"isrc": "DDDD00000001", "title": "x", "artist": "y"}])
    assert not rt.db.is_recording_deleted({"isrc": "DDDD00000001"})
