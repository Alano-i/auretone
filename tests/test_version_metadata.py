"""Keep the version number consistent across backend, frontend, Docker image, and the publish workflow."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml
from fastapi.testclient import TestClient

from backend import __version__
from backend.app import create_app
from backend.config import AuretoneConfig

ROOT = Path(__file__).resolve().parent.parent
EXPECTED_VERSION = "0.8.4"


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _docker_steps() -> dict[str, dict[str, Any]]:
    workflow = yaml.safe_load(_read(".github/workflows/docker-publish.yml"))
    steps = workflow["jobs"]["docker"]["steps"]
    return {step.get("id") or step.get("uses", "").split("@")[0]: step for step in steps}


def test_backend_and_pyproject_versions_match() -> None:
    assert __version__ == EXPECTED_VERSION
    assert tomllib.loads(_read("pyproject.toml"))["project"]["version"] == EXPECTED_VERSION


@pytest.mark.parametrize(("rel", "count"), [("frontend/index.html", 2), ("frontend/app.js", 2)])
def test_static_cache_busters_match_version(rel: str, count: int) -> None:
    assert re.findall(r"\?v=([\w.\-]+)", _read(rel)) == [EXPECTED_VERSION] * count


def test_dockerfile_exposes_version_metadata() -> None:
    dockerfile = _read("Dockerfile")
    assert re.findall(r"^ARG AURETONE_VERSION=(\S+)$", dockerfile, re.M) == [EXPECTED_VERSION]
    assert re.search(r"^ENV AURETONE_VERSION=\$\{AURETONE_VERSION\}$", dockerfile, re.M)
    assert 'org.opencontainers.image.title="Auretone"' in dockerfile
    assert 'org.opencontainers.image.version="${AURETONE_VERSION}"' in dockerfile
    assert "org.opencontainers.image.source=" in dockerfile
    assert "org.opencontainers.image.description=" in dockerfile
    # ENV/LABEL can only expand an ARG that was declared earlier.
    assert dockerfile.index("ARG AURETONE_VERSION") < dockerfile.index("${AURETONE_VERSION}")


def test_health_reports_version_and_html_has_version_elements(tmp_path: Path) -> None:
    cfg = AuretoneConfig(
        data_dir=tmp_path / "data",
        music_dir=tmp_path / "music",
        hiro_bin=str(tmp_path / "missing-hiro"),
        start_worker=False,
    )
    with TestClient(create_app(cfg)) as client:
        health = client.get("/api/health").json()
        assert health["version"] == EXPECTED_VERSION
        assert health["hiro_available"] is False
        assert health["hiro_version"] == "unavailable"
        assert {"ok", "service", "needs_setup"} <= health.keys()

        html = client.get("/").text
        assert 'id="sidebarVersion"' in html
        assert 'id="authVersion"' in html

        js = client.get("/static/app.js").text
        assert '["system", "系统"]' in js
        assert 'id="sysAuretoneVersion"' in js
        assert 'id="sysHiroVersion"' in js


def test_publish_workflow_injects_app_version() -> None:
    steps = _docker_steps()
    order = list(steps)
    assert order.index("appver") < order.index("meta") < order.index("docker/build-push-action")
    assert "backend import __version__" in steps["appver"]["run"]
    assert "GITHUB_OUTPUT" in steps["appver"]["run"]

    app_version = "${{ steps.appver.outputs.version }}"
    assert f"org.opencontainers.image.version={app_version}" in steps["meta"]["with"]["labels"].splitlines()
    build = steps["docker/build-push-action"]["with"]
    assert f"AURETONE_VERSION={app_version}" in build["build-args"].splitlines()
    assert build["labels"] == "${{ steps.meta.outputs.labels }}"


def test_publish_workflow_only_moves_latest_on_release_tags() -> None:
    meta = _docker_steps()["meta"]["with"]
    # Disable the implicit latest so the explicit rule below is the only source of it.
    assert "latest=false" in meta["flavor"].splitlines()

    tags = meta["tags"].splitlines()
    latest = [line for line in tags if "latest" in line]
    assert len(latest) == 1
    assert "startsWith(github.ref, 'refs/tags/v')" in latest[0]
    assert "refs/heads" not in latest[0]
    assert "||" not in latest[0]

    for rule in (
        "type=semver,pattern={{version}}",
        "type=semver,pattern=v{{version}}",
        "type=semver,pattern={{major}}.{{minor}}",
        "type=edge,branch=main",
        "type=sha,prefix=sha-",
    ):
        assert rule in tags
