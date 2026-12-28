"""OpenSubsonic wire protocol: request parameters, response envelope (XML/JSON/JSONP) and errors."""

from __future__ import annotations

import json
import logging
import re
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any

from fastapi import Request, Response

from backend import __version__

API_VERSION = "1.16.1"
XML_NAMESPACE = "http://subsonic.org/restapi"
MAX_FORM_BYTES = 1024 * 1024
CALLBACK_RE = re.compile(r"^[A-Za-z_$][\w$.]{0,127}$")
XML_ILLEGAL_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
SECRET_QUERY_RE = re.compile(r"([?&](?:p|t|s|apiKey)=)[^&]*")

ERR_GENERIC = 0
ERR_MISSING_PARAM = 10
ERR_BAD_CREDENTIALS = 40
ERR_AUTH_UNSUPPORTED = 42
ERR_FORBIDDEN = 50
ERR_NOT_FOUND = 70


class SubsonicError(Exception):
    def __init__(self, code: int, message: str, *, http_status: int = 200) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status


class Params:
    """Query string and form parameters; every one of them may be repeated."""

    def __init__(self, pairs: list[tuple[str, str]]) -> None:
        self._values: dict[str, list[str]] = {}
        for key, value in pairs:
            self._values.setdefault(key, []).append(value)

    @classmethod
    async def from_request(cls, request: Request) -> Params:
        pairs = list(request.query_params.multi_items())
        content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if request.method == "POST" and content_type == "application/x-www-form-urlencoded":
            body = bytearray()
            async for chunk in request.stream():
                body += chunk
                if len(body) > MAX_FORM_BYTES:
                    raise SubsonicError(ERR_GENERIC, "请求内容过大", http_status=413)
            pairs += urllib.parse.parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True)
        return cls(pairs)

    def has(self, key: str) -> bool:
        return key in self._values

    def get(self, key: str, default: str = "") -> str:
        return self._values.get(key, [default])[0]

    def all(self, key: str) -> list[str]:
        return [v for v in self._values.get(key, []) if v]

    def require(self, key: str) -> str:
        value = self.get(key)
        if not value:
            raise SubsonicError(ERR_MISSING_PARAM, f"缺少必需参数：{key}")
        return value

    def integer(self, key: str, default: int, *, lo: int = 0, hi: int = 10**9) -> int:
        raw = self.get(key)
        if not raw:
            return default
        try:
            return max(lo, min(hi, int(raw)))
        except ValueError:
            raise SubsonicError(ERR_GENERIC, f"参数 {key} 必须是整数") from None

    def flag(self, key: str, default: bool = False) -> bool:
        raw = self.get(key).strip().lower()
        return raw in ("true", "1", "yes") if raw else default


def iso_time(epoch: int) -> str:
    return datetime.fromtimestamp(int(epoch), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return XML_ILLEGAL_RE.sub("", str(value))


def _fill_xml(node: ET.Element, data: dict[str, Any]) -> None:
    """Scalars become attributes, objects and lists child elements, and `value` the element's text."""
    for key, value in data.items():
        if isinstance(value, dict):
            _fill_xml(ET.SubElement(node, key), value)
        elif isinstance(value, list):
            for item in value:
                child = ET.SubElement(node, key)
                if isinstance(item, dict):
                    _fill_xml(child, item)
                else:
                    child.text = _text(item)
        elif value is None:
            continue
        elif key == "value":
            node.text = _text(value)
        else:
            node.set(key, _text(value))


def _drop_none(data: Any) -> Any:
    if isinstance(data, dict):
        return {k: _drop_none(v) for k, v in data.items() if v is not None}
    return [_drop_none(v) for v in data] if isinstance(data, list) else data


def render(params: Params, payload: dict[str, Any] | None = None, *, error: SubsonicError | None = None) -> Response:
    """Build the response in the format requested by `f`. None values are omitted."""
    envelope: dict[str, Any] = {
        "status": "failed" if error else "ok",
        "version": API_VERSION,
        "type": "auretone",
        "serverVersion": __version__,
        "openSubsonic": True,
        **(payload or {}),
    }
    if error:
        envelope["error"] = {"code": error.code, "message": error.message}
    status = error.http_status if error else 200

    fmt = params.get("f", "xml").lower()
    callback = params.get("callback")
    if fmt == "json" or (fmt == "jsonp" and not CALLBACK_RE.match(callback)):
        body = json.dumps({"subsonic-response": _drop_none(envelope)}, ensure_ascii=False)
        return Response(body, status_code=status, media_type="application/json")
    if fmt == "jsonp":
        body = json.dumps({"subsonic-response": _drop_none(envelope)})  # ASCII only: U+2028 is not valid in old JS
        return Response(
            f"{callback}({body});",
            status_code=status,
            media_type="application/javascript",
            headers={"X-Content-Type-Options": "nosniff"},
        )
    root = ET.Element("subsonic-response", {"xmlns": XML_NAMESPACE})
    _fill_xml(root, envelope)
    body = '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")
    return Response(body, status_code=status, media_type="text/xml; charset=utf-8")


class RedactCredentials(logging.Filter):
    """Subsonic clients authenticate in the query string; keep that out of uvicorn's access log."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                SECRET_QUERY_RE.sub(r"\1***", arg) if isinstance(arg, str) and arg.startswith("/rest/") else arg
                for arg in record.args
            )
        return True


def redact_access_log() -> None:
    access_log = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, RedactCredentials) for f in access_log.filters):
        access_log.addFilter(RedactCredentials())
