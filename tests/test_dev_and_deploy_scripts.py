"""Tests for local no-cache frontend dev server wrapper and Portainer direct-upload deploy helper."""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.config import AuretoneConfig

ROOT = Path(__file__).resolve().parent.parent


def _load_script(module_name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(module_name, ROOT / rel_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_dev_app_disables_browser_caching_on_frontend_routes_only(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("AURETONE_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AURETONE_MUSIC_DIR", str(tmp_path / "music"))
    monkeypatch.setenv("AURETONE_START_WORKER", "false")
    dev_mod = _load_script("auretone_dev_app", "scripts/dev_app.py")

    with TestClient(dev_mod.create_dev_app()) as client:
        for route in ("/", "/static/styles.css", "/static/app.js", "/manifest.webmanifest", "/apple-touch-icon-precomposed.png"):
            resp = client.get(route)
            assert resp.status_code == 200
            assert "no-store" in resp.headers.get("cache-control", "")
            assert "etag" not in resp.headers
            assert "last-modified" not in resp.headers

        # API routes remain unaffected
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["ok"] is True


def test_dotenv_parsing_and_multi_service_compose_image_replacement(tmp_path: Path) -> None:
    dp = _load_script("auretone_deploy_portainer", "scripts/deploy_portainer.py")

    env_file = tmp_path / ".env"
    env_file.write_text(
        """
        # Comment line
        PORTAINER_URL = "http://192.168.1.10:9000" # inline comment
        PORTAINER_TOKEN = "ptr_abc+123=="
        PORTAINER_ENV_NAME = local # unquoted with comment
        STACK_NAME = 'auretone'
        """,
        encoding="utf-8",
    )
    parsed = dp.read_dotenv(env_file)
    assert parsed == {
        "PORTAINER_URL": "http://192.168.1.10:9000",
        "PORTAINER_TOKEN": "ptr_abc+123==",
        "PORTAINER_ENV_NAME": "local",
        "STACK_NAME": "auretone",
    }

    # Multi-service compose: MUST replace ONLY the `auretone` service image, preserving comments & sibling services!
    multi_compose = (
        "services:\n"
        "  tunnel:\n"
        "    image: cloudflare/cloudflared:latest\n"
        "    command: tunnel run\n"
        "  auretone:\n"
        '    image: "ghcr.io/anlostyle/auretone:latest" # keep this comment\n'
        "    # 中文注释必须完整保留\n"
        '    user: "3000:568"\n'
    )
    updated, old_img = dp.replace_compose_image(multi_compose, "local/auretone:dev-test", service_name="auretone")
    assert old_img == "ghcr.io/anlostyle/auretone:latest"
    assert "image: cloudflare/cloudflared:latest" in updated
    assert 'image: "local/auretone:dev-test" # keep this comment' in updated
    assert "# 中文注释必须完整保留" in updated

    # Rejects ambiguous multi-service compose when target service does not exist
    with pytest.raises(ValueError, match="多个服务"):
        dp.replace_compose_image(multi_compose, "auretone:dev-test", service_name="missing_svc")


def test_portainer_client_upload_error_detection_url_encoding_and_token_redaction(tmp_path: Path) -> None:
    dp = _load_script("auretone_deploy_portainer", "scripts/deploy_portainer.py")
    seen_paths: list[str] = []
    next_load_body = '{"stream":"Loaded image: local/auretone:dev-test\\n"}\n'

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_GET(self):  # noqa: N802
            seen_paths.append(self.path)
            if self.path == "/api/endpoints/2/docker/images/local%2Fauretone%3Adev-test/json":
                body = json.dumps({"Id": "sha256:new123"}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(401)
            err = b"denied for secret_tok_999"
            self.send_header("Content-Length", str(len(err)))
            self.end_headers()
            self.wfile.write(err)

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            _ = self.rfile.read(length)
            raw = next_load_body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        cli = dp.PortainerClient(base, "secret_tok_999")

        # 1) Slash & colon in image_ref are URL-encoded properly
        assert cli.inspect_image_id(2, "local/auretone:dev-test") == "sha256:new123"

        # 2) Token is redacted from HTTP error details (both curl and urllib paths)
        with pytest.raises(dp.PortainerError) as exc_info:
            cli.request("GET", "/api/unauthorized")
        assert "secret_tok_999" not in str(exc_info.value)
        assert "***" in str(exc_info.value)

        # 3) /images/load returning HTTP 200 with embedded errorDetail MUST raise PortainerError
        tar_dummy = tmp_path / "dummy.tar"
        tar_dummy.write_bytes(b"fake-tar-content")
        assert "Loaded image" in cli.upload_image_tar(2, tar_dummy)

        next_load_body = '{"errorDetail":{"message":"no space left on device"},"error":"no space left on device"}\n'
        with pytest.raises(dp.PortainerError, match="no space left on device"):
            cli.upload_image_tar(2, tar_dummy)

        # 4) Standard-library urllib fallback works identically when curl is absent
        cli.curl_bin = None
        next_load_body = '{"stream":"Loaded image: local/auretone:dev-test\\n"}\n'
        assert "Loaded image" in cli.upload_image_tar(2, tar_dummy)
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)
