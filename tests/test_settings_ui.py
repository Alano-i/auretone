"""Headless Chrome UI tests for settings persistence, save bar, leave guard, and legacy sections.

Runs against the real FastAPI backend + SQLite DB (temp data dir, start_worker=False, no network).
"""

from __future__ import annotations

import asyncio
import json
import socket
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi import Request
from fastapi.responses import JSONResponse

from backend.app import AuretoneRuntime, UpdateSettingsRequest, create_app
from backend.config import AuretoneConfig
from tests.test_playlist_import_ui import CHROME, _CDPBrowser


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class RealSettingsServer:
    """In-process real Auretone FastAPI server backed by a temp SQLite DB with request recording."""

    def __init__(self, tmp_dir: Path) -> None:
        self.tmp_dir = tmp_dir
        self.port = _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.admin_user = "setadmin"
        self.admin_pass = "SetAdmin#2026!"
        self.patch_bodies: list[dict[str, Any]] = []
        self.fail_next_settings_patch: str | None = None
        self.delay_next_settings_patch: float = 0.0
        self.patch_started = threading.Event()
        self.patch_release: threading.Event | None = None
        self.simplify_calls: int = 0
        self.simplify_started = threading.Event()
        self.simplify_release: threading.Event | None = None
        self.scan_calls: int = 0
        self.scan_started = threading.Event()
        self.scan_release: threading.Event | None = None

        self._orig_warm = AuretoneRuntime.warm_subsonic_playlists
        AuretoneRuntime.warm_subsonic_playlists = lambda _self: None  # never touch network

        cfg = AuretoneConfig(
            data_dir=tmp_dir / "data",
            music_dir=tmp_dir / "music",
            trash_dir=tmp_dir / "trash",
            admin_user=self.admin_user,
            admin_password=self.admin_pass,
            start_worker=False,
        )
        self.app = create_app(cfg)
        self.rt: AuretoneRuntime = self.app.state.rt

        @self.app.middleware("http")
        async def _observe_settings_patch(request: Request, call_next: Any) -> Any:
            if request.method == "PATCH" and request.url.path == "/api/settings":
                raw_body = await request.body()
                try:
                    parsed = json.loads(raw_body.decode("utf-8")) if raw_body else {}
                except Exception:
                    parsed = {}
                self.patch_bodies.append(parsed)
                if self.fail_next_settings_patch is not None:
                    msg = self.fail_next_settings_patch
                    self.fail_next_settings_patch = None
                    return JSONResponse(status_code=500, content={"ok": False, "error": {"code": "injected", "message": msg}})
                if self.patch_release is not None:
                    rel = self.patch_release
                    self.patch_started.set()
                    await asyncio.to_thread(rel.wait, 5.0)
                    self.patch_release = None
                elif self.delay_next_settings_patch > 0:
                    d = self.delay_next_settings_patch
                    self.delay_next_settings_patch = 0.0
                    await asyncio.sleep(d)
            elif request.method == "POST" and request.url.path == "/api/audit/simplify-lyrics/start":
                self.simplify_calls += 1
                if self.simplify_release is not None:
                    rel = self.simplify_release
                    self.simplify_started.set()
                    await asyncio.to_thread(rel.wait, 5.0)
                    self.simplify_release = None
            elif request.method == "POST" and request.url.path == "/api/library/scan":
                self.scan_calls += 1
                if self.scan_release is not None:
                    rel = self.scan_release
                    self.scan_started.set()
                    await asyncio.to_thread(rel.wait, 5.0)
                    self.scan_release = None
            return await call_next(request)

        self._uv_cfg = uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="warning")
        self._server = uvicorn.Server(self._uv_cfg)
        self._server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        self._wait_ready()

    def _wait_ready(self) -> None:
        import urllib.request

        deadline = time.time() + 10.0
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(f"{self.base_url}/api/health", timeout=1) as resp:
                    if resp.status == 200:
                        return
            except Exception:
                time.sleep(0.08)
        raise RuntimeError("RealSettingsServer did not start in time")

    def close(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5)
        AuretoneRuntime.warm_subsonic_playlists = self._orig_warm


async def login_and_open_settings(
    send: Any,
    eval_js: Any,
    wait_for: Any,
    srv: RealSettingsServer,
    section: str = "accounts",
) -> None:
    await send("Page.navigate", {"url": f"{srv.base_url}/"})
    await wait_for(
        "Boolean((document.getElementById('loginForm') && !document.getElementById('loginForm').classList.contains('hidden'))"
        " || (document.getElementById('appShell') && !document.getElementById('appShell').classList.contains('hidden')))"
    )
    need_login = await eval_js("!document.getElementById('loginForm').classList.contains('hidden')")
    if need_login:
        await eval_js(
            f"""(() => {{
              document.getElementById('loginUser').value = {json.dumps(srv.admin_user)};
              document.getElementById('loginPass').value = {json.dumps(srv.admin_pass)};
              document.getElementById('loginSubmit').click();
            }})()"""
        )
        await wait_for("!document.getElementById('appShell').classList.contains('hidden')")
    await eval_js(
        f"""(async () => {{
          const src = document.querySelector('script[type="module"]').src;
          const mod = await import(src);
          mod.navigate('settings', {{ section: {json.dumps(section)} }});
        }})()"""
    )
    await wait_for("Boolean(document.getElementById('settingsTabs'))")


# ---------------------------------------------------------------------------
# Parametrized coverage of EVERY UpdateSettingsRequest field (except theme)
# ---------------------------------------------------------------------------

FIELD_CASES: list[tuple[str, str, Any, str]] = [
    # (field_name, tab, new_value, js_action_to_set)
    ("output_format", "download", "alac", "(() => { const el = document.getElementById('cfgFormat'); el.value = 'alac'; el.dispatchEvent(new Event('change', {bubbles:true})); })()"),
    ("metadata_lang", "download", "ja-JP", "(() => { const el = document.getElementById('cfgLang'); el.value = 'ja-JP'; el.dispatchEvent(new Event('change', {bubbles:true})); })()"),
    ("simplify_lyrics", "download", True, "(() => { document.getElementById('cfgSimplifyLyrics').click(); })()"),
    ("write_lrc", "download", True, "(() => { document.getElementById('cfgWriteLrc').click(); })()"),
    ("auto_sync_subscriptions", "download", True, "(() => { document.getElementById('cfgAutoSync').click(); })()"),
    ("auto_sync_interval_hours", "download", 48, "(() => { const el = document.getElementById('cfgAutoSyncHours'); el.value = '48'; el.dispatchEvent(new Event('input', {bubbles:true})); })()"),
    ("auto_enqueue_synced", "download", True, "(() => { document.getElementById('cfgAutoEnqueue').click(); })()"),
    ("auto_region_upgrade", "download", False, "(() => { document.getElementById('cfgAutoRegionUpgrade').click(); })()"),
    ("auto_region_upgrade_unknown_source", "download", True, "(() => { document.getElementById('cfgAutoRegionUpgradeUnknown').click(); })()"),
    ("delete_replaced_files", "download", False, "(() => { document.getElementById('cfgDeleteReplacedFiles').click(); })()"),
    ("concurrency", "download", 2, "(() => { if (document.getElementById('settingsAdvBody').classList.contains('hidden')) document.getElementById('settingsAdvToggle').click(); const el = document.getElementById('cfgConc'); el.value = '2'; el.dispatchEvent(new Event('input', {bubbles:true})); })()"),
    ("throttle_min_secs", "download", 1.5, "(() => { if (document.getElementById('settingsAdvBody').classList.contains('hidden')) document.getElementById('settingsAdvToggle').click(); const el = document.getElementById('cfgTMin'); el.value = '1.5'; el.dispatchEvent(new Event('input', {bubbles:true})); })()"),
    ("throttle_max_secs", "download", 5.5, "(() => { if (document.getElementById('settingsAdvBody').classList.contains('hidden')) document.getElementById('settingsAdvToggle').click(); const el = document.getElementById('cfgTMax'); el.value = '5.5'; el.dispatchEvent(new Event('input', {bubbles:true})); })()"),
    ("ondemand_prefetch_album_first", "playback", False, "(() => { document.getElementById('cfgAlbumFirst').click(); })()"),
    ("ondemand_prefetch_count", "playback", 2, "(() => { const el = document.getElementById('cfgPrefetch'); el.value = '2'; el.dispatchEvent(new Event('change', {bubbles:true})); })()"),
    ("auto_complete_album_mode", "playback", "album_only", "(() => { const el = document.getElementById('cfgAlbumMode'); el.value = 'album_only'; el.dispatchEvent(new Event('change', {bubbles:true})); })()"),
    ("auto_complete_album_max_tracks", "playback", 35, "(() => { const el = document.getElementById('cfgAlbumMax'); el.value = '35'; el.dispatchEvent(new Event('input', {bubbles:true})); })()"),
    ("auto_quota_reserve", "playback", 120, "(() => { const el = document.getElementById('cfgQuotaReserve'); el.value = '120'; el.dispatchEvent(new Event('input', {bubbles:true})); })()"),
    ("subsonic_storefront", "playback", "JP", "(() => { const el = document.getElementById('cfgSubsonicSf'); el.value = 'JP'; el.dispatchEvent(new Event('change', {bubbles:true})); })()"),
    ("subsonic_chart_storefronts", "playback", ["US", "CN"], "(() => { if (document.getElementById('cfgChartSfs').classList.contains('hidden')) document.getElementById('cfgChartSfsToggle').click(); document.querySelector('#cfgChartSfs input[value=\"US\"]').click(); document.querySelector('#cfgChartSfs input[value=\"CN\"]').click(); })()"),
    ("public_base_url", "members", "https://music.example.com", "(() => { if (document.getElementById('publicUrlForm').classList.contains('hidden')) document.getElementById('publicUrlToggle').click(); const el = document.getElementById('cfgPublicBaseUrl'); el.value = 'https://music.example.com/'; el.dispatchEvent(new Event('input', {bubbles:true})); document.getElementById('savePublicUrlBtn').click(); })()"),
]


def test_settings_field_matrix_matches_update_settings_request() -> None:
    """Any field added to UpdateSettingsRequest (except theme) must be covered by FIELD_CASES."""
    expected = set(UpdateSettingsRequest.model_fields.keys()) - {"theme"}
    covered = {row[0] for row in FIELD_CASES}
    assert covered == expected, f"Mismatch: missing={expected - covered}, extra={covered - expected}"


@pytest.fixture(scope="module")
def shared_env() -> Any:
    if CHROME is None:
        pytest.skip("Chrome/Chromium is not installed")
    tmp = Path(tempfile.mkdtemp(prefix="auretone-set-ui-"))
    srv = RealSettingsServer(tmp)
    browser = _CDPBrowser()
    try:
        yield srv, browser
    finally:
        browser.close()
        srv.close()


@pytest.mark.parametrize("field_name,tab,expected_val,js_set", FIELD_CASES, ids=[c[0] for c in FIELD_CASES])
def test_each_setting_field_persists_without_mutating_others(
    shared_env: Any,
    field_name: str,
    tab: str,
    expected_val: Any,
    js_set: str,
) -> None:
    srv, browser = shared_env
    # Reset DB settings table to defaults before each single-field test
    with srv.rt.db.write() as conn:
        conn.execute("DELETE FROM settings")
    before = srv.rt.queue.current_settings()
    srv.patch_bodies.clear()

    async def scenario(send: Any, eval_js: Any, wait_for: Any) -> None:
        await login_and_open_settings(send, eval_js, wait_for, srv, section=tab)
        await wait_for(f"document.querySelector('[data-settings-tab=\"{tab}\"].active') !== null")

        if tab in ("download", "playback"):
            # Initially no save bar
            assert await eval_js("document.getElementById('settingsSaveBar').classList.contains('hidden')") is True

        await eval_js(js_set)

        if tab in ("download", "playback"):
            await wait_for("!document.getElementById('settingsSaveBar').classList.contains('hidden')")
            await eval_js("document.getElementById('saveSettingsBtn').click()")
            await wait_for("document.getElementById('settingsSaveBar').classList.contains('hidden')")
        else:
            # public_base_url saves immediately via its inline form
            await wait_for("document.getElementById('publicUrlVal')?.textContent === 'https://music.example.com'")

        # Reopen settings from scratch to verify UI reflects persisted DB value
        await eval_js("document.querySelector('[data-view=\"home\"]').click()")
        await wait_for("document.querySelector('.page-title')?.textContent.includes('欢迎回来')")
        await eval_js(
            f"""(async () => {{
              const mod = await import(document.querySelector('script[type="module"]').src);
              mod.navigate('settings', {{ section: {json.dumps(tab)} }});
            }})()"""
        )
        await wait_for("Boolean(document.getElementById('settingsTabs'))")

        if field_name == "public_base_url":
            assert await eval_js("document.getElementById('publicUrlVal').textContent") == expected_val
        elif field_name == "subsonic_chart_storefronts":
            assert await eval_js("document.getElementById('chartSfsSummary').textContent") == "美区、国区"
        elif field_name == "auto_region_upgrade":
            # Disabling auto_region_upgrade must disable unknown_source, but NOT delete_replaced_files
            checks = await eval_js(
                """({
                  main: document.getElementById('cfgAutoRegionUpgrade').checked,
                  unknownDisabled: document.getElementById('cfgAutoRegionUpgradeUnknown').disabled,
                  delDisabled: document.getElementById('cfgDeleteReplacedFiles').disabled,
                  delIndented: document.getElementById('cfgDeleteReplacedFiles').closest('.set-row').classList.contains('sub'),
                })"""
            )
            assert checks == {"main": False, "unknownDisabled": True, "delDisabled": False, "delIndented": False}

    asyncio.run(browser.run(scenario))

    # 1. Verify PATCH body sent ONLY the changed field!
    assert len(srv.patch_bodies) == 1, f"Expected 1 PATCH for {field_name}, got {srv.patch_bodies}"
    assert set(srv.patch_bodies[0].keys()) == {field_name}, f"PATCH leaked extra keys: {srv.patch_bodies[0]}"

    # 2. Verify real SQLite DB has the new value and ALL other fields remained untouched!
    after = srv.rt.queue.current_settings()
    assert after[field_name] == expected_val, f"{field_name}: expected {expected_val!r}, got {after[field_name]!r}"
    for k, old_v in before.items():
        if k == field_name:
            continue
        # Backend intentionally lifts throttle_max_secs when throttle_min_secs exceeds it
        if field_name == "throttle_min_secs" and k == "throttle_max_secs":
            assert after[k] == expected_val
            continue
        assert after[k] == old_v, f"Untouched field {k} mutated: {old_v!r} -> {after[k]!r}"


def test_save_bar_diff_revert_tab_switch_validation_failure_and_inflight_edit(shared_env: Any) -> None:
    srv, browser = shared_env
    with srv.rt.db.write() as conn:
        conn.execute("DELETE FROM settings")
    srv.patch_bodies.clear()

    async def scenario(send: Any, eval_js: Any, wait_for: Any) -> None:
        await login_and_open_settings(send, eval_js, wait_for, srv, section="download")

        # 1. Edit write_lrc -> save bar appears -> revert back -> save bar disappears
        await eval_js("document.getElementById('cfgWriteLrc').click()")
        await wait_for("!document.getElementById('settingsSaveBar').classList.contains('hidden')")
        await eval_js("document.getElementById('cfgWriteLrc').click()")
        await wait_for("document.getElementById('settingsSaveBar').classList.contains('hidden')")

        # 2. Edit on Download, switch across all 5 tabs, edit on Playback -> both kept!
        await eval_js("document.getElementById('cfgWriteLrc').click()")
        await wait_for("!document.getElementById('settingsSaveBar').classList.contains('hidden')")
        for t in ("accounts", "members", "system", "playback"):
            await eval_js(f"document.querySelector('[data-settings-tab=\"{t}\"]').click()")
            await wait_for(f"document.querySelector('[data-settings-tab=\"{t}\"].active') !== null")
            assert await eval_js("!document.getElementById('settingsSaveBar').classList.contains('hidden')") is True

        await eval_js("(() => { const el = document.getElementById('cfgPrefetch'); el.value = '2'; el.dispatchEvent(new Event('change', {bubbles:true})); })()")

        # 3. Numeric out-of-range on Playback -> inline error + focus + NO PATCH sent
        await eval_js("(() => { const el = document.getElementById('cfgAlbumMax'); el.value = '999'; el.dispatchEvent(new Event('input', {bubbles:true})); })()")
        await eval_js("document.getElementById('saveSettingsBtn').click()")
        err_state = await eval_js(
            """({
              msg: document.getElementById('err_auto_complete_album_max_tracks').textContent,
              focused: document.activeElement && document.activeElement.id,
              invalid: document.getElementById('cfgAlbumMax').classList.contains('is-invalid'),
            })"""
        )
        assert "1–50" in err_state["msg"]
        assert err_state["focused"] == "cfgAlbumMax"
        assert err_state["invalid"] is True
        assert srv.patch_bodies == []

        # Empty numeric input also rejected without submit
        await eval_js("(() => { const el = document.getElementById('cfgAlbumMax'); el.value = ''; el.dispatchEvent(new Event('input', {bubbles:true})); })()")
        await eval_js("document.getElementById('saveSettingsBtn').click()")
        assert "请填写" in await eval_js("document.getElementById('err_auto_complete_album_max_tracks').textContent")
        assert srv.patch_bodies == []

        # Revert cfgAlbumMax back to 20
        await eval_js("(() => { const el = document.getElementById('cfgAlbumMax'); el.value = '20'; el.dispatchEvent(new Event('input', {bubbles:true})); })()")

        # 4. Save failure -> draft kept, error displayed, can retry and succeed
        srv.fail_next_settings_patch = "模拟保存失败"
        await eval_js("document.getElementById('saveSettingsBtn').click()")
        await wait_for("document.getElementById('settingsSaveErr').textContent.includes('模拟保存失败')")
        assert await eval_js("!document.getElementById('settingsSaveBar').classList.contains('hidden')") is True
        assert await eval_js("!document.getElementById('saveSettingsBtn').disabled") is True

        # Retry succeeds and submits ONLY write_lrc + ondemand_prefetch_count
        await eval_js("document.getElementById('saveSettingsBtn').click()")
        await wait_for("document.getElementById('settingsSaveBar').classList.contains('hidden')")
        assert set(srv.patch_bodies[-1].keys()) == {"write_lrc", "ondemand_prefetch_count"}

        # 5. Concurrent edit during in-flight save + duplicate submit prevention!
        srv.patch_started.clear()
        release_evt = threading.Event()
        srv.patch_release = release_evt
        await eval_js("document.getElementById('cfgAlbumFirst').click()")
        await wait_for("!document.getElementById('settingsSaveBar').classList.contains('hidden')")
        patch_count_before = len(srv.patch_bodies)
        await eval_js("document.getElementById('saveSettingsBtn').click()")
        assert srv.patch_started.wait(timeout=4.0), "In-flight PATCH did not start"

        # Save button must be disabled while in flight (duplicate click does nothing)
        assert await eval_js("document.getElementById('saveSettingsBtn').disabled") is True
        await eval_js("document.getElementById('saveSettingsBtn').click()")

        # While PATCH for album_first is in flight, user edits cfgQuotaReserve to 88
        await eval_js("(() => { const el = document.getElementById('cfgQuotaReserve'); el.value = '88'; el.dispatchEvent(new Event('input', {bubbles:true})); })()")
        release_evt.set()
        await wait_for("!document.getElementById('saveSettingsBtn').disabled")

        # Server response must NOT clobber the newer edit (88), and save bar must remain visible!
        assert len(srv.patch_bodies) == patch_count_before + 1
        assert await eval_js("document.getElementById('cfgQuotaReserve').value") == "88"
        assert await eval_js("!document.getElementById('settingsSaveBar').classList.contains('hidden')") is True

        # Saving the second edit persists 88 and clears save bar
        await eval_js("document.getElementById('saveSettingsBtn').click()")
        await wait_for("document.getElementById('settingsSaveBar').classList.contains('hidden')")
        assert set(srv.patch_bodies[-1].keys()) == {"auto_quota_reserve"}

    asyncio.run(browser.run(scenario))
    final = srv.rt.queue.current_settings()
    assert final["write_lrc"] is True
    assert final["ondemand_prefetch_count"] == 2
    assert final["ondemand_prefetch_album_first"] is False
    assert final["auto_quota_reserve"] == 88


def test_leave_guard_legacy_sections_and_more_entry(shared_env: Any) -> None:
    srv, browser = shared_env
    with srv.rt.db.write() as conn:
        conn.execute("DELETE FROM settings")

    async def scenario(send: Any, eval_js: Any, wait_for: Any) -> None:
        # 1. Legacy navigate("settings", { section }) mapping
        for sec, expected_tab in (
            ("accounts", "accounts"),
            ("policy", "download"),
            ("users", "members"),
            ("playback", "playback"),
            ("system", "system"),
        ):
            await login_and_open_settings(send, eval_js, wait_for, srv, section=sec)
            active = await eval_js("document.querySelector('#settingsTabs .active')?.dataset.settingsTab")
            assert active == expected_tab, f"section={sec} mapped to {active}, expected {expected_tab}"

        # 2. Page title and left nav say "设置"
        assert await eval_js("document.querySelector('.page-title').textContent.trim()") == "设置"
        assert await eval_js("document.querySelector('.nav-item[data-view=\"settings\"]').textContent.replace(/[^\\u4e00-\\u9fff]/g, '')") == "设置"

        # 3. Make an unsaved edit -> attempt to leave -> cancel (stay) -> nav highlight stays on settings!
        await eval_js("document.querySelector('[data-settings-tab=\"download\"]').click()")
        await wait_for("Boolean(document.getElementById('cfgWriteLrc'))")
        await eval_js("document.getElementById('cfgWriteLrc').click()")
        await wait_for("!document.getElementById('settingsSaveBar').classList.contains('hidden')")

        await eval_js("window.__confirmLog = []; window.confirm = (m) => { window.__confirmLog.push(m); return false; };")
        await eval_js("document.querySelector('.nav-item[data-view=\"home\"]').click()")
        assert len(await eval_js("window.__confirmLog")) == 1
        assert await eval_js("Boolean(document.getElementById('settingsTabs'))") is True
        assert await eval_js("document.querySelector('.nav-item.active')?.dataset.view") == "settings"

        # 4. beforeunload fires with preventDefault when dirty
        before_unload_prevented = await eval_js(
            """(() => {
              const ev = new Event('beforeunload', { cancelable: true });
              window.dispatchEvent(ev);
              return ev.defaultPrevented;
            })()"""
        )
        assert before_unload_prevented is True

        # 5. Attempt to leave -> accept -> navigates away cleanly
        await eval_js("window.confirm = (m) => { window.__confirmLog.push(m); return true; };")
        await eval_js("document.querySelector('.nav-item[data-view=\"home\"]').click()")
        await wait_for("document.querySelector('.page-title')?.textContent.includes('欢迎回来')")
        assert len(await eval_js("window.__confirmLog")) == 2

        # 6. Mobile "More" hub has ONE merged "设置" entry (and still keeps 增量扫描)
        await send("Emulation.setDeviceMetricsOverride", {"width": 390, "height": 844, "deviceScaleFactor": 2, "mobile": True})
        await eval_js(
            """(async () => {
              const mod = await import(document.querySelector('script[type="module"]').src);
              mod.navigate('more');
            })()"""
        )
        await wait_for("Boolean(document.getElementById('moreSettingsBtn'))")
        more_info = await eval_js(
            """({
              title: document.querySelector('#moreSettingsBtn .more-title')?.textContent.trim(),
              desc: document.querySelector('#moreSettingsBtn .more-desc')?.textContent.trim(),
              legacyBtns: document.querySelectorAll('[data-more-sec]').length,
              hasScan: Boolean(document.getElementById('moreQuickScanBtn')),
            })"""
        )
        assert more_info == {
            "title": "设置",
            "desc": "账号、下载、播放、成员、系统",
            "legacyBtns": 0,
            "hasScan": True,
        }
        # Clicking it opens settings; dirty edit + mobile back button respects confirm
        await eval_js("document.getElementById('moreSettingsBtn').click()")
        await wait_for("Boolean(document.getElementById('settingsTabs'))")
        await eval_js("document.querySelector('[data-settings-tab=\"download\"]').click()")
        await wait_for("Boolean(document.getElementById('cfgWriteLrc'))")
        await eval_js("document.getElementById('cfgWriteLrc').click()")
        await wait_for("!document.getElementById('settingsSaveBar').classList.contains('hidden')")
        await eval_js("window.__confirmLog = []; window.confirm = (m) => { window.__confirmLog.push(m); return false; };")
        await eval_js("document.getElementById('mSubBackBtn').click()")
        assert len(await eval_js("window.__confirmLog")) == 1
        assert await eval_js("Boolean(document.getElementById('settingsTabs'))") is True

        # 7. Logout MUST NOT be blocked by unsaved changes confirm!
        await eval_js("window.__confirmLog = []; window.confirm = (m) => { window.__confirmLog.push(m); return false; };")
        await eval_js("document.getElementById('accountModalBtn').click()")
        await wait_for("!document.getElementById('accountModal').classList.contains('hidden')")
        await eval_js("document.getElementById('logoutBtn').click()")
        await wait_for("!document.getElementById('authGate').classList.contains('hidden')")
        assert await eval_js("window.__confirmLog.length") == 0

        await send("Emulation.clearDeviceMetricsOverride")

    asyncio.run(browser.run(scenario))
