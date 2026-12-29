"""Netease Cloud Music, QQ Music, SSRF-safe short-link resolution, and text list readers."""

from __future__ import annotations

import http.client
import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from backend.imports import ImportServiceError
from backend.pipeline.filters import clean_one_line

logger = logging.getLogger(__name__)

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

ALLOWED_SOURCE_HOSTS: frozenset[str] = frozenset(
    {
        "music.163.com",
        "y.music.163.com",
        "163cn.tv",
        "y.qq.com",
        "i.y.qq.com",
        "i2.y.qq.com",
        "c.y.qq.com",
        "c6.y.qq.com",
        "u.y.qq.com",
    }
)
NETEASE_HOSTS: frozenset[str] = frozenset({"music.163.com", "y.music.163.com", "163cn.tv"})
QQ_HOSTS: frozenset[str] = frozenset({"y.qq.com", "i.y.qq.com", "i2.y.qq.com", "c.y.qq.com", "c6.y.qq.com", "u.y.qq.com"})

MAX_REDIRECT_HOPS = 5
MAX_REDIRECT_BYTES = 512 * 1024
MAX_API_BYTES = 4 * 1024 * 1024
DEFAULT_TIMEOUT_SECS = 15.0
MAX_IMPORT_SONGS = 1000

NETEASE_CORE_CHARTS: tuple[tuple[str, str], ...] = (
    ("19723756", "飙升榜"),
    ("3779629", "新歌榜"),
    ("3778678", "热歌榜"),
    ("2884035", "原创榜"),
)
NETEASE_PREFERRED_EXTRA_NAMES: tuple[str, ...] = (
    "欧美热歌榜",
    "欧美新歌榜",
    "日语榜",
    "韩语榜",
    "说唱榜",
    "电音榜",
    "国电榜",
    "古风榜",
    "云音乐ACG榜",
    "网络热歌榜",
    "黑胶VIP爱听榜",
)
NETEASE_MAX_CHARTS = 10

QQ_CURATED_CHARTS: tuple[tuple[str, str], ...] = (
    ("62", "飙升榜"),
    ("26", "热歌榜"),
    ("27", "新歌榜"),
    ("4", "流行指数榜"),
    ("5", "内地榜"),
    ("59", "香港地区榜"),
    ("61", "台湾地区榜"),
    ("3", "欧美榜"),
    ("16", "韩国榜"),
    ("17", "日本榜"),
)

_URL_IN_TEXT_RE = re.compile(r"https?://[^\s<>\"'\]】）)}]+", re.IGNORECASE)
_URL_TRAILING_PUNCT = ".,;:!?，。；：！？、）)】』」'\"`~"
_LINE_PREFIX_RE = re.compile(r"^\s*\d{1,4}[.、)\]]\s+")
_SPACED_SEP_RE = re.compile(r"\s+[-—–]\s+")


@dataclass(frozen=True)
class ParsedPlaylistRef:
    provider: str  # "netease" | "qq"
    resource_kind: str  # "playlist" | "chart"
    resource_id: str
    canonical_url: str


@dataclass(frozen=True)
class SourcePlaylist:
    provider: str  # "netease" | "qq" | "text"
    kind: str  # "playlist" | "chart" | "text"
    source_url: str
    source_key: str
    name: str
    cover_url: str
    songs: list[dict[str, Any]]
    warning: str = ""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Stop urllib from following redirects automatically so every hop is whitelist-checked."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
        return None


def is_allowed_source_url(url: str) -> bool:
    """True iff ``url`` uses http/https, carries no credentials, and targets an exact whitelisted host."""
    try:
        parsed = urllib.parse.urlsplit((url or "").strip())
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    return host in ALLOWED_SOURCE_HOSTS


def validate_source_url(url: str) -> urllib.parse.SplitResult:
    cleaned = (url or "").strip()
    if not cleaned or not is_allowed_source_url(cleaned):
        raise ImportServiceError(
            "invalid_url",
            "链接无法识别：仅支持网易云音乐与 QQ 音乐的公开歌单链接",
            400,
        )
    return urllib.parse.urlsplit(cleaned)


def extract_source_url(raw_text: str) -> str:
    """Extract the first http(s) URL from a raw link or share snippet."""
    text = (raw_text or "").strip()
    if not text:
        raise ImportServiceError("invalid_url", "链接无法识别：请输入网易云音乐或 QQ 音乐歌单链接", 400)
    match = _URL_IN_TEXT_RE.search(text)
    if not match:
        raise ImportServiceError(
            "invalid_url",
            "链接无法识别：未在输入内容中找到有效的 http/https 链接",
            400,
        )
    candidate = match.group(0).rstrip(_URL_TRAILING_PUNCT)
    validate_source_url(candidate)
    return candidate


def _extract_id_from_url(url: str) -> ParsedPlaylistRef | None:
    """Try to parse a Netease or QQ playlist/toplist ID directly from a whitelisted URL."""
    parsed = validate_source_url(url)
    host = (parsed.hostname or "").lower().rstrip(".")

    # Collect query params from both regular query and hash-fragment query (e.g. /#/playlist?id=123).
    qs: dict[str, list[str]] = urllib.parse.parse_qs(parsed.query)
    frag_path = ""
    if parsed.fragment:
        f_split = urllib.parse.urlsplit(parsed.fragment if parsed.fragment.startswith("/") else "/" + parsed.fragment)
        frag_path = f_split.path
        for k, vals in urllib.parse.parse_qs(f_split.query).items():
            qs.setdefault(k, []).extend(vals)

    combined_path = f"{parsed.path} {frag_path}".lower()

    if host in NETEASE_HOSTS:
        if host == "163cn.tv":
            return None
        pid = ""
        for key in ("id", "playlist_id"):
            vals = qs.get(key) or []
            if vals:
                digits = re.sub(r"\D", "", vals[0])
                if digits:
                    pid = digits
                    break
        if not pid:
            m = re.search(r"/(?:playlist|toplist)/(\d{4,20})", combined_path)
            if m:
                pid = m.group(1)
        if pid and ("playlist" in combined_path or "toplist" in combined_path or "my/m/music/playlist" in combined_path):
            kind = "chart" if "toplist" in combined_path else "playlist"
            return ParsedPlaylistRef(
                provider="netease",
                resource_kind=kind,
                resource_id=pid,
                canonical_url=f"https://music.163.com/playlist?id={pid}",
            )
        return None

    if host in QQ_HOSTS:
        if host in ("c.y.qq.com", "c6.y.qq.com"):
            # Short links sometimes still carry tid/id directly; only accept explicit numeric playlist IDs.
            for key in ("tid", "disstid", "id"):
                vals = qs.get(key) or []
                if vals and re.fullmatch(r"\d{5,20}", vals[0].strip()):
                    pid = vals[0].strip()
                    if "taoge" in combined_path or "playlist" in combined_path or "playsquare" in combined_path:
                        return ParsedPlaylistRef(
                            provider="qq",
                            resource_kind="playlist",
                            resource_id=pid,
                            canonical_url=f"https://y.qq.com/n/ryqq/playlist/{pid}",
                        )
            return None

        m_top = re.search(r"/toplist/(\d{1,10})", combined_path)
        if m_top:
            tid = m_top.group(1)
            return ParsedPlaylistRef(
                provider="qq",
                resource_kind="chart",
                resource_id=tid,
                canonical_url=f"https://y.qq.com/n/ryqq/toplist/{tid}",
            )

        pid = ""
        m = re.search(r"/(?:playlist|playsquare|taoge)/(\d{5,20})(?:\.html)?", combined_path)
        if m:
            pid = m.group(1)
        if not pid:
            for key in ("id", "tid", "disstid"):
                vals = qs.get(key) or []
                if vals and re.fullmatch(r"\d{5,20}", vals[0].strip()):
                    pid = vals[0].strip()
                    break
        if pid and any(tok in combined_path for tok in ("playlist", "playsquare", "taoge", "share/details")):
            return ParsedPlaylistRef(
                provider="qq",
                resource_kind="playlist",
                resource_id=pid,
                canonical_url=f"https://y.qq.com/n/ryqq/playlist/{pid}",
            )
        return None

    return None


def _normalize_https_cover(raw: object) -> str:
    url = str(raw or "").strip()
    if url.startswith("http://"):
        return "https://" + url[7:]
    return url if url.startswith("https://") else ""


def _make_song(
    *,
    title: str,
    artists: list[str],
    album: str,
    duration_ms: int,
    cover_url: str,
    ref_id: str,
) -> dict[str, Any]:
    clean_artists = [clean_one_line(a, 120) for a in artists if clean_one_line(a, 120)]
    return {
        "title": clean_one_line(title, 300),
        "artist": " / ".join(clean_artists),
        "artists": clean_artists,
        "album": clean_one_line(album, 300),
        "duration_ms": max(0, min(int(duration_ms or 0), 86_400_000)),
        "cover_url": _normalize_https_cover(cover_url),
        "ref_id": clean_one_line(ref_id, 64),
    }


def _qq_album_cover(album: dict[str, Any]) -> str:
    mid = clean_one_line(album.get("pmid") or album.get("mid"), 40)
    if mid and re.fullmatch(r"[A-Za-z0-9_-]{6,32}", mid):
        return f"https://y.gtimg.cn/music/photo_new/T002R300x300M000{mid}.jpg"
    return ""


def _parse_qq_song(raw: dict[str, Any], idx: int) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    title = clean_one_line(raw.get("title") or raw.get("name"), 300)
    if not title:
        return None
    singers = raw.get("singer") if isinstance(raw.get("singer"), list) else []
    artists = [clean_one_line(s.get("name"), 120) for s in singers if isinstance(s, dict) and s.get("name")]
    album_obj = raw.get("album") if isinstance(raw.get("album"), dict) else {}
    album_name = clean_one_line(album_obj.get("name") or raw.get("albumname"), 300)
    interval = int(raw.get("interval") or 0)
    mid = clean_one_line(raw.get("mid") or raw.get("id") or f"idx{idx}", 48)
    return _make_song(
        title=title,
        artists=artists,
        album=album_name,
        duration_ms=interval * 1000 if interval > 0 else 0,
        cover_url=_qq_album_cover(album_obj),
        ref_id=f"qq:{mid}",
    )


def _parse_netease_song(raw: dict[str, Any], idx: int) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    title = clean_one_line(raw.get("name"), 300)
    if not title:
        return None
    ar = raw.get("ar") if isinstance(raw.get("ar"), list) else raw.get("artists")
    artists = [clean_one_line(a.get("name"), 120) for a in (ar or []) if isinstance(a, dict) and a.get("name")]
    al = raw.get("al") if isinstance(raw.get("al"), dict) else (raw.get("album") if isinstance(raw.get("album"), dict) else {})
    album_name = clean_one_line(al.get("name"), 300)
    dt = int(raw.get("dt") or raw.get("duration") or 0)
    sid = clean_one_line(raw.get("id") or f"idx{idx}", 48)
    return _make_song(
        title=title,
        artists=artists,
        album=album_name,
        duration_ms=dt if dt > 0 else 0,
        cover_url=al.get("picUrl") or "",
        ref_id=f"ne:{sid}",
    )


def parse_text_song_list(text: str, name: str = "") -> SourcePlaylist:
    """Parse newline-separated '歌名 - 歌手' text into a SourcePlaylist (max 1000 lines)."""
    raw_lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
    if not raw_lines:
        raise ImportServiceError("playlist_unavailable", "歌单内容为空，请每行输入“歌名 - 歌手”", 400)
    warning = ""
    if len(raw_lines) > MAX_IMPORT_SONGS:
        warning = f"共提交 {len(raw_lines)} 行，已按上限截取前 {MAX_IMPORT_SONGS} 首"
        raw_lines = raw_lines[:MAX_IMPORT_SONGS]

    songs: list[dict[str, Any]] = []
    for idx, line in enumerate(raw_lines):
        cleaned = _LINE_PREFIX_RE.sub("", line).strip()
        if not cleaned:
            continue
        title = cleaned
        artist_raw = ""
        m = _SPACED_SEP_RE.search(cleaned)
        if m:
            title = cleaned[: m.start()].strip()
            artist_raw = cleaned[m.end() :].strip()
        elif "—" in cleaned:
            left, right = cleaned.split("—", 1)
            title, artist_raw = left.strip(), right.strip()
        elif "–" in cleaned:
            left, right = cleaned.split("–", 1)
            title, artist_raw = left.strip(), right.strip()
        elif "-" in cleaned and cleaned.count("-") == 1:
            left, right = cleaned.split("-", 1)
            if left.strip() and right.strip():
                title, artist_raw = left.strip(), right.strip()
        if not title:
            continue
        artists = [a.strip() for a in re.split(r"\s*[/,&、，×]\s*", artist_raw) if a.strip()] if artist_raw else []
        songs.append(
            _make_song(
                title=title,
                artists=artists,
                album="",
                duration_ms=0,
                cover_url="",
                ref_id=f"txt:{idx}",
            )
        )

    if not songs:
        raise ImportServiceError("playlist_unavailable", "未解析出有效歌曲，请每行输入“歌名 - 歌手”", 400)

    clean_name = clean_one_line(name, 120) or "文本导入歌单"
    return SourcePlaylist(
        provider="text",
        kind="text",
        source_url="",
        source_key="",
        name=clean_name,
        cover_url="",
        songs=songs,
        warning=warning,
    )


class ExternalSourceClient:
    """HTTP reader for public Netease/QQ playlists, charts, and whitelisted short links.

    Never sends cookies or credentials, validates every redirect hop against ``ALLOWED_SOURCE_HOSTS``,
    caps hop count and response body size, and supports injecting a custom transport in tests.
    """

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_TIMEOUT_SECS,
        http_fetch: Callable[[str, bytes | None, dict[str, str], float, int], tuple[int, dict[str, str], bytes]] | None = None,
    ) -> None:
        self.timeout = timeout
        self._http_fetch = http_fetch

    @staticmethod
    def _default_http_fetch(
        url: str,
        data: bytes | None,
        headers: dict[str, str],
        timeout: float,
        max_bytes: int,
    ) -> tuple[int, dict[str, str], bytes]:
        validate_source_url(url)
        opener = urllib.request.build_opener(_NoRedirectHandler())
        req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raise ImportServiceError("provider_error", "来源平台返回内容超过体积上限", 502)
                hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return int(getattr(resp, "status", 200)), hdrs, raw
        except urllib.error.HTTPError as exc:
            hdrs = {k.lower(): v for k, v in (exc.headers.items() if exc.headers else ())}
            if exc.code in (301, 302, 303, 307, 308):
                return int(exc.code), hdrs, b""
            raw = b""
            try:
                raw = exc.read(min(max_bytes, 64 * 1024))
            except Exception:
                pass
            return int(exc.code), hdrs, raw
        except (OSError, http.client.HTTPException, urllib.error.URLError) as exc:
            logger.warning("External source request failed for %s: %s", url.split("?", 1)[0], type(exc).__name__)
            raise ImportServiceError("provider_error", "无法连接来源平台，请检查网络或稍后重试", 502) from exc

    def resolve_playlist_url(self, raw_input: str) -> ParsedPlaylistRef:
        """Extract URL, follow up to 5 whitelisted redirects if needed, and return ParsedPlaylistRef."""
        current = extract_source_url(raw_input)
        direct = _extract_id_from_url(current)
        if direct is not None:
            return direct

        headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,*/*"}
        fetcher = self._http_fetch or self._default_http_fetch
        for hop in range(MAX_REDIRECT_HOPS + 1):
            validate_source_url(current)
            status, resp_headers, _body = fetcher(current, None, headers, self.timeout, MAX_REDIRECT_BYTES)
            if status in (301, 302, 303, 307, 308):
                loc = (resp_headers.get("location") or "").strip()
                if not loc:
                    break
                if hop >= MAX_REDIRECT_HOPS:
                    raise ImportServiceError("invalid_url", "链接重定向次数过多，无法解析目标歌单", 400)
                next_url = urllib.parse.urljoin(current, loc)
                if not is_allowed_source_url(next_url):
                    raise ImportServiceError(
                        "invalid_url",
                        "链接跳转到了不受支持的域名，已拒绝访问",
                        400,
                    )
                current = next_url
                found = _extract_id_from_url(current)
                if found is not None:
                    return found
                continue
            found = _extract_id_from_url(current)
            if found is not None:
                return found
            break

        raise ImportServiceError(
            "invalid_url",
            "链接无法识别：未能从中提取有效的网易云或 QQ 音乐歌单编号",
            400,
        )

    def _fetch_json(self, url: str, *, data: bytes | None = None, referer: str = "") -> dict[str, Any]:
        validate_source_url(url)
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json, text/plain, */*",
        }
        if data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if referer:
            headers["Referer"] = referer
        fetcher = self._http_fetch or self._default_http_fetch
        status, _hdrs, raw = fetcher(url, data, headers, self.timeout, MAX_API_BYTES)
        if status in (401, 403, 404):
            raise ImportServiceError("playlist_unavailable", "歌单不存在、已设为私密或暂时无法访问", 404)
        if status != 200:
            raise ImportServiceError("provider_error", f"来源平台接口返回异常（HTTP {status}），可能接口已变动", 502)
        try:
            parsed = json.loads(raw.decode("utf-8", "replace"))
        except Exception as exc:
            raise ImportServiceError("provider_error", "来源平台返回的数据格式异常，可能接口已变动", 502) from exc
        if not isinstance(parsed, dict):
            raise ImportServiceError("provider_error", "来源平台返回的数据结构不符合预期，可能接口已变动", 502)
        return parsed

    # ---- Netease Cloud Music ----------------------------------------------

    def fetch_netease_playlist(self, playlist_id: str, *, kind: str = "playlist") -> SourcePlaylist:
        pid = re.sub(r"\D", "", str(playlist_id or ""))
        if not pid:
            raise ImportServiceError("invalid_url", "链接无法识别：缺少有效的网易云歌单编号", 400)
        url = f"https://music.163.com/api/v6/playlist/detail?id={pid}&n={MAX_IMPORT_SONGS}"
        payload = self._fetch_json(url, referer="https://music.163.com/")
        code = payload.get("code")
        if code in (401, 403, 404):
            raise ImportServiceError("playlist_unavailable", "该网易云歌单不存在或已设为私密", 404)
        if code is not None and code != 200:
            raise ImportServiceError("provider_error", f"网易云接口返回异常（code={code}），可能接口已变动", 502)
        pl = payload.get("playlist")
        if not isinstance(pl, dict):
            raise ImportServiceError("playlist_unavailable", "该网易云歌单不存在、已设为私密或无权访问", 404)

        raw_track_ids = pl.get("trackIds") if isinstance(pl.get("trackIds"), list) else []
        ordered_ids: list[int] = []
        for entry in raw_track_ids:
            if isinstance(entry, dict) and entry.get("id") is not None:
                try:
                    ordered_ids.append(int(entry["id"]))
                except (TypeError, ValueError):
                    continue

        initial_tracks = pl.get("tracks") if isinstance(pl.get("tracks"), list) else []
        by_id: dict[int, dict[str, Any]] = {}
        for item in initial_tracks:
            if isinstance(item, dict) and item.get("id") is not None:
                try:
                    by_id[int(item["id"])] = item
                except (TypeError, ValueError):
                    continue

        if not ordered_ids and by_id:
            ordered_ids = list(by_id.keys())
        if not ordered_ids:
            raise ImportServiceError("playlist_unavailable", "该网易云歌单为空或已设为私密", 404)

        total_raw = max(len(ordered_ids), int(pl.get("trackCount") or 0))
        warning = ""
        if len(ordered_ids) > MAX_IMPORT_SONGS:
            warning = f"原歌单共 {total_raw} 首，已按上限截取前 {MAX_IMPORT_SONGS} 首"
            ordered_ids = ordered_ids[:MAX_IMPORT_SONGS]

        missing = [tid for tid in ordered_ids if tid not in by_id]
        for offset in range(0, len(missing), 200):
            batch = missing[offset : offset + 200]
            body = ("c=" + urllib.parse.quote(json.dumps([{"id": tid} for tid in batch], separators=(",", ":")))).encode(
                "utf-8"
            )
            detail = self._fetch_json(
                "https://music.163.com/api/v3/song/detail",
                data=body,
                referer="https://music.163.com/",
            )
            songs_raw = detail.get("songs")
            if not isinstance(songs_raw, list):
                raise ImportServiceError("provider_error", "网易云曲目详情接口返回结构异常，可能接口已变动", 502)
            for item in songs_raw:
                if isinstance(item, dict) and item.get("id") is not None:
                    try:
                        by_id[int(item["id"])] = item
                    except (TypeError, ValueError):
                        continue

        songs: list[dict[str, Any]] = []
        for idx, tid in enumerate(ordered_ids):
            raw_song = by_id.get(tid)
            if not raw_song:
                continue
            parsed_song = _parse_netease_song(raw_song, idx)
            if parsed_song:
                songs.append(parsed_song)

        if not songs:
            raise ImportServiceError("playlist_unavailable", "该网易云歌单为空或歌曲信息不可读取", 404)

        name = clean_one_line(pl.get("name"), 200) or f"网易云歌单 {pid}"
        cover_url = _normalize_https_cover(pl.get("coverImgUrl"))
        return SourcePlaylist(
            provider="netease",
            kind=kind,
            source_url=f"https://music.163.com/playlist?id={pid}",
            source_key=f"netease:{kind}:{pid}",
            name=name,
            cover_url=cover_url,
            songs=songs,
            warning=warning,
        )

    def fetch_netease_toplists(self) -> list[dict[str, Any]]:
        """Fetch curated 8-10 Netease charts (core 4 first, then popular entries from /api/toplist)."""
        payload = self._fetch_json("https://music.163.com/api/toplist", referer="https://music.163.com/")
        raw_list = payload.get("list")
        if not isinstance(raw_list, list):
            raise ImportServiceError("provider_error", "网易云榜单列表接口返回结构异常，可能接口已变动", 502)

        by_id: dict[str, dict[str, Any]] = {}
        all_rows: list[dict[str, Any]] = []
        for row in raw_list:
            if not isinstance(row, dict) or not row.get("id"):
                continue
            cid = str(row["id"]).strip()
            entry = {
                "id": cid,
                "name": clean_one_line(row.get("name"), 120) or f"榜单 {cid}",
                "cover_url": _normalize_https_cover(row.get("coverImgUrl")),
                "update_time": int(row.get("updateTime") or 0) // 1000,
            }
            by_id[cid] = entry
            all_rows.append(entry)

        selected: list[dict[str, Any]] = []
        seen: set[str] = set()
        for cid, fallback_name in NETEASE_CORE_CHARTS:
            entry = by_id.get(cid) or {"id": cid, "name": fallback_name, "cover_url": "", "update_time": 0}
            selected.append(entry)
            seen.add(cid)

        for preferred_name in NETEASE_PREFERRED_EXTRA_NAMES:
            if len(selected) >= NETEASE_MAX_CHARTS:
                break
            match = next((r for r in all_rows if r["id"] not in seen and preferred_name in r["name"]), None)
            if match:
                selected.append(match)
                seen.add(match["id"])

        for row in all_rows:
            if len(selected) >= NETEASE_MAX_CHARTS:
                break
            if row["id"] not in seen:
                selected.append(row)
                seen.add(row["id"])

        return selected[:NETEASE_MAX_CHARTS]

    # ---- QQ Music ---------------------------------------------------------

    def _qq_musicu(self, req_obj: dict[str, Any]) -> dict[str, Any]:
        encoded = urllib.parse.quote(json.dumps(req_obj, separators=(",", ":"), ensure_ascii=False))
        url = f"https://u.y.qq.com/cgi-bin/musicu.fcg?format=json&data={encoded}"
        payload = self._fetch_json(url, referer="https://y.qq.com/")
        t = payload.get("t")
        if not isinstance(t, dict):
            raise ImportServiceError("provider_error", "QQ 音乐接口返回结构异常，可能接口已变动", 502)
        return t

    def fetch_qq_playlist(self, disstid: str) -> SourcePlaylist:
        pid = re.sub(r"\D", "", str(disstid or ""))
        if not pid:
            raise ImportServiceError("invalid_url", "链接无法识别：缺少有效的 QQ 音乐歌单编号", 400)

        songs: list[dict[str, Any]] = []
        raw_offset = 0
        total_raw = 0
        name = ""
        cover_url = ""
        page_size = 30
        max_pages = (MAX_IMPORT_SONGS // page_size) + 2

        for _ in range(max_pages):
            t = self._qq_musicu(
                {
                    "t": {
                        "module": "music.srfDissInfo.aiDissInfo",
                        "method": "uniform_get_Dissinfo",
                        "param": {
                            "disstid": int(pid),
                            "userinfo": 1,
                            "tag": 1,
                            "orderlist": 1,
                            "song_begin": raw_offset,
                            "song_num": page_size,
                            "onlysonglist": 0,
                            "enc_host_uin": "",
                        },
                    }
                }
            )
            data = t.get("data")
            if not isinstance(data, dict):
                if t.get("code") not in (0, None):
                    raise ImportServiceError("playlist_unavailable", "该 QQ 音乐歌单不存在或已设为私密", 404)
                raise ImportServiceError("provider_error", "QQ 音乐歌单接口返回结构异常，可能接口已变动", 502)

            dirinfo = data.get("dirinfo") if isinstance(data.get("dirinfo"), dict) else {}
            if not dirinfo and not songs:
                raise ImportServiceError("playlist_unavailable", "该 QQ 音乐歌单不存在、已设为私密或歌单为空", 404)

            if not name:
                name = clean_one_line(dirinfo.get("title"), 200) or f"QQ 音乐歌单 {pid}"
            if not cover_url:
                cover_url = _normalize_https_cover(dirinfo.get("picurl") or dirinfo.get("picurl2"))
            songnum = int(dirinfo.get("songnum") or 0)
            if songnum > total_raw:
                total_raw = songnum

            batch = data.get("songlist")
            if not isinstance(batch, list) or not batch:
                break
            raw_offset += len(batch)
            for raw_song in batch:
                parsed = _parse_qq_song(raw_song, len(songs))
                if parsed:
                    songs.append(parsed)
                if len(songs) >= MAX_IMPORT_SONGS:
                    break
            if len(songs) >= MAX_IMPORT_SONGS or raw_offset >= MAX_IMPORT_SONGS or (total_raw > 0 and raw_offset >= total_raw):
                break

        if not songs:
            raise ImportServiceError("playlist_unavailable", "该 QQ 音乐歌单为空或已设为私密", 404)

        warning = ""
        if total_raw > MAX_IMPORT_SONGS:
            warning = f"原歌单共 {total_raw} 首，已按上限截取前 {MAX_IMPORT_SONGS} 首"

        return SourcePlaylist(
            provider="qq",
            kind="playlist",
            source_url=f"https://y.qq.com/n/ryqq/playlist/{pid}",
            source_key=f"qq:playlist:{pid}",
            name=name,
            cover_url=cover_url,
            songs=songs[:MAX_IMPORT_SONGS],
            warning=warning,
        )

    def fetch_qq_toplists(self) -> list[dict[str, Any]]:
        """Fetch curated 10 QQ Music charts enriched with cover URLs from GetAll."""
        t = self._qq_musicu(
            {
                "t": {
                    "module": "musicToplist.ToplistInfoServer",
                    "method": "GetAll",
                    "param": {},
                }
            }
        )
        data = t.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("group"), list):
            raise ImportServiceError("provider_error", "QQ 音乐榜单列表接口返回结构异常，可能接口已变动", 502)

        by_id: dict[str, dict[str, Any]] = {}
        for group in data.get("group") or []:
            if not isinstance(group, dict):
                continue
            for item in group.get("toplist") or []:
                if not isinstance(item, dict) or item.get("topId") is None:
                    continue
                tid = str(item["topId"]).strip()
                by_id[tid] = {
                    "id": tid,
                    "name": clean_one_line(item.get("title") or item.get("titleDetail"), 120) or f"榜单 {tid}",
                    "cover_url": _normalize_https_cover(
                        item.get("frontPicUrl") or item.get("headPicUrl") or item.get("mbFrontPicUrl")
                    ),
                }

        out: list[dict[str, Any]] = []
        for tid, fallback_name in QQ_CURATED_CHARTS:
            entry = by_id.get(tid) or {"id": tid, "name": fallback_name, "cover_url": ""}
            out.append(entry)
        return out

    def fetch_qq_chart(self, top_id: str, *, num: int = 100) -> SourcePlaylist:
        tid = re.sub(r"\D", "", str(top_id or ""))
        if not tid:
            raise ImportServiceError("invalid_url", "无效的 QQ 音乐榜单编号", 400)
        t = self._qq_musicu(
            {
                "t": {
                    "module": "musicToplist.ToplistInfoServer",
                    "method": "GetDetail",
                    "param": {"topId": int(tid), "offset": 0, "num": min(MAX_IMPORT_SONGS, max(1, int(num))), "period": ""},
                }
            }
        )
        data = t.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("songInfoList"), list):
            raise ImportServiceError("provider_error", "QQ 音乐榜单详情接口返回结构异常，可能接口已变动", 502)
        meta = data.get("data") if isinstance(data.get("data"), dict) else {}
        songs: list[dict[str, Any]] = []
        for idx, raw_song in enumerate(data.get("songInfoList") or []):
            parsed = _parse_qq_song(raw_song, idx)
            if parsed:
                songs.append(parsed)
            if len(songs) >= MAX_IMPORT_SONGS:
                break
        if not songs:
            raise ImportServiceError("playlist_unavailable", "该 QQ 音乐榜单当前无歌曲数据", 404)
        fallback_name = dict(QQ_CURATED_CHARTS).get(tid, f"QQ 榜单 {tid}")
        name = clean_one_line(meta.get("title") or meta.get("titleDetail"), 200) or fallback_name
        cover_url = _normalize_https_cover(meta.get("frontPicUrl") or meta.get("headPicUrl"))
        return SourcePlaylist(
            provider="qq",
            kind="chart",
            source_url=f"https://y.qq.com/n/ryqq/toplist/{tid}",
            source_key=f"qq:chart:{tid}",
            name=name,
            cover_url=cover_url,
            songs=songs,
            warning="",
        )

    def fetch_from_url(self, raw_input: str) -> SourcePlaylist:
        ref = self.resolve_playlist_url(raw_input)
        if ref.provider == "netease":
            return self.fetch_netease_playlist(ref.resource_id, kind="playlist")
        if ref.provider == "qq":
            if ref.resource_kind == "chart":
                pl = self.fetch_qq_chart(ref.resource_id)
                return SourcePlaylist(
                    provider="qq",
                    kind="playlist",
                    source_url=pl.source_url,
                    source_key=f"qq:toplist:{ref.resource_id}",
                    name=pl.name,
                    cover_url=pl.cover_url,
                    songs=pl.songs,
                    warning=pl.warning,
                )
            return self.fetch_qq_playlist(ref.resource_id)
        raise ImportServiceError("invalid_url", "链接无法识别：仅支持网易云音乐与 QQ 音乐链接", 400)
