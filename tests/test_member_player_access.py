"""Tests for direct member player access, per-member web login control, public_base_url, dynamic Secure cookie, and API docs toggle."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from backend.app import create_app
from backend.auth import RetiredSubsonicPasswords, hash_password, hash_session_token
from backend.config import AuretoneConfig
from backend.db import Database
from backend.ratelimit import SUBSONIC_MAX_FAILURES, WEB_MAX_FAILURES, AuthRateLimiter

ADMIN = ("admin", "admin-password")
ROOT = Path(__file__).resolve().parent.parent


class FakeClock:
    def __init__(self, start: float = 2000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _make_app(
    tmp_path: Path,
    *,
    cookie_secure: bool = False,
    enable_api_docs: bool = False,
    seed_admin: bool = True,
    clock: FakeClock | None = None,
):
    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        admin_user=ADMIN[0] if seed_admin else "",
        admin_password=ADMIN[1] if seed_admin else "",
        cookie_secure=cookie_secure,
        enable_api_docs=enable_api_docs,
        start_worker=False,
    )
    app = create_app(cfg)
    if clock is not None:
        app.state.rt.rate_limiter = AuthRateLimiter(clock=clock)
        app.state.rt.auth.retired_subsonic = RetiredSubsonicPasswords(clock=clock)
    return app


def _login(app: Any, creds: tuple[str, str]) -> TestClient:
    cli = TestClient(app)
    resp = cli.post("/api/auth/login", json={"username": creds[0], "password": creds[1]})
    assert resp.status_code == 200, resp.text
    return cli


def _subsonic_ping(
    client: TestClient,
    username: str,
    *,
    password: str | None = None,
    token_secret: str | None = None,
    salt: str = "salt42",
    enc: bool = False,
):
    params: dict[str, str] = {"u": username, "v": "1.16.1", "c": "Arpeggi", "f": "json"}
    if token_secret is not None:
        params["t"] = hashlib.md5((token_secret + salt).encode("utf-8")).hexdigest()
        params["s"] = salt
    elif password is not None:
        params["p"] = ("enc:" + password.encode("utf-8").hex()) if enc else password
    return client.get("/rest/ping", params=params)


def _ping_ok(client: TestClient, username: str, secret: str) -> None:
    assert _subsonic_ping(client, username, token_secret=secret).json()["subsonic-response"]["status"] == "ok"
    assert _subsonic_ping(client, username, password=secret).json()["subsonic-response"]["status"] == "ok"
    assert _subsonic_ping(client, username, password=secret, enc=True).json()["subsonic-response"]["status"] == "ok"


def _ping_fail_code(client: TestClient, username: str, secret: str) -> int:
    body = _subsonic_ping(client, username, token_secret=secret).json()["subsonic-response"]
    assert body["status"] == "failed", body
    return int(body["error"]["code"])


# ---- 1. Direct member player access & admin safety -------------------------


def test_new_member_can_use_subsonic_immediately_in_all_auth_formats(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with _login(app, ADMIN) as admin, TestClient(app) as anon:
        created = admin.post(
            "/api/users",
            json={
                "username": "friend1",
                "display_name": "朋友一号",
                "password": "member-init-pass",
                "role": "member",
                "can_web_login": False,
            },
        )
        assert created.status_code == 200, created.text
        user = created.json()["user"]
        assert user["role"] == "member"
        assert user["can_web_login"] is False
        assert user["effective_can_web_login"] is False
        assert user["subsonic_status"] == "synced"
        assert "member-init-pass" not in created.text

        # Without ever signing into the web UI, t+s, p, and enc: all work on /rest/ping.
        _ping_ok(anon, "friend1", "member-init-pass")


def test_existing_member_reset_activates_player_and_retires_old_secret(tmp_path: Path) -> None:
    clock = FakeClock()
    app = _make_app(tmp_path, clock=clock)
    rt = app.state.rt
    with _login(app, ADMIN) as admin, TestClient(app) as anon:
        # Simulate an upgraded legacy member who has no subsonic_credentials yet.
        now = int(time.time())
        with rt.db.write() as conn:
            conn.execute(
                "INSERT INTO users (id, username, display_name, password_hash, role, is_active, can_ondemand_download, can_web_login, created_at, updated_at) "
                "VALUES ('usr_legacy1', 'legacy1', '老成员', ?, 'member', 1, 0, 1, ?, ?)",
                (hash_password("legacy-old-pw"), now, now),
            )
        listed = {u["username"]: u for u in admin.get("/api/users").json()["users"]}
        assert listed["legacy1"]["subsonic_status"] == "unset"
        assert _ping_fail_code(anon, "legacy1", "legacy-old-pw") == 40

        # Resetting password immediately enables player access.
        rst1 = admin.patch("/api/users/usr_legacy1", json={"reset_password": "legacy-new-pw1"})
        assert rst1.status_code == 200
        assert rst1.json()["user"]["subsonic_status"] == "synced"
        _ping_ok(anon, "legacy1", "legacy-new-pw1")

        # Give the member a dedicated password, then admin resets password again:
        # regardless of previous sync=0, new password works for player AND old dedicated password is retired/exempt.
        dedicated = rt.auth.reset_subsonic_credential("usr_legacy1")["password"]
        assert dedicated and dedicated != "legacy-new-pw1"
        listed2 = {u["username"]: u for u in admin.get("/api/users").json()["users"]}
        assert listed2["legacy1"]["subsonic_status"] == "dedicated"

        rst2 = admin.patch("/api/users/usr_legacy1", json={"reset_password": "legacy-new-pw2"})
        assert rst2.status_code == 200
        assert rst2.json()["user"]["subsonic_status"] == "synced"
        assert _ping_fail_code(anon, "legacy1", dedicated) == 40
        _ping_ok(anon, "legacy1", "legacy-new-pw2")

        # Retrying the retired dedicated password far beyond SUBSONIC_MAX_FAILURES must not lock out the new password.
        for i in range(SUBSONIC_MAX_FAILURES + 4):
            body = _subsonic_ping(anon, "legacy1", token_secret=dedicated, salt=f"s{i}").json()["subsonic-response"]
            assert body["status"] == "failed" and body["error"]["code"] == 40
        _ping_ok(anon, "legacy1", "legacy-new-pw2")


def test_admin_create_and_reset_never_auto_store_plaintext_password(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    rt = app.state.rt
    with _login(app, ADMIN) as admin, TestClient(app) as anon:
        c = admin.post(
            "/api/users",
            json={"username": "admin2", "display_name": "副管理员", "password": "admin2-secret-1", "role": "admin"},
        )
        assert c.status_code == 200, c.text
        admin2_id = c.json()["user"]["id"]
        assert c.json()["user"]["subsonic_status"] == "unset"
        with rt.db.read() as conn:
            assert conn.execute("SELECT 1 FROM subsonic_credentials WHERE user_id = ?", (admin2_id,)).fetchone() is None
        assert _ping_fail_code(anon, "admin2", "admin2-secret-1") == 40

        # Give admin2 a dedicated password (sync=0), then reset admin2's password:
        # old dedicated password must be revoked AND new web password must NOT be stored in plaintext.
        ded = rt.auth.get_or_create_subsonic_credential(admin2_id)["password"]
        assert ded and _subsonic_ping(anon, "admin2", password=ded).json()["subsonic-response"]["status"] == "ok"

        rst = admin.patch(f"/api/users/{admin2_id}", json={"reset_password": "admin2-secret-2"})
        assert rst.status_code == 200
        assert rst.json()["user"]["subsonic_status"] == "unset"
        with rt.db.read() as conn:
            assert conn.execute("SELECT 1 FROM subsonic_credentials WHERE user_id = ?", (admin2_id,)).fetchone() is None
        assert _ping_fail_code(anon, "admin2", ded) == 40
        assert _ping_fail_code(anon, "admin2", "admin2-secret-2") == 40


# ---- 2. Per-member web login control & anti-enumeration --------------------


def test_player_only_member_blocked_from_web_sessions_revoked_and_player_unaffected(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    rt = app.state.rt
    with _login(app, ADMIN) as admin, TestClient(app) as member_cli, TestClient(app) as anon:
        # API compatibility: omitting can_web_login defaults to True (allowed).
        c = admin.post(
            "/api/users",
            json={"username": "kid", "password": "kid-password-1", "role": "member"},
        )
        assert c.status_code == 200
        kid = c.json()["user"]
        assert kid["can_web_login"] is True

        # Member logs into web UI and also works on /rest/ping.
        assert member_cli.post("/api/auth/login", json={"username": "kid", "password": "kid-password-1"}).status_code == 200
        assert member_cli.get("/api/auth/me").status_code == 200
        _ping_ok(anon, "kid", "kid-password-1")

        # Admin switches member to player-only: existing session is immediately invalidated.
        upd = admin.patch(f"/api/users/{kid['id']}", json={"can_web_login": False})
        assert upd.status_code == 200
        assert upd.json()["user"]["can_web_login"] is False
        assert upd.json()["user"]["subsonic_status"] == "synced"
        assert member_cli.get("/api/auth/me").status_code == 401
        assert member_cli.get("/api/library/tracks").status_code == 401

        # Defense in depth: even if a fresh session row were inserted directly into SQLite,
        # authenticate_token must still reject it because can_web_login is False.
        forged_raw = "forged-session-token-for-player-only"
        now = int(time.time())
        with rt.db.write() as conn:
            conn.execute(
                "INSERT INTO sessions (token_hash, user_id, created_at, expires_at, last_seen_at, user_agent) "
                "VALUES (?, ?, ?, ?, ?, '')",
                (hash_session_token(forged_raw), kid["id"], now, now + 86400, now),
            )
        assert rt.auth.authenticate_token(forged_raw) is None
        with TestClient(app) as forged_cli:
            forged_cli.cookies.set("auretone_session", forged_raw)
            assert forged_cli.get("/api/auth/me").status_code == 401

        # Web login with the RIGHT password returns 403 with clear player-only message.
        denied = anon.post("/api/auth/login", json={"username": "kid", "password": "kid-password-1"})
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "web_login_disabled"
        assert "仅限播放器" in denied.json()["error"]["message"]

        # /rest/* player access is completely unaffected and password is unchanged.
        _ping_ok(anon, "kid", "kid-password-1")

        # Switching back to allowing web login works and still does not affect player password.
        assert admin.patch(f"/api/users/{kid['id']}", json={"can_web_login": True}).status_code == 200
        assert member_cli.post("/api/auth/login", json={"username": "kid", "password": "kid-password-1"}).status_code == 200
        _ping_ok(anon, "kid", "kid-password-1")


def test_wrong_password_and_unknown_user_never_leak_player_only_state(tmp_path: Path) -> None:
    clock = FakeClock()
    app = _make_app(tmp_path, clock=clock)
    with _login(app, ADMIN) as admin, TestClient(app) as anon:
        assert admin.post(
            "/api/users",
            json={"username": "playeronly", "password": "real-password-1", "role": "member", "can_web_login": False},
        ).status_code == 200

        # Wrong password for player-only member vs nonexistent user -> identical 401 & rate-limited identically.
        for i in range(WEB_MAX_FAILURES):
            r_po = anon.post("/api/auth/login", json={"username": "playeronly", "password": f"wrong-{i}"})
            r_ghost = anon.post("/api/auth/login", json={"username": "doesnotexist", "password": f"wrong-{i}"})
            assert r_po.status_code == r_ghost.status_code == 401
            assert r_po.json() == r_ghost.json()
            assert r_po.json()["error"]["code"] == "invalid_credentials"
            assert "播放器" not in r_po.text

        # Next attempt is rate-limited (429) even with the right password.
        locked = anon.post("/api/auth/login", json={"username": "playeronly", "password": "real-password-1"})
        assert locked.status_code == 429
        assert "播放器" not in locked.text

        # After lockout expires, only the right password reveals 403 web_login_disabled.
        clock.advance(400)
        denied = anon.post("/api/auth/login", json={"username": "playeronly", "password": "real-password-1"})
        assert denied.status_code == 403
        assert denied.json()["error"]["code"] == "web_login_disabled"


def test_admin_cannot_disable_web_login_and_promotion_restores_web_login(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with _login(app, ADMIN) as admin, TestClient(app) as anon:
        admin_id = admin.get("/api/auth/me").json()["user"]["id"]

        # Cannot create an admin with can_web_login=False.
        r1 = admin.post(
            "/api/users",
            json={"username": "badadmin", "password": "password123", "role": "admin", "can_web_login": False},
        )
        assert r1.status_code == 400
        assert r1.json()["error"]["code"] == "admin_web_login_required"

        # Cannot disable web login on an existing admin.
        r2 = admin.patch(f"/api/users/{admin_id}", json={"can_web_login": False})
        assert r2.status_code == 400
        assert r2.json()["error"]["code"] == "admin_web_login_required"

        # Create player-only member, then promote to admin:
        # 1) Promoting while explicitly passing can_web_login=False is rejected.
        m = admin.post(
            "/api/users",
            json={"username": "promoteme", "password": "promote-pass-1", "role": "member", "can_web_login": False},
        ).json()["user"]
        assert anon.post("/api/auth/login", json={"username": "promoteme", "password": "promote-pass-1"}).status_code == 403
        assert admin.patch(f"/api/users/{m['id']}", json={"role": "admin", "can_web_login": False}).status_code == 400

        # 2) Promoting to admin automatically restores can_web_login=True and allows web login.
        promoted = admin.patch(f"/api/users/{m['id']}", json={"role": "admin"})
        assert promoted.status_code == 200
        assert promoted.json()["user"]["role"] == "admin"
        assert promoted.json()["user"]["can_web_login"] is True
        assert promoted.json()["user"]["effective_can_web_login"] is True
        assert anon.post("/api/auth/login", json={"username": "promoteme", "password": "promote-pass-1"}).status_code == 200


# ---- 3. Legacy migration, leak prevention, disable/delete, API tokens ------


def test_legacy_db_migration_defaults_can_web_login_to_true(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "auretone.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE users (
            id TEXT PRIMARY KEY,
            username TEXT NOT NULL UNIQUE COLLATE NOCASE,
            display_name TEXT NOT NULL DEFAULT '',
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'member',
            is_active INTEGER NOT NULL DEFAULT 1,
            can_ondemand_download INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        CREATE TABLE subsonic_credentials (
            user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            subsonic_password TEXT NOT NULL,
            sync_web_password INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        """
    )
    conn.execute(
        "INSERT INTO users VALUES ('u_admin', 'boss', 'Boss', ?, 'admin', 1, 0, 10, 10)",
        (hash_password("boss-password"),),
    )
    conn.execute(
        "INSERT INTO users VALUES ('u_old', 'oldmem', 'Old', ?, 'member', 1, 0, 10, 10)",
        (hash_password("old-password"),),
    )
    conn.execute(
        "INSERT INTO subsonic_credentials VALUES ('u_old', 'LegacyDedicatedSecret22', 0, 10, 10)",
    )
    conn.commit()
    conn.close()

    # Migration is idempotent and preserves existing users' web login and subsonic credentials.
    for _ in range(2):
        Database(db_path)

    app = create_app(AuretoneConfig(data_dir=data_dir, music_dir=tmp_path / "music", start_worker=False))
    with TestClient(app) as cli:
        login_res = cli.post("/api/auth/login", json={"username": "oldmem", "password": "old-password"})
        assert login_res.status_code == 200
        assert login_res.json()["user"]["can_web_login"] is True
        assert login_res.json()["user"]["subsonic_status"] == "dedicated"
        _ping_ok(cli, "oldmem", "LegacyDedicatedSecret22")


def test_user_list_and_422_never_leak_passwords_and_disable_delete_block_both(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    rt = app.state.rt
    with _login(app, ADMIN) as admin, TestClient(app) as anon:
        secret1 = "MemberInitSecret99!"
        secret2 = "MemberResetSecret88!"
        c = admin.post(
            "/api/users",
            json={"username": "alice", "password": secret1, "role": "member", "can_web_login": False},
        )
        assert c.status_code == 200
        alice_id = c.json()["user"]["id"]

        # Create a dedicated-credential user too, and leave admin unset, so all 3 statuses appear.
        c2 = admin.post(
            "/api/users",
            json={"username": "bob", "password": "bob-init-password", "role": "member"},
        )
        bob_id = c2.json()["user"]["id"]
        bob_ded = rt.auth.reset_subsonic_credential(bob_id)["password"]

        # GET /api/users returns status only, NEVER any secret or even the key "password".
        list_resp = admin.get("/api/users")
        assert list_resp.status_code == 200
        dumped = json.dumps(list_resp.json())
        assert "password" not in dumped.lower()
        assert secret1 not in dumped
        assert bob_ded not in dumped
        assert ADMIN[1] not in dumped
        by_name = {u["username"]: u["subsonic_status"] for u in list_resp.json()["users"]}
        assert by_name == {"admin": "unset", "alice": "synced", "bob": "dedicated"}

        # 422 on PATCH /api/users/{id} and POST /api/users never echoes submitted password.
        r422_create = admin.post("/api/users", json={"password": secret1, "can_web_login": ["bad"]})
        assert r422_create.status_code == 422 and secret1 not in r422_create.text
        r422_patch = admin.patch(f"/api/users/{alice_id}", json={"reset_password": secret2, "can_web_login": ["bad"]})
        assert r422_patch.status_code == 422 and secret2 not in r422_patch.text

        # Disabling alice blocks both web login and /rest/ping.
        assert admin.patch(f"/api/users/{alice_id}", json={"is_active": False}).status_code == 200
        assert anon.post("/api/auth/login", json={"username": "alice", "password": secret1}).status_code == 403
        assert _ping_fail_code(anon, "alice", secret1) == 40

        # Deleting bob blocks both web login and /rest/ping.
        assert admin.delete(f"/api/users/{bob_id}").status_code == 200
        assert anon.post("/api/auth/login", json={"username": "bob", "password": "bob-init-password"}).status_code == 401
        assert _ping_fail_code(anon, "bob", bob_ded) == 40


def test_disable_and_reenable_preserves_subsonic_credentials_and_handles_combined_reset(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    rt = app.state.rt
    with _login(app, ADMIN) as admin, TestClient(app) as anon:
        # 1) Synced player-only member: disable blocks both web and player; re-enable restores original password immediately.
        m_sync = admin.post(
            "/api/users",
            json={"username": "sync_mem", "password": "sync-pass-1", "role": "member", "can_web_login": False},
        ).json()["user"]
        _ping_ok(anon, "sync_mem", "sync-pass-1")

        assert admin.patch(f"/api/users/{m_sync['id']}", json={"is_active": False}).status_code == 200
        assert _ping_fail_code(anon, "sync_mem", "sync-pass-1") == 40
        assert anon.post("/api/auth/login", json={"username": "sync_mem", "password": "sync-pass-1"}).status_code == 403
        assert not rt.auth.matches_retired_subsonic_password("sync_mem", password="sync-pass-1")

        re_sync = admin.patch(f"/api/users/{m_sync['id']}", json={"is_active": True})
        assert re_sync.status_code == 200
        assert re_sync.json()["user"]["subsonic_status"] == "synced"
        _ping_ok(anon, "sync_mem", "sync-pass-1")

        # 2) Dedicated-password member: disable blocks both; re-enable restores the exact dedicated password & sync=0 flag.
        m_ded = admin.post(
            "/api/users",
            json={"username": "ded_mem", "password": "ded-web-pass-1", "role": "member", "can_web_login": True},
        ).json()["user"]
        ded_secret = rt.auth.reset_subsonic_credential(m_ded["id"])["password"]
        assert ded_secret and ded_secret != "ded-web-pass-1"
        _ping_ok(anon, "ded_mem", ded_secret)

        assert admin.patch(f"/api/users/{m_ded['id']}", json={"is_active": False}).status_code == 200
        assert _ping_fail_code(anon, "ded_mem", ded_secret) == 40
        assert anon.post("/api/auth/login", json={"username": "ded_mem", "password": "ded-web-pass-1"}).status_code == 403

        re_ded = admin.patch(f"/api/users/{m_ded['id']}", json={"is_active": True})
        assert re_ded.status_code == 200
        assert re_ded.json()["user"]["subsonic_status"] == "dedicated"
        _ping_ok(anon, "ded_mem", ded_secret)
        assert _ping_fail_code(anon, "ded_mem", "ded-web-pass-1") == 40

        # 3) Simultaneous is_active=False + reset_password: blocked while disabled; after re-enable ONLY new password works.
        assert admin.patch(
            f"/api/users/{m_sync['id']}",
            json={"is_active": False, "reset_password": "sync-pass-2"},
        ).status_code == 200
        assert _ping_fail_code(anon, "sync_mem", "sync-pass-1") == 40
        assert _ping_fail_code(anon, "sync_mem", "sync-pass-2") == 40

        assert admin.patch(f"/api/users/{m_sync['id']}", json={"is_active": True}).status_code == 200
        assert _ping_fail_code(anon, "sync_mem", "sync-pass-1") == 40
        _ping_ok(anon, "sync_mem", "sync-pass-2")

        # Same combined disable + reset for a member who previously had a dedicated password.
        assert admin.patch(
            f"/api/users/{m_ded['id']}",
            json={"is_active": False, "reset_password": "ded-web-pass-2"},
        ).status_code == 200
        assert _ping_fail_code(anon, "ded_mem", ded_secret) == 40
        assert _ping_fail_code(anon, "ded_mem", "ded-web-pass-2") == 40

        re_ded2 = admin.patch(f"/api/users/{m_ded['id']}", json={"is_active": True})
        assert re_ded2.status_code == 200
        assert re_ded2.json()["user"]["subsonic_status"] == "synced"
        assert _ping_fail_code(anon, "ded_mem", ded_secret) == 40
        _ping_ok(anon, "ded_mem", "ded-web-pass-2")

        # 4) Admin with dedicated password: disable+re-enable restores; disable+reset revokes dedicated without storing plaintext.
        a2 = admin.post("/api/users", json={"username": "boss2", "password": "boss2-pass-1", "role": "admin"}).json()["user"]
        a2_ded = rt.auth.get_or_create_subsonic_credential(a2["id"])["password"]
        assert a2_ded
        assert admin.patch(f"/api/users/{a2['id']}", json={"is_active": False}).status_code == 200
        assert _ping_fail_code(anon, "boss2", a2_ded) == 40
        assert admin.patch(f"/api/users/{a2['id']}", json={"is_active": True}).status_code == 200
        _ping_ok(anon, "boss2", a2_ded)

        assert admin.patch(f"/api/users/{a2['id']}", json={"is_active": False, "reset_password": "boss2-pass-2"}).status_code == 200
        assert admin.patch(f"/api/users/{a2['id']}", json={"is_active": True}).status_code == 200
        assert _ping_fail_code(anon, "boss2", a2_ded) == 40
        assert _ping_fail_code(anon, "boss2", "boss2-pass-2") == 40


def test_api_tokens_cannot_access_user_management_or_public_base_url_mutation(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with _login(app, ADMIN) as admin, TestClient(app) as bot:
        member = admin.post("/api/users", json={"username": "target", "password": "target-pass"}).json()["user"]
        for scope in ("read_only", "library_write"):
            raw = admin.post("/api/api-tokens", json={"label": f"bot-{scope}", "scope": scope}).json()["raw_token"]
            hdrs = {"Authorization": f"Bearer {raw}"}
            assert bot.get("/api/users", headers=hdrs).status_code == 403
            assert bot.post("/api/users", json={"username": "x1", "password": "password123", "can_web_login": False}, headers=hdrs).status_code == 403
            assert bot.patch(f"/api/users/{member['id']}", json={"can_web_login": False}, headers=hdrs).status_code == 403
            assert bot.patch(f"/api/users/{member['id']}", json={"reset_password": "new-password-1"}, headers=hdrs).status_code == 403
            assert bot.delete(f"/api/users/{member['id']}", headers=hdrs).status_code == 403
            assert bot.patch("/api/settings", json={"public_base_url": "https://music.example.com"}, headers=hdrs).status_code == 403


# ---- 4. Public base URL setting & validation -------------------------------


def test_public_base_url_validation_warnings_and_permissions(tmp_path: Path) -> None:
    app = _make_app(tmp_path)
    with _login(app, ADMIN) as admin:
        m = admin.post("/api/users", json={"username": "mem", "password": "mem-password"}).json()["user"]
        assert m["can_web_login"] is True
        with _login(app, ("mem", "mem-password")) as member:
            # Default is empty; member can read settings but cannot mutate.
            assert admin.get("/api/settings").json()["settings"]["public_base_url"] == ""
            assert member.patch("/api/settings", json={"public_base_url": "https://evil.example.com"}).status_code == 403

            # Valid HTTPS URL: trailing slashes stripped, no warning.
            ok1 = admin.patch("/api/settings", json={"public_base_url": "HTTPS://music.example.com///"})
            assert ok1.status_code == 200, ok1.text
            assert ok1.json()["settings"]["public_base_url"] == "https://music.example.com"
            assert not ok1.json().get("warnings")
            assert member.get("/api/settings").json()["settings"]["public_base_url"] == "https://music.example.com"

            # Valid HTTPS URL with subpath & port: trailing slash stripped.
            ok2 = admin.patch("/api/settings", json={"public_base_url": "https://music.example.com:8443/auretone/"})
            assert ok2.status_code == 200
            assert ok2.json()["settings"]["public_base_url"] == "https://music.example.com:8443/auretone"
            assert not ok2.json().get("warnings")

            # Plain HTTP on non-LAN host: allowed to save, but returns plaintext warning.
            for non_lan_http in ("http://music.example.com/", "http://8.8.8.8:8780/"):
                w = admin.patch("/api/settings", json={"public_base_url": non_lan_http})
                assert w.status_code == 200, w.text
                assert w.json()["settings"]["public_base_url"] == non_lan_http.rstrip("/")
                warnings = w.json().get("warnings") or []
                assert warnings and "HTTPS" in warnings[0] and "明文" in warnings[0]

            # Plain HTTP on LAN/loopback host: allowed with NO warning.
            for lan_http in ("http://192.168.1.20:8780/", "http://10.0.0.5:8780", "http://localhost:8780/", "http://nas.local:8780"):
                ok_lan = admin.patch("/api/settings", json={"public_base_url": lan_http})
                assert ok_lan.status_code == 200, ok_lan.text
                assert not ok_lan.json().get("warnings")

            # Trailing /rest segment (case-insensitive) is stripped once since players append /rest/ automatically.
            for raw_rest, expected_rest in (
                ("https://music.example.com/rest", "https://music.example.com"),
                ("https://music.example.com/REST/", "https://music.example.com"),
                ("https://music.example.com/music/rest/", "https://music.example.com/music"),
                ("https://music.example.com/music/rest/rest", "https://music.example.com/music/rest"),
                ("https://music.example.com/restore", "https://music.example.com/restore"),
            ):
                r_rest = admin.patch("/api/settings", json={"public_base_url": raw_rest})
                assert r_rest.status_code == 200, f"{raw_rest}: {r_rest.text}"
                assert r_rest.json()["settings"]["public_base_url"] == expected_rest

            # Invalid URLs (including malformed IPv6 brackets) must be rejected with 400 (never 500)
            # without overwriting the previously saved value.
            prev = admin.get("/api/settings").json()["settings"]["public_base_url"]
            bad_urls = [
                "http://[",
                "http://[abc]",
                "http://[not-ipv6]:8780",
                "https://[::1",
                "ftp://music.example.com",
                "music.example.com",
                "javascript:alert(1)",
                "https://",
                "https://:8443",
                "https://music.example.com:99999",
                "https://user:pass@music.example.com",
                "https://user@music.example.com",
                "https://music.example.com?foo=bar",
                "https://music.example.com/?",
                "https://music.example.com#frag",
                "https://music.example.com/#",
                "https://music.example.com/a b",
                "https://music.example.com\\evil",
            ]
            for bad in bad_urls:
                resp = admin.patch("/api/settings", json={"public_base_url": bad})
                assert resp.status_code == 400, f"Expected 400 for {bad!r}, got {resp.status_code}: {resp.text}"
                assert resp.json().get("detail")
            assert admin.get("/api/settings").json()["settings"]["public_base_url"] == prev

            # Clearing to empty string succeeds.
            cleared = admin.patch("/api/settings", json={"public_base_url": "   "})
            assert cleared.status_code == 200
            assert cleared.json()["settings"]["public_base_url"] == ""
            assert not cleared.json().get("warnings")


# ---- 5. Dynamic session cookie Secure flag ---------------------------------


def _has_secure_flag(set_cookie_header: str) -> bool:
    parts = [p.strip().lower() for p in set_cookie_header.split(";")]
    return "secure" in parts


def test_session_cookie_secure_flag_dynamic_and_logout_matching(tmp_path: Path) -> None:
    # Default: cookie_secure=False -> dynamic based on HTTPS / X-Forwarded-Proto.
    app = _make_app(tmp_path / "dyn", cookie_secure=False)
    with TestClient(app) as cli:
        # 1) Plain LAN HTTP login & logout: NO Secure flag.
        r_http = cli.post("/api/auth/login", json={"username": ADMIN[0], "password": ADMIN[1]})
        assert r_http.status_code == 200
        assert not _has_secure_flag(r_http.headers.get("set-cookie", ""))
        out_http = cli.post("/api/auth/logout")
        assert out_http.status_code == 200
        assert not _has_secure_flag(out_http.headers.get("set-cookie", ""))

        # 2) Reverse-proxied HTTPS login & logout via X-Forwarded-Proto: HAS Secure flag.
        r_xfp = cli.post(
            "/api/auth/login",
            json={"username": ADMIN[0], "password": ADMIN[1]},
            headers={"X-Forwarded-Proto": "https"},
        )
        assert r_xfp.status_code == 200
        assert _has_secure_flag(r_xfp.headers.get("set-cookie", ""))
        out_xfp = cli.post("/api/auth/logout", headers={"X-Forwarded-Proto": "https"})
        assert out_xfp.status_code == 200
        assert _has_secure_flag(out_xfp.headers.get("set-cookie", ""))

        # 3) Multi-hop X-Forwarded-Proto ("https, http"): leftmost is https -> HAS Secure flag.
        r_xfp_multi = cli.post(
            "/api/auth/login",
            json={"username": ADMIN[0], "password": ADMIN[1]},
            headers={"X-Forwarded-Proto": "https, http"},
        )
        assert r_xfp_multi.status_code == 200
        assert _has_secure_flag(r_xfp_multi.headers.get("set-cookie", ""))

    # Direct HTTPS URL request (without X-Forwarded-Proto): HAS Secure flag.
    with TestClient(app, base_url="https://music.example.com") as https_cli:
        r_https = https_cli.post("/api/auth/login", json={"username": ADMIN[0], "password": ADMIN[1]})
        assert r_https.status_code == 200
        assert _has_secure_flag(r_https.headers.get("set-cookie", ""))
        out_https = https_cli.post("/api/auth/logout")
        assert out_https.status_code == 200
        assert _has_secure_flag(out_https.headers.get("set-cookie", ""))

    # First-boot setup also respects X-Forwarded-Proto.
    app_setup = _make_app(tmp_path / "setup_dyn", cookie_secure=False, seed_admin=False)
    with TestClient(app_setup) as scli:
        r_setup = scli.post(
            "/api/auth/setup",
            json={"username": "owner", "password": "owner-password"},
            headers={"X-Forwarded-Proto": "https"},
        )
        assert r_setup.status_code == 200
        assert _has_secure_flag(r_setup.headers.get("set-cookie", ""))

    # Explicit env cookie_secure=True: ALWAYS Secure even on plain HTTP.
    app_forced = _make_app(tmp_path / "forced", cookie_secure=True)
    with TestClient(app_forced) as fcli:
        r_forced = fcli.post("/api/auth/login", json={"username": ADMIN[0], "password": ADMIN[1]})
        assert r_forced.status_code == 200
        assert _has_secure_flag(r_forced.headers.get("set-cookie", ""))
        out_forced = fcli.post("/api/auth/logout")
        assert out_forced.status_code == 200
        assert _has_secure_flag(out_forced.headers.get("set-cookie", ""))

    # X-Forwarded-Proto must NEVER bypass rate limiting or affect client IP bucketing.
    clock = FakeClock()
    app_rl = _make_app(tmp_path / "rl", cookie_secure=False, clock=clock)
    with TestClient(app_rl) as rcli:
        for i in range(WEB_MAX_FAILURES):
            proto = "https" if i % 2 == 0 else "http"
            res = rcli.post(
                "/api/auth/login",
                json={"username": ADMIN[0], "password": f"bad-{i}"},
                headers={"X-Forwarded-Proto": proto},
            )
            assert res.status_code == 401
        blocked = rcli.post(
            "/api/auth/login",
            json={"username": ADMIN[0], "password": ADMIN[1]},
            headers={"X-Forwarded-Proto": "https"},
        )
        assert blocked.status_code == 429


# ---- 6. API docs disabled by default, enabled via env ----------------------


def test_api_docs_disabled_by_default_and_enabled_by_env(tmp_path: Path, monkeypatch) -> None:
    app_default = _make_app(tmp_path / "no_docs", enable_api_docs=False)
    with TestClient(app_default) as cli:
        assert cli.get("/docs").status_code == 404
        assert cli.get("/redoc").status_code == 404
        assert cli.get("/openapi.json").status_code == 404

    monkeypatch.setenv("AURETONE_ENABLE_API_DOCS", "1")
    cfg_env = AuretoneConfig(
        data_dir=tmp_path / "env_docs" / "data",
        music_dir=tmp_path / "env_docs" / "music",
        start_worker=False,
    )
    assert cfg_env.enable_api_docs is True
    app_enabled = create_app(cfg_env)
    with TestClient(app_enabled) as cli:
        assert cli.get("/docs").status_code == 200
        assert cli.get("/redoc").status_code == 200
        r_openapi = cli.get("/openapi.json")
        assert r_openapi.status_code == 200
        assert r_openapi.json()["info"]["title"] == "Auretone"

    dev_sh = (ROOT / "scripts" / "dev.sh").read_text(encoding="utf-8")
    assert "AURETONE_ENABLE_API_DOCS" in dev_sh
