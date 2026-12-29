#!/usr/bin/env python3
"""本地测试镜像构建并直传 Portainer 工具（不推送 Docker Hub / GHCR 任何公共仓库）。

工作流程：
1. 读取项目根目录 .env 中的 PORTAINER_URL / PORTAINER_TOKEN / PORTAINER_ENV_NAME / STACK_NAME；
2. 自动探测 Portainer 目标环境的真实 CPU 架构（如 x86_64 -> linux/amd64）并展示当前运行镜像，提示备份数据目录并请求输入 yes 确认；
3. 将替换前的原镜像引用持久化到本地状态文件（.portainer-deploy-state.json，连续执行 make p 不会覆盖首次记录的原镜像）；
4. 自适应本机 Docker Buildx 驱动打包测试镜像 tar 包，并通过 Portainer Docker Engine API (/images/load) 流式直传导入（curl --upload-file / urllib 文件流）；
5. 精准替换 Stack 中目标服务镜像（保留全部原注释与排版）重建容器，轮询等待容器进入 running / healthy（及可选 /api/health 校验）确认服务正常后再清理旧测试镜像。
   只清理能确认由本工具部署的测试镜像；测试镜像与正式镜像同名时，原正式镜像会保留并记录编号。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request as UrlRequest, urlopen

SYSTEM_CURL_PATH = "/usr/bin/curl"
DEFAULT_TEST_IMAGE = "auretone:dev-test"
OFFICIAL_IMAGE = "ghcr.io/anlostyle/auretone:latest"
DEFAULT_STATE_FILENAME = ".portainer-deploy-state.json"
IMAGE_LINE_RE = re.compile(r"""^(\s*image\s*:\s*)(['"]?)([^\s#'"]+)(['"]?)(\s*(?:#.*)?)$""", re.MULTILINE)
SERVICE_HEADER_RE = re.compile(r"^([ \t]*)([A-Za-z0-9_.-]+)\s*:\s*(?:#.*)?$")
PINNED_VERSION_TAG_RE = re.compile(
    r"^(?:"
    r"v?\d+\.\d+(?:\.\d+)*(?:[-+._][A-Za-z0-9._-]+)?"
    r"|\d{8}(?:[-_.][A-Za-z0-9._-]+)?"
    r"|(?:sha[-_]?|git[-_]?)[0-9a-f]{7,40}"
    r"|(?=[0-9a-f]*\d)[0-9a-f]{7,40}"
    r")$",
    re.IGNORECASE,
)


class PortainerError(RuntimeError):
    """Portainer 请求或部署异常。"""


def read_dotenv(path: Path) -> dict[str, str]:
    """解析项目 .env 文件（兼容等号两侧空格、引号包裹及行尾 # 注释）。"""
    if not path.is_file():
        raise FileNotFoundError(f"未找到配置文件：{path}（可参考 .env.example 创建）")

    values: dict[str, str] = {}
    for line_no, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
        if not m:
            raise ValueError(f".env 第 {line_no} 行格式无效，应为 KEY = VALUE")
        key, val = m.groups()
        if len(val) >= 2 and val[0] in ("'", '"') and val[-1] == val[0]:
            val = val[1:-1]
        elif val and val[0] in ("'", '"'):
            end_quote = val.find(val[0], 1)
            if end_quote != -1:
                val = val[1:end_quote]
            else:
                val = val.split("#", 1)[0].strip().strip("'\"")
        else:
            val = val.split("#", 1)[0].strip()
        values[key] = val
    return values


def require_key(config: dict[str, str], key: str) -> str:
    val = (config.get(key) or "").strip()
    if not val:
        raise ValueError(f".env 中缺少必填项：{key}")
    return val


def _redact(text: str, secret: str) -> str:
    return text.replace(secret, "***") if (secret and text) else text


def _state_target_key(base_url: str, env_name: str, stack_name: str, service_name: str) -> str:
    return f"{base_url.rstrip('/')}|{env_name}|{stack_name}|{service_name}"


def load_deploy_state(state_file: Path) -> dict[str, dict[str, Any]]:
    if not state_file.is_file():
        return {}
    try:
        raw = json.loads(state_file.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("targets"), dict):
            return {str(k): dict(v) for k, v in raw["targets"].items() if isinstance(v, dict)}
    except (OSError, json.JSONDecodeError):
        return {}
    return {}


def save_deploy_state(state_file: Path, targets: dict[str, dict[str, Any]]) -> None:
    payload = {"version": 1, "targets": targets}
    tmp_path = state_file.with_suffix(state_file.suffix + ".tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp_path, 0o600)
    tmp_path.replace(state_file)


def _should_pull_on_restore(image_ref: str) -> bool:
    """含仓库域名或路径的远端镜像恢复时拉取同步，纯本地标签不强拉外部仓库。"""
    first_seg = image_ref.split("/", 1)[0] if "/" in image_ref else ""
    return bool("/" in image_ref and ("." in first_seg or ":" in first_seg or first_seg == "localhost"))


def record_original_image_if_needed(
    state_file: Path,
    target_key: str,
    *,
    current_image: str,
    test_image: str,
    current_image_id: str = "",
) -> str | None:
    """记录替换前的原始镜像引用与编号；若当前已在运行测试镜像（连续多次 make p），保留首次记录的原镜像不覆盖。"""
    targets = load_deploy_state(state_file)
    existing = targets.get(target_key) or {}
    saved_original = str(existing.get("original_image") or "").strip()
    saved_test = str(existing.get("test_image") or "").strip()
    known_test_ids = _known_test_image_ids(existing)
    fresh_entry: dict[str, Any] = {
        "original_image": current_image,
        "original_image_id": "" if current_image_id in known_test_ids else current_image_id,
        "test_image": test_image,
        "test_image_ids": known_test_ids,
        "saved_at": int(time.time()),
    }

    is_already_test = current_image == test_image or (saved_test and current_image == saved_test)
    if is_already_test:
        if not saved_original and current_image == test_image and _should_pull_on_restore(current_image):
            targets[target_key] = fresh_entry
            save_deploy_state(state_file, targets)
            return current_image
        updates: dict[str, Any] = {}
        if saved_original and saved_test != test_image:
            updates["test_image"] = test_image
        # 同名标签下，正在运行的若不是本工具部署过的镜像，说明已在 Portainer 重新拉取过正式镜像，更新原镜像编号
        if (
            saved_original == current_image
            and current_image_id
            and current_image_id not in known_test_ids
            and current_image_id != existing.get("original_image_id")
        ):
            updates["original_image_id"] = current_image_id
        if updates:
            targets[target_key] = {**existing, **updates, "updated_at": int(time.time())}
            save_deploy_state(state_file, targets)
        return saved_original or None

    targets[target_key] = fresh_entry
    save_deploy_state(state_file, targets)
    return current_image


def _known_test_image_ids(entry: dict[str, Any]) -> list[str]:
    raw = entry.get("test_image_ids")
    return [str(item) for item in raw if item] if isinstance(raw, list) else []


def record_test_image_id(state_file: Path, target_key: str, image_id: str) -> None:
    """记下本工具导入的测试镜像编号，之后清理时据此区分测试镜像与正式镜像。"""
    targets = load_deploy_state(state_file)
    entry = targets.get(target_key) or {}
    known = _known_test_image_ids(entry)
    if not image_id or image_id in known:
        return
    targets[target_key] = {**entry, "test_image_ids": [*known, image_id]}
    save_deploy_state(state_file, targets)


def is_removable_test_image(state_file: Path, target_key: str, image_id: str, *, target_image: str) -> bool:
    """只有能确认是测试镜像时才允许删除；无法确认的（可能是正式镜像）一律保留。"""
    entry = load_deploy_state(state_file).get(target_key) or {}
    if not image_id or image_id == entry.get("original_image_id"):
        return False
    return image_id in _known_test_image_ids(entry) or target_image == DEFAULT_TEST_IMAGE


def get_recorded_deploy_entry(state_file: Path, target_key: str) -> dict[str, str]:
    entry = load_deploy_state(state_file).get(target_key) or {}
    return {
        "original_image": str(entry.get("original_image") or "").strip(),
        "original_image_id": str(entry.get("original_image_id") or "").strip(),
        "test_image": str(entry.get("test_image") or "").strip(),
    }


def get_recorded_original_image(state_file: Path, target_key: str) -> str | None:
    orig = get_recorded_deploy_entry(state_file, target_key)["original_image"]
    return orig or None


def clear_recorded_original_image(state_file: Path, target_key: str) -> None:
    targets = load_deploy_state(state_file)
    if target_key in targets:
        targets.pop(target_key, None)
        if targets:
            save_deploy_state(state_file, targets)
        else:
            state_file.unlink(missing_ok=True)


def prompt_yes(prompt_text: str, input_fn: Callable[[str], str] = input) -> bool:
    """严格要求输入 `yes` 才返回 True；EOF 或其他任何输入均视为取消。"""
    try:
        answer = input_fn(prompt_text)
    except (EOFError, KeyboardInterrupt):
        print("", file=sys.stderr)
        return False
    return answer.strip() == "yes"


class PortainerClient:
    """封装 Portainer API 调用；macOS 优先使用系统签名 curl (-K -)，其余环境自动回退标准库流式请求。"""

    def __init__(self, base_url: str, token: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        if sys.platform == "darwin" and os.path.isfile(SYSTEM_CURL_PATH):
            self.curl_bin: str | None = SYSTEM_CURL_PATH
        else:
            self.curl_bin = shutil.which("curl")

    @staticmethod
    def _escape(val: str) -> str:
        return val.replace("\\", "\\\\").replace('"', '\\"').replace("\r", "").replace("\n", "")

    @staticmethod
    def _decode_body(raw_body: bytes) -> Any:
        if not raw_body:
            return None
        try:
            return json.loads(raw_body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return raw_body.decode("utf-8", errors="replace")

    def _request_via_curl(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        *,
        json_payload: Any | None,
        upload_file: Path | None,
        timeout: float,
    ) -> Any:
        assert self.curl_bin is not None
        tmp_body_path: str | None = None
        try:
            cfg_lines = [
                f'request = "{self._escape(method)}"',
                f'max-time = "{timeout:.1f}"',
            ]
            if json_payload is not None:
                raw_bytes = json.dumps(json_payload, ensure_ascii=False).encode("utf-8")
                fd, tmp_body_path = tempfile.mkstemp(prefix="auretone-ptr-", suffix=".json")
                os.chmod(tmp_body_path, 0o600)
                with os.fdopen(fd, "wb") as fh:
                    fh.write(raw_bytes)
                cfg_lines.append(f'data-binary = "@{self._escape(tmp_body_path)}"')
            elif upload_file is not None:
                # 使用 upload-file (-T) 配合 request = "POST" 流式分块读取文件，避免 data-binary 将数百 MB 镜像包一次性读入内存
                cfg_lines.append(f'upload-file = "{self._escape(str(upload_file))}"')

            for k, v in headers.items():
                cfg_lines.append(f'header = "{self._escape(f"{k}: {v}")}"')

            cfg_bytes = ("\n".join(cfg_lines) + "\n").encode("utf-8")
            proc = subprocess.run(
                [self.curl_bin, "--noproxy", "*", "-sS", "-K", "-", "-w", "\n%{http_code}", url],
                input=cfg_bytes,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
        finally:
            if tmp_body_path and os.path.exists(tmp_body_path):
                os.unlink(tmp_body_path)

        if proc.returncode != 0:
            detail = _redact(proc.stderr.decode("utf-8", errors="replace").strip(), self.token) or f"curl exit {proc.returncode}"
            raise PortainerError(f"请求 Portainer 失败：{detail}")

        raw_out = proc.stdout
        raw_body, _, code_raw = raw_out.rpartition(b"\n") if b"\n" in raw_out else (b"", b"", raw_out)
        try:
            status = int(code_raw.decode("ascii").strip())
        except ValueError as exc:
            raise PortainerError(f"Portainer 返回无效状态码：{code_raw!r}") from exc

        if status >= 400:
            msg = _redact(raw_body.decode("utf-8", errors="replace")[:400], self.token)
            raise PortainerError(f"Portainer HTTP {status}：{msg}")

        return self._decode_body(raw_body)

    def _request_via_urllib(
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        *,
        json_payload: Any | None,
        upload_file: Path | None,
        timeout: float,
    ) -> Any:
        try:
            if upload_file is not None:
                size = upload_file.stat().st_size
                req_headers = {**headers, "Content-Length": str(size)}
                with upload_file.open("rb") as fh:
                    req = UrlRequest(url, data=fh, headers=req_headers, method=method)
                    with urlopen(req, timeout=timeout) as resp:
                        return self._decode_body(resp.read())
            body = json.dumps(json_payload, ensure_ascii=False).encode("utf-8") if json_payload is not None else None
            req = UrlRequest(url, data=body, headers=headers, method=method)
            with urlopen(req, timeout=timeout) as resp:
                return self._decode_body(resp.read())
        except HTTPError as exc:
            msg = _redact(exc.read().decode("utf-8", errors="replace")[:400], self.token)
            raise PortainerError(f"Portainer HTTP {exc.code}：{msg}") from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise PortainerError(f"请求 Portainer 失败：{_redact(str(exc), self.token)}") from exc

    def request(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        json_payload: Any | None = None,
        upload_file: Path | None = None,
        content_type: str | None = None,
        timeout: float = 30.0,
    ) -> Any:
        url = f"{self.base_url}{path}"
        if query:
            url = f"{url}?{urlencode(query)}"

        headers: dict[str, str] = {"X-API-Key": self.token, "Accept": "application/json"}
        if json_payload is not None:
            headers["Content-Type"] = "application/json"
        elif upload_file is not None:
            size = upload_file.stat().st_size
            headers["Content-Type"] = content_type or "application/x-tar"
            headers["Content-Length"] = str(size)
            headers["Expect"] = ""

        if self.curl_bin:
            return self._request_via_curl(
                method,
                url,
                headers,
                json_payload=json_payload,
                upload_file=upload_file,
                timeout=timeout,
            )
        return self._request_via_urllib(
            method,
            url,
            headers,
            json_payload=json_payload,
            upload_file=upload_file,
            timeout=timeout,
        )

    def find_endpoint_id(self, env_name: str) -> int:
        for ep in self.request("GET", "/api/endpoints") or []:
            if ep.get("Name") == env_name:
                return int(ep["Id"])
        raise PortainerError(f"在 Portainer 中未找到环境：{env_name}")

    def detect_platform(self, endpoint_id: int) -> str:
        info = self.request("GET", f"/api/endpoints/{endpoint_id}/docker/info") or {}
        arch = str(info.get("Architecture") or "").lower()
        if arch in ("x86_64", "amd64"):
            return "linux/amd64"
        if arch in ("aarch64", "arm64"):
            return "linux/arm64"
        raise PortainerError(f"暂不支持的远端 Docker 架构：{arch or 'unknown'}")

    def find_stack(self, stack_name: str, endpoint_id: int) -> dict[str, Any]:
        for st in self.request("GET", "/api/stacks") or []:
            if st.get("Name") == stack_name and int(st.get("EndpointId", -1)) == endpoint_id:
                return st
        raise PortainerError(f"在环境 ID={endpoint_id} 中未找到 Stack：{stack_name}")

    def get_stack_compose(self, stack_id: int, endpoint_id: int) -> str:
        res = self.request("GET", f"/api/stacks/{stack_id}/file", query={"endpointId": endpoint_id})
        content = res.get("StackFileContent") if isinstance(res, dict) else ""
        if not content:
            raise PortainerError(f"读取 Stack (ID={stack_id}) 的 Compose 内容失败")
        return str(content)

    def inspect_image_id(self, endpoint_id: int, image_ref: str) -> str:
        encoded_ref = quote(image_ref, safe="")
        try:
            res = self.request("GET", f"/api/endpoints/{endpoint_id}/docker/images/{encoded_ref}/json")
            return str(res.get("Id") or "") if isinstance(res, dict) else ""
        except PortainerError:
            return ""

    def running_image_id(self, endpoint_id: int, stack_name: str, service_name: str, image_ref: str) -> str:
        """目标服务当前容器实际使用的镜像编号；找不到容器时回退为该镜像标签指向的编号。"""
        try:
            summary = self.find_service_container(endpoint_id, stack_name, service_name) or {}
        except PortainerError:
            summary = {}
        return str(summary.get("ImageID") or "") or self.inspect_image_id(endpoint_id, image_ref)

    def upload_image_tar(self, endpoint_id: int, tar_path: Path) -> str:
        res = self.request(
            "POST",
            f"/api/endpoints/{endpoint_id}/docker/images/load",
            query={"quiet": "0"},
            upload_file=tar_path,
            content_type="application/x-tar",
            timeout=600.0,
        )
        raw_text = json.dumps(res, ensure_ascii=False) if not isinstance(res, str) else res
        for line in raw_text.splitlines():
            s = line.strip()
            if not s:
                continue
            try:
                item = json.loads(s)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict) and (item.get("error") or item.get("errorDetail")):
                err_msg = item.get("error") or item.get("errorDetail")
                raise PortainerError(f"远端 Docker 导入镜像包失败：{err_msg}")
        return raw_text

    def remove_old_image(self, endpoint_id: int, image_id: str) -> None:
        if not image_id:
            return
        try:
            self.request("DELETE", f"/api/endpoints/{endpoint_id}/docker/images/{quote(image_id, safe='')}", timeout=20.0)
        except PortainerError:
            pass

    def update_stack(
        self,
        stack_id: int,
        endpoint_id: int,
        compose_content: str,
        env_list: list[dict[str, Any]],
        *,
        pull_image: bool,
    ) -> None:
        self.request(
            "PUT",
            f"/api/stacks/{stack_id}",
            query={"endpointId": endpoint_id},
            json_payload={
                "StackFileContent": compose_content,
                "Env": env_list or [],
                "Prune": False,
                "PullImage": pull_image,
            },
            timeout=180.0,
        )

    def find_service_container(self, endpoint_id: int, stack_name: str, service_name: str) -> dict[str, Any] | None:
        containers = self.request(
            "GET",
            f"/api/endpoints/{endpoint_id}/docker/containers/json",
            query={"all": "1"},
        )
        if not isinstance(containers, list):
            return None

        matched: list[dict[str, Any]] = []
        for c in containers:
            if not isinstance(c, dict):
                continue
            labels = c.get("Labels") or {}
            proj = str(labels.get("com.docker.compose.project") or "")
            svc = str(labels.get("com.docker.compose.service") or "")
            if proj == stack_name and svc == service_name:
                matched.append(c)
                continue
            names = [str(n).lstrip("/") for n in (c.get("Names") or [])]
            if service_name in names or f"{stack_name}-{service_name}-1" in names or f"{stack_name}_{service_name}_1" in names:
                matched.append(c)

        if not matched:
            return None
        matched.sort(key=lambda item: int(item.get("Created") or 0), reverse=True)
        return matched[0]

    def fetch_container_log_tail(self, endpoint_id: int, container_id: str, tail: int = 20) -> str:
        try:
            res = self.request(
                "GET",
                f"/api/endpoints/{endpoint_id}/docker/containers/{quote(container_id, safe='')}/logs",
                query={"stdout": "1", "stderr": "1", "tail": str(tail)},
                timeout=15.0,
            )
            text = res if isinstance(res, str) else json.dumps(res, ensure_ascii=False)
            cleaned = "".join(ch for ch in text if ch in ("\n", "\t") or ord(ch) >= 32).strip()
            return cleaned[-1200:]
        except PortainerError:
            return ""

    def check_http_health(self, health_url: str, timeout: float = 5.0) -> bool:
        if self.curl_bin:
            proc = subprocess.run(
                [self.curl_bin, "--noproxy", "*", "-fsS", "--max-time", f"{timeout:.1f}", health_url],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
            if proc.returncode != 0:
                return False
            raw = proc.stdout.decode("utf-8", errors="replace")
        else:
            try:
                with urlopen(health_url, timeout=timeout) as resp:
                    if resp.status != 200:
                        return False
                    raw = resp.read().decode("utf-8", errors="replace")
            except (HTTPError, URLError, TimeoutError, OSError):
                return False
        try:
            payload = json.loads(raw)
            return isinstance(payload, dict) and payload.get("ok") is True
        except json.JSONDecodeError:
            return False

    def wait_service_healthy(
        self,
        endpoint_id: int,
        stack_name: str,
        service_name: str,
        *,
        expected_image: str = "",
        expected_image_id: str = "",
        health_url: str = "",
        timeout: float = 90.0,
        poll_interval: float = 2.0,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> dict[str, Any]:
        """轮询目标容器直到变为 running / healthy（及可选 /api/health 正常返回）；崩溃或超时抛出 PortainerError。"""
        deadline = time.monotonic() + max(0.1, timeout)
        last_status_desc = "未找到目标容器"
        last_container_id = ""

        while True:
            summary = self.find_service_container(endpoint_id, stack_name, service_name)
            if summary and summary.get("Id"):
                cid = str(summary["Id"])
                last_container_id = cid
                detail = self.request(
                    "GET",
                    f"/api/endpoints/{endpoint_id}/docker/containers/{quote(cid, safe='')}/json",
                ) or {}
                c_img_id = str(detail.get("Image") or summary.get("ImageID") or "")
                c_img_name = str((detail.get("Config") or {}).get("Image") or summary.get("Image") or "")

                image_matches = True
                if expected_image_id and c_img_id and c_img_id != expected_image_id:
                    image_matches = False
                elif not expected_image_id and expected_image and c_img_name and c_img_name != expected_image:
                    image_matches = False

                state = detail.get("State") if isinstance(detail.get("State"), dict) else {}
                status = str(state.get("Status") or summary.get("State") or "").lower()
                health_obj = state.get("Health") if isinstance(state.get("Health"), dict) else None
                health_status = str((health_obj or {}).get("Status") or "").lower()
                restart_count = int(detail.get("RestartCount") or state.get("RestartCount") or 0)

                if not image_matches:
                    last_status_desc = f"等待新容器接管（当前仍为 {c_img_name or c_img_id[:12]}）"
                else:
                    last_status_desc = f"state={status or 'unknown'}" + (f", health={health_status}" if health_status else "")
                    if status in ("restarting", "exited", "dead") or health_status == "unhealthy" or restart_count > 0:
                        logs = self.fetch_container_log_tail(endpoint_id, cid)
                        log_hint = f"\n最近容器日志：\n{logs}" if logs else ""
                        raise PortainerError(f"容器启动异常（{last_status_desc}, restarts={restart_count}）{log_hint}")

                    if status == "running":
                        docker_ready = (health_obj is None) or (health_status == "healthy")
                        http_ready = (not health_url) or self.check_http_health(health_url)
                        if docker_ready and http_ready:
                            return detail
                        if health_url and not docker_ready and http_ready:
                            return detail

            if time.monotonic() >= deadline:
                logs = self.fetch_container_log_tail(endpoint_id, last_container_id) if last_container_id else ""
                log_hint = f"\n最近容器日志：\n{logs}" if logs else ""
                raise PortainerError(f"等待服务健康就绪超时（{timeout:.0f}s，最后状态：{last_status_desc}）{log_hint}")

            sleep_fn(poll_interval)


def replace_compose_image(
    compose_text: str,
    target_image: str,
    *,
    service_name: str = "auretone",
) -> tuple[str, str]:
    """在保留原有全部注释与缩进的前提下，精准替换目标服务块内的 image: 字段。"""
    lines = compose_text.splitlines(keepends=True)
    in_services = False
    services_indent = -1
    svc_indent: int | None = None
    in_target_service = False
    target_range: tuple[int, int] | None = None
    start_idx = 0

    for idx, raw in enumerate(lines):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" \t"))
        hdr = SERVICE_HEADER_RE.match(raw.rstrip("\r\n"))
        if not in_services:
            if hdr and hdr.group(2) == "services":
                in_services = True
                services_indent = indent
            continue
        if indent <= services_indent:
            if in_target_service:
                target_range = (start_idx, idx)
                in_target_service = False
            in_services = False
            continue
        if hdr and (svc_indent is None or indent == svc_indent):
            svc_indent = indent
            if in_target_service:
                target_range = (start_idx, idx)
            in_target_service = hdr.group(2) == service_name
            if in_target_service:
                start_idx = idx
    if in_target_service and target_range is None:
        target_range = (start_idx, len(lines))

    def _sub_block(block: str) -> tuple[str, str] | None:
        m = IMAGE_LINE_RE.search(block)
        if not m:
            return None
        old_img = m.group(3)
        new_block = IMAGE_LINE_RE.sub(
            lambda x: f"{x.group(1)}{x.group(2)}{target_image}{x.group(4)}{x.group(5)}",
            block,
            count=1,
        )
        return new_block, old_img

    if target_range is not None:
        lo, hi = target_range
        sub = _sub_block("".join(lines[lo:hi]))
        if sub is not None:
            new_seg, old_image = sub
            return "".join(lines[:lo]) + new_seg + "".join(lines[hi:]), old_image

    all_matches = list(IMAGE_LINE_RE.finditer(compose_text))
    if len(all_matches) == 1:
        res = _sub_block(compose_text)
        assert res is not None
        return res
    if not all_matches:
        raise ValueError("Stack Compose 文件中未找到 `image:` 配置行")
    raise ValueError(f"Compose 含多个服务且未找到名为 `{service_name}` 的服务 `image:` 行，请通过 SERVICE_NAME 或 --service 指定")


def read_local_version(repo_root: Path) -> str:
    init_file = repo_root / "backend" / "__init__.py"
    m = re.search(r'__version__\s*=\s*"([^"]+)"', init_file.read_text(encoding="utf-8"))
    base_ver = m.group(1) if m else "0.0.0"
    sha = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    return f"{base_ver}-test.{sha}" if sha else f"{base_ver}-test"


def detect_buildx_driver(builder: str) -> str:
    cmd = ["docker", "buildx", "inspect"]
    if builder:
        cmd.append(builder)
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    for line in (proc.stdout or "").splitlines():
        if line.strip().lower().startswith("driver:"):
            return line.split(":", 1)[1].strip().lower()
    return "docker"


def build_image_tar(repo_root: Path, platform: str, image_tag: str, version_label: str, builder: str) -> Path:
    driver = detect_buildx_driver(builder)
    fd, tar_str = tempfile.mkstemp(prefix="auretone-image-", suffix=".tar")
    os.close(fd)
    tar_path = Path(tar_str)

    base_cmd = ["docker", "buildx", "build"]
    if builder:
        base_cmd.extend(["--builder", builder])
    base_cmd.extend(
        [
            "--platform",
            platform,
            "--build-arg",
            f"AURETONE_VERSION={version_label}",
            "-t",
            image_tag,
        ]
    )

    print(f"==> [1/4] 正在本地构建测试镜像 {image_tag}（目标架构：{platform}，驱动：{driver}，标签：{version_label}）…")
    started = time.monotonic()
    try:
        if driver == "docker-container":
            cmd = [*base_cmd, "--output", f"type=docker,dest={tar_path}", "."]
            proc = subprocess.run(cmd, cwd=str(repo_root), check=False)
            if proc.returncode != 0:
                raise RuntimeError("Docker buildx 测试镜像构建失败")
        else:
            cmd = [*base_cmd, "--load", "."]
            proc = subprocess.run(cmd, cwd=str(repo_root), check=False)
            if proc.returncode != 0:
                raise RuntimeError("Docker 测试镜像构建失败")
            save_proc = subprocess.run(["docker", "save", "-o", str(tar_path), image_tag], cwd=str(repo_root), check=False)
            if save_proc.returncode != 0:
                raise RuntimeError("docker save 导出测试镜像包失败")

        if not tar_path.is_file() or tar_path.stat().st_size == 0:
            raise RuntimeError("未生成有效的测试镜像 tar 包")
    except BaseException:
        tar_path.unlink(missing_ok=True)
        raise

    size_mb = tar_path.stat().st_size / (1024 * 1024)
    print(f"    构建完成（耗时 {time.monotonic() - started:.1f}s，镜像包体积 {size_mb:.1f} MB）")
    return tar_path


def _is_floating_image_ref(image_ref: str) -> bool:
    """判断镜像引用是否为 latest 等浮动标签（带 @digest 摘要或明确锁定版本号的返回 False）。"""
    ref = image_ref.strip()
    if not ref:
        return True
    if "@" in ref:
        _, digest = ref.split("@", 1)
        if ":" in digest and len(digest.split(":", 1)[1].strip()) >= 12:
            return False
    last_seg = ref.rsplit("/", 1)[-1]
    if ":" not in last_seg:
        return True
    tag = last_seg.split(":", 1)[1].strip()
    if not tag:
        return True
    return not bool(PINNED_VERSION_TAG_RE.fullmatch(tag))


def main(
    argv: list[str] | None = None,
    *,
    input_fn: Callable[[str], str] = input,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> int:
    parser = argparse.ArgumentParser(description="打包本地测试镜像并直传替换 Portainer Stack（零外部仓库推送）")
    parser.add_argument("--env-file", type=Path, help=".env 文件路径（默认项目根目录 .env）")
    parser.add_argument("--state-file", type=Path, help=f"记录替换前原镜像的本地状态文件（默认项目根目录 {DEFAULT_STATE_FILENAME}）")
    parser.add_argument(
        "--image",
        default="",
        help=f"本地测试镜像标签（优先命令行参数，其次读取 .env 中 TEST_IMAGE，默认 {DEFAULT_TEST_IMAGE}）",
    )
    parser.add_argument("--service", default="", help="Compose 中要替换镜像的服务名（默认读取 SERVICE_NAME 或 auretone）")
    parser.add_argument("--builder", default="", help="可选：指定 docker buildx builder 名称")
    parser.add_argument("--health-url", default="", help="可选：额外校验的服务健康检查 URL（如 http://192.168.1.10:8780/api/health）")
    parser.add_argument("--wait-timeout", type=float, default=90.0, help="替换后等待容器 running/healthy 的超时秒数（默认 90）")
    parser.add_argument("--poll-interval", type=float, default=2.0, help="轮询容器健康状态的间隔秒数（默认 2）")
    parser.add_argument("--yes", "-y", action="store_true", help="跳过交互式 yes 确认（供自动化脚本使用）")
    parser.add_argument("--restore-official", action="store_true", help="恢复为替换前记录的原镜像版本（无记录时经确认切回官方 latest）")
    parser.add_argument("--official-image", default="", help=f"恢复时显式指定目标镜像（默认优先读取替换前记录的原镜像，无记录时回退 {OFFICIAL_IMAGE}）")
    parser.add_argument("--dry-run", action="store_true", help="仅检查 Portainer 连通性与目标 Stack，不构建不部署")
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parents[1]
    env_file = args.env_file or (repo_root / ".env")
    state_file = args.state_file or (repo_root / DEFAULT_STATE_FILENAME)

    try:
        cfg = read_dotenv(env_file)
        base_url = require_key(cfg, "PORTAINER_URL")
        token = require_key(cfg, "PORTAINER_TOKEN")
        env_name = cfg.get("PORTAINER_ENV_NAME", "").strip() or "local"
        stack_name = cfg.get("STACK_NAME", "").strip() or "auretone"
        service_name = args.service.strip() or cfg.get("SERVICE_NAME", "").strip() or "auretone"
        configured_test_image = args.image.strip() or cfg.get("TEST_IMAGE", "").strip() or DEFAULT_TEST_IMAGE
        health_url = args.health_url.strip() or cfg.get("APP_HEALTH_URL", "").strip()
        target_key = _state_target_key(base_url, env_name, stack_name, service_name)

        client = PortainerClient(base_url, token)
        endpoint_id = client.find_endpoint_id(env_name)
        target_platform = client.detect_platform(endpoint_id)
        stack = client.find_stack(stack_name, endpoint_id)
        stack_id = int(stack["Id"])
        compose_raw = client.get_stack_compose(stack_id, endpoint_id)

        recorded_entry = get_recorded_deploy_entry(state_file, target_key)
        recorded_orig = recorded_entry["original_image"] or None
        recorded_orig_id = recorded_entry["original_image_id"]
        expected_test_image = recorded_entry["test_image"] or configured_test_image
        explicit_restore_img = args.official_image.strip()
        need_fallback_confirm = False

        if args.restore_official:
            if explicit_restore_img:
                target_image = explicit_restore_img
            elif recorded_orig:
                target_image = recorded_orig
            else:
                target_image = OFFICIAL_IMAGE
                need_fallback_confirm = True
        else:
            target_image = configured_test_image

        new_compose, current_image = replace_compose_image(compose_raw, target_image, service_name=service_name)

        print(f"Portainer 地址：{base_url} · 环境：{env_name} (ID={endpoint_id}, 架构={target_platform})")
        print(f"目标 Stack：{stack_name} (ID={stack_id}, 服务={service_name}) · 当前镜像：{current_image} -> 目标镜像：{target_image}")

        if args.dry_run:
            if recorded_orig:
                print(f"本地已记录替换前原镜像：{recorded_orig}" + (f"（编号 {recorded_orig_id}）" if recorded_orig_id else ""))
            print("检查通过（--dry-run），未执行构建与替换。")
            return 0

        if args.restore_official:
            pull_on_restore = _should_pull_on_restore(target_image)
            is_floating_restore = pull_on_restore and _is_floating_image_ref(target_image)
            is_manual_image_change = current_image != expected_test_image
            if recorded_orig_id:
                print(f"替换前的镜像编号：{recorded_orig_id}（恢复后本地记录会清除，如需回到这个确切版本请先记下）")

            confirm_reasons: list[str] = []
            if need_fallback_confirm:
                confirm_reasons.append(
                    f"未在 {state_file.name} 中找到该 Stack 替换前的原镜像记录，将切换到默认官方镜像 {OFFICIAL_IMAGE}。"
                )
            if is_manual_image_change:
                confirm_reasons.append(
                    f"当前 Stack 镜像（{current_image}）已不是此前部署的测试镜像（{expected_test_image}），"
                    f"可能已在 Portainer 中手动换过镜像；继续执行将切换为 {target_image}。"
                )
            if is_floating_restore:
                confirm_reasons.append(
                    f"目标镜像 {target_image} 是浮动标签（如 latest），恢复时会重新拉取，实际版本可能比替换前更新。"
                )

            if confirm_reasons and not args.yes:
                print("\n提示：执行恢复前请确认以下情况：")
                print(f"  - 当前镜像：{current_image}")
                print(f"  - 目标镜像：{target_image}")
                for reason in confirm_reasons:
                    print(f"  - {reason}")
                print("  - 注意：切回镜像不会还原数据库，数据回滚需依赖事先备份。")
                if not prompt_yes(f"确认将镜像从 {current_image} 切换为 {target_image}？请输入 yes 继续：", input_fn=input_fn):
                    print("已取消恢复操作。")
                    return 1

            print(f"==> [1/2] 正在将 Stack「{stack_name}」恢复为镜像 {target_image}（pull={pull_on_restore}）…")
            client.update_stack(stack_id, endpoint_id, new_compose, stack.get("Env") or [], pull_image=pull_on_restore)
            print(f"==> [2/2] 正在等待容器启动并通过健康检查（超时 {args.wait_timeout:.0f}s）…")
            client.wait_service_healthy(
                endpoint_id,
                stack_name,
                service_name,
                expected_image=target_image,
                health_url=health_url,
                timeout=args.wait_timeout,
                poll_interval=args.poll_interval,
                sleep_fn=sleep_fn,
            )
            clear_recorded_original_image(state_file, target_key)
            print(f"==> 已成功恢复并验证服务健康：{target_image}")
            return 0

        if not args.yes:
            print(
                "\n警告：即将使用本地测试代码构建镜像并直接接管上述 Stack 中正在运行的服务！\n"
                "      测试容器将共享该实例现有的正式数据库（/data）与曲库目录（/music），请务必先备份数据目录。"
            )
            if not prompt_yes("确认已做好备份并继续替换正在运行的实例？请输入 yes 继续：", input_fn=input_fn):
                print("已取消测试镜像构建与替换。")
                return 1

        saved_orig = record_original_image_if_needed(
            state_file,
            target_key,
            current_image=current_image,
            test_image=target_image,
            current_image_id=client.running_image_id(endpoint_id, stack_name, service_name, current_image),
        )
        restore_hint_img = saved_orig or OFFICIAL_IMAGE

        old_img_id = client.inspect_image_id(endpoint_id, target_image)
        ver_label = read_local_version(repo_root)
        tar_path = build_image_tar(repo_root, target_platform, target_image, ver_label, args.builder)
        try:
            print(f"==> [2/4] 正在流式直传测试镜像包至 Portainer ({base_url}) …")
            up_started = time.monotonic()
            load_out = client.upload_image_tar(endpoint_id, tar_path)
            print(f"    上传导入完成（耗时 {time.monotonic() - up_started:.1f}s）：{load_out.strip()}")
        finally:
            tar_path.unlink(missing_ok=True)

        new_img_id = client.inspect_image_id(endpoint_id, target_image)
        record_test_image_id(state_file, target_key, new_img_id)
        print(f"==> [3/4] 正在更新 Portainer Stack「{stack_name}」切换到测试镜像 {target_image} …")
        client.update_stack(stack_id, endpoint_id, new_compose, stack.get("Env") or [], pull_image=False)

        print(f"==> [4/4] 正在等待新容器启动并通过健康检查（超时 {args.wait_timeout:.0f}s）…")
        try:
            client.wait_service_healthy(
                endpoint_id,
                stack_name,
                service_name,
                expected_image=target_image,
                expected_image_id=new_img_id,
                health_url=health_url,
                timeout=args.wait_timeout,
                poll_interval=args.poll_interval,
                sleep_fn=sleep_fn,
            )
        except PortainerError as exc:
            raise PortainerError(
                f"{exc}\n"
                f"恢复指引：旧测试镜像尚未删除；排查修复后可重新部署，或执行 `make p-official` 恢复至替换前的镜像（{restore_hint_img}）。"
            ) from exc

        if old_img_id and new_img_id and old_img_id != new_img_id:
            if is_removable_test_image(state_file, target_key, old_img_id, target_image=target_image):
                client.remove_old_image(endpoint_id, old_img_id)
            else:
                print(f"    已保留服务器上原来名为 {target_image} 的镜像（编号 {old_img_id}），未删除。")

        print(f"==> 部署完成且服务健康就绪！（当前测试镜像：{target_image}，标识：{ver_label}）")
        print(f"    提示：测试结束后执行 `make p-official` 可恢复回原镜像 {restore_hint_img}。")
        return 0
    except (FileNotFoundError, ValueError, PortainerError, RuntimeError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
