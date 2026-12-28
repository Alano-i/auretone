"""Apple Music amp-api catalog client with multi-region ISRC lookup and localized metadata."""

from __future__ import annotations

import base64
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from backend.config import AuretoneConfig
from backend.pipeline.filters import clean_one_line

AMP_JS_ASSET_RE = re.compile(r'/assets/index~[^"\']+\.js')
AMP_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
MAX_AMP_BYTES = 8 * 1024 * 1024
MAX_COVER_BYTES = 12 * 1024 * 1024
ALLOWED_APPLE_HOSTS = ("music.apple.com", "itunes.apple.com")


def parse_apple_music_url(url: str) -> dict[str, str]:
    """Parse an Apple Music HTTPS URL into storefront, kind (song|album|playlist|artist), and resource ID."""
    text = (url or "").strip()
    parsed = urllib.parse.urlsplit(text)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or not any(host == h or host.endswith("." + h) for h in ALLOWED_APPLE_HOSTS):
        raise ValueError("请输入有效的 https://music.apple.com/... 链接")
    if parsed.username or parsed.password:
        raise ValueError("链接不允许包含凭据信息")

    segs = [s for s in parsed.path.split("/") if s]
    storefront = ""
    if segs and re.match(r"^[A-Za-z]{2}$", segs[0]):
        storefront = segs[0].upper()
        segs = segs[1:]
    if not segs:
        raise ValueError("无法识别该 Apple Music 链接的资源类型")

    qs = urllib.parse.parse_qs(parsed.query)
    song_q = ""
    for key in ("i", "trackId"):
        vals = qs.get(key) or []
        if vals:
            digits = re.sub(r"\D", "", vals[0])
            if digits:
                song_q = digits
                break

    kind = segs[0].lower()
    tail = segs[-1]
    if kind == "album":
        album_id = re.sub(r"\D", "", tail)
        if not album_id:
            raise ValueError("无法从专辑链接中提取专辑 ID")
        if song_q:
            return {"storefront": storefront, "kind": "song", "id": song_q, "album_id": album_id}
        return {"storefront": storefront, "kind": "album", "id": album_id, "album_id": album_id}
    if kind == "song":
        sid = re.sub(r"\D", "", tail)
        if not sid:
            raise ValueError("无法从单曲链接中提取曲目 ID")
        return {"storefront": storefront, "kind": "song", "id": sid, "album_id": ""}
    if kind == "playlist":
        pid = tail.strip()
        if not pid or not re.match(r"^pl\.[A-Za-z0-9._-]+$", pid):
            raise ValueError("无法从歌单链接中提取有效的 Apple Music 歌单 ID（pl.xxx）")
        return {"storefront": storefront, "kind": "playlist", "id": pid, "album_id": ""}
    if kind == "artist":
        aid = re.sub(r"\D", "", tail)
        if not aid:
            raise ValueError("无法从歌手链接中提取歌手 ID")
        return {"storefront": storefront, "kind": "artist", "id": aid, "album_id": ""}
    raise ValueError(f"暂不支持的 Apple Music 链接类型：{kind}")


def normalize_amp_song(song: dict[str, Any], storefront: str, lang: str) -> dict[str, Any] | None:
    attrs = song.get("attributes") if isinstance(song.get("attributes"), dict) else {}
    song_id = str(song.get("id") or attrs.get("id") or "").strip()
    if not song_id.isdigit() or not attrs:
        return None
    title = clean_one_line(attrs.get("name"), 300)
    artist = clean_one_line(attrs.get("artistName"), 200)
    if not title or not artist:
        return None
    view_url = str(attrs.get("url") or "").strip()
    if view_url:
        parsed = urllib.parse.urlsplit(view_url)
        query = [(k, v) for k, v in urllib.parse.parse_qsl(parsed.query) if k != "l"]
        view_url = urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(query), "")
        )
    preview_url = ""
    previews = attrs.get("previews")
    if isinstance(previews, list):
        for entry in previews:
            if isinstance(entry, dict) and str(entry.get("url") or "").strip():
                preview_url = str(entry["url"]).strip()
                break
    cover_url = ""
    art = attrs.get("artwork")
    if isinstance(art, dict) and str(art.get("url") or "").strip():
        w = min(int(art.get("width") or 1200), 1200)
        h = min(int(art.get("height") or 1200), 1200)
        cover_url = str(art["url"]).strip().replace("{w}", str(w)).replace("{h}", str(h))
    genres = attrs.get("genreNames") if isinstance(attrs.get("genreNames"), list) else []
    audio_traits = attrs.get("audioTraits") if isinstance(attrs.get("audioTraits"), list) else []
    return {
        "ref_id": f"am:{storefront.upper()}:{song_id}",
        "apple_song_id": song_id,
        "storefront": storefront.upper(),
        "lang": lang,
        "title": title,
        "artist": artist,
        "artists": [artist],
        "album": clean_one_line(attrs.get("albumName"), 300),
        "album_artist": clean_one_line(attrs.get("albumArtistName") or artist, 200),
        "isrc": clean_one_line(attrs.get("isrc"), 32),
        "release_date": str(attrs.get("releaseDate") or "")[:10],
        "track_no": int(attrs.get("trackNumber") or 0),
        "disc_no": int(attrs.get("discNumber") or 1),
        "duration_ms": max(0, min(int(attrs.get("durationInMillis") or 0), 86_400_000)),
        "genre": clean_one_line(genres[0] if genres else "", 80),
        "audio_traits": [str(t) for t in audio_traits if t],
        "has_lyrics": bool(attrs.get("hasLyrics")),
        "cover_url": cover_url,
        "preview_url": preview_url,
        "view_url": view_url,
    }


class AmpCatalogClient:
    def __init__(self, cfg: AuretoneConfig, *, timeout: float = 15.0) -> None:
        self.cfg = cfg
        self.timeout = timeout
        self._token = ""
        self._token_exp = 0.0
        self._token_lock = threading.Lock()
        self._cache: dict[tuple[Any, ...], tuple[float, Any]] = {}
        self._cache_lock = threading.Lock()

    @staticmethod
    def _jwt_exp(token: str) -> float:
        try:
            payload = token.split(".")[1]
            payload += "=" * (-len(payload) % 4)
            data = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8"))
            return float(data.get("exp") or 0)
        except Exception:
            return 0.0

    def _get_text(self, url: str) -> str:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            return resp.read(MAX_AMP_BYTES).decode("utf-8", "replace")

    def _developer_token(self, *, force: bool = False) -> str:
        if self.cfg.amp_token_override:
            return self.cfg.amp_token_override
        now = time.time()
        with self._token_lock:
            if not force and self._token and now < self._token_exp - 60:
                return self._token
            html = self._get_text(self.cfg.amp_web_base + "/")
            m = AMP_JS_ASSET_RE.search(html)
            if not m:
                raise RuntimeError("未能从 Apple Music 网页提取开发令牌脚本地址")
            js_url = urllib.parse.urljoin(self.cfg.amp_web_base + "/", m.group(0))
            js_text = self._get_text(js_url)
            jwt_match = AMP_JWT_RE.search(js_text)
            if not jwt_match:
                raise RuntimeError("未能从 Apple Music 前端脚本提取开发 JWT")
            token = jwt_match.group(0)
            exp = self._jwt_exp(token) or (now + 3600)
            self._token = token
            self._token_exp = exp
            return token

    def _get_json(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        qs = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None and v != ""})
        url = f"{self.cfg.amp_api_base}{path}" + (f"?{qs}" if qs else "")
        for attempt in range(2):
            token = self._developer_token(force=(attempt == 1))
            req = urllib.request.Request(
                url,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Origin": self.cfg.amp_web_base,
                    "Referer": self.cfg.amp_web_base + "/",
                    "User-Agent": USER_AGENT,
                    "Accept": "application/json",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read(MAX_AMP_BYTES + 1)
                if len(raw) > MAX_AMP_BYTES:
                    raise RuntimeError("Apple Music 目录响应超过上限")
                return json.loads(raw.decode("utf-8"))
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and attempt == 0 and not self.cfg.amp_token_override:
                    continue
                if exc.code == 404:
                    return {}
                raise RuntimeError(f"Apple Music amp-api HTTP {exc.code}") from exc
        return {}

    def _cached(self, key: tuple[Any, ...], ttl: float, loader: Any) -> Any:
        now = time.time()
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit and now - hit[0] < ttl:
                return hit[1]
        val = loader()
        with self._cache_lock:
            self._cache[key] = (now, val)
            if len(self._cache) > 512:
                oldest = sorted(self._cache.items(), key=lambda kv: kv[1][0])[:128]
                for k, _ in oldest:
                    self._cache.pop(k, None)
        return val

    def search_songs(self, query: str, storefront: str, lang: str, limit: int = 20) -> list[dict[str, Any]]:
        cc = (storefront or "US").lower()
        lim = max(1, min(25, int(limit)))

        def _load() -> list[dict[str, Any]]:
            parsed = self._get_json(f"/v1/catalog/{cc}/search", {"term": query, "types": "songs", "limit": str(lim), "l": lang})
            raw = (((parsed.get("results") or {}).get("songs") or {}).get("data")) or []
            return [x for x in (normalize_amp_song(s, storefront.upper(), lang) for s in raw if isinstance(s, dict)) if x]

        return self._cached(("search_songs", query, cc, lang, lim), 300.0, _load)

    def search_artists(self, query: str, storefront: str, lang: str, limit: int = 15) -> list[dict[str, Any]]:
        cc = (storefront or "US").lower()
        lim = max(1, min(25, int(limit)))
        parsed = self._get_json(f"/v1/catalog/{cc}/search", {"term": query, "types": "artists", "limit": str(lim), "l": lang})
        raw = (((parsed.get("results") or {}).get("artists") or {}).get("data")) or []
        items: list[dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            aid = str(item.get("id") or "").strip()
            attrs = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
            name = clean_one_line(attrs.get("name"), 200)
            if not aid or not name:
                continue
            genres = attrs.get("genreNames") if isinstance(attrs.get("genreNames"), list) else []
            art = attrs.get("artwork") if isinstance(attrs.get("artwork"), dict) else {}
            cover = str(art.get("url") or "").replace("{w}", "400").replace("{h}", "400")
            items.append(
                {
                    "artist_id": aid,
                    "name": name,
                    "genre": clean_one_line(genres[0] if genres else "", 80),
                    "cover_url": cover,
                    "storefront": storefront.upper(),
                }
            )
        return items

    def artist_albums(self, artist_id: str, storefront: str, lang: str, limit: int = 200) -> list[dict[str, Any]]:
        cc = (storefront or "US").lower()
        aid = re.sub(r"\D", "", str(artist_id or ""))
        if not aid:
            return []
        albums: list[dict[str, Any]] = []
        offset = 0
        while offset < limit:
            page = min(100, limit - offset)
            parsed = self._get_json(
                f"/v1/catalog/{cc}/artists/{aid}/albums",
                {"limit": str(page), "offset": str(offset), "l": lang},
            )
            data = parsed.get("data") if isinstance(parsed.get("data"), list) else []
            if not data:
                break
            for item in data:
                if not isinstance(item, dict):
                    continue
                cid = str(item.get("id") or "").strip()
                attrs = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
                name = clean_one_line(attrs.get("name"), 300)
                if not cid or not name:
                    continue
                art = attrs.get("artwork") if isinstance(attrs.get("artwork"), dict) else {}
                cover = str(art.get("url") or "").replace("{w}", "600").replace("{h}", "600")
                albums.append(
                    {
                        "album_id": cid,
                        "name": name,
                        "artist": clean_one_line(attrs.get("artistName"), 200),
                        "track_count": int(attrs.get("trackCount") or 0),
                        "release_date": str(attrs.get("releaseDate") or "")[:10],
                        "is_single": bool(attrs.get("isSingle")),
                        "is_compilation": bool(attrs.get("isCompilation")),
                        "cover_url": cover,
                        "view_url": str(attrs.get("url") or ""),
                    }
                )
            if not parsed.get("next"):
                break
            offset += page
        return albums

    def album_tracks(self, album_id: str, storefront: str, lang: str) -> list[dict[str, Any]]:
        cc = (storefront or "US").lower()
        cid = re.sub(r"\D", "", str(album_id or ""))
        if not cid:
            return []
        tracks: list[dict[str, Any]] = []
        offset = 0
        while offset < 300:
            parsed = self._get_json(
                f"/v1/catalog/{cc}/albums/{cid}/tracks",
                {"limit": "100", "offset": str(offset), "l": lang},
            )
            data = parsed.get("data") if isinstance(parsed.get("data"), list) else []
            if not data:
                break
            for song in data:
                if isinstance(song, dict):
                    norm = normalize_amp_song(song, storefront.upper(), lang)
                    if norm:
                        tracks.append(norm)
            if not parsed.get("next"):
                break
            offset += 100
        return tracks

    def lookup_song(self, song_id: str, storefront: str, lang: str) -> dict[str, Any] | None:
        cc = (storefront or "US").lower()
        sid = re.sub(r"\D", "", str(song_id or ""))
        if not sid:
            return None
        parsed = self._get_json(f"/v1/catalog/{cc}/songs/{sid}", {"l": lang})
        data = parsed.get("data") if isinstance(parsed.get("data"), list) else []
        if data and isinstance(data[0], dict):
            return normalize_amp_song(data[0], storefront.upper(), lang)
        return None

    def artist_detail(self, artist_id: str, storefront: str, lang: str) -> dict[str, Any] | None:
        cc = (storefront or "US").lower()
        aid = re.sub(r"\D", "", str(artist_id or ""))
        if not aid:
            return None
        parsed = self._get_json(f"/v1/catalog/{cc}/artists/{aid}", {"l": lang})
        data = parsed.get("data") if isinstance(parsed.get("data"), list) else []
        if not data or not isinstance(data[0], dict):
            return None
        attrs = data[0].get("attributes") if isinstance(data[0].get("attributes"), dict) else {}
        art = attrs.get("artwork") if isinstance(attrs.get("artwork"), dict) else {}
        genres = attrs.get("genreNames") if isinstance(attrs.get("genreNames"), list) else []
        return {
            "artist_id": aid,
            "name": clean_one_line(attrs.get("name"), 200) or aid,
            "genre": clean_one_line(genres[0] if genres else "", 80),
            "cover_url": str(art.get("url") or "").replace("{w}", "600").replace("{h}", "600"),
            "storefront": storefront.upper(),
        }

    def album_detail(self, album_id: str, storefront: str, lang: str) -> dict[str, Any] | None:
        cc = (storefront or "US").lower()
        cid = re.sub(r"\D", "", str(album_id or ""))
        if not cid:
            return None
        parsed = self._get_json(f"/v1/catalog/{cc}/albums/{cid}", {"l": lang})
        data = parsed.get("data") if isinstance(parsed.get("data"), list) else []
        if not data or not isinstance(data[0], dict):
            return None
        attrs = data[0].get("attributes") if isinstance(data[0].get("attributes"), dict) else {}
        art = attrs.get("artwork") if isinstance(attrs.get("artwork"), dict) else {}
        rels = data[0].get("relationships") if isinstance(data[0].get("relationships"), dict) else {}
        rel_tracks = ((rels.get("tracks") or {}).get("data")) if isinstance(rels.get("tracks"), dict) else None
        if isinstance(rel_tracks, list) and rel_tracks:
            tracks = [x for x in (normalize_amp_song(s, storefront.upper(), lang) for s in rel_tracks if isinstance(s, dict)) if x]
        else:
            tracks = self.album_tracks(cid, storefront, lang)
        return {
            "album_id": cid,
            "title": clean_one_line(attrs.get("name"), 300),
            "artist": clean_one_line(attrs.get("artistName"), 200),
            "release_date": str(attrs.get("releaseDate") or "")[:10],
            "cover_url": str(art.get("url") or "").replace("{w}", "600").replace("{h}", "600"),
            "storefront": storefront.upper(),
            "tracks": tracks,
        }

    def playlist_detail(self, playlist_id: str, storefront: str, lang: str, max_tracks: int = 300) -> dict[str, Any] | None:
        cc = (storefront or "US").lower()
        pid = (playlist_id or "").strip()
        if not pid:
            return None
        parsed = self._get_json(f"/v1/catalog/{cc}/playlists/{urllib.parse.quote(pid)}", {"l": lang})
        data = parsed.get("data") if isinstance(parsed.get("data"), list) else []
        if not data or not isinstance(data[0], dict):
            return None
        attrs = data[0].get("attributes") if isinstance(data[0].get("attributes"), dict) else {}
        art = attrs.get("artwork") if isinstance(attrs.get("artwork"), dict) else {}
        tracks: list[dict[str, Any]] = []
        offset = 0
        while offset < max_tracks:
            page = min(100, max_tracks - offset)
            t_resp = self._get_json(
                f"/v1/catalog/{cc}/playlists/{urllib.parse.quote(pid)}/tracks",
                {"limit": str(page), "offset": str(offset), "l": lang},
            )
            tdata = t_resp.get("data") if isinstance(t_resp.get("data"), list) else []
            if not tdata:
                break
            for song in tdata:
                if isinstance(song, dict):
                    norm = normalize_amp_song(song, storefront.upper(), lang)
                    if norm:
                        tracks.append(norm)
            if not t_resp.get("next"):
                break
            offset += page
        return {
            "playlist_id": pid,
            "title": clean_one_line(attrs.get("name"), 300),
            "curator": clean_one_line(attrs.get("curatorName"), 200),
            "cover_url": str(art.get("url") or "").replace("{w}", "600").replace("{h}", "600"),
            "storefront": storefront.upper(),
            "tracks": tracks,
        }

    def lookup_songs_by_isrc(self, isrc: str, storefront: str, lang: str) -> list[dict[str, Any]]:
        """Cross-region ISRC lookup: locate the exact equivalent track in another Apple Music storefront."""
        code = clean_one_line(isrc, 32).upper()
        if not code:
            return []
        cc = (storefront or "US").lower()

        def _load() -> list[dict[str, Any]]:
            parsed = self._get_json(f"/v1/catalog/{cc}/songs", {"filter[isrc]": code, "l": lang})
            data = parsed.get("data") if isinstance(parsed.get("data"), list) else []
            return [x for x in (normalize_amp_song(s, storefront.upper(), lang) for s in data if isinstance(s, dict)) if x]

        return self._cached(("isrc", code, cc, lang), 600.0, _load)

    def fetch_cover(self, url: str) -> bytes:
        clean = (url or "").strip()
        if not re.match(r"^https?://", clean, re.IGNORECASE):
            return b""
        req = urllib.request.Request(clean, headers={"User-Agent": USER_AGENT, "Accept": "image/*"})
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            raw = resp.read(MAX_COVER_BYTES + 1)
        if len(raw) > MAX_COVER_BYTES:
            return b""
        return raw
