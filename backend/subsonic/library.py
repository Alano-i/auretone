"""Maps the local library and the Apple Music catalog onto OpenSubsonic objects.

IDs: ``trk_…`` local track, ``al-…`` album, ``ar-…`` artist, ``pl-…`` a user's playlist. Virtual ones are
``am-song-<adamId>`` (a catalog song that is not in the library), ``am-chart-top-<storefront>`` and
``am-pl-<storefront>-<playlistId>`` (read-only playlists), plus ``am-art-…`` / ``am-plart-…`` for their artwork.
"""

from __future__ import annotations

import hashlib
import io
import logging
import re
import sqlite3
import threading
import time
from collections import OrderedDict, defaultdict
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, TypeVar

from PIL import Image

from backend.apple.amp_client import DISCOVER_TTL_SECS
from backend.pipeline.filters import normalize_artist_token, normalize_title
from backend.pipeline.matcher import match_library_tracks, song_keys
from backend.pipeline.ondemand import OnDemandError, SingleFlight
from backend.streaming import audio_mime
from backend.subsonic.protocol import ERR_NOT_FOUND, SubsonicError, iso_time

if TYPE_CHECKING:
    from backend.app import AuretoneRuntime

logger = logging.getLogger(__name__)
T = TypeVar("T")

SUBSONIC_STOREFRONTS = ("TW", "US", "HK", "CN", "JP")
APPLE_DEADLINE_SECS = 8.0  # mobile clients give up on slow answers; local results must still get through
CURATED_PLAYLISTS = 6
CHART_SIZE = 25
COVER_SIZES = (160, 300, 600, 1200)
COVER_CACHE_BYTES = 48 * 1024 * 1024
ALBUM_LIMIT = 500
SONG_ID_RE = re.compile(r"^am-song-([0-9]{1,20})$")
CHART_ID_RE = re.compile(r"^am-chart-top-([a-z]{2})$")
CURATED_ID_RE = re.compile(r"^am-pl-([a-z]{2})-(pl\.[A-Za-z0-9._-]+)$")
ARTWORK_SIZE_RE = re.compile(r"/\d+x\d+(?=[A-Za-z.\d-]*\.(?:jpe?g|png|webp)(?:\?|$))", re.IGNORECASE)


def _digest(*parts: str) -> str:
    return hashlib.sha1("\x1f".join(parts).encode("utf-8"), usedforsecurity=False).hexdigest()[:20]


def album_id(artist_norm: str, album: str) -> str:
    return "al-" + _digest(artist_norm, album)


def artist_id(artist_norm: str) -> str:
    return "ar-" + _digest(artist_norm)


def _year(date: str) -> int | None:
    return int(date[:4]) if date[:4].isdigit() else None


@dataclass(frozen=True)
class Album:
    id: str
    artist_id: str
    artist_norm: str
    name: str
    artist: str
    initial: str
    genre: str
    year: int | None
    cover_hash: str
    song_count: int
    duration_ms: int
    created_at: int


@dataclass(frozen=True)
class Artist:
    id: str
    norm: str
    name: str
    initial: str
    albums: tuple[Album, ...]

    @property
    def cover_hash(self) -> str:
        return next((a.cover_hash for a in self.albums if a.cover_hash), "")

    @property
    def song_count(self) -> int:
        return sum(a.song_count for a in self.albums)


@dataclass(frozen=True)
class Snapshot:
    generation: int
    albums: dict[str, Album]
    artists: dict[str, Artist]


@dataclass(frozen=True)
class UserMarks:
    """One user's favorites and play counts. An album or artist is starred when all of its songs are."""

    starred: dict[str, int]
    starred_albums: dict[str, int]
    starred_artists: dict[str, int]
    plays: dict[str, tuple[int, int]]
    album_plays: dict[str, tuple[int, int]]


class SubsonicLibrary:
    def __init__(self, rt: AuretoneRuntime) -> None:
        self.rt = rt
        self.db = rt.db
        self._snapshot: Snapshot | None = None
        self._apple_pool = ThreadPoolExecutor(max_workers=12, thread_name_prefix="subsonic-apple")
        self._covers: OrderedDict[tuple[str, int], bytes] = OrderedDict()
        self._covers_lock = threading.Lock()
        self._cover_flights = SingleFlight()

    # ---- local albums, artists and per-user marks -------------------------

    def snapshot(self) -> Snapshot:
        """Albums and artists of the library, rebuilt only after the database changed."""
        current = self._snapshot
        generation = self.db.generation  # read first: a concurrent write makes this snapshot stale, never wrong
        if current and current.generation == generation:
            return current
        with self.db.read() as conn:
            rows = conn.execute(
                """
                SELECT album_artist_norm, album, MIN(album_artist) AS artist, MIN(initial) AS initial,
                       MAX(genre) AS genre, MAX(release_date) AS release_date, MAX(cover_hash) AS cover_hash,
                       COUNT(*) AS songs, SUM(duration_ms) AS duration_ms, MAX(created_at) AS created_at
                FROM tracks GROUP BY album_artist_norm, album
                """
            ).fetchall()
        albums: dict[str, Album] = {}
        by_artist: dict[str, list[Album]] = defaultdict(list)
        for r in rows:
            norm = r["album_artist_norm"]
            album = Album(
                id=album_id(norm, r["album"]),
                artist_id=artist_id(norm),
                artist_norm=norm,
                name=r["album"],
                artist=r["artist"],
                initial=r["initial"],
                genre=r["genre"],
                year=_year(r["release_date"]),
                cover_hash=r["cover_hash"],
                song_count=int(r["songs"]),
                duration_ms=int(r["duration_ms"]),
                created_at=int(r["created_at"]),
            )
            albums[album.id] = album
            by_artist[norm].append(album)
        artists: dict[str, Artist] = {}
        for norm, items in by_artist.items():
            items.sort(key=lambda a: (a.year or 0, a.name), reverse=True)
            artists[artist_id(norm)] = Artist(artist_id(norm), norm, items[0].artist, items[0].initial, tuple(items))
        self._snapshot = Snapshot(generation, albums, artists)
        return self._snapshot

    def album(self, id_: str) -> Album:
        found = self.snapshot().albums.get(id_)
        if not found:
            raise SubsonicError(ERR_NOT_FOUND, "专辑不存在")
        return found

    def artist(self, id_: str) -> Artist:
        found = self.snapshot().artists.get(id_)
        if not found:
            raise SubsonicError(ERR_NOT_FOUND, "艺人不存在")
        return found

    def marks(self, user_id: str) -> UserMarks:
        with self.db.read() as conn:
            favorites = conn.execute(
                "SELECT t.id, t.album_artist_norm AS artist, t.album, f.created_at FROM user_favorites f "
                "JOIN tracks t ON t.id = f.track_id WHERE f.user_id = ?",
                (user_id,),
            ).fetchall()
            plays = conn.execute(
                "SELECT t.id, t.album_artist_norm AS artist, t.album, COUNT(*) AS plays, MAX(h.played_at) AS last "
                "FROM user_play_history h JOIN tracks t ON t.id = h.track_id WHERE h.user_id = ? GROUP BY t.id",
                (user_id,),
            ).fetchall()
        snap = self.snapshot()
        in_album: dict[str, list[int]] = defaultdict(list)
        in_artist: dict[str, list[int]] = defaultdict(list)
        for r in favorites:
            in_album[album_id(r["artist"], r["album"])].append(int(r["created_at"]))
            in_artist[artist_id(r["artist"])].append(int(r["created_at"]))
        album_plays: dict[str, tuple[int, int]] = {}
        for r in plays:
            key = album_id(r["artist"], r["album"])
            count, last = album_plays.get(key, (0, 0))
            album_plays[key] = (count + int(r["plays"]), max(last, int(r["last"])))
        return UserMarks(
            starred={r["id"]: int(r["created_at"]) for r in favorites},
            starred_albums={k: max(v) for k, v in in_album.items() if k in snap.albums and len(v) >= snap.albums[k].song_count},
            starred_artists={
                k: max(v) for k, v in in_artist.items() if k in snap.artists and len(v) >= snap.artists[k].song_count
            },
            plays={r["id"]: (int(r["plays"]), int(r["last"])) for r in plays},
            album_plays=album_plays,
        )

    # ---- object builders --------------------------------------------------

    def song_object(self, row: dict[str, Any] | sqlite3.Row, marks: UserMarks) -> dict[str, Any]:
        snap = self.snapshot()
        alb_id, art_id = album_id(row["album_artist_norm"], row["album"]), artist_id(row["album_artist_norm"])
        album = snap.albums.get(alb_id)
        same_cover = album is not None and album.cover_hash == row["cover_hash"]
        plays, last_played = marks.plays.get(row["id"], (0, 0))
        starred = marks.starred.get(row["id"])
        return {
            "id": row["id"],
            "parent": alb_id,
            "isDir": False,
            "title": row["title"],
            "album": row["album"],
            "artist": row["artist"],
            "track": int(row["track_no"]) or None,
            "discNumber": int(row["disc_no"]),
            "year": _year(row["release_date"]),
            "genre": row["genre"] or None,
            # Sharing the album's cover ID lets clients download and cache it once per album.
            "coverArt": (alb_id if same_cover else row["id"]) if row["cover_hash"] else None,
            "size": int(row["file_size"]),
            "contentType": audio_mime(row["file_path"]),
            "suffix": Path(row["file_path"]).suffix.lstrip(".").lower(),
            "duration": round(row["duration_ms"] / 1000),
            "bitRate": round(row["bitrate_bps"] / 1000),
            "bitDepth": int(row["bit_depth"]),
            "samplingRate": int(row["sample_rate"]),
            "channelCount": int(row["channels"]),
            "path": row["file_path"],
            "isVideo": False,
            "playCount": plays,
            "played": iso_time(last_played) if last_played else None,
            "created": iso_time(row["created_at"]),
            "starred": iso_time(starred) if starred else None,
            "albumId": alb_id,
            "artistId": art_id,
            "type": "music",
            "mediaType": "song",
            "isrc": [row["isrc"]] if row["isrc"] else [],
            "genres": [{"name": row["genre"]}] if row["genre"] else [],
            # Only artists a client can open; featured artists without an album of their own stay in displayArtist.
            "artists": [
                {"id": artist_id(normalize_artist_token(name)), "name": name}
                for name in row["artist"].split("; ")
                if artist_id(normalize_artist_token(name)) in snap.artists
            ],
            "displayArtist": row["artist"],
            "albumArtists": [{"id": art_id, "name": row["album_artist"]}],
            "displayAlbumArtist": row["album_artist"],
        }

    def virtual_song_object(self, song: dict[str, Any]) -> dict[str, Any]:
        """A catalog song that is not in the library; streaming it fetches it."""
        suffix = "m4a" if self.rt.queue.current_settings().get("output_format") == "alac" else "flac"
        sid = song["apple_song_id"]
        return {
            "id": f"am-song-{sid}",
            "isDir": False,
            "title": song["title"],
            "album": song["album"],
            "artist": song["artist"],
            "track": song["track_no"] or None,
            "discNumber": song["disc_no"],
            "year": _year(song["release_date"]),
            "genre": song["genre"] or None,
            "coverArt": f"am-art-{sid}" if song["cover_url"] else None,
            "contentType": audio_mime(f"x.{suffix}"),
            "suffix": suffix,
            "duration": round(song["duration_ms"] / 1000),
            "isVideo": False,
            "type": "music",
            "mediaType": "song",
            "isrc": [song["isrc"]] if song["isrc"] else [],
            "genres": [{"name": song["genre"]}] if song["genre"] else [],
            "displayArtist": song["artist"],
            "displayAlbumArtist": song["album_artist"],
        }

    def album_object(self, album: Album, marks: UserMarks) -> dict[str, Any]:
        starred = marks.starred_albums.get(album.id)
        plays, last_played = marks.album_plays.get(album.id, (0, 0))
        return {
            "id": album.id,
            "name": album.name,
            "artist": album.artist,
            "artistId": album.artist_id,
            "coverArt": album.id if album.cover_hash else None,
            "songCount": album.song_count,
            "duration": round(album.duration_ms / 1000),
            "playCount": plays,
            "played": iso_time(last_played) if last_played else None,
            "created": iso_time(album.created_at),
            "starred": iso_time(starred) if starred else None,
            "year": album.year,
            "genre": album.genre or None,
            "genres": [{"name": album.genre}] if album.genre else [],
            "artists": [{"id": album.artist_id, "name": album.artist}],
            "displayArtist": album.artist,
        }

    def album_directory(self, album: Album, marks: UserMarks) -> dict[str, Any]:
        """The folder-style (non-ID3) form of an album."""
        return {**self.album_object(album, marks), "parent": album.artist_id, "isDir": True, "title": album.name, "album": album.name}

    def artist_object(self, artist: Artist, marks: UserMarks) -> dict[str, Any]:
        starred = marks.starred_artists.get(artist.id)
        return {
            "id": artist.id,
            "name": artist.name,
            "coverArt": artist.id if artist.cover_hash else None,
            "albumCount": len(artist.albums),
            "starred": iso_time(starred) if starred else None,
        }

    # ---- tracks -----------------------------------------------------------

    def tracks(self, where: str, args: Iterable[Any] = (), *, order: str, limit: int = -1, offset: int = 0) -> list[dict[str, Any]]:
        with self.db.read() as conn:
            rows = conn.execute(
                f"SELECT * FROM tracks WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?", [*args, limit, offset]
            ).fetchall()
        return [dict(r) for r in rows]

    def album_tracks(self, album: Album) -> list[dict[str, Any]]:
        return self.tracks(
            "album_artist_norm = ? AND album = ?", (album.artist_norm, album.name), order="disc_no, track_no, title, id"
        )

    def artist_tracks(self, artist: Artist) -> list[dict[str, Any]]:
        return self.tracks("album_artist_norm = ?", (artist.norm,), order="release_date DESC, album, disc_no, track_no, id")

    def track(self, id_: str) -> dict[str, Any] | None:
        """The local track of a song ID, including virtual IDs whose song has entered the library since."""
        virtual = SONG_ID_RE.match(id_)
        if virtual:
            return self._library_match(virtual.group(1))
        rows = self.tracks("id = ?", (id_,), order="id")
        return rows[0] if rows else None

    def _library_match(self, adam_id: str) -> dict[str, Any] | None:
        found = match_library_tracks(self.db, [{"apple_song_id": adam_id}])[0]
        if found:
            return found
        try:
            return match_library_tracks(self.db, [self.rt.ondemand.lookup_song(adam_id)])[0]
        except OnDemandError:
            return None

    def require_track(self, id_: str) -> dict[str, Any]:
        row = self.track(id_)
        if row:
            return row
        if SONG_ID_RE.match(id_):
            raise SubsonicError(ERR_NOT_FOUND, "该在线曲目尚未入库，请先播放一次")
        raise SubsonicError(ERR_NOT_FOUND, "曲目不存在")

    # ---- search -----------------------------------------------------------

    @staticmethod
    def _terms(query: str) -> list[str]:
        return normalize_title(query).replace('"', " ").split()

    def search_tracks(self, query: str, limit: int, offset: int) -> list[dict[str, Any]]:
        """Every word must occur in the title, artist or album. An empty query lists everything."""
        clause, args = self._track_filter(query)
        title = normalize_title(query)
        with self.db.read() as conn:
            rows = conn.execute(
                f"SELECT * FROM tracks WHERE {clause} ORDER BY title_norm = ? DESC, album_artist, release_date DESC, album, "
                "disc_no, track_no, id LIMIT ? OFFSET ?",
                [*args, title, limit, offset],
            ).fetchall()
        return [dict(r) for r in rows]

    def _track_filter(self, query: str) -> tuple[str, list[str]]:
        clauses, args = ["1=1"], []
        for term in self._terms(query):
            pattern = "%" + re.sub(r"([\\%_])", r"\\\1", term) + "%"
            columns = ("title_norm", "artist", "album", "album_artist")
            clauses.append("(" + " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in columns) + ")")
            args += [pattern] * len(columns)
        return " AND ".join(clauses), args

    def search_albums(self, query: str) -> list[Album]:
        terms = self._terms(query)
        found = [a for a in self.snapshot().albums.values() if all(t in normalize_title(f"{a.name} {a.artist}") for t in terms)]
        return sorted(found, key=lambda a: (a.artist, -(a.year or 0), a.name))

    def search_artists(self, query: str) -> list[Artist]:
        terms = self._terms(query)
        return sorted(
            (a for a in self.snapshot().artists.values() if all(t in normalize_title(a.name) for t in terms)),
            key=lambda a: a.name,
        )

    def search_online(self, query: str, limit: int) -> list[dict[str, Any]]:
        """Catalog hits as song objects' sources: a local row if the song is in the library but the local search
        missed it (e.g. other script or spelling), otherwise catalog metadata. Empty if Apple is unreachable."""
        sf, lang = self.storefront(), self.rt.ondemand.metadata_lang()
        songs = self._within_deadline(lambda: self.rt.amp.search_songs(query, sf, lang, limit), [])
        clause, args = self._track_filter(query)
        merged = self.merge_library(songs)
        matched = [m["id"] for m in merged if "file_path" in m]
        with self.db.read() as conn:
            already_listed = {
                r["id"]
                for r in conn.execute(
                    f"SELECT id FROM tracks WHERE id IN ({','.join('?' * len(matched))}) AND {clause}", [*matched, *args]
                )
            }
        out: list[dict[str, Any]] = []
        seen: set[tuple[str, ...]] = set()
        for item in merged:
            keys = [("track", item["id"])] if "file_path" in item else song_keys(item)
            if item.get("id") in already_listed or seen.intersection(keys):
                continue
            seen.update(keys)
            out.append(item)
        return out

    # ---- Apple Music catalog ----------------------------------------------

    def storefront(self) -> str:
        return self.rt.queue.current_settings().get("subsonic_storefront") or self.rt.pool.default_storefront() or "US"

    def _within_deadline(self, load: Callable[[], T], fallback: T) -> T:
        future = self._apple_pool.submit(load)
        try:
            return future.result(APPLE_DEADLINE_SECS)
        except Exception as exc:  # includes the timeout; a late answer still lands in the catalog cache
            future.cancel()
            logger.warning("Apple catalog request for a Subsonic client failed: %s", exc or type(exc).__name__)
            return fallback

    def merge_library(self, songs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Replace catalog songs by their local track row where there is one."""
        self.rt.ondemand.remember_songs(songs)
        return [row or song for song, row in zip(songs, match_library_tracks(self.db, songs))]

    def any_song_object(self, item: dict[str, Any], marks: UserMarks) -> dict[str, Any]:
        """Song object for an item of ``merge_library``."""
        return self.song_object(item, marks) if "file_path" in item else self.virtual_song_object(item)

    def _virtual_playlist(self, id_: str, name: str, comment: str, cover: str | None, songs: list[dict[str, Any]]) -> dict[str, Any]:
        now = int(time.time())
        return {
            "id": id_,
            "name": name,
            "comment": comment,
            "owner": "Apple Music",
            "public": True,
            "readonly": True,
            "songCount": len(songs),
            "duration": round(sum(s["duration_ms"] for s in songs) / 1000),
            "created": iso_time(now - now % 86400),
            "changed": iso_time(now - now % 86400),
            "validUntil": iso_time(now + int(DISCOVER_TTL_SECS)),
            "coverArt": cover,
        }

    def _chart_playlist(self, sf: str, songs: list[dict[str, Any]]) -> dict[str, Any]:
        low = sf.lower()
        return self._virtual_playlist(
            f"am-chart-top-{low}",
            f"[榜单] 热门单曲 Top {CHART_SIZE} ({sf})",
            f"Apple Music {sf} 官方热门单曲榜",
            f"am-plart-chart-{low}",
            songs,
        )

    def _curated_playlist(self, sf: str, playlist: dict[str, Any], detail: dict[str, Any] | None) -> dict[str, Any]:
        low, pid = sf.lower(), playlist["playlist_id"]
        return self._virtual_playlist(
            f"am-pl-{low}-{pid}",
            f"[精选] {playlist.get('name') or playlist['title']}",
            playlist.get("description") or playlist.get("curator_name") or playlist.get("curator") or "",
            f"am-plart-{low}-{pid}" if playlist["cover_url"] else None,
            detail["tracks"] if detail else [],
        )

    def virtual_playlists(self) -> list[dict[str, Any]]:
        """The storefront's top songs chart and its hottest curated playlists; empty if Apple is unreachable."""
        started = time.monotonic()
        sf, lang = self.storefront(), self.rt.ondemand.metadata_lang()
        page = self._within_deadline(lambda: self.rt.amp.discover_catalog("featured", sf, lang), None)
        if not page:
            return []
        out = [self._chart_playlist(sf, page["songs"][:CHART_SIZE])] if page["songs"] else []
        curated = page["playlists"][:CURATED_PLAYLISTS]
        # Song counts are mandatory but only known from the details, which also makes opening a playlist instant.
        loads: list[Future[Any]] = [
            self._apple_pool.submit(self.rt.amp.cached_playlist_detail, p["playlist_id"], sf, lang) for p in curated
        ]
        wait(loads, timeout=max(0.5, APPLE_DEADLINE_SECS - (time.monotonic() - started)))
        for playlist, load in zip(curated, loads):
            detail = load.result() if load.done() and not load.exception() else None
            out.append(self._curated_playlist(sf, playlist, detail))
        return out

    @staticmethod
    def is_virtual_playlist(id_: str) -> bool:
        return id_.startswith(("am-chart-", "am-pl-"))

    def virtual_playlist(self, id_: str, marks: UserMarks) -> dict[str, Any]:
        lang = self.rt.ondemand.metadata_lang()
        chart, curated = CHART_ID_RE.match(id_), CURATED_ID_RE.match(id_)
        if chart:
            sf = chart.group(1).upper()
            songs = self.rt.amp.charts(sf, lang)["songs"][:CHART_SIZE]
            head = self._chart_playlist(sf, songs)
        elif curated:
            sf = curated.group(1).upper()
            detail = self.rt.amp.cached_playlist_detail(curated.group(2), sf, lang)
            if not detail:
                raise SubsonicError(ERR_NOT_FOUND, "歌单不存在")
            songs = detail["tracks"]
            head = self._curated_playlist(sf, detail, detail)
        else:
            raise SubsonicError(ERR_NOT_FOUND, "歌单不存在")
        return {**head, "entry": [self.any_song_object(item, marks) for item in self.merge_library(songs)]}

    # ---- cover art --------------------------------------------------------

    def cover(self, id_: str, size: int) -> tuple[bytes, str]:
        """Return (image bytes, MIME type) of any cover ID, scaled to the nearest useful size."""
        px = next((s for s in COVER_SIZES if s >= size), COVER_SIZES[-1]) if size else COVER_SIZES[-1]
        source = self._catalog_cover_url(id_) if id_.startswith(("am-art-", "am-plart-")) else self._local_cover_hash(id_)
        if not source:
            raise SubsonicError(ERR_NOT_FOUND, "封面不存在")
        key = (source, px)
        with self._covers_lock:
            data = self._covers.get(key)
            if data:
                self._covers.move_to_end(key)
        if not data:
            data = self._cover_flights.run(key, lambda: self._load_cover(source, px))
            if not data:
                raise SubsonicError(ERR_NOT_FOUND, "封面不存在")
            with self._covers_lock:
                self._covers[key] = data
                while sum(len(v) for v in self._covers.values()) > COVER_CACHE_BYTES:
                    self._covers.popitem(last=False)
        return data, "image/png" if data.startswith(b"\x89PNG") else "image/jpeg"

    def _load_cover(self, source: str, px: int) -> bytes:
        if source.startswith("http"):
            try:
                return self.rt.amp.fetch_cover(ARTWORK_SIZE_RE.sub(f"/{px}x{px}", source))
            except Exception as exc:
                logger.warning("Fetching Apple artwork failed: %s", exc)
                return b""
        path = self.rt.cfg.covers_dir / f"{source}.jpg"
        if not path.is_file():
            return b""
        raw = path.read_bytes()
        try:
            with Image.open(io.BytesIO(raw)) as img:
                if max(img.size) <= px:
                    return raw
                small = img.convert("RGB")
                small.thumbnail((px, px), Image.Resampling.LANCZOS)
        except OSError:
            return raw
        buf = io.BytesIO()
        small.save(buf, format="JPEG", quality=88)
        return buf.getvalue()

    def _local_cover_hash(self, id_: str) -> str:
        if id_.startswith("al-"):
            return self.album(id_).cover_hash
        if id_.startswith("ar-"):
            return self.artist(id_).cover_hash
        if id_.startswith("pl-"):
            with self.db.read() as conn:
                row = conn.execute(
                    "SELECT t.cover_hash FROM user_playlist_items i JOIN tracks t ON t.id = i.track_id "
                    "WHERE i.playlist_id = ? AND t.cover_hash != '' ORDER BY i.position LIMIT 1",
                    (id_,),
                ).fetchone()
            return row["cover_hash"] if row else ""
        return self.require_track(id_)["cover_hash"]

    def _catalog_cover_url(self, id_: str) -> str:
        lang = self.rt.ondemand.metadata_lang()
        song = re.fullmatch(r"am-art-([0-9]{1,20})", id_)
        chart = re.fullmatch(r"am-plart-chart-([a-z]{2})", id_)
        curated = CURATED_ID_RE.match(id_.replace("am-plart-", "am-pl-", 1))
        try:
            if song:
                return self.rt.ondemand.lookup_song(song.group(1))["cover_url"]
            if chart:
                return next((s["cover_url"] for s in self.rt.amp.charts(chart.group(1), lang)["songs"] if s["cover_url"]), "")
            if curated:
                detail = self.rt.amp.cached_playlist_detail(curated.group(2), curated.group(1).upper(), lang)
                return detail["cover_url"] if detail else ""
        except Exception as exc:
            logger.warning("Resolving Apple artwork %s failed: %s", id_, exc)
        return ""
