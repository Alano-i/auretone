"""OpenSubsonic endpoints under /rest."""

from __future__ import annotations

import json
import logging
import random
import time
import uuid
from collections import defaultdict
from typing import TYPE_CHECKING, Any, Callable

from fastapi import APIRouter, Request, Response
from fastapi.concurrency import run_in_threadpool

from backend.apple.amp_client import AmpHttpError
from backend.pipeline.filters import clean_one_line, normalize_artist_token, normalize_title
from backend.pipeline.lyrics import parse_lrc, read_track_lyrics, resolve_music_file
from backend.pipeline.ondemand import OnDemandError
from backend.ratelimit import client_ip, format_wait_zh
from backend.streaming import file_response, is_continuation, transcode_response
from backend.subsonic.library import ALBUM_LIMIT, CATALOG_SEARCH_LIMIT, SONG_ID_RE, Album
from backend.subsonic.protocol import (
    ERR_AUTH_UNSUPPORTED,
    ERR_BAD_CREDENTIALS,
    ERR_FORBIDDEN,
    ERR_GENERIC,
    ERR_MISSING_PARAM,
    ERR_NOT_FOUND,
    Params,
    SubsonicError,
    iso_time,
    redact_access_log,
    render,
)

if TYPE_CHECKING:
    from backend.app import AuretoneRuntime

logger = logging.getLogger(__name__)
User = dict[str, Any]
Handler = Callable[[Params, User], "dict[str, Any] | Response"]

MUSIC_FOLDER_ID = 1
EXTENSIONS = {"formPost": [1], "songLyrics": [1], "transcodeOffset": [1]}
MP3_MAX_KBPS = 320


class SubsonicApi:
    def __init__(self, rt: AuretoneRuntime) -> None:
        self.rt = rt
        self.db = rt.db
        self.lib = rt.subsonic
        self.handlers: dict[str, Handler] = {
            "ping": lambda _p, _u: {},
            "getLicense": lambda _p, _u: {"license": {"valid": True}},
            "getUser": self.get_user,
            "getMusicFolders": lambda _p, _u: {"musicFolders": {"musicFolder": [{"id": MUSIC_FOLDER_ID, "name": "Music"}]}},
            "getScanStatus": self.get_scan_status,
            "getIndexes": self.get_indexes,
            "getMusicDirectory": self.get_music_directory,
            "getArtists": self.get_artists,
            "getArtist": self.get_artist,
            "getArtistInfo": lambda p, u: {"artistInfo": self.artist_info(p)},
            "getArtistInfo2": lambda p, u: {"artistInfo2": self.artist_info(p)},
            "getAlbum": self.get_album,
            "getAlbumInfo": self.get_album_info,
            "getAlbumInfo2": self.get_album_info,
            "getSong": self.get_song,
            "getAlbumList": self.get_album_list,
            "getAlbumList2": self.get_album_list2,
            "getRandomSongs": self.get_random_songs,
            "getSongsByGenre": self.get_songs_by_genre,
            "getStarred": self.get_starred,
            "getStarred2": self.get_starred2,
            "getGenres": self.get_genres,
            "getTopSongs": self.get_top_songs,
            "search2": self.search2,
            "search3": self.search3,
            "getPlaylists": self.get_playlists,
            "getPlaylist": self.get_playlist,
            "createPlaylist": self.create_playlist,
            "updatePlaylist": self.update_playlist,
            "deletePlaylist": self.delete_playlist,
            "getCoverArt": self.get_cover_art,
            "getLyrics": self.get_lyrics,
            "getLyricsBySongId": self.get_lyrics_by_song_id,
            "star": self.star,
            "unstar": self.unstar,
            "scrobble": self.scrobble,
        }

    # ---- request handling -------------------------------------------------

    async def dispatch(self, endpoint: str, request: Request) -> Response:
        name = endpoint.removesuffix(".view")
        params = Params(list(request.query_params.multi_items()))
        try:
            params = await Params.from_request(request)
            if name == "getOpenSubsonicExtensions":  # public by specification
                extensions = [{"name": n, "versions": v} for n, v in EXTENSIONS.items()]
                return render(params, {"openSubsonicExtensions": extensions})
            user = await run_in_threadpool(self.authenticate, params, client_ip(request))
            if name in ("stream", "download"):
                return await self.stream(name, params, user, request)
            if name == "getAlbum":
                result = await run_in_threadpool(self.get_album, params, user, prepare=request.method != "HEAD")
                return render(params, result)
            handler = self.handlers.get(name)
            if not handler:
                raise SubsonicError(ERR_GENERIC, f"不支持的接口：{name[:64]}", http_status=404)
            result = await run_in_threadpool(handler, params, user)
            return result if isinstance(result, Response) else render(params, result)
        except SubsonicError as exc:
            error = exc
        except OnDemandError as exc:
            code = {403: ERR_FORBIDDEN, 404: ERR_NOT_FOUND}.get(exc.status, ERR_GENERIC)
            message = f"User is not authorized: {exc.message}" if code == ERR_FORBIDDEN else exc.message
            error = SubsonicError(code, message)
        except (AmpHttpError, OSError) as exc:
            logger.warning("Subsonic %s failed: %s", name, exc)
            error = SubsonicError(ERR_GENERIC, "Apple Music 目录或存储暂时不可用，请稍后再试")
        except Exception:
            logger.exception("Subsonic %s failed", name)
            error = SubsonicError(ERR_GENERIC, "服务器内部错误")
        return render(params, error=error)

    def authenticate(self, params: Params, ip: str = "unknown") -> User:
        if params.has("apiKey"):
            raise SubsonicError(ERR_AUTH_UNSUPPORTED, "不支持 API Key 认证，请使用客户端口令")
        username = params.require("u")
        password, token, salt = params.get("p"), params.get("t"), params.get("s")
        if not password and not (token and salt):
            raise SubsonicError(ERR_MISSING_PARAM, "缺少认证参数：t 与 s，或 p")
        wait = self.rt.rate_limiter.check("subsonic", ip, username)
        if wait:
            raise SubsonicError(ERR_GENERIC, f"认证失败次数过多，请 {format_wait_zh(wait)}后再试")
        user = self.rt.auth.authenticate_subsonic(username, password=password, token=token, salt=salt)
        if not user:
            # Stale players retrying a recently replaced password still get error 40, but do not trip the
            # rate limiter so updated devices sharing the same Docker bridge / proxy IP keep working.
            if not self.rt.auth.matches_retired_subsonic_password(
                username, password=password, token=token, salt=salt
            ):
                self.rt.rate_limiter.record_failure("subsonic", ip, username)
            raise SubsonicError(
                ERR_BAD_CREDENTIALS,
                "Wrong username or password：请检查 Auretone 账号弹窗中的客户端口令（默认使用专用口令；开启同步后与网页登录密码相同）",
            )
        # Do not clear the Subsonic failure window on success (sliding window expiry only).
        return user

    # ---- system -----------------------------------------------------------

    def get_user(self, params: Params, user: User) -> dict[str, Any]:
        name = params.get("username") or user["username"]
        if name.lower() != user["username"].lower():
            if user["role"] != "admin":
                raise SubsonicError(ERR_FORBIDDEN, "User is not authorized：只能查看自己的账号")
            user = next((u for u in self.rt.auth.list_users() if u["username"].lower() == name.lower()), {})
            if not user:
                raise SubsonicError(ERR_NOT_FOUND, "用户不存在")
        return {
            "user": {
                "username": user["username"],
                "scrobblingEnabled": True,
                "adminRole": user["role"] == "admin",
                "settingsRole": False,
                "downloadRole": True,
                "uploadRole": False,
                "playlistRole": True,
                "coverArtRole": False,
                "commentRole": False,
                "podcastRole": False,
                "streamRole": True,
                "jukeboxRole": False,
                "shareRole": False,
                "videoConversionRole": False,
                "folder": [MUSIC_FOLDER_ID],
            }
        }

    def get_scan_status(self, _params: Params, _user: User) -> dict[str, Any]:
        with self.db.read() as conn:
            count = conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
        return {"scanStatus": {"scanning": False, "count": int(count)}}

    # ---- browsing ---------------------------------------------------------

    def _artist_index(self, user: User) -> list[dict[str, Any]]:
        marks = self.lib.marks(user["id"])
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for artist in sorted(self.lib.snapshot().artists.values(), key=lambda a: a.name.lower()):
            groups[artist.initial].append(self.lib.artist_object(artist, marks))
        return [{"name": k, "artist": groups[k]} for k in sorted(groups, key=lambda k: (k == "#", k))]

    def get_artists(self, _params: Params, user: User) -> dict[str, Any]:
        return {"artists": {"ignoredArticles": "", "index": self._artist_index(user)}}

    def get_indexes(self, params: Params, user: User) -> dict[str, Any]:
        with self.db.read() as conn:
            changed_ms = int(conn.execute("SELECT COALESCE(MAX(updated_at), 0) FROM tracks").fetchone()[0]) * 1000
        since = params.integer("ifModifiedSince", 0, hi=10**14)
        index = [] if since and changed_ms <= since else self._artist_index(user)
        return {"indexes": {"lastModified": changed_ms, "ignoredArticles": "", "index": index}}

    def get_music_directory(self, params: Params, user: User) -> dict[str, Any]:
        id_ = params.require("id")
        marks = self.lib.marks(user["id"])
        if id_.startswith("am-artist-"):
            online = self.lib.catalog_artist(id_)
            children = [
                self.lib.any_album_object(a, marks, folder=True, artist_apple_id=online["artist_id"]) for a in online["albums"]
            ]
            return {"directory": {"id": id_, "name": online["name"], "child": children}}
        if id_.startswith("am-album-"):
            online = self.lib.catalog_album(id_)
            parent = self.lib.catalog_album_object(online)["artistId"]
            songs = self.lib.catalog_album_songs(online, marks)
            self._remember_album(user, id_, songs, online)
            return {"directory": {"id": id_, "parent": parent, "name": online["name"], "child": songs}}
        if id_.startswith("ar-"):
            artist = self.lib.artist(id_)
            children = [self.lib.album_directory(a, marks) for a in artist.albums]
            return {"directory": {"id": id_, "name": artist.name, "child": children}}
        album = self.lib.album(id_)
        songs = [self.lib.song_object(t, marks) for t in self.lib.album_tracks(album)]
        self._remember_album(user, id_, songs)
        return {"directory": {"id": id_, "parent": album.artist_id, "name": album.name, "child": songs}}

    def get_artist(self, params: Params, user: User) -> dict[str, Any]:
        id_ = params.require("id")
        marks = self.lib.marks(user["id"])
        if id_.startswith("am-artist-"):
            online = self.lib.catalog_artist(id_)
            albums = [self.lib.any_album_object(a, marks, artist_apple_id=online["artist_id"]) for a in online["albums"]]
            return {"artist": {**self.lib.catalog_artist_object(online), "album": albums}}
        artist = self.lib.artist(id_)
        albums = [self.lib.album_object(a, marks) for a in artist.albums]
        return {"artist": {**self.lib.artist_object(artist, marks), "album": albums}}

    def artist_info(self, params: Params) -> dict[str, Any]:
        """Portrait and biography of a catalog artist. Nothing of the kind is stored for local ones, which must merely exist."""
        id_ = params.require("id")
        if id_.startswith("am-artist-"):
            artist = self.lib.catalog_artist(id_)
            return {"biography": artist["bio"] or None, **self.lib.artwork_urls(artist["cover_url"]), "similarArtist": []}
        if id_.startswith("ar-"):
            self.lib.artist(id_)
        elif id_.startswith("am-album-"):
            self.lib.catalog_album(id_)
        else:
            self.lib.album(id_) if id_.startswith("al-") else self.lib.require_track(id_)
        return {"similarArtist": []}

    def _remember_album(self, user: User, id_: str, songs: list[dict[str, Any]], online: dict[str, Any] | None = None) -> None:
        source = {"album_id": online["album_id"], "storefront": online["storefront"]} if online else {}
        self.rt.ondemand.contexts.remember(user["id"], "album", id_, songs, **source)

    def get_album(self, params: Params, user: User, *, prepare: bool = True) -> dict[str, Any]:
        id_ = params.require("id")
        marks = self.lib.marks(user["id"])
        if id_.startswith("am-album-"):
            online = self.lib.catalog_album(id_)
            songs = self.lib.catalog_album_songs(online, marks)
            self._remember_album(user, id_, songs, online)
            if prepare:
                album_key = f"{online['storefront'].upper()}:{online['album_id']}"
                self.rt.ondemand.on_open_album(user, album_key, songs, storefront=online["storefront"])
            return {"album": {**self.lib.catalog_album_object(online), "song": songs}}
        album = self.lib.album(id_)
        songs = [self.lib.song_object(t, marks) for t in self.lib.album_tracks(album)]
        self._remember_album(user, id_, songs)
        return {"album": {**self.lib.album_object(album, marks), "song": songs}}

    def get_album_info(self, params: Params, _user: User) -> dict[str, Any]:
        id_ = params.require("id")
        if id_.startswith("am-album-"):
            album = self.lib.catalog_album(id_)
            return {"albumInfo": {"notes": album["notes"] or None, **self.lib.artwork_urls(album["cover_url"])}}
        self.lib.album(id_) if id_.startswith("al-") else self.lib.require_track(id_)
        return {"albumInfo": {}}

    def get_song(self, params: Params, user: User) -> dict[str, Any]:
        id_ = params.require("id")
        marks = self.lib.marks(user["id"])
        virtual = SONG_ID_RE.match(id_)
        if virtual and not self.lib.track(id_):
            return {"song": self.lib.virtual_song_object(self.rt.ondemand.lookup_song(virtual.group(1)))}
        return {"song": self.lib.song_object(self.lib.require_track(id_), marks)}

    def _album_list(self, params: Params, user: User) -> list[Album]:
        kind = params.require("type")
        marks = self.lib.marks(user["id"])
        albums = sorted(self.lib.snapshot().albums.values(), key=lambda a: (a.initial, a.artist, a.name))
        if kind == "random":
            random.shuffle(albums)
        elif kind == "newest":
            albums.sort(key=lambda a: a.created_at, reverse=True)
        elif kind in ("recent", "frequent"):
            rank = 1 if kind == "recent" else 0
            albums = sorted((a for a in albums if a.id in marks.album_plays), key=lambda a: marks.album_plays[a.id][rank], reverse=True)
        elif kind == "starred":
            albums = sorted((a for a in albums if a.id in marks.starred_albums), key=lambda a: marks.starred_albums[a.id], reverse=True)
        elif kind == "alphabeticalByName":
            albums.sort(key=lambda a: a.name.lower())
        elif kind == "byYear":
            params.require("fromYear"), params.require("toYear")
            first, last = params.integer("fromYear", 0), params.integer("toYear", 0)
            lo, hi = min(first, last), max(first, last)
            albums = sorted((a for a in albums if a.year and lo <= a.year <= hi), key=lambda a: a.year or 0, reverse=first > last)
        elif kind == "byGenre":
            genre = params.require("genre")
            albums = [a for a in albums if a.genre == genre]
        elif kind == "highest":  # there are no ratings
            albums = []
        elif kind != "alphabeticalByArtist":
            raise SubsonicError(ERR_GENERIC, f"不支持的列表类型：{kind[:32]}")
        offset = params.integer("offset", 0)
        return albums[offset : offset + params.integer("size", 10, hi=ALBUM_LIMIT)]

    def get_album_list(self, params: Params, user: User) -> dict[str, Any]:
        marks = self.lib.marks(user["id"])
        return {"albumList": {"album": [self.lib.album_directory(a, marks) for a in self._album_list(params, user)]}}

    def get_album_list2(self, params: Params, user: User) -> dict[str, Any]:
        marks = self.lib.marks(user["id"])
        return {"albumList2": {"album": [self.lib.album_object(a, marks) for a in self._album_list(params, user)]}}

    def get_random_songs(self, params: Params, user: User) -> dict[str, Any]:
        where, args = ["1=1"], []
        if params.get("genre"):
            where.append("genre = ?")
            args.append(params.get("genre"))
        if params.get("fromYear"):
            where.append("CAST(substr(release_date, 1, 4) AS INTEGER) >= ?")
            args.append(params.integer("fromYear", 0))
        if params.get("toYear"):
            where.append("CAST(substr(release_date, 1, 4) AS INTEGER) BETWEEN 1 AND ?")
            args.append(params.integer("toYear", 0))
        rows = self.lib.tracks(" AND ".join(where), args, order="RANDOM()", limit=params.integer("size", 10, hi=500))
        marks = self.lib.marks(user["id"])
        return {"randomSongs": {"song": [self.lib.song_object(t, marks) for t in rows]}}

    def get_songs_by_genre(self, params: Params, user: User) -> dict[str, Any]:
        rows = self.lib.tracks(
            "genre = ?",
            (params.require("genre"),),
            order="album_artist, album, disc_no, track_no, id",
            limit=params.integer("count", 10, hi=500),
            offset=params.integer("offset", 0),
        )
        marks = self.lib.marks(user["id"])
        return {"songsByGenre": {"song": [self.lib.song_object(t, marks) for t in rows]}}

    def get_genres(self, _params: Params, _user: User) -> dict[str, Any]:
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT genre, COUNT(*) AS songs, COUNT(DISTINCT album_artist_norm || '|' || album) AS albums "
                "FROM tracks WHERE genre != '' GROUP BY genre ORDER BY songs DESC, genre"
            ).fetchall()
        return {
            "genres": {"genre": [{"value": r["genre"], "songCount": int(r["songs"]), "albumCount": int(r["albums"])} for r in rows]}
        }

    def get_top_songs(self, params: Params, user: User) -> dict[str, Any]:
        """The artist's songs in the library, most played (by all users) first."""
        norm = normalize_artist_token(params.require("artist"))
        rows = self.lib.tracks(
            "album_artist_norm = ?",
            (norm,),
            order="(SELECT COUNT(*) FROM user_play_history h WHERE h.track_id = tracks.id) DESC, release_date DESC, track_no, id",
            limit=params.integer("count", 50, hi=500),
        )
        marks = self.lib.marks(user["id"])
        return {"topSongs": {"song": [self.lib.song_object(t, marks) for t in rows]}}

    # ---- favorites and play history ---------------------------------------

    def _starred(self, user: User, *, folders: bool) -> dict[str, Any]:
        marks, snap = self.lib.marks(user["id"]), self.lib.snapshot()

        def newest_first(starred: dict[str, int]) -> list[str]:
            return sorted(starred, key=lambda k: starred[k], reverse=True)

        songs = self.lib.tracks("id IN (SELECT track_id FROM user_favorites WHERE user_id = ?)", (user["id"],), order="id")
        songs.sort(key=lambda t: marks.starred.get(t["id"], 0), reverse=True)
        album_form = self.lib.album_directory if folders else self.lib.album_object
        return {
            "artist": [self.lib.artist_object(snap.artists[k], marks) for k in newest_first(marks.starred_artists) if k in snap.artists],
            "album": [album_form(snap.albums[k], marks) for k in newest_first(marks.starred_albums) if k in snap.albums],
            "song": [self.lib.song_object(t, marks) for t in songs],
        }

    def get_starred(self, _params: Params, user: User) -> dict[str, Any]:
        return {"starred": self._starred(user, folders=True)}

    def get_starred2(self, _params: Params, user: User) -> dict[str, Any]:
        return {"starred2": self._starred(user, folders=False)}

    def _star_targets(self, params: Params) -> list[str]:
        """Track IDs meant by id/albumId/artistId; favorites are stored per track."""
        ids = params.all("id") + params.all("albumId") + params.all("artistId")
        if not ids:
            raise SubsonicError(ERR_MISSING_PARAM, "缺少必需参数：id、albumId 或 artistId")
        targets: list[str] = []
        for id_ in ids:
            if id_.startswith("al-"):
                targets += [t["id"] for t in self.lib.album_tracks(self.lib.album(id_))]
            elif id_.startswith("ar-"):
                targets += [t["id"] for t in self.lib.artist_tracks(self.lib.artist(id_))]
            else:
                targets.append(self.lib.require_track(id_)["id"])
        return targets

    def star(self, params: Params, user: User) -> dict[str, Any]:
        targets, now = self._star_targets(params), int(time.time())
        with self.db.write() as conn:
            conn.executemany(
                "INSERT OR IGNORE INTO user_favorites (user_id, track_id, created_at) VALUES (?, ?, ?)",
                [(user["id"], tid, now) for tid in targets],
            )
        return {}

    def unstar(self, params: Params, user: User) -> dict[str, Any]:
        targets = self._star_targets(params)
        with self.db.write() as conn:
            conn.executemany(
                "DELETE FROM user_favorites WHERE user_id = ? AND track_id = ?", [(user["id"], tid) for tid in targets]
            )
        return {}

    def scrobble(self, params: Params, user: User) -> dict[str, Any]:
        params.require("id")
        ids = params.all("id")
        if not params.flag("submission", True):  # a "now playing" notice, not a finished play
            for id_ in ids:
                if not SONG_ID_RE.match(id_) and not self.lib.track(id_):
                    raise SubsonicError(ERR_NOT_FOUND, "曲目不存在")
            client = f"subsonic:{params.get('c').strip().lower()}"
            self.rt.ondemand.on_now_playing(user, ids[0], client=client)
            return {}
        now = int(time.time())
        times = params.all("time")
        entries: list[tuple[str, str, int]] = []
        for i, id_ in enumerate(ids):
            try:
                played_at = min(now, int(times[i]) // 1000) if i < len(times) else now
            except ValueError:
                raise SubsonicError(ERR_GENERIC, "参数 time 必须是毫秒时间戳") from None
            row = self.lib.track(id_)
            if row:
                entries.append((user["id"], row["id"], played_at))
            elif not SONG_ID_RE.match(id_):
                raise SubsonicError(ERR_NOT_FOUND, "曲目不存在")
        with self.db.write() as conn:
            conn.executemany("INSERT INTO user_play_history (user_id, track_id, played_at) VALUES (?, ?, ?)", entries)
        return {}

    # ---- search -----------------------------------------------------------

    def _search(self, params: Params, user: User, *, folders: bool) -> dict[str, Any]:
        """Local results, then catalog artists, albums and songs that are not in the library.

        The offsets page through local results only. Catalog hits come on top of the first page, because a client
        that fills its page with local hits would otherwise never show them.
        """
        query = params.get("query")
        marks = self.lib.marks(user["id"])
        artist_count, artist_offset = params.integer("artistCount", 20, hi=500), params.integer("artistOffset", 0)
        album_count, album_offset = params.integer("albumCount", 20, hi=500), params.integer("albumOffset", 0)
        song_count, song_offset = params.integer("songCount", 20, hi=500), params.integer("songOffset", 0)

        artists: list[Any] = self.lib.search_artists(query)[artist_offset : artist_offset + artist_count] if artist_count else []
        albums: list[Any] = self.lib.search_albums(query)[album_offset : album_offset + album_count] if album_count else []
        songs = self.lib.search_tracks(query, song_count, song_offset) if song_count else []
        # Clients list everything with an empty query; that must stay local.
        wanted = {
            "artists": 0 if artist_offset else min(CATALOG_SEARCH_LIMIT, artist_count),
            "albums": 0 if album_offset else min(CATALOG_SEARCH_LIMIT, album_count),
            "songs": 0 if song_offset else min(CATALOG_SEARCH_LIMIT, song_count),
        }
        if query.strip(' "') and any(wanted.values()):
            online = self.lib.search_online(query.strip(), **wanted)
            artists, albums, songs = artists + online.artists, albums + online.albums, songs + online.songs
        return {
            "artist": [self.lib.any_artist_object(a, marks) for a in artists],
            "album": [self.lib.any_album_object(a, marks, folder=folders) for a in albums],
            "song": [self.lib.any_song_object(s, marks) for s in songs],
        }

    def search2(self, params: Params, user: User) -> dict[str, Any]:
        return {"searchResult2": self._search(params, user, folders=True)}

    def search3(self, params: Params, user: User) -> dict[str, Any]:
        return {"searchResult3": self._search(params, user, folders=False)}

    # ---- playlists --------------------------------------------------------

    def _playlist_heads(self, user: User, where: str, args: list[Any]) -> list[dict[str, Any]]:
        with self.db.read() as conn:
            rows = conn.execute(
                f"""
                SELECT p.*, u.username, COUNT(t.id) AS songs, COALESCE(SUM(t.duration_ms), 0) AS duration_ms,
                       MAX(t.cover_hash) AS cover_hash
                FROM user_playlists p JOIN users u ON u.id = p.user_id
                LEFT JOIN user_playlist_items i ON i.playlist_id = p.id LEFT JOIN tracks t ON t.id = i.track_id
                WHERE {where} GROUP BY p.id ORDER BY p.user_id != ?, p.name COLLATE NOCASE
                """,
                [*args, user["id"]],
            ).fetchall()
        return [
            {
                "id": r["id"],
                "name": r["name"],
                "comment": r["comment"],
                "owner": r["username"],
                "public": bool(r["is_public"]),
                "readonly": r["user_id"] != user["id"],
                "songCount": int(r["songs"]),
                "duration": round(r["duration_ms"] / 1000),
                "created": iso_time(r["created_at"]),
                "changed": iso_time(r["updated_at"]),
                "coverArt": r["id"] if r["cover_hash"] else None,
            }
            for r in rows
        ]

    def get_playlists(self, params: Params, user: User) -> dict[str, Any]:
        other = params.get("username")
        if other and other.lower() != user["username"].lower():
            if user["role"] != "admin":
                raise SubsonicError(ERR_FORBIDDEN, "User is not authorized：只能查看自己的歌单")
            return {"playlists": {"playlist": self._playlist_heads(user, "u.username = ?", [other])}}
        own = self._playlist_heads(user, "(p.user_id = ? OR p.is_public = 1)", [user["id"]])
        return {"playlists": {"playlist": own + self.lib.virtual_playlists()}}

    def _playlist(self, id_: str, user: User) -> dict[str, Any]:
        heads = self._playlist_heads(user, "p.id = ? AND (p.user_id = ? OR p.is_public = 1)", [id_, user["id"]])
        if not heads:
            raise SubsonicError(ERR_NOT_FOUND, "歌单不存在")
        with self.db.read() as conn:
            rows = conn.execute(
                "SELECT t.* FROM user_playlist_items i JOIN tracks t ON t.id = i.track_id WHERE i.playlist_id = ? ORDER BY i.position",
                (id_,),
            ).fetchall()
        marks = self.lib.marks(user["id"])
        return {"playlist": {**heads[0], "entry": [self.lib.song_object(r, marks) for r in rows]}}

    def get_playlist(self, params: Params, user: User) -> dict[str, Any]:
        id_ = params.require("id")
        if self.lib.is_virtual_playlist(id_):
            result = {"playlist": self.lib.virtual_playlist(id_, self.lib.marks(user["id"]))}
        else:
            result = self._playlist(id_, user)
        self.rt.ondemand.contexts.remember(user["id"], "playlist", id_, result["playlist"]["entry"])
        return result

    def _playlist_track_ids(self, ids: list[str]) -> list[str]:
        return [self.lib.require_track(id_)["id"] for id_ in ids]

    def _require_own_playlist(self, id_: str, user: User) -> None:
        if self.lib.is_virtual_playlist(id_):
            raise SubsonicError(ERR_FORBIDDEN, "User is not authorized：官方榜单与精选歌单为只读")
        with self.db.read() as conn:
            row = conn.execute("SELECT user_id, is_public FROM user_playlists WHERE id = ?", (id_,)).fetchone()
        if not row or (row["user_id"] != user["id"] and not row["is_public"]):
            raise SubsonicError(ERR_NOT_FOUND, "歌单不存在")
        if row["user_id"] != user["id"]:
            raise SubsonicError(ERR_FORBIDDEN, "User is not authorized：只能修改自己的歌单")

    @staticmethod
    def _write_items(conn: Any, playlist_id: str, entries: list[tuple[str, int]]) -> None:
        conn.execute("DELETE FROM user_playlist_items WHERE playlist_id = ?", (playlist_id,))
        conn.executemany(
            "INSERT INTO user_playlist_items (playlist_id, position, track_id, added_at) VALUES (?, ?, ?, ?)",
            [(playlist_id, i, tid, added_at) for i, (tid, added_at) in enumerate(entries)],
        )

    def create_playlist(self, params: Params, user: User) -> dict[str, Any]:
        """Create a playlist, or replace the songs of an existing one when playlistId is given."""
        id_, name, now = params.get("playlistId"), clean_one_line(params.get("name"), 200), int(time.time())
        if id_:
            self._require_own_playlist(id_, user)
        elif not name:
            raise SubsonicError(ERR_MISSING_PARAM, "缺少必需参数：name")
        entries = [(tid, now) for tid in self._playlist_track_ids(params.all("songId"))]
        with self.db.write() as conn:
            if id_:
                conn.execute(
                    "UPDATE user_playlists SET name = COALESCE(NULLIF(?, ''), name), updated_at = ? WHERE id = ?", (name, now, id_)
                )
            else:
                id_ = f"pl-{uuid.uuid4().hex[:16]}"
                conn.execute(
                    "INSERT INTO user_playlists (id, user_id, name, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (id_, user["id"], name, now, now),
                )
            self._write_items(conn, id_, entries)
        return self._playlist(id_, user)

    def update_playlist(self, params: Params, user: User) -> dict[str, Any]:
        id_, now = params.require("playlistId"), int(time.time())
        self._require_own_playlist(id_, user)
        added = [(tid, now) for tid in self._playlist_track_ids(params.all("songIdToAdd"))]
        try:
            removed = {int(i) for i in params.all("songIndexToRemove")}
        except ValueError:
            raise SubsonicError(ERR_GENERIC, "参数 songIndexToRemove 必须是整数") from None
        with self.db.write() as conn:
            if clean_one_line(params.get("name")):
                conn.execute("UPDATE user_playlists SET name = ? WHERE id = ?", (clean_one_line(params.get("name"), 200), id_))
            if params.has("comment"):
                conn.execute("UPDATE user_playlists SET comment = ? WHERE id = ?", (params.get("comment")[:2000], id_))
            if params.get("public"):
                conn.execute("UPDATE user_playlists SET is_public = ? WHERE id = ?", (int(params.flag("public")), id_))
            if removed or added:
                current = conn.execute(
                    "SELECT track_id, added_at FROM user_playlist_items WHERE playlist_id = ? ORDER BY position", (id_,)
                ).fetchall()
                kept = [(r["track_id"], int(r["added_at"])) for i, r in enumerate(current) if i not in removed]
                self._write_items(conn, id_, kept + added)
            conn.execute("UPDATE user_playlists SET updated_at = ? WHERE id = ?", (now, id_))
        return {}

    def delete_playlist(self, params: Params, user: User) -> dict[str, Any]:
        id_ = params.require("id")
        self._require_own_playlist(id_, user)
        with self.db.write() as conn:
            conn.execute("DELETE FROM user_playlists WHERE id = ?", (id_,))
        return {}

    # ---- media ------------------------------------------------------------

    async def stream(self, name: str, params: Params, user: User, request: Request) -> Response:
        """The original file with byte ranges; transcoded only if the client explicitly asks for MP3 or an offset.

        A song that is just entering the library is served from its download until the library file is there.
        """
        id_ = params.require("id")
        ondemand = self.rt.ondemand
        virtual = SONG_ID_RE.match(id_)
        track: dict[str, Any] | None = None
        fast = None
        if virtual:
            # Tells apart a user's devices, and playing from downloading: each must keep seeing one and the same file.
            viewer = "|".join((user["id"], name, params.get("c"), request.headers.get("user-agent", "")))
            if request.method == "HEAD":
                fast = await run_in_threadpool(ondemand.peek_stream, virtual.group(1), user=user, viewer=viewer)
                track = None if fast else await run_in_threadpool(self.lib.track, id_)
                if not fast and not track:
                    raise SubsonicError(ERR_NOT_FOUND, "该在线曲目尚未入库", http_status=404)
            else:
                playback = await ondemand.open_async(
                    virtual.group(1), user=user, viewer=viewer, partial="range" in request.headers
                )
                track, fast = playback.track, playback.stream
        else:
            track = await run_in_threadpool(self.lib.require_track, id_)
        path = fast.path if fast else resolve_music_file(self.rt.cfg.music_dir, track["file_path"])
        if not path:
            raise SubsonicError(ERR_NOT_FOUND, "音频文件不存在")

        if request.method != "HEAD" and track and not fast:
            self.rt.queue.note_track_played(str(track["id"]))

        if name == "stream" and request.method != "HEAD":
            if not is_continuation(request):
                client = f"subsonic:{params.get('c').strip().lower()}"
                ondemand.on_stream_play(user, id_, client=client)
            offset = params.integer("timeOffset", 0)
            max_kbps = params.integer("maxBitRate", 0)
            want_mp3 = params.get("format").lower() == "mp3" and max_kbps > 0
            if want_mp3 or offset:
                kbps = min(max_kbps or MP3_MAX_KBPS, MP3_MAX_KBPS) if want_mp3 or (fast.info if fast else track)["quality_tier"] == "LOSSY" else 0
                transcoded = await run_in_threadpool(
                    transcode_response, path, ffmpeg_bin=self.rt.cfg.ffmpeg_bin, mp3_kbps=kbps, offset_secs=offset
                )
                if transcoded:
                    return transcoded
        return file_response(path, request, etag=fast.etag if fast else "")

    def get_cover_art(self, params: Params, _user: User) -> Response:
        data, mime = self.lib.cover(params.require("id"), params.integer("size", 0))
        return Response(data, media_type=mime, headers={"Cache-Control": "private, max-age=86400"})

    def _lyrics(self, track: dict[str, Any]) -> tuple[bool, list[tuple[int, str]]]:
        return parse_lrc(read_track_lyrics(self.rt.cfg.music_dir, track)[1])

    def get_lyrics_by_song_id(self, params: Params, _user: User) -> dict[str, Any]:
        id_ = params.require("id")
        track = self.lib.track(id_) if SONG_ID_RE.match(id_) else self.lib.require_track(id_)
        synced, lines = self._lyrics(track) if track else (False, [])
        if not track or not lines:
            return {"lyricsList": {"structuredLyrics": []}}
        return {
            "lyricsList": {
                "structuredLyrics": [
                    {
                        "displayArtist": track["artist"],
                        "displayTitle": track["title"],
                        "lang": "und",
                        "offset": 0,
                        "synced": synced,
                        "line": [{"start": start, "value": text} if synced else {"value": text} for start, text in lines],
                    }
                ]
            }
        }

    def get_lyrics(self, params: Params, _user: User) -> dict[str, Any]:
        title, artist = normalize_title(params.get("title")), normalize_artist_token(params.get("artist"))
        for track in self.lib.tracks("title_norm = ?", (title,), order="has_lyrics DESC, id") if title else []:
            names = [normalize_artist_token(n) for n in (track["artist"], track["album_artist"], *json.loads(track["artists_json"]))]
            if not artist or artist in names:
                text = "\n".join(line for _, line in self._lyrics(track)[1])
                return {"lyrics": {"artist": track["artist"], "title": track["title"], "value": text}}
        return {"lyrics": {}}


def create_subsonic_router(rt: AuretoneRuntime) -> APIRouter:
    api = SubsonicApi(rt)
    redact_access_log()
    router = APIRouter()

    @router.api_route("/rest/{endpoint}", methods=["GET", "POST", "HEAD"], include_in_schema=False)
    async def subsonic_endpoint(endpoint: str, request: Request) -> Response:
        return await api.dispatch(endpoint, request)

    return router
