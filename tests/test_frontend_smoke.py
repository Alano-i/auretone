"""Smoke tests verifying frontend static assets and SPA entry are served cleanly."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from backend import __version__
from backend.app import create_app
from backend.config import AuretoneConfig


def test_frontend_assets_and_spa_index_served(tmp_path: Path) -> None:
    cfg = AuretoneConfig(data_dir=tmp_path / "data", music_dir=tmp_path / "music", start_worker=False)
    with TestClient(create_app(cfg)) as client:
        idx = client.get("/")
        assert idx.status_code == 200
        assert "text/html" in idx.headers["content-type"]
        assert "no-cache" in (idx.headers.get("cache-control") or "")
        assert "no-store" in (idx.headers.get("cache-control") or "")
        assert "Auretone" in idx.text
        assert "/static/app.js?v=" in idx.text

        css = client.get("/static/styles.css")
        assert css.status_code == 200
        assert css.headers.get("cache-control") == "no-cache"
        assert "--accent" in css.text
        assert ".btn-subscribed" in css.text

        js = client.get("/static/app.js")
        assert js.status_code == 200
        assert js.headers.get("cache-control") == "no-cache"
        assert f"/static/player.js?v={__version__}." in js.text
        etag = js.headers.get("etag")
        assert etag
        not_mod = client.get("/static/app.js", headers={"If-None-Match": etag})
        assert not_mod.status_code == 304
        assert not_mod.content == b""
        head_js = client.head("/static/app.js")
        assert head_js.status_code == 200
        assert head_js.content == b""
        assert int(head_js.headers["content-length"]) > 1000
        assert "apiFetch" in js.text
        assert "data-sub-search-btn" in js.text
        assert "syncSearchResultButtons" in js.text

        pl = client.get("/static/player.js")
        assert pl.status_code == 200
        assert "AuretonePlayer" in pl.text


def test_ios_pwa_and_mobile_redesign_wiring(tmp_path: Path) -> None:
    import shutil
    import subprocess

    root = Path(__file__).resolve().parent.parent
    node_bin = shutil.which("node")
    if node_bin:
        for script in ("frontend/app.js", "frontend/player.js"):
            proc = subprocess.run([node_bin, "--check", str(root / script)], capture_output=True, text=True, check=False)
            assert proc.returncode == 0, f"{script} syntax error: {proc.stderr}"

    cfg = AuretoneConfig(data_dir=tmp_path / "data", music_dir=tmp_path / "music", start_worker=False)
    with TestClient(create_app(cfg)) as client:
        html = client.get("/").text
        for dom_id in (
            "safeTopScrim",
            "mobileTopChrome",
            "mobileLibHead",
            "mobileMiniPlayer",
            "mobileTabBar",
            "mobilePlayerSheet",
            "mobileTrackSheet",
            "mpsLyricsScroll",
            "mpsQueueList",
        ):
            assert f'id="{dom_id}"' in html

        css = client.get("/static/styles.css").text
        for css_token in (
            "--safe-area-inset-top: env(safe-area-inset-top",
            "--safe-area-inset-bottom: env(safe-area-inset-bottom",
            "--mobile-tabbar-lower-offset",
            ".mobile-tabbar-track",
            ".m-mini-player",
            ".m-player-sheet",
            ".seg-tabs",
            ".more-group-card",
            "html.mobile-keyboard-open",
        ):
            assert css_token in css

        app_js = client.get("/static/app.js").text
        for js_token in (
            "bindSegmentedSprings",
            "renderMobileTabBar",
            "syncMobileLibHeader",
            "renderMore",
            "openMobileTrackActionSheet",
            "installMobileKeyboardGuard",
            "PWA_VIEW_STORAGE_KEY",
        ):
            assert js_token in app_js

        player_js = client.get("/static/player.js").text
        for pl_token in (
            "openMobilePlayerSheet",
            "closeMobilePlayerSheet",
            "setMobilePlayerMode",
            "playNext",
        ):
            assert pl_token in player_js
