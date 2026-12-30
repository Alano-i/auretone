"""Two songs with the same title on one album (a song and its reprise) must both stay in the library."""

from __future__ import annotations

import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

from backend.apple.hiro_runner import HiroDownloadResult
from backend.app import create_app
from backend.config import AuretoneConfig
from backend.pipeline.audio import choose_track_path, probe_audio_file, write_tags_and_cover

FULL = {"id": "9001", "isrc": "TEST00000001", "secs": 30, "track_no": 9}
REPRISE = {"id": "9002", "isrc": "TEST00000002", "secs": 2, "track_no": 14}
ALBUM_DIR = Path("C") / "测试歌手" / "测试专辑"


def _flac(path: Path, secs: float, *, title: str = "同名歌", isrc: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-t", str(secs)]
        + ["-c:a", "alac" if path.suffix == ".m4a" else "flac", str(path)],
        check=True,
    )
    write_tags_and_cover(path, meta={"title": title, "artists": ["测试歌手"], "album": "测试专辑", "album_artist": "测试歌手", "isrc": isrc})
    return path


def _payload(song: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {
        "ref_id": f"am:US:{song['id']}",
        "apple_song_id": song["id"],
        "isrc": song["isrc"],
        "title": "同名歌",
        "artist": "测试歌手",
        "artists": ["测试歌手"],
        "album": "测试专辑",
        "album_artist": "测试歌手",
        "track_no": song["track_no"],
        "disc_no": 1,
        "duration_ms": song["secs"] * 1000,
        "storefront": "US",
        "view_url": f"https://music.apple.com/us/song/{song['id']}",
        **extra,
    }


class Env:
    def __init__(self, tmp_path: Path) -> None:
        self.music = tmp_path / "music"
        self.app = create_app(
            AuretoneConfig(
                data_dir=tmp_path / "data",
                music_dir=self.music,
                admin_user="admin",
                admin_password="admin-password",
                amp_api_base="http://127.0.0.1:9",
                amp_token_override="fake-jwt",
                start_worker=False,
            )
        )
        self.rt = self.app.state.rt
        state = tmp_path / "data" / "accounts" / "us"
        state.mkdir(parents=True)
        (state / "session.json").write_text('{"storefront": "US"}', encoding="utf-8")
        self.rt.pool.add_account(label="US", storefront="US", state_dir=str(state))
        self.length = {s["id"]: s["secs"] for s in (FULL, REPRISE)}
        self.lyrics = ""
        self.both_downloading: threading.Barrier | None = None
        self.rt.hiro.download_track = self._download

    def _download(self, url: str, _state: Path, out_dir: Path, *_: Any, **__: Any) -> HiroDownloadResult:
        song_id = url.split("?")[0].rsplit("/", 1)[-1]
        out_dir.mkdir(parents=True, exist_ok=True)
        audio = _flac(out_dir / "raw.flac", self.length[song_id])
        if self.both_downloading:
            self.both_downloading.wait(20)
        return HiroDownloadResult(audio_path=audio, effective_quality="alac", lyrics_lrc=self.lyrics)

    def enqueue(self, *songs: dict[str, Any], **extra: Any) -> list[str]:
        res = self.rt.queue.enqueue_batch([_payload(s, **extra) for s in songs])
        assert res["queued"] == len(songs), res
        return res["job_ids"]

    def run(self, song: dict[str, Any], **extra: Any) -> dict[str, Any]:
        [job] = self.enqueue(song, **extra)
        return self.rt.queue.process_job(job)

    def files(self) -> dict[str, int]:
        """File name -> whole seconds, read from disk."""
        return {p.name: round(probe_audio_file(p, self.music)["duration_ms"] / 1000) for p in self.music.rglob("*.flac")}

    def tracks(self) -> dict[str, dict[str, Any]]:
        with self.rt.db.read() as conn:
            return {Path(r["file_path"]).name: dict(r) for r in conn.execute("SELECT * FROM tracks")}


BASE, SECOND = "测试歌手 - 同名歌.flac", "测试歌手 - 同名歌 (2).flac"


@pytest.fixture()
def env(tmp_path: Path) -> Iterator[Env]:
    yield Env(tmp_path)


@pytest.mark.parametrize("first, second", [(FULL, REPRISE), (REPRISE, FULL)])
def test_both_songs_are_kept_when_downloaded_one_after_the_other(env: Env, first: dict, second: dict) -> None:
    for song in (first, second):
        assert env.run(song)["action"] == "imported"
    assert env.files() == {BASE: first["secs"], SECOND: second["secs"]}
    assert {n: t["isrc"] for n, t in env.tracks().items()} == {BASE: first["isrc"], SECOND: second["isrc"]}
    for song in (first, second):  # neither is offered again
        assert env.rt.queue.enqueue_batch([_payload(song)])["skipped"] == 1


def test_both_songs_are_kept_when_downloads_finish_together(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    def choose_slowly(*args: Any, **kwargs: Any) -> Path:
        path = choose_track_path(*args, **kwargs)
        time.sleep(0.4)  # time for the other song to choose the same name, if it is allowed to
        return path

    monkeypatch.setattr("backend.workers.queue.choose_track_path", choose_slowly)
    jobs = env.enqueue(FULL, REPRISE)
    env.both_downloading = threading.Barrier(2)
    results: list[dict[str, Any]] = []
    threads = [threading.Thread(target=lambda j=j: results.append(env.rt.queue.process_job(j))) for j in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert [r["action"] for r in results] == ["imported", "imported"]
    assert sorted(env.files().values()) == [2, 30]
    assert sorted(t["isrc"] for t in env.tracks().values()) == [FULL["isrc"], REPRISE["isrc"]]


def test_replacing_a_numbered_song_keeps_its_name_and_the_other_song(env: Env) -> None:
    for song in (FULL, REPRISE):
        env.run(song)
    old = env.tracks()[SECOND]
    res = env.run(REPRISE, replace_track_id=old["id"])
    assert (res["action"], Path(res["file_path"]).name) == ("upgraded", SECOND)
    assert env.files() == {BASE: 30, SECOND: 2}
    assert env.tracks()[SECOND]["id"] == old["id"]


def test_library_check_accepts_both_songs_and_tag_edits_leave_names_alone(env: Env) -> None:
    _flac(env.music / ALBUM_DIR / BASE, 30, isrc=FULL["isrc"])
    _flac(env.music / ALBUM_DIR / SECOND, 2, isrc=REPRISE["isrc"]).with_suffix(".lrc").write_text("[00:01.00]词\n", encoding="utf-8")
    with TestClient(env.app) as client:
        client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})
        client.post("/api/library/scan")
        report = client.get("/api/audit/report").json()
        assert report["summary"]["duplicate_groups_count"] == 0
        assert report["summary"]["path_mismatch_count"] == 0

        second = env.tracks()[SECOND]["id"]
        res = client.patch(f"/api/library/tracks/{second}", json={"genre": "国语流行", "normalize_path": True})
        assert (res.status_code, res.json()["moved"]) == (200, False)
        assert env.files() == {BASE: 30, SECOND: 2}

        # once the plain name is free, the numbered one is no longer needed
        (env.music / ALBUM_DIR / BASE).unlink()
        client.post("/api/library/scan")
        [item] = client.get("/api/audit/report").json()["path_mismatches"]
        assert Path(item["expected_path"]).name == BASE
        assert client.post("/api/audit/normalize-paths", json={"track_ids": [item["id"]]}).json()["moved"] == 1
        assert env.files() == {BASE: 2}
        assert (env.music / ALBUM_DIR / BASE).with_suffix(".lrc").is_file()


def test_real_copies_are_still_reported_and_not_renamed_around(env: Env) -> None:
    _flac(env.music / ALBUM_DIR / BASE, 30)
    copy = _flac(env.music / "C" / "测试歌手" / "旧目录" / "x.flac", 28)
    _flac(env.music / ALBUM_DIR / "片段.flac", 2)
    with TestClient(env.app) as client:
        client.post("/api/auth/login", json={"username": "admin", "password": "admin-password"})
        client.post("/api/library/scan")
        [group] = client.get("/api/audit/report").json()["duplicate_groups"]
        assert sorted(Path(i["file_path"]).name for i in group["items"]) == sorted([BASE, "x.flac"])
        res = client.patch(f"/api/library/tracks/{env.tracks()['x.flac']['id']}", json={"normalize_path": True})
        assert res.status_code == 409
        assert copy.is_file()


def test_a_copy_already_on_disk_is_used_instead_of_overwritten(env: Env) -> None:
    kept = _flac(env.music / ALBUM_DIR / BASE, 30, isrc=FULL["isrc"])  # not scanned yet
    before = kept.read_bytes()
    res = env.run(FULL)
    assert (res["action"], Path(res["file_path"]).name) == ("skipped_duplicate", BASE)
    assert kept.read_bytes() == before
    assert env.tracks()[BASE]["id"] == res["track_id"]


def test_replacing_one_song_never_writes_over_another(env: Env) -> None:
    """The replacement for the full song turns out to be the reprise, which the album already has."""
    _flac(env.music / ALBUM_DIR / BASE, 2, isrc=REPRISE["isrc"])
    _flac(env.music / ALBUM_DIR / SECOND, 30, isrc=FULL["isrc"])
    env.rt.scanner.scan()
    before = (env.music / ALBUM_DIR / BASE).read_bytes()
    res = env.run({**REPRISE, "isrc": "TEST00000003"}, replace_track_id=env.tracks()[SECOND]["id"])
    assert (res["action"], Path(res["file_path"]).name) == ("upgraded", SECOND)
    assert (env.music / ALBUM_DIR / BASE).read_bytes() == before


@pytest.mark.parametrize("old_name", [BASE, "测试歌手 - 同名歌.m4a"])
def test_a_failed_replacement_brings_back_the_old_lyrics(env: Env, monkeypatch: pytest.MonkeyPatch, old_name: str) -> None:
    env.rt.db.set_setting("write_lrc", True)
    env.lyrics = "[00:01.00]新词\n"
    old = _flac(env.music / ALBUM_DIR / old_name, 30, isrc=FULL["isrc"])
    old.with_suffix(".lrc").write_text("[00:01.00]旧词\n", encoding="utf-8")
    env.rt.scanner.scan()
    before = old.read_bytes()
    track_id = env.tracks()[old_name]["id"]

    def fail(_path: Path) -> dict[str, Any]:
        raise RuntimeError("index failed")

    monkeypatch.setattr(env.rt.scanner, "index_single_file", fail)
    assert env.run(FULL, replace_track_id=track_id)["ok"] is False
    assert sorted(p.name for p in old.parent.iterdir()) == sorted([old_name, old.with_suffix(".lrc").name])
    assert old.read_bytes() == before
    assert old.with_suffix(".lrc").read_text(encoding="utf-8") == "[00:01.00]旧词\n"


def test_a_failed_replacement_removes_only_its_own_files(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.rt.db.set_setting("write_lrc", True)
    env.lyrics = "[00:01.00]新词\n"
    _flac(env.music / ALBUM_DIR / BASE, 2, isrc=REPRISE["isrc"])
    old = _flac(env.music / "C" / "测试歌手" / "旧目录" / "x.flac", 30, isrc=FULL["isrc"])
    env.rt.scanner.scan()

    def fail(_path: Path) -> dict[str, Any]:
        raise RuntimeError("index failed")

    monkeypatch.setattr(env.rt.scanner, "index_single_file", fail)
    assert env.run(FULL, replace_track_id=env.tracks()["x.flac"]["id"])["ok"] is False
    assert old.is_file()
    assert env.files() == {BASE: 2, "x.flac": 30}
    assert list(env.music.rglob("*.lrc")) == []


def test_undoing_a_bad_replacement_spares_a_song_that_took_the_old_name(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    old = _flac(env.music / "C" / "测试歌手" / "旧专辑" / BASE, 30, isrc=FULL["isrc"])
    env.rt.scanner.scan()
    old_id = env.tracks()[BASE]["id"]

    def corrupt(*_: Any, **__: Any) -> tuple[str, str]:
        assert not old.exists()
        _flac(old, 2, isrc=REPRISE["isrc"])
        return "corrupt", "simulated"

    monkeypatch.setattr("backend.workers.queue.verify_audio_full_decode", corrupt)
    assert env.run(FULL, replace_track_id=old_id)["ok"] is False
    assert {str(p.relative_to(env.music)): s for p in env.music.rglob("*.flac") for s in [env.files()[p.name]]} == {
        str(old.relative_to(env.music)): 2,
        str(old.with_name(SECOND).relative_to(env.music)): 30,
    }


@pytest.mark.parametrize("write_lrc", [False, True])
def test_songs_in_different_formats_do_not_share_lyrics(env: Env, write_lrc: bool) -> None:
    env.rt.db.set_setting("write_lrc", write_lrc)
    env.lyrics = "[00:00.50]片段的词\n"
    lrc = _flac((env.music / ALBUM_DIR / BASE).with_suffix(".m4a"), 30, isrc=FULL["isrc"]).with_suffix(".lrc")
    lrc.write_text("[00:01.00]正片的词\n", encoding="utf-8")
    env.rt.scanner.scan()
    assert Path(env.run(REPRISE)["file_path"]).name == SECOND
    assert lrc.read_text(encoding="utf-8") == "[00:01.00]正片的词\n"
    assert env.rt.audit.health_report()["summary"]["path_mismatch_count"] == 0


def test_a_song_of_unknown_length_does_not_make_two_songs_copies_of_each_other(env: Env) -> None:
    for name, secs in ((BASE, 30), (SECOND, 2), ("x.flac", 1)):
        _flac(env.music / ALBUM_DIR / name, secs)
    env.rt.scanner.scan()
    with env.rt.db.write() as conn:
        conn.execute("UPDATE tracks SET duration_ms = 0, quality_tier = 'HIRES', bit_depth = 24 WHERE file_path LIKE '%x.flac'")
    groups = [{Path(i["file_path"]).name for i in g["items"]} for g in env.rt.audit.health_report()["duplicate_groups"]]
    assert groups and not any({BASE, SECOND} <= g for g in groups)


def test_only_songs_of_the_same_name_wait_for_each_other(env: Env) -> None:
    lock = env.rt.queue.install_lock
    assert lock(env.music / ALBUM_DIR / BASE) is lock(env.music / ALBUM_DIR / SECOND)
    assert lock(env.music / ALBUM_DIR / "歌 (2024).flac") is lock(env.music / ALBUM_DIR / "歌 (2024) (2).flac")
    assert len({id(lock(env.music / ALBUM_DIR / f"歌{n}.flac")) for n in range(40)}) > 10


def test_which_file_name_a_song_gets(tmp_path: Path) -> None:
    target, song = tmp_path / "lib" / "歌手 - 歌 feat. A.flac", _flac(tmp_path / "new.flac", 30, isrc="AA0000000001")
    assert choose_track_path(target, song) == target
    _flac(target, 28)
    assert choose_track_path(target, song) == target  # the same song, slightly different cut
    _flac(target, 2, isrc="aa0000000001")
    assert choose_track_path(target, song) == target  # the same ISRC
    _flac(target, 2)
    second = target.with_name("歌手 - 歌 feat. A (2).flac")
    assert choose_track_path(target, song) == second
    _flac(second, 29, title="另一首")
    assert choose_track_path(target, song).name == "歌手 - 歌 feat. A (3).flac"
    assert choose_track_path(target, song, current=second) == second
    assert choose_track_path(target, song, find_copy=False) == target.with_name("歌手 - 歌 feat. A (3).flac")
    second.write_bytes(b"not audio")  # nobody knows what it was, so it is not overwritten
    assert choose_track_path(target, song).name == "歌手 - 歌 feat. A (3).flac"
