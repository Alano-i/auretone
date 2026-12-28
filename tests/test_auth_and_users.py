"""Tests for multi-user authentication, setup flow, self-service credential change, and RBAC."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from backend.app import create_app
from backend.config import AuretoneConfig


def _make_client(tmp_path: Path) -> TestClient:
    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        admin_user="",
        admin_password="",
        start_worker=False,
    )
    return TestClient(create_app(cfg))


def test_first_boot_setup_and_self_service_username_password_change(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        st = client.get("/api/auth/status").json()
        assert st["needs_setup"] is True
        assert st["authenticated"] is False

        # Unauthenticated library access is rejected
        assert client.get("/api/library/tracks").status_code == 401

        # Create first admin
        r = client.post("/api/auth/setup", json={"username": "owner", "password": "initial-password", "display_name": "主人"})
        assert r.status_code == 200, r.text
        assert r.json()["user"]["role"] == "admin"

        # Second setup is blocked
        r2 = client.post("/api/auth/setup", json={"username": "hacker", "password": "password123"})
        assert r2.status_code == 409

        # Logged in already via setup cookie
        me = client.get("/api/auth/me").json()
        assert me["user"]["username"] == "owner"

        # Changing username/password without current_password fails
        bad = client.patch("/api/auth/me", json={"username": "anmini", "new_password": "new-strong-password"})
        assert bad.status_code == 401

        # Changing username + password with valid current_password succeeds
        ok = client.patch(
            "/api/auth/me",
            json={
                "current_password": "initial-password",
                "username": "anmini",
                "display_name": "Anmini",
                "new_password": "new-strong-password",
            },
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["user"]["username"] == "anmini"
        assert ok.json()["user"]["display_name"] == "Anmini"

        # Logout and verify old credentials fail while new credentials succeed
        client.post("/api/auth/logout")
        assert client.get("/api/auth/me").status_code == 401
        assert client.post("/api/auth/login", json={"username": "owner", "password": "initial-password"}).status_code == 401
        assert client.post("/api/auth/login", json={"username": "anmini", "password": "initial-password"}).status_code == 401
        good = client.post("/api/auth/login", json={"username": "anmini", "password": "new-strong-password"})
        assert good.status_code == 200
        assert good.json()["user"]["username"] == "anmini"


def test_multi_user_rbac_and_last_admin_protection(tmp_path: Path) -> None:
    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        admin_user="admin",
        admin_password="admin-password",
        start_worker=False,
    )
    app = create_app(cfg)
    with TestClient(app) as admin_cli, TestClient(app) as member_cli:
        assert admin_cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200
        admin_id = admin_cli.get("/api/auth/me").json()["user"]["id"]

        # Admin cannot demote or disable the only active admin
        assert admin_cli.patch(f"/api/users/{admin_id}", json={"role": "member"}).status_code == 400
        assert admin_cli.patch(f"/api/users/{admin_id}", json={"is_active": False}).status_code == 400
        assert admin_cli.delete(f"/api/users/{admin_id}").status_code == 400

        # Admin creates a member user
        created = admin_cli.post(
            "/api/users",
            json={"username": "family", "password": "family-password", "display_name": "家人", "role": "member"},
        )
        assert created.status_code == 200, created.text
        member_id = created.json()["user"]["id"]

        # Member logs in: can read library/stats and change own password, cannot touch admin endpoints
        assert member_cli.post("/api/auth/login", json={"username": "family", "password": "family-password"}).status_code == 200
        assert member_cli.get("/api/library/stats").status_code == 200
        assert member_cli.get("/api/library/tracks").status_code == 200
        assert member_cli.get("/api/users").status_code == 403
        assert member_cli.get("/api/accounts").status_code == 403
        assert member_cli.post("/api/library/scan").status_code == 403
        assert member_cli.patch("/api/settings", json={"output_format": "alac"}).status_code == 403

        # Member updates own password
        assert member_cli.patch(
            "/api/auth/me",
            json={"current_password": "family-password", "new_password": "family-new-pass"},
        ).status_code == 200

        # Admin disables member -> member session is revoked immediately
        assert admin_cli.patch(f"/api/users/{member_id}", json={"is_active": False}).status_code == 200
        assert member_cli.get("/api/auth/me").status_code == 401


def test_read_only_api_token_rbac_and_revocation(tmp_path: Path) -> None:
    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        admin_user="admin",
        admin_password="admin-password",
        start_worker=False,
    )
    app = create_app(cfg)
    with TestClient(app) as admin_cli, TestClient(app) as bot_cli:
        assert admin_cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200

        created = admin_cli.post("/api/api-tokens", json={"label": "音乐管家只读巡检"})
        assert created.status_code == 200, created.text
        body = created.json()
        raw_tok = body["raw_token"]
        tok_id = body["token"]["id"]
        assert raw_tok.startswith("at_ro_")

        # Listing tokens must never leak raw_token or token_hash
        listed = admin_cli.get("/api/api-tokens").json()["tokens"]
        assert len(listed) == 1
        assert raw_tok not in str(listed)

        hdrs = {"Authorization": f"Bearer {raw_tok}"}
        # Read-only observability GET endpoints succeed
        for path in ("/api/library/stats", "/api/library/tracks", "/api/jobs", "/api/jobs/summary", "/api/subscriptions", "/api/accounts", "/api/settings"):
            resp = bot_cli.get(path, headers=hdrs)
            assert resp.status_code == 200, f"{path}: {resp.status_code} {resp.text}"

        # Sensitive admin GET endpoints & ALL write endpoints are strictly rejected with 403
        assert bot_cli.get("/api/users", headers=hdrs).status_code == 403
        assert bot_cli.get("/api/api-tokens", headers=hdrs).status_code == 403
        assert bot_cli.post("/api/library/scan", headers=hdrs).status_code == 403
        assert bot_cli.post("/api/jobs/download", json={"items": []}, headers=hdrs).status_code == 403
        assert bot_cli.patch("/api/settings", json={"output_format": "alac"}, headers=hdrs).status_code == 403
        assert bot_cli.delete("/api/jobs/finished", headers=hdrs).status_code == 403

        # Revoking token immediately invalidates Bearer access
        assert admin_cli.delete(f"/api/api-tokens/{tok_id}").status_code == 200
        assert bot_cli.get("/api/jobs", headers=hdrs).status_code == 401


def test_library_write_api_token_and_legacy_schema_migration(tmp_path: Path) -> None:
    import sqlite3

    # Pre-seed a v0.1.4 SQLite DB whose api_tokens CHECK constraint only allows 'read_only'
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    db_file = data_dir / "auretone.db"
    conn = sqlite3.connect(str(db_file))
    conn.executescript(
        """
        CREATE TABLE users (
            id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE COLLATE NOCASE,
            display_name TEXT NOT NULL DEFAULT '', password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'member', is_active INTEGER NOT NULL DEFAULT 1,
            created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL
        );
        CREATE TABLE api_tokens (
            id TEXT PRIMARY KEY, label TEXT NOT NULL, token_prefix TEXT NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            scope TEXT NOT NULL DEFAULT 'read_only' CHECK (scope IN ('read_only')),
            created_by_user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            last_used_at INTEGER NOT NULL DEFAULT 0, revoked_at INTEGER NOT NULL DEFAULT 0,
            created_at INTEGER NOT NULL
        );
        """
    )
    conn.close()

    cfg = AuretoneConfig(
        data_dir=data_dir,
        music_dir=tmp_path / "music",
        admin_user="admin",
        admin_password="admin-password",
        start_worker=False,
    )
    app = create_app(cfg)
    with TestClient(app) as admin_cli, TestClient(app) as bot_cli:
        assert admin_cli.post("/api/auth/login", json={"username": "admin", "password": "admin-password"}).status_code == 200

        # Creating a library_write token succeeds after automatic schema migration!
        created = admin_cli.post("/api/api-tokens", json={"label": "音乐管家建库", "scope": "library_write"})
        assert created.status_code == 200, created.text
        raw_rw = created.json()["raw_token"]
        assert raw_rw.startswith("at_rw_")
        hdrs = {"Authorization": f"Bearer {raw_rw}"}

        # Allowed: read observability + library scan + download enqueue + clear finished jobs
        assert bot_cli.get("/api/jobs/summary", headers=hdrs).status_code == 200
        assert bot_cli.post("/api/library/scan", headers=hdrs).status_code == 200
        enq = bot_cli.post("/api/jobs/download", json={"items": [{"title": "七里香", "artist": "周杰伦"}]}, headers=hdrs)
        assert enq.status_code == 200 and enq.json()["queued"] == 1
        assert bot_cli.delete("/api/jobs/finished", headers=hdrs).status_code == 200

        # Strictly forbidden (403): users, api-tokens, account pool mutations, global settings, self credential changes
        assert bot_cli.get("/api/users", headers=hdrs).status_code == 403
        assert bot_cli.post("/api/users", json={"username": "x", "password": "password123"}, headers=hdrs).status_code == 403
        assert bot_cli.get("/api/api-tokens", headers=hdrs).status_code == 403
        assert bot_cli.post("/api/api-tokens", json={"label": "escalate", "scope": "library_write"}, headers=hdrs).status_code == 403
        assert bot_cli.post("/api/accounts", json={"label": "hijack"}, headers=hdrs).status_code == 403
        assert bot_cli.patch("/api/settings", json={"output_format": "alac"}, headers=hdrs).status_code == 403
        assert bot_cli.patch("/api/auth/me", json={"display_name": "hacked"}, headers=hdrs).status_code == 403


