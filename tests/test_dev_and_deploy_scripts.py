"""Tests for local no-cache frontend dev server wrapper and Portainer direct-upload deploy helper."""

from __future__ import annotations

import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import pytest
from fastapi.testclient import TestClient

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
        '    image: "ghcr.io/anlostyle/auretone:v0.7.5" # keep this comment\n'
        "    # 中文注释必须完整保留\n"
        '    user: "3000:568"\n'
    )
    updated, old_img = dp.replace_compose_image(multi_compose, "local/auretone:dev-test", service_name="auretone")
    assert old_img == "ghcr.io/anlostyle/auretone:v0.7.5"
    assert "image: cloudflare/cloudflared:latest" in updated
    assert 'image: "local/auretone:dev-test" # keep this comment' in updated
    assert "# 中文注释必须完整保留" in updated

    # Rejects ambiguous multi-service compose when target service does not exist
    with pytest.raises(ValueError, match="多个服务"):
        dp.replace_compose_image(multi_compose, "auretone:dev-test", service_name="missing_svc")


def test_portainer_client_streaming_upload_url_encoding_and_token_redaction(tmp_path: Path) -> None:
    dp = _load_script("auretone_deploy_portainer", "scripts/deploy_portainer.py")
    seen_uploads: list[tuple[str, str, bytes]] = []
    next_load_body = '{"stream":"Loaded image: local/auretone:dev-test\\n"}\n'

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def do_GET(self):  # noqa: N802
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
            if "transfer-encoding" in {k.lower() for k in self.headers.keys()}:
                chunks = []
                while True:
                    line = self.rfile.readline().strip()
                    size = int(line, 16)
                    if size == 0:
                        self.rfile.readline()
                        break
                    chunks.append(self.rfile.read(size))
                    self.rfile.read(2)
                payload = b"".join(chunks)
            else:
                length = int(self.headers.get("Content-Length") or 0)
                payload = self.rfile.read(length)
            seen_uploads.append((self.command, self.path, payload))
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

        # 2) Token is redacted from HTTP error details
        with pytest.raises(dp.PortainerError) as exc_info:
            cli.request("GET", "/api/unauthorized")
        assert "secret_tok_999" not in str(exc_info.value)
        assert "***" in str(exc_info.value)

        # 3) curl --upload-file (-T) with request="POST" streams exact bytes without appending filename to URL
        tar_dummy = tmp_path / "dummy.tar"
        tar_bytes = b"fake-tar-binary-payload-" * 64
        tar_dummy.write_bytes(tar_bytes)
        assert "Loaded image" in cli.upload_image_tar(2, tar_dummy)
        assert seen_uploads[-1] == ("POST", "/api/endpoints/2/docker/images/load?quiet=0", tar_bytes)

        next_load_body = '{"errorDetail":{"message":"no space left on device"},"error":"no space left on device"}\n'
        with pytest.raises(dp.PortainerError, match="no space left on device"):
            cli.upload_image_tar(2, tar_dummy)

        # 4) Standard-library urllib fallback streams identically when curl is absent
        cli.curl_bin = None
        next_load_body = '{"stream":"Loaded image: local/auretone:dev-test\\n"}\n'
        assert "Loaded image" in cli.upload_image_tar(2, tar_dummy)
        assert seen_uploads[-1] == ("POST", "/api/endpoints/2/docker/images/load?quiet=0", tar_bytes)
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)


class _MockPortainerServer:
    """Stateful mock Portainer & Docker Engine API covering replace -> health check -> restore lifecycle."""

    def __init__(self, initial_image: str = "ghcr.io/anlostyle/auretone:v0.7.5") -> None:
        self.compose = (
            "services:\n"
            "  auretone:\n"
            f'    image: "{initial_image}" # pinned version\n'
            '    ports:\n      - "8780:8780"\n'
        )
        self.images: dict[str, str] = {initial_image: "sha256:orig_v075"}
        self.deleted_images: list[str] = []
        self.stack_updates: list[dict[str, Any]] = []
        self.load_count = 0
        self.load_tag = "auretone:dev-test"
        # Sequence of (state_status, health_status, restart_count) returned on successive container detail polls
        self.container_poll_plan: list[tuple[str, str, int]] = [("running", "healthy", 0)]
        self.active_image = initial_image
        self.active_image_id = "sha256:orig_v075"
        self.container_logs = "PermissionError: simulated failure in container startup\n"
        self._srv: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def current_compose_image(self) -> str:
        dp = _load_script("auretone_deploy_portainer_helper", "scripts/deploy_portainer.py")
        _, cur = dp.replace_compose_image(self.compose, "noop:tag", service_name="auretone")
        return cur

    def __enter__(self) -> "_MockPortainerServer":
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _send_json(self, data: Any, status: int = 200) -> None:
                raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_body(self) -> bytes:
                if "transfer-encoding" in {k.lower() for k in self.headers.keys()}:
                    chunks = []
                    while True:
                        size = int(self.rfile.readline().strip(), 16)
                        if size == 0:
                            self.rfile.readline()
                            break
                        chunks.append(self.rfile.read(size))
                        self.rfile.read(2)
                    return b"".join(chunks)
                length = int(self.headers.get("Content-Length") or 0)
                return self.rfile.read(length)

            def do_GET(self):  # noqa: N802
                parsed = urlsplit(self.path)
                path = parsed.path
                if path == "/api/endpoints":
                    return self._send_json([{"Id": 2, "Name": "local"}])
                if path == "/api/endpoints/2/docker/info":
                    return self._send_json({"Architecture": "x86_64"})
                if path == "/api/stacks":
                    return self._send_json([{"Id": 12, "Name": "auretone", "EndpointId": 2, "Env": []}])
                if path == "/api/stacks/12/file":
                    return self._send_json({"StackFileContent": outer.compose})
                if path.startswith("/api/endpoints/2/docker/images/") and path.endswith("/json"):
                    enc_ref = path[len("/api/endpoints/2/docker/images/") : -len("/json")]
                    ref = unquote(enc_ref)
                    img_id = outer.images.get(ref)
                    if not img_id:
                        return self._send_json({"message": "No such image"}, status=404)
                    return self._send_json({"Id": img_id})
                if path == "/api/endpoints/2/docker/containers/json":
                    return self._send_json(
                        [
                            {
                                "Id": "cnt_auretone_1",
                                "Names": ["/auretone"],
                                "Image": outer.active_image,
                                "ImageID": outer.active_image_id,
                                "Created": 1700000100,
                                "State": "running",
                                "Labels": {
                                    "com.docker.compose.project": "auretone",
                                    "com.docker.compose.service": "auretone",
                                },
                            }
                        ]
                    )
                if path == "/api/endpoints/2/docker/containers/cnt_auretone_1/json":
                    if len(outer.container_poll_plan) > 1:
                        st, hlth, restarts = outer.container_poll_plan.pop(0)
                    else:
                        st, hlth, restarts = outer.container_poll_plan[0]
                    return self._send_json(
                        {
                            "Id": "cnt_auretone_1",
                            "Image": outer.active_image_id,
                            "RestartCount": restarts,
                            "Config": {"Image": outer.active_image},
                            "State": {
                                "Status": st,
                                "RestartCount": restarts,
                                "Health": {"Status": hlth},
                            },
                        }
                    )
                if path == "/api/endpoints/2/docker/containers/cnt_auretone_1/logs":
                    raw = outer.container_logs.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                return self._send_json({"message": f"not found: {path}"}, status=404)

            def do_POST(self):  # noqa: N802
                parsed = urlsplit(self.path)
                _ = self._read_body()
                if parsed.path == "/api/endpoints/2/docker/images/load":
                    outer.load_count += 1
                    outer.images[outer.load_tag] = f"sha256:test_build_{outer.load_count}"
                    raw = (json.dumps({"stream": f"Loaded image: {outer.load_tag}\n"}) + "\n").encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    return
                return self._send_json({"message": "unexpected POST"}, status=404)

            def do_PUT(self):  # noqa: N802
                parsed = urlsplit(self.path)
                payload = json.loads(self._read_body().decode("utf-8"))
                if parsed.path == "/api/stacks/12":
                    outer.stack_updates.append(payload)
                    outer.compose = payload["StackFileContent"]
                    img = outer.current_compose_image()
                    outer.active_image = img
                    outer.active_image_id = outer.images.setdefault(img, f"sha256:pulled_{img}")
                    return self._send_json({"Id": 12})
                return self._send_json({"message": "unexpected PUT"}, status=404)

            def do_DELETE(self):  # noqa: N802
                parsed = urlsplit(self.path)
                prefix = "/api/endpoints/2/docker/images/"
                if parsed.path.startswith(prefix):
                    img_id = unquote(parsed.path[len(prefix) :])
                    outer.deleted_images.append(img_id)
                    return self._send_json([{"Untagged": img_id}])
                return self._send_json({"message": "unexpected DELETE"}, status=404)

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()
        return self

    @property
    def base_url(self) -> str:
        assert self._srv is not None
        return f"http://127.0.0.1:{self._srv.server_address[1]}"

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()
        if self._thread is not None:
            self._thread.join(timeout=3)


def test_deploy_confirm_health_check_double_deploy_and_restore_original_version(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    dp = _load_script("auretone_deploy_portainer_e2e1", "scripts/deploy_portainer.py")
    build_calls = 0

    def fake_build_image_tar(repo_root: Path, platform: str, image_tag: str, version_label: str, builder: str) -> Path:
        nonlocal build_calls
        build_calls += 1
        tar_p = tmp_path / f"img_{build_calls}.tar"
        tar_p.write_bytes(b"tar-stream-data")
        return tar_p

    monkeypatch.setattr(dp, "build_image_tar", fake_build_image_tar)

    with _MockPortainerServer(initial_image="ghcr.io/anlostyle/auretone:v0.7.5") as mock_ptr:
        env_file = tmp_path / ".env"
        state_file = tmp_path / ".portainer-deploy-state.json"
        env_file.write_text(
            f'PORTAINER_URL = "{mock_ptr.base_url}"\n'
            'PORTAINER_TOKEN = "ptr_test_token"\n'
            'PORTAINER_ENV_NAME = "local"\n'
            'STACK_NAME = "auretone"\n',
            encoding="utf-8",
        )
        common = ["--env-file", str(env_file), "--state-file", str(state_file), "--poll-interval", "0.01"]

        # 1) Interactive confirmation: answering anything other than "yes" aborts BEFORE building or updating
        rc_cancel = dp.main(common, input_fn=lambda _p: "y", sleep_fn=lambda _s: None)
        assert rc_cancel == 1
        assert build_calls == 0
        assert mock_ptr.stack_updates == []
        assert not state_file.exists()

        # 2) First confirmed `make p`: transitions starting -> healthy, records original v0.7.5 tag
        mock_ptr.container_poll_plan = [("running", "starting", 0), ("running", "healthy", 0)]
        prompts: list[str] = []
        rc_ok1 = dp.main(common, input_fn=lambda p: (prompts.append(p) or "yes"), sleep_fn=lambda _s: None)
        assert rc_ok1 == 0
        assert len(prompts) == 1
        assert build_calls == 1
        assert mock_ptr.current_compose_image() == "auretone:dev-test"
        assert mock_ptr.stack_updates[-1]["PullImage"] is False
        out1 = capsys.readouterr().out
        assert "备份" in out1

        # 3) Second consecutive `make p` (--yes): cleans up build_1 image ONLY after healthy,
        #    and MUST NOT overwrite the recorded original image `v0.7.5` with `auretone:dev-test`!
        mock_ptr.container_poll_plan = [("running", "healthy", 0)]
        rc_ok2 = dp.main([*common, "--yes"], sleep_fn=lambda _s: None)
        assert rc_ok2 == 0
        assert build_calls == 2
        assert mock_ptr.deleted_images == ["sha256:test_build_1"]

        # 4) `make p-official` (--restore-official): restores back to pinned `v0.7.5` (NOT `:latest`!)
        mock_ptr.container_poll_plan = [("running", "starting", 0), ("running", "healthy", 0)]
        rc_restore = dp.main([*common, "--restore-official"], sleep_fn=lambda _s: None)
        assert rc_restore == 0
        assert mock_ptr.current_compose_image() == "ghcr.io/anlostyle/auretone:v0.7.5"
        assert mock_ptr.stack_updates[-1]["PullImage"] is True
        assert not state_file.exists()


def test_deploy_failure_keeps_previous_image_and_missing_state_restore_prompts(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    dp = _load_script("auretone_deploy_portainer_e2e2", "scripts/deploy_portainer.py")

    def fake_build_image_tar(repo_root: Path, platform: str, image_tag: str, version_label: str, builder: str) -> Path:
        tar_p = tmp_path / "broken_img.tar"
        tar_p.write_bytes(b"tar-broken")
        return tar_p

    monkeypatch.setattr(dp, "build_image_tar", fake_build_image_tar)

    with _MockPortainerServer(initial_image="ghcr.io/anlostyle/auretone:v0.7.6") as mock_ptr:
        # Pre-seed an existing test image ID so we can verify failed rollout does NOT delete it
        mock_ptr.images["auretone:dev-test"] = "sha256:prev_working_test"
        env_file = tmp_path / ".env"
        state_file = tmp_path / ".portainer-deploy-state.json"
        env_file.write_text(
            f'PORTAINER_URL = "{mock_ptr.base_url}"\n'
            'PORTAINER_TOKEN = "ptr_test_token"\n'
            'PORTAINER_ENV_NAME = "local"\n'
            'STACK_NAME = "auretone"\n',
            encoding="utf-8",
        )
        common = [
            "--env-file",
            str(env_file),
            "--state-file",
            str(state_file),
            "--wait-timeout",
            "0.2",
            "--poll-interval",
            "0.05",
        ]

        # 1) Rollout fails (container crashes into restarting loop): exits non-zero, preserves old image, prints recovery hint
        mock_ptr.container_poll_plan = [("restarting", "starting", 2)]
        rc_fail = dp.main([*common, "--yes"], sleep_fn=lambda _s: None)
        assert rc_fail == 1
        assert mock_ptr.deleted_images == []
        err_out = capsys.readouterr().err
        assert "make p-official" in err_out
        assert "ghcr.io/anlostyle/auretone:v0.7.6" in err_out
        assert "PermissionError" in err_out

        # 1b) Rollout times out waiting for healthy: exits non-zero, preserves old image, prints timeout & recovery hint
        mock_ptr.container_poll_plan = [("running", "starting", 0)]
        rc_timeout = dp.main([*common, "--yes"], sleep_fn=lambda _s: None)
        assert rc_timeout == 1
        assert mock_ptr.deleted_images == []
        timeout_err = capsys.readouterr().err
        assert "超时" in timeout_err
        assert "make p-official" in timeout_err

        # Recover back to recorded v0.7.6 cleanly
        mock_ptr.container_poll_plan = [("running", "healthy", 0)]
        assert dp.main([*common, "--restore-official"], sleep_fn=lambda _s: None) == 0
        assert mock_ptr.current_compose_image() == "ghcr.io/anlostyle/auretone:v0.7.6"

        # 2) Restore when NO state file exists: must ask confirmation before falling back to `:latest`
        assert not state_file.exists()
        rc_no_state_cancel = dp.main([*common, "--restore-official"], input_fn=lambda _p: "no", sleep_fn=lambda _s: None)
        assert rc_no_state_cancel == 1
        assert mock_ptr.current_compose_image() == "ghcr.io/anlostyle/auretone:v0.7.6"

        rc_no_state_yes = dp.main([*common, "--restore-official"], input_fn=lambda _p: "yes", sleep_fn=lambda _s: None)
        assert rc_no_state_yes == 0
        assert mock_ptr.current_compose_image() == "ghcr.io/anlostyle/auretone:latest"


def test_restore_floating_tag_prompts_and_pinned_digest_skips_prompt(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    dp = _load_script("auretone_deploy_portainer_e2e3", "scripts/deploy_portainer.py")

    def fake_build_image_tar(repo_root: Path, platform: str, image_tag: str, version_label: str, builder: str) -> Path:
        tar_p = tmp_path / "img_float.tar"
        tar_p.write_bytes(b"tar-stream-data")
        return tar_p

    monkeypatch.setattr(dp, "build_image_tar", fake_build_image_tar)

    # Quick unit check on floating vs pinned ref classification
    assert dp._is_floating_image_ref("ghcr.io/anlostyle/auretone:latest") is True
    assert dp._is_floating_image_ref("ghcr.io/anlostyle/auretone") is True
    assert dp._is_floating_image_ref("ghcr.io/anlostyle/auretone:main") is True
    assert dp._is_floating_image_ref("192.168.1.10:5000/auretone") is True
    assert dp._is_floating_image_ref("ghcr.io/anlostyle/auretone:v0.7.5") is False
    assert dp._is_floating_image_ref("ghcr.io/anlostyle/auretone:0.7.8-rc.1") is False
    assert dp._is_floating_image_ref("ghcr.io/anlostyle/auretone@sha256:0123456789abcdef0123456789abcdef") is False
    assert dp._is_floating_image_ref("ghcr.io/anlostyle/auretone:latest@sha256:0123456789abcdef0123456789abcdef") is False

    # Case A: Original image is floating `:latest` -> restore must warn about re-pulling and ask confirmation
    with _MockPortainerServer(initial_image="ghcr.io/anlostyle/auretone:latest") as mock_ptr:
        env_file = tmp_path / ".env"
        state_file = tmp_path / ".portainer-deploy-state.json"
        env_file.write_text(
            f'PORTAINER_URL = "{mock_ptr.base_url}"\n'
            'PORTAINER_TOKEN = "ptr_test_token"\n'
            'PORTAINER_ENV_NAME = "local"\n'
            'STACK_NAME = "auretone"\n',
            encoding="utf-8",
        )
        common = ["--env-file", str(env_file), "--state-file", str(state_file), "--poll-interval", "0.01"]

        assert dp.main([*common, "--yes"], sleep_fn=lambda _s: None) == 0
        assert mock_ptr.current_compose_image() == "auretone:dev-test"
        updates_before = len(mock_ptr.stack_updates)
        capsys.readouterr()

        # Cancel on floating tag -> NO update request sent, state file preserved
        prompts: list[str] = []
        rc_cancel = dp.main(
            [*common, "--restore-official"],
            input_fn=lambda p: (prompts.append(p) or "no"),
            sleep_fn=lambda _s: None,
        )
        assert rc_cancel == 1
        assert len(prompts) == 1
        assert len(mock_ptr.stack_updates) == updates_before
        assert mock_ptr.current_compose_image() == "auretone:dev-test"
        assert state_file.exists()
        out_cancel = capsys.readouterr().out
        assert "重新拉取" in out_cancel
        assert "可能比替换前更新" in out_cancel

        # Confirm with yes -> restores to :latest with PullImage=True
        prompts.clear()
        rc_yes = dp.main(
            [*common, "--restore-official"],
            input_fn=lambda p: (prompts.append(p) or "yes"),
            sleep_fn=lambda _s: None,
        )
        assert rc_yes == 0
        assert len(prompts) == 1
        assert len(mock_ptr.stack_updates) == updates_before + 1
        assert mock_ptr.current_compose_image() == "ghcr.io/anlostyle/auretone:latest"
        assert mock_ptr.stack_updates[-1]["PullImage"] is True
        assert not state_file.exists()

        # Redeploy then restore with --yes -> skips prompt cleanly
        assert dp.main([*common, "--yes"], sleep_fn=lambda _s: None) == 0

        def _forbid_prompt(_p: str) -> str:
            raise AssertionError("--yes must skip confirmation prompt")

        rc_auto = dp.main([*common, "--restore-official", "--yes"], input_fn=_forbid_prompt, sleep_fn=lambda _s: None)
        assert rc_auto == 0
        assert mock_ptr.current_compose_image() == "ghcr.io/anlostyle/auretone:latest"

    # Case B: Original image is pinned by version or digest -> restore does NOT prompt
    for pinned_image in (
        "ghcr.io/anlostyle/auretone:v0.7.8",
        "ghcr.io/anlostyle/auretone@sha256:0123456789abcdef0123456789abcdef",
    ):
        with _MockPortainerServer(initial_image=pinned_image) as mock_ptr:
            env_file = tmp_path / ".env.pinned"
            state_file = tmp_path / ".portainer-deploy-state.pinned.json"
            env_file.write_text(
                f'PORTAINER_URL = "{mock_ptr.base_url}"\n'
                'PORTAINER_TOKEN = "ptr_test_token"\n'
                'PORTAINER_ENV_NAME = "local"\n'
                'STACK_NAME = "auretone"\n',
                encoding="utf-8",
            )
            common = ["--env-file", str(env_file), "--state-file", str(state_file), "--poll-interval", "0.01"]
            assert dp.main([*common, "--yes"], sleep_fn=lambda _s: None) == 0
            assert mock_ptr.current_compose_image() == "auretone:dev-test"

            def _must_not_prompt(_p: str) -> str:
                raise AssertionError(f"Pinned image {pinned_image} should not prompt on restore")

            rc = dp.main([*common, "--restore-official"], input_fn=_must_not_prompt, sleep_fn=lambda _s: None)
            assert rc == 0
            assert mock_ptr.current_compose_image() == pinned_image


def test_restore_prompts_when_compose_image_was_manually_changed(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    dp = _load_script("auretone_deploy_portainer_e2e4", "scripts/deploy_portainer.py")

    def fake_build_image_tar(repo_root: Path, platform: str, image_tag: str, version_label: str, builder: str) -> Path:
        tar_p = tmp_path / "img_manual.tar"
        tar_p.write_bytes(b"tar-stream-data")
        return tar_p

    monkeypatch.setattr(dp, "build_image_tar", fake_build_image_tar)

    with _MockPortainerServer(initial_image="ghcr.io/anlostyle/auretone:v0.7.5") as mock_ptr:
        env_file = tmp_path / ".env"
        state_file = tmp_path / ".portainer-deploy-state.json"
        env_file.write_text(
            f'PORTAINER_URL = "{mock_ptr.base_url}"\n'
            'PORTAINER_TOKEN = "ptr_test_token"\n'
            'PORTAINER_ENV_NAME = "local"\n'
            'STACK_NAME = "auretone"\n',
            encoding="utf-8",
        )
        common = ["--env-file", str(env_file), "--state-file", str(state_file), "--poll-interval", "0.01"]

        # Deploy test image (records v0.7.5 as original and auretone:dev-test as test_image)
        assert dp.main([*common, "--yes"], sleep_fn=lambda _s: None) == 0
        assert mock_ptr.current_compose_image() == "auretone:dev-test"

        # Simulate someone manually changing the image in Portainer to v0.7.7
        manual_img = "ghcr.io/anlostyle/auretone:v0.7.7"
        mock_ptr.compose, _ = dp.replace_compose_image(mock_ptr.compose, manual_img, service_name="auretone")
        mock_ptr.active_image = manual_img
        mock_ptr.active_image_id = "sha256:manual_v077"
        mock_ptr.images[manual_img] = "sha256:manual_v077"
        updates_before = len(mock_ptr.stack_updates)
        capsys.readouterr()

        # 1) Restore without --yes: shows current & target images, asks confirmation; cancel sends NO update
        prompts: list[str] = []
        rc_cancel = dp.main(
            [*common, "--restore-official"],
            input_fn=lambda p: (prompts.append(p) or "n"),
            sleep_fn=lambda _s: None,
        )
        assert rc_cancel == 1
        assert len(prompts) == 1
        assert len(mock_ptr.stack_updates) == updates_before
        assert mock_ptr.current_compose_image() == manual_img
        assert state_file.exists()
        out_cancel = capsys.readouterr().out
        assert manual_img in out_cancel
        assert "ghcr.io/anlostyle/auretone:v0.7.5" in out_cancel

        # 2) Confirm with yes: switches back to recorded v0.7.5
        prompts.clear()
        rc_yes = dp.main(
            [*common, "--restore-official"],
            input_fn=lambda p: (prompts.append(p) or "yes"),
            sleep_fn=lambda _s: None,
        )
        assert rc_yes == 0
        assert len(prompts) == 1
        assert len(mock_ptr.stack_updates) == updates_before + 1
        assert mock_ptr.current_compose_image() == "ghcr.io/anlostyle/auretone:v0.7.5"
        assert not state_file.exists()

        # 3) Manual change again + --yes: skips confirmation and switches cleanly
        assert dp.main([*common, "--yes"], sleep_fn=lambda _s: None) == 0
        mock_ptr.compose, _ = dp.replace_compose_image(mock_ptr.compose, manual_img, service_name="auretone")
        mock_ptr.active_image = manual_img
        mock_ptr.active_image_id = "sha256:manual_v077"

        def _forbid_prompt(_p: str) -> str:
            raise AssertionError("--yes must skip confirmation prompt")

        rc_auto = dp.main([*common, "--restore-official", "--yes"], input_fn=_forbid_prompt, sleep_fn=lambda _s: None)
        assert rc_auto == 0
        assert mock_ptr.current_compose_image() == "ghcr.io/anlostyle/auretone:v0.7.5"


def test_dotenv_test_image_reuses_official_latest_without_changing_compose(
    tmp_path: Path, monkeypatch
) -> None:
    dp = _load_script("auretone_deploy_portainer_same_tag", "scripts/deploy_portainer.py")
    built_tags: list[str] = []

    def fake_build_image_tar(repo_root: Path, platform: str, image_tag: str, version_label: str, builder: str) -> Path:
        built_tags.append(image_tag)
        tar_p = tmp_path / "same_tag.tar"
        tar_p.write_bytes(b"tar-official-tag")
        return tar_p

    monkeypatch.setattr(dp, "build_image_tar", fake_build_image_tar)

    official = "ghcr.io/anlostyle/auretone:latest"
    with _MockPortainerServer(initial_image=official) as mock_ptr:
        orig_compose = mock_ptr.compose
        env_file = tmp_path / ".env"
        state_file = tmp_path / ".portainer-deploy-state.json"
        env_file.write_text(
            f'PORTAINER_URL = "{mock_ptr.base_url}"\n'
            'PORTAINER_TOKEN = "ptr_test_token"\n'
            'PORTAINER_ENV_NAME = "local"\n'
            'STACK_NAME = "auretone"\n'
            f'TEST_IMAGE = "{official}"\n',
            encoding="utf-8",
        )
        common = ["--env-file", str(env_file), "--state-file", str(state_file), "--poll-interval", "0.01"]

        # Simulate loading the tar updating the remote image ID under the same `official` tag
        orig_do_post = mock_ptr.images
        mock_ptr.container_poll_plan = [("running", "healthy", 0)]

        # Patch inspect_image_id after upload by hooking upload_image_tar
        orig_upload = dp.PortainerClient.upload_image_tar

        def _upload_same_tag(self, endpoint_id: int, tar_path: Path) -> str:
            out = orig_upload(self, endpoint_id, tar_path)
            orig_do_post[official] = "sha256:local_test_under_official_tag"
            return out

        monkeypatch.setattr(dp.PortainerClient, "upload_image_tar", _upload_same_tag)

        assert dp.main([*common, "--yes"], sleep_fn=lambda _s: None) == 0
        assert built_tags == [official]
        # Compose file text stays 100% identical (still ghcr.io/anlostyle/auretone:latest)
        assert mock_ptr.compose == orig_compose
        assert mock_ptr.stack_updates[-1]["PullImage"] is False
        target_key = f"{mock_ptr.base_url}|local|auretone|auretone"
        assert dp.get_recorded_original_image(state_file, target_key) == official

        # CLI --image overrides .env TEST_IMAGE while keeping recorded original_image intact
        assert dp.main([*common, "--image", "custom-cli:test", "--yes"], sleep_fn=lambda _s: None) == 0
        assert built_tags[-1] == "custom-cli:test"
        assert mock_ptr.current_compose_image() == "custom-cli:test"
        assert dp.get_recorded_original_image(state_file, target_key) == official

        # Restore pulls the official image again cleanly
        assert dp.main([*common, "--restore-official", "--yes"], sleep_fn=lambda _s: None) == 0
        assert mock_ptr.compose == orig_compose
        assert mock_ptr.stack_updates[-1]["PullImage"] is True
        assert not state_file.exists()

        # Pure local custom tag without state file must NOT record itself as original_image
        assert dp.record_original_image_if_needed(
            state_file,
            target_key,
            current_image="my-local-only:dev",
            test_image="my-local-only:dev",
        ) is None


def _write_env(tmp_path: Path, base_url: str, *extra: str) -> tuple[Path, list[str]]:
    env_file = tmp_path / ".env"
    state_file = tmp_path / ".portainer-deploy-state.json"
    env_file.write_text(
        "\n".join([f'PORTAINER_URL = "{base_url}"', 'PORTAINER_TOKEN = "ptr_test_token"', *extra]) + "\n",
        encoding="utf-8",
    )
    return state_file, [
        "--env-file", str(env_file), "--state-file", str(state_file),
        "--wait-timeout", "0.2", "--poll-interval", "0.01",
    ]


def _fake_builder(tmp_path: Path):
    def build(_root: Path, _platform: str, _tag: str, _label: str, _builder: str) -> Path:
        tar_p = tmp_path / "img.tar"
        tar_p.write_bytes(b"tar-stream-data")
        return tar_p

    return build


def test_same_tag_deploys_keep_the_original_image_and_only_remove_test_builds(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    dp = _load_script("auretone_deploy_portainer_keep_original", "scripts/deploy_portainer.py")
    monkeypatch.setattr(dp, "build_image_tar", _fake_builder(tmp_path))
    official = "ghcr.io/anlostyle/auretone:latest"

    with _MockPortainerServer(initial_image=official) as mock_ptr:
        mock_ptr.load_tag = official
        state_file, common = _write_env(tmp_path, mock_ptr.base_url, f'TEST_IMAGE = "{official}"')
        key = f"{mock_ptr.base_url}|local|auretone|auretone"

        def deploy() -> int:
            return dp.main([*common, "--yes"], sleep_fn=lambda _s: None)

        def original_id() -> str:
            return dp.get_recorded_deploy_entry(state_file, key)["original_image_id"]

        # First replacement moves the shared tag; the official image behind it must survive
        assert deploy() == 0
        assert mock_ptr.active_image_id == "sha256:test_build_1"
        assert mock_ptr.deleted_images == []
        assert original_id() == "sha256:orig_v075"
        assert "sha256:orig_v075" in capsys.readouterr().out

        # Later replacements remove the previous test build only and keep the first record
        assert deploy() == 0
        assert mock_ptr.deleted_images == ["sha256:test_build_1"]
        assert original_id() == "sha256:orig_v075"

        # A failed rollout deletes nothing and its image is still recognised as a test build
        mock_ptr.container_poll_plan = [("restarting", "starting", 2)]
        assert deploy() == 1
        assert mock_ptr.deleted_images == ["sha256:test_build_1"]
        mock_ptr.container_poll_plan = [("running", "healthy", 0)]
        assert deploy() == 0
        assert mock_ptr.deleted_images == ["sha256:test_build_1", "sha256:test_build_3"]
        assert original_id() == "sha256:orig_v075"

        # The official image was pulled again in Portainer: it becomes the new original and is kept too
        mock_ptr.images[official] = mock_ptr.active_image_id = "sha256:orig_v079"
        assert deploy() == 0
        assert "sha256:orig_v079" not in mock_ptr.deleted_images
        assert original_id() == "sha256:orig_v079"

        # The preflight check and the restore both show the recorded ID
        capsys.readouterr()
        assert dp.main([*common, "--dry-run"]) == 0
        assert "sha256:orig_v079" in capsys.readouterr().out
        assert dp.main([*common, "--restore-official"], input_fn=lambda _p: "yes", sleep_fn=lambda _s: None) == 0
        assert "sha256:orig_v079" in capsys.readouterr().out
        assert not state_file.exists()
        assert not [i for i in mock_ptr.deleted_images if "orig" in i]


def test_unrecognised_image_behind_the_test_tag_is_kept(tmp_path: Path, monkeypatch, capsys) -> None:
    dp = _load_script("auretone_deploy_portainer_keep_unknown", "scripts/deploy_portainer.py")
    monkeypatch.setattr(dp, "build_image_tar", _fake_builder(tmp_path))
    official = "ghcr.io/anlostyle/auretone:latest"

    # The stack is pinned to a version while the server also holds an official image named like TEST_IMAGE
    with _MockPortainerServer(initial_image="ghcr.io/anlostyle/auretone:v0.7.8") as mock_ptr:
        mock_ptr.load_tag = official
        mock_ptr.images[official] = "sha256:official_latest"
        _state, common = _write_env(tmp_path, mock_ptr.base_url, f'TEST_IMAGE = "{official}"')
        assert dp.main([*common, "--yes"], sleep_fn=lambda _s: None) == 0
        assert mock_ptr.deleted_images == []
        assert "sha256:official_latest" in capsys.readouterr().out


def test_state_file_from_v078_still_cleans_up_default_test_tag(tmp_path: Path, monkeypatch) -> None:
    dp = _load_script("auretone_deploy_portainer_old_state", "scripts/deploy_portainer.py")
    monkeypatch.setattr(dp, "build_image_tar", _fake_builder(tmp_path))

    with _MockPortainerServer(initial_image="auretone:dev-test") as mock_ptr:
        mock_ptr.images["auretone:dev-test"] = mock_ptr.active_image_id = "sha256:old_test"
        state_file, common = _write_env(tmp_path, mock_ptr.base_url)
        key = f"{mock_ptr.base_url}|local|auretone|auretone"
        original = "ghcr.io/anlostyle/auretone:v0.7.8"
        # v0.7.8 stored no image IDs
        dp.save_deploy_state(
            state_file, {key: {"original_image": original, "test_image": "auretone:dev-test", "saved_at": 1}}
        )
        assert dp.main([*common, "--yes"], sleep_fn=lambda _s: None) == 0
        assert mock_ptr.deleted_images == ["sha256:old_test"]
        assert dp.get_recorded_original_image(state_file, key) == original
