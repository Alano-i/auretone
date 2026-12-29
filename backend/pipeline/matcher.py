"""Batch matching of Apple Music catalog songs against the local library."""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Callable

from backend.db import Database
from backend.pipeline.filters import clean_one_line, normalize_artist_token, normalize_title, track_version_flags

# Max duration difference when matching solely by normalized (title, artist).
# Single vs album editions of the same recording typically differ by <= 3s,
# while different arrangements/recordings (e.g. studio vs jazz) differ much more.
TITLE_MATCH_DURATION_TOLERANCE_MS = 10_000


def _coerce_duration_ms(raw: Any) -> int:
    if raw is None or isinstance(raw, bool):
        return 0
    try:
        val = int(round(float(raw)))
    except (TypeError, ValueError):
        return 0
    return val if val > 0 else 0


def duration_matches(
    a_ms: Any,
    b_ms: Any,
    *,
    tolerance_ms: int = TITLE_MATCH_DURATION_TOLERANCE_MS,
) -> bool:
    """Return True unless both durations are known (> 0) and differ by more than ``tolerance_ms``."""
    a = _coerce_duration_ms(a_ms)
    b = _coerce_duration_ms(b_ms)
    if a <= 0 or b <= 0:
        return True
    return abs(a - b) <= tolerance_ms


def song_keys(song: dict[str, Any]) -> list[tuple[str, ...]]:
    """Identity keys of a catalog song, strongest first: Apple ID, ISRC, then normalized (title, artist)."""
    keys: list[tuple[str, ...]] = []
    apple_id = clean_one_line(song.get("apple_song_id") or song.get("track_id"), 32)
    if apple_id:
        keys.append(("id", apple_id))
    isrc = clean_one_line(song.get("isrc"), 32).upper()
    if isrc:
        keys.append(("isrc", isrc))
    title = normalize_title(song.get("title"))
    for name in ("artist", "album_artist"):
        artist = normalize_artist_token(song.get(name))
        if title and artist and ("song", title, artist) not in keys:
            keys.append(("song", title, artist))
    return keys


def match_library_tracks(
    db: Database,
    songs: list[dict[str, Any]],
    *,
    accept: Callable[[dict[str, Any]], bool] | None = None,
) -> list[dict[str, Any] | None]:
    """Return the best local track row (or None) for each song, using a few batched queries.

    Covers every match JobQueueWorker.find_existing_track() makes, and also matches on the track artist, e.g. a song
    that is only filed under a "Various Artists" compilation. ``accept`` can veto rows (e.g. when the file is gone).
    """
    wanted = [song_keys(song) for song in songs]
    flat = {key for keys in wanted for key in keys}
    by_key: dict[tuple[str, ...], dict[str, dict[str, Any]]] = defaultdict(dict)

    with db.read() as conn:
        for kind, column in (("id", "apple_song_id"), ("isrc", "UPPER(isrc)"), ("song", "title_norm")):
            values = sorted({key[1] for key in flat if key[0] == kind})
            for i in range(0, len(values), 500):
                chunk = values[i : i + 500]
                sql = f"SELECT * FROM tracks WHERE {column} IN ({','.join('?' * len(chunk))}) ORDER BY bit_depth DESC, sample_rate DESC, id"
                for raw in conn.execute(sql, chunk):
                    row = dict(raw)
                    if kind == "id":
                        by_key[("id", row["apple_song_id"])][row["id"]] = row
                    elif kind == "isrc":
                        by_key[("isrc", row["isrc"].upper())][row["id"]] = row
                    else:
                        for artist in (row["album_artist_norm"], normalize_artist_token(row["artist"])):
                            by_key[("song", row["title_norm"], artist)][row["id"]] = row

    def best(song: dict[str, Any], keys: list[tuple[str, ...]]) -> dict[str, Any] | None:
        song_duration_ms = song.get("duration_ms")
        want_flags = track_version_flags(str(song.get("title") or ""), clean_one_line(song.get("album"), 300))
        for key in keys:
            for row in by_key.get(key, {}).values():
                if key[0] == "song":
                    if track_version_flags(row["title"], row["album"]) != want_flags:
                        continue
                    if not duration_matches(song_duration_ms, row.get("duration_ms")):
                        continue
                if accept is None or accept(row):
                    return row
        return None

    return [best(song, keys) for song, keys in zip(songs, wanted)]
