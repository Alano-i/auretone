"""Playing songs before they are archived, prefetching the next ones, and completing albums."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

import pytest
from fastapi.testclient import TestClient
from mutagen.flac import FLAC

from backend.pipeline import audio, faststream, ondemand as ondemand_module
from backend.pipeline.ondemand import is_various_artists
from backend.pipeline.playcontext import PlayContexts, RecentKeys
from backend.workers import queue as queue_module
from tests.test_opensubsonic_and_ondemand import ADMIN, ARTWORK, MEMBER, Env, _jpeg, _song, audio_sources, env  # noqa: F401

SETTINGS = (
    "ondemand_prefetch_count",
    "ondemand_prefetch_album_first",
    "auto_complete_album_mode",
    "auto_complete_album_max_tracks",
    "auto_quota_reserve",
)
IPHONE = {"User-Agent": "AppleCoreMedia/1.0 (iPhone)"}


def _album(aid: str, count: int, *, artist: str = "王力宏", compilation: bool = False, first: int | None = None) -> dict[str, Any]:
    name = f"专辑{aid}"
    songs = []
    for n in range(1, count + 1):
        sid = str((first or int(aid) * 100) + n)
        song = _song(sid, f"{name} 第{n}首", artist, album=name, isrc=f"TW{int(sid):010}")
        song["attributes"] |= {"url": f"https://music.apple.com/us/album/x/{aid}?i={sid}", "trackNumber": n}
        songs.append(song)
    return {
        "id": aid,
        "type": "albums",
        "attributes": {
            "name": name, "artistName": artist, "releaseDate": "2005-12-30", "trackCount": count, "genreNames": ["Mandopop"],
            "artwork": {"url": ARTWORK.format(f"album{aid}")}, "isCompilation": compilation, "url": f"https://music.apple.com/us/album/x/{aid}",
        },
        "relationships": {"tracks": {"data": songs}},
    }


class Catalog:
    def __init__(self) -> None:
        self.albums = {
            a["id"]: a
            for a in (
                _album("601", 5), _album("602", 25), _album("603", 4, artist="Various Artists"), _album("604", 4, compilation=True),
                _album("605", 4, artist="群星"),
            )
        }
        self.calls: list[str] = []

    @property
    def songs(self) -> dict[str, dict[str, Any]]:
        return {s["id"]: s for a in self.albums.values() for s in a["relationships"]["tracks"]["data"]}

    def get_json(self, path: str, _params: dict[str, Any] | None = None) -> dict[str, Any]:
        self.calls.append(path)
        kind, *rest = path.split("/")[4:]
        if kind == "charts":
            return {"results": {"songs": [{"data": [self.songs[i] for i in ("60101", "60201", "60102")]}]}}
        if kind == "artists":
            if len(rest) == 2 and rest[1] == "albums":
                return {"data": [self.albums["601"]]}
            if rest and rest[0] == "100":
                return {"data": [{"id": "100", "type": "artists", "attributes": {"name": "王力宏", "genreNames": ["Mandopop"], "artwork": {"url": ARTWORK.format("artist100")}}}]}
        found = {"songs": self.songs, "albums": self.albums}.get(kind, {}).get(rest[0] if rest else "")
        return {"data": [found]} if found else {}


class Gate:
    """Holds back the conversion to FLAC, and with it everything that ends in the library."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.open = threading.Event()
        self.reached = threading.Event()
        self.error: Exception | None = None
        convert = queue_module.transcode_or_remux

        def held(*args: Any, **kwargs: Any) -> Path:
            self.reached.set()
            assert self.open.wait(20)
            if self.error:
                raise self.error
            return convert(*args, **kwargs)

        monkeypatch.setattr(queue_module, "transcode_or_remux", held)


@pytest.fixture
def fast(env: Env, monkeypatch: pytest.MonkeyPatch) -> Env:  # noqa: F811
    """On-demand background work is on, but the queue does not run, so that queued jobs can be looked at."""
    catalog = Catalog()
    env.catalog = catalog  # type: ignore[attr-defined]
    env.rt.amp._get_json = catalog.get_json
    env.rt.ondemand.background = True
    monkeypatch.setattr(ondemand_module, "STREAM_CONFIRM_DELAY_SECS", 0.0)
    monkeypatch.setattr(ondemand_module, "ALBUM_COMPLETE_DWELL_SECS", 0.0)
    configure(env, ondemand_prefetch_count=0, ondemand_prefetch_album_first=False)
    return env


@pytest.fixture
def gate(fast: Env, monkeypatch: pytest.MonkeyPatch):
    held = Gate(monkeypatch)
    yield held
    held.open.set()


def configure(env: Env, **settings: Any) -> None:  # noqa: F811
    for name, value in settings.items():
        env.rt.db.set_setting(name, value)


def until(condition: Callable[[], Any], timeout: float = 15.0) -> Any:
    deadline = time.monotonic() + timeout
    while not (result := condition()):
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)
    return result


def settled(env: Env) -> None:  # noqa: F811
    """Wait for all follow-ups of the plays so far: they run one at a time, and so does prefetching."""
    env.rt.ondemand._followups.submit(lambda: None).result(20)
    assert env.rt.ondemand._prefetcher.wait_idle(20)
    until(lambda: not env.rt.ondemand._archives)


def jobs(env: Env, source: str = "") -> list[dict[str, Any]]:  # noqa: F811
    with env.rt.db.read() as conn:
        rows = conn.execute("SELECT * FROM jobs ORDER BY priority, created_at, rowid").fetchall()
    items = [{**dict(r), "payload": json.loads(r["payload_json"])} for r in rows]
    return [j for j in items if not source or j["payload"].get("source") == source]


def songs_of(items: list[dict[str, Any]]) -> list[str]:
    return [j["payload"]["apple_song_id"] for j in items]


def set_quota(env: Env, remaining: int) -> None:  # noqa: F811
    account = env.rt.pool.list_accounts()[0]
    with env.rt.db.write() as conn:
        conn.execute("UPDATE accounts SET daily_limit = 500, daily_used = ?, daily_reset_date = ? WHERE id = ?", (500 - remaining, time.strftime("%Y-%m-%d"), account["id"]))


def open_album(env: Env, album: str = "601", who: str = "admin") -> None:  # noqa: F811
    env.call("getAlbum", who, id=f"am-album-us-{album}")


def play(env: Env, song: str, who: str = "admin", **kwargs: Any) -> Any:  # noqa: F811
    resp = env.raw("stream", who, id=song if song.startswith("trk_") else f"am-song-{song}", **kwargs)
    assert resp.status_code in (200, 206) and resp.headers["content-type"].startswith("audio/"), resp.text[:300]
    return resp


# ---- 1. Playing before archiving --------------------------------------------


def test_song_plays_while_it_is_being_archived(fast: Env, gate: Gate, audio_sources: dict[str, Path]) -> None:  # noqa: F811
    original = audio_sources["alac"].read_bytes()
    with ThreadPoolExecutor(3) as pool:  # a player opening several ranges at once
        results = list(pool.map(lambda h: play(fast, "60101", headers={**IPHONE, **h}), ({"Range": "bytes=0-1"}, {"Range": "bytes=100-299"}, {"Range": "bytes=0-"})))
    probe, middle, everything = results
    assert (probe.status_code, probe.content, probe.headers["content-type"]) == (206, original[:2], "audio/mp4")
    assert (middle.content, middle.headers["content-range"]) == (original[100:300], f"bytes 100-299/{len(original)}")
    assert everything.content == original
    assert gate.reached.wait(5) and not gate.open.is_set()
    assert play(fast, "60101").content == original  # no Range at all: 200 with the whole file
    assert [j["status"] for j in jobs(fast)] == ["running"]
    with fast.rt.db.read() as conn:
        assert not conn.execute("SELECT 1 FROM tracks WHERE apple_song_id = '60101'").fetchone()

    # Another recording ID with the same ISRC, and the WebUI, get the same download.
    twin = _song("77001", "别的版本", "王力宏", isrc="TW0000060101")
    fast.catalog.albums["601"]["relationships"]["tracks"]["data"].append(twin)  # type: ignore[attr-defined]
    assert play(fast, "77001").content == original
    web = fast.web(ADMIN)
    assert web.get("/api/apple/stream/60101", headers={"Range": "bytes=0-9"}).content == original[:10]
    assert len(fast.downloads) == 1

    # Explicit transcodes work from the original, too.
    mp3 = play(fast, "60101", format="mp3", maxBitRate=128)
    assert mp3.headers["content-type"] == "audio/mpeg" and mp3.content
    tail = play(fast, "60101", timeOffset=2)
    pcm = subprocess.run(["ffmpeg", "-v", "error", "-i", "-", "-f", "s16le", "-ac", "1", "-"], input=tail.content, capture_output=True).stdout
    assert len(pcm) / 2 / 44100 == pytest.approx(1.0, abs=0.1)

    gate.open.set()
    settled(fast)
    job = jobs(fast)[0]
    assert (job["status"], job["kind"], job["payload"]["source"]) == ("succeeded", "ondemand", "ondemand")
    with fast.rt.db.read() as conn:
        row = dict(conn.execute("SELECT * FROM tracks WHERE apple_song_id = '60101'").fetchone())
    path = fast.rt.cfg.music_dir / row["file_path"]
    tags = FLAC(path)
    assert path.suffix == ".flac" and tags.pictures and "对这个世界" in tags["lyrics"][0]
    assert row["has_cover"] and row["has_embedded_lyrics"] == 1
    assert fast.rt.pool.list_accounts()[0]["daily_used"] == 1


def test_a_started_playback_keeps_its_bytes_and_new_ones_get_the_library_file(fast: Env, gate: Gate, audio_sources: dict[str, Path]) -> None:  # noqa: F811
    original = audio_sources["alac"].read_bytes()
    first = play(fast, "60101", headers={**IPHONE, "Range": "bytes=0-1"})
    gate.open.set()
    settled(fast)
    library = next(fast.rt.cfg.music_dir.rglob("*专辑601 第1首.flac")).read_bytes()

    # The FLAC file has other bytes: mixing both would break the player. HEAD must agree with the ranges as well.
    seek = play(fast, "60101", headers={**IPHONE, "Range": "bytes=5000-5999"})
    assert seek.content == original[5000:6000] and seek.headers["cache-control"] == "no-store"
    params = {"u": "admin", "p": fast.password("admin"), "c": "Arpeggi", "id": "am-song-60101"}
    head = fast.client.head("/rest/stream", params=params, headers=IPHONE)
    assert (head.headers["content-length"], head.headers["content-type"]) == (str(len(original)), "audio/mp4")

    other = play(fast, "60101", headers={"User-Agent": "Mac", "Range": "bytes=0-99"})
    assert other.content == library[:100] and other.headers["content-type"] == "audio/flac"
    # A range of the original must never be continued with the library file.
    stale = play(fast, "60101", headers={"User-Agent": "Mac", "Range": "bytes=50-99", "If-Range": first.headers["etag"]})
    assert stale.status_code == 200 and stale.content == library

    assert play(fast, "60101", headers=IPHONE).content == library  # started over ...
    assert play(fast, "60101", headers={**IPHONE, "Range": "bytes=100-199"}).content == library[100:200]  # ... and stays there
    assert len(fast.downloads) == 1


def test_streams_are_removed_only_after_the_grace_period(fast: Env, gate: Gate, monkeypatch: pytest.MonkeyPatch) -> None:
    play(fast, "60101", headers={**IPHONE, "Range": "bytes=0-1"})
    streams = fast.rt.ondemand.streams
    stream = streams.find([("id", "60101")])
    assert stream and stream.path.stat().st_mode & 0o222 == 0
    clock = time.monotonic()
    monkeypatch.setattr(faststream.time, "monotonic", lambda: clock + 100_000)
    streams.sweep()
    assert stream.path.exists()  # never while it is being archived
    monkeypatch.undo()
    # undo() also lifted the gate's hook for later calls; the held conversion goes on once it is opened
    gate.open.set()
    until(lambda: stream.archived)
    for later, kept in ((faststream.RETAIN_SECS - 5, True), (faststream.RETAIN_SECS + 60, False)):
        base = stream.last_used
        monkeypatch.setattr(faststream.time, "monotonic", lambda: base + later)
        streams.sweep()
        assert stream.path.exists() is kept
        monkeypatch.undo()
    assert play(fast, "60101", headers={**IPHONE, "Range": "bytes=0-3"}).content == b"fLaC"

    leftover = streams.directory / "old.m4a"
    leftover.write_bytes(b"x")
    streams.open()  # as after a crash
    assert not leftover.exists()


def test_failed_archive_does_not_affect_playback(fast: Env, gate: Gate, audio_sources: dict[str, Path]) -> None:  # noqa: F811
    original = audio_sources["alac"].read_bytes()
    gate.error = RuntimeError("磁盘已满")
    web = fast.web(ADMIN)
    assert web.post("/api/apple/ondemand/60101").json()["archiving"] is True
    gate.open.set()
    settled(fast)
    job = jobs(fast)[0]
    assert job["status"] == "failed" and "磁盘已满" in job["error"]
    assert play(fast, "60101", headers={"Range": "bytes=10-19"}).content == original[10:20]
    assert web.get("/api/apple/ondemand/60101").json() == {"ok": True, "state": "failed", "track": None}
    assert len(fast.downloads) == 1

    gate.error = None  # the admin retries the job
    assert fast.rt.queue.retry_job(job["id"]) and fast.rt.queue.process_job(job["id"])["ok"]
    assert play(fast, "60101").content.startswith(b"fLaC")
    assert web.get("/api/apple/ondemand/60101").json()["state"] == "ready"


def test_webui_plays_before_archiving(fast: Env, gate: Gate, audio_sources: dict[str, Path]) -> None:  # noqa: F811
    web = fast.web(ADMIN)
    assert web.get("/api/apple/ondemand/60101").json()["state"] == "missing" and fast.downloads == []
    res = web.post("/api/apple/ondemand/60101?storefront=US&context=album").json()
    assert (res["archiving"], res["fetched"], res["stream_url"]) == (True, True, "/api/apple/stream/60101")
    track = res["track"]
    assert (track["id"], track["title"], track["codec"], track["quality_tier"]) == ("am-song-60101", "专辑601 第1首", "alac", "LOSSLESS")
    assert track["duration_ms"] == pytest.approx(3000, abs=50) and track["cover_url"].startswith("https://")
    assert web.get("/api/apple/ondemand/60101").json()["state"] == "archiving"

    assert web.get(res["stream_url"], headers={"Range": "bytes=0-"}).content == audio_sources["alac"].read_bytes()
    # Chrome and Firefox cannot decode ALAC.
    flac = web.get(res["stream_url"], params={"transcode": "flac"}, headers={"Range": "bytes=0-"})
    assert (flac.status_code, flac.headers["content-type"], flac.content[:4]) == (200, "audio/flac", b"fLaC")
    assert fast.web(MEMBER).get(res["stream_url"]).status_code == 403  # not in the library yet

    gate.open.set()
    ready = until(lambda: (r := web.get("/api/apple/ondemand/60101").json())["state"] == "ready" and r)
    assert ready["track"]["id"].startswith("trk_") and ready["track"]["codec"] == "flac"
    again = web.post("/api/apple/ondemand/60101").json()
    assert (again["track"], again["archiving"], again["fetched"]) == (ready["track"], False, False)
    assert again["stream_url"] == f"/api/stream/{ready['track']['id']}"
    ranged = web.get(res["stream_url"], params={"transcode": "flac"}, headers={"Range": "bytes=0-3"})
    assert (ranged.status_code, ranged.content) == (206, b"fLaC")
    assert fast.web(MEMBER).get(res["stream_url"]).status_code == 200
    assert len(fast.downloads) == 1


def test_alac_output_is_archived_directly(fast: Env) -> None:
    configure(fast, output_format="alac")
    assert play(fast, "60101").headers["cache-control"] != "no-store"
    assert jobs(fast)[0]["status"] == "succeeded" and not fast.rt.ondemand.streams._streams


# ---- 1b. Jobs of the queue for the same song --------------------------------


def test_playing_a_song_takes_over_its_queued_job(fast: Env) -> None:
    album = fast.rt.amp.cached_album("601", "US", "zh-Hans-CN")["tracks"]
    job_id = fast.rt.queue.enqueue_batch([{**album[0], "source": "album_autocomplete"}], priority=200)["job_ids"][0]
    play(fast, "60101")
    settled(fast)
    assert [(j["id"], j["status"], j["priority"]) for j in jobs(fast)] == [(job_id, "succeeded", 0)]
    assert fast.rt.queue._claim_queued(job_id) is False
    assert len(fast.downloads) == 1


def test_playing_a_song_the_queue_is_downloading(fast: Env, gate: Gate) -> None:
    release = threading.Event()
    fast.before_download = lambda: release.wait(10)
    song = fast.rt.amp.lookup_song("60101", "US", "zh-Hans-CN")
    job_id = fast.rt.queue.enqueue_batch([song])["job_ids"][0]
    assert fast.rt.queue._claim_queued(job_id)
    with ThreadPoolExecutor(2) as pool:
        worker = pool.submit(fast.rt.queue.process_job, job_id)
        until(lambda: fast.downloads)
        player = pool.submit(play, fast, "60101")
        until(lambda: fast.rt.ondemand._wanted)
        release.set()
        assert player.result(10).headers["content-type"] == "audio/mp4"  # before the queue has archived it
        gate.open.set()
        assert worker.result(10)["ok"]
    assert len(fast.downloads) == 1 and len(jobs(fast)) == 1
    until(lambda: play(fast, "60101").content.startswith(b"fLaC"))


def test_queue_deduplicates_and_orders_by_priority(fast: Env) -> None:
    queue = fast.rt.queue
    a, b, c = fast.rt.amp.cached_album("601", "US", "zh-Hans-CN")["tracks"][:3]
    low = queue.enqueue_batch([{**s, "source": "album_autocomplete"} for s in (a, b)], priority=200)
    assert low["queued"] == 2
    assert queue.enqueue_batch([{**a, "apple_song_id": "1", "source": "album_autocomplete"}, c, c], priority=200) == {
        "queued": 1, "skipped": 2, "job_ids": [jobs(fast)[2]["id"]],
    }
    # Asking for a song explicitly lifts it out of the automatic jobs instead of queueing it twice.
    assert queue.enqueue_batch([b])["skipped"] == 1
    assert [(songs_of([j])[0], j["priority"], j["payload"]["source"]) for j in jobs(fast)[:2]] == [("60102", 100, ""), ("60101", 200, "album_autocomplete")]

    # A second job for a recording waits for the first (e.g. a retried one), and ends as a duplicate.
    now = int(time.time())
    with fast.rt.db.write() as conn:
        conn.execute("INSERT INTO jobs (id, status, payload_json, created_at, updated_at) VALUES ('dup', 'queued', ?, ?, ?)", (json.dumps(b), now, now))
        conn.execute("UPDATE jobs SET status = 'running' WHERE id = ?", (low["job_ids"][1],))
    assert queue._claim_queued("dup") is False
    assert next(j for j in jobs(fast) if j["id"] == "dup")["scheduled_at"] > now


def test_automatic_jobs_pause_at_the_quota_reserve(fast: Env) -> None:
    song, manual = fast.rt.amp.cached_album("601", "US", "zh-Hans-CN")["tracks"][:2]
    auto = fast.rt.queue.enqueue_batch([{**song, "source": "album_autocomplete"}], priority=200)["job_ids"][0]
    set_quota(fast, 49)
    assert fast.rt.queue._claim_queued(auto) is False
    assert next(j for j in jobs(fast) if j["id"] == auto)["scheduled_at"] > time.time() + 30
    assert fast.rt.queue._claim_queued(fast.rt.queue.enqueue_batch([manual])["job_ids"][0])  # downloads that were asked for go on
    set_quota(fast, 51)  # one job is running already
    assert fast.rt.queue._claim_queued(auto)


# ---- 1c. Conversion and cover ------------------------------------------------


def test_flac_uses_the_fastest_compression(tmp_path: Path, audio_sources: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    commands: list[list[str]] = []
    run = subprocess.run
    monkeypatch.setattr(audio.subprocess, "run", lambda cmd, **kw: commands.append(cmd) or run(cmd, **kw))
    out = audio.transcode_or_remux(audio_sources["alac"], tmp_path, output_format="flac", effective_quality="alac")
    assert commands[0][commands[0].index("-compression_level") + 1] == "0"

    def pcm(path: Path) -> bytes:
        return run(["ffmpeg", "-v", "error", "-i", str(path), "-f", "s16le", "-"], capture_output=True, check=True).stdout

    assert pcm(out) == pcm(audio_sources["alac"])


def test_cover_is_fetched_while_the_audio_downloads(fast: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    downloading, fetching = threading.Event(), threading.Event()

    def fetch_cover(_url: str) -> bytes:
        fetching.set()
        assert downloading.wait(5)
        return _jpeg((1, 2, 3))

    def before_download() -> None:
        downloading.set()
        assert fetching.wait(5)  # would time out if the cover came after the audio

    monkeypatch.setattr(fast.rt.amp, "fetch_cover", fetch_cover)
    fast.before_download = before_download
    play(fast, "60101")
    settled(fast)
    assert jobs(fast)[0]["status"] == "succeeded"
    assert until(lambda: not fast.rt.queue._cover_requests) is True


def test_cover_sources_keep_their_order(fast: Env) -> None:
    queue, own, online = fast.rt.queue, _jpeg((200, 0, 0)), _jpeg((0, 200, 0))
    fast.rt.amp.fetch_cover = lambda _url: online
    url = ARTWORK.format("x")
    assert queue._get_or_fetch_cover(url, own, queue._request_cover(url))[0] == own
    assert queue._get_or_fetch_cover(url + "2", b"broken", queue._request_cover(url + "2"))[0] == online

    def fail(_url: str) -> bytes:
        raise OSError("unreachable")

    fast.rt.amp.fetch_cover = fail
    assert queue._get_or_fetch_cover(url + "3", b"", queue._request_cover(url + "3")) == (b"", "image/jpeg")


# ---- 2. Prefetching ----------------------------------------------------------


@pytest.mark.parametrize("source", ["album", "chart", "webui"])
def test_next_song_of_the_list_is_prefetched(fast: Env, source: str) -> None:
    configure(fast, ondemand_prefetch_count=1)
    expected = ["60102"]
    if source == "album":
        open_album(fast)
    elif source == "chart":
        fast.call("getPlaylist", id="am-chart-top-us")
        expected = ["60201"]
    else:
        body = {"kind": "playlist", "key": "x", "storefront": "US", "songs": [{"id": f"am-song-{i}"} for i in ("60101", "60102", "60103")]}
        assert fast.web(ADMIN).post("/api/me/play-context", json=body).status_code == 200
    for rng in ("bytes=0-1", "bytes=0-", "bytes=900-", "bytes=0-1"):  # one play, however many requests
        play(fast, "60101", headers={"Range": rng})
        settled(fast)
    ahead = jobs(fast, "prefetch")
    assert songs_of(ahead) == expected and ahead[0]["status"] == "succeeded" and ahead[0]["priority"] == 150
    downloads = len(fast.downloads)
    play(fast, expected[0])
    settled(fast)
    assert len(fast.downloads) == downloads + 1  # not itself, but the one after it
    assert len(jobs(fast, "prefetch")) == 2 and len(jobs(fast, "ondemand")) == 1


def test_prefetch_count_and_songs_in_the_library(fast: Env) -> None:
    play(fast, "60102")
    settled(fast)
    configure(fast, ondemand_prefetch_count=2)
    open_album(fast)
    play(fast, "60101")
    settled(fast)
    assert songs_of(jobs(fast, "prefetch")) == ["60103", "60104"]


@pytest.mark.parametrize("reason", ["off", "quota", "permission", "no context"])
def test_prefetch_guards(fast: Env, reason: str) -> None:
    configure(fast, ondemand_prefetch_count=0 if reason == "off" else 1)
    who = "family" if reason == "permission" else "admin"
    play(fast, "60101")  # so that a member without permission has a library track to play
    settled(fast)
    if reason == "quota":
        set_quota(fast, 49)
    if reason != "no context":
        open_album(fast, who=who)
    fast.rt.ondemand._plays = RecentKeys(600)
    play(fast, "60101", who)
    settled(fast)
    assert jobs(fast, "prefetch") == [] and len(fast.downloads) == 1
    if reason == "quota":
        set_quota(fast, 50)
        fast.rt.ondemand._plays = RecentKeys(600)
        play(fast, "60101")
        settled(fast)
        assert songs_of(jobs(fast, "prefetch")) == ["60102"]


def test_playing_a_song_that_is_being_prefetched_joins_in(fast: Env) -> None:
    configure(fast, ondemand_prefetch_count=1)
    play(fast, "60101")
    settled(fast)
    release = threading.Event()
    fast.before_download = lambda: release.wait(10)
    open_album(fast)
    play(fast, "60101")
    until(lambda: len(fast.downloads) == 2)
    # All slots are taken by other players; the prefetch neither needs one nor blocks who joins it.
    slots = [fast.rt.ondemand._slots.acquire(timeout=1) for _ in range(3)]
    with ThreadPoolExecutor(1) as pool:
        joined = pool.submit(play, fast, "60102")
        time.sleep(0.2)
        assert not joined.done()
        release.set()
        assert joined.result(10).status_code == 200
    for _ in slots:
        fast.rt.ondemand._slots.release()
    settled(fast)
    assert len([d for d in fast.downloads if "i=60102" in d]) == 1


# ---- 3. Completing albums ----------------------------------------------------


def autocompleted(env: Env) -> list[str]:  # noqa: F811
    settled(env)
    return songs_of(jobs(env, "album_autocomplete"))


def test_album_is_completed_from_the_next_song_on(fast: Env) -> None:
    configure(fast, auto_complete_album_mode="album_only")
    open_album(fast)
    play(fast, "60103")
    assert autocompleted(fast) == ["60104", "60105", "60101", "60102"]
    assert {(j["priority"], j["status"]) for j in jobs(fast, "album_autocomplete")} == {(200, "queued")}

    # Once per album for a while, even if the jobs are gone.
    with fast.rt.db.write() as conn:
        conn.execute("DELETE FROM jobs")
    fast.rt.ondemand._plays = RecentKeys(600)
    play(fast, "60103")
    assert autocompleted(fast) == []


@pytest.mark.parametrize(
    ("mode", "context", "who", "count"),
    [
        ("off", "album", "admin", 0), ("album_only", "album", "admin", 4), ("album_only", "chart", "admin", 0),
        ("album_only", "", "admin", 0), ("all", "chart", "admin", 4), ("all", "", "admin", 4), ("all", "album", "family", 0),
    ],
)
def test_album_completion_modes(fast: Env, mode: str, context: str, who: str, count: int) -> None:
    configure(fast, auto_complete_album_mode=mode)
    fast.allow_member()
    if context == "album":
        open_album(fast, who=who)
    elif context == "chart":
        fast.call("getPlaylist", who, id="am-chart-top-us")
    play(fast, "60101", who)
    assert len(autocompleted(fast)) == count


@pytest.mark.parametrize("context", ["album", "playlist", "search", ""])
def test_webui_states_the_context(fast: Env, context: str) -> None:
    configure(fast, auto_complete_album_mode="album_only")
    if context != "album":
        open_album(fast)  # an album opened earlier elsewhere does not matter if the WebUI knows better
    web = fast.web(ADMIN)
    assert web.post("/api/apple/ondemand/60101", params={"context": context}).status_code == 200
    assert len(autocompleted(fast)) == (4 if context in ("album", "") else 0)
    assert web.post("/api/apple/ondemand/60101", params={"context": "x"}).status_code == 422


@pytest.mark.parametrize("local_page", ["subsonic", "webui"])
def test_library_track_on_an_album_page_completes_the_album(fast: Env, local_page: str) -> None:
    play(fast, "60102")
    settled(fast)
    configure(fast, auto_complete_album_mode="all")
    with fast.rt.db.read() as conn:
        track = conn.execute("SELECT id FROM tracks WHERE apple_song_id = '60102'").fetchone()["id"]
    play(fast, track)  # just a library track
    fast.web(ADMIN).get(f"/api/stream/{track}?context=playlist")
    assert autocompleted(fast) == []
    if local_page == "subsonic":
        fast.call("getAlbum", id=fast.call("getSong", id=track)["song"]["albumId"])
        play(fast, track)
    else:
        assert fast.web(ADMIN).get(f"/api/stream/{track}?context=album").status_code == 200
    assert autocompleted(fast) == ["60103", "60104", "60105", "60101"]


@pytest.mark.parametrize("album", ["602", "603", "604", "605"])
def test_large_albums_and_compilations_are_not_completed(fast: Env, album: str) -> None:
    configure(fast, auto_complete_album_mode="all")
    open_album(fast, album)
    play(fast, f"{album}01")
    assert autocompleted(fast) == []
    if album == "602":  # 25 songs
        configure(fast, auto_complete_album_max_tracks=25)
        fast.rt.ondemand._plays = RecentKeys(600)
        play(fast, "60201")
        assert len(autocompleted(fast)) == 24


def test_album_completion_respects_quota_and_existing_songs(fast: Env) -> None:
    configure(fast, auto_complete_album_mode="album_only")
    play(fast, "60104")
    settled(fast)
    fast.rt.queue.enqueue_batch([fast.rt.amp.lookup_song("60102", "US", "zh-Hans-CN")])
    open_album(fast)
    set_quota(fast, 50)  # playing 60101 leaves 49
    play(fast, "60101")
    assert autocompleted(fast) == []
    set_quota(fast, 50)
    fast.rt.ondemand._plays = RecentKeys(600)
    play(fast, "60101")
    assert autocompleted(fast) == ["60103", "60105"]


def test_various_artists_names() -> None:
    assert all(map(is_various_artists, ("Various Artists", "群星", "華語群星", "V.A.", "合辑", "various artists")))
    assert not any(map(is_various_artists, ("王力宏", "Vanness", "Eva", "")))


def test_play_contexts_are_bounded_and_expire(monkeypatch: pytest.MonkeyPatch) -> None:
    contexts = PlayContexts()
    for n in range(250):
        contexts.remember("u1", "album", f"a{n}", [{"id": f"am-song-{n}"}, {"id": "am-song-999"}])
    assert contexts.find("u1", ["am-song-10"]) is None and contexts.find("u2", ["am-song-240"]) is None
    found = contexts.find("u1", ["am-song-240"])
    assert found and found[0].key == "a240" and found[1] == 0
    assert contexts.find("u1", ["am-song-999"])[0].key == "a240"  # type: ignore[index]  # the list last played from
    now = time.monotonic()
    monkeypatch.setattr("backend.pipeline.playcontext.time.monotonic", lambda: now + 1801)
    assert contexts.find("u1", ["am-song-240"]) is None


# ---- 4. Settings and the whole thing with a running queue --------------------


def test_settings_are_validated_and_stored(env: Env) -> None:  # noqa: F811
    web = env.web(ADMIN)
    initial = web.get("/api/settings").json()["settings"]
    assert [initial[k] for k in SETTINGS] == [1, True, "off", 20, 50]
    for bad in (
        {"ondemand_prefetch_count": 3}, {"ondemand_prefetch_count": -1}, {"auto_complete_album_mode": "always"},
        {"auto_complete_album_max_tracks": 0}, {"auto_complete_album_max_tracks": 51}, {"auto_quota_reserve": -1}, {"auto_quota_reserve": 401},
    ):
        resp = web.patch("/api/settings", json={"concurrency": 1, "auto_quota_reserve": 60, **bad})
        assert resp.status_code == 400 and resp.json()["detail"], bad
    assert web.get("/api/settings").json()["settings"] == initial  # nothing is stored from a rejected request
    wanted = dict(zip(SETTINGS, (0, False, "album_only", 50, 0)))
    saved = web.patch("/api/settings", json=wanted).json()["settings"]
    assert saved == {**initial, **wanted} == web.get("/api/settings").json()["settings"]
    assert env.web(MEMBER).patch("/api/settings", json=wanted).status_code == 403


def test_album_with_a_running_queue(fast: Env) -> None:
    configure(fast, ondemand_prefetch_count=1, auto_complete_album_mode="album_only")
    fast.rt.queue.start()
    try:
        open_album(fast)
        play(fast, "60101")
        until(lambda: len([j for j in jobs(fast) if j["status"] == "succeeded"]) == len(jobs(fast)) >= 5, 30)
    finally:
        fast.rt.queue.stop()
    assert len(fast.downloads) == 5 and len(set(fast.downloads)) == 5  # every song exactly once
    album = fast.call("search3", query="专辑601")["searchResult3"]["album"][0]
    assert album["songCount"] == 5


def test_lifespan_waits_for_archives_and_cleans_up(fast: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    held = Gate(monkeypatch)
    play(fast, "60101")
    assert held.reached.wait(5)
    threading.Timer(0.3, held.open.set).start()
    fast.rt.ondemand.stop()
    assert jobs(fast)[0]["status"] == "succeeded"
    assert list(fast.rt.ondemand.streams.directory.iterdir()) == []


def test_play_context_requires_login_and_valid_ids(fast: Env) -> None:
    body = {"kind": "album", "key": "x", "songs": [{"id": "am-song-1"}]}
    assert TestClient(fast.client.app).post("/api/me/play-context", json=body).status_code == 401
    web = fast.web(ADMIN)
    assert web.post("/api/me/play-context", json={**body, "songs": [{"id": "../x"}]}).status_code == 422
    assert web.post("/api/me/play-context", json={**body, "kind": "search"}).status_code == 422


# ---- 5. R1 review P2 hardening ----------------------------------------------


def test_failed_archive_is_downloaded_again_only_after_a_pause(
    fast: Env, gate: Gate, audio_sources: dict[str, Path], monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    original = audio_sources["alac"].read_bytes()
    gate.error = RuntimeError("磁盘已满")
    gate.open.set()
    web = fast.web(ADMIN)
    assert web.post("/api/apple/ondemand/60101").json()["archiving"] is True
    settled(fast)
    assert web.get("/api/apple/ondemand/60101").json()["state"] == "failed"

    # While the disk is still full, playing on works and costs no further download, whoever asks.
    for headers in ({}, {"Range": "bytes=0-"}, {**IPHONE, "Range": "bytes=0-1"}):
        assert original.startswith(play(fast, "60101", headers=headers).content)
    assert web.post("/api/apple/ondemand/60101").json()["stream_url"] == "/api/apple/stream/60101"
    assert len(fast.downloads) == 1

    # Later a new play tries again, although the failed stream was in use all the time.
    gate.error = None
    monkeypatch.setattr(faststream, "RETRY_SECS", 0.0)
    assert web.post("/api/apple/ondemand/60101").json()["ok"] is True
    settled(fast)
    assert web.get("/api/apple/ondemand/60101").json()["state"] == "ready"
    assert len(fast.downloads) == 2


def test_prefetch_takes_over_a_song_queued_by_album_completion(fast: Env) -> None:
    configure(fast, ondemand_prefetch_count=1, auto_complete_album_mode="album_only")
    open_album(fast)
    second = fast.rt.ondemand.lookup_song("60102")
    fast.rt.queue.enqueue_batch([{**second, "source": "album_autocomplete"}], user_id=fast.user("admin")["id"], priority=200)
    queued = next(j for j in jobs(fast) if j["payload"]["apple_song_id"] == "60102")

    play(fast, "60101")  # the queue itself does not run here, so only prefetching can download the next song
    settled(fast)
    assert fast.rt.ondemand.find_local({"apple_song_id": "60102"})
    assert [(j["id"], j["status"]) for j in jobs(fast) if j["payload"]["apple_song_id"] == "60102"] == [(queued["id"], "succeeded")]
    assert len(fast.downloads) == 2


def test_status_of_another_apple_id_that_waited_for_the_same_download(fast: Env, gate: Gate) -> None:  # noqa: F811
    twin = _song("77001", "别的版本", "王力宏", isrc="TW0000060101")
    fast.catalog.albums["601"]["relationships"]["tracks"]["data"].append(twin)  # type: ignore[attr-defined]
    downloading = threading.Event()
    fast.before_download = lambda: downloading.wait(20)  # type: ignore[method-assign]
    web = fast.web(ADMIN)
    fast.rt.queue.enqueue_batch([fast.rt.ondemand.lookup_song("60101")])
    with ThreadPoolExecutor(2) as pool:
        job = pool.submit(fast.rt.queue.process_job, jobs(fast)[0]["id"])
        until(lambda: fast.downloads)
        asked = pool.submit(web.post, "/api/apple/ondemand/77001")
        until(lambda: fast.rt.ondemand._wanted)  # nothing can be played yet, so the stream is not found by its ISRC
        downloading.set()
        assert asked.result(20).json()["archiving"] is True
        assert web.get("/api/apple/ondemand/77001").json()["state"] == "archiving"
        gate.open.set()
        assert job.result(20)["ok"]
    until(lambda: web.get("/api/apple/ondemand/77001").json()["state"] == "ready")
    assert len(fast.downloads) == 1


# ---- 6. Preparing track 1 when opening an album -----------------------------


def _add_albums(env: Env, count: int, start: int = 800) -> list[str]:
    ids: list[str] = []
    for i in range(count):
        aid = str(start + i)
        env.catalog.albums[aid] = _album(aid, 3)  # type: ignore[attr-defined]
        ids.append(aid)
    return ids


def test_open_album_prepares_only_first_song_subsonic_and_webui(fast: Env) -> None:
    configure(fast, ondemand_prefetch_album_first=True)
    open_album(fast, "601")
    settled(fast)
    opened = jobs(fast, "album_open")
    assert songs_of(opened) == ["60101"]
    assert (opened[0]["status"], opened[0]["priority"]) == ("succeeded", 175)
    assert len(fast.downloads) == 1

    # Opening the same album repeatedly in a short window does not trigger again.
    for _ in range(3):
        open_album(fast, "601")
    settled(fast)
    assert len(fast.downloads) == 1

    # WebUI opening an online album detail via /api/me/play-context (with explicit prepare_first=True) prepares only track 1.
    body = {
        "kind": "album",
        "key": "US-602",
        "album_id": "602",
        "storefront": "US",
        "prepare_first": True,
        "songs": [{"id": f"am-song-{i}"} for i in ("60201", "60202", "60203")],
    }
    assert fast.web(ADMIN).post("/api/me/play-context", json=body).status_code == 200
    settled(fast)
    assert songs_of(jobs(fast, "album_open")) == ["60101", "60201"]
    assert len(fast.downloads) == 2

    # Omitting prepare_first (e.g. stale cached WebUI sending play-context on play) defaults to False and does not prepare track 1.
    legacy_body = {
        "kind": "album",
        "key": "US-603",
        "album_id": "603",
        "storefront": "US",
        "songs": [{"id": f"am-song-{i}"} for i in ("60301", "60302")],
    }
    assert fast.web(ADMIN).post("/api/me/play-context", json=legacy_body).status_code == 200
    settled(fast)
    assert songs_of(jobs(fast, "album_open")) == ["60101", "60201"]

    # Explicit prepare_first=False (used when WebUI clicks play on another song) also does not trigger track 1.
    body2 = {
        "kind": "album",
        "key": "US-604",
        "album_id": "604",
        "storefront": "US",
        "prepare_first": False,
        "songs": [{"id": f"am-song-{i}"} for i in ("60401", "60402")],
    }
    assert fast.web(ADMIN).post("/api/me/play-context", json=body2).status_code == 200
    settled(fast)
    assert songs_of(jobs(fast, "album_open")) == ["60101", "60201"]


def test_open_album_picks_track_one_by_disc_and_track_order(fast: Env) -> None:
    configure(fast, ondemand_prefetch_album_first=True)
    # Deliberately reverse track order in catalog response so track 1 is not at index 0.
    fast.catalog.albums["601"]["relationships"]["tracks"]["data"].reverse()  # type: ignore[attr-defined]
    open_album(fast, "601")
    settled(fast)
    assert songs_of(jobs(fast, "album_open")) == ["60101"]


def test_open_album_skips_when_first_song_in_library_streaming_or_active_without_falling_through(
    fast: Env, gate: Gate
) -> None:
    # Case 1: Track 1 is already in library -> do nothing, do NOT fall through to track 2.
    play(fast, "60101")
    gate.open.set()
    settled(fast)
    configure(fast, ondemand_prefetch_album_first=True)
    open_album(fast, "601")
    settled(fast)
    assert jobs(fast, "album_open") == [] and len(fast.downloads) == 1

    # Case 2: Track 1 is currently streaming (archiving in FastStream) -> do nothing, no fallthrough.
    gate.open.clear()
    play(fast, "60201", headers={**IPHONE, "Range": "bytes=0-1"})
    assert gate.reached.wait(5)
    open_album(fast, "602")
    assert fast.rt.ondemand._prefetcher.wait_idle(10)
    assert jobs(fast, "album_open") == []
    gate.open.set()
    settled(fast)

    # Case 3: Track 1 already has an active job in queue -> do nothing, no fallthrough.
    song_60301 = fast.rt.ondemand.lookup_song("60301", "US")
    fast.rt.queue.enqueue_batch([song_60301], user_id=fast.user("admin")["id"])
    open_album(fast, "603")
    settled(fast)
    assert jobs(fast, "album_open") == []


def test_open_20_albums_rapidly_downloads_at_most_first_and_last(fast: Env) -> None:
    configure(fast, ondemand_prefetch_album_first=True)
    aids = _add_albums(fast, 20, start=800)

    first_started = threading.Event()
    release_first = threading.Event()
    calls = 0

    def before_download() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            first_started.set()
            assert release_first.wait(15)

    fast.before_download = before_download  # type: ignore[method-assign]
    open_album(fast, aids[0])
    assert first_started.wait(10)

    # While album 1 is downloading, rapidly open albums 2..20: latest must replace waiting.
    for aid in aids[1:]:
        open_album(fast, aid)

    release_first.set()
    settled(fast)

    downloaded_songs = songs_of(jobs(fast, "album_open"))
    assert len(downloaded_songs) <= 2
    assert downloaded_songs == [f"{aids[0]}01", f"{aids[-1]}01"]
    assert len(fast.downloads) == 2


def test_playing_track_one_while_album_open_preparing_downloads_only_once(fast: Env) -> None:
    configure(fast, ondemand_prefetch_album_first=True)
    started = threading.Event()
    release = threading.Event()

    def before_download() -> None:
        started.set()
        assert release.wait(15)

    fast.before_download = before_download  # type: ignore[method-assign]
    open_album(fast, "601")
    assert started.wait(10)

    # Occupy all ondemand slots to verify album_open neither took a slot nor blocks joining it.
    slots = [fast.rt.ondemand._slots.acquire(timeout=1) for _ in range(3)]
    with ThreadPoolExecutor(1) as pool:
        try:
            playing = pool.submit(play, fast, "60101")
            time.sleep(0.15)
            assert not playing.done()
            release.set()
            resp = playing.result(5)
            assert resp.status_code == 200
        finally:
            release.set()
            for _ in slots:
                fast.rt.ondemand._slots.release()

    settled(fast)
    assert len([d for d in fast.downloads if "i=60101" in d]) == 1
    assert len(jobs(fast)) == 1


@pytest.mark.parametrize("reason", ["off", "quota", "permission", "api_token", "head"])
def test_open_album_guards(fast: Env, reason: str) -> None:
    configure(fast, ondemand_prefetch_album_first=(reason != "off"))
    if reason == "quota":
        set_quota(fast, 49)
        open_album(fast, "601")
    elif reason == "permission":
        open_album(fast, "601", who="family")
    elif reason == "api_token":
        _, raw_rw = fast.rt.auth.create_api_token("bot-rw", created_by_user_id=fast.user("admin")["id"], scope="library_write")
        body = {
            "kind": "album",
            "key": "US-601",
            "album_id": "601",
            "storefront": "US",
            "prepare_first": True,
            "songs": [{"id": "am-song-60101"}],
        }
        resp = fast.client.post("/api/me/play-context", json=body, headers={"Authorization": f"Bearer {raw_rw}"})
        assert resp.status_code == 200
    elif reason == "head":
        params = {"u": "admin", "p": fast.password("admin"), "v": "1.16.1", "c": "test", "f": "json", "id": "am-album-us-601"}
        resp = fast.client.head("/rest/getAlbum", params=params)
        assert resp.status_code == 200
    else:
        open_album(fast, "601")
    settled(fast)
    assert jobs(fast, "album_open") == [] and fast.downloads == []

    # After raising quota back to reserve, reopening succeeds (failed quota check did not poison dedupe).
    if reason == "quota":
        set_quota(fast, 50)
        open_album(fast, "601")
        settled(fast)
        assert songs_of(jobs(fast, "album_open")) == ["60101"]


def test_open_album_rechecks_quota_before_starting_waiting_download(fast: Env) -> None:
    configure(fast, ondemand_prefetch_album_first=True)
    set_quota(fast, 50)  # exactly enough for 1 song; after 1st download remaining becomes 49 (< 50 reserve)
    started = threading.Event()
    release = threading.Event()
    first = True

    def before_download() -> None:
        nonlocal first
        if first:
            first = False
            started.set()
            assert release.wait(15)

    fast.before_download = before_download  # type: ignore[method-assign]
    open_album(fast, "601")
    assert started.wait(10)
    open_album(fast, "602")  # queued as waiting while quota is still 50
    release.set()
    settled(fast)
    assert songs_of(jobs(fast, "album_open")) == ["60101"]


def test_open_album_failure_does_not_retry_on_repeated_opens(fast: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    configure(fast, ondemand_prefetch_album_first=True)
    attempts: list[str] = []
    from backend.apple.hiro_runner import HiroError

    def failing_download(url: str, *args: Any, **kwargs: Any) -> Any:
        attempts.append(url)
        raise HiroError("模拟下载失败")

    monkeypatch.setattr(fast.rt.hiro, "download_track", failing_download)
    open_album(fast, "601")
    settled(fast)
    assert len(attempts) == 1
    assert [j["status"] for j in jobs(fast, "album_open")] == ["failed"]

    # Repeatedly opening the same album (via Subsonic and WebUI) must NOT retry.
    for _ in range(4):
        open_album(fast, "601")
    body = {
        "kind": "album",
        "key": "US-601",
        "album_id": "601",
        "storefront": "US",
        "prepare_first": True,
        "songs": [{"id": "am-song-60101"}],
    }
    assert fast.web(ADMIN).post("/api/me/play-context", json=body).status_code == 200
    settled(fast)
    assert len(attempts) == 1


def test_open_album_does_not_trigger_prefetch_autocomplete_or_play_history(fast: Env) -> None:
    configure(fast, ondemand_prefetch_album_first=True, ondemand_prefetch_count=2, auto_complete_album_mode="all")
    open_album(fast, "601")
    settled(fast)
    assert songs_of(jobs(fast, "album_open")) == ["60101"]
    assert jobs(fast, "prefetch") == []
    assert jobs(fast, "album_autocomplete") == []
    with fast.rt.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM user_play_history").fetchone()[0] == 0


def test_non_album_endpoints_never_trigger_album_open(fast: Env) -> None:
    configure(fast, ondemand_prefetch_album_first=True)
    # 1. Chart / virtual playlist via Subsonic
    fast.call("getPlaylist", id="am-chart-top-us")
    # 2. Playlist via WebUI play-context
    pl_body = {"kind": "playlist", "key": "pl1", "storefront": "US", "songs": [{"id": "am-song-60101"}, {"id": "am-song-60102"}]}
    assert fast.web(ADMIN).post("/api/me/play-context", json=pl_body).status_code == 200
    # 3. getAlbumInfo2 and getAlbumInfo
    fast.call("getAlbumInfo2", id="am-album-us-601")
    fast.call("getAlbumInfo", id="am-album-us-601")
    # 4. Artist page
    fast.call("getArtist", id="am-artist-us-100")
    # 5. Search
    fast.call("search3", query="专辑601")
    settled(fast)
    assert jobs(fast, "album_open") == [] and fast.downloads == []


def test_get_album_response_does_not_wait_for_download(fast: Env) -> None:
    configure(fast, ondemand_prefetch_album_first=True)
    started = threading.Event()
    release = threading.Event()

    def blocked_download() -> None:
        started.set()
        assert release.wait(15)

    fast.before_download = blocked_download  # type: ignore[method-assign]
    t0 = time.monotonic()
    resp = fast.call("getAlbum", id="am-album-us-601")
    elapsed = time.monotonic() - t0
    assert resp["album"]["id"] == "am-album-us-601"
    assert elapsed < 2.0  # returned immediately without waiting for release
    assert started.wait(5)
    assert not release.is_set()
    release.set()
    settled(fast)
    assert songs_of(jobs(fast, "album_open")) == ["60101"]


def test_next_song_prefetch_has_priority_over_album_open(fast: Env) -> None:
    configure(fast, ondemand_prefetch_album_first=True, ondemand_prefetch_count=1)
    # Pre-download 60101 so playing it triggers next-song prefetch for 60102 immediately without blocking on 60101.
    play(fast, "60101")
    settled(fast)

    order: list[str] = []
    first_started = threading.Event()
    release_first = threading.Event()
    orig_download = fast.rt.hiro.download_track

    def tracked_download(url: str, *args: Any, **kwargs: Any) -> Any:
        sid = url.split("i=")[-1]
        order.append(sid)
        if sid == "60201":
            first_started.set()
            assert release_first.wait(15)
        return orig_download(url, *args, **kwargs)

    fast.rt.hiro.download_track = tracked_download  # type: ignore[method-assign]
    # 1. Start album_open for 602 (occupies the single prefetch worker).
    open_album(fast, "602")
    assert first_started.wait(10)
    # 2. While 60201 is downloading, queue another album_open (60301) FIRST, then trigger next-song prefetch (60102).
    open_album(fast, "603")
    fast.rt.ondemand.contexts.remember(
        fast.user("admin")["id"], "album", "am-album-us-601", [{"id": "am-song-60101"}, {"id": "am-song-60102"}], album_id="601", storefront="US"
    )
    fast.rt.ondemand._plays = RecentKeys(600)
    play(fast, "60101")
    fast.rt.ondemand._followups.submit(lambda: None).result(10)

    # 3. Release 60201 -> prefetch (60102) MUST run before waiting album_open (60301).
    release_first.set()
    settled(fast)
    assert order == ["60201", "60102", "60301"]


def test_job_result_records_playable_secs(fast: Env, gate: Gate) -> None:
    # FLAC + FastStream: playable_secs is recorded when FastStream is published, before slow archiving finishes.
    play(fast, "60101", headers={**IPHONE, "Range": "bytes=0-1"})
    assert gate.reached.wait(5)
    time.sleep(0.35)
    gate.open.set()
    settled(fast)
    flac_job = jobs(fast)[0]
    flac_res = json.loads(flac_job["result_json"])
    assert isinstance(flac_res["playable_secs"], float)
    assert isinstance(flac_res["elapsed_secs"], float)
    assert 0.1 <= flac_res["playable_secs"] < flac_res["elapsed_secs"]

    # ALAC output (no FastStream): playable_secs equals elapsed_secs.
    configure(fast, output_format="alac")
    play(fast, "60102")
    settled(fast)
    alac_job = next(j for j in jobs(fast) if j["payload"]["apple_song_id"] == "60102")
    alac_res = json.loads(alac_job["result_json"])
    assert isinstance(alac_res["playable_secs"], float)
    assert alac_res["playable_secs"] == alac_res["elapsed_secs"]


# ---- 7. Real playback confirmation (scrobble now-playing) & completion dwell ----


class _FakeTimer:
    """Deterministic stand-in for threading.Timer driven by _FakeTimerClock."""

    def __init__(
        self,
        clock: "_FakeTimerClock",
        interval: float,
        function: Callable[..., Any],
        args: tuple[Any, ...] | None = None,
        kwargs: dict[str, Any] | None = None,
    ) -> None:
        self._clock = clock
        self.interval = float(interval)
        self.function = function
        self.args = tuple(args or ())
        self.kwargs = dict(kwargs or {})
        self.daemon = False
        self.started = False
        self.cancelled = False
        self.fired = False
        self.deadline: float | None = None

    def start(self) -> None:
        with self._clock._lock:
            self.started = True
            self.deadline = self._clock.now + self.interval

    def cancel(self) -> None:
        with self._clock._lock:
            self.cancelled = True


class _FakeTimerClock:
    """Virtual clock for ondemand's threading.Timer so tests never race with real wall-clock load."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._lock = threading.Lock()
        self.now: float = 0.0
        self.timers: list[_FakeTimer] = []
        monkeypatch.setattr(ondemand_module.threading, "Timer", self._create)

    def _create(
        self,
        interval: float,
        function: Callable[..., Any],
        args: tuple[Any, ...] | None = None,
        kwargs: dict[str, Any] | None = None,
    ) -> _FakeTimer:
        timer = _FakeTimer(self, interval, function, args, kwargs)
        with self._lock:
            self.timers.append(timer)
        return timer

    def started_timers(self) -> list[_FakeTimer]:
        with self._lock:
            return [t for t in self.timers if t.started]

    def advance(self, delta: float) -> int:
        target = self.now + float(delta)
        fired = 0
        while True:
            due: _FakeTimer | None = None
            with self._lock:
                candidates = [
                    t
                    for t in self.timers
                    if t.started and not t.cancelled and not t.fired and t.deadline is not None and t.deadline <= target
                ]
                if candidates:
                    due = min(candidates, key=lambda t: t.deadline or 0.0)
                    due.fired = True
                    self.now = max(self.now, due.deadline or self.now)
                else:
                    self.now = max(self.now, target)
            if due is None:
                break
            due.function(*due.args, **due.kwargs)
            fired += 1
        return fired


def scrobble_now_playing(env: Env, song: str | list[str], who: str = "admin", client: str = "Arpeggi") -> dict[str, Any]:
    ids = [song] if isinstance(song, str) else song
    formatted = [s if s.startswith(("trk_", "am-song-")) else f"am-song-{s}" for s in ids]
    return env.call("scrobble", who, id=formatted, submission="false", c=client)


def test_scrobbling_client_ignores_ahead_stream_preloads(fast: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """Log replay: after client is known to scrobble, 1 real play + 5 stream-only preloads only trigger song 1."""
    clock = _FakeTimerClock(monkeypatch)
    monkeypatch.setattr(ondemand_module, "STREAM_CONFIRM_DELAY_SECS", 0.15)
    monkeypatch.setattr(ondemand_module, "ALBUM_COMPLETE_DWELL_SECS", 0.15)
    configure(fast, ondemand_prefetch_count=1, auto_complete_album_mode="all")

    aids = _add_albums(fast, 6, start=900)
    # Each album has tracks 01, 02, 03; put [90001, 90002, 90101, 90102, ...] in playlist so every track 01 has an unstreamed next song 02.
    playlist_songs = [{"id": f"am-song-{a}0{n}"} for a in aids for n in (1, 2)]
    fast.rt.ondemand.contexts.remember(fast.user("admin")["id"], "playlist", "pl-log", playlist_songs, storefront="US")

    # Song 1: stream + scrobble(submission=false)
    play(fast, f"{aids[0]}01", c="Arpeggi")
    scrobble_now_playing(fast, f"{aids[0]}01", client="Arpeggi")
    fast.rt.ondemand._followups.submit(lambda: None).result(10)
    timers_after_song1 = len(clock.timers)

    # Now Arpeggi preloads 5 more songs via /rest/stream WITHOUT sending scrobble?submission=false.
    for aid in aids[1:]:
        play(fast, f"{aid}01", c="Arpeggi")
    assert len(clock.timers) == timers_after_song1  # known scrobbling client creates no new stream timers

    clock.advance(0.35)
    settled(fast)

    # Next-song prefetch triggered ONLY for song 1 (90001 -> 90002), not for 90101..90501.
    assert songs_of(jobs(fast, "prefetch")) == [f"{aids[0]}02"]
    # Album completion triggered ONLY for album 900 (90003; 90002 already prefetched), NOT for albums 901..905.
    completed = songs_of(jobs(fast, "album_autocomplete"))
    assert completed and all(s.startswith(aids[0]) for s in completed)


def test_first_time_client_scrobble_after_stream_cancels_pending_stream_timers(
    fast: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """First-time client: stream arrives first (+ 5 preloads), scrobble arrives later -> only song 1 fires once."""
    clock = _FakeTimerClock(monkeypatch)
    monkeypatch.setattr(ondemand_module, "STREAM_CONFIRM_DELAY_SECS", 0.4)
    monkeypatch.setattr(ondemand_module, "ALBUM_COMPLETE_DWELL_SECS", 0.15)
    configure(fast, ondemand_prefetch_count=1, auto_complete_album_mode="all")

    aids = _add_albums(fast, 6, start=910)
    playlist_songs = [{"id": f"am-song-{a}0{n}"} for a in aids for n in (1, 2)]
    fast.rt.ondemand.contexts.remember(fast.user("admin")["id"], "playlist", "pl-first", playlist_songs, storefront="US")

    client_key = (fast.user("admin")["id"], "subsonic:newarpeggi")

    # Client has NEVER been seen before: stream song 1 and 5 preloads before any scrobble arrives.
    for aid in aids:
        play(fast, f"{aid}01", c="NewArpeggi")
    pending_timers = list(fast.rt.ondemand._pending_streams[client_key])
    assert len(pending_timers) == 6
    assert all(t.started and not t.cancelled for t in pending_timers)

    # 0.1s later (before STREAM_CONFIRM_DELAY_SECS), now-playing arrives for song 1 only.
    assert clock.advance(0.1) == 0
    scrobble_now_playing(fast, f"{aids[0]}01", client="NewArpeggi")
    assert client_key in fast.rt.ondemand._scrobbling_clients
    assert client_key not in fast.rt.ondemand._pending_streams
    assert all(t.cancelled for t in pending_timers)
    fast.rt.ondemand._followups.submit(lambda: None).result(10)

    # Only song 1 scheduled a completion dwell timer.
    comp_timer = fast.rt.ondemand._pending_completions[client_key][1]
    assert comp_timer.started and not comp_timer.cancelled

    # Advance past both STREAM_CONFIRM_DELAY_SECS and ALBUM_COMPLETE_DWELL_SECS:
    # only song 1's completion timer fires; none of the 6 cancelled stream timers fire.
    assert clock.advance(0.55) == 1
    assert comp_timer.fired
    assert not any(t.fired for t in pending_timers)
    settled(fast)

    assert songs_of(jobs(fast, "prefetch")) == [f"{aids[0]}02"]
    completed = songs_of(jobs(fast, "album_autocomplete"))
    assert completed and all(s.startswith(aids[0]) for s in completed)
    assert len([j for j in jobs(fast, "prefetch") if j["payload"]["apple_song_id"] == f"{aids[0]}02"]) == 1


def test_non_scrobbling_client_still_triggers_prefetch_and_completion_after_delay(
    fast: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _FakeTimerClock(monkeypatch)
    monkeypatch.setattr(ondemand_module, "STREAM_CONFIRM_DELAY_SECS", 0.15)
    monkeypatch.setattr(ondemand_module, "ALBUM_COMPLETE_DWELL_SECS", 0.15)
    configure(fast, ondemand_prefetch_count=1, auto_complete_album_mode="album_only")

    open_album(fast, "601")
    play(fast, "60101", c="SilentPlayer")
    # Shortly after the stream, the delayed timer has not fired yet.
    assert clock.advance(0.1) == 0
    settled(fast)
    assert jobs(fast, "prefetch") == [] and jobs(fast, "album_autocomplete") == []

    # After STREAM_CONFIRM_DELAY_SECS the next song is prefetched; the album still waits for the dwell time.
    assert clock.advance(0.1) == 1
    settled(fast)
    assert songs_of(jobs(fast, "prefetch")) == ["60102"]
    assert jobs(fast, "album_autocomplete") == []

    # After ALBUM_COMPLETE_DWELL_SECS on top of that, the rest of the album follows.
    assert clock.advance(0.1) == 0
    assert clock.advance(0.1) == 1
    settled(fast)
    assert songs_of(jobs(fast, "prefetch")) == ["60102"]
    assert set(songs_of(jobs(fast, "album_autocomplete"))) >= {"60103", "60104", "60105"}


@pytest.mark.parametrize("via", ["subsonic", "webui"])
def test_rapid_skipping_only_completes_last_song_after_dwell(
    fast: Env, monkeypatch: pytest.MonkeyPatch, via: str
) -> None:
    clock = _FakeTimerClock(monkeypatch)
    monkeypatch.setattr(ondemand_module, "STREAM_CONFIRM_DELAY_SECS", 0.2)
    monkeypatch.setattr(ondemand_module, "ALBUM_COMPLETE_DWELL_SECS", 0.35)
    configure(fast, ondemand_prefetch_count=1, auto_complete_album_mode="all")

    aids = _add_albums(fast, 3, start=920)
    web = fast.web(ADMIN)
    client_key = (fast.user("admin")["id"], "subsonic:arpeggi" if via == "subsonic" else "web")

    # Rapidly skip across 3 songs (well within ALBUM_COMPLETE_DWELL_SECS).
    seen_timers: list[_FakeTimer] = []
    for aid in aids:
        if via == "subsonic":
            scrobble_now_playing(fast, f"{aid}01", client="Arpeggi")
        else:
            assert web.post(f"/api/apple/ondemand/{aid}01", params={"context": "album"}).status_code == 200
            assert web.get(f"/api/apple/stream/{aid}01", params={"context": "album"}).status_code == 200
        fast.rt.ondemand._followups.submit(lambda: None).result(10)
        seen_timers.append(fast.rt.ondemand._pending_completions[client_key][1])
        assert clock.advance(0.05) == 0

    # Earlier two dwell timers were cancelled; only the 3rd song's timer remains active.
    assert seen_timers[0].cancelled and seen_timers[1].cancelled and not seen_timers[2].cancelled
    settled(fast)
    assert jobs(fast, "album_autocomplete") == []

    # After dwell expires on song 3, ONLY album 3 (922) is completed; albums 1 & 2 were cancelled.
    assert clock.advance(0.35) == 1
    assert seen_timers[2].fired
    settled(fast)
    assert songs_of(jobs(fast, "album_autocomplete")) == [f"{aids[2]}02", f"{aids[2]}03"]


def test_cached_song_with_only_scrobble_triggers_prefetch_and_completion(
    fast: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ondemand_module, "STREAM_CONFIRM_DELAY_SECS", 0.2)
    monkeypatch.setattr(ondemand_module, "ALBUM_COMPLETE_DWELL_SECS", 0.15)
    configure(fast, ondemand_prefetch_count=1, auto_complete_album_mode="album_only")

    open_album(fast, "601")
    # No /rest/stream at all — player had track 1 cached and only sent scrobble?submission=false.
    scrobble_now_playing(fast, "60101", client="Arpeggi")

    # Next-song prefetch runs immediately (without waiting for album dwell).
    until(lambda: songs_of(jobs(fast, "prefetch")) == ["60102"], timeout=5.0)
    # Album completion runs after dwell.
    until(lambda: set(songs_of(jobs(fast, "album_autocomplete"))) >= {"60103", "60104", "60105"}, timeout=5.0)
    settled(fast)
    assert songs_of(jobs(fast, "prefetch")) == ["60102"]


def test_scrobble_now_playing_multiple_ids_errors_history_and_api_token(
    fast: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ondemand_module, "STREAM_CONFIRM_DELAY_SECS", 0.2)
    monkeypatch.setattr(ondemand_module, "ALBUM_COMPLETE_DWELL_SECS", 0.05)
    configure(fast, ondemand_prefetch_count=1, auto_complete_album_mode="all")

    # Pre-import 60101 so we have a local trk_ ID for history verification.
    play(fast, "60101")
    settled(fast)
    with fast.rt.db.read() as conn:
        tid = conn.execute("SELECT id FROM tracks WHERE apple_song_id = '60101'").fetchone()["id"]
    fast.rt.ondemand._plays = RecentKeys(600)
    fast.rt.ondemand._completed_albums = RecentKeys(1800)

    # 1. Invalid ID / missing ID keep existing Subsonic error codes.
    assert fast.error("scrobble", submission="false") == 10
    assert fast.error("scrobble", id="no-such-track", submission="false") == 70
    assert fast.error("scrobble", id=[tid, "no-such-track"], submission="false") == 70

    # 2. Multiple IDs on submission=false: only first ID triggers now-playing; no play history written.
    aids = _add_albums(fast, 3, start=930)
    scrobble_now_playing(fast, [f"{aids[0]}01", f"{aids[1]}01"], client="Arpeggi")
    until(lambda: len(jobs(fast, "album_autocomplete")) > 0, timeout=5.0)
    settled(fast)
    assert songs_of(jobs(fast, "album_autocomplete")) == [f"{aids[0]}02", f"{aids[0]}03"]
    with fast.rt.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM user_play_history").fetchone()[0] == 0

    # 3. submission=false on local track still does NOT write history; submission=true DOES write history.
    scrobble_now_playing(fast, tid, client="Arpeggi")
    with fast.rt.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM user_play_history").fetchone()[0] == 0
    fast.call("scrobble", id=tid, submission="true", c="Arpeggi")
    with fast.rt.db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM user_play_history WHERE track_id = ?", (tid,)).fetchone()[0] == 1

    # 4. API token principal never triggers play follow-ups.
    api_user = {"id": "tok:1", "role": "library_write", "is_api_token": True}
    fast.rt.ondemand.on_now_playing(api_user, f"am-song-{aids[2]}01", client="subsonic:bot")
    fast.rt.ondemand.on_stream_play(api_user, f"am-song-{aids[2]}01", client="subsonic:bot")
    fast.rt.ondemand.on_play(api_user, f"am-song-{aids[2]}01", context="album", client="web")
    settled(fast)
    assert not any(s.startswith(aids[2]) for s in songs_of(jobs(fast)))


def test_delayed_play_constants_defaults() -> None:
    assert ondemand_module.STREAM_CONFIRM_DELAY_SECS == 3.0
    assert ondemand_module.ALBUM_COMPLETE_DWELL_SECS == 30.0


def test_delayed_play_timers_cancel_cleanly_on_stop(
    fast: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ondemand_module, "STREAM_CONFIRM_DELAY_SECS", 3.0)
    monkeypatch.setattr(ondemand_module, "ALBUM_COMPLETE_DWELL_SECS", 30.0)

    configure(fast, ondemand_prefetch_count=1, auto_complete_album_mode="all")
    open_album(fast, "601")
    # Arm both a 3s stream confirmation timer and a 30s album completion timer.
    play(fast, "60101", c="SlowClient")
    scrobble_now_playing(fast, "60201", client="Arpeggi")
    fast.rt.ondemand._followups.submit(lambda: None).result(5)
    assert fast.rt.ondemand._pending_streams
    assert fast.rt.ondemand._pending_completions

    t0 = time.monotonic()
    fast.rt.ondemand.stop()
    assert time.monotonic() - t0 < 2.0
    assert not fast.rt.ondemand._pending_streams
    assert not fast.rt.ondemand._pending_completions


@pytest.mark.parametrize("via", ["subsonic", "webui"])
def test_switch_away_and_back_still_completes_a_without_re_prefetching(
    fast: Env, monkeypatch: pytest.MonkeyPatch, via: str
) -> None:
    """A -> B -> A within dwell: B is cancelled, A's album completes after staying on A, and A does not re-prefetch."""
    clock = _FakeTimerClock(monkeypatch)
    monkeypatch.setattr(ondemand_module, "STREAM_CONFIRM_DELAY_SECS", 0.2)
    monkeypatch.setattr(ondemand_module, "ALBUM_COMPLETE_DWELL_SECS", 0.35)
    configure(fast, ondemand_prefetch_count=1, auto_complete_album_mode="all")

    aid_a, aid_b = _add_albums(fast, 2, start=940)
    # Give A a playlist context with an unowned track after A01 so we can observe prefetch calls.
    prefetch_calls: list[str] = []
    orig_prefetch = fast.rt.ondemand._prefetch_after

    def counted_prefetch(user: dict[str, Any], ctx: Any, index: int) -> None:
        prefetch_calls.append(ctx.song_ids[index])
        orig_prefetch(user, ctx, index)

    monkeypatch.setattr(fast.rt.ondemand, "_prefetch_after", counted_prefetch)
    fast.rt.ondemand.contexts.remember(
        fast.user("admin")["id"],
        "album",
        f"am-album-us-{aid_a}",
        [{"id": f"am-song-{aid_a}01"}, {"id": f"am-song-{aid_a}02"}, {"id": f"am-song-{aid_a}03"}],
        album_id=aid_a,
        storefront="US",
    )

    web = fast.web(ADMIN)
    client_key = (fast.user("admin")["id"], "subsonic:arpeggi" if via == "subsonic" else "web")

    def start_song(aid: str) -> _FakeTimer:
        if via == "subsonic":
            scrobble_now_playing(fast, f"{aid}01", client="Arpeggi")
        else:
            assert web.post(f"/api/apple/ondemand/{aid}01", params={"context": "album"}).status_code == 200
        fast.rt.ondemand._followups.submit(lambda: None).result(10)
        return fast.rt.ondemand._pending_completions[client_key][1]

    # Play A -> switch to B within dwell -> switch back to A and keep listening.
    timer_a1 = start_song(aid_a)
    assert clock.advance(0.05) == 0
    timer_b = start_song(aid_b)
    assert timer_a1.cancelled and not timer_b.cancelled
    assert clock.advance(0.05) == 0
    timer_a2 = start_song(aid_a)
    assert timer_b.cancelled and not timer_a2.cancelled

    # Advance past dwell on A.
    assert clock.advance(0.35) == 1
    assert timer_a2.fired
    settled(fast)

    # Only A's album is completed; B's album was cancelled.
    completed = songs_of(jobs(fast, "album_autocomplete"))
    assert completed and all(s.startswith(aid_a) for s in completed)
    # Returning to A did NOT trigger a second prefetch for A.
    assert prefetch_calls == [f"am-song-{aid_a}01"]


def test_repeated_same_song_report_does_not_reset_dwell_or_duplicate_completion(
    fast: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _FakeTimerClock(monkeypatch)
    monkeypatch.setattr(ondemand_module, "STREAM_CONFIRM_DELAY_SECS", 0.2)
    monkeypatch.setattr(ondemand_module, "ALBUM_COMPLETE_DWELL_SECS", 0.4)
    configure(fast, ondemand_prefetch_count=0, auto_complete_album_mode="all")

    enqueue_calls = 0
    orig_enqueue = fast.rt.ondemand._enqueue_album

    def counted_enqueue(*args: Any, **kwargs: Any) -> bool:
        nonlocal enqueue_calls
        enqueue_calls += 1
        return orig_enqueue(*args, **kwargs)

    monkeypatch.setattr(fast.rt.ondemand, "_enqueue_album", counted_enqueue)

    aid = _add_albums(fast, 1, start=950)[0]
    client_key = (fast.user("admin")["id"], "subsonic:arpeggi")

    scrobble_now_playing(fast, f"{aid}01", client="Arpeggi")
    fast.rt.ondemand._followups.submit(lambda: None).result(10)
    first_timer = fast.rt.ondemand._pending_completions[client_key][1]
    assert first_timer.started and not first_timer.cancelled
    assert first_timer.deadline == pytest.approx(0.4)

    # Repeated reports for the same song every 0.1s must NOT reset, cancel, or replace the dwell timer.
    for _ in range(2):
        assert clock.advance(0.1) == 0
        scrobble_now_playing(fast, f"{aid}01", client="Arpeggi")
        fast.rt.ondemand._followups.submit(lambda: None).result(10)
        assert fast.rt.ondemand._pending_completions[client_key][1] is first_timer
        assert not first_timer.cancelled
        assert clock.started_timers() == [first_timer]

    # Completion fires right at the original 0.4s deadline (not pushed back to 0.6s+).
    assert clock.advance(0.19) == 0
    assert not first_timer.fired
    assert clock.advance(0.01) == 1
    assert first_timer.fired
    settled(fast)
    assert songs_of(jobs(fast, "album_autocomplete")) == [f"{aid}02", f"{aid}03"]
    assert enqueue_calls == 1

    # Reporting the same song again after completion must NOT enqueue duplicate completion jobs.
    scrobble_now_playing(fast, f"{aid}01", client="Arpeggi")
    fast.rt.ondemand._followups.submit(lambda: None).result(10)
    clock.advance(0.5)
    settled(fast)
    assert songs_of(jobs(fast, "album_autocomplete")) == [f"{aid}02", f"{aid}03"]
    assert enqueue_calls == 1
