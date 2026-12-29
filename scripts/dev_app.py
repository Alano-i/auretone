"""本地开发调试入口：为前端 HTML/CSS/JS/图标注入 no-store 头以禁用浏览器缓存，支持即改即刷预览，零侵入业务源码。"""

from __future__ import annotations

from fastapi import FastAPI, Request

from backend.app import create_app

_ROOT_FRONTEND_PATHS = frozenset(
    {
        "/",
        "/manifest.webmanifest",
        "/favicon.ico",
        "/apple-touch-icon.png",
        "/apple-touch-icon-precomposed.png",
    }
)


def create_dev_app() -> FastAPI:
    app = create_app()

    @app.middleware("http")
    async def _disable_frontend_cache(request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        if path in _ROOT_FRONTEND_PATHS or path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
            for hdr in ("etag", "last-modified"):
                if hdr in response.headers:
                    del response.headers[hdr]
        return response

    return app
