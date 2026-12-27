"""FastAPI application factory and REST/streaming routes for Sonora."""

from __future__ import annotations

import json
import mimetypes
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from backend import __version__
from backend.apple.account_pool import AccountPool, AccountPoolError
from backend.apple.amp_client import AmpCatalogClient
from backend.apple.hiro_runner import HiroRunner
from backend.auth import SESSION_COOKIE_NAME, AuthError, AuthService
from backend.config import SonoraConfig
from backend.db import Database
from backend.pipeline.audio import probe_audio_file
from backend.pipeline.scanner import LibraryScanner
from backend.workers.queue import JobQueueWorker

RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


# ---------------------------------------------------------------------------
# Request schemas
# ---------------------------------------------------------------------------


class SetupRequest(BaseModel):
    username: str
    password: str
    display_name: str = ""


class LoginRequest(BaseModel):
    username: str
    password: str


class UpdateSelfRequest(BaseModel):
    current_password: str | None = None
    username: str | None = None
    display_name: str | None = None
    new_password: str | None = None


class CreateUserRequest(BaseModel):
    username: str
    password: str
    display_name: str = ""
    role: str = "member"


class UpdateUserRequest(BaseModel):
    display_name: str | None = None
    role: str | None = None
    is_active: bool | None = None
    reset_password: str | None = None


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


class UpdateSettingsRequest(BaseModel):
    output_format: str | None = None
    metadata_lang: str | None = None
    write_lrc: bool | None = None
    concurrency: int | None = None
    throttle_min_secs: float | None = None
    throttle_max_secs: float | None = None
    theme: str | None = None


class EnqueueDownloadRequest(BaseModel):
    items: list[dict[str, Any]]
    priority: int = 100


# ---------------------------------------------------------------------------
# App container & factory
# ---------------------------------------------------------------------------


class SonoraRuntime:
    def __init__(self, cfg: SonoraConfig) -> None:
        self.cfg = cfg
        self.cfg.ensure_dirs()
        self.db = Database(cfg.db_path)
        self.auth = AuthService(self.db, cfg)
        self.auth.seed_from_env()
        self.pool = AccountPool(self.db, cfg)
        self.amp = AmpCatalogClient(cfg)
        self.hiro = HiroRunner(cfg)
        self.scanner = LibraryScanner(self.db, cfg)
        self.queue = JobQueueWorker(self.db, cfg, self.pool, self.amp, self.hiro, self.scanner)


def _set_session_cookie(response: Response, token: str, cfg: SonoraConfig) -> None:
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=cfg.cookie_secure,
        max_age=cfg.session_ttl_days * 86400,
        path="/",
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
        "has_lrc": bool(row["has_lrc"]),
    }


def create_app(cfg: SonoraConfig | None = None) -> FastAPI:
    config = cfg or SonoraConfig()
    rt = SonoraRuntime(config)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if rt.cfg.start_worker:
            rt.queue.start()
        try:
            yield
        finally:
            rt.queue.stop()

    app = FastAPI(title="Sonora", version=__version__, lifespan=lifespan)
    app.state.rt = rt

    @app.exception_handler(AuthError)
    async def _auth_exc(_req: Request, exc: AuthError):
        return JSONResponse(status_code=exc.status, content={"ok": False, "error": {"code": exc.code, "message": exc.message}})

    @app.exception_handler(AccountPoolError)
    async def _acc_exc(_req: Request, exc: AccountPoolError):
        return JSONResponse(status_code=exc.status, content={"ok": False, "error": {"code": exc.code, "message": exc.message}})

    def get_optional_user(request: Request) -> dict[str, Any] | None:
        raw = request.cookies.get(SESSION_COOKIE_NAME)
        return rt.auth.authenticate_token(raw)

    def require_user(user: dict[str, Any] | None = Depends(get_optional_user)) -> dict[str, Any]:
        if not user:
            raise AuthError("unauthorized", "请先登录 Sonora", 401)
        return user

    def require_admin(user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        if user.get("role") != "admin":
            raise AuthError("forbidden", "仅管理员可执行此操作", 403)
        return user

    # ---- Health & Auth ---------------------------------------------------

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "ok": True,
            "service": "sonora",
            "version": __version__,
            "needs_setup": rt.auth.needs_setup(),
            "hiro_available": rt.hiro.is_available(),
            "hiro_version": rt.hiro.probe_version(),
        }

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
        _set_session_cookie(response, token, rt.cfg)
        return {"ok": True, "user": user}

    @app.post("/api/auth/login")
    def auth_login(req: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
        user, token = rt.auth.login(req.username, req.password, request.headers.get("user-agent", ""))
        _set_session_cookie(response, token, rt.cfg)
        return {"ok": True, "user": user}

    @app.post("/api/auth/logout")
    def auth_logout(request: Request, response: Response) -> dict[str, Any]:
        rt.auth.logout(request.cookies.get(SESSION_COOKIE_NAME))
        response.delete_cookie(SESSION_COOKIE_NAME, path="/")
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
        updated = rt.auth.update_self(
            user["id"],
            current_password=req.current_password,
            new_username=req.username,
            new_display_name=req.display_name,
            new_password=req.new_password,
            current_token=request.cookies.get(SESSION_COOKIE_NAME),
        )
        return {"ok": True, "user": updated}

    # ---- Multi-user Admin Management -------------------------------------

    @app.get("/api/users")
    def list_users(_admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        return {"ok": True, "users": rt.auth.list_users()}

    @app.post("/api/users")
    def create_user(req: CreateUserRequest, _admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        created = rt.auth.create_user(req.username, req.password, display_name=req.display_name, role=req.role)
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
        )
        return {"ok": True, "user": updated}

    @app.delete("/api/users/{user_id}")
    def delete_user(user_id: str, admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        rt.auth.delete_user(user_id, actor_user_id=admin["id"])
        return {"ok": True, "deleted": user_id}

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
    def library_scan(_admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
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
        if q.strip():
            like = f"%{q.strip()}%"
            where.append("(title LIKE ? OR artist LIKE ? OR album LIKE ? OR album_artist LIKE ?)")
            args.extend([like, like, like, like])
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
        with rt.db.read() as conn:
            total = conn.execute(f"SELECT COUNT(*) FROM tracks WHERE {clause}", args).fetchone()[0]
            rows = conn.execute(
                f"SELECT * FROM tracks WHERE {clause} "
                "ORDER BY album_artist ASC, release_date DESC, album ASC, disc_no ASC, track_no ASC, title ASC "
                "LIMIT ? OFFSET ?",
                [*args, limit, offset],
            ).fetchall()
        return {"ok": True, "total": int(total), "offset": offset, "limit": limit, "items": [_format_track_row(r) for r in rows]}

    @app.get("/api/library/artists")
    def library_artists(
        q: str = Query(default=""),
        offset: int = Query(default=0, ge=0),
        limit: int = Query(default=60, ge=1, le=200),
        _user: dict[str, Any] = Depends(require_user),
    ) -> dict[str, Any]:
        where = "WHERE album_artist LIKE ?" if q.strip() else ""
        args: list[Any] = [f"%{q.strip()}%"] if q.strip() else []
        with rt.db.read() as conn:
            rows = conn.execute(
                f"""
                SELECT album_artist AS name, initial,
                       COUNT(*) AS track_count,
                       COUNT(DISTINCT album) AS album_count,
                       SUM(CASE WHEN quality_tier = 'HIRES' THEN 1 ELSE 0 END) AS hires_count,
                       MAX(cover_hash) AS cover_hash
                FROM tracks
                {where}
                GROUP BY album_artist
                ORDER BY track_count DESC, album_artist ASC
                LIMIT ? OFFSET ?
                """,
                [*args, limit, offset],
            ).fetchall()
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
        if q.strip():
            like = f"%{q.strip()}%"
            where.append("(album LIKE ? OR album_artist LIKE ?)")
            args.extend([like, like])
        clause = " AND ".join(where)
        with rt.db.read() as conn:
            rows = conn.execute(
                f"""
                SELECT album, album_artist, MAX(release_date) AS release_date,
                       COUNT(*) AS track_count,
                       SUM(CASE WHEN quality_tier = 'HIRES' THEN 1 ELSE 0 END) AS hires_count,
                       MAX(cover_hash) AS cover_hash
                FROM tracks
                WHERE {clause}
                GROUP BY album_artist, album
                ORDER BY release_date DESC, album ASC
                LIMIT ? OFFSET ?
                """,
                [*args, limit, offset],
            ).fetchall()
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

    @app.get("/api/library/tracks/{track_id}/lyrics")
    def library_track_lyrics(track_id: str, _user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        with rt.db.read() as conn:
            row = conn.execute("SELECT file_path, lrc_path FROM tracks WHERE id = ?", (track_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="曲目不存在")
        if row["lrc_path"]:
            lrc_file = (rt.cfg.music_dir / row["lrc_path"]).resolve()
            if lrc_file.is_file() and str(lrc_file).startswith(str(rt.cfg.music_dir.resolve())):
                return {"ok": True, "source": "sidecar_lrc", "lyrics": lrc_file.read_text(encoding="utf-8", errors="replace")}
        audio_file = (rt.cfg.music_dir / row["file_path"]).resolve()
        if audio_file.is_file():
            probed = probe_audio_file(audio_file, rt.cfg.music_dir)
            if probed.get("embedded_lyrics"):
                return {"ok": True, "source": "embedded", "lyrics": probed["embedded_lyrics"]}
        return {"ok": True, "source": "none", "lyrics": ""}

    @app.get("/api/covers/{cover_hash}")
    def get_cover(cover_hash: str, _user: dict[str, Any] = Depends(require_user)):
        if not re.match(r"^[0-9a-f]{12,40}$", cover_hash):
            raise HTTPException(status_code=404, detail="无效封面")
        path = rt.cfg.covers_dir / f"{cover_hash}.jpg"
        if not path.is_file():
            raise HTTPException(status_code=404, detail="封面不存在")
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/api/stream/{track_id}")
    def stream_track(track_id: str, request: Request, _user: dict[str, Any] = Depends(require_user)):
        with rt.db.read() as conn:
            row = conn.execute("SELECT file_path, codec FROM tracks WHERE id = ?", (track_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="曲目不存在")
        music_root = rt.cfg.music_dir.resolve()
        audio_path = (music_root / row["file_path"]).resolve()
        if not str(audio_path).startswith(str(music_root)) or not audio_path.is_file():
            raise HTTPException(status_code=404, detail="音频文件不存在")

        size = audio_path.stat().st_size
        mime = mimetypes.guess_type(audio_path.name)[0] or ("audio/flac" if audio_path.suffix.lower() == ".flac" else "audio/mp4")
        range_header = (request.headers.get("range") or "").strip()

        start, end = 0, size - 1
        status_code = 200
        if range_header:
            m = RANGE_RE.match(range_header)
            if not m or (not m.group(1) and not m.group(2)):
                return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
            a, b = m.group(1), m.group(2)
            if a == "":
                suffix = int(b)
                if suffix <= 0:
                    return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
                start = max(0, size - suffix)
                end = size - 1
            else:
                start = int(a)
                end = int(b) if b else size - 1
                if start >= size or end < start:
                    return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
                end = min(end, size - 1)
            status_code = 206

        length = end - start + 1

        def _iter_range():
            with audio_path.open("rb") as fh:
                fh.seek(start)
                rem = length
                while rem > 0:
                    chunk = fh.read(min(64 * 1024, rem))
                    if not chunk:
                        break
                    yield chunk
                    rem -= len(chunk)

        headers = {
            "Accept-Ranges": "bytes",
            "Content-Length": str(length),
            "Cache-Control": "private, max-age=3600",
        }
        if status_code == 206:
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        return StreamingResponse(_iter_range(), status_code=status_code, media_type=mime, headers=headers)

    # ---- Multi-Region Apple Accounts & Settings (Admin) ------------------

    @app.get("/api/accounts")
    def list_accounts(_admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        return {"ok": True, "accounts": rt.pool.list_accounts()}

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
        rt.pool.delete_account(account_id)
        return {"ok": True, "deleted": account_id}

    @app.get("/api/settings")
    def get_settings(_user: dict[str, Any] = Depends(require_user)) -> dict[str, Any]:
        return {"ok": True, "settings": rt.queue.current_settings()}

    @app.patch("/api/settings")
    def patch_settings(req: UpdateSettingsRequest, _admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        if req.output_format is not None:
            fmt = req.output_format.strip().lower()
            if fmt not in ("flac", "alac"):
                raise HTTPException(status_code=400, detail="output_format 仅支持 flac 或 alac")
            rt.db.set_setting("output_format", fmt)
        if req.metadata_lang is not None and req.metadata_lang.strip():
            rt.db.set_setting("metadata_lang", req.metadata_lang.strip()[:32])
        if req.write_lrc is not None:
            rt.db.set_setting("write_lrc", bool(req.write_lrc))
        if req.concurrency is not None:
            rt.db.set_setting("concurrency", max(1, min(4, int(req.concurrency))))
        if req.throttle_min_secs is not None:
            rt.db.set_setting("throttle_min_secs", max(0.0, min(60.0, float(req.throttle_min_secs))))
        if req.throttle_max_secs is not None:
            rt.db.set_setting("throttle_max_secs", max(0.0, min(120.0, float(req.throttle_max_secs))))
        if req.theme is not None and req.theme in ("auto", "light", "dark"):
            rt.db.set_setting("theme", req.theme)
        return {"ok": True, "settings": rt.queue.current_settings()}

    # ---- Apple Catalog Search & Persistent Download Jobs -----------------

    @app.get("/api/apple/search")
    def apple_search(
        q: str = Query(..., min_length=1),
        type: str = Query(default="songs"),
        storefront: str = Query(default=""),
        limit: int = Query(default=15, ge=1, le=25),
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        sf = (storefront or rt.pool.default_storefront()).upper()
        lang = str(rt.queue.current_settings().get("metadata_lang") or rt.cfg.default_metadata_lang)
        if type == "artists":
            items = rt.amp.search_artists(q.strip(), sf, lang, limit)
        else:
            items = rt.amp.search_songs(q.strip(), sf, lang, limit)
        return {"ok": True, "storefront": sf, "lang": lang, "items": items}

    @app.get("/api/jobs")
    def list_jobs(
        status: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        return {"ok": True, "items": rt.queue.list_jobs(status=status, limit=limit)}

    @app.post("/api/jobs/download")
    def enqueue_downloads(
        req: EnqueueDownloadRequest,
        admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        res = rt.queue.enqueue_batch(req.items, user_id=admin["id"], priority=req.priority)
        return {"ok": True, **res}

    @app.post("/api/jobs/{job_id}/retry")
    def retry_job(job_id: str, _admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        if not rt.queue.retry_job(job_id):
            raise HTTPException(status_code=404, detail="任务不存在或不可重试")
        return {"ok": True, "job_id": job_id}

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel_job(job_id: str, _admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
        if not rt.queue.cancel_job(job_id):
            raise HTTPException(status_code=404, detail="任务不存在或无法取消")
        return {"ok": True, "job_id": job_id}

    return app
