"""Shared test setup."""

from __future__ import annotations

from http.server import HTTPServer
from typing import Any

import pytest

from backend.imports import ImportServiceError, itunes, sources

# The mock servers get a dozen connections at once; the default backlog of 5 resets some of them on a busy machine.
HTTPServer.request_queue_size = 128


def _blocked_itunes_http_get(url: str, _timeout: float) -> tuple[int, bytes]:
    raise itunes.ItunesSearchError(f"测试环境禁止真实网络访问 iTunes：{url.split('?', 1)[0]}")


def _blocked_source_http_fetch(
    url: str,
    _data: bytes | None,
    _headers: dict[str, str],
    _timeout: float,
    _max_bytes: int,
) -> tuple[int, dict[str, str], bytes]:
    raise ImportServiceError("provider_error", f"测试环境禁止真实网络访问外部来源：{url.split('?', 1)[0]}", 502)


@pytest.fixture(autouse=True)
def _block_external_import_network_and_reset_itunes(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Block real network calls for iTunes search & Netease/QQ sources and reset global iTunes limiter per test."""
    monkeypatch.setattr(itunes, "_default_http_get", _blocked_itunes_http_get)
    monkeypatch.setattr(sources.ExternalSourceClient, "_default_http_fetch", staticmethod(_blocked_source_http_fetch))
    global_client = itunes.get_global_itunes_client()
    global_client.reset_state()
    yield
    global_client.reset_state()
