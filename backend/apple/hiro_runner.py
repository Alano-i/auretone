"""Hiro CLI execution wrapper with quality step-down, lyrics capture, and error classification."""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from backend.config import AuretoneConfig
from backend.pipeline.audio import AUDIO_EXTENSIONS, ttml_to_lrc
from backend.pipeline.filters import clean_one_line


@dataclass
class HiroDownloadResult:
    audio_path: Path
    effective_quality: str
    lyrics_lrc: str = ""
    cover_bytes: bytes = b""


class HiroError(Exception):
    def __init__(self, message: str, *, rate_limited: bool = False, unavailable: bool = False) -> None:
        super().__init__(message)
        self.message = message
        self.rate_limited = rate_limited
        self.unavailable = unavailable


class HiroRunner:
    def __init__(self, cfg: AuretoneConfig) -> None:
        self.cfg = cfg

    def is_available(self) -> bool:
        return bool(shutil.which(self.cfg.hiro_bin) or Path(self.cfg.hiro_bin).is_file())

    def probe_version(self) -> str:
        if not self.is_available():
            return "unavailable"
        try:
            proc = subprocess.run(
                [self.cfg.hiro_bin, "--version"],
                capture_output=True,
                text=True,
                timeout=8,
            )
            text = clean_one_line(proc.stdout or proc.stderr, 120)
            return text or ("ok" if proc.returncode == 0 else "unavailable")
        except Exception:
            return "unavailable"

    @staticmethod
    def _extract_sidecar_lyrics(work_dir: Path) -> str:
        for lrc_path in sorted(work_dir.rglob("*.lrc")):
            if lrc_path.is_file() and lrc_path.stat().st_size > 0:
                text = lrc_path.read_text(encoding="utf-8", errors="replace").strip()
                if text:
                    return text + "\n"
        for ttml_path in sorted(work_dir.rglob("*.ttml")):
            if ttml_path.is_file() and ttml_path.stat().st_size > 0:
                converted = ttml_to_lrc(ttml_path.read_text(encoding="utf-8", errors="replace"))
                if converted:
                    return converted
        return ""

    @staticmethod
    def _extract_sidecar_cover(work_dir: Path) -> bytes:
        for ext in ("*.jpg", "*.jpeg", "*.png"):
            for img_path in sorted(work_dir.rglob(ext)):
                if img_path.is_file() and 1024 <= img_path.stat().st_size <= 12 * 1024 * 1024:
                    try:
                        return img_path.read_bytes()
                    except OSError:
                        continue
        return b""

    def download_track(
        self,
        view_url: str,
        state_dir: Path,
        work_dir: Path,
        *,
        quality_chain: tuple[str, ...] = ("hi-res", "alac", "aac"),
    ) -> HiroDownloadResult:
        if not self.is_available():
            raise HiroError("找不到 Hiro 可执行文件，请检查 AURETONE_HIRO_BIN 配置")

        last_err = "hiro 未生成音频文件"
        for q in quality_chain:
            shutil.rmtree(work_dir, ignore_errors=True)
            work_dir.mkdir(parents=True, exist_ok=True)
            out_path = work_dir / "output.m4a"
            cmd = [
                self.cfg.hiro_bin,
                "run",
                view_url,
                "-o",
                str(out_path),
                "--quality",
                q,
                "--state",
                str(state_dir),
                "--overwrite",
            ]
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(work_dir),
                    capture_output=True,
                    text=True,
                    timeout=self.cfg.job_timeout_secs,
                    env=os.environ.copy(),
                )
            except subprocess.TimeoutExpired as exc:
                raise HiroError(f"Hiro 下载超时（>{int(self.cfg.job_timeout_secs)}s）") from exc

            chosen: Path | None = None
            if proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0:
                chosen = out_path
            elif proc.returncode == 0:
                cands = [
                    p
                    for p in work_dir.rglob("*")
                    if p.is_file() and p.suffix.lower() in AUDIO_EXTENSIONS and p.stat().st_size > 512
                ]
                if cands:
                    chosen = max(cands, key=lambda p: p.stat().st_size)

            if chosen is not None:
                lrc = self._extract_sidecar_lyrics(work_dir)
                cov = self._extract_sidecar_cover(work_dir)
                return HiroDownloadResult(audio_path=chosen, effective_quality=q, lyrics_lrc=lrc, cover_bytes=cov)

            combined = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
            low = combined.lower()
            last_err = f"hiro exit={proc.returncode} (quality={q}): {clean_one_line(combined[-500:], 320)}"

            if q != quality_chain[-1] and "no variant matches" in low:
                continue
            rate_limited = any(k in low for k in ("429", "too many requests", "rate limit", "throttl"))
            unavailable = any(
                k in low
                for k in (
                    "unavailable",
                    "not available",
                    "no asset",
                    "territory",
                    "storefront",
                    "404",
                    "no playable",
                )
            )
            raise HiroError(last_err, rate_limited=rate_limited, unavailable=unavailable)

        raise HiroError(last_err, unavailable=True)
