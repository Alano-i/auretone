"""Maps the local library and the Apple Music catalog onto OpenSubsonic objects.

IDs: ``trk_…`` local track, ``al-…`` album, ``ar-…`` artist, ``pl-…`` a user's playlist. Virtual ones are
``am-song-<adamId>`` (a catalog song that is not in the library), ``am-artist-<storefront>-<artistId>`` and
``am-album-<storefront>-<albumId>`` (browsable catalog artists and albums), ``am-chart-top-<storefront>`` and
``am-pl-<storefront>-<playlistId>`` (read-only playlists), plus ``am-art-…``, ``am-artist-art-…``, ``am-album-art-…`` and
``am-plart-…`` for their artwork.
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
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterable, TypeVar

from PIL import Image

from backend.apple.amp_client import DISCOVER_TTL_SECS, resize_artwork
from backend.apple.storefronts import STOREFRONT_COUNTRY_CODES
from backend.pipeline.filters import normalize_artist_token, normalize_title
from backend.pipeline.matcher import match_library_tracks, song_keys
from backend.pipeline.ondemand import OnDemandError, SingleFlight
from backend.pipeline.pinyin_search import (
    build_track_sql_filter,
    parse_search_query,
    score_entity_search,
    track_secondary_fields,
)
from backend.streaming import audio_mime
from backend.subsonic.featured import CHART_SIZE, Slot
from backend.subsonic.protocol import ERR_GENERIC, ERR_NOT_FOUND, SubsonicError, iso_time

if TYPE_CHECKING:
    from backend.app import AuretoneRuntime

logger = logging.getLogger(__name__)
T = TypeVar("T")

SUBSONIC_STOREFRONTS = ("TW", "US", "HK", "CN", "JP")
APPLE_DEADLINE_SECS = 8.0  # mobile clients give up on slow answers; local results must still get through
CATALOG_SEARCH_LIMIT = 25  # Apple returns no more per kind
COVER_SIZES = (160, 300, 600, 1200)
COVER_CACHE_BYTES = 48 * 1024 * 1024
ARTWORK_URLS = 5000
ALBUM_LIMIT = 500
SF_PATTERN = "|".join(sorted({cc.lower() for cc in STOREFRONT_COUNTRY_CODES.values()}))
SONG_ID_RE = re.compile(r"^am-song-([0-9]{1,20})\Z")
ARTIST_ID_RE = re.compile(rf"^am-artist-({SF_PATTERN})-([0-9]{{1,20}})\Z")
ALBUM_ID_RE = re.compile(rf"^am-album-({SF_PATTERN})-([0-9]{{1,20}})\Z")
# Some clients request covers by the ID of the artist or album itself.
CATALOG_ART_ID_RE = re.compile(rf"^am-(artist|album)(?:-art)?-({SF_PATTERN})-([0-9]{{1,20}})\Z")
CHART_ID_RE = re.compile(rf"^am-chart-top-({SF_PATTERN})\Z")
CURATED_ID_RE = re.compile(rf"^am-pl-({SF_PATTERN})-(pl\.[A-Za-z0-9._-]+)\Z")


def _digest(*parts: str) -> str:
    return hashlib.sha1("\x1f".join(parts).encode("utf-8"), usedforsecurity=False).hexdigest()[:20]


def album_id(artist_norm: str, album: str) -> str:
    return "al-" + _digest(artist_norm, album)


def artist_id(artist_norm: str) -> str:
    return "ar-" + _digest(artist_norm)


def catalog_artist_id(sf: str, apple_id: str) -> str | None:
    return f"am-artist-{sf.lower()}-{apple_id}" if apple_id else None


def catalog_album_id(sf: str, apple_id: str) -> str | None:
    return f"am-album-{sf.lower()}-{apple_id}" if apple_id else None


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

    def covers(self, catalog_album: dict[str, Any]) -> bool:
        """Whether this has every song of the catalog album. Playing one song on demand creates an album of one song;
        then the rest must stay within reach through the catalog album."""
        return self.song_count >= catalog_album["track_count"] > 0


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
    albums_by_name: dict[tuple[str, str], Album]  # keyed by normalized artist and title

    def find_album(self, artist: str, name: str) -> Album | None:
        return self.albums_by_name.get((normalize_artist_token(artist), normalize_title(name)))


@dataclass(frozen=True)
class SearchHits:
    """Catalog search results. Entries are local objects where the library has them, else catalog metadata."""

    artists: list[Artist | dict[str, Any]] = field(default_factory=list)
    albums: list[Album | dict[str, Any]] = field(default_factory=list)
    songs: list[dict[str, Any]] = field(default_factory=list)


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
        self._artwork: OrderedDict[str, str] = OrderedDict()  # cover ID -> URL of artists and albums shown to clients
        self._artwork_lock = threading.Lock()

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
        by_name = {(a.artist_norm, normalize_title(a.name)): a for a in albums.values()}
        self._snapshot = Snapshot(generation, albums, artists, by_name)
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
        sid, sf = song["apple_song_id"], song["storefront"]
        alb_id, art_id = catalog_album_id(sf, song["album_id"]), catalog_artist_id(sf, song["artist_id"])
        return {
            "id": f"am-song-{sid}",
            "parent": alb_id,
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
            "albumId": alb_id,
            "artistId": art_id,
            "type": "music",
            "mediaType": "song",
            "isrc": [song["isrc"]] if song["isrc"] else [],
            "genres": [{"name": song["genre"]}] if song["genre"] else [],
            "artists": [{"id": art_id, "name": song["artist"]}] if art_id else [],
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

    # ---- catalog artists and albums ---------------------------------------

    def _remember_artwork(self, cover_id: str, url: str) -> str | None:
        """Note the image behind a cover ID a client is about to request, so that this takes no further lookup."""
        if not url:
            return None
        with self._artwork_lock:
            self._artwork[cover_id] = url
            self._artwork.move_to_end(cover_id)
            while len(self._artwork) > ARTWORK_URLS:
                self._artwork.popitem(last=False)
        return cover_id

    def catalog_artist_object(self, artist: dict[str, Any]) -> dict[str, Any]:
        key = f"{artist['storefront'].lower()}-{artist['artist_id']}"
        return {
            "id": f"am-artist-{key}",
            "name": artist["name"],
            "coverArt": self._remember_artwork(f"am-artist-art-{key}", artist["cover_url"]),
            "albumCount": len(artist["albums"]) if "albums" in artist else artist["album_count"],
        }

    def catalog_album_object(self, album: dict[str, Any], *, artist_apple_id: str = "") -> dict[str, Any]:
        key = f"{album['storefront'].lower()}-{album['album_id']}"
        art_id = catalog_artist_id(album["storefront"], album["artist_id"] or artist_apple_id)
        tracks = album.get("tracks") or []
        released = album["release_date"]
        return {
            "id": f"am-album-{key}",
            "name": album["name"],
            "artist": album["artist"],
            "artistId": art_id,
            "coverArt": self._remember_artwork(f"am-album-art-{key}", album["cover_url"]),
            "songCount": len(tracks) or album["track_count"],
            "duration": round(sum(t["duration_ms"] for t in tracks) / 1000),
            # Mandatory, and clients sort by it: an album that is not in the library dates from its release.
            "created": f"{released}T00:00:00Z" if re.fullmatch(r"\d{4}-\d\d-\d\d", released) else iso_time(0),
            "year": _year(released),
            "genre": album["genre"] or None,
            "genres": [{"name": album["genre"]}] if album["genre"] else [],
            "artists": [{"id": art_id, "name": album["artist"]}] if art_id else [],
            "displayArtist": album["artist"],
        }

    def any_artist_object(self, artist: Artist | dict[str, Any], marks: UserMarks) -> dict[str, Any]:
        return self.artist_object(artist, marks) if isinstance(artist, Artist) else self.catalog_artist_object(artist)

    def any_album_object(
        self, album: Album | dict[str, Any], marks: UserMarks, *, folder: bool = False, artist_apple_id: str = ""
    ) -> dict[str, Any]:
        if isinstance(album, Album):
            return self.album_directory(album, marks) if folder else self.album_object(album, marks)
        item = self.catalog_album_object(album, artist_apple_id=artist_apple_id)
        if folder:
            item |= {"parent": item["artistId"], "isDir": True, "title": album["name"], "album": album["name"]}
        return item

    def _catalog(self, load: Callable[[], T | None], missing: str) -> T:
        """Run a catalog request a client is waiting for: "not found" and "Apple is unreachable" are different errors."""
        failed = object()
        result = self._within_deadline(load, failed)
        if result is failed:
            raise SubsonicError(ERR_GENERIC, "Apple Music 目录暂时不可用，请稍后再试")
        if result is None:
            raise SubsonicError(ERR_NOT_FOUND, missing)
        return result  # type: ignore[return-value]

    def catalog_artist(self, id_: str) -> dict[str, Any]:
        """Catalog artist with ``albums``, each of which is a local ``Album`` once the library has all its songs."""
        match = ARTIST_ID_RE.match(id_)
        if not match:
            raise SubsonicError(ERR_NOT_FOUND, "艺人不存在")
        sf, lang = match.group(1).upper(), self.rt.ondemand.metadata_lang()
        artist = self._catalog(lambda: self.rt.amp.cached_artist(match.group(2), sf, lang), "艺人不存在")
        snap = self.snapshot()
        albums: list[Album | dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for album in artist["albums"]:
            key = (normalize_artist_token(album["artist"]), normalize_title(album["name"]))
            if key in seen:  # e.g. the explicit and the clean edition
                continue
            seen.add(key)
            local = snap.albums_by_name.get(key)
            albums.append(local if local and local.covers(album) else album)
        return {**artist, "albums": albums}

    def catalog_album(self, id_: str) -> dict[str, Any]:
        """Catalog album with its ``tracks``."""
        match = ALBUM_ID_RE.match(id_)
        if not match:
            raise SubsonicError(ERR_NOT_FOUND, "专辑不存在")
        sf, lang = match.group(1).upper(), self.rt.ondemand.metadata_lang()
        return self._catalog(lambda: self.rt.amp.cached_album(match.group(2), sf, lang), "专辑不存在")

    def catalog_album_songs(self, album: dict[str, Any], marks: UserMarks) -> list[dict[str, Any]]:
        return [self.any_song_object(item, marks) for item in self.merge_library(album["tracks"])]

    @staticmethod
    def artwork_urls(url: str) -> dict[str, str]:
        """Links of artistInfo and albumInfo. Clients load them from Apple's public CDN directly."""
        sizes = {"smallImageUrl": 160, "mediumImageUrl": 300, "largeImageUrl": 1200}
        return {name: resize_artwork(url, px) for name, px in sizes.items()} if url.startswith("https://") else {}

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

    def search_tracks(self, query: str, limit: int, offset: int) -> list[dict[str, Any]]:
        """Every word (or pinyin initials/full pinyin) must match title, artist or album. Empty query lists everything."""
        clause, args, parsed = build_track_sql_filter(query, strip_quotes=True)
        order_sql = "ORDER BY album_artist, release_date DESC, album, disc_no, track_no, id"
        if parsed.is_empty:
            with self.db.read() as conn:
                rows = conn.execute(
                    f"SELECT * FROM tracks WHERE {clause} {order_sql} LIMIT ? OFFSET ?",
                    [*args, limit, offset],
                ).fetchall()
            return [dict(r) for r in rows]

        with self.db.read() as conn:
            candidates = conn.execute(f"SELECT * FROM tracks WHERE {clause} {order_sql}", args).fetchall()
        scored = [
            (rank, r)
            for r in candidates
            if (
                rank := score_entity_search(
                    r["title"],
                    track_secondary_fields(r["artist"], r["album"], r["album_artist"]),
                    parsed,
                )
            )
            is not None
        ]
        scored.sort(key=lambda pair: pair[0])
        return [dict(r) for _, r in scored[offset : offset + limit]]

    def search_albums(self, query: str) -> list[Album]:
        parsed = parse_search_query(query, strip_quotes=True)
        base = sorted(self.snapshot().albums.values(), key=lambda a: (a.artist, -(a.year or 0), a.name))
        if parsed.is_empty:
            return base
        scored = [
            (rank, a)
            for a in base
            if (rank := score_entity_search(a.name, (a.artist,), parsed)) is not None
        ]
        scored.sort(key=lambda pair: pair[0])
        return [a for _, a in scored]

    def search_artists(self, query: str) -> list[Artist]:
        parsed = parse_search_query(query, strip_quotes=True)
        base = sorted(self.snapshot().artists.values(), key=lambda a: a.name)
        if parsed.is_empty:
            return base
        scored = [
            (rank, a)
            for a in base
            if (rank := score_entity_search(a.name, (), parsed)) is not None
        ]
        scored.sort(key=lambda pair: pair[0])
        return [a for _, a in scored]

    def search_online(self, query: str, *, artists: int, albums: int, songs: int) -> SearchHits:
        """Catalog hits to list after the local ones; empty if Apple is unreachable.

        Songs and complete albums the library has are not repeated. If the local search missed them (other script or
        spelling), they come back as local objects. Artists always lead to their whole catalog as well.
        """
        sf, lang = self.storefront(), self.rt.ondemand.metadata_lang()
        page = self._within_deadline(
            lambda: self.rt.amp.search_catalog(query, sf, lang, artist_limit=artists, album_limit=albums, song_limit=songs), None
        )
        if not page:
            return SearchHits()
        merged = self.merge_library(page["songs"])
        # Apple may spell an artist differently (周杰倫 / 周杰伦); songs that are in the library tell who it is.
        aliases = {
            song["artist_id"]: row["album_artist_norm"]
            for song, row in zip(page["songs"], merged)
            if "file_path" in row and song["artist_id"] and song["artist"] == song["album_artist"]
        }
        return SearchHits(
            self._new_artists(query, page["artists"], aliases),
            self._new_albums(query, page["albums"], aliases),
            self._new_songs(query, merged),
        )

    def _new_artists(self, query: str, found: list[dict[str, Any]], aliases: dict[str, str]) -> list[Artist | dict[str, Any]]:
        local = self.snapshot().artists
        listed = {a.id for a in self.search_artists(query)}
        linked: set[str] = set()
        out: list[Artist | dict[str, Any]] = []
        for item in found:
            norms = (normalize_artist_token(item["name"]), aliases.get(item["artist_id"]))
            match = next((local[artist_id(n)] for n in norms if n and artist_id(n) in local), None)
            if match is None:
                out.append(item)
            elif match.id not in linked:
                linked.add(match.id)
                if match.id not in listed:
                    out.append(match)
                # The local artist only has what is in the library; this one, told apart by name, has everything.
                out.append({**item, "name": f"{item['name']} (Apple Music)"})
        return out

    def _new_albums(self, query: str, found: list[dict[str, Any]], aliases: dict[str, str]) -> list[Album | dict[str, Any]]:
        snap = self.snapshot()
        listed: set[Any] = {a.id for a in self.search_albums(query)}
        out: list[Album | dict[str, Any]] = []
        for item in found:
            match = snap.find_album(aliases.get(item["artist_id"]) or item["artist"], item["name"])
            local = match if match and match.covers(item) else None
            key = local.id if local else (normalize_artist_token(item["artist"]), normalize_title(item["name"]))
            if key not in listed:
                listed.add(key)
                out.append(local or item)
        return out

    def _new_songs(self, query: str, merged: list[dict[str, Any]]) -> list[dict[str, Any]]:
        parsed = parse_search_query(query, strip_quotes=True)
        already_listed = {
            m["id"]
            for m in merged
            if "file_path" in m
            and score_entity_search(
                m["title"],
                track_secondary_fields(m["artist"], m["album"], m["album_artist"]),
                parsed,
            )
            is not None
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

    def chart_storefronts(self) -> list[str]:
        """Storefronts whose top songs charts clients see: the admin's selection, else the one everything else uses."""
        chosen = self.rt.queue.current_settings().get("subsonic_chart_storefronts")
        valid = [sf for sf in chosen if sf in SUBSONIC_STOREFRONTS] if isinstance(chosen, list) else []
        return valid or [self.storefront()]

    def warm_playlists(self) -> None:
        self.rt.featured.warm(self.chart_storefronts(), self.storefront(), self.rt.ondemand.metadata_lang())

    def _virtual_playlist(
        self, id_: str, name: str, comment: str, cover: str | None, songs: list[dict[str, Any]], slot: Slot
    ) -> dict[str, Any]:
        """``songs`` may be empty while they are still loading; `changed` then moves on once they are there."""
        now = int(time.time())
        changed = iso_time(int(slot.changed_at) if slot.changed_at else now - now % 86400)
        return {
            "id": id_,
            "name": name,
            "comment": comment,
            "owner": "Apple Music",
            "public": True,
            "readonly": True,
            "songCount": len(songs),
            "duration": round(sum(s["duration_ms"] for s in songs) / 1000),
            "created": changed,
            "changed": changed,
            "validUntil": iso_time(now + int(DISCOVER_TTL_SECS)),
            "coverArt": cover,
        }

    def _chart_playlist(self, sf: str, slot: Slot) -> dict[str, Any]:
        low = sf.lower()
        return self._virtual_playlist(
            f"am-chart-top-{low}",
            f"[榜单] 热门单曲 Top {CHART_SIZE} ({sf})",
            f"Apple Music {sf} 官方热门单曲榜",
            f"am-plart-chart-{low}",
            slot.value or [],
            slot,
        )

    def _curated_playlist(self, sf: str, playlist: dict[str, Any], slot: Slot) -> dict[str, Any]:
        low, pid = sf.lower(), playlist["playlist_id"]
        return self._virtual_playlist(
            f"am-pl-{low}-{pid}",
            f"[精选] {playlist.get('name') or playlist['title']}",
            playlist.get("description") or playlist.get("curator_name") or playlist.get("curator") or "",
            f"am-plart-{low}-{pid}" if playlist["cover_url"] else None,
            slot.value["tracks"] if slot.value else [],
            slot,
        )

    def virtual_playlists(self) -> list[dict[str, Any]]:
        """Top songs charts and official curated playlists; empty if Apple is unreachable."""
        sf, deadline = self.storefront(), time.monotonic() + APPLE_DEADLINE_SECS
        charts, curated = self.rt.featured.overview(self.chart_storefronts(), sf, self.rt.ondemand.metadata_lang(), deadline)
        reachable = bool(curated) or any(slot.value for _, slot in charts)
        # A chart that is late, as opposed to failed or empty, is listed without songs: it will be there when opened.
        out = [self._chart_playlist(csf, slot) for csf, slot in charts if slot.value or (reachable and slot.pending)]
        return out + [self._curated_playlist(sf, playlist, slot) for playlist, slot in curated]

    @staticmethod
    def is_virtual_playlist(id_: str) -> bool:
        return id_.startswith(("am-chart-", "am-pl-"))

    def virtual_playlist(self, id_: str, marks: UserMarks) -> dict[str, Any]:
        lang, deadline = self.rt.ondemand.metadata_lang(), time.monotonic() + APPLE_DEADLINE_SECS
        chart, curated = CHART_ID_RE.match(id_), CURATED_ID_RE.match(id_)
        if chart:
            sf = chart.group(1).upper()
            slot = self.rt.featured.chart(sf, lang, deadline)
        elif curated:
            sf = curated.group(1).upper()
            slot = self.rt.featured.detail(sf, curated.group(2), lang, deadline)
        else:
            raise SubsonicError(ERR_NOT_FOUND, "歌单不存在")
        if slot.missing:
            raise SubsonicError(ERR_NOT_FOUND, "歌单不存在")
        if slot.value is None:
            raise SubsonicError(ERR_GENERIC, "Apple Music 目录暂时不可用，请稍后再试")
        head = self._chart_playlist(sf, slot) if chart else self._curated_playlist(sf, slot.value, slot)
        songs = slot.value if chart else slot.value["tracks"]
        return {**head, "entry": [self.any_song_object(item, marks) for item in self.merge_library(songs)]}

    # ---- cover art --------------------------------------------------------

    def cover(self, id_: str, size: int) -> tuple[bytes, str]:
        """Return (image bytes, MIME type) of any cover ID, scaled to the nearest useful size."""
        px = next((s for s in COVER_SIZES if s >= size), COVER_SIZES[-1]) if size else COVER_SIZES[-1]
        catalog = id_.startswith(("am-art-", "am-plart-", "am-artist-", "am-album-"))
        source = self._catalog_cover_url(id_) if catalog else self._local_cover_hash(id_)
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
                return self.rt.amp.fetch_cover(resize_artwork(source, px))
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
        lang, deadline = self.rt.ondemand.metadata_lang(), time.monotonic() + APPLE_DEADLINE_SECS
        song = re.fullmatch(r"am-art-([0-9]{1,20})", id_)
        entity = CATALOG_ART_ID_RE.match(id_)
        chart = CHART_ID_RE.match(id_.replace("am-plart-chart-", "am-chart-top-", 1))
        curated = CURATED_ID_RE.match(id_.replace("am-plart-", "am-pl-", 1))
        try:
            if song:
                return self.rt.ondemand.lookup_song(song.group(1))["cover_url"]
            if entity:
                kind, sf, apple_id = entity.groups()
                with self._artwork_lock:
                    known = self._artwork.get(f"am-{kind}-art-{sf}-{apple_id}")
                load = self.rt.amp.artist_detail if kind == "artist" else self.rt.amp.cached_album
                return known or (load(apple_id, sf.upper(), lang) or {}).get("cover_url", "")
            if chart:
                songs = self.rt.featured.chart(chart.group(1).upper(), lang, deadline).value or []
                return next((s["cover_url"] for s in songs if s["cover_url"]), "")
            if curated:
                detail = self.rt.featured.detail(curated.group(1).upper(), curated.group(2), lang, deadline).value
                return detail["cover_url"] if detail else ""
        except Exception as exc:
            logger.warning("Resolving Apple artwork %s failed: %s", id_, exc)
        return ""
