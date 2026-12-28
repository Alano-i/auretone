"""Reading and parsing of a track's sidecar .lrc or embedded lyrics."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from backend.pipeline.audio import probe_audio_file

LRC_TIME_RE = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
LRC_META_RE = re.compile(r"^\[([A-Za-z#]+):(.*)\]$")


def resolve_music_file(music_dir: Path, rel_path: str) -> Path | None:
    """Absolute path of a library file, or None if it is missing or escapes the music directory."""
    root = music_dir.resolve()
    path = (root / rel_path).resolve()
    return path if rel_path and path.is_relative_to(root) and path.is_file() else None


def read_track_lyrics(music_dir: Path, row: Any) -> tuple[str, str]:
    """Return (source, text), where source is "sidecar_lrc", "embedded" or "none". A blank sidecar is ignored."""
    lrc_file = resolve_music_file(music_dir, row["lrc_path"])
    if lrc_file:
        text = lrc_file.read_text(encoding="utf-8", errors="replace")
        if text.strip():
            return "sidecar_lrc", text
    audio_file = resolve_music_file(music_dir, row["file_path"])
    if audio_file:
        text = probe_audio_file(audio_file, music_dir)["embedded_lyrics"]
        if text:
            return "embedded", text
    return "none", ""


def parse_lrc(text: str) -> tuple[bool, list[tuple[int, str]]]:
    """Parse LRC into (synced, [(start_ms, line)]); plain text yields synced=False and zero offsets."""
    timed: list[tuple[int, str]] = []
    plain: list[tuple[int, str]] = []
    offset_ms = 0
    for raw in (text or "").splitlines():
        line = raw.strip().lstrip("\ufeff")
        if not line:
            continue
        stamps = list(LRC_TIME_RE.finditer(line))
        if stamps:
            content = LRC_TIME_RE.sub("", line).strip()
            for m in stamps:
                millis = int((m.group(3) or "0").ljust(3, "0"))
                timed.append((int(m.group(1)) * 60_000 + int(m.group(2)) * 1000 + millis, content))
            continue
        meta = LRC_META_RE.match(line)
        if meta is None:
            plain.append((0, line))
        elif meta.group(1).lower() == "offset":
            try:
                offset_ms = int(meta.group(2).strip())
            except ValueError:
                pass
    if timed:
        # LRC defines a positive offset as "show the lyrics earlier".
        return True, sorted((max(0, start - offset_ms), content) for start, content in timed)
    return False, plain
