"""FastAPI application factory and REST/streaming routes for Auretone."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from backend import __version__
from backend.apple.account_pool import AccountPool, AccountPoolError
from backend.apple.amp_client import DISCOVER_CATEGORIES, AmpCatalogClient, AmpHttpError
from backend.apple.hiro_login import HiroLoginManager
from backend.apple.hiro_runner import HiroRunner
from backend.apple.storefronts import STOREFRONT_COUNTRY_CODES, normalize_storefront
from backend.apple.subscriptions import SubscriptionError, SubscriptionService
from backend.auth import SESSION_COOKIE_NAME, AuthError, AuthService
from backend.config import AuretoneConfig
from backend.db import Database
from backend.imports import ImportServiceError
from backend.imports.charts import ExternalChartsService
from backend.imports.itunes import get_global_itunes_client
from backend.imports.service import PlaylistImportService
from backend.imports.sources import ExternalSourceClient
from backend.ratelimit import AuthRateLimiter, client_ip, format_wait_zh
from backend.pipeline.audit import AuditError, LibraryAuditService
from backend.pipeline.faststream import FastStream
from backend.pipeline.lyrics import read_track_lyrics, resolve_music_file
from backend.pipeline.ondemand import FORBIDDEN_MESSAGE, OnDemandError, OnDemandStreamService
from backend.pipeline.pinyin_search import (
    ScoreTuple,
    build_track_sql_filter,
    parse_search_query,
    score_entity_search,
    track_secondary_fields,
)
from backend.pipeline.playcontext import CONTEXT_SONGS
from backend.pipeline.region_upgrade import RegionUpgradeService
from backend.pipeline.scanner import LibraryScanner
from backend.streaming import file_response, is_continuation, transcode_response
from backend.subsonic.featured import OfficialPlaylists
from backend.subsonic.library import SUBSONIC_STOREFRONTS, SubsonicLibrary
from backend.subsonic.router import create_subsonic_router
from backend.workers.queue import ALBUM_AUTOCOMPLETE_MODES, JobQueueWorker

PLAY_CONTEXT_PATTERN = "^(album|playlist|search)?$"
FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
REDACTED_VALIDATION_PREFIXES = (
    "/api/accounts/login-sessions",
    "/api/auth/",
    "/api/me/subsonic",
    "/api/users",
)


# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------


class SetupRequest(BaseModel):
    username: str
    password: str = Field(repr=False)
    display_name: str = ""


class LoginRequest(BaseModel):
    username: str
    password: str = Field(repr=False)


class UpdateSelfRequest(BaseModel):
    current_password: str | None = Field(default=None, repr=False)
    username: str | None = None
    display_name: str | None = None
    new_password: str | None = Field(default=None, repr=False)


class SubsonicSyncRequest(BaseModel):
    sync_web_password: bool
    current_password: str | None = Field(default=None, repr=False)


class CreateUserRequest(BaseModel):
    username: str
    password: str = Field(repr=False)
    display_name: str = ""
    role: str = "member"
    can_ondemand_download: bool = False
    can_web_login: bool = True


class UpdateUserRequest(BaseModel):
    display_name: str | None = None
    role: str | None = None
    is_active: bool | None = None
    reset_password: str | None = Field(default=None, repr=False)
    can_ondemand_download: bool | None = None
    can_web_login: bool | None = None


class AddAccountRequest(BaseModel):
    label: str
    storefront: str = ""
    priority: int = 100
    daily_limit: int = 500
    region_tags: list[str] = Field(default_factory=list)
    state_dir: str | None = None


class UpdateAccountRequest(BaseModel):
    label: str | None = None
    storefront: str | None = None
    enabled: bool | None = None
    priority: int | None = None
    daily_limit: int | None = None
    region_tags: list[str] | None = None
    clear_cooldown: bool = False


class ReorderAccountsRequest(BaseModel):
    account_ids: list[str]


class StartLoginRequest(BaseModel):
    email: str
    password: str = Field(repr=False)
    label: str = ""
    account_id: str | None = None
    two_factor_code: str | None = Field(default=None, repr=False)
    no_library_init: bool = True


class SubmitTwoFactorRequest(BaseModel):
    code: str = Field(repr=False)


class UpdateSettingsRequest(BaseModel):
    output_format: str | None = None
    metadata_lang: str | None = None
    simplify_lyrics: bool | None = None
    write_lrc: bool | None = None
    concurrency: int | None = None
    throttle_min_secs: float | None = None
    throttle_max_secs: float | None = None
    auto_sync_subscriptions: bool | None = None
    auto_sync_interval_hours: int | None = None
    auto_enqueue_synced: bool | None = None
    theme: str | None = None
    subsonic_storefront: str | None = None
    subsonic_chart_storefronts: list[str] | None = Field(default=None, max_length=50)
    public_base_url: str | None = None
    ondemand_prefetch_count: int | None = None
    ondemand_prefetch_album_first: bool | None = None
    auto_complete_album_mode: str | None = None
    auto_complete_album_max_tracks: int | None = None
    auto_quota_reserve: int | None = None
    auto_region_upgrade: bool | None = None
    auto_region_upgrade_unknown_source: bool | None = None
    delete_replaced_files: bool | None = None


class PlayContextSong(BaseModel):
    id: str = Field(pattern=r"^(am-song-[0-9]{1,20}|trk_[0-9a-f]{1,64})$")
    isrc: str = Field(default="", max_length=32)


class PlayContextRequest(BaseModel):
    kind: str = Field(pattern="^(album|playlist)$")
    key: str = Field(min_length=1, max_length=200)
    songs: list[PlayContextSong] = Field(max_length=CONTEXT_SONGS)
    album_id: str = Field(default="", pattern="^[0-9]{0,20}$")
    storefront: str = Field(default="", max_length=16)
    prepare_first: bool = False


class EnqueueDownloadRequest(BaseModel):
    items: list[dict[str, Any]]
    priority: int = 100


class AddSubscriptionRequest(BaseModel):
    artist_id: str
    name: str = ""
    preferred_storefront: str = ""
    include_singles: bool | None = None
    skip_soundtracks: bool | None = None
    artist_match_only: bool | None = None
    filter_rules: dict[str, Any] | None = None
    sync_now: bool = True


class UpdateSubscriptionRequest(BaseModel):
    preferred_storefront: str | None = None
    include_singles: bool | None = None
    skip_soundtracks: bool | None = None
    artist_match_only: bool | None = None
    filter_rules: dict[str, Any] | None = None
    enabled: bool | None = None


class SubscriptionOverrideItem(BaseModel):
    ref_id: str | None = None
    album_id: str | None = None
    override: str


class SubscriptionOverridesRequest(BaseModel):
    items: list[SubscriptionOverrideItem]


class ParseUrlRequest(BaseModel):
    url: str


class CreatePlaylistImportRequest(BaseModel):
    url: str | None = None
    text: str | None = None
    name: str = ""


class PatchImportItemRequest(BaseModel):
    song: dict[str, Any] | None = None
    skip: bool | None = None


class ConfirmPlaylistImportRequest(BaseModel):
    positions: list[int] | None = None
    create_playlist: bool = False
    playlist_name: str = ""


class ChartDownloadRequest(BaseModel):
    ref_ids: list[str] = Field(default_factory=list)


_FRONTEND_FINGERPRINT_FILES = ("index.html", "styles.css", "app.js", "nav.js", "player.js", "manifest.webmanifest")


class _FrontendAssetCache:
    """In-memory cache of fingerprinted index.html and app.js, auto-invalidated on file mtime/size changes."""

    def __init__(self, frontend_dir: Path) -> None:
        self._dir = frontend_dir
        self._sig: tuple[tuple[str, int, int], ...] | None = None
        self.stamp: str = __version__
        self.index_html: str | None = None
        self.app_js_bytes: bytes | None = None

    def refresh(self) -> None:
        if not self._dir.is_dir():
            return
        cur_sig: list[tuple[str, int, int]] = []
        for rel in _FRONTEND_FINGERPRINT_FILES:
            fp = self._dir / rel
            if fp.is_file():
                st = fp.stat()
                cur_sig.append((rel, st.st_mtime_ns, st.st_size))
        sig_tuple = tuple(cur_sig)
        if sig_tuple == self._sig:
            return

        digest = hashlib.sha256()
        for rel, _, _ in sig_tuple:
            digest.update(rel.encode("utf-8"))
            digest.update((self._dir / rel).read_bytes())
        stamp = f"{__version__}.{digest.hexdigest()[:8]}"

        idx_file = self._dir / "index.html"
        index_html = (
            idx_file.read_text(encoding="utf-8").replace(f"?v={__version__}", f"?v={stamp}")
            if idx_file.is_file()
            else None
        )
        app_file = self._dir / "app.js"
        app_js_bytes = (
            app_file.read_text(encoding="utf-8").replace(f"?v={__version__}", f"?v={stamp}").encode("utf-8")
            if app_file.is_file()
            else None
        )

        self._sig = sig_tuple
        self.stamp = stamp
        self.index_html = index_html
        self.app_js_bytes = app_js_bytes


class _RevalidatingStaticFiles(StaticFiles):
    """Ensure browsers and iOS standalone PWAs revalidate HTML/CSS/JS via ETag and content fingerprint."""

    def __init__(self, *, directory: str, asset_cache: _FrontendAssetCache) -> None:
        super().__init__(directory=directory)
        self._asset_cache = asset_cache

    async def get_response(self, path: str, scope: Any) -> Response:
        if path == "app.js":
            self._asset_cache.refresh()
            payload = self._asset_cache.app_js_bytes
            if payload is not None:
                etag = f'"{self._asset_cache.stamp}"'
                headers = {
                    "Cache-Control": "no-cache",
                    "ETag": etag,
                    "Content-Length": str(len(payload)),
                }
                inm = ""
                for k, v in scope.get("headers") or ():
                    if k.lower() == b"if-none-match":
                        inm = v.decode("latin-1")
                        break
                if inm and (etag in inm or f"W/{etag}" in inm or inm.strip() == "*"):
                    return Response(status_code=304, headers={"Cache-Control": "no-cache", "ETag": etag})
                method = str(scope.get("method") or "GET").upper()
                return Response(
                    content=b"" if method == "HEAD" else payload,
                    media_type="text/javascript; charset=utf-8",
                    headers=headers,
                )
        resp = await super().get_response(path, scope)
        if resp.status_code == 200 and path.endswith((".js", ".css", ".html", ".webmanifest")):
            resp.headers.setdefault("Cache-Control", "no-cache")
        return resp


class CreateApiTokenRequest(BaseModel):
    label: str
    scope: str = "read_only"


class AuditMatchRequest(BaseModel):
    track_ids: list[str]
    storefront: str = ""


class AuditUpgradeRequest(BaseModel):
    items: list[dict[str, Any]]


class AuditTrashRequest(BaseModel):
    track_ids: list[str]


class SimplifyLyricsRequest(BaseModel):
    track_ids: list[str] = Field(default_factory=list, max_length=500)
    after_id: str = Field(default="", max_length=64)
    max_writes: int = Field(default=80, ge=1, le=500)


class EditTrackRequest(BaseModel):
    title: str | None = None
    artist: str | None = None
    album: str | None = None
    album_artist: str | None = None
    genre: str | None = None
    release_date: str | None = None
    track_no: int | None = None
    disc_no: int | None = None
    normalize_path: bool = False


# ---------------------------------------------------------------------------
# App container & factory
# ---------------------------------------------------------------------------


class AuretoneRuntime:
    def __init__(self, cfg: AuretoneConfig) -> None:
        self.cfg = cfg
        self.cfg.ensure_dirs()
        self.db = Database(cfg.db_path, music_dir=cfg.music_dir)
        self.auth = AuthService(self.db, cfg)
        self.auth.seed_from_env()
        self.rate_limiter = AuthRateLimiter()
        self.pool = AccountPool(self.db, cfg)
        self.pool.discover_existing_state_dirs()
        self.amp = AmpCatalogClient(cfg)
        self.itunes = get_global_itunes_client()
        self.amp.itunes_client = self.itunes
        self.hiro = HiroRunner(cfg)
        self.logins = HiroLoginManager(cfg, self.pool, self.hiro)
        self.scanner = LibraryScanner(self.db, cfg)
        self.queue = JobQueueWorker(self.db, cfg, self.pool, self.amp, self.hiro, self.scanner)
        self.subs = SubscriptionService(self.db, self.pool, self.amp, self.queue)
        self.queue.auto_sync = self.subs.run_auto_sync
        self.queue.reconcile_subscription = self.subs._prune_and_reconcile
        self.scanner.on_library_changed = lambda _summary: self.subs._prune_and_reconcile(None)
        self.region_upgrade = RegionUpgradeService(self.db, self.pool, self.amp, self.queue)
        self.queue.region_upgrade = self.region_upgrade.run_once
        self.import_sources = ExternalSourceClient()
        self.imports = PlaylistImportService(
            self.db,
            self.pool,
            self.amp,
            self.queue,
            sources=self.import_sources,
            itunes=self.itunes,
        )
        self.queue.on_job_finished = self.imports.on_job_finished
        self.charts = ExternalChartsService(self.db, self.import_sources, self.imports)
        self.ondemand = OnDemandStreamService(self.db, cfg, self.pool, self.amp, self.queue)
        self.audit = LibraryAuditService(self.db, cfg, self.pool, self.amp, self.scanner, self.queue)
        self.featured = OfficialPlaylists(self.amp)
        self.subsonic = SubsonicLibrary(self)

    def warm_subsonic_playlists(self) -> None:
        """Load the official playlists ahead of time, provided anybody uses a Subsonic client."""
        if self.cfg.start_worker and self.auth.has_subsonic_users():
            self.subsonic.warm_playlists()


_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def is_lan_host(host: str) -> bool:
    """Return True if host is localhost, a local DNS suffix, or a private/loopback/link-local IP."""
    h = (host or "").strip().lower().rstrip(".")
    if not h:
        return False
    if h == "localhost" or h.endswith((".local", ".lan", ".internal", ".home.arpa")):
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    if ip.is_private or ip.is_loopback or ip.is_link_local:
        return True
    return isinstance(ip, ipaddress.IPv4Address) and ip in _CGNAT_NET


def normalize_public_base_url(raw: str) -> tuple[str, bool]:
    """Validate and normalize public_base_url. Returns (normalized_url, warn_plain_http)."""
    cleaned = (raw or "").strip()
    if not cleaned:
        return "", False
    if len(cleaned) > 256:
        raise HTTPException(status_code=400, detail="对外访问地址过长（最多 256 个字符）")
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise HTTPException(status_code=400, detail="对外访问地址不能包含空白或控制字符")
    if "\\" in cleaned:
        raise HTTPException(status_code=400, detail="对外访问地址格式不正确")
    if "?" in cleaned or "#" in cleaned:
        raise HTTPException(status_code=400, detail="对外访问地址不能包含查询参数（?）或片段（#）")
    try:
        parsed = urlsplit(cleaned)
        port = parsed.port
        host = parsed.hostname
    except ValueError:
        raise HTTPException(status_code=400, detail="对外访问地址格式不正确")
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise HTTPException(status_code=400, detail="对外访问地址必须以 http:// 或 https:// 开头")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise HTTPException(status_code=400, detail="对外访问地址不能包含用户名或密码")
    if not host:
        raise HTTPException(status_code=400, detail="对外访问地址缺少有效的主机名或 IP")
    if "[" in parsed.netloc or "]" in parsed.netloc:
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise HTTPException(status_code=400, detail="对外访问地址中的 IPv6 地址无效")
    if port is not None and not (1 <= port <= 65535):
        raise HTTPException(status_code=400, detail="对外访问地址的端口号无效")
    # Preserve normalized host/port and optional path prefix, stripping trailing slashes
    # and a single trailing /rest segment (players append /rest/ automatically).
    host_display = f"[{host}]" if ":" in host else host
    netloc = f"{host_display}:{port}" if port is not None else host_display
    path = (parsed.path or "").rstrip("/")
    if path.lower() == "/rest":
        path = ""
    elif path.lower().endswith("/rest"):
        path = path[:-5].rstrip("/")
    normalized = f"{scheme}://{netloc}{path}"
    warn_plain_http = scheme == "http" and not is_lan_host(host)
    return normalized, warn_plain_http


def _is_https_request(request: Request) -> bool:
    """Whether this request arrived over HTTPS (directly or via reverse proxy X-Forwarded-Proto).

    Used ONLY for the session cookie Secure flag; never for rate limiting or client IP.
    """
    if (request.url.scheme or "").lower() == "https":
        return True
    xfp = request.headers.get("x-forwarded-proto") or ""
    first = xfp.split(",", 1)[0].strip().lower()
    return first == "https"


def _cookie_secure(request: Request, cfg: AuretoneConfig) -> bool:
    return bool(cfg.cookie_secure or _is_https_request(request))


def _set_session_cookie(response: Response, token: str, cfg: AuretoneConfig, request: Request) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(request, cfg),
        max_age=cfg.session_ttl_days * 86400,
        path="/",
    )


def _clear_session_cookie(response: Response, cfg: AuretoneConfig, request: Request) -> None:
    response.delete_cookie(
        SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(request, cfg),
    )


def _format_track_row(row: Any) -> dict[str, Any]:
    try:
        artists = json.loads(row["artists_json"] or "[]")
    except Exception:
        artists = [row["artist"]]
    return {
        "id": row["id"],
        "title": row["title"],
        "artist": row["artist"],
        "artists": artists,
        "album": row["album"],
        "album_artist": row["album_artist"],
        "initial": row["initial"],
        "genre": row["genre"],
        "release_date": row["release_date"],
        "track_no": int(row["track_no"]),
        "disc_no": int(row["disc_no"]),
        "duration_ms": int(row["duration_ms"]),
        "isrc": row["isrc"],
        "apple_song_id": row["apple_song_id"],
        "source_storefront": row["source_storefront"],
        "codec": row["codec"],
        "bit_depth": int(row["bit_depth"]),
        "sample_rate": int(row["sample_rate"]),
        "bitrate_bps": int(row["bitrate_bps"]),
        "channels": int(row["channels"]),
        "quality_tier": row["quality_tier"],
        "file_path": row["file_path"],
        "file_size": int(row["file_size"]),
        "has_cover": bool(row["has_cover"]),
        "cover_hash": row["cover_hash"],
        "cover_url": f"/api/covers/{row['cover_hash']}" if row["cover_hash"] else "",
        "has_lyrics": bool(row["has_lyrics"]),
        "has_embedded_lyrics": int(row["has_embedded_lyrics"]) == 1,
        "has_lrc": bool(row["has_lrc"]),
    }


def _format_stream(stream: FastStream, adam_id: str) -> dict[str, Any]:
    """The same summary for a song that is not in the library yet; its ID, lyrics and cover hash come with the archive."""
    song, info = stream.song, stream.info
    artist = song.get("artist") or ""
    return {
        "id": f"am-song-{adam_id}",
        "title": song.get("title") or "",
        "artist": artist,
        "artists": song.get("artists") or [artist],
        "album": song.get("album") or "",
        "album_artist": song.get("album_artist") or artist,
        "initial": "",
        "genre": song.get("genre") or "",
        "release_date": song.get("release_date") or "",
        "track_no": int(song.get("track_no") or 0),
        "disc_no": int(song.get("disc_no") or 1),
        "duration_ms": info["duration_ms"],
        "isrc": song.get("isrc") or "",
        "apple_song_id": adam_id,
        "source_storefront": song.get("source_storefront") or song.get("storefront") or "",
        **{k: info[k] for k in ("codec", "bit_depth", "sample_rate", "bitrate_bps", "channels", "quality_tier", "file_size")},
        "file_path": "",
        "has_cover": bool(song.get("cover_url")),
        "cover_hash": "",
        "cover_url": song.get("cover_url") or "",
        "has_lyrics": False,
        "has_embedded_lyrics": False,
        "has_lrc": False,
    }


def create_app(cfg: AuretoneConfig | None = None) -> FastAPI:
    config = cfg or AuretoneConfig()
    rt = AuretoneRuntime(config)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        rt.featured.stopped = False
        rt.queue._stop.clear()
        rt.imports._stop.clear()
        rt.charts._stop.clear()
        rt.ondemand.start()
        if rt.cfg.start_worker:
            rt.queue.start()
            rt.imports.start()
            rt.charts.start()
        rt.warm_subsonic_playlists()
        try:
            yield
        finally:
            rt.featured.stopped = True
            rt.logins.shutdown()
            rt.charts.stop()
            rt.imports.stop()
            rt.ondemand.stop()
            rt.audit.stop()
            rt.queue.stop()

    app = FastAPI(
        title="Auretone",
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs" if config.enable_api_docs else None,
        redoc_url="/redoc" if config.enable_api_docs else None,
        openapi_url="/openapi.json" if config.enable_api_docs else None,
    )
    app.state.rt = rt

    @app.exception_handler(RequestValidationError)
    async def _validation_exc(req: Request, exc: RequestValidationError):
        # FastAPI's default 422 echoes the submitted body, which here could contain passwords.
        if any(req.url.path.startswith(prefix) for prefix in REDACTED_VALIDATION_PREFIXES):
            return JSONResponse(
                status_code=422,
                content={"ok": False, "error": {"code": "invalid_request", "message": "请求参数格式不正确"}},
            )
        return await request_validation_exception_handler(req, exc)

    @app.exception_handler(AuthError)
    async def _auth_exc(_req: Request, exc: AuthError):
        error: dict[str, Any] = {"code": exc.code, "message": exc.message}
        headers: dict[str, str] = {}
        if exc.retry_after is not None:
            error["retry_after"] = exc.retry_after
            headers["Retry-After"] = str(exc.retry_after)
        return JSONResponse(status_code=exc.status, content={"ok": False, "error": error}, headers=headers)

    @app.exception_handler(AccountPoolError)
    async def _acc_exc(_req: Request, exc: AccountPoolError):
        return JSONResponse(status_code=exc.status, content={"ok": False, "error": {"code": exc.code, "message": exc.message}})

    @app.exception_handler(SubscriptionError)
    async def _sub_exc(_req: Request, exc: SubscriptionError):
        return JSONResponse(status_code=exc.status, content={"ok": False, "error": {"code": exc.code, "message": exc.message}})

    @app.exception_handler(OnDemandError)
    async def _ondemand_exc(_req: Request, exc: OnDemandError):
        return JSONResponse(status_code=exc.status, content={"ok": False, "error": {"code": exc.code, "message": exc.message}})

    @app.exception_handler(AuditError)
    async def _audit_exc(_req: Request, exc: AuditError):
        return JSONResponse(status_code=exc.status, content={"ok": False, "error": {"code": exc.code, "message": exc.message}})

    @app.exception_handler(ImportServiceError)
    async def _import_exc(_req: Request, exc: ImportServiceError):
        return JSONResponse(status_code=exc.status, content={"ok": False, "error": {"code": exc.code, "message": exc.message}})

    @app.exception_handler(AmpHttpError)
    async def _amp_exc(_req: Request, exc: AmpHttpError):
        message = "Apple Music 请求过于频繁，请稍后再试" if exc.status == 429 else f"Apple Music 目录暂时不可用（HTTP {exc.status}）"
        return JSONResponse(status_code=502, content={"ok": False, "error": {"code": "apple_catalog_error", "message": message}})

    def get_optional_user(request: Request) -> dict[str, Any] | None:
        raw = request.cookies.get(SESSION_COOKIE_NAME)
        if raw:
            return rt.auth.authenticate_token(raw)
        auth_hdr = (request.headers.get("authorization") or "").strip()
        if auth_hdr.lower().startswith("bearer "):
            tok = auth_hdr[7:].strip()
            principal = rt.auth.authenticate_api_token(tok)
            if principal:
                # Hard guardrail: read_only API tokens (at_ro_) are strictly restricted to GET/HEAD requests.
                if principal.get("scope") == "read_only" and request.method.upper() not in ("GET", "HEAD"):
                    raise AuthError("forbidden", "只读 API 令牌（at_ro_）禁止执行任何写入或变更操作", 403)
                return principal
        return None

    def require_user(user: dict[str, Any] | None = Depends(get_optional_user)) -> dict[str, Any]:
        if not user:
            raise AuthError("unauthorized", "请先登录 Auretone", 401)
        return user

    def require_admin(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        """Human admin session ONLY (never API tokens): users, tokens, accounts mutation, global settings."""
        if user.get("role") != "admin" or user.get("is_api_token"):
            raise AuthError("forbidden", "仅管理员会话可执行此敏感操作（API 令牌无权访问）", 403)
        return user

    def require_human_admin(
        request: Request,
        user: dict[str, Any] | None = Depends(get_optional_user),
    ) -> dict[str, Any]:
        """Interactive Apple logins: admin session cookie only. Any Bearer credential is refused, even next to a cookie."""
        if (request.headers.get("authorization") or "").strip().lower().startswith("bearer"):
            raise AuthError("forbidden", "API 令牌禁止访问交互式登录接口，请使用管理员账号登录网页操作", 403)
        return require_admin(require_user(user))

    def require_observer(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        """Allow admin sessions OR at_ro_ / at_rw_ API tokens on GET observability routes."""
        if user.get("role") not in ("admin", "read_only", "library_write"):
            raise AuthError("forbidden", "仅管理员或巡检/建库令牌可访问此接口", 403)
        return user

    def require_library_writer(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        """Allow admin sessions OR at_rw_ (library_write) API tokens for downloads, subscriptions, and scans."""
        if user.get("role") not in ("admin", "library_write"):
            raise AuthError("forbidden", "需要管理员会话或受控建库读写令牌（at_rw_）", 403)
        return user

    def _can_ondemand(user: dict[str, Any]) -> bool:
        return rt.ondemand.is_allowed(user)

    def require_ondemand(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        """Admins and members allowed to play songs from outside the library (never API tokens)."""
        if not _can_ondemand(user):
            raise AuthError("ondemand_forbidden", FORBIDDEN_MESSAGE, 403)
        return user

    def require_catalog_search(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        return user if _can_ondemand(user) else require_observer(user)

    def require_catalog_import(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        return user if _can_ondemand(user) else require_library_writer(user)

    # ---- Health & Auth ---------------------------------------------------

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "ok": True,
            "service": "auretone",
            "version": __version__,
            "needs_setup": rt.auth.needs_setup(),
            "hiro_available": rt.hiro.is_available(),
            "hiro_version": rt.hiro.probe_version(),
        }

    @app.get("/api/system/trash")
    def system_trash_info(_admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        from backend.pipeline.trash import trash_dir_stats

        return {"ok": True, **trash_dir_stats(rt.cfg.trash_dir)}

    @app.post("/api/system/trash/empty")
    def system_trash_empty(_admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        from backend.pipeline.trash import empty_auretone_trash

        if rt.queue.has_running_replacement_job():
            raise HTTPException(
                status_code=409,
                detail="当前有音质替换或洗版任务正在运行，为避免误删正在使用的备份，请稍后再清空回收站",
            )
        try:
            res = empty_auretone_trash(rt.cfg.trash_dir)
        except OSError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        return {"ok": True, **res}

    @app.get("/api/auth/status")
    def auth_status(user: dict[str, Any] | None = Depends(get_optional_user)) -> dict[str, Any]:
        return {
            "ok": True,
            "needs_setup": rt.auth.needs_setup(),
            "authenticated": user is not None,
            "user": user,
        }

    @app.post("/api/auth/setup")
    def auth_setup(req: SetupRequest, request: Request, response: Response) -> dict[str, Any]:
        user = rt.auth.setup_first_admin(req.username, req.password, req.display_name)
        token = rt.auth.create_session(user["id"], request.headers.get("user-agent", ""))
        _set_session_cookie(response, token, rt.cfg, request)
        return {"ok": True, "user": user}

    @app.post("/api/auth/login")
    def auth_login(req: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
        ip = client_ip(request)
        uname = (req.username or "").strip()
        wait = rt.rate_limiter.check("web", ip, uname)
        if wait:
            raise AuthError("rate_limited", f"密码尝试次数过多，请 {format_wait_zh(wait)}后再试", 429, retry_after=wait)
        try:
            user, token = rt.auth.login(req.username, req.password, request.headers.get("user-agent", ""))
        except AuthError as exc:
            if exc.code == "invalid_credentials":
                rt.rate_limiter.record_failure("web", ip, uname)
            raise
        rt.rate_limiter.record_success("web", ip, uname)
        _set_session_cookie(response, token, rt.cfg, request)
        return {"ok": True, "user": user}

    @app.post("/api/auth/logout")
    def auth_logout(request: Request, response: Response) -> dict[str, Any]:
        rt.auth.logout(request.cookies.get(SESSION_COOKIE_NAME))
        _clear_session_cookie(response, rt.cfg, request)
        return {"ok": True}

    @app.get("/api/auth/me")
    def auth_me(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        return {"ok": True, "user": user}

    @app.patch("/api/auth/me")
    def auth_update_me(
        req: UpdateSelfRequest,
        request: Request,
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        if user.get("is_api_token"):
            raise AuthError("forbidden", "API 令牌不能修改用户凭据", 403)
        needs_password_check = bool(
            (req.username is not None and req.username.strip().lower() != user["username"].lower())
            or (req.new_password is not None and req.new_password != "")
        )
        ip = client_ip(request)
        if needs_password_check:
            wait = rt.rate_limiter.check("web", ip, user["username"])
            if wait:
                raise AuthError("rate_limited", f"密码尝试次数过多，请 {format_wait_zh(wait)}后再试", 429, retry_after=wait)
        try:
            updated = rt.auth.update_self(
                user["id"],
                current_password=req.current_password,
                new_username=req.username,
                new_display_name=req.display_name,
                new_password=req.new_password,
                current_token=request.cookies.get(SESSION_COOKIE_NAME),
            )
        except AuthError as exc:
            if needs_password_check and exc.code == "invalid_credentials":
                rt.rate_limiter.record_failure("web", ip, user["username"])
            raise
        if needs_password_check:
            rt.rate_limiter.record_success("web", ip, user["username"])
        return {"ok": True, "user": updated}

    # ---- OpenSubsonic client credential (each user's own) ----------------

    def require_human(response: Response, user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        if user.get("is_api_token"):
            raise AuthError("forbidden", "API 令牌不能读取或重置客户端口令", 403)
        response.headers["Cache-Control"] = "no-store"
        return user

    @app.get("/api/me/subsonic")
    def get_my_subsonic(user: dict[str, Any] = Depends(require_human)) -> dict[str, Any]:
        credential = rt.auth.get_or_create_subsonic_credential(user["id"])
        rt.warm_subsonic_playlists()  # a client is about to be connected
        return {"ok": True, "credential": credential}

    @app.patch("/api/me/subsonic")
    def update_my_subsonic(
        req: SubsonicSyncRequest,
        request: Request,
        user: dict[str, Any] = Depends(require_human),
    ) -> dict[str, Any]:
        if not req.sync_web_password:
            return {"ok": True, "credential": rt.auth.set_subsonic_sync(user["id"], sync_web_password=False)}
        ip = client_ip(request)
        wait = rt.rate_limiter.check("web", ip, user["username"])
        if wait:
            raise AuthError("rate_limited", f"密码尝试次数过多，请 {format_wait_zh(wait)}后再试", 429, retry_after=wait)
        try:
            credential = rt.auth.set_subsonic_sync(
                user["id"],
                sync_web_password=True,
                current_password=req.current_password,
            )
        except AuthError as exc:
            if exc.code == "invalid_credentials":
                rt.rate_limiter.record_failure("web", ip, user["username"])
            raise
        rt.rate_limiter.record_success("web", ip, user["username"])
        rt.warm_subsonic_playlists()
        return {"ok": True, "credential": credential}

    @app.post("/api/me/subsonic/reset")
    def reset_my_subsonic(user: dict[str, Any] = Depends(require_human)) -> dict[str, Any]:
        return {"ok": True, "credential": rt.auth.reset_subsonic_credential(user["id"])}

    # ---- Multi-user Admin Management -------------------------------------

    @app.get("/api/users")
    def list_users(_admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        return {"ok": True, "users": rt.auth.list_users()}

    @app.post("/api/users")
    def create_user(req: CreateUserRequest, _admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        created = rt.auth.create_user(
            req.username,
            req.password,
            display_name=req.display_name,
            role=req.role,
            can_ondemand_download=req.can_ondemand_download,
            can_web_login=req.can_web_login,
        )
        if created["role"] == "member":
            rt.warm_subsonic_playlists()
        return {"ok": True, "user": created}

    @app.patch("/api/users/{user_id}")
    def update_user(
        user_id: str,
        req: UpdateUserRequest,
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        updated = rt.auth.update_user_admin(
            user_id,
            display_name=req.display_name,
            role=req.role,
            is_active=req.is_active,
            reset_password=req.reset_password,
            can_ondemand_download=req.can_ondemand_download,
            can_web_login=req.can_web_login,
        )
        if req.reset_password and updated["role"] == "member":
            rt.warm_subsonic_playlists()
        return {"ok": True, "user": updated}

    @app.delete("/api/users/{user_id}")
    def delete_user(user_id: str, admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        rt.auth.delete_user(user_id, actor_user_id=admin["id"])
        return {"ok": True, "deleted": user_id}

    # ---- Read-Only API Tokens (Admin-only management) --------------------

    @app.get("/api/api-tokens")
    def list_api_tokens(_admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        return {"ok": True, "tokens": rt.auth.list_api_tokens()}

    @app.post("/api/api-tokens")
    def create_api_token(req: CreateApiTokenRequest, admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        meta, raw_token = rt.auth.create_api_token(req.label, created_by_user_id=admin["id"], scope=req.scope)
        return {"ok": True, "token": meta, "raw_token": raw_token}

    @app.delete("/api/api-tokens/{token_id}")
    def revoke_api_token(token_id: str, _admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        revoked = rt.auth.revoke_api_token(token_id)
        return {"ok": True, "token": revoked}

    # ---- Library & Streaming ---------------------------------------------

    @app.get("/api/library/stats")
    def library_stats(_user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        with rt.db.read() as conn:
            total = conn.execute("SELECT COUNT(*) FROM tracks").fetchone()[0]
            total_bytes = conn.execute("SELECT COALESCE(SUM(file_size), 0) FROM tracks").fetchone()[0]
            artists = conn.execute("SELECT COUNT(DISTINCT album_artist_norm) FROM tracks").fetchone()[0]
            albums = conn.execute("SELECT COUNT(DISTINCT album_artist_norm || '|' || album) FROM tracks").fetchone()[0]
            tiers = dict(conn.execute("SELECT quality_tier, COUNT(*) FROM tracks GROUP BY quality_tier").fetchall())
            storefronts = dict(
                conn.execute("SELECT source_storefront, COUNT(*) FROM tracks WHERE source_storefront != '' GROUP BY source_storefront").fetchall()
            )
        return {
            "ok": True,
            "stats": {
                "tracks": int(total),
                "artists": int(artists),
                "albums": int(albums),
                "total_bytes": int(total_bytes),
                "quality_tiers": tiers,
                "storefronts": storefronts,
            },
        }

    @app.post("/api/library/scan")
    def library_scan(_writer: dict[str, Any] = Depends(require_library_writer)) -> dict[str, Any]:
        summary = rt.scanner.scan()
        return {"ok": True, "scan": summary}

    @app.get("/api/library/tracks")
    def library_tracks(
        q: str = Query(default=""),
        album_artist: str = Query(default=""),
        album: str = Query(default=""),
        quality_tier: str = Query(default=""),
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=50, ge=1, le=200),
        _user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        where = ["1=1"]
        args: list[Any] = []
        q_sql, q_args, parsed_q = build_track_sql_filter(q)
        if not parsed_q.is_empty:
            where.append(q_sql)
            args.extend(q_args)
        if album_artist.strip():
            where.append("album_artist = ?")
            args.append(album_artist.strip())
        if album.strip():
            where.append("album = ?")
            args.append(album.strip())
        if quality_tier.strip():
            where.append("quality_tier = ?")
            args.append(quality_tier.strip().upper())
        clause = " AND ".join(where)
        order_sql = "ORDER BY album_artist ASC, release_date DESC, album ASC, disc_no ASC, track_no ASC, title ASC"
        if parsed_q.is_empty:
            with rt.db.read() as conn:
                total = conn.execute(f"SELECT COUNT(*) FROM tracks WHERE {clause}", args).fetchone()[0]
                rows = conn.execute(
                    f"SELECT * FROM tracks WHERE {clause} {order_sql} LIMIT ? OFFSET ?",
                    [*args, limit, offset],
                ).fetchall()
            return {"ok": True, "total": int(total), "offset": offset, "limit": limit, "items": [_format_track_row(r) for r in rows]}

        with rt.db.read() as conn:
            candidates = conn.execute(f"SELECT * FROM tracks WHERE {clause} {order_sql}", args).fetchall()
        scored: list[tuple[ScoreTuple, Any]] = []
        for r in candidates:
            rank = score_entity_search(
                r["title"],
                track_secondary_fields(r["artist"], r["album"], r["album_artist"]),
                parsed_q,
            )
            if rank is not None:
                scored.append((rank, r))
        scored.sort(key=lambda pair: pair[0])
        page_rows = [r for _, r in scored[offset : offset + limit]]
        return {"ok": True, "total": len(scored), "offset": offset, "limit": limit, "items": [_format_track_row(r) for r in page_rows]}

    @app.get("/api/library/artists")
    def library_artists(
        q: str = Query(default=""),
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=60, ge=1, le=200),
        _user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        parsed_q = parse_search_query(q)
        base_sql = """
            SELECT album_artist AS name, initial,
                   COUNT(*) AS track_count,
                   COUNT(DISTINCT album) AS album_count,
                   SUM(CASE WHEN quality_tier = 'HIRES' THEN 1 ELSE 0 END) AS hires_count,
                   MAX(cover_hash) AS cover_hash
            FROM tracks
            GROUP BY album_artist
            ORDER BY track_count DESC, album_artist ASC
        """
        with rt.db.read() as conn:
            if parsed_q.is_empty:
                rows = conn.execute(f"{base_sql} LIMIT ? OFFSET ?", [limit, offset]).fetchall()
            else:
                all_rows = conn.execute(base_sql).fetchall()
                scored = [
                    (rank, r)
                    for r in all_rows
                    if (rank := score_entity_search(r["name"], (), parsed_q)) is not None
                ]
                scored.sort(key=lambda pair: pair[0])
                rows = [r for _, r in scored[offset : offset + limit]]
        return {
            "ok": True,
            "items": [
                {
                    "name": r["name"],
                    "initial": r["initial"],
                    "track_count": int(r["track_count"]),
                    "album_count": int(r["album_count"]),
                    "hires_count": int(r["hires_count"]),
                    "cover_url": f"/api/covers/{r['cover_hash']}" if r["cover_hash"] else "",
                }
                for r in rows
            ],
        }

    @app.get("/api/library/albums")
    def library_albums(
        album_artist: str = Query(default=""),
        q: str = Query(default=""),
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=60, ge=1, le=200),
        _user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        where = ["1=1"]
        args: list[Any] = []
        if album_artist.strip():
            where.append("album_artist = ?")
            args.append(album_artist.strip())
        clause = " AND ".join(where)
        parsed_q = parse_search_query(q)
        base_sql = f"""
            SELECT album, album_artist, MAX(release_date) AS release_date,
                   COUNT(*) AS track_count,
                   SUM(CASE WHEN quality_tier = 'HIRES' THEN 1 ELSE 0 END) AS hires_count,
                   MAX(cover_hash) AS cover_hash
            FROM tracks
            WHERE {clause}
            GROUP BY album_artist, album
            ORDER BY release_date DESC, album ASC
        """
        with rt.db.read() as conn:
            if parsed_q.is_empty:
                rows = conn.execute(f"{base_sql} LIMIT ? OFFSET ?", [*args, limit, offset]).fetchall()
            else:
                all_rows = conn.execute(base_sql, args).fetchall()
                scored = [
                    (rank, r)
                    for r in all_rows
                    if (rank := score_entity_search(r["album"], (r["album_artist"],), parsed_q)) is not None
                ]
                scored.sort(key=lambda pair: pair[0])
                rows = [r for _, r in scored[offset : offset + limit]]
        return {
            "ok": True,
            "items": [
                {
                    "album": r["album"],
                    "album_artist": r["album_artist"],
                    "release_date": r["release_date"],
                    "track_count": int(r["track_count"]),
                    "hires_count": int(r["hires_count"]),
                    "cover_url": f"/api/covers/{r['cover_hash']}" if r["cover_hash"] else "",
                }
                for r in rows
            ],
        }

    @app.get("/api/library/tracks/{track_id}")
    def library_track_detail(track_id: str, _user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        with rt.db.read() as conn:
            row = conn.execute("SELECT * FROM tracks WHERE id = ?", (track_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="曲目不存在")
        return {"ok": True, "track": _format_track_row(row)}

    @app.patch("/api/library/tracks/{track_id}")
    def library_track_edit(
        track_id: str,
        req: EditTrackRequest,
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        res = rt.audit.edit_track(
            track_id,
            title=req.title,
            artist=req.artist,
            album=req.album,
            album_artist=req.album_artist,
            genre=req.genre,
            release_date=req.release_date,
            track_no=req.track_no,
            disc_no=req.disc_no,
            normalize_path=req.normalize_path,
        )
        return {"ok": True, **res}

    # ---- Library Audit Center (Health / Upgrade / Duplicates) ------------

    @app.get("/api/audit/report")
    def audit_report(
        limit: int = Query(default=200, ge=1, le=500),
        meta_filter: str = Query(default="", pattern="^(cover|lyrics|tags)?$"),
        meta_offset: int = Query(default=0, ge=0),
        meta_limit: int | None = Query(default=None, ge=1, le=500),
        _obs: dict[str, Any] = Depends(require_observer),
    ) -> dict[str, Any]:
        return {
            "ok": True,
            **rt.audit.health_report(limit=limit, meta_filter=meta_filter, meta_offset=meta_offset, meta_limit=meta_limit),
            "region_upgrade": rt.region_upgrade.status_summary(),
        }

    @app.get("/api/audit/region-upgrade")
    def audit_region_upgrade_status(_obs: dict[str, Any] = Depends(require_observer)) -> dict[str, Any]:
        return {"ok": True, "region_upgrade": rt.region_upgrade.status_summary()}

    @app.post("/api/audit/upgrade-match")
    def audit_upgrade_match(
        req: AuditMatchRequest,
        _writer: dict[str, Any] = Depends(require_library_writer),
    ) -> dict[str, Any]:
        matches = rt.audit.match_apple_upgrades(req.track_ids, storefront=req.storefront)
        return {"ok": True, "items": matches}

    @app.post("/api/audit/upgrade-enqueue")
    def audit_upgrade_enqueue(
        req: AuditUpgradeRequest,
        writer: dict[str, Any] = Depends(require_library_writer),
    ) -> dict[str, Any]:
        res = rt.audit.enqueue_upgrades(req.items, user_id=writer["id"])
        return {"ok": True, **res}

    @app.post("/api/audit/trash")
    def audit_trash_tracks(
        req: AuditTrashRequest,
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        res = rt.audit.trash_tracks(req.track_ids)
        return {"ok": True, **res}

    @app.post("/api/audit/normalize-paths")
    def audit_batch_normalize_paths(
        req: AuditTrashRequest,
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        res = rt.audit.batch_normalize_paths(req.track_ids)
        return {"ok": True, **res}

    @app.post("/api/audit/enrich-metadata")
    def audit_enrich_metadata(
        req: AuditMatchRequest,
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        res = rt.audit.enrich_tracks_metadata(req.track_ids, storefront=req.storefront)
        return {"ok": True, **res}

    @app.post("/api/audit/simplify-lyrics")
    def audit_simplify_lyrics(
        req: SimplifyLyricsRequest,
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        res = rt.audit.simplify_library_lyrics(
            req.track_ids or None,
            after_id=req.after_id,
            max_writes=req.max_writes,
        )
        return {"ok": True, **res}

    @app.post("/api/audit/simplify-lyrics/start")
    def audit_simplify_lyrics_start(_admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        return {"ok": True, "simplify": rt.audit.start_simplify_library()}

    @app.get("/api/audit/simplify-lyrics/status")
    def audit_simplify_lyrics_status(_obs: dict[str, Any] = Depends(require_observer)) -> dict[str, Any]:
        return {"ok": True, "simplify": rt.audit.simplify_status()}

    @app.get("/api/library/tracks/{track_id}/lyrics")
    def library_track_lyrics(track_id: str, _user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        with rt.db.read() as conn:
            row = conn.execute("SELECT file_path, lrc_path FROM tracks WHERE id = ?", (track_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="曲目不存在")
        source, text = read_track_lyrics(rt.cfg.music_dir, row)
        return {"ok": True, "source": source, "lyrics": text}

    @app.get("/api/library/tracks/{track_id}/delete-info")
    def library_track_delete_info(
        track_id: str,
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        return {"ok": True, **rt.audit.delete_track_info(track_id)}

    @app.delete("/api/library/tracks/{track_id}")
    def delete_library_track(
        track_id: str,
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        with rt.db.read() as conn:
            exists = conn.execute("SELECT 1 FROM tracks WHERE id = ?", (track_id,)).fetchone()
        if not exists:
            raise HTTPException(status_code=404, detail="曲目不存在")
        res = rt.audit.trash_tracks([track_id])
        return {"ok": True, "track_id": track_id, **res}

    @app.get("/api/covers/{cover_hash}")
    def get_cover(cover_hash: str, _user: dict[str, Any] = Depends(require_user)):
        if not re.match(r"^[0-9a-f]{12,40}$", cover_hash):
            raise HTTPException(status_code=404, detail="无效封面")
        path = rt.cfg.covers_dir / f"{cover_hash}.jpg"
        if not path.is_file():
            raise HTTPException(status_code=404, detail="封面不存在")
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})

    def _serve_track(row: Any, request: Request) -> Response:
        audio_path = resolve_music_file(rt.cfg.music_dir, row["file_path"])
        if not audio_path:
            raise HTTPException(status_code=404, detail="音频文件不存在")
        if request.method != "HEAD" and row["id"]:
            rt.queue.note_track_played(str(row["id"]))
        return file_response(audio_path, request)

    @app.get("/api/stream/{track_id}")
    @app.get("/api/tracks/{track_id}/stream", include_in_schema=False)
    def stream_track(
        track_id: str,
        request: Request,
        context: str = Query(default="", pattern=PLAY_CONTEXT_PATTERN),
        user: dict[str, Any] = Depends(require_user),
    ):
        with rt.db.read() as conn:
            row = conn.execute("SELECT id, file_path FROM tracks WHERE id = ?", (track_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="曲目不存在")
        response = _serve_track(row, request)
        if not is_continuation(request):
            rt.ondemand.on_play(user, track_id, context=context, client="web")
        return response

    @app.post("/api/me/play-context")
    def remember_play_context(req: PlayContextRequest, user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        """Tell which list the user is viewing or about to play from, so track 1 or next songs can be prepared."""
        songs = [s.model_dump() for s in req.songs]
        storefront = normalize_storefront(req.storefront)
        rt.ondemand.contexts.remember(
            user["id"],
            req.kind,
            f"web:{req.key}",
            songs,
            album_id=req.album_id,
            storefront=storefront,
        )
        if req.kind == "album" and req.prepare_first:
            album_key = f"{storefront.upper()}:{req.album_id}" if (storefront and req.album_id) else f"web:{req.key}"
            rt.ondemand.on_open_album(user, album_key, songs, storefront=storefront)
        return {"ok": True, "songs": len(req.songs)}

    # ---- On-Demand Lossless Playback (fetches missing songs into the library) ----

    @app.get("/api/apple/stream/{adam_id}")
    async def apple_ondemand_stream(
        adam_id: str,
        request: Request,
        storefront: str = Query(default="", max_length=16),
        context: str = Query(default="", pattern=PLAY_CONTEXT_PATTERN),
        transcode: str = Query(default="", pattern="^(flac)?$", description="for browsers that cannot decode ALAC"),
        user: dict[str, Any] = Depends(require_user),
    ):
        viewer = "|".join((user["id"], "web", transcode, request.headers.get("user-agent", "")))
        playback = await rt.ondemand.open_async(
            adam_id, storefront=storefront, user=user, viewer=viewer, partial="range" in request.headers and not transcode
        )
        if not is_continuation(request):
            rt.ondemand.on_play(user, f"am-song-{adam_id}", context=context, client="web")
        fast = playback.stream
        if not fast:
            return _serve_track(playback.track, request)
        if transcode and fast.info["codec"] == "alac":
            piped = await run_in_threadpool(transcode_response, fast.path, ffmpeg_bin=rt.cfg.ffmpeg_bin)
            if piped:
                piped.headers["Cache-Control"] = "no-store"
                return piped
        return file_response(fast.path, request, etag=fast.etag)

    @app.post("/api/apple/ondemand/{adam_id}")
    async def apple_ondemand_fetch(
        adam_id: str,
        storefront: str = Query(default="", max_length=16),
        context: str = Query(default="", pattern=PLAY_CONTEXT_PATTERN),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        """Get a song ready to play. With ``archiving``, `track` is provisional; GET this URL for the library track."""
        playback = await rt.ondemand.open_async(adam_id, storefront=storefront, user=user)
        rt.ondemand.on_play(user, f"am-song-{adam_id}", context=context, client="web")
        if not playback.stream:
            track = _format_track_row(playback.track)
            stream_url = f"/api/stream/{track['id']}"
        else:
            track, stream_url = _format_stream(playback.stream, adam_id), f"/api/apple/stream/{adam_id}"
        archiving = bool(playback.stream and playback.stream.archiving)
        return {"ok": True, "track": track, "fetched": playback.fetched, "stream_url": stream_url, "archiving": archiving}

    @app.get("/api/apple/ondemand/{adam_id}")
    def apple_ondemand_status(adam_id: str, user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        """Whether a song played on demand has reached the library. Never downloads anything."""
        stream = rt.ondemand.streams.find([("id", adam_id)], include_failed=True)
        if stream and stream.archiving:
            return {"ok": True, "state": "archiving", "track": None}
        track = rt.ondemand.find_local({"apple_song_id": adam_id})
        if not track and rt.ondemand.is_allowed(user) and adam_id.isdigit():
            track = rt.ondemand.find_local(rt.ondemand.lookup_song(adam_id))  # filed under another Apple ID
        state = "ready" if track else ("failed" if stream else "missing")
        return {"ok": True, "state": state, "track": _format_track_row(track) if track else None}

    # ---- Multi-Region Apple Accounts & Settings (Admin) ------------------

    @app.get("/api/accounts")
    def list_accounts(_obs: dict[str, Any] = Depends(require_observer)) -> dict[str, Any]:
        rt.pool.discover_existing_state_dirs()
        return {"ok": True, "accounts": rt.pool.list_accounts()}

    @app.post("/api/accounts/discover")
    def discover_accounts(_admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        discovered = rt.pool.discover_existing_state_dirs()
        return {"ok": True, "discovered": discovered, "accounts": rt.pool.list_accounts()}

    @app.post("/api/accounts")
    def add_account(req: AddAccountRequest, _admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        acc = rt.pool.add_account(
            req.label,
            storefront=req.storefront,
            priority=req.priority,
            daily_limit=req.daily_limit,
            region_tags=req.region_tags,
            state_dir=req.state_dir,
        )
        return {"ok": True, "account": acc}

    @app.post("/api/accounts/reorder")
    def reorder_accounts(req: ReorderAccountsRequest, _admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        return {"ok": True, "accounts": rt.pool.reorder_accounts(req.account_ids)}

    @app.post("/api/accounts/login-sessions")
    def start_login_session(
        req: StartLoginRequest, _admin: dict[str, Any] = Depends(require_human_admin)
    ) -> dict[str, Any]:
        sess = rt.logins.start(
            email=req.email,
            password=req.password,
            label=req.label,
            account_id=req.account_id,
            two_factor_code=req.two_factor_code,
            no_library_init=req.no_library_init,
        )
        return {"ok": True, "session": sess}

    @app.get("/api/accounts/login-sessions/{session_id}")
    def get_login_session(session_id: str, _admin: dict[str, Any] = Depends(require_human_admin)) -> dict[str, Any]:
        return {"ok": True, "session": rt.logins.get(session_id)}

    @app.post("/api/accounts/login-sessions/{session_id}/2fa")
    def submit_login_2fa(
        session_id: str,
        req: SubmitTwoFactorRequest,
        _admin: dict[str, Any] = Depends(require_human_admin),
    ) -> dict[str, Any]:
        return {"ok": True, "session": rt.logins.submit_2fa(session_id, req.code)}

    @app.delete("/api/accounts/login-sessions/{session_id}")
    def cancel_login_session(session_id: str, _admin: dict[str, Any] = Depends(require_human_admin)) -> dict[str, Any]:
        return {"ok": True, "session": rt.logins.cancel(session_id)}

    @app.post("/api/accounts/{account_id}/check-session")
    def check_account_session(account_id: str, _admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        return rt.logins.check_session(account_id)

    @app.patch("/api/accounts/{account_id}")
    def update_account(
        account_id: str,
        req: UpdateAccountRequest,
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        acc = rt.pool.update_account(
            account_id,
            label=req.label,
            storefront=req.storefront,
            enabled=req.enabled,
            priority=req.priority,
            daily_limit=req.daily_limit,
            region_tags=req.region_tags,
            clear_cooldown=req.clear_cooldown,
        )
        return {"ok": True, "account": acc}

    @app.delete("/api/accounts/{account_id}")
    def delete_account(account_id: str, _admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        rt.logins.cancel_for_account(account_id)
        rt.pool.delete_account(account_id)
        return {"ok": True, "deleted": account_id}

    @app.get("/api/settings")
    def get_settings(_user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        return {"ok": True, "settings": rt.queue.current_settings()}

    @app.patch("/api/settings")
    def patch_settings(req: UpdateSettingsRequest, _admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        # Checked before anything is stored, so that a rejected request changes nothing.
        for name, label, lo, hi in (
            ("ondemand_prefetch_count", "智能预取首数", 0, 2),
            ("auto_complete_album_max_tracks", "单专辑自动补齐上限", 1, 50),
            ("auto_quota_reserve", "自动任务日配额保底", 0, 400),
        ):
            value = getattr(req, name)
            if value is not None and not lo <= value <= hi:
                raise HTTPException(status_code=400, detail=f"{label}必须是 {lo}–{hi} 的整数")
        if req.auto_complete_album_mode is not None and req.auto_complete_album_mode not in ALBUM_AUTOCOMPLETE_MODES:
            raise HTTPException(status_code=400, detail=f"专辑自动补齐模式仅支持 {' / '.join(ALBUM_AUTOCOMPLETE_MODES)}")
        warnings: list[str] = []
        normalized_public_url: str | None = None
        if req.public_base_url is not None:
            normalized_public_url, warn_plain_http = normalize_public_base_url(req.public_base_url)
            if warn_plain_http:
                warnings.append("当前对外访问地址使用 HTTP 明文协议，外网访问时密码会明文传输，建议改用 HTTPS。")
        if req.output_format is not None:
            fmt = req.output_format.strip().lower()
            if fmt not in ("flac", "alac"):
                raise HTTPException(status_code=400, detail="output_format 仅支持 flac 或 alac")
            rt.db.set_setting("output_format", fmt)
        if req.metadata_lang is not None and req.metadata_lang.strip():
            rt.db.set_setting("metadata_lang", req.metadata_lang.strip()[:32])
        if req.simplify_lyrics is not None:
            rt.db.set_setting("simplify_lyrics", bool(req.simplify_lyrics))
        if req.write_lrc is not None:
            rt.db.set_setting("write_lrc", bool(req.write_lrc))
        if req.concurrency is not None:
            rt.db.set_setting("concurrency", max(1, min(4, int(req.concurrency))))
        if req.throttle_min_secs is not None:
            rt.db.set_setting("throttle_min_secs", max(0.0, min(60.0, float(req.throttle_min_secs))))
        if req.throttle_max_secs is not None:
            rt.db.set_setting("throttle_max_secs", max(0.0, min(120.0, float(req.throttle_max_secs))))
        if req.auto_sync_subscriptions is not None:
            rt.db.set_setting("auto_sync_subscriptions", req.auto_sync_subscriptions)
        if req.auto_sync_interval_hours is not None:
            rt.db.set_setting("auto_sync_interval_hours", max(6, min(168, req.auto_sync_interval_hours)))
        if req.auto_enqueue_synced is not None:
            rt.db.set_setting("auto_enqueue_synced", req.auto_enqueue_synced)
        cur = rt.queue.current_settings()
        if float(cur.get("throttle_max_secs") or 0.0) < float(cur.get("throttle_min_secs") or 0.0):
            rt.db.set_setting("throttle_max_secs", float(cur["throttle_min_secs"]))
        if req.theme is not None and req.theme in ("auto", "light", "dark"):
            rt.db.set_setting("theme", req.theme)
        if req.subsonic_storefront is not None:
            sf = req.subsonic_storefront.strip().upper()
            if sf and sf not in SUBSONIC_STOREFRONTS:
                raise HTTPException(status_code=400, detail=f"客户端榜单区服仅支持 {' / '.join(SUBSONIC_STOREFRONTS)} 或留空")
            rt.db.set_setting("subsonic_storefront", sf)
        if req.subsonic_chart_storefronts is not None:
            chart_sfs = list(dict.fromkeys(c.strip().upper() for c in req.subsonic_chart_storefronts))
            unknown = [c for c in chart_sfs if c not in SUBSONIC_STOREFRONTS]
            if unknown:
                raise HTTPException(status_code=400, detail=f"多区榜单仅支持 {' / '.join(SUBSONIC_STOREFRONTS)}")
            rt.db.set_setting("subsonic_chart_storefronts", chart_sfs)
        if normalized_public_url is not None:
            rt.db.set_setting("public_base_url", normalized_public_url)
        for name in (
            "ondemand_prefetch_count",
            "ondemand_prefetch_album_first",
            "auto_complete_album_mode",
            "auto_complete_album_max_tracks",
            "auto_quota_reserve",
            "auto_region_upgrade",
            "auto_region_upgrade_unknown_source",
            "delete_replaced_files",
        ):
            if getattr(req, name) is not None:
                rt.db.set_setting(name, getattr(req, name))
        if req.subsonic_storefront is not None or req.subsonic_chart_storefronts is not None or req.metadata_lang is not None:
            rt.warm_subsonic_playlists()
        result: dict[str, Any] = {"ok": True, "settings": rt.queue.current_settings()}
        if warnings:
            result["warnings"] = warnings
        return result

    # ---- Apple Catalog Search & Persistent Download Jobs -----------------

    @app.get("/api/apple/search")
    def apple_search(
        q: str = Query(..., min_length=1),
        type: str = Query(default="songs"),
        kind: str = Query(default="", description="songs | artists | playlists; takes precedence over `type`"),
        storefront: str = Query(default=""),
        limit: int = Query(default=15, ge=1, le=25),
        _user: dict[str, Any] = Depends(require_catalog_search),
    ) -> dict[str, Any]:
        sf = (storefront or rt.pool.default_storefront()).upper()
        lang = str(rt.queue.current_settings().get("metadata_lang") or rt.cfg.default_metadata_lang)
        wanted = kind or type
        if wanted == "artists":
            if storefront.strip():
                items = rt.amp.search_artists(q.strip(), sf, lang, limit)
            else:
                sfs = rt.pool.subscription_storefronts()
                sf = sfs[0]
                items = []
                primary_err: Exception | None = None
                for region_sf in sfs:
                    try:
                        found = rt.amp.search_artists(q.strip(), region_sf, lang, limit)
                    except Exception as exc:
                        if region_sf == sfs[0]:
                            primary_err = exc
                        continue
                    if found:
                        items = found
                        sf = region_sf
                        break
                if not items and primary_err is not None:  # a failing supplement region must not hide an empty result
                    raise primary_err
        elif wanted == "playlists":
            items = rt.amp.search_playlists(q.strip(), sf, lang, limit)
        else:
            items = rt.queue.annotate_in_library(rt.amp.search_songs(q.strip(), sf, lang, limit))
        return {"ok": True, "storefront": sf, "lang": lang, "items": items}

    @app.get("/api/apple/discover")
    def apple_discover(
        category: str = Query(default="featured"),
        storefront: str = Query(default=""),
        lang: str = Query(default="", max_length=16),
        _user: dict[str, Any] = Depends(require_ondemand),
    ) -> dict[str, Any]:
        """Browse official charts and curated playlists. Upstream failures degrade to a `warning`."""
        if category not in DISCOVER_CATEGORIES:
            raise HTTPException(status_code=400, detail=f"未知的发现分类：{category}")
        sf = normalize_storefront(storefront) if storefront else (rt.pool.default_storefront() or "US")
        if sf not in STOREFRONT_COUNTRY_CODES.values():
            raise HTTPException(status_code=400, detail=f"不支持的区服：{storefront or sf}")
        # Chart songs can be enqueued directly and their titles become file tags, so follow the metadata language
        # setting. Apple falls back to the storefront's own language (zh-Hant in TW/HK, ja in JP) if unsupported.
        effective_lang = lang or str(rt.queue.current_settings().get("metadata_lang") or rt.cfg.default_metadata_lang)
        page = rt.amp.discover_catalog(category, sf, effective_lang)
        page["songs"] = rt.queue.annotate_in_library(page["songs"])
        return {
            "ok": True,
            "categories": [{"id": cid, "label": meta["label"]} for cid, meta in DISCOVER_CATEGORIES.items()],
            **page,
        }

    @app.get("/api/jobs")
    def list_jobs(
        status: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
        _obs: dict[str, Any] = Depends(require_observer),
    ) -> dict[str, Any]:
        return {"ok": True, "items": rt.queue.list_jobs(status=status, limit=limit)}

    @app.post("/api/jobs/download")
    def enqueue_downloads(
        req: EnqueueDownloadRequest,
        writer: dict[str, Any] = Depends(require_library_writer),
    ) -> dict[str, Any]:
        res = rt.queue.enqueue_batch(req.items, user_id=writer["id"], priority=req.priority)
        return {"ok": True, **res}

    @app.post("/api/jobs/{job_id}/retry")
    def retry_job(job_id: str, _writer: dict[str, Any] = Depends(require_library_writer)) -> dict[str, Any]:
        if not rt.queue.retry_job(job_id):
            raise HTTPException(status_code=404, detail="任务不存在或不可重试")
        return {"ok": True, "job_id": job_id}

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel_job(job_id: str, _writer: dict[str, Any] = Depends(require_library_writer)) -> dict[str, Any]:
        if not rt.queue.cancel_job(job_id):
            raise HTTPException(status_code=404, detail="任务不存在或无法取消")
        return {"ok": True, "job_id": job_id}

    @app.get("/api/jobs/summary")
    def jobs_summary(_obs: dict[str, Any] = Depends(require_observer)) -> dict[str, Any]:
        with rt.db.read() as conn:
            counts = dict(conn.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status").fetchall())
        return {
            "ok": True,
            "summary": {
                "queued": int(counts.get("queued", 0)),
                "running": int(counts.get("running", 0)),
                "succeeded": int(counts.get("succeeded", 0)),
                "failed": int(counts.get("failed", 0)),
                "cancelled": int(counts.get("cancelled", 0)),
            },
        }

    @app.delete("/api/jobs/finished")
    def clear_finished_jobs(_writer: dict[str, Any] = Depends(require_library_writer)) -> dict[str, Any]:
        with rt.db.write() as conn:
            removed = conn.execute("DELETE FROM jobs WHERE status IN ('succeeded', 'cancelled')").rowcount
        return {"ok": True, "removed": int(removed)}

    # ---- Apple Music URL Parser & Artist Subscriptions -------------------

    @app.post("/api/apple/parse-url")
    def parse_apple_url(req: ParseUrlRequest, _user: dict[str, Any] = Depends(require_catalog_import)) -> dict[str, Any]:
        parsed = rt.subs.parse_url(req.url)
        items = [s for s in (parsed.get("items") or []) if isinstance(s, dict) and s.get("apple_song_id") and s.get("lang")]
        if items:
            rt.ondemand.remember_songs(items)
        return {"ok": True, **parsed}

    @app.get("/api/subscriptions")
    def list_subscriptions(_obs: dict[str, Any] = Depends(require_observer)) -> dict[str, Any]:
        return {
            "ok": True,
            "items": rt.subs.list_subscriptions(),
            "auto_storefronts": rt.pool.subscription_storefronts(),
        }

    @app.post("/api/subscriptions")
    def add_subscription(req: AddSubscriptionRequest, _writer: dict[str, Any] = Depends(require_library_writer)) -> dict[str, Any]:
        res = rt.subs.add_subscription(
            req.artist_id,
            name=req.name,
            preferred_storefront=req.preferred_storefront,
            include_singles=req.include_singles,
            skip_soundtracks=req.skip_soundtracks,
            artist_match_only=req.artist_match_only,
            filter_rules=req.filter_rules,
            sync_now=req.sync_now,
        )
        return {"ok": True, "subscription": res}

    @app.patch("/api/subscriptions/{artist_id}")
    def update_subscription(
        artist_id: str,
        req: UpdateSubscriptionRequest,
        _writer: dict[str, Any] = Depends(require_library_writer),
    ) -> dict[str, Any]:
        updated = rt.subs.update_subscription(
            artist_id,
            preferred_storefront=req.preferred_storefront,
            include_singles=req.include_singles,
            skip_soundtracks=req.skip_soundtracks,
            artist_match_only=req.artist_match_only,
            filter_rules=req.filter_rules,
            enabled=req.enabled,
        )
        return {"ok": True, "subscription": updated}

    @app.post("/api/subscriptions/{artist_id}/overrides")
    def set_subscription_overrides(
        artist_id: str,
        req: SubscriptionOverridesRequest,
        _writer: dict[str, Any] = Depends(require_library_writer),
    ) -> dict[str, Any]:
        res = rt.subs.set_item_overrides(artist_id, [it.model_dump() for it in req.items])
        return {"ok": True, **res}

    @app.delete("/api/subscriptions/{artist_id}")
    def delete_subscription(artist_id: str, _writer: dict[str, Any] = Depends(require_library_writer)) -> dict[str, Any]:
        rt.subs.remove_subscription(artist_id)
        return {"ok": True, "removed": artist_id}

    @app.post("/api/subscriptions/{artist_id}/sync")
    def sync_subscription(
        artist_id: str,
        force: bool = Query(default=False),
        _writer: dict[str, Any] = Depends(require_library_writer),
    ) -> dict[str, Any]:
        return {"ok": True, "subscription": rt.subs.sync_subscription(artist_id, force=force)}

    @app.get("/api/subscriptions/{artist_id}/items")
    def list_subscription_items(
        artist_id: str,
        state: str | None = Query(default=None),
        limit: int = Query(default=1000, ge=1, le=5000),
        offset: int = Query(default=0, ge=0),
        _obs: dict[str, Any] = Depends(require_observer),
    ) -> dict[str, Any]:
        page = rt.subs.list_items(artist_id, state=state, limit=limit, offset=offset)
        return {"ok": True, **page}

    @app.post("/api/subscriptions/{artist_id}/enqueue")
    def enqueue_subscription(artist_id: str, writer: dict[str, Any] = Depends(require_library_writer)) -> dict[str, Any]:
        return {"ok": True, **rt.subs.enqueue_pending(artist_id=artist_id, user_id=writer["id"])}

    @app.post("/api/subscriptions/enqueue-all")
    def enqueue_all_subscriptions(writer: dict[str, Any] = Depends(require_library_writer)) -> dict[str, Any]:
        return {"ok": True, **rt.subs.enqueue_pending(artist_id=None, user_id=writer["id"])}

    # ---- External Playlist Imports & Netease/QQ Charts -------------------

    @app.post("/api/playlist-imports")
    def create_playlist_import(
        req: CreatePlaylistImportRequest,
        writer: dict[str, Any] = Depends(require_library_writer),
    ) -> dict[str, Any]:
        res = rt.imports.create_import(
            url=req.url,
            text=req.text,
            name=req.name,
            user_id=writer["id"],
        )
        return {"ok": True, **res}

    @app.get("/api/playlist-imports")
    def list_playlist_imports(_obs: dict[str, Any] = Depends(require_observer)) -> dict[str, Any]:
        return {"ok": True, "items": rt.imports.list_imports()}

    @app.get("/api/playlist-imports/{import_id}")
    def get_playlist_import(
        import_id: str,
        state: str | None = Query(default=None),
        _obs: dict[str, Any] = Depends(require_observer),
    ) -> dict[str, Any]:
        res = rt.imports.get_import(import_id, state=state)
        return {"ok": True, **res}

    @app.patch("/api/playlist-imports/{import_id}/items/{position}")
    def patch_playlist_import_item(
        import_id: str,
        position: int,
        req: PatchImportItemRequest,
        _writer: dict[str, Any] = Depends(require_library_writer),
    ) -> dict[str, Any]:
        res = rt.imports.patch_item(import_id, position, song=req.song, skip=req.skip)
        return {"ok": True, **res}

    @app.post("/api/playlist-imports/{import_id}/confirm")
    def confirm_playlist_import(
        import_id: str,
        req: ConfirmPlaylistImportRequest,
        writer: dict[str, Any] = Depends(require_library_writer),
    ) -> dict[str, Any]:
        res = rt.imports.confirm_import(
            import_id,
            positions=req.positions,
            create_playlist=req.create_playlist,
            playlist_name=req.playlist_name,
            user=writer,
        )
        return {"ok": True, **res}

    @app.post("/api/playlist-imports/{import_id}/rematch")
    def rematch_playlist_import(
        import_id: str,
        _writer: dict[str, Any] = Depends(require_library_writer),
    ) -> dict[str, Any]:
        imp = rt.imports.rematch_import(import_id)
        return {"ok": True, "import": imp}

    @app.delete("/api/playlist-imports/{import_id}")
    def delete_playlist_import(
        import_id: str,
        _writer: dict[str, Any] = Depends(require_library_writer),
    ) -> dict[str, Any]:
        rt.imports.delete_import(import_id)
        return {"ok": True, "deleted": import_id}

    @app.get("/api/charts")
    def list_external_charts(_user: dict[str, Any] = Depends(require_catalog_search)) -> dict[str, Any]:
        return {"ok": True, "providers": rt.charts.list_providers()}

    @app.get("/api/charts/{provider}/{chart_id}")
    def get_external_chart(
        provider: str,
        chart_id: str,
        _user: dict[str, Any] = Depends(require_catalog_search),
    ) -> dict[str, Any]:
        res = rt.charts.get_chart(provider, chart_id)
        return {"ok": True, **res}

    @app.post("/api/charts/{provider}/{chart_id}/download")
    def download_external_chart(
        provider: str,
        chart_id: str,
        req: ChartDownloadRequest,
        writer: dict[str, Any] = Depends(require_library_writer),
    ) -> dict[str, Any]:
        imp = rt.charts.download_chart_songs(provider, chart_id, req.ref_ids, user_id=writer["id"])
        return {"ok": True, "import": imp}

    # ---- Per-User Favorites & Play History (Multi-User Isolated) ---------

    @app.get("/api/me/favorites")
    def get_my_favorites(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        with rt.db.read() as conn:
            rows = conn.execute(
                """
                SELECT t.* FROM user_favorites f
                JOIN tracks t ON t.id = f.track_id
                WHERE f.user_id = ?
                ORDER BY f.created_at DESC
                """,
                (user["id"],),
            ).fetchall()
        items = [_format_track_row(r) for r in rows]
        return {"ok": True, "ids": [it["id"] for it in items], "items": items}

    @app.post("/api/me/favorites/{track_id}")
    def add_my_favorite(track_id: str, user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        import time as _time
        with rt.db.write() as conn:
            exists = conn.execute("SELECT id FROM tracks WHERE id = ?", (track_id,)).fetchone()
            if not exists:
                raise HTTPException(status_code=404, detail="曲目不存在")
            conn.execute(
                "INSERT OR IGNORE INTO user_favorites (user_id, track_id, created_at) VALUES (?, ?, ?)",
                (user["id"], track_id, int(_time.time())),
            )
        return {"ok": True, "favorited": True, "track_id": track_id}

    @app.delete("/api/me/favorites/{track_id}")
    def remove_my_favorite(track_id: str, user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        with rt.db.write() as conn:
            conn.execute(
                "DELETE FROM user_favorites WHERE user_id = ? AND track_id = ?",
                (user["id"], track_id),
            )
        return {"ok": True, "favorited": False, "track_id": track_id}

    @app.post("/api/me/history/{track_id}")
    def record_my_play(track_id: str, user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        import time as _time
        with rt.db.write() as conn:
            exists = conn.execute("SELECT id FROM tracks WHERE id = ?", (track_id,)).fetchone()
            if not exists:
                raise HTTPException(status_code=404, detail="曲目不存在")
            conn.execute(
                "INSERT INTO user_play_history (user_id, track_id, played_at) VALUES (?, ?, ?)",
                (user["id"], track_id, int(_time.time())),
            )
        return {"ok": True, "track_id": track_id}

    @app.get("/api/me/history")
    def get_my_history(
        limit: int = Query(default=30, ge=1, le=100),
        user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        with rt.db.read() as conn:
            rows = conn.execute(
                """
                SELECT t.*, MAX(h.played_at) AS last_played_at
                FROM user_play_history h
                JOIN tracks t ON t.id = h.track_id
                WHERE h.user_id = ?
                GROUP BY t.id
                ORDER BY last_played_at DESC
                LIMIT ?
                """,
                (user["id"], limit),
            ).fetchall()
        items = []
        for r in rows:
            item = _format_track_row(r)
            item["last_played_at"] = int(r["last_played_at"])
            items.append(item)
        return {"ok": True, "items": items}

    # ---- OpenSubsonic API (third-party clients) --------------------------

    app.include_router(create_subsonic_router(rt))

    # ---- Frontend Static Assets & SPA Entry ------------------------------

    asset_cache = _FrontendAssetCache(FRONTEND_DIR)
    asset_cache.refresh()
    if FRONTEND_DIR.is_dir():
        app.mount(
            "/static",
            _RevalidatingStaticFiles(directory=str(FRONTEND_DIR), asset_cache=asset_cache),
            name="static",
        )

    # Browsers and iOS probe these well-known root paths directly; serving the
    # manifest from the root also keeps it alongside its scope of "/".
    @app.get("/favicon.ico", include_in_schema=False)
    def serve_favicon():
        return FileResponse(FRONTEND_DIR / "favicon.ico", media_type="image/x-icon")

    @app.get("/apple-touch-icon.png", include_in_schema=False)
    @app.get("/apple-touch-icon-precomposed.png", include_in_schema=False)
    def serve_apple_touch_icon():
        return FileResponse(FRONTEND_DIR / "icons" / "apple-touch-icon.png", media_type="image/png")

    @app.get("/manifest.webmanifest", include_in_schema=False)
    def serve_manifest():
        return FileResponse(
            FRONTEND_DIR / "manifest.webmanifest",
            media_type="application/manifest+json",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/", include_in_schema=False)
    def serve_index():
        asset_cache.refresh()
        if asset_cache.index_html is not None:
            return HTMLResponse(
                asset_cache.index_html,
                headers={
                    "Cache-Control": "no-cache, no-store, must-revalidate",
                    "Pragma": "no-cache",
                    "Expires": "0",
                },
            )
        return HTMLResponse("<h1>Auretone API Ready</h1>")

    return app
