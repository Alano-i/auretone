"""Account pool: interactive Hiro login (fake CLI on a real PTY), reordering, session checks, and auth guards."""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Iterator

import pytest
from fastapi.testclient import TestClient

from backend.app import create_app
from backend.config import AuretoneConfig

FAKE_HIRO = Path(__file__).resolve().parent / "fake_hiro.py"
PASSWORD = "correct horse"
LOGINS = "/api/accounts/login-sessions"


class Env:
    def __init__(self, client: TestClient, cfg: AuretoneConfig, log: Path) -> None:
        self.client, self.cfg, self.log = client, cfg, log
        self.rt = client.app.state.rt

    def start(self, email: str, password: str = PASSWORD, **body: Any) -> dict[str, Any]:
        payload = {"label": "测试账号", "email": email, "password": password, **body}
        res = self.client.post(LOGINS, json=payload)
        assert res.status_code == 200, res.text
        return res.json()["session"]

    def wait(self, sid: str, *statuses: str, timeout: float = 15) -> dict[str, Any]:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            sess = self.client.get(f"{LOGINS}/{sid}").json()["session"]
            if sess["status"] in statuses:
                return sess
            time.sleep(0.05)
        raise AssertionError(f"never reached {statuses}, last: {sess}")

    def calls(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def wait_call(self) -> dict[str, Any]:
        end = time.monotonic() + 10
        while time.monotonic() < end:
            if calls := self.calls():
                return calls[-1]
            time.sleep(0.05)
        raise AssertionError("fake hiro never started")

    def accounts(self) -> list[dict[str, Any]]:
        return self.client.get("/api/accounts").json()["accounts"]

    def assert_clean(self) -> None:
        """No staging dirs, password files or live child processes are left."""
        assert list(self.cfg.accounts_dir.glob(".login_*")) == []
        for call in self.calls():
            assert not Path(call["pw_file"]).exists()
            assert not _alive(call["pid"])
        for path in self.cfg.data_dir.rglob("*"):
            if path.is_file():
                assert PASSWORD.encode() not in path.read_bytes(), path

    def seed(self, name: str, storefront: str, **extra: Any) -> dict[str, Any]:
        sdir = self.cfg.accounts_dir / name
        sdir.mkdir()
        (sdir / "session.json").write_text(json.dumps({"storefront": storefront, **extra}))
        res = self.client.post("/api/accounts", json={"label": name, "state_dir": str(sdir), "priority": 50})
        return res.json()["account"]


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    hiro = tmp_path / "hiro"
    hiro.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_HIRO}" "$@"\n')
    hiro.chmod(0o755)
    log = tmp_path / "hiro-login.jsonl"
    monkeypatch.setenv("FAKE_HIRO_LOGIN_LOG", str(log))
    monkeypatch.setenv("AURETONE_ADMIN_PASSWORD", "must-not-reach-hiro")
    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        hiro_bin=str(hiro),
        admin_user="",
        admin_password="",
        start_worker=False,
    )
    with TestClient(create_app(cfg)) as client:
        assert client.post("/api/auth/setup", json={"username": "admin", "password": "admin-pass"}).status_code == 200
        yield Env(client, cfg, log)


# ---- Interactive login ------------------------------------------------------


def test_new_account_without_2fa(env: Env) -> None:
    sess = env.start("tw@example.com", label="台区主号")
    assert sess["status"] in ("starting", "succeeded") and not sess["is_relogin"]
    done = env.wait(sess["id"], "succeeded", "failed")
    assert done["status"] == "succeeded", done
    acc = done["account"]
    assert (acc["label"], acc["storefront"], acc["state_ready"]) == ("台区主号", "TW", True)
    assert Path(acc["state_dir"]) == env.cfg.accounts_dir.resolve() / acc["id"]
    # Listing also runs directory discovery, which must not register the same dir twice.
    assert [a["id"] for a in env.accounts()] == [acc["id"]]

    call = env.calls()[0]
    assert call["isatty"] and call["pw_ok"] and call["pw_mode"] == 0o600 and not call["env_leak"]
    assert PASSWORD not in " ".join(call["argv"])
    assert "--no-library-init" in call["argv"] and "--two-factor" not in call["argv"]
    env.assert_clean()


def test_library_init_and_preset_code_are_forwarded(env: Env) -> None:
    sess = env.start("2fa.jp@example.com", no_library_init=False, two_factor_code="123 456")
    assert env.wait(sess["id"], "succeeded", "failed", "awaiting_2fa")["status"] == "succeeded"
    argv = env.calls()[0]["argv"]
    assert "--no-library-init" not in argv
    assert argv[argv.index("--two-factor") + 1] == "123456"


@pytest.mark.parametrize("email", ["2fa.hk@example.com", "2fa.zh.hk@example.com"])
def test_new_account_with_pty_2fa(env: Env, email: str) -> None:
    sid = env.start(email, label="港区")["id"]
    env.wait(sid, "awaiting_2fa")
    assert not Path(env.calls()[0]["pw_file"]).exists()  # already gone while the user looks for the code
    assert env.accounts() == []

    assert env.client.post(f"{LOGINS}/{sid}/2fa", json={"code": "12ab"}).status_code == 400
    res = env.client.post(f"{LOGINS}/{sid}/2fa", json={"code": "123456"})
    assert res.json()["session"]["status"] == "verifying"
    assert env.client.post(f"{LOGINS}/{sid}/2fa", json={"code": "123456"}).status_code == 409

    done = env.wait(sid, "succeeded", "failed", "awaiting_2fa")
    assert done["status"] == "succeeded", done
    assert done["account"]["storefront"] == "HK"
    assert [a["id"] for a in env.accounts()] == [done["account"]["id"]]
    env.assert_clean()


def test_wrong_password_fails_without_leaks(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    bad = "s3cr3t-Pa$$"
    sid = env.start("us@example.com", password=bad)["id"]
    done = env.wait(sid, "failed")
    assert done["error"] == "Apple ID 或密码不正确"
    assert "-5000" in done["error_detail"]
    for text in (json.dumps(done), env.client.get(f"{LOGINS}/{sid}").text, caplog.text, json.dumps(env.calls())):
        assert bad not in text and "tok-secret-1" not in text
    assert env.accounts() == [] and list(env.cfg.accounts_dir.iterdir()) == []
    env.assert_clean()


def test_wrong_2fa_code_fails_cleanly(env: Env) -> None:
    sid = env.start("2fa@example.com")["id"]
    env.wait(sid, "awaiting_2fa")
    env.client.post(f"{LOGINS}/{sid}/2fa", json={"code": "654321"})
    done = env.wait(sid, "failed")
    assert "验证码" in done["error"]
    assert "654321" not in json.dumps(done)
    assert env.accounts() == []
    env.assert_clean()


def test_malformed_request_never_echoes_password(env: Env) -> None:
    res = env.client.post(LOGINS, json={"password": "leaky-pass"})  # missing email => 422
    assert res.status_code == 422 and "leaky-pass" not in res.text
    for body in ({"email": "nope"}, {"email": "--state@x.y"}, {"password": "a\nb"}, {"label": " "}):
        res = env.client.post(LOGINS, json={"label": "x", "email": "a@b.co", "password": "leaky-pass", **body})
        assert res.status_code == 400 and "leaky-pass" not in res.text
    assert env.calls() == []


@pytest.mark.parametrize("email", ["2fa@example.com", "hang@example.com"])
def test_cancel_kills_process_and_cleans_up(env: Env, email: str) -> None:
    sid = env.start(email)["id"]
    pid = env.wait_call()["pid"]
    assert _alive(pid)
    res = env.client.delete(f"{LOGINS}/{sid}")
    assert res.json()["session"]["status"] == "cancelled"
    # DELETE returns only once everything is released, even if the child ignores SIGTERM.
    env.assert_clean()
    assert env.accounts() == []
    assert env.client.delete(f"{LOGINS}/{sid}").json()["session"]["status"] == "cancelled"
    assert env.client.delete(f"{LOGINS}/lgn_nope").status_code == 404


def test_login_expires(env: Env) -> None:
    env.cfg.login_timeout_secs = 1.0
    sid = env.start("2fa@example.com")["id"]
    assert "超时" in env.wait(sid, "expired")["error"]
    env.assert_clean()


def test_shutdown_and_startup_clean_up(env: Env) -> None:
    env.start("hang@example.com")
    pid = env.wait_call()["pid"]
    env.rt.logins.shutdown()
    assert not _alive(pid)
    env.assert_clean()
    res = env.client.post(LOGINS, json={"label": "x", "email": "us@example.com", "password": PASSWORD})
    assert res.status_code == 503

    # Leftovers of a SIGKILLed server are swept on the next boot; real accounts are untouched.
    env.seed("us-main", "US")
    (env.cfg.accounts_dir / ".login_dead").mkdir()
    (env.cfg.accounts_dir / ".login_dead.pw").write_text("x")
    create_app(env.cfg)
    assert [p.name for p in env.cfg.accounts_dir.iterdir()] == ["us-main"]


def test_relogin_keeps_settings_and_clears_errors(env: Env) -> None:
    acc = env.seed("us-main", "US")
    env.client.patch(
        f"/api/accounts/{acc['id']}", json={"label": "美区主号", "priority": 30, "daily_limit": 321, "region_tags": ["主力"]}
    )
    env.rt.pool.record_failure(acc["id"], "boom", rate_limited=True)
    assert env.accounts()[0]["in_cooldown"]

    sid = env.start("2fa.jp@example.com", account_id=acc["id"], label="被忽略的别名")["id"]
    env.wait(sid, "awaiting_2fa")
    dup = env.client.post(LOGINS, json={"email": "us@example.com", "password": PASSWORD, "account_id": acc["id"]})
    assert dup.status_code == 409
    env.client.post(f"{LOGINS}/{sid}/2fa", json={"code": "123456"})
    done = env.wait(sid, "succeeded", "failed")
    assert done["is_relogin"] and done["status"] == "succeeded", done

    [now] = env.accounts()
    kept = ("id", "state_dir", "enabled")
    assert {k: now[k] for k in kept} == {k: acc[k] for k in kept}
    assert (now["label"], now["priority"], now["daily_limit"], now["region_tags"]) == ("美区主号", 30, 321, ["主力"])
    assert (now["storefront"], now["in_cooldown"], now["last_error"], now["consecutive_errors"]) == ("JP", False, "", 0)
    env.assert_clean()


def test_unsuccessful_relogin_keeps_previous_session(env: Env) -> None:
    acc = env.seed("us-main", "US")
    session_file = Path(acc["state_dir"]) / "session.json"
    before = session_file.read_bytes()
    sid = env.start("hang@example.com", account_id=acc["id"])["id"]
    env.wait_call()
    while session_file.read_bytes() == before:  # the fake corrupts it before hanging
        time.sleep(0.02)
    env.client.delete(f"{LOGINS}/{sid}")
    assert session_file.read_bytes() == before
    assert env.accounts()[0]["state_ready"]
    env.assert_clean()


# ---- Auth guards --------------------------------------------------------------


def test_only_human_admin_may_use_login_sessions(env: Env) -> None:
    sid = env.start("2fa@example.com")["id"]
    env.wait(sid, "awaiting_2fa")
    calls = [
        ("POST", LOGINS, {"label": "x", "email": "us@example.com", "password": PASSWORD}),
        ("GET", f"{LOGINS}/{sid}", None),
        ("POST", f"{LOGINS}/{sid}/2fa", {"code": "123456"}),
        ("DELETE", f"{LOGINS}/{sid}", None),
    ]
    env.client.post("/api/users", json={"username": "kid", "password": "kid-pass"})
    anon, member = TestClient(env.client.app), TestClient(env.client.app)
    member.post("/api/auth/login", json={"username": "kid", "password": "kid-pass"})
    for scope in ("read_only", "library_write"):
        raw = env.client.post("/api/api-tokens", json={"label": scope, "scope": scope}).json()["raw_token"]
        headers = {"Authorization": f"Bearer {raw}"}
        for method, url, body in calls:
            assert anon.request(method, url, json=body, headers=headers).status_code == 403
            # A token is refused even when an admin cookie rides along.
            assert env.client.request(method, url, json=body, headers=headers).status_code == 403
        for url in ("/api/accounts/reorder", "/api/accounts/acc_x/check-session"):
            assert anon.post(url, json={"account_ids": ["x"]}, headers=headers).status_code == 403
    for method, url, body in calls:
        assert member.request(method, url, json=body).status_code == 403
        assert anon.request(method, url, json=body).status_code == 401
    assert member.post("/api/accounts/reorder", json={"account_ids": ["x"]}).status_code == 403
    # None of the refused calls had an effect; the admin session still works.
    assert env.client.get(f"{LOGINS}/{sid}").json()["session"]["status"] == "awaiting_2fa"
    assert len(env.calls()) == 1


# ---- Reorder, check, edit, delete ----------------------------------------------


def test_reorder_drives_candidate_priority(env: Env) -> None:
    us, tw, hk = (env.seed(n, sf)["id"] for n, sf in (("us", "US"), ("tw", "TW"), ("hk", "HK")))

    def reorder(ids: list[str]) -> Any:
        return env.client.post("/api/accounts/reorder", json={"account_ids": ids})

    res = reorder([hk, us, tw]).json()["accounts"]
    assert [(a["id"], a["priority"]) for a in res] == [(hk, 10), (us, 20), (tw, 30)]
    assert [a["id"] for a in env.rt.pool.select_candidates()] == [hk, us, tw]
    assert [a["id"] for a in env.rt.pool.select_candidates(preferred_storefront="TW")] == [tw, hk, us]

    assert [a["id"] for a in reorder([tw]).json()["accounts"]] == [tw, hk, us]  # unlisted keep their order
    for ids, status in (([], 400), ([us, us], 400), ([hk, "acc_nope"], 404)):
        res = reorder(ids)
        assert res.status_code == status and res.json()["error"]["message"]
    assert [a["id"] for a in env.accounts()] == [tw, hk, us]


@pytest.mark.parametrize(
    ("fake_status", "expected"), [("valid", "valid"), ("expired", "expired"), ("error", "unknown"), ("rejected", "unknown")]
)
def test_check_session(env: Env, fake_status: str, expected: str) -> None:
    acc = env.seed("main", "US")
    (Path(acc["state_dir"]) / "session.json").write_text(
        json.dumps({"storefront": "143463-1,29", "fake_status": fake_status, "passwordToken": "tok-secret-1"})
    )
    res = env.client.post(f"/api/accounts/{acc['id']}/check-session")
    body = res.json()
    assert (body["ok"], body["status"], body["valid"]) == (True, expected, expected == "valid")
    assert body["state_ready"] and body["storefront"] == "HK" and body["summary"] and body["checked_at"]
    assert "tok-secret-1" not in res.text
    with env.rt.db.read() as conn:
        assert conn.execute("SELECT storefront FROM accounts").fetchone()[0] == "HK"


def test_check_session_not_logged_in_or_missing(env: Env) -> None:
    acc = env.client.post("/api/accounts", json={"label": "空"}).json()["account"]
    body = env.client.post(f"/api/accounts/{acc['id']}/check-session").json()
    assert (body["status"], body["valid"], body["state_ready"]) == ("not_ready", False, False)
    assert env.client.post("/api/accounts/acc_nope/check-session").status_code == 404


def test_edit_and_delete_account(env: Env) -> None:
    acc = env.seed("us-main", "US")
    patch = {"label": "新别名", "daily_limit": 120, "region_tags": ["美区", "备用"]}
    got = env.client.patch(f"/api/accounts/{acc['id']}", json=patch).json()["account"]
    assert {k: got[k] for k in patch} == patch

    assert env.client.delete(f"/api/accounts/{acc['id']}").status_code == 200
    # Directory discovery on the next listing must not bring the deleted account back.
    assert env.accounts() == []
    [parked] = env.cfg.accounts_dir.iterdir()
    assert parked.name.startswith(".removed_us-main_") and (parked / "session.json").is_file()
