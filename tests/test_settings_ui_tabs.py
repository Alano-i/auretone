"""Headless Chrome UI tests for Accounts, Members, Tokens, System tabs, action menus, and layout.

Runs against the real FastAPI backend + SQLite DB (temp data dir, start_worker=False, no network).
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from tests.test_playlist_import_ui import CHROME, _CDPBrowser
from tests.test_settings_ui import RealSettingsServer, login_and_open_settings


@pytest.fixture(scope="module")
def tabs_env() -> Any:
    if CHROME is None:
        pytest.skip("Chrome/Chromium is not installed")
    tmp = Path(tempfile.mkdtemp(prefix="auretone-set-tabs-"))
    srv = RealSettingsServer(tmp)
    browser = _CDPBrowser()
    try:
        yield srv, browser
    finally:
        browser.close()
        srv.close()


def test_accounts_tab_actions_reorder_cooldown_and_dir_add(tabs_env: Any) -> None:
    srv, browser = tabs_env
    rt = srv.rt

    # Seed 3 accounts: US (ready, in cooldown, with tags & error), CN (ready), JP (not ready)
    us_dir = srv.tmp_dir / "data" / "accounts" / "us-main"
    cn_dir = srv.tmp_dir / "data" / "accounts" / "cn-main"
    jp_dir = srv.tmp_dir / "data" / "accounts" / "jp-unready"
    disc_dir = srv.tmp_dir / "data" / "accounts" / "hk-auto"
    for d, ready in ((us_dir, True), (cn_dir, True), (jp_dir, False)):
        d.mkdir(parents=True, exist_ok=True)
        if ready:
            (d / "session.json").write_text('{"ok":true}', encoding="utf-8")

    acc_us = rt.pool.add_account("美区主号", storefront="US", daily_limit=500, region_tags=["Hi-Res"], state_dir=str(us_dir))
    acc_cn = rt.pool.add_account("国区主号", storefront="CN", daily_limit=4000, region_tags=[], state_dir=str(cn_dir))
    acc_jp = rt.pool.add_account("日区未登", storefront="JP", daily_limit=300, region_tags=[], state_dir=str(jp_dir))

    with rt.db.write() as conn:
        conn.execute(
            "UPDATE accounts SET daily_used = 123, cooldown_until = ?, last_error = ? WHERE id = ?",
            (int(time.time()) + 300, "模拟最近错误", acc_us["id"]),
        )

    rt.logins.check_session = lambda acc_id: {
        "ok": True,
        "account_id": acc_id,
        "valid": True,
        "status": "valid",
        "summary": "模拟登录有效",
        "checked_at": int(time.time()),
    }

    async def scenario(send: Any, eval_js: Any, wait_for: Any) -> None:
        await login_and_open_settings(send, eval_js, wait_for, srv, section="accounts")
        await wait_for("document.querySelectorAll('.set-acc-row').length === 3")

        # 1. Verify region labels (美区/国区/日区), cooldown, error, custom tag, unready direct login button
        snapshot = await eval_js(
            """(() => {
              const rows = [...document.querySelectorAll('.set-acc-row')];
              return rows.map(r => ({
                id: r.dataset.accId,
                text: r.textContent,
                hasLoginBtn: Boolean(r.querySelector('[data-act="login"]')),
              }));
            })()"""
        )
        assert "美区" in snapshot[0]["text"] and "冷却中" in snapshot[0]["text"]
        assert "模拟最近错误" in snapshot[0]["text"] and "Hi-Res" in snapshot[0]["text"]
        assert "今天已用 123 / 500 首" in snapshot[0]["text"]
        assert snapshot[0]["hasLoginBtn"] is False
        assert "国区" in snapshot[1]["text"] and snapshot[1]["hasLoginBtn"] is False
        assert "日区" in snapshot[2]["text"] and snapshot[2]["hasLoginBtn"] is True

        # 2. First account menu: has 下移, 清除冷却, 编辑, 检测登录状态, 重新登录, 停用, 删除; NO 置顶 / 上移
        await eval_js(f"document.querySelector('[data-acc-id=\"{acc_us['id']}\"] [data-acc-menu]').click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        first_menu = await eval_js("[...document.querySelectorAll('.action-menu [role=\"menuitem\"]')].map(b => b.textContent.trim())")
        assert first_menu == ["编辑", "检测登录状态", "重新登录", "下移", "清除冷却", "停用", "删除"]

        # Click 清除冷却
        await eval_js("document.querySelector('.action-menu [data-menu-action=\"cooldown\"]').click()")
        await wait_for(f"!document.querySelector('[data-acc-id=\"{acc_us['id']}\"]').textContent.includes('冷却中')")

        # Click 检测登录状态
        await eval_js(f"document.querySelector('[data-acc-id=\"{acc_us['id']}\"] [data-acc-menu]').click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        await eval_js("document.querySelector('.action-menu [data-menu-action=\"check\"]').click()")
        await wait_for(f"document.querySelector('[data-acc-id=\"{acc_us['id']}\"]').textContent.includes('模拟登录有效')")

        # Click 编辑 -> opens existing accEditModal -> save new label
        await eval_js(f"document.querySelector('[data-acc-id=\"{acc_us['id']}\"] [data-acc-menu]').click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        await eval_js("document.querySelector('.action-menu [data-menu-action=\"edit\"]').click()")
        await wait_for("!document.getElementById('accEditModal').classList.contains('hidden')")
        await eval_js("document.getElementById('accEditLabel').value = '美区主号改'; document.querySelector('#accEditForm button[type=\"submit\"]').click();")
        await wait_for("document.getElementById('accEditModal').classList.contains('hidden')")
        await wait_for(f"document.querySelector('[data-acc-id=\"{acc_us['id']}\"]').textContent.includes('美区主号改')")

        # Click 重新登录 -> opens appleLoginModal then cancel
        await eval_js(f"document.querySelector('[data-acc-id=\"{acc_us['id']}\"] [data-acc-menu]').click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        await eval_js("document.querySelector('.action-menu [data-menu-action=\"relogin\"]').click()")
        await wait_for("!document.getElementById('appleLoginModal').classList.contains('hidden')")
        await eval_js("document.getElementById('appleLoginCancel').click()")
        await wait_for("document.getElementById('appleLoginModal').classList.contains('hidden')")

        # 3. Last account menu: has 置顶, 上移, NO 下移 -> click 置顶 -> moves to #1
        await eval_js(f"document.querySelector('[data-acc-id=\"{acc_jp['id']}\"] [data-acc-menu]').click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        last_menu = await eval_js("[...document.querySelectorAll('.action-menu [role=\"menuitem\"]')].map(b => b.textContent.trim())")
        assert "置顶" in last_menu and "上移" in last_menu and "下移" not in last_menu
        await eval_js("document.querySelector('.action-menu [data-menu-action=\"top\"]').click()")
        await wait_for(f"document.querySelectorAll('.set-acc-row')[0].dataset.accId === '{acc_jp['id']}'")

        # Move second item (us) down to third -> order becomes jp, cn, us
        await eval_js(f"document.querySelector('[data-acc-id=\"{acc_us['id']}\"] [data-acc-menu]').click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        await eval_js("document.querySelector('.action-menu [data-menu-action=\"down\"]').click()")
        await wait_for(f"document.querySelectorAll('.set-acc-row')[2].dataset.accId === '{acc_us['id']}'")

        # Move third item (us) up to second -> order becomes jp, us, cn
        await eval_js(f"document.querySelector('[data-acc-id=\"{acc_us['id']}\"] [data-acc-menu]').click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        await eval_js("document.querySelector('.action-menu [data-menu-action=\"up\"]').click()")
        await wait_for(f"document.querySelectorAll('.set-acc-row')[1].dataset.accId === '{acc_us['id']}'")

        # 4. Toggle disable -> shows 已停用 -> re-enable
        await eval_js(f"document.querySelector('[data-acc-id=\"{acc_cn['id']}\"] [data-acc-menu]').click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        await eval_js("document.querySelector('.action-menu [data-menu-action=\"toggle\"]').click()")
        await wait_for(f"document.querySelector('[data-acc-id=\"{acc_cn['id']}\"]').textContent.includes('已停用')")
        await eval_js(f"document.querySelector('[data-acc-id=\"{acc_cn['id']}\"] [data-acc-menu]').click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        await eval_js("document.querySelector('.action-menu [data-menu-action=\"toggle\"]').click()")
        await wait_for(f"!document.querySelector('[data-acc-id=\"{acc_cn['id']}\"]').textContent.includes('已停用')")

        # 5. Delete account requires confirm: cancel keeps, confirm deletes
        await eval_js("window.__confirmLog = []; window.confirm = (m) => { window.__confirmLog.push(m); return false; };")
        await eval_js(f"document.querySelector('[data-acc-id=\"{acc_jp['id']}\"] [data-acc-menu]').click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        await eval_js("document.querySelector('.action-menu [data-menu-action=\"delete\"]').click()")
        assert len(await eval_js("window.__confirmLog")) == 1
        assert await eval_js("document.querySelectorAll('.set-acc-row').length") == 3

        await eval_js("window.confirm = (m) => { window.__confirmLog.push(m); return true; };")
        await eval_js(f"document.querySelector('[data-acc-id=\"{acc_jp['id']}\"] [data-acc-menu]').click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        await eval_js("document.querySelector('.action-menu [data-menu-action=\"delete\"]').click()")
        await wait_for("document.querySelectorAll('.set-acc-row').length === 2")

        # 6. From directory dropdown: 自动扫描 finds hk-auto; 手动填写 opens form and adds
        disc_dir.mkdir(parents=True, exist_ok=True)
        (disc_dir / "session.json").write_text('{"ok":true}', encoding="utf-8")
        await eval_js("document.getElementById('fromDirMenuBtn').click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        dir_items = await eval_js("[...document.querySelectorAll('.action-menu [role=\"menuitem\"]')].map(b => b.textContent.trim())")
        assert dir_items == ["自动扫描", "手动填写"]
        await eval_js("document.querySelector('.action-menu [data-menu-action=\"discover\"]').click()")
        await wait_for("document.querySelectorAll('.set-acc-row').length === 3")

        await eval_js("document.getElementById('fromDirMenuBtn').click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        await eval_js("document.querySelector('.action-menu [data-menu-action=\"manual\"]').click()")
        await wait_for("!document.getElementById('manualBindBox').classList.contains('hidden')")
        await eval_js("document.getElementById('newAccLabel').value = '台区手填'; document.getElementById('newAccSf').value = 'TW'; document.getElementById('addAccBtn').click();")
        await wait_for("document.querySelectorAll('.set-acc-row').length === 4")

    asyncio.run(browser.run(scenario))
    # Verify final DB account list matches
    db_labels = [a["label"] for a in rt.pool.list_accounts()]
    assert "美区主号改" in db_labels
    assert "台区手填" in db_labels
    assert "日区未登" not in db_labels


def test_members_public_url_and_tokens_tab(tabs_env: Any) -> None:
    srv, browser = tabs_env
    rt = srv.rt

    # Create a legacy member with unset subsonic password + locked out of web (both warnings tested)
    legacy = rt.auth.create_user("oldbob", "OldBob#1234", display_name="老王", role="member", can_web_login=True)
    with rt.db.write() as conn:
        conn.execute("DELETE FROM subsonic_credentials WHERE user_id = ?", (legacy["id"],))

    async def scenario(send: Any, eval_js: Any, wait_for: Any) -> None:
        await login_and_open_settings(send, eval_js, wait_for, srv, section="members")
        await wait_for("Boolean(document.getElementById('userListBox'))")

        # 1. Self row has NO ⋯ menu; legacy member shows unset player password warning directly
        self_and_warn = await eval_js(
            f"""({{
              selfHasMenu: Boolean(document.querySelector('[data-user-id] .set-tag.ok')?.closest('.set-row')?.querySelector('[data-user-menu]')),
              legacyText: document.querySelector('[data-user-id=\"{legacy['id']}\"]')?.textContent || '',
              createHidden: document.getElementById('createUserWrap').classList.contains('hidden'),
            }})"""
        )
        assert self_and_warn["selfHasMenu"] is False
        assert "还没设置播放器密码" in self_and_warn["legacyText"]
        assert self_and_warn["createHidden"] is True

        # 2. Disable web login on legacy member via menuitemcheckbox -> "两边都登不上" warning appears directly!
        await eval_js(f"document.querySelector('[data-user-id=\"{legacy['id']}\"] [data-user-menu]').click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        cb_info = await eval_js(
            """[...document.querySelectorAll('.action-menu [role="menuitemcheckbox"]')].map(b => ({
              label: b.firstElementChild.textContent.trim(),
              checked: b.getAttribute('aria-checked'),
            }))"""
        )
        assert cb_info == [
            {"label": "允许登录网页", "checked": "true"},
            {"label": "允许点播库外歌曲", "checked": "false"},
        ]
        await eval_js("document.querySelector('.action-menu [data-menu-action=\"web_login\"]').click()")
        await wait_for(f"document.querySelector('[data-user-id=\"{legacy['id']}\"]').textContent.includes('两边都登不上')")

        # Toggle ondemand checkbox -> becomes true
        await eval_js(f"document.querySelector('[data-user-id=\"{legacy['id']}\"] [data-user-menu]').click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        await eval_js("document.querySelector('.action-menu [data-menu-action=\"ondemand\"]').click()")
        await wait_for(f"document.querySelector('[data-user-id=\"{legacy['id']}\"]').textContent.includes('可点播库外歌曲')")

        # 3. "+ 新增成员" opens form with recoverable password hint -> creates member -> shows share card!
        await eval_js("document.getElementById('toggleCreateUserBtn').click()")
        await wait_for("!document.getElementById('createUserWrap').classList.contains('hidden')")
        hint_text = await eval_js("document.getElementById('newUsrHint').textContent")
        assert "可还原的形式" in hint_text
        await eval_js(
            """(() => {
              document.getElementById('newUsrName').value = 'alice';
              document.getElementById('newUsrDisp').value = '小爱';
              document.getElementById('newUsrPass').value = 'Alice#1234';
              document.getElementById('createUserBtn').click();
            })()"""
        )
        await wait_for("!document.getElementById('shareCredBox').classList.contains('hidden')")
        assert await eval_js("document.getElementById('shareUsername').textContent") == "alice"
        assert await eval_js("document.getElementById('sharePassword').textContent") == "Alice#1234"

        # 4. Reset password via ⋯ -> opens inline reset panel -> submits -> updates share card & clears lockout warning!
        await eval_js(f"document.querySelector('[data-user-id=\"{legacy['id']}\"] [data-user-menu]').click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        await eval_js("document.querySelector('.action-menu [data-menu-action=\"reset\"]').click()")
        await wait_for(f"!document.querySelector('[data-user-id=\"{legacy['id']}\"] [data-reset-form]').classList.contains('hidden')")
        await eval_js(
            f"""(() => {{
              const row = document.querySelector('[data-user-id=\"{legacy['id']}\"]');
              row.querySelector('[data-reset-input]').value = 'NewBob#9999';
              row.querySelector('[data-reset-submit]').click();
            }})()"""
        )
        await wait_for("document.getElementById('shareUsername').textContent === 'oldbob'")
        assert await eval_js("document.getElementById('sharePassword').textContent") == "NewBob#9999"

        # 5. Disable & delete member (with confirm)
        await eval_js(f"document.querySelector('[data-user-id=\"{legacy['id']}\"] [data-user-menu]').click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        await eval_js("document.querySelector('.action-menu [data-menu-action=\"toggle\"]').click()")
        await wait_for(f"document.querySelector('[data-user-id=\"{legacy['id']}\"]').textContent.includes('已停用')")

        await eval_js("window.__confirmLog = []; window.confirm = (m) => { window.__confirmLog.push(m); return true; };")
        await eval_js(f"document.querySelector('[data-user-id=\"{legacy['id']}\"] [data-user-menu]').click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        await eval_js("document.querySelector('.action-menu [data-menu-action=\"delete\"]').click()")
        await wait_for(f"!document.querySelector('[data-user-id=\"{legacy['id']}\"]')")
        assert len(await eval_js("window.__confirmLog")) == 1

        # 6. Public base URL: collapsed row -> open -> plain HTTP warning -> save -> warning stays visible
        assert await eval_js("document.getElementById('publicUrlForm').classList.contains('hidden')") is True
        await eval_js("document.getElementById('publicUrlToggle').click()")
        await wait_for("!document.getElementById('publicUrlForm').classList.contains('hidden')")
        await eval_js("(() => { const el = document.getElementById('cfgPublicBaseUrl'); el.value = 'http://music.example.com'; el.dispatchEvent(new Event('input', {bubbles:true})); })()")
        assert "HTTP 明文" in await eval_js("document.getElementById('publicUrlWarn').textContent")
        await eval_js("document.getElementById('savePublicUrlBtn').click()")
        await wait_for("document.getElementById('publicUrlVal').textContent === 'http://music.example.com'")
        assert await eval_js("!document.getElementById('publicUrlClosedWarn').classList.contains('hidden')") is True

        # 7. External tokens: collapsed form -> create -> one-time plaintext -> revoke via ⋯ with confirm -> collapsed revoked row
        assert await eval_js("document.getElementById('createTokWrap').classList.contains('hidden')") is True
        await eval_js("document.getElementById('toggleCreateTokBtn').click()")
        await wait_for("!document.getElementById('createTokWrap').classList.contains('hidden')")
        await eval_js(
            """(() => {
              document.getElementById('newTokLabel').value = '音乐管家';
              document.getElementById('newTokScope').value = 'library_write';
              document.getElementById('createTokBtn').click();
            })()"""
        )
        await wait_for("!document.getElementById('newTokRevealBox').classList.contains('hidden')")
        raw_tok = await eval_js("document.getElementById('rawTokValue').textContent.trim()")
        assert raw_tok.startswith("at_rw_")

        # Re-open settings -> one-time plaintext is gone!
        await eval_js("document.querySelector('[data-view=\"home\"]').click()")
        await wait_for("document.querySelector('.page-title')?.textContent.includes('欢迎回来')")
        await eval_js(
            """(async () => {
              const mod = await import(document.querySelector('script[type="module"]').src);
              mod.navigate('settings', { section: 'members' });
            })()"""
        )
        await wait_for("Boolean(document.querySelector('[data-tok-menu]'))")
        assert await eval_js("document.getElementById('newTokRevealBox').classList.contains('hidden')") is True

        # Revoke token via ⋯ with confirm -> moves into collapsed "已吊销 1 个"
        await eval_js("window.__confirmLog = []; window.confirm = (m) => { window.__confirmLog.push(m); return true; };")
        await eval_js("document.querySelector('[data-tok-menu]').click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        await eval_js("document.querySelector('.action-menu [data-menu-action=\"revoke\"]').click()")
        await wait_for("Boolean(document.getElementById('revokedTokToggle'))")
        assert len(await eval_js("window.__confirmLog")) == 1
        assert "已吊销 1 个" in await eval_js("document.getElementById('revokedTokToggle').textContent")
        # Non-first set-row-btn (#revokedTokToggle) MUST have top divider border; first (#publicUrlToggle) MUST NOT
        btn_borders = await eval_js(
            """({
              revokedTop: parseFloat(getComputedStyle(document.getElementById('revokedTokToggle')).borderTopWidth),
              pubUrlTop: parseFloat(getComputedStyle(document.getElementById('publicUrlToggle')).borderTopWidth),
            })"""
        )
        assert btn_borders["revokedTop"] > 0, f"Missing top divider on revokedTokToggle: {btn_borders}"
        assert btn_borders["pubUrlTop"] == 0, f"Unexpected top border on first row publicUrlToggle: {btn_borders}"
        assert await eval_js("document.getElementById('revokedTokList').classList.contains('hidden')") is True
        await eval_js("document.getElementById('revokedTokToggle').click()")
        assert await eval_js("!document.getElementById('revokedTokList').classList.contains('hidden')") is True
        assert "音乐管家" in await eval_js("document.getElementById('revokedTokList').textContent")

    asyncio.run(browser.run(scenario))


def test_system_tab_lyrics_confirm_trash_and_versions(tabs_env: Any) -> None:
    srv, browser = tabs_env
    # Put one clearable Auretone trash item so empty button is enabled
    trash_file = srv.tmp_dir / "trash" / "20260101-000000-upgrade-test.flac"
    trash_file.parent.mkdir(parents=True, exist_ok=True)
    trash_file.write_bytes(b"0" * 2048)

    async def scenario(send: Any, eval_js: Any, wait_for: Any) -> None:
        await login_and_open_settings(send, eval_js, wait_for, srv, section="system")
        await wait_for("Boolean(document.getElementById('sysAuretoneVersion'))")
        await wait_for("!document.getElementById('emptyTrashBtn').disabled")

        sys_text = await eval_js("document.getElementById('settingsTabPanel').textContent")
        assert "Auretone" in sys_text and "Hiro" in sys_text
        assert "2.0 KB" in sys_text

        # Lyrics simplify confirm MUST explicitly state no backup / irreversible
        await eval_js("window.__confirmLog = []; window.confirm = (m) => { window.__confirmLog.push(m); return false; };")
        await eval_js("document.getElementById('setSimplifyLyricsBtn').click()")
        confirm_msgs = await eval_js("window.__confirmLog")
        assert len(confirm_msgs) == 1
        assert "不留备份" in confirm_msgs[0] and "不能撤销" in confirm_msgs[0]

        # Empty trash opens existing modal and empties trash
        await eval_js("document.getElementById('emptyTrashBtn').click()")
        await wait_for("!document.getElementById('emptyTrashModal').classList.contains('hidden')")
        await eval_js("document.getElementById('emptyTrashConfirm').click()")
        await wait_for("document.getElementById('emptyTrashModal').classList.contains('hidden')")
        await wait_for("document.getElementById('emptyTrashBtn').disabled === true")

        # Module-level busy state for "把已有歌词转成简体": persists across tab switch & audit page, blocks 2nd start, recovers on finish
        srv.simplify_calls = 0
        srv.simplify_started.clear()
        simp_rel = threading.Event()
        srv.simplify_release = simp_rel
        await eval_js("window.confirm = () => true; document.getElementById('setSimplifyLyricsBtn').click();")
        assert srv.simplify_started.wait(timeout=4.0), "simplify-lyrics request did not start"
        assert await eval_js("({ d: document.getElementById('setSimplifyLyricsBtn').disabled, t: document.getElementById('setSimplifyLyricsBtn').textContent })") == {"d": True, "t": "转换中…"}

        # Switch tab away and back -> STILL disabled and showing progress!
        await eval_js("document.querySelector('[data-settings-tab=\"accounts\"]').click()")
        await wait_for("document.querySelector('[data-settings-tab=\"accounts\"].active') !== null")
        await eval_js("document.querySelector('[data-settings-tab=\"system\"]').click()")
        await wait_for("Boolean(document.getElementById('setSimplifyLyricsBtn'))")
        assert await eval_js("({ d: document.getElementById('setSimplifyLyricsBtn').disabled, t: document.getElementById('setSimplifyLyricsBtn').textContent })") == {"d": True, "t": "转换中…"}

        # Navigate to Audit page -> auditSimplifyLyricsBtn is ALSO disabled and shows running state!
        await eval_js("document.querySelector('.nav-item[data-view=\"audit\"]').click()")
        await wait_for("Boolean(document.getElementById('auditSimplifyLyricsBtn'))")
        assert await eval_js("({ d: document.getElementById('auditSimplifyLyricsBtn').disabled, t: document.getElementById('auditSimplifyLyricsBtn').textContent })") == {"d": True, "t": "转换中…"}
        assert srv.simplify_calls == 1

        # Release -> audit button recovers, and returning to System tab also shows recovered button
        simp_rel.set()
        await wait_for("!document.getElementById('auditSimplifyLyricsBtn').disabled")
        assert await eval_js("document.getElementById('auditSimplifyLyricsBtn').textContent") == "存量歌词繁转简"
        await eval_js(
            """(async () => {
              const mod = await import(document.querySelector('script[type="module"]').src);
              mod.navigate('settings', { section: 'system' });
            })()"""
        )
        await wait_for("Boolean(document.getElementById('setSimplifyLyricsBtn'))")
        assert await eval_js("({ d: document.getElementById('setSimplifyLyricsBtn').disabled, t: document.getElementById('setSimplifyLyricsBtn').textContent })") == {"d": False, "t": "转换"}

        # Module-level busy state for "扫描音乐目录": persists across tab switch & home page, blocks 2nd start, recovers on finish
        srv.scan_calls = 0
        srv.scan_started.clear()
        scan_rel = threading.Event()
        srv.scan_release = scan_rel
        await eval_js("document.getElementById('setScanBtn').click()")
        assert srv.scan_started.wait(timeout=4.0), "library scan request did not start"
        assert await eval_js("({ d: document.getElementById('setScanBtn').disabled, t: document.getElementById('setScanBtn').textContent })") == {"d": True, "t": "扫描中…"}

        await eval_js("document.querySelector('[data-settings-tab=\"download\"]').click()")
        await wait_for("document.querySelector('[data-settings-tab=\"download\"].active') !== null")
        await eval_js("document.querySelector('[data-settings-tab=\"system\"]').click()")
        await wait_for("Boolean(document.getElementById('setScanBtn'))")
        assert await eval_js("({ d: document.getElementById('setScanBtn').disabled, t: document.getElementById('setScanBtn').textContent })") == {"d": True, "t": "扫描中…"}

        await eval_js("document.querySelector('.nav-item[data-view=\"home\"]').click()")
        await wait_for("Boolean(document.getElementById('homeScanBtn'))")
        assert await eval_js("({ d: document.getElementById('homeScanBtn').disabled, t: document.getElementById('homeScanBtn').textContent })") == {"d": True, "t": "扫描中…"}
        assert srv.scan_calls == 1

        scan_rel.set()
        await wait_for("!document.getElementById('homeScanBtn').disabled")
        assert await eval_js("document.getElementById('homeScanBtn').textContent") == "增量扫描曲库"

    asyncio.run(browser.run(scenario))


def test_lyrics_conversion_keeps_running_and_shows_up_after_a_page_reload(tabs_env: Any, monkeypatch) -> None:
    srv, browser = tabs_env
    first_batch, finish = threading.Event(), threading.Event()
    batches = [{"scanned": 200, "converted": 7, "errors": [], "has_more": True, "next_after_id": "a"}, {"scanned": 50, "converted": 2, "errors": [], "has_more": False, "next_after_id": ""}]

    def convert(**_kwargs: Any) -> dict[str, Any]:
        if len(batches) == 1:
            first_batch.set()
            assert finish.wait(timeout=20.0)
        return batches.pop(0)

    monkeypatch.setattr(srv.rt.audit, "simplify_library_lyrics", convert)
    button = "({ d: document.getElementById('setSimplifyLyricsBtn').disabled, t: document.getElementById('setSimplifyLyricsBtn').textContent })"
    note = "document.getElementById('setSimplifyLyricsNote').textContent"

    async def scenario(send: Any, eval_js: Any, wait_for: Any) -> None:
        await login_and_open_settings(send, eval_js, wait_for, srv, section="system")
        await wait_for("Boolean(document.getElementById('setSimplifyLyricsBtn'))")
        await eval_js("window.confirm = () => true; document.getElementById('setSimplifyLyricsBtn').click();")
        assert await asyncio.to_thread(first_batch.wait, 5.0)

        # A reloaded page finds the run and its progress by itself
        await eval_js("window.__oldPage = true")
        await login_and_open_settings(send, eval_js, wait_for, srv, section="system")
        assert await eval_js("window.__oldPage === undefined") is True
        await wait_for("Boolean(document.getElementById('setSimplifyLyricsBtn')) && document.getElementById('setSimplifyLyricsBtn').textContent.startsWith('转换中 200/')")
        assert (await eval_js(button))["d"] is True
        assert "可以关掉页面" in await eval_js(note)

        finish.set()
        await wait_for("!document.getElementById('setSimplifyLyricsBtn').disabled")
        assert (await eval_js(button))["t"] == "转换"
        assert "检查 250 首，转成简体 9 首" in await eval_js(note)
        assert any("歌词繁转简完成" in text for text in await eval_js("[...document.querySelectorAll('#toastStack .toast')].map(t => t.textContent)"))

    asyncio.run(browser.run(scenario))


# Lets a test hold the answer of one request in the page, act meanwhile, and then let it through.
HOLD_JS = """(() => {
  if (window.__hold) return;
  const real = window.fetch.bind(window);
  window.__hold = (method, path) => {
    window.__held = false;
    window.__gate = new Promise((r) => { window.__release = r; });
    window.__holdFor = { method, path };
  };
  window.fetch = async (url, opts) => {
    const res = await real(url, opts);
    const want = window.__holdFor;
    if (want && String(url).endsWith(want.path) && ((opts && opts.method) || 'GET') === want.method) {
      window.__holdFor = null;
      window.__held = true;
      await window.__gate;
    }
    return res;
  };
})()"""
TOASTS_JS = "[...document.querySelectorAll('#toastStack .toast')].map(t => [t.classList.contains('err') ? 'err' : 'ok', t.textContent])"


def test_requests_finishing_after_leaving_their_tab_keep_result_and_menus(tabs_env: Any) -> None:
    srv, browser = tabs_env
    rt = srv.rt
    acc_dir = srv.tmp_dir / "data" / "accounts" / "late-acc"
    acc_dir.mkdir(parents=True, exist_ok=True)
    (acc_dir / "session.json").write_text('{"ok":true}', encoding="utf-8")
    rt.pool.add_account("晚到账号", storefront="US", daily_limit=500, state_dir=str(acc_dir))
    rt.auth.create_user("latecarl", "LateCarl#1", display_name="小卡", role="member", can_web_login=False)

    async def scenario(send: Any, eval_js: Any, wait_for: Any) -> None:
        async def tab(name: str) -> None:
            await eval_js(f"document.querySelector('[data-settings-tab=\"{name}\"]').click()")

        async def leave_then_release(submit_js: str, method: str, path: str) -> list[Any]:
            """Submit on the open tab, move to 下载 before the answer arrives, return the toasts shown."""
            await eval_js("document.getElementById('toastStack').innerHTML = ''")
            await eval_js(f"window.__hold('{method}', '{path}')")
            await eval_js(submit_js)
            await wait_for("window.__held === true")
            await tab("download")
            await eval_js("window.__release()")
            await wait_for("document.querySelectorAll('#toastStack .toast').length > 0")
            await asyncio.sleep(0.25)
            return await eval_js(TOASTS_JS)

        await login_and_open_settings(send, eval_js, wait_for, srv, section="accounts")
        await eval_js(HOLD_JS)

        # 1. A menu that is taller than the screen scrolls inside itself without closing
        await send("Emulation.setDeviceMetricsOverride", {"width": 390, "height": 260, "deviceScaleFactor": 1, "mobile": True})
        await wait_for("innerHeight === 260 && Boolean(document.querySelector('[data-acc-menu]'))")
        await asyncio.sleep(0.3)  # the resize itself closes menus, so let it pass first
        await eval_js("document.querySelector('[data-acc-menu]').click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        moved = await eval_js(
            "(() => { const m = document.querySelector('.action-menu'); m.scrollTop = 30; return { top: m.scrollTop, room: m.scrollHeight - m.clientHeight }; })()"
        )
        assert moved["top"] > 0, f"the menu must really scroll for this check: {moved}"
        await asyncio.sleep(0.2)
        assert await eval_js("Boolean(document.querySelector('.action-menu'))") is True
        await eval_js("document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))")
        await send("Emulation.setDeviceMetricsOverride", {"width": 1440, "height": 900, "deviceScaleFactor": 1, "mobile": False})
        await wait_for("innerHeight === 900")
        await asyncio.sleep(0.3)

        # 2. The account list arriving late does not close a menu opened on 成员
        await eval_js("document.querySelector('[data-acc-menu]').click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        await eval_js("window.__hold('GET', '/api/accounts')")
        await eval_js("document.querySelector('.action-menu [data-menu-action=\"toggle\"]').click()")
        await wait_for("window.__held === true")
        await tab("members")
        await eval_js("document.querySelector('[data-user-menu]').click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        await eval_js("window.__release()")
        await asyncio.sleep(0.25)
        assert await eval_js("Boolean(document.querySelector('.action-menu'))") is True
        await eval_js("document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))")

        # 3. New token: no false error, and the one-time text is still there on return
        await eval_js("document.getElementById('toggleCreateTokBtn').click(); document.getElementById('newTokLabel').value = '晚到令牌'")
        toasts = await leave_then_release("document.getElementById('createTokBtn').click()", "POST", "/api/api-tokens")
        assert toasts == [["ok", "令牌已创建，回到「成员」页可以看到"]]
        await tab("members")
        assert (await eval_js("document.getElementById('rawTokValue').textContent.trim()")).startswith("at_ro_")
        assert "晚到令牌" in await eval_js("document.getElementById('tokListBox').textContent")

        # 4. New member: same, the login card is still there on return
        await eval_js(
            """(() => {
              document.getElementById('toggleCreateUserBtn').click();
              document.getElementById('newUsrName').value = 'latedora';
              document.getElementById('newUsrDisp').value = '小朵';
              document.getElementById('newUsrPass').value = 'LateDora#1';
            })()"""
        )
        toasts = await leave_then_release("document.getElementById('createUserBtn').click()", "POST", "/api/users")
        assert [t[0] for t in toasts] == ["ok"], toasts
        await tab("members")
        assert await eval_js("document.getElementById('shareUsername').textContent") == "latedora"
        assert await eval_js("document.getElementById('createUserWrap').classList.contains('hidden')") is True

        # 5. Outside address
        await eval_js("document.getElementById('publicUrlToggle').click(); document.getElementById('cfgPublicBaseUrl').value = 'https://late.example.com'")
        toasts = await leave_then_release("document.getElementById('savePublicUrlBtn').click()", "PATCH", "/api/settings")
        assert toasts == [["ok", "外网访问地址已保存"]]
        await tab("members")
        assert await eval_js("document.getElementById('publicUrlVal').textContent") == "https://late.example.com"

        # 6. Account added by folder
        await tab("accounts")
        await eval_js(
            f"document.getElementById('newAccLabel').value = '晚到目录'; document.getElementById('newAccStateDir').value = {json.dumps(str(acc_dir.parent / 'late-dir'))}"
        )
        toasts = await leave_then_release("document.getElementById('addAccBtn').click()", "POST", "/api/accounts")
        assert toasts == [["ok", "已添加账号「晚到目录」"]]
        await tab("accounts")
        await wait_for("document.getElementById('accListBox').textContent.includes('晚到目录')")

        # 7. Leaving the settings page altogether: say plainly that the token text is gone
        await tab("members")
        await eval_js("document.getElementById('toastStack').innerHTML = ''; window.__hold('POST', '/api/api-tokens')")
        await eval_js("document.getElementById('createTokBtn').click()")
        await wait_for("window.__held === true")
        await eval_js("document.querySelector('[data-view=\"home\"]').click()")
        await eval_js("window.__release()")
        await wait_for("document.querySelectorAll('#toastStack .toast').length > 0")
        await asyncio.sleep(0.2)
        toasts = await eval_js(TOASTS_JS)
        assert len(toasts) == 1 and toasts[0][0] == "ok" and "重新建一个" in toasts[0][1], toasts

    asyncio.run(browser.run(scenario))


def test_menu_keyboard_bounds_savebar_clearance_and_responsive_layout(tabs_env: Any) -> None:
    srv, browser = tabs_env
    rt = srv.rt
    # Ensure enough accounts so the bottom-most account sits near the bottom of the viewport
    existing = rt.pool.list_accounts()
    for i in range(max(0, 8 - len(existing))):
        d = srv.tmp_dir / "data" / "accounts" / f"extra-{i}"
        d.mkdir(parents=True, exist_ok=True)
        (d / "session.json").write_text('{"ok":true}', encoding="utf-8")
        rt.pool.add_account(f"测试号 {i + 1}", storefront="US", daily_limit=500, state_dir=str(d))

    artifacts_dir = os.environ.get("CANVAS_TASK_ARTIFACTS")

    async def scenario(send: Any, eval_js: Any, wait_for: Any) -> None:
        # 1. Tab keyboard navigation (ArrowRight / ArrowLeft) + aria-selected
        await login_and_open_settings(send, eval_js, wait_for, srv, section="accounts")
        await eval_js("document.querySelector('[data-settings-tab=\"accounts\"]').focus()")
        await eval_js("document.querySelector('[data-settings-tab=\"accounts\"]').dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowRight', bubbles: true }))")
        assert await eval_js("document.querySelector('[data-settings-tab=\"download\"]').getAttribute('aria-selected')") == "true"
        await eval_js("document.querySelector('[data-settings-tab=\"download\"]').dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowLeft', bubbles: true }))")
        assert await eval_js("document.querySelector('[data-settings-tab=\"accounts\"]').getAttribute('aria-selected')") == "true"

        # 2. Action menu keyboard navigation (ArrowDown, ArrowUp, Escape restores focus) & click outside / scroll closes
        await eval_js("document.querySelectorAll('[data-acc-menu]')[0].click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        first_focus = await eval_js("document.activeElement.textContent.trim()")
        assert first_focus == "编辑"
        await eval_js("document.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowDown', bubbles: true }))")
        assert await eval_js("document.activeElement.textContent.trim()") == "检测登录状态"
        await eval_js("document.dispatchEvent(new KeyboardEvent('keydown', { key: 'ArrowUp', bubbles: true }))")
        assert await eval_js("document.activeElement.textContent.trim()") == "编辑"
        await eval_js("document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))")
        assert await eval_js("document.querySelector('.action-menu')") is None
        assert await eval_js("document.activeElement === document.querySelectorAll('[data-acc-menu]')[0]") is True

        # Click outside closes menu
        await eval_js("document.querySelectorAll('[data-acc-menu]')[0].click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        await eval_js("document.querySelector('.page-title').dispatchEvent(new PointerEvent('pointerdown', { bubbles: true }))")
        assert await eval_js("document.querySelector('.action-menu')") is None

        # Scroll closes menu
        await eval_js("document.querySelectorAll('[data-acc-menu]')[0].click()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        await eval_js("document.getElementById('mainCanvas').scrollTop = 40; document.getElementById('mainCanvas').dispatchEvent(new Event('scroll'));")
        assert await eval_js("document.querySelector('.action-menu')") is None

        # 3. Menu opened on bottom-most account flips upward and does NOT overlap player bar or leave viewport
        await send("Emulation.setDeviceMetricsOverride", {"width": 1440, "height": 720, "deviceScaleFactor": 1, "mobile": False})
        await eval_js("(() => { const btns = document.querySelectorAll('[data-acc-menu]'); const last = btns[btns.length - 1]; last.scrollIntoView({ block: 'end' }); })()")
        await asyncio.sleep(0.08)
        await eval_js("(() => { const btns = document.querySelectorAll('[data-acc-menu]'); btns[btns.length - 1].click(); })()")
        await wait_for("Boolean(document.querySelector('.action-menu'))")
        bounds = await eval_js(
            """(() => {
              const m = document.querySelector('.action-menu').getBoundingClientRect();
              const p = document.getElementById('playerBar').getBoundingClientRect();
              const btns = document.querySelectorAll('[data-acc-menu]');
              const t = btns[btns.length - 1].getBoundingClientRect();
              return { mTop: m.top, mBottom: m.bottom, mLeft: m.left, mRight: m.right, pTop: p.top, tTop: t.top, vw: innerWidth, vh: innerHeight };
            })()"""
        )
        assert bounds["mTop"] >= 4
        assert bounds["mLeft"] >= 4 and bounds["mRight"] <= bounds["vw"] - 4
        assert bounds["mBottom"] <= bounds["pTop"], f"Menu overlapped desktop playerBar: {bounds}"
        await eval_js("document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))")

        # 4. Save bar exact bounds on desktop (1440px):
        #    - Clean state: no extra bottom padding on #settingsShell
        #    - Dirty state + expanded 高级 + scrolled to bottom: lastRow.bottom <= barTop AND 0 <= playerTop - barBottom <= 16
        #    - Taller save bar with failure error message: STILL holds!
        await eval_js("document.querySelector('[data-settings-tab=\"download\"]').click()")
        await wait_for("Boolean(document.getElementById('cfgWriteLrc'))")
        clean_pad = await eval_js("parseFloat(getComputedStyle(document.getElementById('settingsShell')).paddingBottom)")
        assert clean_pad == 0, f"Unexpected extra whitespace when clean: {clean_pad}"

        # Also verify .set-row-btn divider on Playback tab (#cfgChartSfsToggle is 2nd row -> must have border-top)
        await eval_js("document.querySelector('[data-settings-tab=\"playback\"]').click()")
        await wait_for("Boolean(document.getElementById('cfgChartSfsToggle'))")
        chart_border = await eval_js("parseFloat(getComputedStyle(document.getElementById('cfgChartSfsToggle')).borderTopWidth)")
        assert chart_border > 0, f"Missing divider between storefront select and chart picker: {chart_border}"

        await eval_js("document.querySelector('[data-settings-tab=\"download\"]').click()")
        await wait_for("Boolean(document.getElementById('cfgWriteLrc'))")
        await eval_js("document.getElementById('cfgWriteLrc').click()")
        await wait_for("!document.getElementById('settingsSaveBar').classList.contains('hidden')")
        await eval_js("document.getElementById('settingsAdvToggle').click()")
        await eval_js("(() => { const c = document.getElementById('mainCanvas'); c.scrollTop = c.scrollHeight; })()")
        await asyncio.sleep(0.08)
        desk_bar = await eval_js(
            """(() => {
              const bar = document.getElementById('settingsSaveBar').getBoundingClientRect();
              const p = document.getElementById('playerBar').getBoundingClientRect();
              const lastRow = document.getElementById('cfgTMax').closest('.set-row').getBoundingClientRect();
              return { barTop: bar.top, barBottom: bar.bottom, barH: bar.height, pTop: p.top, lastBottom: lastRow.bottom };
            })()"""
        )
        assert 0 <= desk_bar["pTop"] - desk_bar["barBottom"] <= 16, f"Desktop save bar gap out of 0-16px: {desk_bar}"
        assert desk_bar["lastBottom"] <= desk_bar["barTop"], f"Save bar covered last setting on desktop: {desk_bar}"

        # Inject a multi-line save error -> save bar grows taller -> re-scroll and re-verify!
        srv.fail_next_settings_patch = "保存失败：这是一段较长的错误提示，用于验证保存条变高后依然紧贴播放条上方，并且滚到底部时不会遮挡最后一项设置。"
        await eval_js("document.getElementById('saveSettingsBtn').click()")
        await wait_for("!document.getElementById('settingsSaveErr').classList.contains('hidden')")
        await eval_js("(() => { const c = document.getElementById('mainCanvas'); c.scrollTop = c.scrollHeight; })()")
        await asyncio.sleep(0.08)
        desk_err_bar = await eval_js(
            """(() => {
              const bar = document.getElementById('settingsSaveBar').getBoundingClientRect();
              const p = document.getElementById('playerBar').getBoundingClientRect();
              const lastRow = document.getElementById('cfgTMax').closest('.set-row').getBoundingClientRect();
              return { barTop: bar.top, barBottom: bar.bottom, barH: bar.height, pTop: p.top, lastBottom: lastRow.bottom };
            })()"""
        )
        assert desk_err_bar["barH"] > desk_bar["barH"], f"Expected taller save bar with error: {desk_err_bar} vs {desk_bar}"
        assert 0 <= desk_err_bar["pTop"] - desk_err_bar["barBottom"] <= 16, f"Desktop error save bar gap out of 0-16px: {desk_err_bar}"
        assert desk_err_bar["lastBottom"] <= desk_err_bar["barTop"], f"Desktop error save bar covered last setting: {desk_err_bar}"

        # 5. Check forbidden jargon across all 5 tabs
        jargon = ["ISRC", "解耦", "防风控", "入队", "映射区服", "最小权限", "GET"]
        for tab_id in ("accounts", "download", "playback", "members", "system"):
            await eval_js(f"document.querySelector('[data-settings-tab=\"{tab_id}\"]').click()")
            await wait_for(f"document.querySelector('[data-settings-tab=\"{tab_id}\"].active') !== null")
            text = await eval_js("document.querySelector('.settings-shell').textContent")
            for w in jargon:
                assert w not in text, f"Forbidden jargon {w!r} found on tab {tab_id}"

        # 6. Responsive check at 320, 390, 768, 1440: zero horizontal overflow on all 5 tabs, plus 44px & 16px on mobile
        for width, height, is_mobile in ((320, 640, True), (390, 844, True), (768, 900, True), (1440, 900, False)):
            await send("Emulation.setDeviceMetricsOverride", {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": is_mobile})
            for tab_id in ("accounts", "download", "playback", "members", "system"):
                await eval_js(f"document.querySelector('[data-settings-tab=\"{tab_id}\"]').click()")
                await wait_for(f"document.querySelector('[data-settings-tab=\"{tab_id}\"].active') !== null")
                if tab_id == "download":
                    await eval_js("if (document.getElementById('settingsAdvBody').classList.contains('hidden')) document.getElementById('settingsAdvToggle').click()")
                elif tab_id == "playback":
                    await eval_js("if (document.getElementById('cfgChartSfs').classList.contains('hidden')) document.getElementById('cfgChartSfsToggle').click()")
                await asyncio.sleep(0.05)

                metrics = await eval_js(
                    f"""(() => {{
                      const overflow = document.documentElement.scrollWidth - document.documentElement.clientWidth;
                      const canvas = document.getElementById('mainCanvas');
                      const canvasOverflow = canvas ? (canvas.scrollWidth - canvas.clientWidth) : 0;
                      const smallHits = [];
                      const smallInputs = [];
                      if ({'true' if is_mobile else 'false'}) {{
                        const shell = document.querySelector('.settings-shell');
                        shell.querySelectorAll('button, select, input, [role="tab"]').forEach(el => {{
                          const cs = getComputedStyle(el);
                          if (cs.display === 'none' || cs.visibility === 'hidden' || el.closest('.hidden')) return;
                          const r = el.getBoundingClientRect();
                          if (r.width === 0 && r.height === 0) return;
                          // For checkbox inside .set-chart-chip, the clickable label is checked
                          if (el.type === 'checkbox' && el.getAttribute('role') !== 'switch') {{
                            const lbl = el.closest('label');
                            if (lbl && lbl.getBoundingClientRect().height < 43.5) smallHits.push(lbl.textContent.trim() + ':' + lbl.getBoundingClientRect().height);
                            return;
                          }}
                          if (r.height < 43.5) smallHits.push((el.id || el.className) + ':' + r.height.toFixed(1));
                          if ((el.tagName === 'SELECT' || (el.tagName === 'INPUT' && el.type !== 'checkbox'))) {{
                            const fs = parseFloat(cs.fontSize);
                            if (fs < 16) smallInputs.push((el.id || el.className) + ':' + fs);
                          }}
                        }});
                      }}
                      return {{ overflow, canvasOverflow, smallHits, smallInputs }};
                    }})()"""
                )
                assert metrics["overflow"] <= 1, f"Horizontal overflow at {width}px on {tab_id}: {metrics}"
                assert metrics["canvasOverflow"] <= 1, f"Canvas overflow at {width}px on {tab_id}: {metrics}"
                assert metrics["smallHits"] == [], f"Tap targets < 44px at {width}px on {tab_id}: {metrics['smallHits']}"
                assert metrics["smallInputs"] == [], f"Inputs/selects < 16px at {width}px on {tab_id}: {metrics['smallInputs']}"

            # On mobile 390px also verify save bar (normal + error-expanded) & menu clearance above m-mini-player + mobileTabBar and menu item >= 44px
            if width == 390:
                await eval_js("document.querySelector('[data-settings-tab=\"download\"]').click()")
                await wait_for("Boolean(document.getElementById('cfgTMax'))")
                await eval_js("if (document.getElementById('settingsAdvBody').classList.contains('hidden')) document.getElementById('settingsAdvToggle').click()")
                await eval_js("(() => { const c = document.getElementById('mainCanvas'); c.scrollTop = c.scrollHeight; })()")
                await asyncio.sleep(0.08)
                mob_bar = await eval_js(
                    """(() => {
                      const bar = document.getElementById('settingsSaveBar').getBoundingClientRect();
                      const mini = document.getElementById('mobileMiniPlayer').getBoundingClientRect();
                      const lastRow = document.getElementById('cfgTMax').closest('.set-row').getBoundingClientRect();
                      return { barTop: bar.top, barBottom: bar.bottom, barH: bar.height, miniTop: mini.top, lastBottom: lastRow.bottom };
                    })()"""
                )
                # Currently still has the error banner from step 4 (taller bar)!
                assert 0 <= mob_bar["miniTop"] - mob_bar["barBottom"] <= 16, f"Mobile error save bar gap out of 0-16px: {mob_bar}"
                assert mob_bar["lastBottom"] <= mob_bar["barTop"], f"Mobile error save bar covered last setting: {mob_bar}"

                # Clear error by toggling and re-toggling a clean edit -> verify normal save bar too
                await eval_js("document.getElementById('discardSettingsBtn').click()")
                await wait_for("document.getElementById('settingsSaveBar').classList.contains('hidden')")
                assert await eval_js("parseFloat(getComputedStyle(document.getElementById('settingsShell')).paddingBottom)") == 0
                await eval_js("document.getElementById('cfgWriteLrc').click()")
                await wait_for("!document.getElementById('settingsSaveBar').classList.contains('hidden')")
                await eval_js("(() => { const c = document.getElementById('mainCanvas'); c.scrollTop = c.scrollHeight; })()")
                await asyncio.sleep(0.08)
                mob_norm_bar = await eval_js(
                    """(() => {
                      const bar = document.getElementById('settingsSaveBar').getBoundingClientRect();
                      const mini = document.getElementById('mobileMiniPlayer').getBoundingClientRect();
                      const lastRow = document.getElementById('cfgTMax').closest('.set-row').getBoundingClientRect();
                      return { barTop: bar.top, barBottom: bar.bottom, barH: bar.height, miniTop: mini.top, lastBottom: lastRow.bottom };
                    })()"""
                )
                assert 0 <= mob_norm_bar["miniTop"] - mob_norm_bar["barBottom"] <= 16, f"Mobile save bar gap out of 0-16px: {mob_norm_bar}"
                assert mob_norm_bar["lastBottom"] <= mob_norm_bar["barTop"], f"Mobile save bar covered last setting: {mob_norm_bar}"

                await eval_js("document.querySelector('[data-settings-tab=\"accounts\"]').click()")
                await wait_for("document.querySelectorAll('[data-acc-menu]').length > 0")
                await eval_js("(() => { const btns = document.querySelectorAll('[data-acc-menu]'); btns[btns.length - 1].scrollIntoView({ block: 'end' }); })()")
                await asyncio.sleep(0.08)
                await eval_js("(() => { const btns = document.querySelectorAll('[data-acc-menu]'); btns[btns.length - 1].click(); })()")
                await wait_for("Boolean(document.querySelector('.action-menu'))")
                mob_menu = await eval_js(
                    """(() => {
                      const m = document.querySelector('.action-menu').getBoundingClientRect();
                      const mini = document.getElementById('mobileMiniPlayer').getBoundingClientRect();
                      const minItemH = Math.min(...[...document.querySelectorAll('.action-menu [role="menuitem"]')].map(b => b.getBoundingClientRect().height));
                      return { mTop: m.top, mBottom: m.bottom, miniTop: mini.top, minItemH };
                    })()"""
                )
                assert mob_menu["mTop"] >= 4
                assert mob_menu["mBottom"] <= mob_menu["miniTop"], f"Mobile menu covered by mini player: {mob_menu}"
                assert mob_menu["minItemH"] >= 43.5, f"Mobile menu item < 44px: {mob_menu}"
                await eval_js("document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))")

            # Optional visual verification screenshots into $CANVAS_TASK_ARTIFACTS
            if artifacts_dir and width in (1440, 390):
                out_dir = Path(artifacts_dir)
                out_dir.mkdir(parents=True, exist_ok=True)
                for theme in ("light", "dark"):
                    await eval_js(f"document.documentElement.setAttribute('data-theme', '{theme}')")
                    for tab_id in ("accounts", "download", "playback", "members", "system"):
                        if theme == "dark" and tab_id != "download":
                            continue
                        await eval_js(f"document.querySelector('[data-settings-tab=\"{tab_id}\"]').click()")
                        await wait_for(f"document.querySelector('[data-settings-tab=\"{tab_id}\"].active') !== null")
                        await asyncio.sleep(0.05)
                        shot = await send("Page.captureScreenshot", {"format": "png"})
                        import base64
                        (out_dir / f"verify-{width}-{theme}-{tab_id}.png").write_bytes(base64.b64decode(shot["data"]))
                await eval_js("document.documentElement.removeAttribute('data-theme')")

        await send("Emulation.clearDeviceMetricsOverride")

    asyncio.run(browser.run(scenario))
