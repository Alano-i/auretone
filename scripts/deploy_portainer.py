#!/usr/bin/env python3
"""本地测试镜像构建并直传 Portainer 工具（不推送 Docker Hub / GHCR 任何公共仓库）。

工作流程：
1. 读取项目根目录 .env 中的 PORTAINER_URL / PORTAINER_TOKEN / PORTAINER_ENV_NAME / STACK_NAME；
2. 自动探测 Portainer 目标环境的真实 CPU 架构（如 x86_64 -> linux/amd64）；
3. 自适应本机 Docker Buildx 驱动（docker-container 或原生 docker 驱动）打包测试镜像 tar 包；
4. 通过 Portainer Docker Engine API (/images/load) 局域网流式直传导入镜像并校验导入结果；
5. 精准替换 Stack 中目标服务镜像（保留全部原注释与排版，PullImage=false）平滑重建容器，并清理旧悬空测试镜像。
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
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request as UrlRequest, urlopen

SYSTEM_CURL_PATH = "/usr/bin/curl"
DEFAULT_TEST_IMAGE = "auretone:dev-test"
OFFICIAL_IMAGE = "ghcr.io/anlostyle/auretone:latest"
IMAGE_LINE_RE = re.compile(r"""^(\s*image\s*:\s*)(['"]?)([^\s#'"]+)(['"]?)(\s*(?:#.*)?)$""", re.MULTILINE)
SERVICE_HEADER_RE = re.compile(r"^([ \t]*)([A-Za-z0-9_.-]+)\s*:\s*(?:#.*)?$")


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
        except json.JSONDecodeError:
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
                cfg_lines.append(f'data-binary = "@{self._escape(str(upload_file))}"')

            for k, v in headers.items():
                cfg_lines.append(f'header = "{self._escape(f"{k}: {v}")}"')

            cfg_bytes = ("\n".join(cfg_lines) + "\n").encode("utf-8")
            proc = subprocess.run(
                [self.curl_bin, "-sS", "-K", "-", "-w", "\n%{http_code}", url],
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
            headers["Content-Type"] = content_type or "application/x-tar"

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

    print(f"==> [1/3] 正在本地构建测试镜像 {image_tag}（目标架构：{platform}，驱动：{driver}，标签：{version_label}）…")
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


def main() -> int:
    parser = argparse.ArgumentParser(description="打包本地测试镜像并直传替换 Portainer Stack（零外部仓库推送）")
    parser.add_argument("--env-file", type=Path, help=".env 文件路径（默认项目根目录 .env）")
    parser.add_argument("--image", default=DEFAULT_TEST_IMAGE, help=f"本地测试镜像标签（默认 {DEFAULT_TEST_IMAGE}）")
    parser.add_argument("--service", default="", help="Compose 中要替换镜像的服务名（默认读取 SERVICE_NAME 或 auretone）")
    parser.add_argument("--builder", default="", help="可选：指定 docker buildx builder 名称")
    parser.add_argument("--restore-official", action="store_true", help=f"恢复为官方正式镜像 {OFFICIAL_IMAGE} 并拉取更新")
    parser.add_argument("--official-image", default=OFFICIAL_IMAGE, help=f"恢复时使用的官方镜像（默认 {OFFICIAL_IMAGE}）")
    parser.add_argument("--dry-run", action="store_true", help="仅检查 Portainer 连通性与目标 Stack，不构建不部署")
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parents[1]
    env_file = args.env_file or (repo_root / ".env")

    try:
        cfg = read_dotenv(env_file)
        base_url = require_key(cfg, "PORTAINER_URL")
        token = require_key(cfg, "PORTAINER_TOKEN")
        env_name = cfg.get("PORTAINER_ENV_NAME", "").strip() or "local"
        stack_name = cfg.get("STACK_NAME", "").strip() or "auretone"
        service_name = args.service.strip() or cfg.get("SERVICE_NAME", "").strip() or "auretone"

        client = PortainerClient(base_url, token)
        endpoint_id = client.find_endpoint_id(env_name)
        target_platform = client.detect_platform(endpoint_id)
        stack = client.find_stack(stack_name, endpoint_id)
        stack_id = int(stack["Id"])
        compose_raw = client.get_stack_compose(stack_id, endpoint_id)

        target_image = args.official_image if args.restore_official else args.image
        new_compose, current_image = replace_compose_image(compose_raw, target_image, service_name=service_name)

        print(f"Portainer 地址：{base_url} · 环境：{env_name} (ID={endpoint_id}, 架构={target_platform})")
        print(f"目标 Stack：{stack_name} (ID={stack_id}, 服务={service_name}) · 当前镜像：{current_image} -> 目标镜像：{target_image}")

        if args.dry_run:
            print("检查通过（--dry-run），未执行构建与替换。")
            return 0

        if args.restore_official:
            print(f"==> 正在将 Stack「{stack_name}」恢复为官方镜像 {target_image} 并拉取更新…")
            client.update_stack(stack_id, endpoint_id, new_compose, stack.get("Env") or [], pull_image=True)
            print(f"==> 已恢复官方正式版镜像：{target_image}")
            return 0

        old_img_id = client.inspect_image_id(endpoint_id, target_image)
        ver_label = read_local_version(repo_root)
        tar_path = build_image_tar(repo_root, target_platform, target_image, ver_label, args.builder)
        try:
            print(f"==> [2/3] 正在直传测试镜像包至 Portainer ({base_url}) …")
            up_started = time.monotonic()
            load_out = client.upload_image_tar(endpoint_id, tar_path)
            print(f"    上传导入完成（耗时 {time.monotonic() - up_started:.1f}s）：{load_out.strip()}")
        finally:
            tar_path.unlink(missing_ok=True)

        new_img_id = client.inspect_image_id(endpoint_id, target_image)
        print(f"==> [3/3] 正在更新 Portainer Stack「{stack_name}」切换到测试镜像 {target_image} …")
        client.update_stack(stack_id, endpoint_id, new_compose, stack.get("Env") or [], pull_image=False)

        if old_img_id and new_img_id and old_img_id != new_img_id:
            client.remove_old_image(endpoint_id, old_img_id)

        print(f"==> 部署完成！测试版容器已启动（镜像：{target_image}，标识：{ver_label}）。")
        print("    提示：测试结束后如需切回官方正式版，可执行 `make p-official`。")
        return 0
    except (FileNotFoundError, ValueError, PortainerError, RuntimeError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
