"""Original downloads that are played while (and shortly after) the library file is being made from them."""

from __future__ import annotations

import logging
import os
import shutil
import threading
import time
import uuid
from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from backend.pipeline.audio import probe_audio_file
from backend.pipeline.filters import clean_one_line

logger = logging.getLogger(__name__)

RETAIN_SECS = 600.0  # after the last request, plus the song's length: players seek without further notice
UNPLAYED_SECS = 60.0
SWEEP_SECS = 30.0
RETRY_SECS = 60.0  # after a failed archive: every new download costs daily quota, and the original still plays
MAX_STREAMS = 64
Key = tuple[str, str]


def recording_keys(song: dict[str, Any]) -> list[Key]:
    """Exact identities of a recording. Unlike ``matcher.song_keys`` this never guesses by title."""
    isrc = clean_one_line(song.get("isrc"), 32).upper()
    return [k for k in (("id", str(song.get("apple_song_id") or "")), ("isrc", isrc)) if k[1]]


@dataclass(eq=False)
class FastStream:
    id: str
    path: Path
    song: dict[str, Any]
    info: dict[str, Any]  # as from probe_audio_file
    keys: set[Key]
    archive: Future[dict[str, Any]] = field(default_factory=Future)  # the library row, or why there is none
    viewers: set[str] = field(default_factory=set)
    last_used: float = field(default_factory=time.monotonic)
    settled_at: float = 0.0

    @property
    def etag(self) -> str:
        return f'"fast-{self.id}"'

    @property
    def archiving(self) -> bool:
        return not self.archive.done()

    @property
    def archived(self) -> bool:
        return self.archive.done() and self.archive.exception() is None

    @property
    def failed(self) -> bool:
        return self.archive.done() and self.archive.exception() is not None

    @property
    def pending(self) -> bool:
        """Whether this file is the one to play, as opposed to the library's or that of a new download."""
        return self.archiving or (self.failed and time.monotonic() - self.settled_at < RETRY_SECS)

    def expires_at(self) -> float:
        idle = RETAIN_SECS + self.info["duration_ms"] / 1000 if self.viewers else UNPLAYED_SECS
        return self.last_used + idle


class FastStreams:
    """Registry of the read-only files in ``directory``.

    The library file has other bytes than the original. A player that began with the original must therefore get all
    further ranges from it, even once the library file exists; everybody else moves on to the library file at once.
    """

    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._lock = threading.Lock()
        self._streams: list[FastStream] = []
        self._closed = threading.Event()
        self._janitor: threading.Thread | None = None

    def open(self) -> None:
        """Drop what an earlier process left behind."""
        self._closed.clear()
        with self._lock:
            if not self._streams:
                shutil.rmtree(self.directory, ignore_errors=True)

    def close(self) -> None:
        self._closed.set()
        with self._lock:
            streams, self._streams = self._streams, []
        for stream in streams:
            stream.path.unlink(missing_ok=True)

    def publish(self, source: Path, song: dict[str, Any]) -> FastStream:
        """Keep ``source`` playable under a name of its own, so its original may be deleted at any time."""
        self.directory.mkdir(parents=True, exist_ok=True)
        stream_id = uuid.uuid4().hex
        path = self.directory / f"{stream_id}{source.suffix.lower()}"
        try:
            try:
                os.link(source, path)
            except OSError:  # file system without hard links
                shutil.copyfile(source, path)
            path.chmod(0o444)
            info = probe_audio_file(path, self.directory)
            if info["duration_ms"] <= 0:
                raise ValueError("not a playable audio file")
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        info.pop("cover_bytes")
        stream = FastStream(stream_id, path, song, info, set(recording_keys(song)))
        with self._lock:
            self._streams.append(stream)
            surplus = sorted((s for s in self._streams if not s.archiving), key=lambda s: s.last_used)
            self._drop(surplus[: max(0, len(self._streams) - MAX_STREAMS)])
            if not self._janitor or not self._janitor.is_alive():
                self._janitor = threading.Thread(target=self._sweep_loop, name="auretone-faststream", daemon=True)
                self._janitor.start()
        return stream

    def find(self, keys: list[Key], *, include_failed: bool = False) -> FastStream | None:
        """The stream of a recording that has no library file (yet).

        One whose archive failed is left out after ``RETRY_SECS``, so that the song is downloaded again, unless
        ``include_failed`` is set (to report the failure).
        """
        with self._lock:
            return self._find_pending(keys, include_failed=include_failed)

    def select(self, keys: list[Key], viewer: str, *, partial: bool) -> FastStream | None:
        """The stream to answer a request of ``viewer`` with, or None if the library is the place to look.

        ``partial``: the client asks for a byte range, possibly of the original it already has other parts of.
        """
        with self._lock:
            stream = self._find_pending(keys, include_failed=False)
            if not stream:
                stream = self._find_settled(keys, viewer=viewer)
                if stream and not partial:  # starts over, and will continue with the library file or a fresh retry
                    stream.viewers.discard(viewer)
                    stream = None
            if stream:
                self._attach(stream, viewer, keys)
            return stream

    def attach(self, stream: FastStream, viewer: str, keys: list[Key] = ()) -> bool:
        with self._lock:
            if stream not in self._streams:
                return False
            self._attach(stream, viewer, list(keys))
            return True

    def settle(self, stream: FastStream, row: dict[str, Any] | None, error: Exception | None = None) -> None:
        stream.last_used = stream.settled_at = time.monotonic()
        if row:
            stream.archive.set_result(row)
        else:
            stream.archive.set_exception(error or RuntimeError("archive failed"))

    def sweep(self) -> None:
        now = time.monotonic()
        with self._lock:
            self._drop([s for s in self._streams if not s.archiving and s.expires_at() <= now])

    # ---- internals; the caller holds the lock ------------------------------

    def _find_pending(self, keys: list[Key], *, include_failed: bool) -> FastStream | None:
        for key in keys:
            for stream in reversed(self._streams):
                if key in stream.keys and (stream.pending or (include_failed and stream.failed)):
                    return stream
        return None

    def _find_settled(self, keys: list[Key], *, viewer: str) -> FastStream | None:
        for key in keys:
            for stream in reversed(self._streams):
                if key in stream.keys and not stream.pending and viewer in stream.viewers:
                    return stream
        return None

    @staticmethod
    def _attach(stream: FastStream, viewer: str, keys: list[Key]) -> None:
        stream.last_used = time.monotonic()
        stream.keys.update(keys)  # so that another Apple ID of this recording leads here without a lookup
        if viewer:
            stream.viewers.add(viewer)

    def _drop(self, streams: list[FastStream]) -> None:
        for stream in streams:
            self._streams.remove(stream)
            try:
                stream.path.unlink(missing_ok=True)  # running responses keep their open file
            except OSError as exc:
                logger.warning("Removing %s failed: %s", stream.path, exc)

    def _sweep_loop(self) -> None:
        while not self._closed.wait(SWEEP_SECS):
            self.sweep()
            with self._lock:
                if not self._streams:
                    self._janitor = None
                    return
