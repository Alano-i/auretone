"""Safe cross-filesystem trash backup/move helpers and bounded trash directory stats."""

from __future__ import annotations

import logging
import os
import shutil
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TRASH_STATS_MAX_FILES = 10_000
TRASH_STATS_MAX_SECS = 2.0
_TEMP_PREFIXES = (".auretone-trash-", ".auretone-write-check-")


def prune_empty_parents(
    start_dir: Path,
    stop_root: Path,
    *,
    keep_dirs: tuple[Path, ...] = (),
) -> None:
    """Remove empty directories walking upward from ``start_dir``, stopping strictly below ``stop_root``.

    Directories listed in ``keep_dirs`` (and any of their ancestors) are never removed.
    """
    root = stop_root.resolve()
    protected = tuple(p.resolve() for p in keep_dirs if p is not None)
    cur = start_dir.resolve()
    while cur != root and cur.is_relative_to(root):
        if any(cur == p or p.is_relative_to(cur) for p in protected):
            break
        try:
            if any(cur.iterdir()):
                break
            cur.rmdir()
            cur = cur.parent
        except OSError:
            break


def probe_trash_writable(trash_dir: Path, *, create: bool = True) -> tuple[bool, str]:
    """Verify real filesystem writability of ``trash_dir`` without raising.

    Returns ``(is_writable, error_detail)``. Uses an actual temp-file write + unlink so read-only
    bind mounts and chmod restrictions are detected reliably even under root in containers.
    """
    try:
        if create:
            trash_dir.mkdir(parents=True, exist_ok=True)
        elif not trash_dir.exists():
            # Check nearest existing ancestor without mutating disk on read-only status queries.
            probe_parent = trash_dir
            while not probe_parent.exists() and probe_parent != probe_parent.parent:
                probe_parent = probe_parent.parent
            if not probe_parent.is_dir():
                return False, f"目录不存在且上级不可访问：{probe_parent}"
            probe_file = probe_parent / f".auretone-write-check-{uuid.uuid4().hex}"
            try:
                probe_file.write_bytes(b"")
            finally:
                if probe_file.exists():
                    try:
                        probe_file.unlink()
                    except OSError:
                        pass
            return True, ""
        if not trash_dir.is_dir():
            return False, f"路径不是目录：{trash_dir}"
        probe_file = trash_dir / f".auretone-write-check-{uuid.uuid4().hex}"
        try:
            probe_file.write_bytes(b"")
        finally:
            if probe_file.exists():
                try:
                    probe_file.unlink()
                except OSError:
                    pass
        return True, ""
    except OSError as exc:
        return False, str(exc)


def _atomic_copy_verified(src: Path, dst: Path, trash_dir: Path) -> Path:
    """Copy ``src`` to a temp file in ``trash_dir``, verify byte size, and atomically rename to ``dst``."""
    src_size = src.stat().st_size
    tmp = trash_dir / f".auretone-trash-{uuid.uuid4().hex}.part"
    try:
        shutil.copy2(str(src), str(tmp))
        if not tmp.is_file() or tmp.stat().st_size != src_size:
            raise OSError(f"回收站备份大小校验失败（源文件 {src_size} 字节），已中止操作")
        os.replace(str(tmp), str(dst))
    except OSError as exc:
        if "回收站" in str(exc):
            raise
        raise OSError(f"回收站目录不可写，备份文件失败（{trash_dir}）：{exc}") from exc
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    if not dst.is_file() or dst.stat().st_size != src_size:
        raise OSError("回收站备份校验失败，已中止操作")
    return dst


def backup_file_to_trash(audio_path: Path, trash_dir: Path, *, tag: str = "") -> Path:
    """Atomically copy ``audio_path`` (and sidecar ``.lrc`` if present) into ``trash_dir`` and verify size.

    Safe across filesystems: writes full contents to a temporary file inside ``trash_dir``, verifies the
    copied size against the source, and renames it into place. Never touches the source file.
    """
    try:
        trash_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise OSError(f"回收站目录不可写，无法访问或创建（{trash_dir}）：{exc}") from exc

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    prefix = f"{stamp}-{tag or uuid.uuid4().hex[:8]}"
    dst = trash_dir / f"{prefix}-{audio_path.name}"
    if dst.exists():
        dst = trash_dir / f"{prefix}-{uuid.uuid4().hex[:4]}-{audio_path.name}"

    _atomic_copy_verified(audio_path, dst, trash_dir)

    lrc = audio_path.with_suffix(".lrc")
    if lrc.is_file():
        try:
            _atomic_copy_verified(lrc, dst.with_suffix(".lrc"), trash_dir)
        except OSError:
            pass
    return dst


def move_file_to_trash(
    audio_path: Path,
    trash_dir: Path,
    music_root: Path,
    tag: str = "",
) -> Path | None:
    """Safely move an audio file (and sidecar ``.lrc`` if present) into ``trash_dir``.

    Always completes a full verified copy into ``trash_dir`` before removing the source file so an
    interrupted cross-filesystem move never loses or truncates the original file.
    """
    if not audio_path.is_file():
        return None
    lrc = audio_path.with_suffix(".lrc")
    had_lrc = lrc.is_file()
    parent = audio_path.parent
    dst = backup_file_to_trash(audio_path, trash_dir, tag=tag)
    audio_path.unlink()
    if had_lrc and lrc.is_file() and dst.with_suffix(".lrc").is_file():
        try:
            lrc.unlink()
        except OSError:
            pass
    prune_empty_parents(parent, music_root, keep_dirs=(trash_dir,))
    return dst


def trash_dir_stats(
    trash_dir: Path,
    *,
    max_files: int = TRASH_STATS_MAX_FILES,
    max_secs: float = TRASH_STATS_MAX_SECS,
) -> dict[str, Any]:
    """Return bounded file count, total bytes, and writability for ``trash_dir`` without blocking."""
    resolved = trash_dir.expanduser().resolve()
    exists = resolved.is_dir()
    writable, write_error = probe_trash_writable(resolved, create=False)
    total_bytes = 0
    file_count = 0
    truncated = False

    if exists:
        deadline = time.monotonic() + max(0.1, float(max_secs))
        cap = max(1, int(max_files))
        stack = [resolved]
        while stack and not truncated:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for entry in it:
                        if time.monotonic() > deadline:
                            truncated = True
                            break
                        if entry.name.startswith(_TEMP_PREFIXES):
                            continue
                        try:
                            if entry.is_symlink():
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                stack.append(Path(entry.path))
                            elif entry.is_file(follow_symlinks=False):
                                file_count += 1
                                total_bytes += entry.stat(follow_symlinks=False).st_size
                                if file_count >= cap:
                                    truncated = True
                                    break
                        except OSError:
                            continue
            except OSError:
                continue

    return {
        "path": str(resolved),
        "exists": exists,
        "writable": writable,
        "write_error": write_error,
        "file_count": file_count,
        "total_bytes": total_bytes,
        "truncated": truncated,
    }
