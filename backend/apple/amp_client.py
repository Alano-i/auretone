"""Apple Music amp-api catalog client with multi-region ISRC lookup and localized metadata."""

from __future__ import annotations

import base64
import html
import http.client
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from concurrent.futures import ThreadPoolExecutor, wait
from typing import Any, Callable

from backend.config import AuretoneConfig
from backend.pipeline.filters import clean_one_line

logger = logging.getLogger(__name__)

AMP_JS_ASSET_RE = re.compile(r'/assets/index~[^"\']+\.js')
AMP_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]+\.eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
MAX_AMP_BYTES = 8 * 1024 * 1024
MAX_COVER_BYTES = 12 * 1024 * 1024
MAX_PLAYLIST_BYTES = 512 * 1024
PLAYLIST_TIMEOUT_SECS = 10.0
ALLOWED_APPLE_HOSTS = ("music.apple.com", "itunes.apple.com")
APPLE_ARTWORK_DOMAINS = ("mzstatic.com", "music.apple.com")
APPLE_PLAYLIST_DOMAINS = ("itunes.apple.com", "apple.com")
ARTWORK_SIZE_RE = re.compile(r"/\d+x\d+(?=[A-Za-z.\d-]*\.(?:jpe?g|png|webp)(?:\?|$))", re.IGNORECASE)
COVER_FALLBACK_PX = 600
DISCOVER_TTL_SECS = 900.0
DISCOVER_DEADLINE_SECS = 25.0
DISCOVER_MAX_PLAYLISTS = 20
DISCOVER_FEATURED_FALLBACK_TERMS = ("Top 100", "今日热门")
SEARCH_429_MEMORY_SECS = 300.0
SEARCH_FALLBACK_MAX_WAIT_SECS = 4.0

# Search terms were picked by probing the live catalog: Apple matches Chinese and English genre terms in
# every storefront, so one list per category works for US/TW/HK/CN/JP alike.
DISCOVER_CATEGORIES: dict[str, dict[str, Any]] = {
    "featured": {"label": "热门榜单", "terms": ()},
    "mandopop": {"label": "华语金曲", "terms": ("Mandopop", "国语流行", "华语金曲")},
    "cantopop": {"label": "粤语港乐", "terms": ("Cantopop", "粤语流行", "廣東歌")},
    "western": {"label": "欧美流行", "terms": ("欧美流行", "Pop Hits", "A-List Pop")},
    "jpop_kpop": {"label": "日韩精选", "terms": ("J-Pop", "K-Pop")},
    "mood": {"label": "场景与原声", "terms": ("Soundtrack", "Chill", "专注")},
}


class AmpHttpError(RuntimeError):
    """Apple's catalog API answered with an HTTP error status."""

    def __init__(self, status: int) -> None:
        super().__init__(f"Apple Music amp-api HTTP {status}")
        self.status = status


def read_http_body_limited(
    resp: Any,
    max_bytes: int,
    *,
    overflow_error: Callable[[], Exception],
    chunk_size: int = 65536,
) -> bytes:
    """Read an HTTP response body with streaming gzip decompression and strict decompressed byte ceiling.

    Never expands the full payload in memory before checking ``max_bytes``. Corrupt or truncated gzip data
    raises ``OSError`` so callers treat it identically to a transport/network failure.
    """
    headers = getattr(resp, "headers", None)
    raw_enc = str(headers.get("Content-Encoding") or "").strip().lower() if headers is not None else ""
    encodings = [part.strip() for part in raw_enc.split(",") if part.strip()]
    if "gzip" not in encodings:
        raw = resp.read(max_bytes + 1)
        if len(raw) > max_bytes:
            raise overflow_error()
        return raw

    decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
    chunks: list[bytes] = []
    total = 0
    try:
        while True:
            comp = resp.read(chunk_size)
            if not comp:
                break
            buf = comp
            while buf:
                remaining = (max_bytes + 1) - total
                out = decomp.decompress(buf, remaining)
                if out:
                    chunks.append(out)
                    total += len(out)
                    if total > max_bytes:
                        raise overflow_error()
                buf = decomp.unconsumed_tail
                if not buf:
                    break
        tail = decomp.flush(max(1, (max_bytes + 1) - total))
        if tail:
            chunks.append(tail)
            total += len(tail)
            if total > max_bytes:
                raise overflow_error()
        if not decomp.eof:
            raise OSError("gzip 响应数据不完整")
    except zlib.error as exc:
        raise OSError(f"gzip 响应解压失败：{exc}") from exc
    return b"".join(chunks)


class _CheckedRedirects(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only if the target passes the same check as the original URL."""

    def __init__(self, is_allowed: Callable[[str], bool]) -> None:
        self._is_allowed = is_allowed

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        if not self._is_allowed(newurl):
            raise urllib.error.HTTPError(newurl, code, "redirect to a disallowed host", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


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


def _strip_lang_query(url: object) -> str:
    text = str(url or "").strip()
    if not text:
        return ""
    parsed = urllib.parse.urlsplit(text)
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parsed.query) if k != "l"]
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(query), ""))


def resize_artwork(url: str, px: int) -> str:
    """The same Apple CDN image in another size."""
    return ARTWORK_SIZE_RE.sub(f"/{px}x{px}", url)


def _artwork_url(attrs: dict[str, Any], size: int) -> str:
    art = attrs.get("artwork") if isinstance(attrs.get("artwork"), dict) else {}
    url = str(art.get("url") or "").strip()
    for placeholder, value in (("{w}", str(size)), ("{h}", str(size)), ("{c}", "bb"), ("{f}", "jpg")):
        url = url.replace(placeholder, value)
    return url


def _plain_text(raw: object, max_chars: int) -> str:
    """Editorial copy may contain inline HTML such as <b>…</b>."""
    return clean_one_line(html.unescape(re.sub(r"<[^>]+>", "", str(raw or ""))), max_chars)


def normalize_amp_playlist(item: dict[str, Any], storefront: str) -> dict[str, Any] | None:
    attrs = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
    pid = str(item.get("id") or "").strip()
    name = clean_one_line(attrs.get("name"), 300)
    if not pid.startswith("pl.") or not name:
        return None
    desc = attrs.get("description") if isinstance(attrs.get("description"), dict) else {}
    curator = clean_one_line(attrs.get("curatorName"), 200)
    return {
        "playlist_id": pid,
        "name": name,
        "curator_name": curator,
        "is_apple_music": "apple music" in curator.lower() and not pid.startswith("pl.u-"),
        "playlist_type": clean_one_line(attrs.get("playlistType"), 40),
        "is_chart": bool(attrs.get("isChart")),
        "description": _plain_text(desc.get("short") or desc.get("standard"), 200),
        "cover_url": _artwork_url(attrs, 500),
        "url": _strip_lang_query(attrs.get("url")) or f"https://music.apple.com/{storefront.lower()}/playlist/{pid}",
        "storefront": storefront.upper(),
    }


def _id_from_url(url: object, kind: str) -> str:
    """The numeric ID in an Apple Music link such as …/album/<name>/<id>?i=… or …/artist/<name>/<id>."""
    match = re.search(rf"/{kind}/(?:[^/?#]+/)?(?:id)?([0-9]{{1,20}})(?:[?#]|$)", str(url or ""))
    return match.group(1) if match else ""


def normalize_amp_artist(item: dict[str, Any], storefront: str, size: int = 400) -> dict[str, Any] | None:
    attrs = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
    aid = str(item.get("id") or "").strip()
    name = clean_one_line(attrs.get("name"), 200)
    if not aid.isdigit() or not name:
        return None
    genres = attrs.get("genreNames") if isinstance(attrs.get("genreNames"), list) else []
    rels = item.get("relationships") if isinstance(item.get("relationships"), dict) else {}
    albums = rels["albums"].get("data") if isinstance(rels.get("albums"), dict) else None
    return {
        "artist_id": aid,
        "name": name,
        "genre": clean_one_line(genres[0] if genres else "", 80),
        "cover_url": _artwork_url(attrs, size),
        "storefront": storefront.upper(),
        "album_count": len(albums) if isinstance(albums, list) else 0,  # Apple lists no more than the first 25
        "bio": _plain_text(attrs.get("artistBio"), 2000),
    }


def normalize_amp_album_card(item: dict[str, Any], storefront: str) -> dict[str, Any] | None:
    attrs = item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
    cid = str(item.get("id") or "").strip()
    name = clean_one_line(attrs.get("name"), 300)
    if not cid.isdigit() or not name:
        return None
    traits = attrs.get("audioTraits") if isinstance(attrs.get("audioTraits"), list) else []
    return {
        "album_id": cid,
        "name": name,
        "artist_name": clean_one_line(attrs.get("artistName"), 200),
        "release_date": str(attrs.get("releaseDate") or "")[:10],
        "track_count": int(attrs.get("trackCount") or 0),
        "audio_traits": [str(t) for t in traits if t],
        "cover_url": _artwork_url(attrs, 500),
        "url": _strip_lang_query(attrs.get("url")) or f"https://music.apple.com/{storefront.lower()}/album/{cid}",
        "storefront": storefront.upper(),
    }


def normalize_amp_album(item: dict[str, Any], storefront: str) -> dict[str, Any] | None:
    """An album card with the details needed to browse it. ``artist_id`` is empty for collaborations."""
    card = normalize_amp_album_card(item, storefront)
    if not card:
        return None
    attrs = item["attributes"]
    genres = attrs.get("genreNames") if isinstance(attrs.get("genreNames"), list) else []
    return {
        **card,
        "artist": card["artist_name"],
        "artist_id": _id_from_url(attrs.get("artistUrl"), "artist"),
        "genre": clean_one_line(genres[0] if genres else "", 80),
        "cover_url": _artwork_url(attrs, 600),
    }


def _curation_tier(playlist: dict[str, Any]) -> int:
    """Apple Music's own playlists, then other editorial, then label/third-party, then user-made (pl.u-)."""
    if playlist["playlist_id"].startswith("pl.u-"):
        return 3
    if playlist["is_apple_music"]:
        return 0
    return 2 if playlist["playlist_type"] == "external" else 1


def merge_playlists(groups: list[list[dict[str, Any]]], limit: int) -> list[dict[str, Any]]:
    """Deduplicate ranked lists; order by curation quality, then number of lists hit, then best rank."""
    best: dict[str, tuple[int, dict[str, Any]]] = {}
    hits: dict[str, int] = {}
    for group in groups:
        for rank, pl in enumerate(group):
            pid = pl["playlist_id"]
            hits[pid] = hits.get(pid, 0) + 1
            if pid not in best or rank < best[pid][0]:
                best[pid] = (rank, pl)
    ordered = sorted(best.values(), key=lambda e: (_curation_tier(e[1]), -hits[e[1]["playlist_id"]], e[0]))
    return [pl for _, pl in ordered[:limit]]


def normalize_amp_song(song: dict[str, Any], storefront: str, lang: str) -> dict[str, Any] | None:
    if song.get("type") == "music-videos":  # playlists and albums may contain videos, which are not audio tracks
        return None
    attrs = song.get("attributes") if isinstance(song.get("attributes"), dict) else {}
    song_id = str(song.get("id") or attrs.get("id") or "").strip()
    if not song_id.isdigit() or not attrs:
        return None
    title = clean_one_line(attrs.get("name"), 300)
    artist = clean_one_line(attrs.get("artistName"), 200)
    if not title or not artist:
        return None
    view_url = _strip_lang_query(attrs.get("url"))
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
        "artist_id": _id_from_url(attrs.get("artistUrl"), "artist"),
        "album": clean_one_line(attrs.get("albumName"), 300),
        "album_id": _id_from_url(view_url, "album"),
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
        self._search_429_lock = threading.Lock()
        self._search_429_until = 0.0
        self._search_probe_in_flight = False
        self._search_clock: Callable[[], float] = time.monotonic
        self.itunes_client: Any = None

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
        req = urllib.request.Request(
            url,
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "*/*",
                "Accept-Encoding": "gzip",
            },
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            raw = read_http_body_limited(
                resp,
                MAX_AMP_BYTES,
                overflow_error=lambda: RuntimeError("Apple Music 网页响应超过上限"),
            )
            return raw.decode("utf-8", "replace")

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
                    "Accept-Encoding": "gzip",
                },
            )
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = read_http_body_limited(
                        resp,
                        MAX_AMP_BYTES,
                        overflow_error=lambda: RuntimeError("Apple Music 目录响应超过上限"),
                    )
                return json.loads(raw.decode("utf-8"))
            except urllib.error.HTTPError as exc:
                if exc.code == 401 and attempt == 0 and not self.cfg.amp_token_override:
                    continue
                if exc.code == 404:
                    return {}
                raise AmpHttpError(exc.code) from exc
        return {}

    def _cache_put(self, key: tuple[Any, ...], val: Any, now: float | None = None) -> None:
        ts = time.time() if now is None else now
        with self._cache_lock:
            self._cache[key] = (ts, val)
            if len(self._cache) > 1024:
                oldest = sorted(self._cache.items(), key=lambda kv: kv[1][0])[:128]
                for k, _ in oldest:
                    self._cache.pop(k, None)

    def _cached(self, key: tuple[Any, ...], ttl: float, loader: Any, *, stale_on_error: bool = False) -> Any:
        now = time.time()
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit and now - hit[0] < ttl:
                return hit[1]
        try:
            val = loader()
        except Exception as exc:
            if not (stale_on_error and hit):
                raise
            logger.warning("Apple catalog request %s failed (%s); serving the expired copy", key, exc)
            return hit[1]
        self._cache_put(key, val, now)
        return val

    def _search_with_429_fallback(
        self,
        primary_loader: Callable[[], Any],
        fallback_loader: Callable[[], Any],
    ) -> tuple[Any, bool]:
        """Use primary Apple /search unless remembered as 429 (5 min); after 5 min send a single probe.

        Returns ``(value, used_fallback)``.
        """
        use_primary = False
        is_probe = False
        with self._search_429_lock:
            now = self._search_clock()
            if now < self._search_429_until:
                use_primary = False
            elif self._search_429_until > 0.0:
                if self._search_probe_in_flight:
                    use_primary = False
                else:
                    self._search_probe_in_flight = True
                    use_primary = True
                    is_probe = True
            else:
                use_primary = True

        if use_primary:
            try:
                result = primary_loader()
            except AmpHttpError as exc:
                if exc.status == 429:
                    with self._search_429_lock:
                        self._search_429_until = self._search_clock() + SEARCH_429_MEMORY_SECS
                        self._search_probe_in_flight = False
                    logger.warning("Apple catalog /search hit HTTP 429; switching to iTunes fallback for 5 min")
                    return fallback_loader(), True
                if is_probe:
                    with self._search_429_lock:
                        self._search_probe_in_flight = False
                raise
            except BaseException:
                if is_probe:
                    with self._search_429_lock:
                        self._search_probe_in_flight = False
                raise
            with self._search_429_lock:
                self._search_429_until = 0.0
                self._search_probe_in_flight = False
            return result, False

        return fallback_loader(), True

    def _itunes_fallback_search(self, query: str, storefront: str, lang: str, limit: int) -> dict[str, list[dict[str, Any]]]:
        from backend.imports.itunes import ItunesSearchError, get_global_itunes_client
        from backend.imports.matcher import search_via_itunes_fallback

        itunes = self.itunes_client or get_global_itunes_client()
        try:
            return search_via_itunes_fallback(
                self,
                itunes,
                query=query,
                storefront=storefront,
                lang=lang,
                limit=limit,
                max_wait=SEARCH_FALLBACK_MAX_WAIT_SECS,
            )
        except (ItunesSearchError, AmpHttpError, OSError, urllib.error.URLError, http.client.HTTPException) as exc:
            logger.warning("iTunes fallback search unavailable (%s); surfacing HTTP 429", exc)
            raise AmpHttpError(429) from exc

    def search_catalog(
        self, query: str, storefront: str, lang: str, *, artist_limit: int = 10, album_limit: int = 10, song_limit: int = 10
    ) -> dict[str, list[dict[str, Any]]]:
        """Artists, albums and songs matching a query, fetched with a single request. A limit of 0 leaves a kind out."""
        cc = (storefront or "US").lower()
        limits = {"artists": min(25, artist_limit), "albums": min(25, album_limit), "songs": min(25, song_limit)}
        types = [kind for kind, limit in limits.items() if limit > 0]
        normalize: dict[str, Callable[[dict[str, Any]], dict[str, Any] | None]] = {
            "artists": lambda item: normalize_amp_artist(item, cc),
            "albums": lambda item: normalize_amp_album(item, cc),
            "songs": lambda item: normalize_amp_song(item, cc, lang),
        }
        found: dict[str, list[dict[str, Any]]] = {kind: [] for kind in limits}
        if not types:
            return found

        def _primary() -> dict[str, Any]:
            params = {"term": query, "types": ",".join(types), "limit": "25", "extend": "artistUrl", "l": lang}
            results = self._get_json(f"/v1/catalog/{cc}/search", params).get("results")
            out: dict[str, Any] = {}
            for kind in types:
                group = results.get(kind) if isinstance(results, dict) else None
                data = group.get("data") if isinstance(group, dict) else None
                out[kind] = [x for x in (normalize[kind](d) for d in data or [] if isinstance(d, dict)) if x]
            return out

        def _fallback() -> dict[str, Any]:
            res = self._itunes_fallback_search(query, cc.upper(), lang, max(limits.values()) or 20)
            return {kind: res.get(kind, []) for kind in types}

        cache_key = ("search_catalog", query, cc, lang, *types)
        now = time.time()
        with self._cache_lock:
            hit = self._cache.get(cache_key)
            if hit and now - hit[0] < 300.0:
                return found | {kind: items[: limits[kind]] for kind, items in hit[1].items()}
        try:
            page, used_fallback = self._search_with_429_fallback(_primary, _fallback)
        except Exception as exc:
            if hit:
                logger.warning("Apple catalog request %s failed (%s); serving the expired copy", cache_key, exc)
                return found | {kind: items[: limits[kind]] for kind, items in hit[1].items()}
            raise
        if not used_fallback or any(page.values()):
            self._cache_put(cache_key, page, now)
        return found | {kind: items[: limits[kind]] for kind, items in page.items()}

    def search_songs(self, query: str, storefront: str, lang: str, limit: int = 20) -> list[dict[str, Any]]:
        cc = (storefront or "US").lower()
        lim = max(1, min(25, int(limit)))

        def _primary() -> list[dict[str, Any]]:
            parsed = self._get_json(f"/v1/catalog/{cc}/search", {"term": query, "types": "songs", "limit": str(lim), "l": lang})
            raw = (((parsed.get("results") or {}).get("songs") or {}).get("data")) or []
            return [x for x in (normalize_amp_song(s, storefront.upper(), lang) for s in raw if isinstance(s, dict)) if x]

        def _fallback() -> list[dict[str, Any]]:
            return self._itunes_fallback_search(query, storefront.upper(), lang, lim).get("songs", [])[:lim]

        cache_key = ("search_songs", query, cc, lang, lim)
        now = time.time()
        with self._cache_lock:
            hit = self._cache.get(cache_key)
            if hit and now - hit[0] < 300.0:
                return hit[1]
        items, used_fallback = self._search_with_429_fallback(_primary, _fallback)
        if not used_fallback or items:
            self._cache_put(cache_key, items, now)
        return items

    def search_playlists(self, query: str, storefront: str, lang: str, limit: int = 16) -> list[dict[str, Any]]:
        """Search catalog playlists, Apple Music editorial ones first."""
        cc = (storefront or "US").lower()
        lim = max(1, min(25, int(limit)))

        def _load() -> list[dict[str, Any]]:
            parsed = self._get_json(f"/v1/catalog/{cc}/search", {"term": query, "types": "playlists", "limit": str(lim), "l": lang})
            raw = (((parsed.get("results") or {}).get("playlists") or {}).get("data")) or []
            found = [x for x in (normalize_amp_playlist(p, cc) for p in raw if isinstance(p, dict)) if x]
            return merge_playlists([found], lim)

        return self._cached(("search_playlists", query, cc, lang, lim), DISCOVER_TTL_SECS, _load, stale_on_error=True)

    def charts(self, storefront: str, lang: str, limit: int = 25) -> dict[str, Any]:
        """Most-played songs, albums and playlists of a storefront."""
        cc = (storefront or "US").lower()
        lim = max(1, min(50, int(limit)))

        def _fetch(types: str) -> dict[str, Any]:
            parsed = self._get_json(f"/v1/catalog/{cc}/charts", {"types": types, "limit": str(lim), "extend": "artistUrl", "l": lang})
            return parsed.get("results") if isinstance(parsed.get("results"), dict) else {}

        def _load() -> dict[str, Any]:
            try:
                results = _fetch("songs,albums,playlists")
            except AmpHttpError as exc:
                if exc.status != 400:
                    raise
                results = {}
            if not results:  # storefront without playlist charts
                results = _fetch("songs,albums")

            def _rows(kind: str) -> list[dict[str, Any]]:
                groups = results.get(kind) if isinstance(results.get(kind), list) else []
                data = groups[0].get("data") if groups and isinstance(groups[0], dict) else None
                return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []

            songs = [x for x in (normalize_amp_song(s, cc.upper(), lang) for s in _rows("songs")) if x]
            return {
                "storefront": cc.upper(),
                "songs": [{**song, "rank": i} for i, song in enumerate(songs, 1)],
                "albums": [x for x in (normalize_amp_album_card(a, cc) for a in _rows("albums")) if x],
                "playlists": [x for x in (normalize_amp_playlist(p, cc) for p in _rows("playlists")) if x],
            }

        return self._cached(("charts", cc, lang, lim), DISCOVER_TTL_SECS, _load, stale_on_error=True)

    def _gather(self, loaders: list[Any]) -> tuple[list[Any], list[BaseException]]:
        """Run loaders concurrently within the discover deadline; return (successful results, errors)."""
        executor = ThreadPoolExecutor(max_workers=max(1, len(loaders)), thread_name_prefix="discover")
        try:
            futures = [executor.submit(fn) for fn in loaders]
            wait(futures, timeout=DISCOVER_DEADLINE_SECS)
            results: list[Any] = []
            errors: list[BaseException] = []
            for future in futures:
                if not future.done():
                    errors.append(TimeoutError("Apple Music 目录响应超时"))
                elif future.exception() is not None:
                    errors.append(future.exception())
                else:
                    results.append(future.result())
        finally:
            executor.shutdown(wait=False, cancel_futures=True)
        for exc in errors:
            logger.warning("Apple catalog discover request failed: %s", exc)
        return results, errors

    def discover_catalog(self, category: str, storefront: str, lang: str) -> dict[str, Any]:
        """Aggregate one browse category. Upstream failures become a `warning`, never an exception.

        Each upstream request is cached on its own, so a partially failed page is retried next time.
        """
        if category not in DISCOVER_CATEGORIES:
            raise ValueError(f"未知的发现分类：{category}")
        cc = (storefront or "US").upper()
        songs: list[dict[str, Any]] = []
        albums: list[dict[str, Any]] = []
        playlists: list[dict[str, Any]] = []
        errors: list[BaseException] = []
        terms = DISCOVER_CATEGORIES[category]["terms"]

        if category == "featured":
            charts, errors = self._gather([lambda: self.charts(cc, lang)])
            if charts:
                songs, albums = charts[0]["songs"][:25], charts[0]["albums"][:12]
            if charts and charts[0]["playlists"]:
                playlists = charts[0]["playlists"][:DISCOVER_MAX_PLAYLISTS]  # keep Apple's chart order
            else:
                terms = DISCOVER_FEATURED_FALLBACK_TERMS
        if terms:
            groups, missed = self._gather([lambda t=t: self.search_playlists(t, cc, lang) for t in terms])
            errors += missed
            playlists = merge_playlists(groups, DISCOVER_MAX_PLAYLISTS)

        warning = ""
        if errors:
            throttled = any(isinstance(e, AmpHttpError) and e.status == 429 for e in errors)
            reason = "Apple Music 请求过于频繁" if throttled else "Apple Music 目录暂时不可达"
            has_any = bool(songs or albums or playlists)
            warning = f"{reason}，仅显示已加载的部分内容" if has_any else f"{reason}，请稍后重试"
        return {
            "category": category,
            "storefront": cc,
            "lang": lang,
            "songs": songs,
            "albums": albums,
            "playlists": playlists,
            "warning": warning,
        }

    def search_artists(self, query: str, storefront: str, lang: str, limit: int = 15) -> list[dict[str, Any]]:
        cc = (storefront or "US").lower()
        lim = max(1, min(25, int(limit)))
        parsed = self._get_json(f"/v1/catalog/{cc}/search", {"term": query, "types": "artists", "limit": str(lim), "l": lang})
        raw = (((parsed.get("results") or {}).get("artists") or {}).get("data")) or []
        return [x for x in (normalize_amp_artist(a, cc) for a in raw if isinstance(a, dict)) if x]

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
                {"limit": str(page), "offset": str(offset), "extend": "artistUrl", "l": lang},
            )
            data = parsed.get("data") if isinstance(parsed.get("data"), list) else []
            if not data:
                break
            for item in data:
                album = normalize_amp_album(item, cc) if isinstance(item, dict) else None
                if not album:
                    continue
                attrs = item["attributes"]
                albums.append(
                    {
                        **album,
                        "is_single": bool(attrs.get("isSingle")),
                        "is_compilation": bool(attrs.get("isCompilation")),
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
        parsed = self._get_json(f"/v1/catalog/{cc}/songs/{sid}", {"extend": "artistUrl", "l": lang})
        data = parsed.get("data") if isinstance(parsed.get("data"), list) else []
        if data and isinstance(data[0], dict):
            return normalize_amp_song(data[0], storefront.upper(), lang)
        return None

    def artist_detail(self, artist_id: str, storefront: str, lang: str) -> dict[str, Any] | None:
        cc = (storefront or "US").lower()
        aid = re.sub(r"\D", "", str(artist_id or ""))
        if not aid:
            return None
        parsed = self._get_json(f"/v1/catalog/{cc}/artists/{aid}", {"extend": "artistBio", "l": lang})
        data = parsed.get("data") if isinstance(parsed.get("data"), list) else []
        return normalize_amp_artist(data[0], cc, 600) if data and isinstance(data[0], dict) else None

    def album_detail(self, album_id: str, storefront: str, lang: str) -> dict[str, Any] | None:
        cc = (storefront or "US").lower()
        cid = re.sub(r"\D", "", str(album_id or ""))
        if not cid:
            return None
        parsed = self._get_json(f"/v1/catalog/{cc}/albums/{cid}", {"extend": "artistUrl", "l": lang})
        data = parsed.get("data") if isinstance(parsed.get("data"), list) else []
        album = normalize_amp_album(data[0], cc) if data and isinstance(data[0], dict) else None
        if not album:
            return None
        attrs = data[0]["attributes"]
        rels = data[0].get("relationships") if isinstance(data[0].get("relationships"), dict) else {}
        rel_tracks = ((rels.get("tracks") or {}).get("data")) if isinstance(rels.get("tracks"), dict) else None
        if isinstance(rel_tracks, list) and rel_tracks:
            tracks = [x for x in (normalize_amp_song(s, storefront.upper(), lang) for s in rel_tracks if isinstance(s, dict)) if x]
        else:
            tracks = self.album_tracks(cid, storefront, lang)
        notes = attrs.get("editorialNotes") if isinstance(attrs.get("editorialNotes"), dict) else {}
        return {
            **album,
            "title": album["name"],
            "is_compilation": bool(attrs.get("isCompilation")),
            "notes": _plain_text(notes.get("standard") or notes.get("short"), 2000),
            "tracks": tracks,
        }

    def cached_artist(self, artist_id: str, storefront: str, lang: str) -> dict[str, Any] | None:
        """``artist_detail`` with all ``albums``, newest first, for clients that browse back and forth."""

        def _load() -> dict[str, Any] | None:
            artist = self.artist_detail(artist_id, storefront, lang)
            if not artist:
                return None
            albums = self.artist_albums(artist_id, storefront, lang)
            return {**artist, "albums": sorted(albums, key=lambda a: a["release_date"], reverse=True)}

        return self._cached(("artist", artist_id, storefront.lower(), lang), DISCOVER_TTL_SECS, _load, stale_on_error=True)

    def cached_album(self, album_id: str, storefront: str, lang: str) -> dict[str, Any] | None:
        """``album_detail`` for clients that browse back and forth."""
        return self._cached(
            ("album", album_id, storefront.lower(), lang),
            DISCOVER_TTL_SECS,
            lambda: self.album_detail(album_id, storefront, lang),
            stale_on_error=True,
        )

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
        tracks: list[dict[str, Any]] = []
        offset = 0
        while offset < max_tracks:
            page = min(100, max_tracks - offset)
            t_resp = self._get_json(
                f"/v1/catalog/{cc}/playlists/{urllib.parse.quote(pid)}/tracks",
                {"limit": str(page), "offset": str(offset), "extend": "artistUrl", "l": lang},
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
            "cover_url": _artwork_url(attrs, 600),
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

    def is_artwork_url(self, url: str) -> bool:
        """Only Apple's artwork CDN over HTTPS, or the configured catalog endpoints themselves."""
        try:
            parsed = urllib.parse.urlsplit(url)
            own_origins = [urllib.parse.urlsplit(base) for base in (self.cfg.amp_api_base, self.cfg.amp_web_base)]
        except ValueError:
            return False
        if parsed.username or parsed.password:
            return False
        if any(own.netloc and (parsed.scheme, parsed.netloc) == (own.scheme, own.netloc) for own in own_origins):
            return True
        host = (parsed.hostname or "").lower()
        return parsed.scheme == "https" and any(host == d or host.endswith("." + d) for d in APPLE_ARTWORK_DOMAINS)

    _is_allowed_cover_url = is_artwork_url

    def is_playlist_url(self, url: str) -> bool:
        """Only Apple HTTPS playlist hosts (*.itunes.apple.com / *.apple.com), or the configured catalog origins."""
        try:
            parsed = urllib.parse.urlsplit(url)
            own_origins = [urllib.parse.urlsplit(base) for base in (self.cfg.amp_api_base, self.cfg.amp_web_base)]
        except ValueError:
            return False
        if parsed.username or parsed.password:
            return False
        if any(own.netloc and (parsed.scheme, parsed.netloc) == (own.scheme, own.netloc) for own in own_origins):
            return True
        host = (parsed.hostname or "").lower()
        return parsed.scheme == "https" and any(host == d or host.endswith("." + d) for d in APPLE_PLAYLIST_DOMAINS)

    @staticmethod
    def _redact_url(url: str) -> str:
        """Drop query params, credentials, and fragments so logs never leak tokens or signed URLs."""
        try:
            parsed = urllib.parse.urlsplit(url)
            host = parsed.hostname or ""
            return f"{parsed.scheme}://{host}{parsed.path}" if host else "<invalid-url>"
        except ValueError:
            return "<invalid-url>"

    def lookup_song_extended_assets(self, song_id: str, storefront: str, lang: str = "") -> dict[str, Any]:
        """Fetch song attributes with ``extend=extendedAssetUrls`` (returns audioTraits & enhancedHls URL)."""
        cc = (storefront or "US").lower()
        sid = re.sub(r"\D", "", str(song_id or ""))
        if not sid:
            return {}

        def _load() -> dict[str, Any]:
            params: dict[str, Any] = {"extend": "extendedAssetUrls"}
            if lang:
                params["l"] = lang
            parsed = self._get_json(f"/v1/catalog/{cc}/songs/{sid}", params)
            data = parsed.get("data") if isinstance(parsed.get("data"), list) else []
            if not data or not isinstance(data[0], dict):
                return {}
            attrs = data[0].get("attributes") if isinstance(data[0].get("attributes"), dict) else {}
            ext_urls = attrs.get("extendedAssetUrls") if isinstance(attrs.get("extendedAssetUrls"), dict) else {}
            traits = attrs.get("audioTraits") if isinstance(attrs.get("audioTraits"), list) else []
            return {
                "song_id": str(data[0].get("id") or sid),
                "audio_traits": [str(t) for t in traits if t],
                "enhanced_hls": str(ext_urls.get("enhancedHls") or "").strip(),
            }

        return self._cached(("song_ext_assets", sid, cc), 600.0, _load)

    def fetch_hls_playlist(self, url: str) -> str:
        """Fetch an Apple enhancedHls master m3u8 text only (strict host whitelist, no cross-domain redirect, size & timeout cap)."""
        clean = (url or "").strip()
        if not self.is_playlist_url(clean):
            raise ValueError(f"不允许的播放清单地址：{self._redact_url(clean)}")
        orig_host = (urllib.parse.urlsplit(clean).hostname or "").lower()

        def _allow_redirect(target: str) -> bool:
            if not self.is_playlist_url(target):
                return False
            return (urllib.parse.urlsplit(target).hostname or "").lower() == orig_host

        opener = urllib.request.build_opener(_CheckedRedirects(_allow_redirect))
        req = urllib.request.Request(clean, headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.apple.mpegurl, text/plain, */*"})
        timeout = min(float(self.timeout), PLAYLIST_TIMEOUT_SECS)
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read(MAX_PLAYLIST_BYTES + 1)
        except urllib.error.HTTPError as exc:
            logger.warning("Fetching HLS playlist %s failed with HTTP %s", self._redact_url(clean), exc.code)
            raise AmpHttpError(exc.code) from exc
        except (OSError, http.client.HTTPException) as exc:
            logger.warning("Fetching HLS playlist %s failed: %s", self._redact_url(clean), type(exc).__name__)
            raise RuntimeError("读取 Apple 播放清单失败") from exc
        if len(raw) > MAX_PLAYLIST_BYTES:
            raise RuntimeError("播放清单响应体积超过上限")
        return raw.decode("utf-8", "replace")

    def fetch_cover(self, url: str) -> bytes:
        """Download artwork, retrying transient errors and then falling back to 600x600. Empty if unavailable."""
        clean = (url or "").strip()
        if not self.is_artwork_url(clean):
            return b""
        opener = urllib.request.build_opener(_CheckedRedirects(self.is_artwork_url))
        started = time.monotonic()
        given_up: set[str] = set()
        for target, delay in ((clean, 0.0), (clean, 0.35), (resize_artwork(clean, COVER_FALLBACK_PX), 0.5)):
            if target in given_up:
                continue
            if delay:
                if time.monotonic() - started > self.timeout:  # retry quick failures, not a CDN that hangs
                    break
                time.sleep(delay)
            req = urllib.request.Request(target, headers={"User-Agent": USER_AGENT, "Accept": "image/*"})
            try:
                with opener.open(req, timeout=self.timeout) as resp:
                    raw = resp.read(MAX_COVER_BYTES + 1)
                if 0 < len(raw) <= MAX_COVER_BYTES:
                    return raw
                given_up.add(target)
            except urllib.error.HTTPError as exc:
                if exc.code < 500 and exc.code not in (408, 429):
                    given_up.add(target)  # e.g. 404: this size does not exist, so go straight to the next one
            except (OSError, http.client.HTTPException) as exc:
                logger.warning("Fetching Apple artwork failed: %s", exc)
        return b""
