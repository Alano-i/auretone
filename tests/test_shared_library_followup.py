"""PR #9（多实例共享曲库）合并后的补充回归测试：改名分两次扫描到齐、冲突改名中途出错、删除记录乱码。"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path
from typing import Any, Iterator

import pytest
from mutagen.flac import FLAC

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


@pytest.mark.parametrize("auto", [True, False])
def test_file_that_comes_back_restarts_the_grace_period(
    lib: tuple[Any, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, auto: bool
) -> None:
    rt, album = lib
    _add_songs(album)
    rt.scanner.scan()
    song = album / "01 - 歌1.flac"
    song.rename(tmp_path / "away.flac")
    rt.queue.run_auto_scan_once(force=True)
    (tmp_path / "away.flac").rename(song)
    rt.scanner.scan(auto=auto)
    _pass_grace(monkeypatch)
    song.unlink()
    assert rt.queue.run_auto_scan_once(force=True)["removed"] == 0


@pytest.mark.parametrize("auto", [True, False])
@pytest.mark.parametrize("fail_at", [1, 2, 3, 4, 5, 6])
def test_conflict_rename_interrupted_midway_recovers_on_next_scan(
    lib: tuple[Any, Path], monkeypatch: pytest.MonkeyPatch, fail_at: int, auto: bool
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
    rt.scanner.scan(auto=auto)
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


def _favorite(rt: Any, *paths: Path) -> None:
    with rt.db.write() as conn:
        uid = conn.execute("SELECT id FROM users").fetchone()["id"]
        for path in paths:
            tid = conn.execute("SELECT id FROM tracks WHERE file_path = ?", (_rel(rt, path),)).fetchone()["id"]
            conn.execute("INSERT INTO user_favorites (user_id, track_id, created_at) VALUES (?, ?, 1)", (uid, tid))


def _rel(rt: Any, path: Path) -> str:
    return str(path.relative_to(rt.cfg.music_dir))


def _favorites(rt: Any) -> list[str]:
    with rt.db.read() as conn:
        rows = conn.execute("SELECT t.file_path FROM user_favorites f JOIN tracks t ON t.id = f.track_id").fetchall()
    return sorted(r["file_path"] for r in rows)


def test_rename_with_old_file_gone_first_does_not_jump_to_another_album(lib: tuple[Any, Path], tmp_path: Path) -> None:
    rt, album = lib
    old, new, hit = album / "01 - 歌1.flac", album / "01. 歌1.flac", album.parent / "精选集" / "01 - 歌1.flac"
    _write_tagged_flac(old, title="歌1", album="我很忙")
    _write_tagged_flac(hit, title="歌1", album="精选集")
    rt.scanner.scan()
    _favorite(rt, old, hit)

    old.rename(tmp_path / "spare.flac")
    rt.queue.run_auto_scan_once(force=True)
    shutil.copy2(tmp_path / "spare.flac", new)
    rt.queue.run_auto_scan_once(force=True)

    assert _favorites(rt) == sorted([_rel(rt, new), _rel(rt, hit)])


@pytest.mark.parametrize("deleted_in_app", [False, True])
def test_favorite_moves_to_the_other_album_only_when_the_file_is_really_gone(
    lib: tuple[Any, Path], monkeypatch: pytest.MonkeyPatch, deleted_in_app: bool
) -> None:
    rt, album = lib
    old, hit = album / "01 - 歌1.flac", album.parent / "精选集" / "01 - 歌1.flac"
    _write_tagged_flac(old, title="歌1", album="我很忙")
    _write_tagged_flac(hit, title="歌1", album="精选集")
    rt.scanner.scan()
    _favorite(rt, old)

    old.unlink()
    if deleted_in_app:  # 另一台设备上主动删除：留有删除记录，收藏不转移
        tdir = tombstones_dir_for(rt.cfg.music_dir)
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / "t.json").write_text(json.dumps({"id": "t", "isrc": "TWK970701501", "deleted_at": 100}), encoding="utf-8")
    rt.queue.run_auto_scan_once(force=True)
    assert _favorites(rt) == ([] if deleted_in_app else [_rel(rt, old)])
    _pass_grace(monkeypatch)
    rt.queue.run_auto_scan_once(force=True)
    assert _favorites(rt) == ([] if deleted_in_app else [_rel(rt, hit)])


def test_same_title_by_another_singer_never_inherits_favorites(lib: tuple[Any, Path]) -> None:
    rt, album = lib
    paths = [album.parent.parent / "群星" / name / "01 - 后来.flac" for name in ("合辑一", "合辑二")]
    for path, singer in zip(paths, ("歌手甲", "歌手乙")):
        _write_tagged_flac(path, title="后来", artist=singer, album=path.parent.name, isrc="", apple_song_id="")
        audio = FLAC(path)
        audio["albumartist"] = "群星"
        audio.save()
    rt.scanner.scan()
    _favorite(rt, paths[0])
    paths[0].unlink()
    rt.scanner.scan()
    assert _favorites(rt) == []


def test_new_file_updated_in_the_same_scan_still_inherits_userdata(lib: tuple[Any, Path]) -> None:
    rt, album = lib
    _add_songs(album)
    old, new = album / "01 - 歌1.flac", album / "01. 歌1.flac"
    old.with_suffix(".lrc").write_text("[00:01.00]词\n", encoding="utf-8")
    rt.scanner.scan()
    _attach_userdata(rt, "歌1")
    shutil.copy2(old, new)
    rt.queue.run_auto_scan_once(force=True)
    old.with_suffix(".lrc").rename(new.with_suffix(".lrc"))  # 歌词晚一步到，同时旧文件消失
    old.unlink()
    rt.scanner.scan()
    assert _userdata_files(rt) == [new.name] * 3


def test_conflict_result_from_peer_arriving_over_two_scans_keeps_userdata_on_its_recording(lib: tuple[Any, Path]) -> None:
    rt, album = lib
    _add_songs(album)
    song, second = album / "01 - 歌1.flac", album / "01 - 歌1 (2).flac"
    rt.scanner.scan()
    _attach_userdata(rt, "歌1")
    shutil.copy2(song, second)
    rt.queue.run_auto_scan_once(force=True)
    _write_tagged_flac(song, title="歌1", isrc="TWK970700001", apple_song_id="88000")
    rt.queue.run_auto_scan_once(force=True)
    assert _userdata_files(rt) == [second.name] * 3


def test_two_files_swapping_names_swap_their_userdata(lib: tuple[Any, Path], tmp_path: Path) -> None:
    rt, album = lib
    _add_songs(album)
    one, two = album / "01 - 歌1.flac", album / "02 - 歌2.flac"
    rt.scanner.scan()
    _favorite(rt, one, two)
    with rt.db.write() as conn:
        conn.execute("UPDATE user_favorites SET created_at = 2 WHERE track_id = (SELECT id FROM tracks WHERE title = '歌2')")
    one.rename(tmp_path / "t.flac")
    two.rename(one)
    (tmp_path / "t.flac").rename(two)
    rt.queue.run_auto_scan_once(force=True)
    with rt.db.read() as conn:
        rows = conn.execute("SELECT t.title, f.created_at FROM user_favorites f JOIN tracks t ON t.id = f.track_id").fetchall()
    assert {r["title"]: r["created_at"] for r in rows} == {"歌1": 1, "歌2": 2}


@pytest.mark.parametrize("fail_at", [1, 2, 3, 4, 5])
def test_interrupted_conflict_rename_keeps_same_name_in_another_format(
    lib: tuple[Any, Path], monkeypatch: pytest.MonkeyPatch, fail_at: int
) -> None:
    """同目录已有同名 .m4a 占着主文件名时，中断后恢复的结果要和没中断的那台一致。"""
    rt, album = lib
    song = album / "01 - 歌1.flac"
    _write_tagged_flac(song, title="歌1", isrc="TWK970799999", apple_song_id="88999", lyrics="[00:01.00]内嵌\n")
    _write_tagged_flac(album / CONFLICT.format(stem=song.stem), title="歌1", isrc="TWK970701501", apple_song_id="88001")
    other = song.with_suffix(".m4a")
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=1", "-metadata", "title=另一首", str(other)], check=True
    )
    other.with_suffix(".lrc").write_text("[00:01.00]另一首的词\n", encoding="utf-8")

    real, calls = os.replace, []

    def flaky(src: Any, dst: Any, **kwargs: Any) -> None:
        if Path(dst).parent == album:
            calls.append(dst)
            if len(calls) >= fail_at:
                raise OSError(5, "I/O error")
        real(src, dst, **kwargs)

    monkeypatch.setattr(scanner_mod.os, "replace", flaky)
    rt.scanner.scan()
    monkeypatch.setattr(scanner_mod.os, "replace", real)
    rt.scanner.scan()

    names = sorted(p.name for p in album.iterdir() if p.suffix != ".lrc")
    assert names == ["01 - 歌1 (2).flac", "01 - 歌1 (3).flac", "01 - 歌1.m4a"]
    with rt.db.read() as conn:
        isrc = {Path(r["file_path"]).name: r["isrc"] for r in conn.execute("SELECT file_path, isrc FROM tracks").fetchall()}
    assert (isrc[names[0]], isrc[names[1]]) == ("TWK970701501", "TWK970799999")


def test_symlink_to_a_replaced_song_does_not_break_the_scan(lib: tuple[Any, Path]) -> None:
    rt, album = lib
    _add_songs(album)
    song, second = album / "01 - 歌1.flac", album / "01 - 歌1 (2).flac"
    (album / "99 - 链接.flac").symlink_to(song)
    rt.scanner.scan()
    _attach_userdata(rt, "歌1")
    shutil.copy2(song, second)
    rt.scanner.scan()
    _write_tagged_flac(song, title="歌1", isrc="TWK970700001", apple_song_id="88000")
    rt.scanner.scan()
    assert _userdata_files(rt) == [second.name] * 3


def test_target_deleted_while_scanning_keeps_userdata_for_the_next_scan(
    lib: tuple[Any, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    rt, album = lib
    _add_songs(album)
    old, new = album / "01 - 歌1.flac", album / "01. 歌1.flac"
    rt.scanner.scan()
    _attach_userdata(rt, "歌1")
    shutil.copy2(old, new)
    rt.scanner.scan(auto=True)
    old.unlink()

    real = scanner_mod.load_disk_tombstones

    def delete_target_meanwhile(root: Path) -> Any:
        with rt.db.write() as conn:
            conn.execute("DELETE FROM tracks WHERE file_path = ?", (_rel(rt, new),))
        return real(root)

    monkeypatch.setattr(scanner_mod, "load_disk_tombstones", delete_target_meanwhile)
    with pytest.raises(sqlite3.IntegrityError):
        rt.scanner.scan(auto=True)
    monkeypatch.setattr(scanner_mod, "load_disk_tombstones", real)
    rt.scanner.scan(auto=True)
    assert _userdata_files(rt) == [new.name] * 3
