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
        ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-t", str(secs), "-c:a", "flac", str(path)],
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
        self.both_downloading: threading.Barrier | None = None
        self.rt.hiro.download_track = self._download

    def _download(self, url: str, _state: Path, out_dir: Path, *_: Any, **__: Any) -> HiroDownloadResult:
        song_id = url.split("?")[0].rsplit("/", 1)[-1]
        out_dir.mkdir(parents=True, exist_ok=True)
        audio = _flac(out_dir / "raw.flac", self.length[song_id])
        if self.both_downloading:
            self.both_downloading.wait(20)
        return HiroDownloadResult(audio_path=audio, effective_quality="alac")

    def enqueue(self, *songs: dict[str, Any], **extra: Any) -> list[str]:
        res = self.rt.queue.enqueue_batch([_payload(s, **extra) for s in songs])
        assert res["queued"] == len(songs), res
        return res["job_ids"]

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
        [job] = env.enqueue(song)
        assert env.rt.queue.process_job(job)["action"] == "imported"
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
        [job] = env.enqueue(song)
        env.rt.queue.process_job(job)
    old = env.tracks()[SECOND]
    [job] = env.enqueue(REPRISE, replace_track_id=old["id"])
    res = env.rt.queue.process_job(job)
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
    second.write_bytes(b"not audio")  # nobody knows what it was, so it is not overwritten
    assert choose_track_path(target, song).name == "歌手 - 歌 feat. A (3).flac"
