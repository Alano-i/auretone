"""Smoke tests verifying frontend static assets and SPA entry are served cleanly."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from backend.app import create_app
from backend.config import AuretoneConfig


def test_frontend_assets_and_spa_index_served(tmp_path: Path) -> None:
    cfg = AuretoneConfig(data_dir=tmp_path / "data", music_dir=tmp_path / "music", start_worker=False)
    with TestClient(create_app(cfg)) as client:
        idx = client.get("/")
        assert idx.status_code == 200
        assert "text/html" in idx.headers["content-type"]
        assert "Auretone" in idx.text
        assert "/static/app.js" in idx.text

        css = client.get("/static/styles.css")
        assert css.status_code == 200
        assert "--accent" in css.text
        assert ".btn-subscribed" in css.text

        js = client.get("/static/app.js")
        assert js.status_code == 200
        assert "apiFetch" in js.text
        assert "data-sub-search-btn" in js.text
        assert "syncSearchResultButtons" in js.text

        pl = client.get("/static/player.js")
        assert pl.status_code == 200
        assert "AuretonePlayer" in pl.text
