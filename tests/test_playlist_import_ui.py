"""Frontend unit and headless-browser E2E tests for playlist import & external charts."""

from __future__ import annotations

import asyncio
import json
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import pytest

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"
NODE = shutil.which("node")
CHROME_CANDIDATES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    shutil.which("google-chrome") or "",
    shutil.which("chromium") or "",
    shutil.which("chromium-browser") or "",
]
CHROME = next((p for p in CHROME_CANDIDATES if p and Path(p).is_file()), None)


def _extract_js_functions(source: str, names: list[str]) -> str:
    """Pull named top-level `function name(...) { ... }` blocks and helper consts from app.js."""
    lines = source.splitlines()
    const_prefixes = (
        "const IMPORT_POLL_MS",
        "const IMPORT_LIST_POLL_MS",
        "const CHART_POLL_MS",
        "const IMPORT_MAX_LINES",
        "const NETEASE_IMPORT_HOSTS",
        "const QQ_IMPORT_HOSTS",
        "const APPLE_IMPORT_HOSTS",
    )
    out = [line for line in lines if line.startswith(const_prefixes)]
    for name in names:
        needle = f"function {name}("
        start = next((i for i, l in enumerate(lines) if l.startswith(needle)), None)
        assert start is not None, f"Function {name} not found in frontend/app.js"
        block: list[str] = []
        for line in lines[start:]:
            block.append(line)
            if line == "}":
                break
        out.append("\n".join(block))
    return "\n\n".join(out)


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_playlist_import_pure_helpers_and_sanitization(tmp_path: Path) -> None:
    app_js = (FRONTEND / "app.js").read_text(encoding="utf-8")
    extracted = _extract_js_functions(
        app_js,
        [
            "esc",
            "safeHttpsImgUrl",
            "extractUrlFromPaste",
            "classifyPasteInput",
            "classifyDiscoverInput",
            "importProviderLabel",
            "importStatusMeta",
            "importItemStateMeta",
            "chartDownloadStateMeta",
            "shouldPollImport",
            "hasActiveImports",
            "pickHeadlineImport",
            "shouldPollChartSongs",
            "formatExistingImportNotice",
            "importConfirmState",
            "importItemSignature",
            "chartSongSignature",
            "formatEtaText",
            "formatImportProgress",
            "countTextImportLines",
        ],
    )
    script = tmp_path / "helpers_test.mjs"
    script.write_text(
        'import assert from "node:assert/strict";\n'
        + extracted
        + """
        // 1. Share copy-paste extraction & classification
        assert.deepEqual(
          classifyPasteInput("分享歌单《深夜emo》https://music.163.com/playlist?id=123456 (@网易云音乐)"),
          { kind: "playlist_import", provider: "netease", url: "https://music.163.com/playlist?id=123456" },
        );
        assert.deepEqual(
          classifyPasteInput("快来听 http://163cn.tv/AbCdEf）！"),
          { kind: "playlist_import", provider: "netease", url: "http://163cn.tv/AbCdEf" },
        );
        assert.deepEqual(
          classifyPasteInput("分享QQ音乐歌单 https://i.y.qq.com/n2/m/share/details/taoge.html?id=9988，很好听"),
          { kind: "playlist_import", provider: "qq", url: "https://i.y.qq.com/n2/m/share/details/taoge.html?id=9988" },
        );
        assert.deepEqual(
          classifyPasteInput("https://c6.y.qq.com/base/fcgi-bin/u?__=xyz123"),
          { kind: "playlist_import", provider: "qq", url: "https://c6.y.qq.com/base/fcgi-bin/u?__=xyz123" },
        );
        assert.deepEqual(
          classifyPasteInput("https://music.apple.com/cn/playlist/pl.u-123"),
          { kind: "apple", url: "https://music.apple.com/cn/playlist/pl.u-123" },
        );
        assert.equal(classifyPasteInput("https://example.com/list").kind, "unknown_url");
        assert.equal(classifyPasteInput("晴天 - 周杰伦").kind, "no_url");

        // 2. Strict HTTPS image URL guard
        assert.equal(safeHttpsImgUrl("https://p1.music.126.net/a.jpg"), "https://p1.music.126.net/a.jpg");
        assert.equal(safeHttpsImgUrl("http://p1.music.126.net/a.jpg"), "");
        assert.equal(safeHttpsImgUrl("javascript:alert(1)"), "");
        assert.equal(safeHttpsImgUrl("data:image/svg+xml,<svg/>"), "");
        assert.equal(safeHttpsImgUrl("//cdn.example.com/a.jpg"), "");
        assert.equal(safeHttpsImgUrl("not a url"), "");

        // 3. HTML escaping covers quotes and angle brackets
        assert.equal(
          esc(`<img src="x" onerror='alert(1)'>&`),
          "&lt;img src=&quot;x&quot; onerror=&#39;alert(1)&#39;&gt;&amp;",
        );

        // 4. Progress & polling rules
        assert.equal(
          formatImportProgress({ status: "matching", processed: 63, total: 200, eta_seconds: 420, counts: {} }),
          "已匹配 63 / 200 首，约剩 7 分钟",
        );
        assert.equal(shouldPollImport({ status: "matching" }), true);
        assert.equal(shouldPollImport({ status: "paused" }), true);
        assert.equal(shouldPollImport({ status: "downloading" }), true);
        assert.equal(shouldPollImport({ status: "ready" }), false);
        assert.equal(shouldPollImport({ status: "done" }), false);

        // 5. Line counter ignores blank lines
        assert.equal(countTextImportLines("晴天 - 周杰伦\\n\\n  稻香 - 周杰伦  \\n"), 2);

        // 6. Chart polling interval & predicate
        assert.ok(CHART_POLL_MS >= 5000);
        assert.equal(shouldPollChartSongs([{ in_library: false, download_state: "pending" }]), true);
        assert.equal(shouldPollChartSongs([{ in_library: false, download_state: "queued" }]), true);
        assert.equal(shouldPollChartSongs([{ in_library: false, download_state: "review" }]), false);
        assert.equal(shouldPollChartSongs([{ in_library: true, download_state: "pending" }]), false);

        // 7. Existing playlist re-import notice
        assert.equal(formatExistingImportNotice({ existing: true, added: 3 }), "歌单已更新，新增 3 首");
        assert.equal(formatExistingImportNotice({ existing: true, added: 0 }), "没有新增歌曲");
        assert.equal(formatExistingImportNotice({ existing: false, added: 3 }), "");

        // 8. Playlist-only confirm state when 0 matched songs selected
        assert.deepEqual(
          importConfirmState({ status: "ready", playlist_id: null }, 0, true, 18),
          { enabled: true, label: "用已有的 18 首建歌单", playlistOnly: true },
        );
        assert.deepEqual(
          importConfirmState({ status: "ready", playlist_id: null }, 0, false, 18),
          { enabled: false, label: "确认下载 0 首", playlistOnly: false },
        );
        assert.deepEqual(
          importConfirmState({ status: "ready", playlist_id: "pl-1" }, 0, true, 18),
          { enabled: false, label: "确认下载 0 首", playlistOnly: false },
        );
        assert.deepEqual(
          importConfirmState({ status: "matching", playlist_id: null }, 5, true, 18),
          { enabled: true, label: "先下载已匹配的 5 首", playlistOnly: false },
        );

        // 9. Unified omnibox classification (search, link, songlist, 1000/1001 limit, member mode)
        assert.ok(IMPORT_LIST_POLL_MS >= 5000);
        assert.equal(classifyDiscoverInput("", true).mode, "empty");
        assert.equal(classifyDiscoverInput("周杰伦 七里香", true).mode, "search");
        assert.equal(classifyDiscoverInput("晴天 - 周杰伦", true).mode, "search");
        assert.equal(classifyDiscoverInput("晴天 - 周杰伦\\n\\n   ", true).mode, "search");

        const multiShare = classifyDiscoverInput("分享歌单《深夜emo》\\nhttps://music.163.com/playlist?id=123456\\n(@网易云音乐)", true);
        assert.equal(multiShare.mode, "link");
        assert.equal(multiShare.provider, "netease");
        assert.equal(multiShare.buttonLabel, "导入");
        assert.ok(multiShare.hint.includes("网易云"));
        assert.ok(multiShare.hint.includes("确认后才下载"));

        const qqShare = classifyDiscoverInput("分享QQ歌单\\nhttps://i.y.qq.com/n2/m/share/details/taoge.html?id=9988", true);
        assert.equal(qqShare.mode, "link");
        assert.equal(qqShare.provider, "qq");
        assert.equal(qqShare.buttonLabel, "导入");

        const appleLink = classifyDiscoverInput("https://music.apple.com/us/playlist/pl.u-123", true);
        assert.equal(appleLink.mode, "link");
        assert.equal(appleLink.linkKind, "apple");
        assert.equal(appleLink.buttonLabel, "导入");
        assert.ok(appleLink.hint.includes("预览"));

        const blankLinesList = classifyDiscoverInput("晴天 - 周杰伦\\n\\n稻香 - 周杰伦\\n", true);
        assert.equal(blankLinesList.mode, "songlist");
        assert.equal(blankLinesList.lineCount, 2);
        assert.equal(blankLinesList.buttonLabel, "导入");
        assert.equal(blankLinesList.enterKeyHint, "enter");
        assert.equal(blankLinesList.disabled, false);

        const exactly1000 = Array.from({ length: 1000 }, (_, i) => `歌${i} - 歌手`).join("\\n");
        const c1000 = classifyDiscoverInput(exactly1000, true);
        assert.equal(c1000.mode, "songlist");
        assert.equal(c1000.lineCount, 1000);
        assert.equal(c1000.overLimit, false);
        assert.equal(c1000.disabled, false);

        const over1001 = Array.from({ length: 1001 }, (_, i) => `歌${i} - 歌手`).join("\\n");
        const c1001 = classifyDiscoverInput(over1001, true);
        assert.equal(c1001.mode, "songlist");
        assert.equal(c1001.lineCount, 1001);
        assert.equal(c1001.overLimit, true);
        assert.equal(c1001.disabled, true);

        // Member rules: multi-line becomes search with spaces; Netease/QQ forbidden; Apple opens preview
        const memMulti = classifyDiscoverInput("晴天 - 周杰伦\\n稻香 - 周杰伦", false);
        assert.equal(memMulti.mode, "search");
        assert.equal(memMulti.query, "晴天 - 周杰伦 稻香 - 周杰伦");
        const memNe = classifyDiscoverInput("https://music.163.com/playlist?id=123", false);
        assert.equal(memNe.mode, "link_forbidden");
        assert.equal(memNe.buttonLabel, "打开"); // pressing it explains, it does not search
        assert.equal(memNe.hint, "仅管理员可导入歌单");
        const memApple = classifyDiscoverInput("https://music.apple.com/us/album/a/123", false);
        assert.equal(memApple.mode, "link");
        assert.equal(memApple.linkKind, "apple");
        assert.equal(memApple.buttonLabel, "打开");

        // Headline selection & active polling helper
        assert.equal(hasActiveImports([{ status: "done" }, { status: "ready" }]), false);
        assert.equal(hasActiveImports([{ status: "done" }, { status: "matching" }]), true);
        assert.equal(pickHeadlineImport([{ id: "a", status: "ready" }, { id: "b", status: "matching" }]).id, "b");
        assert.equal(pickHeadlineImport([{ id: "a", status: "done" }, { id: "b", status: "ready" }]).id, "b");
        assert.equal(pickHeadlineImport([{ id: "a", status: "done" }]), null);
        """,
        encoding="utf-8",
    )
    proc = subprocess.run([NODE, str(script)], capture_output=True, text=True, check=False, timeout=30)
    assert proc.returncode == 0, proc.stderr


def test_discover_ui_has_no_isrc_jargon() -> None:
    app_js = (FRONTEND / "app.js").read_text(encoding="utf-8")
    start = app_js.index("async function renderDiscover(")
    end = app_js.index("// Views: Artist Subscriptions", start)
    discover_block = app_js[start:end]
    assert "ISRC" not in discover_block


# ---------------------------------------------------------------------------
# Local Contract Mock Server + Headless Chrome CDP Harness
# ---------------------------------------------------------------------------


def _make_catalog_song(
    song_id: str,
    title: str,
    artist: str,
    album: str,
    storefront: str = "CN",
    duration_ms: int = 240_000,
    traits: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "ref_id": f"am:{storefront}:{song_id}",
        "apple_song_id": song_id,
        "storefront": storefront,
        "lang": "zh-Hans-CN",
        "title": title,
        "artist": artist,
        "artists": [artist],
        "artist_id": "1001",
        "album": album,
        "album_id": "2001",
        "album_artist": artist,
        "isrc": "CN0012345678",
        "release_date": "2004-08-03",
        "track_no": 1,
        "disc_no": 1,
        "duration_ms": duration_ms,
        "genre": "华语流行",
        "audio_traits": traits or ["lossless"],
        "has_lyrics": True,
        "cover_url": "https://example.invalid/cover.jpg",
        "view_url": f"https://music.apple.com/{storefront.lower()}/song/{song_id}",
    }


def _recount(imp: dict[str, Any], items: list[dict[str, Any]]) -> None:
    counts = {
        "in_library": 0,
        "matched": 0,
        "review": 0,
        "not_found": 0,
        "pending": 0,
        "queued": 0,
        "downloaded": 0,
        "failed": 0,
    }
    for it in items:
        st = it.get("state")
        if st in counts:
            counts[st] += 1
    imp["counts"] = counts
    imp["total"] = len(items)
    imp["processed"] = len(items) - counts["pending"]


class MockAuretoneState:
    """In-memory mock implementing SPEC Section 7 contract for frontend testing."""

    def __init__(self, *, role: str = "admin", can_ondemand: bool = True) -> None:
        self.user: dict[str, Any] = {
            "id": "u-1",
            "username": "admin" if role == "admin" else "member1",
            "display_name": "管理员" if role == "admin" else "普通成员",
            "role": role,
            "is_active": True,
            "can_ondemand_download": can_ondemand,
            "effective_can_ondemand_download": role == "admin" or can_ondemand,
            "can_web_login": True,
            "effective_can_web_login": True,
        }
        self.requests: list[tuple[str, str, Any]] = []
        self.fail_qq_charts = True
        self.fail_writes = False
        self.chart_import_ids: dict[tuple[str, str], str | None] = {
            ("netease", "19723756"): "imp-chart-ne",
            ("netease", "3779629"): None,
            ("netease", "empty-chart"): None,
            ("qq", "62"): None,
        }
        self.import_poll_hooks: dict[str, Any] = {}
        self.imports_list_poll_hook: Any = None
        self.chart_poll_hooks: dict[tuple[str, str], Any] = {}
        self.search_delays: dict[str, float] = {}
        self.tracks: dict[str, dict[str, Any]] = {
            "trk-1": {
                "id": "trk-1",
                "title": "晴天",
                "artist": "周杰伦",
                "album": "叶惠美",
                "album_artist": "周杰伦",
                "duration_ms": 269000,
                "quality_tier": "HIRES",
                "cover_url": "",
            },
            "trk-2": {
                "id": "trk-2",
                "title": "富士山下",
                "artist": "陈奕迅",
                "album": "What's Going On...?",
                "album_artist": "陈奕迅",
                "duration_ms": 259000,
                "quality_tier": "LOSSLESS",
                "cover_url": "",
            },
        }
        self.imports: dict[str, dict[str, Any]] = {}
        self.import_items: dict[str, list[dict[str, Any]]] = {}
        self.import_order: list[str] = []
        self._seed_default_data()

    def _add_import(self, imp: dict[str, Any], items: list[dict[str, Any]]) -> None:
        _recount(imp, items)
        self.imports[imp["id"]] = imp
        self.import_items[imp["id"]] = items
        self.import_order.insert(0, imp["id"])

    def _seed_default_data(self) -> None:
        now = int(time.time())

        # 1. Ready import (confirmable, with matched / review / not_found / in_library + XSS payload)
        ready_imp = {
            "id": "imp-ready",
            "kind": "playlist",
            "provider": "netease",
            "source_url": "https://music.163.com/playlist?id=10001",
            "name": "深夜华语精选",
            "cover_url": "https://example.invalid/pl-ready.jpg",
            "status": "ready",
            "warning": "",
            "total": 5,
            "processed": 5,
            "counts": {},
            "playlist_id": None,
            "created_at": now - 600,
            "updated_at": now - 60,
            "eta_seconds": 0,
        }
        ready_items = [
            {
                "position": 0,
                "song": {
                    "title": "晴天",
                    "artist": "周杰伦",
                    "artists": ["周杰伦"],
                    "album": "叶惠美",
                    "duration_ms": 269000,
                    "cover_url": "https://example.invalid/s0.jpg",
                    "ref_id": "ne:100",
                },
                "state": "in_library",
                "reason": "",
                "track_id": "trk-1",
                "match": _make_catalog_song("100", "晴天", "周杰伦", "叶惠美", "CN", 269000, ["hi-res-lossless"]),
                "candidates": [],
                "error": "",
            },
            {
                "position": 1,
                "song": {
                    "title": "七里香",
                    "artist": "周杰伦",
                    "artists": ["周杰伦"],
                    "album": "七里香",
                    "duration_ms": 299000,
                    "cover_url": "https://example.invalid/s1.jpg",
                    "ref_id": "ne:101",
                },
                "state": "matched",
                "reason": "",
                "track_id": None,
                "match": _make_catalog_song("101", "七里香", "周杰伦", "七里香", "CN", 299000, ["hi-res-lossless"]),
                "candidates": [],
                "error": "",
            },
            {
                "position": 2,
                "song": {
                    "title": "一剪梅",
                    "artist": "费玉清",
                    "artists": ["费玉清"],
                    "album": "梦驼铃",
                    "duration_ms": 225000,
                    "cover_url": "http://insecure.example.invalid/blocked.jpg",
                    "ref_id": "ne:102",
                },
                "state": "review",
                "reason": "时长差 8 秒",
                "track_id": None,
                "match": None,
                "candidates": [
                    _make_catalog_song("201", "一剪梅", "费玉清", "费玉清经典金曲", "TW", 233000, ["lossless"]),
                    _make_catalog_song("202", "一剪梅 (Live)", "费玉清", "告别演唱会", "US", 242000, ["hi-res-lossless"]),
                ],
                "error": "",
            },
            {
                "position": 3,
                "song": {
                    "title": "神秘未收录单曲",
                    "artist": "独立音乐人",
                    "artists": ["独立音乐人"],
                    "album": "地下录音",
                    "duration_ms": 210000,
                    "cover_url": "javascript:window.__xss=1",
                    "ref_id": "ne:103",
                },
                "state": "not_found",
                "reason": "目录中未找到匹配录音",
                "track_id": None,
                "match": None,
                "candidates": [],
                "error": "",
            },
            {
                "position": 4,
                "song": {
                    "title": "稻香",
                    "artist": "周杰伦",
                    "artists": ["周杰伦"],
                    "album": "魔杰座",
                    "duration_ms": 223000,
                    "cover_url": "https://example.invalid/s4.jpg",
                    "ref_id": "ne:104",
                },
                "state": "matched",
                "reason": "只有美区有",
                "track_id": None,
                "match": _make_catalog_song("104", "稻香", "周杰伦", "魔杰座", "US", 223000, ["lossless"]),
                "candidates": [],
                "error": "",
            },
        ]
        self._add_import(ready_imp, ready_items)

        # 2. Paused import with warning & XSS probe in text fields
        paused_imp = {
            "id": "imp-paused",
            "kind": "playlist",
            "provider": "qq",
            "source_url": "https://y.qq.com/n/ryqq/playlist/778899",
            "name": "<img src=x onerror=window.__xss=1>暂停测试歌单",
            "cover_url": "http://insecure.example.invalid/no.jpg",
            "status": "paused",
            "warning": "查询过于频繁，已自动暂停匹配，约 5 分钟后自动继续。<script>window.__xss=2</script>",
            "total": 2,
            "processed": 1,
            "counts": {},
            "playlist_id": None,
            "created_at": now - 300,
            "updated_at": now - 30,
            "eta_seconds": 300,
        }
        paused_items = [
            {
                "position": 0,
                "song": {
                    "title": "夜曲",
                    "artist": "<b>周杰伦</b>",
                    "artists": ["周杰伦"],
                    "album": "十一月的萧邦",
                    "duration_ms": 226000,
                    "cover_url": "https://example.invalid/p0.jpg",
                    "ref_id": "qq:1",
                },
                "state": "matched",
                "reason": "",
                "track_id": None,
                "match": _make_catalog_song("301", "夜曲", "周杰伦", "十一月的萧邦", "CN", 226000),
                "candidates": [],
                "error": "",
            },
            {
                "position": 1,
                "song": {
                    "title": "红豆",
                    "artist": "王菲",
                    "artists": ["王菲"],
                    "album": "唱游",
                    "duration_ms": 255000,
                    "cover_url": "",
                    "ref_id": "qq:2",
                },
                "state": "pending",
                "reason": "",
                "track_id": None,
                "match": None,
                "candidates": [],
                "error": "",
            },
        ]
        self._add_import(paused_imp, paused_items)

        # 3. Done import
        done_imp = {
            "id": "imp-done",
            "kind": "text",
            "provider": "text",
            "source_url": "",
            "name": "已完成歌单",
            "cover_url": "",
            "status": "done",
            "warning": "",
            "total": 2,
            "processed": 2,
            "counts": {},
            "playlist_id": "pl-99",
            "created_at": now - 900,
            "updated_at": now - 100,
            "eta_seconds": 0,
        }
        done_items = [
            {
                "position": 0,
                "song": {
                    "title": "富士山下",
                    "artist": "陈奕迅",
                    "artists": ["陈奕迅"],
                    "album": "What's Going On...?",
                    "duration_ms": 259000,
                    "cover_url": "",
                    "ref_id": "txt:1",
                },
                "state": "downloaded",
                "reason": "",
                "track_id": "trk-2",
                "match": _make_catalog_song("401", "富士山下", "陈奕迅", "What's Going On...?", "CN", 259000),
                "candidates": [],
                "error": "",
            },
            {
                "position": 1,
                "song": {
                    "title": "下载失败示例曲",
                    "artist": "某歌手",
                    "artists": ["某歌手"],
                    "album": "某专辑",
                    "duration_ms": 200000,
                    "cover_url": "",
                    "ref_id": "txt:2",
                },
                "state": "failed",
                "reason": "",
                "track_id": None,
                "match": None,
                "candidates": [],
                "error": "来源暂时不可用",
            },
        ]
        self._add_import(done_imp, done_items)

        # Charts mock data
        self.chart_songs: dict[tuple[str, str], list[dict[str, Any]]] = {
            ("netease", "19723756"): [
                {
                    "rank": 1,
                    "title": "晴天",
                    "artist": "周杰伦",
                    "artists": ["周杰伦"],
                    "album": "叶惠美",
                    "duration_ms": 269000,
                    "cover_url": "https://example.invalid/c1.jpg",
                    "ref_id": "ne:song:1",
                    "in_library": True,
                    "track_id": "trk-1",
                    "download_state": "",
                },
                {
                    "rank": 2,
                    "title": "一路向北",
                    "artist": "周杰伦",
                    "artists": ["周杰伦"],
                    "album": "J III MP3 Player",
                    "duration_ms": 295000,
                    "cover_url": "https://example.invalid/c2.jpg",
                    "ref_id": "ne:song:2",
                    "in_library": False,
                    "track_id": None,
                    "download_state": "",
                },
                {
                    "rank": 3,
                    "title": "一剪梅",
                    "artist": "费玉清",
                    "artists": ["费玉清"],
                    "album": "梦驼铃",
                    "duration_ms": 225000,
                    "cover_url": "https://example.invalid/c3.jpg",
                    "ref_id": "ne:song:3",
                    "in_library": False,
                    "track_id": None,
                    "download_state": "review",
                },
            ],
            ("netease", "3779629"): [
                {
                    "rank": 1,
                    "title": "新歌榜待确认曲",
                    "artist": "测试歌手",
                    "artists": ["测试歌手"],
                    "album": "测试专辑",
                    "duration_ms": 210000,
                    "cover_url": "",
                    "ref_id": "ne:new:1",
                    "in_library": False,
                    "track_id": None,
                    "download_state": "review",
                },
            ],
            ("netease", "empty-chart"): [],
            ("qq", "62"): [
                {
                    "rank": 1,
                    "title": "富士山下",
                    "artist": "陈奕迅",
                    "artists": ["陈奕迅"],
                    "album": "What's Going On...?",
                    "duration_ms": 259000,
                    "cover_url": "https://example.invalid/q1.jpg",
                    "ref_id": "qq:song:1",
                    "in_library": True,
                    "track_id": "trk-2",
                    "download_state": "",
                },
            ],
        }
        # Chart import for review jump
        chart_imp = {
            "id": "imp-chart-ne",
            "kind": "chart",
            "provider": "netease",
            "source_url": "netease:19723756",
            "name": "飙升榜",
            "cover_url": "",
            "status": "ready",
            "warning": "",
            "total": 1,
            "processed": 1,
            "counts": {},
            "playlist_id": None,
            "created_at": now - 120,
            "updated_at": now - 10,
            "eta_seconds": 0,
        }
        self._add_import(
            chart_imp,
            [
                {
                    "position": 0,
                    "song": {
                        "title": "一剪梅",
                        "artist": "费玉清",
                        "artists": ["费玉清"],
                        "album": "梦驼铃",
                        "duration_ms": 225000,
                        "cover_url": "",
                        "ref_id": "ne:song:3",
                    },
                    "state": "review",
                    "reason": "时长差 8 秒",
                    "track_id": None,
                    "match": None,
                    "candidates": [
                        _make_catalog_song("201", "一剪梅", "费玉清", "费玉清经典金曲", "TW", 233000),
                    ],
                    "error": "",
                }
            ],
        )


def _start_mock_server(mock: MockAuretoneState) -> tuple[ThreadingHTTPServer, int]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, status: int, data: dict[str, Any]) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _send_static(self, rel: str) -> None:
            fp = (FRONTEND / rel).resolve()
            if not str(fp).startswith(str(FRONTEND.resolve())) or not fp.is_file():
                self.send_error(404)
                return
            ct = "application/octet-stream"
            if fp.suffix == ".html":
                ct = "text/html; charset=utf-8"
            elif fp.suffix == ".js":
                ct = "application/javascript; charset=utf-8"
            elif fp.suffix == ".css":
                ct = "text/css; charset=utf-8"
            elif fp.suffix == ".svg":
                ct = "image/svg+xml"
            elif fp.suffix == ".png":
                ct = "image/png"
            elif fp.suffix == ".ico":
                ct = "image/x-icon"
            elif fp.suffix == ".webmanifest":
                ct = "application/manifest+json"
            raw = fp.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            return json.loads(self.rfile.read(n).decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            if path == "/":
                self._send_static("index.html")
                return
            if path.startswith("/static/"):
                self._send_static(path[len("/static/") :])
                return
            if path in ("/favicon.ico", "/manifest.webmanifest"):
                self._send_static(path.lstrip("/"))
                return

            mock.requests.append(("GET", path, {k: v[0] for k, v in qs.items()}))

            if path == "/api/health":
                self._send_json(200, {"ok": True, "version": "0.7.8", "needs_setup": False, "hiro_available": True})
                return
            if path == "/api/auth/status":
                self._send_json(200, {"ok": True, "needs_setup": False, "authenticated": True, "user": mock.user})
                return
            if path == "/api/auth/me":
                self._send_json(200, {"ok": True, "user": mock.user})
                return
            if path == "/api/me/favorites":
                self._send_json(200, {"ok": True, "ids": []})
                return
            if path == "/api/me/history":
                self._send_json(200, {"ok": True, "items": []})
                return
            if path == "/api/library/stats":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "stats": {
                            "tracks": 2,
                            "artists": 2,
                            "albums": 2,
                            "total_bytes": 100_000_000,
                            "quality_tiers": {"HIRES": 1, "LOSSLESS": 1},
                            "storefronts": {"CN": 2},
                        },
                    },
                )
                return
            if path == "/api/library/albums":
                self._send_json(200, {"ok": True, "items": []})
                return
            if path == "/api/jobs/summary":
                self._send_json(200, {"ok": True, "summary": {"queued": 0, "running": 0}})
                return
            if path.startswith("/api/library/tracks/"):
                tid = unquote(path[len("/api/library/tracks/") :])
                trk = mock.tracks.get(tid)
                if not trk:
                    self._send_json(404, {"ok": False, "error": {"code": "not_found", "message": "曲目不存在"}})
                else:
                    self._send_json(200, {"ok": True, "track": trk})
                return
            if path == "/api/apple/discover":
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "storefront": "CN",
                        "category": qs.get("category", ["featured"])[0],
                        "playlists": [],
                        "albums": [],
                        "songs": [],
                    },
                )
                return
            if path == "/api/apple/search":
                q = qs.get("q", [""])[0]
                kind = qs.get("kind", ["songs"])[0]
                sf = qs.get("storefront", [""])[0] or "CN"
                delay = mock.search_delays.get(q, 0.0)
                if delay > 0:
                    time.sleep(delay)
                if kind == "playlists":
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "storefront": sf,
                            "items": [
                                {
                                    "id": f"pl-{q}",
                                    "name": f"{q} 精选歌单 ({sf})",
                                    "curator_name": "Apple Music",
                                    "is_apple_music": True,
                                    "description": f"{q} 歌单描述",
                                    "cover_url": "https://example.invalid/pl.jpg",
                                    "url": f"https://music.apple.com/{sf.lower()}/playlist/pl.u-{q}",
                                }
                            ],
                        },
                    )
                else:
                    is_owned = q == "owned-hit"
                    song = _make_catalog_song(
                        "901",
                        "七里香夏日晴天故事完整版" if is_owned else f"{q} (原版)",
                        "独立音乐人",
                        f"专辑-{sf}",
                        sf,
                        212000,
                        ["hi-res-lossless"] if is_owned else ["lossless"],
                    )
                    if is_owned:
                        song["in_library"] = True
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "storefront": sf,
                            "items": [song],
                        },
                    )
                return
            if path == "/api/playlist-imports":
                if mock.user["role"] != "admin":
                    self._send_json(403, {"ok": False, "error": {"code": "forbidden", "message": "无权访问"}})
                    return
                if mock.imports_list_poll_hook:
                    mock.imports_list_poll_hook()
                items = [mock.imports[iid] for iid in mock.import_order if iid in mock.imports]
                self._send_json(200, {"ok": True, "items": items})
                return
            if path.startswith("/api/playlist-imports/"):
                if mock.user["role"] != "admin":
                    self._send_json(403, {"ok": False, "error": {"code": "forbidden", "message": "无权访问"}})
                    return
                iid = unquote(path[len("/api/playlist-imports/") :])
                hook = mock.import_poll_hooks.get(iid)
                if hook:
                    hook()
                imp = mock.imports.get(iid)
                if not imp:
                    self._send_json(404, {"ok": False, "error": {"code": "not_found", "message": "导入任务不存在"}})
                    return
                self._send_json(200, {"ok": True, "import": imp, "items": mock.import_items[iid]})
                return
            if path == "/api/charts":
                now = int(time.time())
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "providers": [
                            {
                                "id": "netease",
                                "label": "网易云音乐",
                                "charts": [
                                    {
                                        "id": "19723756",
                                        "name": "飙升榜",
                                        "cover_url": "https://example.invalid/ne-top.jpg",
                                        "updated_at": now - 600,
                                    },
                                    {
                                        "id": "3779629",
                                        "name": "新歌榜",
                                        "cover_url": "",
                                        "updated_at": now - 600,
                                    },
                                    {
                                        "id": "empty-chart",
                                        "name": "测试空榜",
                                        "cover_url": "",
                                        "updated_at": now - 600,
                                    },
                                ],
                                "warning": "",
                            },
                            {
                                "id": "qq",
                                "label": "QQ 音乐",
                                "charts": []
                                if mock.fail_qq_charts
                                else [
                                    {
                                        "id": "62",
                                        "name": "飙升榜",
                                        "cover_url": "https://example.invalid/qq-top.jpg",
                                        "updated_at": now - 300,
                                    }
                                ],
                                "warning": "QQ 音乐榜单来源暂时响应异常，请稍后重试。" if mock.fail_qq_charts else "",
                            },
                        ],
                    },
                )
                return
            if path.startswith("/api/charts/"):
                parts = [unquote(p) for p in path[len("/api/charts/") :].split("/") if p]
                if len(parts) == 2:
                    provider, chart_id = parts
                    chook = mock.chart_poll_hooks.get((provider, chart_id))
                    if chook:
                        chook()
                    songs = mock.chart_songs.get((provider, chart_id), [])
                    names = {"19723756": "飙升榜", "62": "飙升榜", "3779629": "新歌榜", "empty-chart": "测试空榜"}
                    name = names.get(chart_id, "榜单")
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "chart": {
                                "id": chart_id,
                                "name": name,
                                "provider": provider,
                                "cover_url": "https://example.invalid/chart.jpg",
                                "updated_at": int(time.time()) - 600,
                            },
                            "import_id": mock.chart_import_ids.get((provider, chart_id)),
                            "songs": songs,
                            "warning": "",
                        },
                    )
                    return

            self._send_json(404, {"ok": False, "error": {"code": "not_found", "message": "未找到接口"}})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            body = self._read_json()
            mock.requests.append(("POST", path, body))

            if path == "/api/apple/parse-url":
                if mock.fail_writes:
                    self._send_json(502, {"ok": False, "error": {"code": "upstream", "message": "Apple 链接解析失败"}})
                    return
                url = str(body.get("url") or "")
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "kind": "playlist",
                        "resource_id": "pl.u-demo",
                        "storefront": "US",
                        "title": f"Apple 预览 ({url.rsplit('/', 1)[-1]})",
                        "subtitle": "Apple Music 歌单",
                        "cover_url": "https://example.invalid/am-pl.jpg",
                        "items": [
                            {**_make_catalog_song("951", "晴天", "周杰伦", "叶惠美", "US", 269000), "in_library": True},
                            {**_make_catalog_song("952", "七里香", "周杰伦", "七里香", "US", 299000), "in_library": False},
                        ],
                    },
                )
                return

            if path == "/api/playlist-imports":
                if mock.user["role"] != "admin":
                    self._send_json(403, {"ok": False, "error": {"code": "forbidden", "message": "仅管理员可导入"}})
                    return
                if mock.fail_writes:
                    self._send_json(502, {"ok": False, "error": {"code": "upstream", "message": "导入服务暂时不可用"}})
                    return
                if "url" in body:
                    url = body["url"]
                    if "unsupported" in url:
                        self._send_json(
                            400,
                            {"ok": False, "error": {"code": "unsupported_url", "message": "暂不支持这个歌单链接"}},
                        )
                        return
                    if "existing-added" in url:
                        imp = mock.imports["imp-ready"]
                        self._send_json(200, {"ok": True, "existing": True, "added": 3, "import": imp})
                        return
                    if "existing-none" in url:
                        imp = mock.imports["imp-ready"]
                        self._send_json(200, {"ok": True, "existing": True, "added": 0, "import": imp})
                        return
                    iid = "imp-matching"
                    imp = {
                        "id": iid,
                        "kind": "playlist",
                        "provider": "netease" if "163" in url else "qq",
                        "source_url": url,
                        "name": "匹配中歌单示例",
                        "cover_url": "https://example.invalid/match.jpg",
                        "status": "matching",
                        "warning": "",
                        "total": 3,
                        "processed": 1,
                        "counts": {},
                        "playlist_id": None,
                        "created_at": int(time.time()),
                        "updated_at": int(time.time()),
                        "eta_seconds": 120,
                    }
                    items = [
                        {
                            "position": 0,
                            "song": {
                                "title": "夜曲",
                                "artist": "周杰伦",
                                "artists": ["周杰伦"],
                                "album": "十一月的萧邦",
                                "duration_ms": 226000,
                                "cover_url": "",
                                "ref_id": "ne:m0",
                            },
                            "state": "matched",
                            "reason": "",
                            "track_id": None,
                            "match": _make_catalog_song("501", "夜曲", "周杰伦", "十一月的萧邦", "CN", 226000),
                            "candidates": [],
                            "error": "",
                        },
                        {
                            "position": 1,
                            "song": {
                                "title": "青花瓷",
                                "artist": "周杰伦",
                                "artists": ["周杰伦"],
                                "album": "我很忙",
                                "duration_ms": 239000,
                                "cover_url": "",
                                "ref_id": "ne:m1",
                            },
                            "state": "pending",
                            "reason": "",
                            "track_id": None,
                            "match": None,
                            "candidates": [],
                            "error": "",
                        },
                        {
                            "position": 2,
                            "song": {
                                "title": "东风破",
                                "artist": "周杰伦",
                                "artists": ["周杰伦"],
                                "album": "叶惠美",
                                "duration_ms": 313000,
                                "cover_url": "",
                                "ref_id": "ne:m2",
                            },
                            "state": "pending",
                            "reason": "",
                            "track_id": None,
                            "match": None,
                            "candidates": [],
                            "error": "",
                        },
                    ]
                    mock._add_import(imp, items)
                    self._send_json(200, {"ok": True, "import": imp})
                    return
                if "text" in body:
                    lines = [ln.strip() for ln in str(body["text"]).splitlines() if ln.strip()]
                    iid = "imp-text-new"
                    imp = {
                        "id": iid,
                        "kind": "text",
                        "provider": "text",
                        "source_url": "",
                        "name": body.get("name") or "手动粘贴歌单",
                        "cover_url": "",
                        "status": "ready",
                        "warning": "",
                        "total": len(lines),
                        "processed": len(lines),
                        "counts": {},
                        "playlist_id": None,
                        "created_at": int(time.time()),
                        "updated_at": int(time.time()),
                        "eta_seconds": 0,
                    }
                    items = [
                        {
                            "position": i,
                            "song": {
                                "title": ln.split("-")[0].strip(),
                                "artist": ln.split("-")[1].strip() if "-" in ln else "",
                                "artists": [],
                                "album": "",
                                "duration_ms": 0,
                                "cover_url": "",
                                "ref_id": f"txt:{i}",
                            },
                            "state": "matched",
                            "reason": "",
                            "track_id": None,
                            "match": _make_catalog_song(f"80{i}", ln.split("-")[0].strip(), "周杰伦", "专辑", "CN"),
                            "candidates": [],
                            "error": "",
                        }
                        for i, ln in enumerate(lines)
                    ]
                    mock._add_import(imp, items)
                    self._send_json(200, {"ok": True, "import": imp})
                    return

            if path.startswith("/api/playlist-imports/") and path.endswith("/confirm"):
                iid = unquote(path[len("/api/playlist-imports/") : -len("/confirm")])
                imp = mock.imports[iid]
                items = mock.import_items[iid]
                if "positions" in body and body["positions"] is not None:
                    positions = set(body["positions"])
                else:
                    positions = {it["position"] for it in items if it["state"] == "matched"}
                queued = 0
                for it in items:
                    if it["position"] in positions and it["state"] == "matched":
                        it["state"] = "queued"
                        queued += 1
                if queued > 0:
                    imp["status"] = "downloading"
                elif imp["status"] == "ready":
                    imp["status"] = "done"
                if body.get("create_playlist"):
                    imp["playlist_id"] = "pl-created-1"
                _recount(imp, items)
                self._send_json(
                    200,
                    {"ok": True, "queued": queued, "skipped": 0, "playlist_id": imp["playlist_id"], "import": imp},
                )
                return

            if path.startswith("/api/playlist-imports/") and path.endswith("/rematch"):
                iid = unquote(path[len("/api/playlist-imports/") : -len("/rematch")])
                imp = mock.imports[iid]
                items = mock.import_items[iid]
                for it in items:
                    if it["state"] in ("not_found", "failed"):
                        it["state"] = "pending"
                        it["error"] = ""
                imp["status"] = "matching"
                imp["eta_seconds"] = 30
                _recount(imp, items)
                self._send_json(200, {"ok": True, "import": imp})
                return

            if path.startswith("/api/charts/") and path.endswith("/download"):
                if mock.fail_writes:
                    self._send_json(502, {"ok": False, "error": {"code": "upstream", "message": "暂时无法提交"}})
                    return
                parts = [unquote(p) for p in path[len("/api/charts/") : -len("/download")].split("/") if p]
                provider, chart_id = parts[0], parts[1]
                ref_ids = set(body.get("ref_ids") or [])
                for s in mock.chart_songs.get((provider, chart_id), []):
                    if s["ref_id"] in ref_ids:
                        s["download_state"] = "pending" if mock.chart_poll_hooks.get((provider, chart_id)) else "queued"
                imp = mock.imports["imp-chart-ne"]
                mock.chart_import_ids[(provider, chart_id)] = imp["id"]
                self._send_json(200, {"ok": True, "import": imp})
                return

            self._send_json(404, {"ok": False, "error": {"code": "not_found", "message": "未找到接口"}})

        def do_PATCH(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            body = self._read_json()
            mock.requests.append(("PATCH", path, body))
            if path.startswith("/api/playlist-imports/") and "/items/" in path:
                if mock.fail_writes:
                    self._send_json(502, {"ok": False, "error": {"code": "upstream", "message": "暂时无法提交"}})
                    return
                rest = path[len("/api/playlist-imports/") :]
                iid_s, pos_s = rest.split("/items/", 1)
                iid = unquote(iid_s)
                pos = int(pos_s)
                imp = mock.imports[iid]
                items = mock.import_items[iid]
                item = next(it for it in items if it["position"] == pos)
                if "song" in body:
                    item["match"] = body["song"]
                    item["state"] = "matched"
                    item["reason"] = ""
                elif body.get("skip") is True:
                    item["state"] = "skipped"
                elif body.get("skip") is False:
                    item["state"] = "not_found"
                _recount(imp, items)
                self._send_json(200, {"ok": True, "import": imp, "item": item})
                return
            self._send_json(404, {"ok": False, "error": {"code": "not_found", "message": "未找到接口"}})

        def do_DELETE(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            mock.requests.append(("DELETE", path, None))
            if path.startswith("/api/playlist-imports/"):
                iid = unquote(path[len("/api/playlist-imports/") :])
                mock.imports.pop(iid, None)
                mock.import_items.pop(iid, None)
                mock.import_order = [x for x in mock.import_order if x != iid]
                self._send_json(200, {"ok": True})
                return
            self._send_json(404, {"ok": False, "error": {"code": "not_found", "message": "未找到接口"}})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _CDPBrowser:
    """Minimal headless Chrome CDP client with mandatory macOS mock-keychain flags."""

    def __init__(self) -> None:
        assert CHROME is not None
        self.debug_port = _free_port()
        self.user_dir = tempfile.mkdtemp(prefix="auretone-cdp-")
        self.proc = subprocess.Popen(
            [
                CHROME,
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--use-mock-keychain",
                "--password-store=basic",
                f"--user-data-dir={self.user_dir}",
                f"--remote-debugging-port={self.debug_port}",
                "--window-size=1280,900",
                "about:blank",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.ws_url = self._wait_for_ws()
        self._id = 0

    def _wait_for_ws(self) -> str:
        import urllib.request

        deadline = time.time() + 15.0
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.debug_port}/json/list", timeout=1) as resp:
                    targets = json.loads(resp.read().decode("utf-8"))
                    for t in targets:
                        if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                            return str(t["webSocketDebuggerUrl"])
            except Exception:
                time.sleep(0.15)
        raise RuntimeError("Headless Chrome CDP did not start in time")

    def close(self) -> None:
        try:
            self.proc.terminate()
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()
        shutil.rmtree(self.user_dir, ignore_errors=True)

    async def run(self, fn: Any) -> Any:
        import websockets

        async with websockets.connect(self.ws_url, max_size=20 * 1024 * 1024) as ws:
            async def send(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
                self._id += 1
                cid = self._id
                await ws.send(json.dumps({"id": cid, "method": method, "params": params or {}}))
                while True:
                    msg = json.loads(await ws.recv())
                    if msg.get("id") == cid:
                        if "error" in msg:
                            raise RuntimeError(f"CDP {method} failed: {msg['error']}")
                        return msg.get("result", {})

            async def eval_js(expr: str) -> Any:
                res = await send(
                    "Runtime.evaluate",
                    {"expression": expr, "awaitPromise": True, "returnByValue": True},
                )
                if "exceptionDetails" in res:
                    raise AssertionError(f"JS exception: {res['exceptionDetails']}")
                return res.get("result", {}).get("value")

            async def wait_for(predicate_js: str, timeout: float = 8.0) -> Any:
                deadline = time.time() + timeout
                while time.time() < deadline:
                    val = await eval_js(predicate_js)
                    if val:
                        return val
                    await asyncio.sleep(0.08)
                raise AssertionError(f"Timed out waiting for: {predicate_js}")

            await send("Page.enable")
            await send("Runtime.enable")
            return await fn(send, eval_js, wait_for)


@pytest.mark.skipif(CHROME is None, reason="Chrome/Chromium is not installed")
def test_admin_playlist_import_and_charts_e2e() -> None:
    mock = MockAuretoneState(role="admin", can_ondemand=True)
    srv, port = _start_mock_server(mock)
    browser = _CDPBrowser()
    try:
        async def scenario(send: Any, eval_js: Any, wait_for: Any) -> None:
            await send("Page.navigate", {"url": f"http://127.0.0.1:{port}/"})
            await wait_for("Boolean(document.getElementById('appShell') && !document.getElementById('appShell').classList.contains('hidden'))")
            await eval_js("document.querySelector('[data-view=\"discover\"]').click()")
            await wait_for("Boolean(document.getElementById('importTasksBar') && !document.getElementById('importTasksBar').classList.contains('hidden'))")

            # 1. Expand collapsed one-line import bar & open paused import (warning + XSS escape + https-only image check)
            await eval_js("document.getElementById('importTasksToggleBtn').click()")
            await wait_for("!document.getElementById('importTasksList').classList.contains('hidden')")
            await eval_js("document.querySelector('.import-task-pill[data-import-id=\"imp-paused\"]').click()")
            await wait_for("document.querySelector('.import-preview')?.dataset.importId === 'imp-paused'")
            paused_check = await eval_js("""(() => {
              const panel = document.querySelector('.import-preview');
              const warn = panel.querySelector('.import-warning')?.textContent || '';
              const title = panel.querySelector('.import-title-text')?.textContent || '';
              const imgs = Array.from(panel.querySelectorAll('img')).map(i => i.getAttribute('src'));
              return { warn, title, xss: Boolean(window.__xss), imgs };
            })()""")
            assert "自动暂停匹配" in paused_check["warn"]
            assert "<img src=x" in paused_check["title"]
            assert paused_check["xss"] is False
            assert all(src.startswith("https://") for src in paused_check["imgs"])

            # 2. Paste Netease share copy-paste -> creates matching import, partial confirm allowed, leaving stops polling
            await eval_js("""(() => {
              const inp = document.getElementById('urlInput');
              inp.value = '分享歌单《测试》https://music.163.com/playlist?id=556677 (@网易云音乐)';
              document.getElementById('parseUrlBtn').click();
            })()""")
            await wait_for("document.querySelector('.import-preview')?.dataset.importId === 'imp-matching'")
            matching_text = await eval_js("document.querySelector('.import-progress-text').textContent")
            assert "已匹配 1 / 3 首" in matching_text
            partial_btn = await eval_js("document.getElementById('importConfirmBtn').textContent")
            assert "先下载已匹配的 1 首" in partial_btn

            # Leave Discover -> stopView() must stop polling!
            await eval_js("document.querySelector('[data-view=\"home\"]').click()")
            await wait_for("document.querySelector('.page-title')?.textContent.includes('欢迎回来')")
            before_leave = len([r for r in mock.requests if r[0] == "GET" and r[1] == "/api/playlist-imports/imp-matching"])
            await asyncio.sleep(0.5)
            after_leave = len([r for r in mock.requests if r[0] == "GET" and r[1] == "/api/playlist-imports/imp-matching"])
            assert after_leave == before_leave

            # Come back to Discover -> active import is restored / reachable
            await eval_js("document.querySelector('[data-view=\"discover\"]').click()")
            await wait_for("document.querySelector('.import-preview')?.dataset.importId === 'imp-matching'")

            # 3. Open ready import -> verify filters, review expansion, candidate pick, manual search, skip/restore, confirm
            await eval_js("document.querySelector('.import-task-pill[data-import-id=\"imp-ready\"]').click()")
            await wait_for("document.querySelector('.import-preview')?.dataset.importId === 'imp-ready'")
            # Verify blocked non-https images in ready import are NOT rendered as <img>
            ready_imgs = await eval_js("Array.from(document.querySelectorAll('.import-preview img')).map(i => i.getAttribute('src'))")
            assert all(src.startswith("https://") for src in ready_imgs)
            assert not any("insecure" in src or "javascript:" in src for src in ready_imgs)

            # Switch to 需确认 tab -> auto-expands review item with album, duration, storefront, reason
            await eval_js("document.querySelector('[data-import-filter=\"review\"]').click()")
            await wait_for("Boolean(document.querySelector('.import-candidates'))")
            cand_text = await eval_js("document.querySelector('.import-candidates').textContent")
            assert "时长差 8 秒" in cand_text
            assert "费玉清经典金曲" in cand_text
            assert "台区" in cand_text
            await eval_js("document.querySelector('.import-candidates .import-cand-row button').click()")
            await wait_for("document.querySelector('[data-import-filter=\"matched\"]').textContent.includes('(3)')")

            # Switch to 没找到 -> skip -> restore -> manual search + pick
            await eval_js("document.querySelector('[data-import-filter=\"not_found\"]').click()")
            await wait_for("Boolean(document.querySelector('[data-act=\"skip\"]'))")
            await eval_js("document.querySelector('[data-act=\"skip\"]').click()")
            await wait_for("Boolean(document.querySelector('[data-import-filter=\"skipped\"]'))")
            await eval_js("document.querySelector('[data-import-filter=\"skipped\"]').click()")
            await wait_for("Boolean(document.querySelector('[data-act=\"restore\"]'))")
            await eval_js("document.querySelector('[data-act=\"restore\"]').click()")
            await wait_for("document.querySelector('[data-import-filter=\"not_found\"]').textContent.includes('(1)')")
            await eval_js("document.querySelector('[data-import-filter=\"not_found\"]').click()")
            await wait_for("Boolean(document.querySelector('[data-act=\"search\"]'))")
            await eval_js("document.querySelector('[data-act=\"search\"]').click()")
            await wait_for("Boolean(document.querySelector('[data-ms-go]'))")
            await eval_js("document.querySelector('[data-ms-go]').click()")
            await wait_for("Boolean(document.querySelector('.import-manual-results button'))")
            await eval_js("document.querySelector('.import-manual-results button').click()")
            await wait_for("document.querySelector('[data-import-filter=\"matched\"]').textContent.includes('(4)')")

            # Confirm download with edited playlist name -> transitions to downloading
            await eval_js("""(() => {
              const nameInp = document.getElementById('importPlaylistNameInput');
              nameInp.value = '我的深夜歌单';
              nameInp.dispatchEvent(new Event('input', { bubbles: true }));
              document.getElementById('importConfirmBtn').click();
            })()""")
            await wait_for("document.querySelector('.import-preview')?.dataset.importStatus === 'downloading'")
            confirm_reqs = [r for r in mock.requests if r[0] == "POST" and r[1] == "/api/playlist-imports/imp-ready/confirm"]
            assert confirm_reqs[-1][2]["create_playlist"] is True
            assert confirm_reqs[-1][2]["playlist_name"] == "我的深夜歌单"
            assert len(confirm_reqs[-1][2]["positions"]) == 4

            # 4. Open done import -> rematch + delete record
            await eval_js("document.querySelector('.import-task-pill[data-import-id=\"imp-done\"]').click()")
            await wait_for("document.querySelector('.import-preview')?.dataset.importStatus === 'done'")
            await eval_js("document.getElementById('importRematchBtn').click()")
            await wait_for("document.querySelector('.import-preview')?.dataset.importStatus === 'matching'")
            await eval_js("document.getElementById('importDeleteBtn').click()")
            await wait_for("Boolean(document.getElementById('importDeleteConfirmBtn'))")
            await eval_js("document.getElementById('importDeleteConfirmBtn').click()")
            await wait_for("!document.querySelector('.import-preview')")
            assert "imp-done" not in mock.imports

            # 5. Text song-list import via unified omnibox
            await eval_js("""(() => {
              const ta = document.getElementById('urlInput');
              ta.value = '晴天 - 周杰伦\\n稻香 - 周杰伦';
              ta.dispatchEvent(new Event('input', { bubbles: true }));
            })()""")
            await wait_for("!document.getElementById('discoverSongListBar').classList.contains('hidden')")
            await eval_js("""(() => {
              document.getElementById('textImportName').value = '通勤清单';
              document.getElementById('parseUrlBtn').click();
            })()""")
            await wait_for("document.querySelector('.import-preview')?.dataset.importId === 'imp-text-new'")

            # 6. External Charts: Netease chart, empty chart, QQ source error + retry, chart download + jump to review
            await eval_js("document.querySelector('#discoverSourceTabs [data-source=\"netease\"]').click()")
            await wait_for("Boolean(document.querySelector('#discoverChartChips [data-chart-id=\"19723756\"]'))")
            await eval_js("document.querySelector('#discoverChartChips [data-chart-id=\"19723756\"]').click()")
            await wait_for("document.querySelectorAll('.chart-song-row').length === 3")
            # Download single song
            await eval_js("document.querySelector('.chart-song-row[data-ref-id=\"ne:song:2\"] [data-act=\"dl\"]').click()")
            await wait_for("document.querySelector('.chart-song-row[data-ref-id=\"ne:song:2\"]').textContent.includes('已入队')")
            # Jump to review from chart
            await eval_js("document.querySelector('.chart-song-row[data-ref-id=\"ne:song:3\"] [data-act=\"review\"]').click()")
            await wait_for("document.querySelector('.import-preview')?.dataset.importId === 'imp-chart-ne' && Boolean(document.querySelector('.import-candidates'))")

            # Empty chart
            await eval_js("document.querySelector('#discoverChartChips [data-chart-id=\"empty-chart\"]').click()")
            await wait_for("document.getElementById('discoverBody').textContent.includes('该榜单暂时没有歌曲')")

            # QQ source error -> retry -> recovers
            await eval_js("document.querySelector('#discoverSourceTabs [data-source=\"qq\"]').click()")
            await wait_for("document.getElementById('discoverBody').textContent.includes('QQ 音乐榜单来源暂时响应异常')")
            mock.fail_qq_charts = False
            await eval_js("document.querySelector('#discoverBody .discover-warning button').click()")
            await wait_for("document.querySelectorAll('.chart-song-row').length === 1")

            # 7. Mobile 390px layout check: zero horizontal overflow & >= 44px touch targets
            await send(
                "Emulation.setDeviceMetricsOverride",
                {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True},
            )
            await eval_js("document.querySelector('#discoverSourceTabs [data-source=\"netease\"]').click()")
            await wait_for("Boolean(document.querySelector('#discoverChartChips [data-chart-id=\"19723756\"]'))")
            await eval_js("document.querySelector('#discoverChartChips [data-chart-id=\"19723756\"]').click()")
            await wait_for("document.querySelectorAll('.chart-song-row').length === 3")
            await eval_js("document.querySelector('.import-task-pill[data-import-id=\"imp-chart-ne\"]').click()")
            await wait_for("Boolean(document.querySelector('.import-preview'))")
            mobile_metrics = await eval_js("""(() => {
              const overflow = document.documentElement.scrollWidth - window.innerWidth;
              const btns = Array.from(document.querySelectorAll(
                '.discover-source-btn, .discover-chip, #importConfirmBtn, .chart-detail-actions .btn'
              )).filter(el => el.offsetParent !== null);
              const minBtnH = Math.min(...btns.map(el => Math.round(el.getBoundingClientRect().height)));
              return { overflow, minBtnH, btnCount: btns.length };
            })()""")
            assert mobile_metrics["overflow"] <= 0, f"Mobile horizontal overflow: {mobile_metrics}"
            assert mobile_metrics["btnCount"] >= 5
            assert mobile_metrics["minBtnH"] >= 44, f"Touch target too small: {mobile_metrics}"

        asyncio.run(browser.run(scenario))
    finally:
        browser.close()
        srv.shutdown()


@pytest.mark.skipif(CHROME is None, reason="Chrome/Chromium is not installed")
def test_member_permissions_only_browse_charts_and_play_library_tracks() -> None:
    mock = MockAuretoneState(role="member", can_ondemand=True)
    srv, port = _start_mock_server(mock)
    browser = _CDPBrowser()
    try:
        async def scenario(send: Any, eval_js: Any, wait_for: Any) -> None:
            await send("Page.navigate", {"url": f"http://127.0.0.1:{port}/"})
            await wait_for("Boolean(document.getElementById('appShell') && !document.getElementById('appShell').classList.contains('hidden'))")
            await eval_js("document.querySelector('[data-view=\"discover\"]').click()")
            await wait_for("Boolean(document.getElementById('discoverSourceTabs'))")

            # Member must NOT see text import button or import tasks bar, and must NOT request /api/playlist-imports
            assert await eval_js("document.getElementById('openTextImportBtn') === null")
            assert await eval_js("document.getElementById('importTasksBar') === null")
            assert not any(r[1].startswith("/api/playlist-imports") for r in mock.requests)

            # Switch to Netease chart -> sees songs, in_library play button works, NO checkboxes or download/review buttons
            await eval_js("document.querySelector('#discoverSourceTabs [data-source=\"netease\"]').click()")
            await wait_for("Boolean(document.querySelector('#discoverChartChips [data-chart-id=\"19723756\"]'))")
            await eval_js("document.querySelector('#discoverChartChips [data-chart-id=\"19723756\"]').click()")
            await wait_for("document.querySelectorAll('.chart-song-row').length === 3")

            member_ui = await eval_js("""(() => {
              const hub = document.getElementById('discoverHub');
              return {
                checkboxes: hub.querySelectorAll('input[type="checkbox"]').length,
                dlBtns: hub.querySelectorAll('[data-act="dl"], [data-act="review"], [data-chart-act]').length,
                playBtns: hub.querySelectorAll('.chart-song-row [data-act="play"]').length,
                ownedPills: Array.from(hub.querySelectorAll('.chart-song-row .pill.ok')).map(e => e.textContent),
              };
            })()""")
            assert member_ui["checkboxes"] == 0
            assert member_ui["dlBtns"] == 0
            assert member_ui["playBtns"] == 1
            assert member_ui["ownedPills"] == ["已在库"]

            # Clicking play on in-library song fetches /api/library/tracks/trk-1
            await eval_js("document.querySelector('.chart-song-row [data-act=\"play\"]').click()")
            await wait_for("document.getElementById('playerTitle').textContent === '晴天'")
            assert any(r[0] == "GET" and r[1] == "/api/library/tracks/trk-1" for r in mock.requests)

            # Pasting Netease URL as member shows permission notice without calling POST /api/playlist-imports
            await eval_js("""(() => {
              document.getElementById('urlInput').value = 'https://music.163.com/playlist?id=12345';
              document.getElementById('parseUrlBtn').click();
            })()""")
            await wait_for("document.getElementById('urlPreviewBox').textContent.includes('仅管理员')")
            assert not any(r[1].startswith("/api/playlist-imports") for r in mock.requests)

        asyncio.run(browser.run(scenario))
    finally:
        browser.close()
        srv.shutdown()


@pytest.mark.skipif(CHROME is None, reason="Chrome/Chromium is not installed")
def test_review_fixes_incremental_poll_playlist_only_chart_poll_import_id_and_existing() -> None:
    """Verify all 5 review fixes & SPEC Section 10 updates in real headless Chrome."""
    mock = MockAuretoneState(role="admin", can_ondemand=True)
    mock.fail_qq_charts = False
    now = int(time.time())

    # Import A: live matching import with unchanged row, pending->matched row, review row, and not_found row
    live_imp = {
        "id": "imp-live-diff",
        "kind": "playlist",
        "provider": "netease",
        "source_url": "https://music.163.com/playlist?id=99001",
        "name": "增量轮询测试歌单",
        "cover_url": "",
        "status": "matching",
        "warning": "",
        "total": 4,
        "processed": 3,
        "counts": {},
        "playlist_id": None,
        "created_at": now - 60,
        "updated_at": now - 5,
        "eta_seconds": 60,
    }
    live_items = [
        {
            "position": 0,
            "song": {"title": "保持不变的歌", "artist": "周杰伦", "artists": ["周杰伦"], "album": "叶惠美", "duration_ms": 240000, "cover_url": "", "ref_id": "ne:d0"},
            "state": "matched",
            "reason": "",
            "track_id": None,
            "match": _make_catalog_song("601", "保持不变的歌", "周杰伦", "叶惠美", "CN", 240000),
            "candidates": [],
            "error": "",
        },
        {
            "position": 1,
            "song": {"title": "即将匹配完成的歌", "artist": "陈奕迅", "artists": ["陈奕迅"], "album": "U87", "duration_ms": 250000, "cover_url": "", "ref_id": "ne:d1"},
            "state": "pending",
            "reason": "",
            "track_id": None,
            "match": None,
            "candidates": [],
            "error": "",
        },
        {
            "position": 2,
            "song": {"title": "展开候选不重建的歌", "artist": "费玉清", "artists": ["费玉清"], "album": "梦驼铃", "duration_ms": 225000, "cover_url": "", "ref_id": "ne:d2"},
            "state": "review",
            "reason": "时长差 8 秒",
            "track_id": None,
            "match": None,
            "candidates": [_make_catalog_song("603", "一剪梅", "费玉清", "经典金曲", "TW", 233000)],
            "error": "",
        },
        {
            "position": 3,
            "song": {"title": "手动搜索保活的歌", "artist": "独立歌手", "artists": ["独立歌手"], "album": "单曲", "duration_ms": 200000, "cover_url": "", "ref_id": "ne:d3"},
            "state": "not_found",
            "reason": "未找到",
            "track_id": None,
            "match": None,
            "candidates": [],
            "error": "",
        },
    ]
    mock._add_import(live_imp, live_items)

    poll_calls = {"imp": 0, "chart": 0}

    def on_live_imp_poll() -> None:
        poll_calls["imp"] += 1
        if poll_calls["imp"] == 2:
            # Transition ONLY position 1 from pending -> matched on the first background poll
            live_items[1]["state"] = "matched"
            live_items[1]["match"] = _make_catalog_song("602", "即将匹配完成的歌", "陈奕迅", "U87", "CN", 250000)
            live_imp["status"] = "ready"
            live_imp["eta_seconds"] = 0
            _recount(live_imp, live_items)

    mock.import_poll_hooks["imp-live-diff"] = on_live_imp_poll

    # Import B: all songs already in_library (0 matched, playlist_id=None) -> playlist-only confirm
    all_in_lib_imp = {
        "id": "imp-all-owned",
        "kind": "playlist",
        "provider": "netease",
        "source_url": "https://music.163.com/playlist?id=99002",
        "name": "全在库歌单",
        "cover_url": "",
        "status": "ready",
        "warning": "",
        "total": 2,
        "processed": 2,
        "counts": {},
        "playlist_id": None,
        "created_at": now - 90,
        "updated_at": now - 10,
        "eta_seconds": 0,
    }
    all_in_lib_items = [
        {
            "position": 0,
            "song": {"title": "晴天", "artist": "周杰伦", "artists": ["周杰伦"], "album": "叶惠美", "duration_ms": 269000, "cover_url": "", "ref_id": "ne:o0"},
            "state": "in_library",
            "reason": "",
            "track_id": "trk-1",
            "match": _make_catalog_song("701", "晴天", "周杰伦", "叶惠美", "CN", 269000),
            "candidates": [],
            "error": "",
        },
        {
            "position": 1,
            "song": {"title": "富士山下", "artist": "陈奕迅", "artists": ["陈奕迅"], "album": "What's Going On...?", "duration_ms": 259000, "cover_url": "", "ref_id": "ne:o1"},
            "state": "in_library",
            "reason": "",
            "track_id": "trk-2",
            "match": _make_catalog_song("702", "富士山下", "陈奕迅", "What's Going On...?", "CN", 259000),
            "candidates": [],
            "error": "",
        },
    ]
    mock._add_import(all_in_lib_imp, all_in_lib_items)

    # Add a 4th downloadable song on Netease chart 19723756 so we can keep it checked while polling song 2
    mock.chart_songs[("netease", "19723756")].append(
        {
            "rank": 4,
            "title": "红豆",
            "artist": "王菲",
            "artists": ["王菲"],
            "album": "唱游",
            "duration_ms": 255000,
            "cover_url": "",
            "ref_id": "ne:song:4",
            "in_library": False,
            "track_id": None,
            "download_state": "",
        }
    )

    def on_chart_poll() -> None:
        songs = mock.chart_songs[("netease", "19723756")]
        s2 = next(s for s in songs if s["ref_id"] == "ne:song:2")
        if s2["download_state"] == "pending":
            poll_calls["chart"] += 1
            if poll_calls["chart"] >= 2:
                # Transition pending -> downloaded on background chart poll
                s2["download_state"] = "downloaded"

    mock.chart_poll_hooks[("netease", "19723756")] = on_chart_poll

    srv, port = _start_mock_server(mock)
    browser = _CDPBrowser()
    try:
        async def scenario(send: Any, eval_js: Any, wait_for: Any) -> None:
            await send("Page.navigate", {"url": f"http://127.0.0.1:{port}/"})
            await wait_for("Boolean(document.getElementById('appShell') && !document.getElementById('appShell').classList.contains('hidden'))")
            await eval_js("document.querySelector('[data-view=\"discover\"]').click()")
            await wait_for("Boolean(document.querySelector('.import-task-pill[data-import-id=\"imp-live-diff\"]'))")

            # --- Fix 1: Per-position incremental update preserves DOM nodes, expanded candidates, & manual search results ---
            await eval_js("document.querySelector('.import-task-pill[data-import-id=\"imp-live-diff\"]').click()")
            await wait_for("document.querySelectorAll('.import-item').length === 4")

            # Expand candidates on pos 2, open manual search & run search on pos 3, then blur input (mobile tap scenario)
            await eval_js("document.querySelector('.import-item[data-position=\"2\"] [data-act=\"toggle-review\"]').click()")
            await wait_for("Boolean(document.querySelector('.import-item[data-position=\"2\"] .import-candidates'))")
            await eval_js("document.querySelector('.import-item[data-position=\"3\"] [data-act=\"search\"]').click()")
            await wait_for("Boolean(document.querySelector('.import-item[data-position=\"3\"] [data-ms-go]'))")
            await eval_js("document.querySelector('.import-item[data-position=\"3\"] [data-ms-go]').click()")
            await wait_for("Boolean(document.querySelector('.import-item[data-position=\"3\"] .import-manual-results .import-cand-row'))")
            # Blur input so focus is NOT inside the manual search input, and tag DOM nodes with markers
            await eval_js("""(() => {
              document.activeElement?.blur();
              document.querySelector('.import-item[data-position="0"]').__marker = 'keep0';
              document.querySelector('.import-item[data-position="2"]').__marker = 'keep2';
              document.querySelector('.import-item[data-position="3"]').__marker = 'keep3';
            })()""")

            # Wait for the 3.5s poll to fire and transition pos 1 from pending -> matched
            await wait_for("document.querySelector('.import-item[data-position=\"1\"]')?.dataset.itemState === 'matched'", timeout=8.0)
            diff_check = await eval_js("""(() => {
              const r0 = document.querySelector('.import-item[data-position="0"]');
              const r2 = document.querySelector('.import-item[data-position="2"]');
              const r3 = document.querySelector('.import-item[data-position="3"]');
              return {
                m0: r0?.__marker,
                m2: r2?.__marker,
                m3: r3?.__marker,
                candStillOpen: Boolean(r2?.querySelector('.import-candidates')),
                manualResultsCount: r3?.querySelectorAll('.import-manual-results .import-cand-row').length || 0,
              };
            })()""")
            assert diff_check["m0"] == "keep0"
            assert diff_check["m2"] == "keep2"
            assert diff_check["m3"] == "keep3"
            assert diff_check["candStillOpen"] is True
            assert diff_check["manualResultsCount"] >= 1

            # --- Fix 2: All-in-library import allows creating playlist with positions: [] ---
            await eval_js("document.querySelector('.import-task-pill[data-import-id=\"imp-all-owned\"]').click()")
            await wait_for("document.querySelector('.import-preview')?.dataset.importId === 'imp-all-owned'")
            btn_on = await eval_js("""(() => {
              const b = document.getElementById('importConfirmBtn');
              return { disabled: b.disabled, text: b.textContent };
            })()""")
            assert btn_on["disabled"] is False
            assert btn_on["text"] == "用已有的 2 首建歌单"

            # Unchecking create playlist disables the button; rechecking enables it
            await eval_js("document.getElementById('importCreatePlaylistCheck').click()")
            assert await eval_js("document.getElementById('importConfirmBtn').disabled === true")
            await eval_js("document.getElementById('importCreatePlaylistCheck').click()")
            assert await eval_js("document.getElementById('importConfirmBtn').disabled === false")

            await eval_js("document.getElementById('importConfirmBtn').click()")
            await wait_for("Boolean(document.querySelector('[data-import-playlist-pill]:not(.hidden)'))")
            confirm_reqs = [r for r in mock.requests if r[0] == "POST" and r[1] == "/api/playlist-imports/imp-all-owned/confirm"]
            assert confirm_reqs[-1][2]["positions"] == []
            assert confirm_reqs[-1][2]["create_playlist"] is True
            assert await eval_js("document.getElementById('importConfirmBtn').disabled === true")

            # --- Fix 5: Existing playlist re-import notices (added > 0 vs added == 0) ---
            await eval_js("""(() => {
              document.getElementById('urlInput').value = 'https://music.163.com/playlist?id=existing-added';
              document.getElementById('parseUrlBtn').click();
            })()""")
            await wait_for("document.getElementById('toastStack').textContent.includes('歌单已更新，新增 3 首')")

            await eval_js("""(() => {
              document.getElementById('urlInput').value = 'https://music.163.com/playlist?id=existing-none';
              document.getElementById('parseUrlBtn').click();
            })()""")
            await wait_for("document.getElementById('toastStack').textContent.includes('没有新增歌曲')")

            # Close preview before testing charts
            await eval_js("document.getElementById('importCloseBtn').click()")

            # --- Fix 4: Chart "去确认" uses API import_id only (no guessing fallback) ---
            await eval_js("document.querySelector('#discoverSourceTabs [data-source=\"netease\"]').click()")
            await wait_for("document.querySelectorAll('.chart-song-row').length === 4")

            # Switch to 新歌榜 (3779629) which has review song + import_id: null -> must NOT guess imp-chart-ne
            await eval_js("document.querySelector('#discoverChartChips [data-chart-id=\"3779629\"]').click()")
            await wait_for("document.querySelectorAll('.chart-song-row').length === 1")
            new_chart_check = await eval_js("""(() => {
              const row = document.querySelector('.chart-song-row[data-ref-id="ne:new:1"]');
              return {
                reviewBtns: row.querySelectorAll('[data-act="review"]').length,
                disabledBtns: Array.from(row.querySelectorAll('button:disabled')).map(b => b.textContent),
                bannerVisible: Boolean(document.querySelector('.chart-import-banner')),
              };
            })()""")
            assert new_chart_check["reviewBtns"] == 0
            assert "需确认" in new_chart_check["disabledBtns"]
            assert new_chart_check["bannerVisible"] is False

            # Switch back to 飙升榜 (19723756, import_id: "imp-chart-ne"): clicking 去确认 opens imp-chart-ne WITHOUT calling GET /api/playlist-imports
            await eval_js("document.querySelector('#discoverChartChips [data-chart-id=\"19723756\"]').click()")
            await wait_for("document.querySelectorAll('.chart-song-row').length === 4")
            imports_list_before = len([r for r in mock.requests if r[0] == "GET" and r[1] == "/api/playlist-imports"])
            await eval_js("document.querySelector('.chart-song-row[data-ref-id=\"ne:song:3\"] [data-act=\"review\"]').click()")
            await wait_for("document.querySelector('.import-preview')?.dataset.importId === 'imp-chart-ne'")
            imports_list_after = len([r for r in mock.requests if r[0] == "GET" and r[1] == "/api/playlist-imports"])
            assert imports_list_after == imports_list_before

            # --- Fix 3: Chart status polling (>= 5s), per-row diff update, preserved checkboxes ---
            # Check song 4 and stamp DOM markers on song 1 and song 4
            await eval_js("""(() => {
              const r1 = document.querySelector('.chart-song-row[data-ref-id="ne:song:1"]');
              const r4 = document.querySelector('.chart-song-row[data-ref-id="ne:song:4"]');
              r1.__marker = 'c1';
              r4.__marker = 'c4';
              r4.querySelector('input[type="checkbox"]').click();
            })()""")
            assert await eval_js("document.querySelector('[data-chart-act=\"dl-selected\"]').textContent === '下载已选 (1)'")

            # Download song 2 -> enters pending ("匹配中"), triggers 5.5s chart poll -> transitions to "已下载"
            await eval_js("document.querySelector('.chart-song-row[data-ref-id=\"ne:song:2\"] [data-act=\"dl\"]').click()")
            await wait_for("document.querySelector('.chart-song-row[data-ref-id=\"ne:song:2\"]').textContent.includes('匹配中')")
            await wait_for("document.querySelector('.chart-song-row[data-ref-id=\"ne:song:2\"]').textContent.includes('已下载')", timeout=10.0)

            chart_diff_check = await eval_js("""(() => {
              const r1 = document.querySelector('.chart-song-row[data-ref-id="ne:song:1"]');
              const r4 = document.querySelector('.chart-song-row[data-ref-id="ne:song:4"]');
              return {
                m1: r1?.__marker,
                m4: r4?.__marker,
                r4Checked: Boolean(r4?.querySelector('input[type="checkbox"]')?.checked),
                selBtn: document.querySelector('[data-chart-act="dl-selected"]')?.textContent,
              };
            })()""")
            assert chart_diff_check["m1"] == "c1"
            assert chart_diff_check["m4"] == "c4"
            assert chart_diff_check["r4Checked"] is True
            assert chart_diff_check["selBtn"] == "下载已选 (1)"

        asyncio.run(browser.run(scenario))
    finally:
        browser.close()
        srv.shutdown()


@pytest.mark.skipif(CHROME is None, reason="Chrome/Chromium is not installed")
def test_buttons_can_be_pressed_again_after_a_failed_request() -> None:
    mock = MockAuretoneState(role="admin", can_ondemand=True)
    mock.fail_writes = True
    srv, port = _start_mock_server(mock)
    browser = _CDPBrowser()

    def press(button: str) -> str:
        """Click and read the state in one step: the failed answer may be back before a second call."""
        return f"(() => {{ const b = {button}; b.click(); return b.disabled; }})()"

    try:
        async def scenario(send: Any, eval_js: Any, wait_for: Any) -> None:
            await send("Page.navigate", {"url": f"http://127.0.0.1:{port}/"})
            await wait_for("Boolean(document.getElementById('appShell') && !document.getElementById('appShell').classList.contains('hidden'))")
            await eval_js("document.querySelector('[data-view=\"discover\"]').click()")
            await wait_for("Boolean(document.querySelector('[data-source=\"netease\"]'))")
            await eval_js("document.querySelector('[data-source=\"netease\"]').click()")
            single = "document.querySelector('.chart-song-row [data-act=\"dl\"]')"
            whole = "document.querySelector('[data-chart-act=\"dl-all\"]')"
            await wait_for(f"Boolean({single})")
            for button, label in ((single, "下载"), (whole, "整榜下载")):
                assert await eval_js(press(button))
                await wait_for(f"!{button}.disabled && {button}.textContent.startsWith('{label}')")

            await wait_for("Boolean(document.querySelector('.import-task-pill'))")
            await eval_js("document.querySelector('.import-task-pill').click()")
            skip = "document.querySelector('.import-item [data-act=\"skip\"]')"
            await wait_for(f"Boolean({skip})")
            assert await eval_js(press(skip))
            await wait_for(f"!{skip}.disabled")

        asyncio.run(browser.run(scenario))
    finally:
        browser.close()
        srv.shutdown()



@pytest.mark.skipif(CHROME is None, reason="Chrome/Chromium is not installed")
def test_omnibox_classification_keyboard_ime_and_failure_retry() -> None:
    """Verify omnibox 3-mode detection, IME/songlist Enter rules, 1000/1001 limit, and failure retention + retry."""
    mock = MockAuretoneState(role="admin", can_ondemand=True)
    srv, port = _start_mock_server(mock)
    browser = _CDPBrowser()
    try:
        async def scenario(send: Any, eval_js: Any, wait_for: Any) -> None:
            await send("Page.navigate", {"url": f"http://127.0.0.1:{port}/"})
            await wait_for("Boolean(document.getElementById('appShell') && !document.getElementById('appShell').classList.contains('hidden'))")
            await eval_js("document.querySelector('[data-view=\"discover\"]').click()")
            await wait_for("Boolean(document.getElementById('urlInput'))")

            # Verify streamlined header, nav label, borderless hub, and ARIA roles
            chrome_check = await eval_js("""(() => {
              const title = document.querySelector('.page-title')?.textContent?.trim();
              const sub = document.querySelector('.page-sub');
              const nav = document.querySelector('.nav-item[data-view="discover"]')?.textContent?.trim();
              const hub = document.getElementById('discoverHub');
              const hint = document.getElementById('discoverAppleHint');
              const srcRole = document.querySelector('#discoverSourceTabs [data-source="apple"]')?.getAttribute('role');
              const srcSel = document.querySelector('#discoverSourceTabs [data-source="apple"]')?.getAttribute('aria-selected');
              const catRole = document.querySelector('#discoverChips [data-cat="featured"]')?.getAttribute('role');
              const catSel = document.querySelector('#discoverChips [data-cat="featured"]')?.getAttribute('aria-selected');
              const btnLive = document.getElementById('parseUrlBtn')?.getAttribute('aria-live');
              const hintLive = document.getElementById('discoverInputHint')?.getAttribute('aria-live');
              return {
                title,
                hasSub: Boolean(sub),
                nav,
                hubHasCard: hub.classList.contains('card'),
                hubLabel: hub.getAttribute('aria-label'),
                hasOldHint: Boolean(hint),
                srcRole,
                srcSel,
                catRole,
                catSel,
                btnLive,
                hintLive,
              };
            })()""")
            assert chrome_check["title"] == "发现"
            assert chrome_check["hasSub"] is False
            assert chrome_check["nav"] == "✦发现"
            assert chrome_check["hubHasCard"] is False
            assert chrome_check["hubLabel"] == "榜单与精选"
            assert chrome_check["hasOldHint"] is False
            assert chrome_check["srcRole"] == "tab" and chrome_check["srcSel"] == "true"
            assert chrome_check["catRole"] == "tab" and chrome_check["catSel"] == "true"
            assert chrome_check["btnLive"] == "polite"
            assert chrome_check["hintLive"] == "polite"

            async def set_input(val: str) -> dict[str, Any]:
                return await eval_js(
                    f"""(() => {{
                      const ta = document.getElementById('urlInput');
                      ta.value = {json.dumps(val)};
                      ta.dispatchEvent(new Event('input', {{ bubbles: true }}));
                      const btn = document.getElementById('parseUrlBtn');
                      const hint = document.getElementById('discoverInputHint');
                      const bar = document.getElementById('discoverSongListBar');
                      const cnt = document.getElementById('textImportCount');
                      return {{
                        btnText: btn.textContent,
                        btnDisabled: btn.disabled,
                        enterKeyHint: ta.getAttribute('enterkeyhint'),
                        hintHidden: hint.classList.contains('hidden'),
                        hintText: hint.textContent,
                        listBarHidden: bar.classList.contains('hidden'),
                        countText: cnt.textContent,
                      }};
                    }})()"""
                )

            # 1. Single-line query & single song with trailing blank lines -> search mode
            s1 = await set_input("晴天 - 周杰伦")
            assert s1["btnText"] == "搜索" and s1["enterKeyHint"] == "search" and s1["listBarHidden"] and s1["hintHidden"]
            s2 = await set_input("晴天 - 周杰伦\n\n  ")
            assert s2["btnText"] == "搜索" and s2["listBarHidden"] and s2["hintHidden"]

            # 2. Multi-line Netease share copy, QQ link, Apple link -> link mode with honest hint
            ne = await set_input("分享歌单《深夜》\nhttps://music.163.com/playlist?id=12345\n(@网易云音乐)")
            assert ne["btnText"] == "导入" and ne["enterKeyHint"] == "go" and ne["listBarHidden"]
            assert not ne["hintHidden"] and "网易云" in ne["hintText"] and "确认后才下载" in ne["hintText"]

            qq = await set_input("分享QQ歌单 https://i.y.qq.com/n2/m/share/details/taoge.html?id=9988")
            assert qq["btnText"] == "导入" and not qq["hintHidden"] and "QQ" in qq["hintText"]

            am = await set_input("https://music.apple.com/us/playlist/pl.u-123")
            assert am["btnText"] == "导入" and not am["hintHidden"] and "预览" in am["hintText"]

            # 3. Song list with blank lines, 1000 lines (ok), 1001 lines (over limit + disabled), cancel clears
            sl = await set_input("晴天 - 周杰伦\n\n稻香 - 周杰伦\n")
            assert sl["btnText"] == "导入" and sl["enterKeyHint"] == "enter" and not sl["listBarHidden"]
            assert sl["countText"] == "已输入 2 / 1000 首" and sl["btnDisabled"] is False

            sl_1000 = await set_input("\n".join(f"歌{i} - 歌手" for i in range(1000)))
            assert sl_1000["countText"] == "已输入 1000 / 1000 首" and sl_1000["btnDisabled"] is False

            sl_1001 = await set_input("\n".join(f"歌{i} - 歌手" for i in range(1001)))
            assert "1001 / 1000" in sl_1001["countText"] and "已超出上限" in sl_1001["countText"]
            assert sl_1001["btnDisabled"] is True

            await eval_js("document.getElementById('textImportCancelBtn').click()")
            assert await eval_js("document.getElementById('urlInput').value === '' && document.getElementById('discoverSongListBar').classList.contains('hidden')")

            # 4. IME composition Enter must NOT trigger submit
            await set_input("周杰伦")
            searches_before = len([r for r in mock.requests if r[1] == "/api/apple/search"])
            ime_res = await eval_js("""(() => {
              const ta = document.getElementById('urlInput');
              const e1 = new KeyboardEvent('keydown', { key: 'Enter', isComposing: true, bubbles: true, cancelable: true });
              ta.dispatchEvent(e1);
              ta.dispatchEvent(new Event('compositionstart', { bubbles: true }));
              const e2 = new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true });
              ta.dispatchEvent(e2);
              ta.dispatchEvent(new Event('compositionend', { bubbles: true }));
              return { p1: e1.defaultPrevented, p2: e2.defaultPrevented };
            })()""")
            assert ime_res["p1"] is False and ime_res["p2"] is False
            await asyncio.sleep(0.15)
            assert len([r for r in mock.requests if r[1] == "/api/apple/search"]) == searches_before

            # 5. Enter in song-list mode inserts newline (does NOT preventDefault or submit)
            await set_input("晴天 - 周杰伦\n稻香 - 周杰伦")
            imports_before = len([r for r in mock.requests if r[0] == "POST" and r[1] == "/api/playlist-imports"])
            sl_enter_prevented = await eval_js("""(() => {
              const ta = document.getElementById('urlInput');
              const e = new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true });
              ta.dispatchEvent(e);
              return e.defaultPrevented;
            })()""")
            assert sl_enter_prevented is False
            await asyncio.sleep(0.15)
            assert len([r for r in mock.requests if r[0] == "POST" and r[1] == "/api/playlist-imports"]) == imports_before

            # 6. Request failure keeps pasted content & playlist name and lets user retry; success clears box
            mock.fail_writes = True
            await eval_js("document.getElementById('textImportName').value = '失败重试歌单'")
            await eval_js("document.getElementById('parseUrlBtn').click()")
            await wait_for("document.getElementById('urlPreviewBox').textContent.includes('导入服务暂时不可用')")
            after_fail = await eval_js("""(() => ({
              val: document.getElementById('urlInput').value,
              name: document.getElementById('textImportName').value,
              disabled: document.getElementById('parseUrlBtn').disabled,
            }))()""")
            assert after_fail["val"] == "晴天 - 周杰伦\n稻香 - 周杰伦"
            assert after_fail["name"] == "失败重试歌单"
            assert after_fail["disabled"] is False

            # Retry succeeds -> opens preview & clears input + playlist name
            mock.fail_writes = False
            await eval_js("document.getElementById('parseUrlBtn').click()")
            await wait_for("document.querySelector('.import-preview')?.dataset.importId === 'imp-text-new'")
            after_ok = await eval_js("""(() => ({
              val: document.getElementById('urlInput').value,
              name: document.getElementById('textImportName').value,
              btnText: document.getElementById('parseUrlBtn').textContent,
            }))()""")
            assert after_ok["val"] == ""
            assert after_ok["name"] == ""
            assert after_ok["btnText"] == "搜索"

            # Also verify URL paste failure retains URL and retries cleanly
            mock.fail_writes = True
            await set_input("https://music.163.com/playlist?id=998877")
            await eval_js("document.getElementById('parseUrlBtn').click()")
            await wait_for("document.getElementById('urlPreviewBox').textContent.includes('导入服务暂时不可用')")
            assert await eval_js("document.getElementById('urlInput').value === 'https://music.163.com/playlist?id=998877' && !document.getElementById('parseUrlBtn').disabled")
            mock.fail_writes = False
            await eval_js("document.getElementById('parseUrlBtn').click()")
            await wait_for("document.querySelector('.import-preview')?.dataset.importId === 'imp-matching'")
            assert await eval_js("document.getElementById('urlInput').value === ''")

        asyncio.run(browser.run(scenario))
    finally:
        browser.close()
        srv.shutdown()


@pytest.mark.skipif(CHROME is None, reason="Chrome/Chromium is not installed")
def test_omnibox_search_controls_race_and_preview_precedence() -> None:
    """Verify contextual search filters, re-search on change, fast search race, and preview/results precedence."""
    mock = MockAuretoneState(role="admin", can_ondemand=True)
    mock.search_delays = {"slow-first": 0.35}
    srv, port = _start_mock_server(mock)
    browser = _CDPBrowser()
    try:
        async def scenario(send: Any, eval_js: Any, wait_for: Any) -> None:
            await send("Page.navigate", {"url": f"http://127.0.0.1:{port}/"})
            await wait_for("Boolean(document.getElementById('appShell') && !document.getElementById('appShell').classList.contains('hidden'))")
            await eval_js("document.querySelector('[data-view=\"discover\"]').click()")
            await wait_for("Boolean(document.getElementById('importTasksBar') && !document.getElementById('importTasksBar').classList.contains('hidden'))")

            # Before searching: kind & storefront selects must NOT be visible
            hidden_before = await eval_js("""(() => ({
              kindVisible: document.getElementById('appleKindSelect').offsetParent !== null,
              sfVisible: document.getElementById('appleSfSelect').offsetParent !== null,
            }))()""")
            assert hidden_before["kindVisible"] is False
            assert hidden_before["sfVisible"] is False

            # Open an import preview first
            await eval_js("document.getElementById('importTasksToggleBtn').click()")
            await wait_for("!document.getElementById('importTasksList').classList.contains('hidden')")
            await eval_js("document.querySelector('.import-task-pill[data-import-id=\"imp-ready\"]').click()")
            await wait_for("document.querySelector('.import-preview')?.dataset.importId === 'imp-ready'")

            # Search from omnibox -> closes open preview, keeps import records, shows search filters
            await eval_js("""(() => {
              const ta = document.getElementById('urlInput');
              ta.value = '周杰伦';
              ta.dispatchEvent(new Event('input', { bubbles: true }));
              ta.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true, cancelable: true }));
            })()""")
            await wait_for("document.getElementById('appleSearchResults').textContent.includes('周杰伦 (原版)')")
            after_search = await eval_js("""(() => ({
              hasPreview: Boolean(document.querySelector('.import-preview')),
              hasImportBar: !document.getElementById('importTasksBar').classList.contains('hidden'),
              kindVisible: document.getElementById('appleKindSelect').offsetParent !== null,
              sfVisible: document.getElementById('appleSfSelect').offsetParent !== null,
            }))()""")
            assert after_search["hasPreview"] is False
            assert after_search["hasImportBar"] is True
            assert after_search["kindVisible"] is True
            assert after_search["sfVisible"] is True
            assert "imp-ready" in mock.imports

            # Changing kind to playlists automatically re-searches
            await eval_js("""(() => {
              const sel = document.getElementById('appleKindSelect');
              sel.value = 'playlists';
              sel.dispatchEvent(new Event('change', { bubbles: true }));
            })()""")
            await wait_for("document.getElementById('appleSearchResults').textContent.includes('周杰伦 精选歌单 (CN)')")

            # Changing storefront to TW automatically re-searches
            await eval_js("""(() => {
              const sel = document.getElementById('appleSfSelect');
              sel.value = 'TW';
              sel.dispatchEvent(new Event('change', { bubbles: true }));
            })()""")
            await wait_for("document.getElementById('appleSearchResults').textContent.includes('周杰伦 精选歌单 (TW)')")

            # Clicking playlist card inside search results opens preview while keeping BOTH search results & charts hub
            await eval_js("document.querySelector('#appleSearchResults .catalog-card').click()")
            await wait_for("document.getElementById('urlPreviewBox').textContent.includes('Apple 预览')")
            card_open = await eval_js("""(() => ({
              searchVisible: !document.getElementById('discoverSearchBox').classList.contains('hidden'),
              hubVisible: document.getElementById('discoverHub').offsetParent !== null,
            }))()""")
            assert card_open["searchVisible"] is True
            assert card_open["hubVisible"] is True
            await eval_js("document.querySelector('#urlPreviewBox [data-act=\"close\"]').click()")
            await wait_for("document.getElementById('urlPreviewBox').innerHTML === ''")
            assert await eval_js("!document.getElementById('discoverSearchBox').classList.contains('hidden')")

            # Fast consecutive searches: slow-first followed immediately by fast-second -> only fast-second renders
            await eval_js("""(() => {
              const sel = document.getElementById('appleKindSelect');
              sel.value = 'songs';
              const ta = document.getElementById('urlInput');
              ta.value = 'slow-first';
              ta.dispatchEvent(new Event('input', { bubbles: true }));
              document.getElementById('parseUrlBtn').click();
              ta.value = 'fast-second';
              ta.dispatchEvent(new Event('input', { bubbles: true }));
              document.getElementById('parseUrlBtn').click();
            })()""")
            await wait_for("document.getElementById('appleSearchResults').textContent.includes('fast-second (原版)')")
            await asyncio.sleep(0.55)
            final_res = await eval_js("document.getElementById('appleSearchResults').textContent")
            assert "fast-second (原版)" in final_res
            assert "slow-first" not in final_res

            # Submitting a link from omnibox collapses search results
            await eval_js("""(() => {
              const ta = document.getElementById('urlInput');
              ta.value = 'https://music.apple.com/us/playlist/pl.u-direct';
              ta.dispatchEvent(new Event('input', { bubbles: true }));
              document.getElementById('parseUrlBtn').click();
            })()""")
            await wait_for("document.getElementById('urlPreviewBox').textContent.includes('Apple 预览')")
            assert await eval_js("document.getElementById('discoverSearchBox').classList.contains('hidden')")

            # Search again and click 收起 -> hides search box & filters, returns to charts
            await eval_js("""(() => {
              const ta = document.getElementById('urlInput');
              ta.value = '陈奕迅';
              ta.dispatchEvent(new Event('input', { bubbles: true }));
              document.getElementById('parseUrlBtn').click();
            })()""")
            await wait_for("document.getElementById('appleSearchResults').textContent.includes('陈奕迅 (原版)')")
            await eval_js("document.getElementById('searchCloseBtn').click()")
            collapsed = await eval_js("""(() => ({
              searchHidden: document.getElementById('discoverSearchBox').classList.contains('hidden'),
              kindVisible: document.getElementById('appleKindSelect').offsetParent !== null,
              sfVisible: document.getElementById('appleSfSelect').offsetParent !== null,
            }))()""")
            assert collapsed["searchHidden"] is True
            assert collapsed["kindVisible"] is False
            assert collapsed["sfVisible"] is False

        asyncio.run(browser.run(scenario))
    finally:
        browser.close()
        srv.shutdown()


@pytest.mark.skipif(CHROME is None, reason="Chrome/Chromium is not installed")
def test_one_line_import_summary_auto_updates_and_stops_on_leave() -> None:
    """Verify one-line import bar updates itself without opening preview, transitions to ready, and stops polling on leave."""
    mock = MockAuretoneState(role="admin", can_ondemand=True)
    # Replace seeded imports with a single active matching import so summary bar tracks it cleanly
    mock.imports.clear()
    mock.import_items.clear()
    mock.import_order.clear()
    now = int(time.time())
    bg_imp = {
        "id": "imp-bg-auto",
        "kind": "playlist",
        "provider": "netease",
        "source_url": "https://music.163.com/playlist?id=88001",
        "name": "自动刷新进度歌单",
        "cover_url": "",
        "status": "matching",
        "warning": "",
        "total": 3,
        "processed": 1,
        "counts": {},
        "playlist_id": None,
        "created_at": now - 30,
        "updated_at": now - 5,
        "eta_seconds": 40,
    }
    bg_items = [
        {
            "position": 0,
            "song": {"title": "晴天", "artist": "周杰伦", "artists": ["周杰伦"], "album": "叶惠美", "duration_ms": 269000, "cover_url": "", "ref_id": "ne:bg0"},
            "state": "matched",
            "reason": "",
            "track_id": None,
            "match": _make_catalog_song("980", "晴天", "周杰伦", "叶惠美", "CN", 269000),
            "candidates": [],
            "error": "",
        },
        {
            "position": 1,
            "song": {"title": "稻香", "artist": "周杰伦", "artists": ["周杰伦"], "album": "魔杰座", "duration_ms": 223000, "cover_url": "", "ref_id": "ne:bg1"},
            "state": "pending",
            "reason": "",
            "track_id": None,
            "match": None,
            "candidates": [],
            "error": "",
        },
        {
            "position": 2,
            "song": {"title": "七里香", "artist": "周杰伦", "artists": ["周杰伦"], "album": "七里香", "duration_ms": 299000, "cover_url": "", "ref_id": "ne:bg2"},
            "state": "pending",
            "reason": "",
            "track_id": None,
            "match": None,
            "candidates": [],
            "error": "",
        },
    ]
    mock._add_import(bg_imp, bg_items)

    list_calls = {"n": 0}

    def on_list_poll() -> None:
        list_calls["n"] += 1
        if list_calls["n"] == 2:
            # First background poll advances matching to ready!
            bg_items[1]["state"] = "matched"
            bg_items[1]["match"] = _make_catalog_song("981", "稻香", "周杰伦", "魔杰座", "CN", 223000)
            bg_items[2]["state"] = "matched"
            bg_items[2]["match"] = _make_catalog_song("982", "七里香", "周杰伦", "七里香", "CN", 299000)
            bg_imp["status"] = "ready"
            bg_imp["eta_seconds"] = 0
            _recount(bg_imp, bg_items)

    mock.imports_list_poll_hook = on_list_poll
    srv, port = _start_mock_server(mock)
    browser = _CDPBrowser()
    try:
        async def scenario(send: Any, eval_js: Any, wait_for: Any) -> None:
            await send("Page.navigate", {"url": f"http://127.0.0.1:{port}/"})
            await wait_for("Boolean(document.getElementById('appShell') && !document.getElementById('appShell').classList.contains('hidden'))")
            await eval_js("document.querySelector('[data-view=\"discover\"]').click()")
            await wait_for("Boolean(document.querySelector('.import-summary-main'))")

            # Initial collapsed one-line state shows progress without opening preview
            init_bar = await eval_js("""(() => ({
              summary: document.querySelector('.import-summary-main').textContent.replace(/\\s+/g, ' ').trim(),
              listHidden: document.getElementById('importTasksList').classList.contains('hidden'),
              expanded: document.getElementById('importTasksToggleBtn').getAttribute('aria-expanded'),
              hasPreview: Boolean(document.querySelector('.import-preview')),
            }))()""")
            assert "正在导入" in init_bar["summary"]
            assert "自动刷新进度歌单" in init_bar["summary"]
            assert "1/3" in init_bar["summary"]
            assert init_bar["listHidden"] is True
            assert init_bar["expanded"] == "false"
            assert init_bar["hasPreview"] is False

            # Expand/collapse toggle preserves all .import-task-pill details
            await eval_js("document.getElementById('importTasksToggleBtn').click()")
            await wait_for("!document.getElementById('importTasksList').classList.contains('hidden')")
            pill_info = await eval_js("""(() => {
              const pill = document.querySelector('.import-task-pill[data-import-id="imp-bg-auto"]');
              return {
                toggleText: document.getElementById('importTasksToggleBtn').textContent,
                name: pill.querySelector('.import-task-name').textContent,
                status: pill.querySelector('.pill').textContent,
                sub: pill.querySelector('.import-task-sub').textContent,
              };
            })()""")
            assert "收起" in pill_info["toggleText"]
            assert pill_info["name"] == "自动刷新进度歌单"
            assert pill_info["status"] == "匹配中"
            assert "网易云音乐" in pill_info["sub"] and "1/3" in pill_info["sub"]
            await eval_js("document.getElementById('importTasksToggleBtn').click()")
            await wait_for("document.getElementById('importTasksList').classList.contains('hidden')")

            # Wait for >= 5s background summary poll to update the line to waiting-for-confirmation WITHOUT opening preview
            await wait_for(
                "document.querySelector('.import-summary-main')?.textContent.includes('等你确认')",
                timeout=9.0,
            )
            assert await eval_js("!document.querySelector('.import-preview')")

            # Clicking the ready summary line opens preview directly
            await eval_js("document.querySelector('.import-summary-main').click()")
            await wait_for("document.querySelector('.import-preview')?.dataset.importId === 'imp-bg-auto'")
            await eval_js("document.getElementById('importCloseBtn').click()")

            # Re-activate matching and verify leaving Discover stops GET /api/playlist-imports polling
            bg_imp["status"] = "matching"
            bg_items[2]["state"] = "pending"
            _recount(bg_imp, bg_items)
            await eval_js("document.querySelector('[data-view=\"home\"]').click()")
            await wait_for("document.querySelector('.page-title')?.textContent.includes('欢迎回来')")
            await eval_js("document.querySelector('[data-view=\"discover\"]').click()")
            await wait_for("document.querySelector('.import-summary-main')?.textContent.includes('正在导入')")
            await eval_js("document.querySelector('[data-view=\"home\"]').click()")
            await wait_for("document.querySelector('.page-title')?.textContent.includes('欢迎回来')")
            before_leave = len([r for r in mock.requests if r[0] == "GET" and r[1] == "/api/playlist-imports"])
            await asyncio.sleep(6.2)
            after_leave = len([r for r in mock.requests if r[0] == "GET" and r[1] == "/api/playlist-imports"])
            assert after_leave == before_leave

            # All-done state shows "最近导入 N 个"; empty state hides bar completely
            bg_imp["status"] = "done"
            bg_items[2]["state"] = "downloaded"
            _recount(bg_imp, bg_items)
            await eval_js("document.querySelector('[data-view=\"discover\"]').click()")
            await wait_for("document.querySelector('.import-summary-main')?.textContent.includes('最近导入 1 个')")

            mock.imports.clear()
            mock.import_items.clear()
            mock.import_order.clear()
            await eval_js("document.querySelector('[data-view=\"home\"]').click()")
            await wait_for("document.querySelector('.page-title')?.textContent.includes('欢迎回来')")
            await eval_js("document.querySelector('[data-view=\"discover\"]').click()")
            await wait_for("Boolean(document.getElementById('urlInput'))")
            await asyncio.sleep(0.2)
            assert await eval_js("document.getElementById('importTasksBar').classList.contains('hidden')")

        asyncio.run(browser.run(scenario))
    finally:
        browser.close()
        srv.shutdown()


@pytest.mark.skipif(CHROME is None, reason="Chrome/Chromium is not installed")
def test_progress_line_keeps_updating_after_a_new_import_fails() -> None:
    """A failed import request replaces an open preview; the import that was open must go on updating in the progress line."""
    mock = MockAuretoneState(role="admin", can_ondemand=True)
    running = mock.imports["imp-paused"]
    running["status"] = "matching"
    for other in mock.imports.values():
        if other is not running:
            other["status"] = "done"
    srv, port = _start_mock_server(mock)
    browser = _CDPBrowser()

    def list_requests() -> int:
        return len([r for r in mock.requests if r[0] == "GET" and r[1] == "/api/playlist-imports"])

    try:
        async def scenario(send: Any, eval_js: Any, wait_for: Any) -> None:
            await send("Page.navigate", {"url": f"http://127.0.0.1:{port}/"})
            await wait_for("Boolean(document.getElementById('appShell') && !document.getElementById('appShell').classList.contains('hidden'))")
            await eval_js("document.querySelector('[data-view=\"discover\"]').click()")
            await wait_for("Boolean(document.querySelector('[data-summary-open]'))")
            await eval_js("document.querySelector('[data-summary-open]').click()")
            await wait_for(f"document.querySelector('.import-preview')?.dataset.importId === '{running['id']}'")

            mock.fail_writes = True
            await eval_js("""(() => {
              const box = document.getElementById('urlInput');
              box.value = 'https://music.163.com/playlist?id=424242';
              box.dispatchEvent(new Event('input', { bubbles: true }));
              document.getElementById('parseUrlBtn').click();
            })()""")
            await wait_for("Boolean(document.querySelector('#urlPreviewBox [role=\"alert\"]')) && !document.querySelector('.import-preview')")
            assert await eval_js("document.querySelector('.import-task-pill.active') === null")
            before = list_requests()
            await asyncio.sleep(6.2)
            assert list_requests() > before

        asyncio.run(browser.run(scenario))
    finally:
        browser.close()
        srv.shutdown()


@pytest.mark.skipif(CHROME is None, reason="Chrome/Chromium is not installed")
def test_member_omnibox_and_responsive_viewports_and_themes() -> None:
    """Verify member omnibox behavior (no import wording, multi-line search, Apple URL play) and 320/390/768/1440 zero overflow."""
    # Part 1: Member omnibox behavior
    member_mock = MockAuretoneState(role="member", can_ondemand=True)
    srv1, port1 = _start_mock_server(member_mock)
    browser = _CDPBrowser()
    try:
        async def member_scenario(send: Any, eval_js: Any, wait_for: Any) -> None:
            await send("Page.navigate", {"url": f"http://127.0.0.1:{port1}/"})
            await wait_for("Boolean(document.getElementById('appShell') && !document.getElementById('appShell').classList.contains('hidden'))")
            await eval_js("document.querySelector('[data-view=\"discover\"]').click()")
            await wait_for("Boolean(document.getElementById('urlInput'))")

            placeholder = await eval_js("document.getElementById('urlInput').placeholder")
            assert "歌单" not in placeholder and "列表" not in placeholder
            assert "Apple Music" in placeholder

            # Multi-line text as member -> treated as search with newlines turned into spaces
            await eval_js("""(() => {
              const ta = document.getElementById('urlInput');
              ta.value = '晴天\\n周杰伦';
              ta.dispatchEvent(new Event('input', { bubbles: true }));
            })()""")
            assert await eval_js("document.getElementById('parseUrlBtn').textContent === '搜索'")
            assert await eval_js("document.getElementById('discoverSongListBar') === null")
            await eval_js("document.getElementById('parseUrlBtn').click()")
            await wait_for("document.getElementById('appleSearchResults').textContent.includes('晴天 周杰伦 (原版)')")

            # Member pastes Netease link -> shows live warning, clicking does not call /api/playlist-imports
            await eval_js("""(() => {
              const ta = document.getElementById('urlInput');
              ta.value = 'https://music.163.com/playlist?id=555';
              ta.dispatchEvent(new Event('input', { bubbles: true }));
            })()""")
            assert await eval_js("document.getElementById('discoverInputHint').textContent.includes('仅管理员可导入歌单')")
            await eval_js("document.getElementById('parseUrlBtn').click()")
            await wait_for("document.getElementById('urlPreviewBox').textContent.includes('仅管理员可导入歌单')")
            assert not any(r[1].startswith("/api/playlist-imports") for r in member_mock.requests)

            # Member pastes Apple Music link -> button says 打开, opens preview without bulk queue buttons, clears input
            await eval_js("""(() => {
              const ta = document.getElementById('urlInput');
              ta.value = 'https://music.apple.com/us/playlist/pl.u-member';
              ta.dispatchEvent(new Event('input', { bubbles: true }));
            })()""")
            assert await eval_js("document.getElementById('parseUrlBtn').textContent === '打开'")
            await eval_js("document.getElementById('parseUrlBtn').click()")
            await wait_for("document.getElementById('urlPreviewBox').textContent.includes('Apple 预览')")
            assert await eval_js("document.getElementById('urlInput').value === ''")
            assert await eval_js("document.querySelector('#urlPreviewBox [data-act=\"go\"]') === null")
            assert not any(r[1].startswith("/api/playlist-imports") for r in member_mock.requests)

        asyncio.run(browser.run(member_scenario))
    finally:
        srv1.shutdown()

    # Part 2: Admin responsive 320 / 390 / 768 / 1440 zero horizontal overflow + dark/light + mobile >= 44px touch targets
    admin_mock = MockAuretoneState(role="admin", can_ondemand=True)
    srv2, port2 = _start_mock_server(admin_mock)
    try:
        async def layout_scenario(send: Any, eval_js: Any, wait_for: Any) -> None:
            await send("Page.navigate", {"url": f"http://127.0.0.1:{port2}/"})
            await wait_for("Boolean(document.getElementById('appShell') && !document.getElementById('appShell').classList.contains('hidden'))")
            await eval_js("document.querySelector('[data-view=\"discover\"]').click()")
            await wait_for("Boolean(document.querySelector('.import-summary-main'))")

            # Open search results as well to verify search header + controls don't overflow at any width
            await eval_js("""(() => {
              const ta = document.getElementById('urlInput');
              ta.value = '周杰伦';
              ta.dispatchEvent(new Event('input', { bubbles: true }));
              document.getElementById('parseUrlBtn').click();
            })()""")
            await wait_for("document.getElementById('appleSearchResults').textContent.includes('周杰伦 (原版)')")

            for theme in ("light", "dark"):
                await eval_js(f"document.documentElement.setAttribute('data-theme', '{theme}')")
                for width, height, mobile in (
                    (320, 667, True),
                    (390, 844, True),
                    (768, 1024, True),
                    (1440, 900, False),
                ):
                    await send(
                        "Emulation.setDeviceMetricsOverride",
                        {"width": width, "height": height, "deviceScaleFactor": 2 if mobile else 1, "mobile": mobile},
                    )
                    await asyncio.sleep(0.06)
                    metrics = await eval_js("""(() => {
                      const overflow = document.documentElement.scrollWidth - window.innerWidth;
                      const canvas = document.getElementById('mainCanvas');
                      const canvasOverflow = canvas ? (canvas.scrollWidth - canvas.clientWidth) : 0;
                      const targets = Array.from(document.querySelectorAll(
                        '#parseUrlBtn, .import-summary-main, .import-summary-toggle, #searchCloseBtn, .discover-source-btn, #discoverChips .discover-chip'
                      )).filter(el => el.offsetParent !== null);
                      const minH = targets.length ? Math.min(...targets.map(el => Math.round(el.getBoundingClientRect().height))) : 0;
                      const ph = document.getElementById('urlInput').placeholder;
                      return { overflow, canvasOverflow, minH, count: targets.length, ph };
                    })()""")
                    assert metrics["overflow"] <= 0, f"theme={theme} width={width} doc overflow: {metrics}"
                    assert metrics["canvasOverflow"] <= 0, f"theme={theme} width={width} canvas overflow: {metrics}"
                    if width <= 390:
                        assert metrics["minH"] >= 44, f"theme={theme} width={width} touch target < 44px: {metrics}"
                        assert metrics["ph"] == "搜歌，或粘贴链接、歌名列表"
                    elif width >= 768:
                        assert metrics["ph"] == "搜歌名、歌手，或粘贴歌单链接、歌名列表"

        asyncio.run(browser.run(layout_scenario))
    finally:
        browser.close()
        srv2.shutdown()



@pytest.mark.skipif(CHROME is None, reason="Chrome/Chromium is not installed")
def test_mobile_390_search_title_width_full_vertical_imports_and_font_sizes() -> None:
    """Verify mobile 390px: owned search row title width (>= 6 CJK chars, no duplicate pill),
    >8 imports all listed vertically with scroll, all inputs/selects/textareas >= 16px,
    single-line playlist name input, rotating chevron, and 自动选地区 label."""
    # Admin check on 390px
    admin_mock = MockAuretoneState(role="admin", can_ondemand=True)
    # Seed 12 done/ready/matching imports (> 8) to verify full list & vertical stacking
    admin_mock.imports.clear()
    admin_mock.import_items.clear()
    admin_mock.import_order.clear()
    now = int(time.time())
    for i in range(12):
        iid = f"imp-many-{i}"
        imp = {
            "id": iid,
            "kind": "playlist",
            "provider": "netease" if i % 2 == 0 else "qq",
            "source_url": f"https://music.163.com/playlist?id={20000 + i}",
            "name": f"测试歌单第{i + 1}号合集",
            "cover_url": "",
            "status": "done",
            "warning": "",
            "total": 10 + i,
            "processed": 10 + i,
            "counts": {},
            "playlist_id": None,
            "created_at": now - (i * 60),
            "updated_at": now - (i * 30),
            "eta_seconds": 0,
        }
        items = [
            {
                "position": 0,
                "song": {"title": "神秘曲", "artist": "测试歌手", "artists": ["测试歌手"], "album": "专辑", "duration_ms": 200000, "cover_url": "", "ref_id": f"r:{i}:0"},
                "state": "not_found",
                "reason": "未找到",
                "track_id": None,
                "match": None,
                "candidates": [],
                "error": "",
            }
        ]
        admin_mock._add_import(imp, items)

    srv_a, port_a = _start_mock_server(admin_mock)
    browser = _CDPBrowser()
    try:
        async def admin_mobile(send: Any, eval_js: Any, wait_for: Any) -> None:
            await send("Page.navigate", {"url": f"http://127.0.0.1:{port_a}/"})
            await wait_for("Boolean(document.getElementById('appShell') && !document.getElementById('appShell').classList.contains('hidden'))")
            await send(
                "Emulation.setDeviceMetricsOverride",
                {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True},
            )
            await eval_js("document.querySelector('[data-view=\"discover\"]').click()")
            await wait_for("document.querySelector('.import-summary-main')?.textContent.includes('最近导入 12 个')")

            # Label check: 自动选地区
            sf_default = await eval_js("document.querySelector('#appleSfSelect option[value=\"\"]').textContent")
            assert sf_default == "自动选地区"

            # Expand 12 import records -> all 12 shown, stacked vertically (one per line), scrollable, chevron rotates
            await eval_js("document.getElementById('importTasksToggleBtn').click()")
            await wait_for("!document.getElementById('importTasksList').classList.contains('hidden')")
            list_check = await eval_js("""(() => {
              const toggle = document.getElementById('importTasksToggleBtn');
              const list = document.getElementById('importTasksList');
              const pills = Array.from(list.querySelectorAll('.import-task-pill'));
              const rects = pills.map(p => p.getBoundingClientRect());
              const cs = getComputedStyle(list);
              let stacked = true;
              for (let i = 1; i < rects.length; i += 1) {
                if (rects[i].top < rects[i - 1].bottom - 1) stacked = false;
              }
              return {
                count: pills.length,
                flexDirection: cs.flexDirection,
                overflowY: cs.overflowY,
                scrollable: list.scrollHeight > list.clientHeight,
                stacked,
                firstWidth: Math.round(rects[0].width),
                expandedClass: toggle.classList.contains('is-expanded'),
                chevCount: toggle.querySelectorAll('.import-summary-chev').length,
                docOverflow: document.documentElement.scrollWidth - window.innerWidth,
              };
            })()""")
            assert list_check["count"] == 12
            assert list_check["flexDirection"] == "column"
            assert list_check["overflowY"] in ("auto", "scroll")
            assert list_check["scrollable"] is True
            assert list_check["stacked"] is True
            assert list_check["firstWidth"] >= 320
            assert list_check["expandedClass"] is True
            assert list_check["chevCount"] == 1
            assert list_check["docOverflow"] <= 0

            # Song-list mode on 390px -> #textImportName single-line height (~44px) and >= 16px font
            await eval_js("""(() => {
              const ta = document.getElementById('urlInput');
              ta.value = '晴天 - 周杰伦\\n稻香 - 周杰伦';
              ta.dispatchEvent(new Event('input', { bubbles: true }));
            })()""")
            await wait_for("!document.getElementById('discoverSongListBar').classList.contains('hidden')")
            sl_check = await eval_js("""(() => {
              const nameEl = document.getElementById('textImportName');
              const r = nameEl.getBoundingClientRect();
              return {
                h: Math.round(r.height),
                nameFont: parseFloat(getComputedStyle(nameEl).fontSize),
                taFont: parseFloat(getComputedStyle(document.getElementById('urlInput')).fontSize),
              };
            })()""")
            assert 44 <= sl_check["h"] <= 56, f"Unexpected playlist name height: {sl_check}"
            assert sl_check["nameFont"] >= 16
            assert sl_check["taFont"] >= 16

            # Search owned Hi-Res song -> flat mobile search container, no duplicate 已在库 pill, title width >= 90px (>= 6 CJK chars)
            await eval_js("""(() => {
              const ta = document.getElementById('urlInput');
              ta.value = 'owned-hit';
              ta.dispatchEvent(new Event('input', { bubbles: true }));
              document.getElementById('parseUrlBtn').click();
            })()""")
            await wait_for("document.querySelector('#appleSearchResults .catalog-row') !== null")
            owned_admin = await eval_js("""(() => {
              const box = document.getElementById('discoverSearchBox');
              const boxStyle = getComputedStyle(box);
              const row = document.querySelector('#appleSearchResults .catalog-row');
              const ownedPill = row.querySelector('[data-owned]');
              const dlBtn = row.querySelector('[data-dl]');
              const titleEl = row.querySelector('.tr-title');
              const titleRect = titleEl.getBoundingClientRect();
              const titleFont = parseFloat(getComputedStyle(titleEl).fontSize);
              return {
                padL: parseFloat(boxStyle.paddingLeft),
                padR: parseFloat(boxStyle.paddingRight),
                ownedPillHidden: ownedPill.classList.contains('hidden'),
                dlBtnText: dlBtn?.textContent || '',
                titleWidth: Math.round(titleRect.width),
                titleFont,
                docOverflow: document.documentElement.scrollWidth - window.innerWidth,
              };
            })()""")
            assert owned_admin["padL"] == 0 and owned_admin["padR"] == 0
            assert owned_admin["ownedPillHidden"] is True
            assert owned_admin["dlBtnText"] == "已在库"
            assert owned_admin["titleWidth"] >= owned_admin["titleFont"] * 6, f"Title too narrow on 390px: {owned_admin}"
            assert owned_admin["docOverflow"] <= 0

            # Open import preview + manual search so EVERY Discover input/select/textarea is visible and check font-size >= 16px
            await eval_js("document.querySelector('.import-task-pill').click()")
            await wait_for("Boolean(document.querySelector('.import-preview'))")
            await eval_js("document.querySelector('.import-item [data-act=\"search\"]').click()")
            await wait_for("Boolean(document.querySelector('.import-manual-input'))")
            font_audit = await eval_js("""(() => {
              const root = document.getElementById('viewRoot');
              const fields = Array.from(root.querySelectorAll('input:not([type="checkbox"]):not([type="radio"]):not([type="range"]), select, textarea'))
                .filter(el => el.offsetParent !== null);
              return fields.map(el => ({
                tag: el.tagName.toLowerCase(),
                id: el.id || el.className,
                fontSize: parseFloat(getComputedStyle(el).fontSize),
              }));
            })()""")
            assert len(font_audit) >= 6, f"Expected all discover inputs/selects/textareas: {font_audit}"
            too_small = [f for f in font_audit if f["fontSize"] < 16]
            assert not too_small, f"iOS auto-zoom risk (<16px) on mobile Discover: {too_small}"

        asyncio.run(browser.run(admin_mobile))
    finally:
        srv_a.shutdown()

    # Member check on 390px: owned search row keeps 已在库 pill (no dl button) and has wide title
    member_mock = MockAuretoneState(role="member", can_ondemand=True)
    srv_m, port_m = _start_mock_server(member_mock)
    try:
        async def member_mobile(send: Any, eval_js: Any, wait_for: Any) -> None:
            await send("Page.navigate", {"url": f"http://127.0.0.1:{port_m}/"})
            await wait_for("Boolean(document.getElementById('appShell') && !document.getElementById('appShell').classList.contains('hidden'))")
            await send(
                "Emulation.setDeviceMetricsOverride",
                {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True},
            )
            await eval_js("document.querySelector('[data-view=\"discover\"]').click()")
            await wait_for("Boolean(document.getElementById('urlInput'))")
            await eval_js("""(() => {
              const ta = document.getElementById('urlInput');
              ta.value = 'owned-hit';
              ta.dispatchEvent(new Event('input', { bubbles: true }));
              document.getElementById('parseUrlBtn').click();
            })()""")
            await wait_for("document.querySelector('#appleSearchResults .catalog-row') !== null")
            owned_member = await eval_js("""(() => {
              const row = document.querySelector('#appleSearchResults .catalog-row');
              const ownedPill = row.querySelector('[data-owned]');
              const dlBtn = row.querySelector('[data-dl]');
              const titleEl = row.querySelector('.tr-title');
              const titleRect = titleEl.getBoundingClientRect();
              const titleFont = parseFloat(getComputedStyle(titleEl).fontSize);
              return {
                hasDlBtn: Boolean(dlBtn),
                ownedPillVisible: !ownedPill.classList.contains('hidden') && ownedPill.offsetParent !== null,
                titleWidth: Math.round(titleRect.width),
                titleFont,
                docOverflow: document.documentElement.scrollWidth - window.innerWidth,
              };
            })()""")
            assert owned_member["hasDlBtn"] is False
            assert owned_member["ownedPillVisible"] is True
            assert owned_member["titleWidth"] >= owned_member["titleFont"] * 6, f"Member title too narrow: {owned_member}"
            assert owned_member["docOverflow"] <= 0

        asyncio.run(browser.run(member_mobile))
    finally:
        browser.close()
        srv_m.shutdown()
