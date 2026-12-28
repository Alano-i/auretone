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

from backend.pipeline import audio, faststream
from backend.pipeline.ondemand import is_various_artists
from backend.pipeline.playcontext import PlayContexts, RecentKeys
from backend.workers import queue as queue_module
from tests.test_opensubsonic_and_ondemand import ADMIN, ARTWORK, MEMBER, Env, _jpeg, _song, audio_sources, env  # noqa: F401

SETTINGS = ("ondemand_prefetch_count", "auto_complete_album_mode", "auto_complete_album_max_tracks", "auto_quota_reserve")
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
def fast(env: Env) -> Env:  # noqa: F811
    """On-demand background work is on, but the queue does not run, so that queued jobs can be looked at."""
    catalog = Catalog()
    env.catalog = catalog  # type: ignore[attr-defined]
    env.rt.amp._get_json = catalog.get_json
    env.rt.ondemand.background = True
    configure(env, ondemand_prefetch_count=0)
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
    env.rt.ondemand._prefetcher.submit(lambda: None).result(20)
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
    assert [initial[k] for k in SETTINGS] == [1, "off", 20, 50]
    for bad in (
        {"ondemand_prefetch_count": 3}, {"ondemand_prefetch_count": -1}, {"auto_complete_album_mode": "always"},
        {"auto_complete_album_max_tracks": 0}, {"auto_complete_album_max_tracks": 51}, {"auto_quota_reserve": -1}, {"auto_quota_reserve": 401},
    ):
        resp = web.patch("/api/settings", json={"concurrency": 1, "auto_quota_reserve": 60, **bad})
        assert resp.status_code == 400 and resp.json()["detail"], bad
    assert web.get("/api/settings").json()["settings"] == initial  # nothing is stored from a rejected request
    wanted = dict(zip(SETTINGS, (0, "album_only", 50, 0)))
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
