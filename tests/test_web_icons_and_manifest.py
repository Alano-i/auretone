"""Verify the favicon / Apple Touch Icon / PWA icon set, the web app manifest, and their HTML wiring."""

from __future__ import annotations

import io
from collections.abc import Iterator
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from backend.app import create_app
from backend.config import AuretoneConfig


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    cfg = AuretoneConfig(data_dir=tmp_path / "data", music_dir=tmp_path / "music", start_worker=False)
    with TestClient(create_app(cfg)) as c:
        yield c


class _TagCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))


def _index_tags(client: TestClient, tag: str) -> list[dict[str, str | None]]:
    parser = _TagCollector()
    parser.feed(client.get("/").text)
    return [attrs for name, attrs in parser.tags if name == tag]


@pytest.mark.parametrize(
    ("url", "size", "rounded"),
    [
        ("/static/icons/favicon-32x32.png", 32, True),
        ("/static/icons/icon-192.png", 192, True),
        ("/static/icons/icon-512.png", 512, True),
        ("/static/icons/icon-maskable-512.png", 512, False),
        ("/static/icons/apple-touch-icon.png", 180, False),
        ("/apple-touch-icon.png", 180, False),
        ("/apple-touch-icon-precomposed.png", 180, False),
    ],
)
def test_png_icons(client: TestClient, url: str, size: int, rounded: bool) -> None:
    res = client.get(url)
    assert res.status_code == 200
    assert res.headers["content-type"] == "image/png"
    img = Image.open(io.BytesIO(res.content))
    assert img.format == "PNG"
    assert img.size == (size, size)

    # Rounded icons have clear corners; full-bleed ones must be opaque everywhere,
    # otherwise iOS / Android masks reveal black or white corners.
    alpha_min, alpha_max = img.convert("RGBA").getchannel("A").getextrema()
    assert (alpha_min, alpha_max) == ((0, 255) if rounded else (255, 255))


def test_maskable_note_is_centered_inside_safe_zone(client: TestClient) -> None:
    img = Image.open(io.BytesIO(client.get("/static/icons/icon-maskable-512.png").content)).convert("RGB")
    # The background never exceeds ~0x5b in blue, so a high blue channel isolates the white note.
    left, top, right, bottom = img.getchannel("B").point(lambda v: 255 if v > 170 else 0).getbbox()
    assert right - left <= 512 * 0.62
    assert bottom - top <= 512 * 0.62
    assert abs((left + right) / 2 - 256) <= 1
    assert abs((top + bottom) / 2 - 256) <= 1


def test_favicon_ico(client: TestClient) -> None:
    res = client.get("/favicon.ico")
    assert res.status_code == 200
    assert res.headers["content-type"] == "image/x-icon"
    img = Image.open(io.BytesIO(res.content))
    assert img.format == "ICO"
    assert img.info["sizes"] == {(16, 16), (32, 32), (48, 48)}


def test_logo_svg_is_pure_vector(client: TestClient) -> None:
    res = client.get("/static/icons/logo.svg")
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("image/svg+xml")
    root = ElementTree.fromstring(res.content)
    ns = "{http://www.w3.org/2000/svg}"
    assert root.attrib["viewBox"] == "0 0 512 512"
    assert root.find(f"{ns}rect").attrib["rx"] == "112"
    assert root.find(f"{ns}path") is not None
    assert root.find(f".//{ns}text") is None


def test_manifest(client: TestClient) -> None:
    res = client.get("/manifest.webmanifest")
    assert res.status_code == 200
    assert res.headers["content-type"].split(";")[0] == "application/manifest+json"
    manifest = res.json()
    icons = manifest.pop("icons")
    assert manifest == {
        "name": "Auretone",
        "short_name": "Auretone",
        "description": "多区 Apple Music 无损个人音乐站",
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "background_color": "#0b0b0f",
        "theme_color": "#fa243c",
    }
    assert {(i["src"], i["sizes"], i["purpose"]) for i in icons} == {
        ("/static/icons/icon-192.png", "192x192", "any"),
        ("/static/icons/icon-512.png", "512x512", "any"),
        ("/static/icons/icon-maskable-512.png", "512x512", "maskable"),
    }
    for icon in icons:
        img_res = client.get(icon["src"])
        assert img_res.status_code == 200
        assert img_res.headers["content-type"] == icon["type"] == "image/png"
        width, height = Image.open(io.BytesIO(img_res.content)).size
        assert f"{width}x{height}" == icon["sizes"]


def test_index_head_links_and_meta(client: TestClient) -> None:
    links = _index_tags(client, "link")
    for expected in (
        {"rel": "icon", "type": "image/svg+xml", "href": "/static/icons/logo.svg"},
        {"rel": "icon", "type": "image/png", "sizes": "32x32", "href": "/static/icons/favicon-32x32.png"},
        {"rel": "shortcut icon", "href": "/favicon.ico"},
        {"rel": "apple-touch-icon", "sizes": "180x180", "href": "/apple-touch-icon.png"},
        {"rel": "manifest", "href": "/manifest.webmanifest"},
    ):
        assert expected in links
        assert client.get(expected["href"]).status_code == 200

    metas = _index_tags(client, "meta")
    for expected in (
        {"name": "theme-color", "content": "#f5f5f7", "media": "(prefers-color-scheme: light)"},
        {"name": "theme-color", "content": "#0b0b0f", "media": "(prefers-color-scheme: dark)"},
        {"name": "apple-mobile-web-app-capable", "content": "yes"},
        {"name": "mobile-web-app-capable", "content": "yes"},
        {"name": "apple-mobile-web-app-title", "content": "Auretone"},
        {"name": "apple-mobile-web-app-status-bar-style", "content": "black-translucent"},
    ):
        assert expected in metas

    viewport = next((m for m in metas if m.get("name") == "viewport"), None)
    assert viewport is not None
    assert "viewport-fit=cover" in (viewport.get("content") or "")


def test_in_page_brand_marks_use_the_shared_logo(client: TestClient) -> None:
    marks = [img for img in _index_tags(client, "img") if "brand-mark" in (img.get("class") or "").split()]
    assert [m["src"] for m in marks] == ["/static/icons/logo.svg"] * 2


def test_root_asset_routes_stay_out_of_openapi(client: TestClient) -> None:
    paths = client.app.openapi()["paths"]
    assert not {
        "/favicon.ico",
        "/apple-touch-icon.png",
        "/apple-touch-icon-precomposed.png",
        "/manifest.webmanifest",
    } & paths.keys()
