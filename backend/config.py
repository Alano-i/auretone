"""Runtime configuration for Auretone."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)


def _env_optional_path(name: str) -> Path | None:
    raw = (os.environ.get(name) or "").strip()
    return Path(raw).expanduser().resolve() if raw else None


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        val = int(os.environ.get(name, "").strip() or default)
    except ValueError:
        val = default
    return max(lo, min(hi, val))


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    try:
        val = float(os.environ.get(name, "").strip() or default)
    except ValueError:
        val = default
    return max(lo, min(hi, val))


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off")


@dataclass
class AuretoneConfig:
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("AURETONE_DATA_DIR") or "./data").expanduser().resolve())
    music_dir: Path = field(default_factory=lambda: Path(os.environ.get("AURETONE_MUSIC_DIR") or "./music").expanduser().resolve())
    trash_dir: Path | None = field(default_factory=lambda: _env_optional_path("AURETONE_TRASH_DIR"))
    bind: str = field(default_factory=lambda: os.environ.get("AURETONE_BIND") or "0.0.0.0")
    port: int = field(default_factory=lambda: _env_int("AURETONE_PORT", 8780, 1, 65535))

    # Auth / sessions
    admin_user: str = field(default_factory=lambda: (os.environ.get("AURETONE_ADMIN_USER") or "").strip())
    admin_password: str = field(default_factory=lambda: os.environ.get("AURETONE_ADMIN_PASSWORD") or "")
    session_ttl_days: int = field(default_factory=lambda: _env_int("AURETONE_SESSION_TTL_DAYS", 30, 1, 365))
    cookie_secure: bool = field(default_factory=lambda: _env_bool("AURETONE_COOKIE_SECURE", False))
    enable_api_docs: bool = field(default_factory=lambda: _env_bool("AURETONE_ENABLE_API_DOCS", False))

    # Audio & metadata defaults (can also be overridden in DB settings)
    default_output_format: str = field(
        default_factory=lambda: (os.environ.get("AURETONE_OUTPUT_FORMAT") or "flac").strip().lower()
    )
    default_metadata_lang: str = field(
        default_factory=lambda: (os.environ.get("AURETONE_METADATA_LANG") or "zh-Hans-CN").strip() or "zh-Hans-CN"
    )
    default_simplify_lyrics: bool = field(default_factory=lambda: _env_bool("AURETONE_SIMPLIFY_LYRICS", False))
    default_write_lrc: bool = field(default_factory=lambda: _env_bool("AURETONE_WRITE_LRC", False))
    default_concurrency: int = field(default_factory=lambda: _env_int("AURETONE_CONCURRENCY", 3, 1, 4))
    default_throttle_min_secs: float = field(default_factory=lambda: _env_float("AURETONE_THROTTLE_MIN_SECS", 0.0, 0.0, 60.0))
    default_throttle_max_secs: float = field(default_factory=lambda: _env_float("AURETONE_THROTTLE_MAX_SECS", 0.0, 0.0, 120.0))

    # External binaries & Apple catalog endpoints
    hiro_bin: str = field(default_factory=lambda: (os.environ.get("AURETONE_HIRO_BIN") or "hiro").strip() or "hiro")
    ffmpeg_bin: str = field(default_factory=lambda: (os.environ.get("AURETONE_FFMPEG_BIN") or "ffmpeg").strip() or "ffmpeg")
    amp_api_base: str = field(
        default_factory=lambda: (os.environ.get("AURETONE_AMP_API_BASE") or "https://amp-api.music.apple.com").rstrip("/")
    )
    amp_web_base: str = field(
        default_factory=lambda: (os.environ.get("AURETONE_AMP_WEB_BASE") or "https://music.apple.com").rstrip("/")
    )
    amp_token_override: str = field(default_factory=lambda: (os.environ.get("AURETONE_AMP_TOKEN") or "").strip())
    job_timeout_secs: float = field(default_factory=lambda: _env_float("AURETONE_JOB_TIMEOUT_SECS", 600.0, 15.0, 3600.0))
    login_timeout_secs: float = field(default_factory=lambda: _env_float("AURETONE_LOGIN_TIMEOUT_SECS", 180.0, 30.0, 900.0))
    auto_scan_interval_secs: float = field(
        default_factory=lambda: _env_float("AURETONE_AUTO_SCAN_INTERVAL_SECS", 30.0, 0.0, 3600.0)
    )
    start_worker: bool = field(default_factory=lambda: _env_bool("AURETONE_START_WORKER", True))

    def __post_init__(self) -> None:
        self.data_dir = Path(self.data_dir).expanduser().resolve()
        self.music_dir = Path(self.music_dir).expanduser().resolve()
        if self.trash_dir is None or not str(self.trash_dir).strip():
            self.trash_dir = (self.data_dir / "trash").resolve()
        else:
            self.trash_dir = Path(self.trash_dir).expanduser().resolve()
        if self.trash_dir == self.music_dir:
            raise ValueError(
                f"回收站目录（{self.trash_dir}）不能与曲库目录（{self.music_dir}）相同，请检查 AURETONE_TRASH_DIR 配置"
            )
        if self.music_dir.is_relative_to(self.trash_dir):
            raise ValueError(
                f"回收站目录（{self.trash_dir}）不能包含曲库目录（{self.music_dir}），请检查 AURETONE_TRASH_DIR 配置"
            )
        if self.default_output_format not in ("flac", "alac"):
            self.default_output_format = "flac"
        if self.default_throttle_max_secs < self.default_throttle_min_secs:
            self.default_throttle_max_secs = self.default_throttle_min_secs

    @property
    def db_path(self) -> Path:
        return self.data_dir / "auretone.db"

    @property
    def accounts_dir(self) -> Path:
        return self.data_dir / "accounts"

    @property
    def staging_dir(self) -> Path:
        return self.data_dir / "staging"

    @property
    def covers_dir(self) -> Path:
        return self.data_dir / "covers"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.music_dir.mkdir(parents=True, exist_ok=True)
        self.accounts_dir.mkdir(parents=True, exist_ok=True)
        self.staging_dir.mkdir(parents=True, exist_ok=True)
        self.covers_dir.mkdir(parents=True, exist_ok=True)
        from backend.pipeline.trash import probe_trash_writable

        assert self.trash_dir is not None
        ok, err = probe_trash_writable(self.trash_dir, create=True)
        if not ok:
            logger.warning(
                "回收站目录不可写（%s）：%s；涉及备份到回收站的音质替换与去重操作将中止并保留原文件",
                self.trash_dir,
                err,
            )
