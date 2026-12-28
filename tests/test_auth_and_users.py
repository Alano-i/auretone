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
