"""Tests for Subsonic web-password sync toggle, legacy migration, leak prevention, and brute-force rate limiting."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from backend.app import create_app
from backend.auth import RETIRED_SUBSONIC_MAX_PER_USER, RETIRED_SUBSONIC_TTL_SECS, RetiredSubsonicPasswords
from backend.config import AuretoneConfig
from backend.db import Database
from backend.ratelimit import (
    SUBSONIC_LOCKOUT_SECS,
    SUBSONIC_MAX_FAILURES,
    WEB_LOCKOUT_SECS,
    WEB_MAX_FAILURES,
    AuthRateLimiter,
)

ADMIN = ("admin", "admin-password")
MEMBER = ("family", "family-password")
NS = "{http://subsonic.org/restapi}"


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make_app(tmp_path: Path, *, clock: FakeClock | None = None):
    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        admin_user=ADMIN[0],
        admin_password=ADMIN[1],
        start_worker=False,
    )
    app = create_app(cfg)
    rt = app.state.rt
    rt.auth.create_user(*MEMBER)
    if clock is not None:
        rt.rate_limiter = AuthRateLimiter(clock=clock)
        rt.auth.retired_subsonic = RetiredSubsonicPasswords(clock=clock)
    return app


def _login(app: Any, creds: tuple[str, str]) -> TestClient:
    cli = TestClient(app)
    resp = cli.post("/api/auth/login", json={"username": creds[0], "password": creds[1]})
    assert resp.status_code == 200, resp.text
    return cli


def _subsonic_ping(client: TestClient, username: str, *, password: str | None = None, token_secret: str | None = None, salt: str = "s1a2l3", enc: bool = False, fmt: str = "json", headers: dict[str, str] | None = None):
    params: dict[str, str] = {"u": username, "v": "1.16.1", "c": "Arpeggi", "f": fmt}
    if token_secret is not None:
        params["t"] = hashlib.md5((token_secret + salt).encode("utf-8")).hexdigest()
        params["s"] = salt
    elif password is not None:
        params["p"] = ("enc:" + password.encode("utf-8").hex()) if enc else password
    return client.get("/rest/ping", params=params, headers=headers)


# ---- Legacy database migration ---------------------------------------------


def test_legacy_subsonic_credentials_migration_preserves_existing_passwords(tmp_path: Path) -> None:
    db_path = tmp_path / "auretone.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE users (
            id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
            display_name TEXT NOT NULL DEFAULT '', password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'member', is_active INTEGER NOT NULL DEFAULT 1,
            can_ondemand_download INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
        );
        CREATE TABLE subsonic_credentials (
            user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            subsonic_password TEXT NOT NULL,
            created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
        );
        INSERT INTO users VALUES ('u1', 'alice', 'Alice', 'hash', 'admin', 1, 0, 10, 10);
        INSERT INTO subsonic_credentials VALUES ('u1', 'ExistingDedicatedPass22', 10, 10);
        """
    )
    conn.close()

    # Running Database init twice is idempotent and preserves existing credentials with sync=0.
    for _ in range(2):
        db = Database(db_path)
    with db.read() as rconn:
        row = rconn.execute("SELECT subsonic_password, sync_web_password FROM subsonic_credentials WHERE user_id = 'u1'").fetchone()
    assert row["subsonic_password"] == "ExistingDedicatedPass22"
    assert row["sync_web_password"] == 0


# ---- Sync toggle lifecycle & auth modes ------------------------------------


def test_sync_toggle_enable_disable_auth_modes_and_wrong_password(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    rt = app.state.rt
    with _login(app, ADMIN) as admin, TestClient(app) as anon:
        # Default: sync is off and GET returns dedicated password with no-store.
        init = admin.get("/api/me/subsonic")
        assert init.status_code == 200
        assert init.headers["cache-control"] == "no-store"
        cred0 = init.json()["credential"]
        assert cred0["sync_web_password"] is False
        dedicated0 = cred0["password"]
        assert dedicated0 and dedicated0 != ADMIN[1]

        # Enabling sync with wrong password or missing password fails and changes nothing.
        for bad_body in (
            {"sync_web_password": True, "current_password": "wrong-pass"},
            {"sync_web_password": True},
            {"sync_web_password": True, "current_password": ""},
        ):
            r = admin.patch("/api/me/subsonic", json=bad_body)
            assert r.status_code == 401
            assert ADMIN[1] not in r.text
        after_bad = admin.get("/api/me/subsonic").json()["credential"]
        assert after_bad["sync_web_password"] is False
        assert after_bad["password"] == dedicated0
        assert _subsonic_ping(anon, ADMIN[0], password=dedicated0).json()["subsonic-response"]["status"] == "ok"
        assert _subsonic_ping(anon, ADMIN[0], password=ADMIN[1]).json()["subsonic-response"]["status"] == "failed"

        # Enabling sync with the right current password succeeds, never returns plaintext in response or GET.
        en = admin.patch("/api/me/subsonic", json={"sync_web_password": True, "current_password": ADMIN[1]})
        assert en.status_code == 200
        assert en.headers["cache-control"] == "no-store"
        assert en.json()["credential"]["sync_web_password"] is True
        assert en.json()["credential"]["password"] is None
        assert ADMIN[1] not in en.text

        fetched = admin.get("/api/me/subsonic")
        assert fetched.status_code == 200
        assert fetched.headers["cache-control"] == "no-store"
        assert fetched.json()["credential"]["sync_web_password"] is True
        assert fetched.json()["credential"]["password"] is None
        assert ADMIN[1] not in fetched.text
        assert ADMIN[1] not in json.dumps(admin.get("/api/users").json())

        # All three Subsonic auth formats work with the web password; old dedicated password stops working.
        assert _subsonic_ping(anon, ADMIN[0], token_secret=ADMIN[1]).json()["subsonic-response"]["status"] == "ok"
        assert _subsonic_ping(anon, ADMIN[0], password=ADMIN[1]).json()["subsonic-response"]["status"] == "ok"
        assert _subsonic_ping(anon, ADMIN[0], password=ADMIN[1], enc=True).json()["subsonic-response"]["status"] == "ok"
        assert _subsonic_ping(anon, ADMIN[0], password=dedicated0).json()["subsonic-response"]["status"] == "failed"

        # Disabling via PATCH immediately replaces DB password with a fresh random one.
        dis = admin.patch("/api/me/subsonic", json={"sync_web_password": False})
        assert dis.status_code == 200
        assert dis.headers["cache-control"] == "no-store"
        cred1 = dis.json()["credential"]
        assert cred1["sync_web_password"] is False
        dedicated1 = cred1["password"]
        assert dedicated1 and dedicated1 != ADMIN[1] and dedicated1 != dedicated0

        # Web password must no longer exist in subsonic_credentials table and must fail Subsonic auth.
        with rt.db.read() as conn:
            db_row = conn.execute(
                "SELECT subsonic_password, sync_web_password FROM subsonic_credentials WHERE user_id = ?",
                (admin.get("/api/auth/me").json()["user"]["id"],),
            ).fetchone()
        assert db_row["sync_web_password"] == 0
        assert db_row["subsonic_password"] == dedicated1
        assert db_row["subsonic_password"] != ADMIN[1]
        assert _subsonic_ping(anon, ADMIN[0], password=ADMIN[1]).json()["subsonic-response"]["status"] == "failed"
        assert _subsonic_ping(anon, ADMIN[0], password=dedicated1).json()["subsonic-response"]["status"] == "ok"

        # Re-enabling sync and calling POST /api/me/subsonic/reset also turns off sync and erases web password.
        assert admin.patch("/api/me/subsonic", json={"sync_web_password": True, "current_password": ADMIN[1]}).status_code == 200
        reset_resp = admin.post("/api/me/subsonic/reset")
        assert reset_resp.status_code == 200
        assert reset_resp.headers["cache-control"] == "no-store"
        cred2 = reset_resp.json()["credential"]
        assert cred2["sync_web_password"] is False
        assert cred2["password"] and cred2["password"] != ADMIN[1]
        assert _subsonic_ping(anon, ADMIN[0], password=ADMIN[1]).json()["subsonic-response"]["status"] == "failed"
        assert _subsonic_ping(anon, ADMIN[0], password=cred2["password"]).json()["subsonic-response"]["status"] == "ok"


def test_sync_follows_self_change_and_admin_reset_and_keeps_unsynced_behavior(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with _login(app, ADMIN) as admin, _login(app, MEMBER) as member, TestClient(app) as anon:
        # Member enables sync; Admin leaves sync OFF.
        admin_dedicated = admin.get("/api/me/subsonic").json()["credential"]["password"]
        assert member.patch("/api/me/subsonic", json={"sync_web_password": True, "current_password": MEMBER[1]}).status_code == 200
        member_id = member.get("/api/auth/me").json()["user"]["id"]

        # 1) Member changes own web password -> Subsonic password updates atomically; old fails, new works.
        upd = member.patch("/api/auth/me", json={"current_password": MEMBER[1], "new_password": "member-pass-v2"})
        assert upd.status_code == 200
        assert _subsonic_ping(anon, MEMBER[0], password=MEMBER[1]).json()["subsonic-response"]["status"] == "failed"
        assert _subsonic_ping(anon, MEMBER[0], token_secret="member-pass-v2").json()["subsonic-response"]["status"] == "ok"
        assert _subsonic_ping(anon, MEMBER[0], password="member-pass-v2", enc=True).json()["subsonic-response"]["status"] == "ok"
        assert member.get("/api/me/subsonic").json()["credential"] == {
            **member.get("/api/me/subsonic").json()["credential"],
            "sync_web_password": True,
            "password": None,
        }

        # 2) Admin resets member password -> synced Subsonic password updates to new password; old fails.
        rst = admin.patch(f"/api/users/{member_id}", json={"reset_password": "member-pass-v3"})
        assert rst.status_code == 200
        assert _subsonic_ping(anon, MEMBER[0], password="member-pass-v2").json()["subsonic-response"]["status"] == "failed"
        assert _subsonic_ping(anon, MEMBER[0], token_secret="member-pass-v3").json()["subsonic-response"]["status"] == "ok"

        # 3) Disabling a synced user blocks Subsonic immediately, while preserving the credential so re-enabling restores access.
        assert admin.patch(f"/api/users/{member_id}", json={"is_active": False}).status_code == 200
        assert _subsonic_ping(anon, MEMBER[0], password="member-pass-v3").json()["subsonic-response"]["status"] == "failed"
        assert admin.patch(f"/api/users/{member_id}", json={"is_active": True}).status_code == 200
        assert _subsonic_ping(anon, MEMBER[0], password="member-pass-v3").json()["subsonic-response"]["status"] == "ok"

        # 4) Unsynced admin changes own web password -> old dedicated password is revoked as before.
        assert admin.patch("/api/auth/me", json={"current_password": ADMIN[1], "new_password": "admin-pass-v2"}).status_code == 200
        assert _subsonic_ping(anon, ADMIN[0], password=admin_dedicated).json()["subsonic-response"]["status"] == "failed"
        assert _subsonic_ping(anon, ADMIN[0], password="admin-pass-v2").json()["subsonic-response"]["status"] == "failed"


def test_api_tokens_forbidden_and_422_never_echoes_passwords(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with _login(app, ADMIN) as admin, TestClient(app) as bot:
        for scope in ("read_only", "library_write"):
            raw = admin.post("/api/api-tokens", json={"label": f"tok-{scope}", "scope": scope}).json()["raw_token"]
            hdrs = {"Authorization": f"Bearer {raw}"}
            assert bot.get("/api/me/subsonic", headers=hdrs).status_code == 403
            assert bot.patch("/api/me/subsonic", json={"sync_web_password": True, "current_password": ADMIN[1]}, headers=hdrs).status_code == 403
            assert bot.post("/api/me/subsonic/reset", headers=hdrs).status_code == 403

        # 422 validation errors on auth/subsonic/users endpoints must never echo submitted passwords.
        secret = "SuperSecretNotIn422!"
        r1 = bot.post("/api/auth/login", json={"password": secret})
        assert r1.status_code == 422 and secret not in r1.text
        r2 = admin.patch("/api/me/subsonic", json={"sync_web_password": "not-a-bool-list", "current_password": secret})
        assert r2.status_code == 422 and secret not in r2.text
        r3 = admin.patch("/api/auth/me", json={"current_password": secret, "new_password": ["invalid-type"]})
        assert r3.status_code == 422 and secret not in r3.text
        r4 = admin.post("/api/users", json={"password": secret})
        assert r4.status_code == 422 and secret not in r4.text


# ---- Brute-force rate limiting ---------------------------------------------


def test_web_login_rate_limit_unknown_user_consistency_xff_ignored_and_recovery(tmp_path: Path) -> None:
    clock = FakeClock()
    app = _make_app(tmp_path, clock=clock)
    with TestClient(app) as client:
        # Spoofing a different X-Forwarded-For on every request must NOT bypass the rate limit.
        for i in range(WEB_MAX_FAILURES):
            r = client.post(
                "/api/auth/login",
                json={"username": "admin", "password": f"wrong-{i}"},
                headers={"X-Forwarded-For": f"203.0.113.{i + 1}"},
            )
            assert r.status_code == 401
            assert r.json()["error"]["message"] == "用户名或密码错误"

        # Next attempt is blocked with 429, Retry-After header, and Chinese wait time (even with valid password or different casing).
        blocked = client.post(
            "/api/auth/login",
            json={"username": "ADMIN", "password": ADMIN[1]},
            headers={"X-Forwarded-For": "198.51.100.99"},
        )
        assert blocked.status_code == 429
        assert int(blocked.headers["retry-after"]) == WEB_LOCKOUT_SECS
        err = blocked.json()["error"]
        assert err["code"] == "rate_limited"
        assert "5 分钟" in err["message"]

        # Nonexistent username behaves identically (same 401 message, same 429 lockout).
        for i in range(WEB_MAX_FAILURES):
            r = client.post("/api/auth/login", json={"username": "ghost-user", "password": f"bad-{i}"})
            assert r.status_code == 401
            assert r.json()["error"]["message"] == "用户名或密码错误"
        ghost_blocked = client.post("/api/auth/login", json={"username": "ghost-user", "password": "any"})
        assert ghost_blocked.status_code == 429
        assert ghost_blocked.json()["error"]["code"] == "rate_limited"

        # Another username ("family") is unaffected and can still log in.
        ok_other = client.post("/api/auth/login", json={"username": MEMBER[0], "password": MEMBER[1]})
        assert ok_other.status_code == 200

        # Halfway through lockout, countdown reflects remaining time.
        clock.advance(125)
        still_blocked = client.post("/api/auth/login", json={"username": "admin", "password": ADMIN[1]})
        assert still_blocked.status_code == 429
        assert int(still_blocked.headers["retry-after"]) == WEB_LOCKOUT_SECS - 125
        assert "2 分 55 秒" in still_blocked.json()["error"]["message"]

        # After lockout expires, valid login succeeds immediately.
        clock.advance(WEB_LOCKOUT_SECS)
        recovered = client.post("/api/auth/login", json={"username": ADMIN[0], "password": ADMIN[1]})
        assert recovered.status_code == 200


def test_subsonic_rate_limit_isolated_from_web_and_returns_valid_envelope(tmp_path: Path) -> None:
    clock = FakeClock()
    app = _make_app(tmp_path, clock=clock)
    with _login(app, ADMIN) as admin, TestClient(app) as client:
        dedicated = admin.get("/api/me/subsonic").json()["credential"]["password"]

        # Trigger Subsonic lockout with SUBSONIC_MAX_FAILURES failed attempts.
        for i in range(SUBSONIC_MAX_FAILURES):
            resp = _subsonic_ping(client, ADMIN[0], password=f"stale-{i}")
            assert resp.status_code == 200
            body = resp.json()["subsonic-response"]
            assert body["status"] == "failed" and body["error"]["code"] == 40
            assert "而非网页登录密码" not in body["error"]["message"]

        # Locked Subsonic request returns a valid Subsonic JSON/XML envelope (HTTP 200, status="failed"), NOT bare HTTP 429.
        locked_json = _subsonic_ping(client, ADMIN[0], password=dedicated, fmt="json")
        assert locked_json.status_code == 200
        jbody = locked_json.json()["subsonic-response"]
        assert jbody["status"] == "failed" and jbody["error"]["code"] == 0
        assert "分钟" in jbody["error"]["message"] or "秒" in jbody["error"]["message"]

        locked_xml = _subsonic_ping(client, ADMIN[0], password=dedicated, fmt="xml")
        assert locked_xml.status_code == 200
        assert locked_xml.headers["content-type"].startswith("text/xml")
        root = ET.fromstring(locked_xml.text)
        assert root.attrib["status"] == "failed"
        assert root.find(f"{NS}error").attrib["code"] == "0"  # type: ignore[union-attr]

        # Nonexistent user on /rest/* gets the exact same failure & lockout treatment.
        for i in range(SUBSONIC_MAX_FAILURES):
            assert _subsonic_ping(client, "nonexistent", password=f"bad-{i}").json()["subsonic-response"]["error"]["code"] == 40
        assert _subsonic_ping(client, "nonexistent", password="bad").json()["subsonic-response"]["error"]["code"] == 0

        # CRITICAL: Subsonic lockout for "admin" must NOT lock out web login for "admin"!
        web_ok = client.post("/api/auth/login", json={"username": ADMIN[0], "password": ADMIN[1]})
        assert web_ok.status_code == 200

        # Conversely, locking out web login for "family" must NOT lock out "family" on Subsonic!
        family_cred = _login(app, MEMBER).get("/api/me/subsonic").json()["credential"]
        family_pw = MEMBER[1] if family_cred["sync_web_password"] else family_cred["password"]
        for i in range(WEB_MAX_FAILURES):
            assert client.post("/api/auth/login", json={"username": MEMBER[0], "password": f"bad-{i}"}).status_code == 401
        assert client.post("/api/auth/login", json={"username": MEMBER[0], "password": MEMBER[1]}).status_code == 429
        assert _subsonic_ping(client, MEMBER[0], password=family_pw).json()["subsonic-response"]["status"] == "ok"

        # After short Subsonic lockout (60s) expires, valid Subsonic auth recovers.
        clock.advance(SUBSONIC_LOCKOUT_SECS + 1)
        assert _subsonic_ping(client, ADMIN[0], password=dedicated).json()["subsonic-response"]["status"] == "ok"


def test_current_password_verification_endpoints_are_rate_limited(tmp_path: Path) -> None:
    clock = FakeClock()
    app = _make_app(tmp_path, clock=clock)
    with _login(app, ADMIN) as admin, _login(app, MEMBER) as member:
        # 1) PATCH /api/auth/me (changing password/username) rate-limits bad current_password.
        for i in range(WEB_MAX_FAILURES):
            r = admin.patch("/api/auth/me", json={"current_password": f"bad-{i}", "new_password": "new-password-123"})
            assert r.status_code == 401
        locked = admin.patch("/api/auth/me", json={"current_password": ADMIN[1], "new_password": "new-password-123"})
        assert locked.status_code == 429
        assert "retry-after" in locked.headers

        # Updating only display_name does NOT require current_password and is not blocked.
        dn = admin.patch("/api/auth/me", json={"display_name": "Boss"})
        assert dn.status_code == 200 and dn.json()["user"]["display_name"] == "Boss"

        # 2) PATCH /api/me/subsonic (enabling sync) rate-limits bad current_password.
        for i in range(WEB_MAX_FAILURES):
            r = member.patch("/api/me/subsonic", json={"sync_web_password": True, "current_password": f"wrong-{i}"})
            assert r.status_code == 401
        locked_sync = member.patch("/api/me/subsonic", json={"sync_web_password": True, "current_password": MEMBER[1]})
        assert locked_sync.status_code == 429
        assert "retry-after" in locked_sync.headers

        # After lockout expires, enabling sync succeeds.
        clock.advance(WEB_LOCKOUT_SECS + 1)
        ok_sync = member.patch("/api/me/subsonic", json={"sync_web_password": True, "current_password": MEMBER[1]})
        assert ok_sync.status_code == 200 and ok_sync.json()["credential"]["sync_web_password"] is True


def test_rate_limiter_capacity_cap_and_thread_safety() -> None:
    clock = FakeClock()
    limiter = AuthRateLimiter(max_entries=50, clock=clock)

    # Concurrent failures across threads must stay consistent and bounded.
    errors: list[Exception] = []

    def worker(tid: int) -> None:
        try:
            for i in range(40):
                limiter.record_failure("web", f"10.0.{tid}.{i}", f"user-{tid}-{i}")
                limiter.check("web", f"10.0.{tid}.{i}", f"user-{tid}-{i}")
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(t,)) for t in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert len(limiter._buckets) <= 50


def test_rate_limiter_evicts_unlocked_entries_before_active_locks() -> None:
    clock = FakeClock()
    limiter = AuthRateLimiter(max_entries=10, clock=clock)

    # Lock out "admin" first.
    for _ in range(WEB_MAX_FAILURES):
        limiter.record_failure("web", "192.0.2.1", "admin")
    assert limiter.check("web", "192.0.2.1", "admin") == WEB_LOCKOUT_SECS

    # Flood far more than max_entries random usernames with 1 failure each (unlocked).
    for i in range(50):
        limiter.record_failure("web", "192.0.2.1", f"flood-user-{i}")

    # Capacity stays bounded AND the active lockout for "admin" must still be intact.
    assert len(limiter._buckets) <= 10
    assert limiter.check("web", "192.0.2.1", "admin") == WEB_LOCKOUT_SECS

    # Even if every slot is actively locked, soonest-expiring lock is evicted first while keeping newest locks.
    for i in range(12):
        clock.advance(1)
        for _ in range(WEB_MAX_FAILURES):
            limiter.record_failure("web", "192.0.2.2", f"locked-user-{i}")
    assert len(limiter._buckets) <= 10
    assert limiter.check("web", "192.0.2.2", "locked-user-11") > 0


# ---- Retired Subsonic passwords & non-resetting Subsonic sliding window ----


def test_retired_subsonic_passwords_exempt_stale_players_across_all_rotation_paths(tmp_path: Path) -> None:
    clock = FakeClock()
    app = _make_app(tmp_path, clock=clock)
    rt = app.state.rt

    def assert_retired_never_locks(client: TestClient, username: str, stale: str, current: str | None) -> None:
        """Retry stale password far beyond SUBSONIC_MAX_FAILURES across t+s, p, and enc:."""
        for i in range(SUBSONIC_MAX_FAILURES + 5):
            mode = i % 3
            if mode == 0:
                resp = _subsonic_ping(client, username, token_secret=stale, salt=f"s{i}")
            elif mode == 1:
                resp = _subsonic_ping(client, username, password=stale)
            else:
                resp = _subsonic_ping(client, username, password=stale, enc=True)
            body = resp.json()["subsonic-response"]
            assert body["status"] == "failed" and body["error"]["code"] == 40
        if current is not None:
            assert _subsonic_ping(client, username, token_secret=current).json()["subsonic-response"]["status"] == "ok"
            assert _subsonic_ping(client, username, password=current).json()["subsonic-response"]["status"] == "ok"
            assert _subsonic_ping(client, username, password=current, enc=True).json()["subsonic-response"]["status"] == "ok"

    with _login(app, ADMIN) as admin, _login(app, MEMBER) as member, TestClient(app) as client:
        member_id = member.get("/api/auth/me").json()["user"]["id"]

        # Scenario 1: Enable sync (replaces dedicated password with web password).
        dedicated_0 = member.post("/api/me/subsonic/reset").json()["credential"]["password"]
        assert member.patch("/api/me/subsonic", json={"sync_web_password": True, "current_password": MEMBER[1]}).status_code == 200
        assert_retired_never_locks(client, MEMBER[0], dedicated_0, MEMBER[1])

        # Scenario 2: Self password change while synced (replaces synced web password).
        assert member.patch("/api/auth/me", json={"current_password": MEMBER[1], "new_password": "member-pw-2"}).status_code == 200
        assert_retired_never_locks(client, MEMBER[0], MEMBER[1], "member-pw-2")

        # Scenario 3: Admin password reset while synced.
        assert admin.patch(f"/api/users/{member_id}", json={"reset_password": "member-pw-3"}).status_code == 200
        assert_retired_never_locks(client, MEMBER[0], "member-pw-2", "member-pw-3")

        # Scenario 4: Disable sync (replaces synced web password with new random dedicated password).
        with _login(app, (MEMBER[0], "member-pw-3")) as member2:
            dis = member2.patch("/api/me/subsonic", json={"sync_web_password": False})
            assert dis.status_code == 200
            dedicated_1 = dis.json()["credential"]["password"]
            assert_retired_never_locks(client, MEMBER[0], "member-pw-3", dedicated_1)

            # Scenario 5: Regenerate dedicated password via POST /api/me/subsonic/reset.
            rst = member2.post("/api/me/subsonic/reset")
            assert rst.status_code == 200
            dedicated_2 = rst.json()["credential"]["password"]
            assert_retired_never_locks(client, MEMBER[0], dedicated_1, dedicated_2)

            # Scenario 6: Unsynced account changes web password -> credential deleted, old dedicated pw retired.
            assert member2.patch("/api/auth/me", json={"current_password": "member-pw-3", "new_password": "member-pw-4"}).status_code == 200
            assert_retired_never_locks(client, MEMBER[0], dedicated_2, None)

        # Max-3 retention: dedicated_0 (oldest, >3 rotations ago) was evicted and now counts toward rate limit.
        assert len(rt.auth.retired_subsonic.get(member_id)) == RETIRED_SUBSONIC_MAX_PER_USER

        # Genuine wrong passwords STILL trigger lockout for the same user.
        for i in range(SUBSONIC_MAX_FAILURES):
            assert _subsonic_ping(client, MEMBER[0], password=f"real-wrong-{i}").json()["subsonic-response"]["error"]["code"] == 40
        assert _subsonic_ping(client, MEMBER[0], password="real-wrong-after").json()["subsonic-response"]["error"]["code"] == 0

        # After 7-day TTL expires, retired passwords are purged from memory.
        clock.advance(RETIRED_SUBSONIC_TTL_SECS + 1)
        assert rt.auth.retired_subsonic.get(member_id) == []

        # Disabling or deleting a user immediately clears their retired passwords.
        admin_old = admin.get("/api/me/subsonic").json()["credential"]["password"]
        assert admin.post("/api/me/subsonic/reset").status_code == 200
        assert admin_old in rt.auth.retired_subsonic.get(admin.get("/api/auth/me").json()["user"]["id"])

        created = admin.post("/api/users", json={"username": "tempuser", "password": "temp-password"}).json()["user"]
        rt.auth.reset_subsonic_credential(created["id"])
        assert "temp-password" in rt.auth.retired_subsonic.get(created["id"])
        assert admin.patch(f"/api/users/{created['id']}", json={"is_active": False}).status_code == 200
        assert rt.auth.retired_subsonic.get(created["id"]) == []

        assert admin.patch(f"/api/users/{created['id']}", json={"is_active": True}).status_code == 200
        rt.auth.get_or_create_subsonic_credential(created["id"])
        rt.auth.reset_subsonic_credential(created["id"])
        assert len(rt.auth.retired_subsonic.get(created["id"])) == 1
        assert admin.delete(f"/api/users/{created['id']}").status_code == 200
        assert rt.auth.retired_subsonic.get(created["id"]) == []


def test_subsonic_interleaved_successes_do_not_clear_failure_window(tmp_path: Path) -> None:
    clock = FakeClock()
    app = _make_app(tmp_path, clock=clock)
    with _login(app, ADMIN) as admin, TestClient(app) as client:
        dedicated = admin.get("/api/me/subsonic").json()["credential"]["password"]

        # Interleave valid player requests with wrong password guesses within the 60s window.
        for i in range(SUBSONIC_MAX_FAILURES):
            bad = _subsonic_ping(client, ADMIN[0], password=f"guess-{i}")
            assert bad.json()["subsonic-response"]["error"]["code"] == 40
            if i < SUBSONIC_MAX_FAILURES - 1:
                ok = _subsonic_ping(client, ADMIN[0], token_secret=dedicated, salt=f"ok{i}")
                assert ok.json()["subsonic-response"]["status"] == "ok"

        # Despite all the valid interleaved requests, the 10th failure still locks the Subsonic bucket.
        locked = _subsonic_ping(client, ADMIN[0], token_secret=dedicated)
        assert locked.status_code == 200
        assert locked.json()["subsonic-response"]["status"] == "failed"
        assert locked.json()["subsonic-response"]["error"]["code"] == 0

        # Web login remains unaffected and still clears failures on web success.
        for i in range(WEB_MAX_FAILURES - 1):
            assert client.post("/api/auth/login", json={"username": ADMIN[0], "password": f"web-bad-{i}"}).status_code == 401
        assert client.post("/api/auth/login", json={"username": ADMIN[0], "password": ADMIN[1]}).status_code == 200
        # Counter was cleared on web login success, so WEB_MAX_FAILURES - 1 more bad attempts do not lock yet.
        for i in range(WEB_MAX_FAILURES - 1):
            assert client.post("/api/auth/login", json={"username": ADMIN[0], "password": f"web-bad2-{i}"}).status_code == 401
        assert client.post("/api/auth/login", json={"username": ADMIN[0], "password": ADMIN[1]}).status_code == 200


