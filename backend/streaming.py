"""HTTP audio responses: byte ranges of library files, and piped ffmpeg transcodes."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Iterator

from fastapi import Request, Response
from fastapi.responses import StreamingResponse

RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
CHUNK_SIZE = 64 * 1024
AUDIO_MIME_TYPES = {
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".wav": "audio/wav",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".aac": "audio/aac",
}


def audio_mime(name: str) -> str:
    return AUDIO_MIME_TYPES.get(Path(name).suffix.lower(), "application/octet-stream")


def is_continuation(request: Request) -> bool:
    """Whether the request asks for a later part of a file, as when seeking, rather than starting to play it."""
    return not (request.headers.get("range") or "bytes=0-").strip().startswith("bytes=0-")


def file_response(audio_path: Path, request: Request, *, etag: str = "") -> Response:
    """Serve an audio file, honoring a single HTTP byte range.

    ``etag`` marks a temporary file whose URL will lead to another file later, so clients must not cache it.
    """
    size = audio_path.stat().st_size
    range_header = (request.headers.get("range") or "").strip()
    if request.headers.get("if-range") and request.headers["if-range"].strip() != etag:
        range_header = ""  # the client has part of a different file: send all of this one
    start, end = 0, size - 1
    if range_header:
        unsatisfiable = Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        m = RANGE_RE.match(range_header)
        if not m or (not m.group(1) and not m.group(2)):
            return unsatisfiable
        if m.group(1):
            start = int(m.group(1))
            end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
        else:  # suffix range: the last N bytes
            start = max(0, size - int(m.group(2)))
        if start > end:
            return unsatisfiable
    length = end - start + 1

    def _iter_range() -> Iterator[bytes]:
        with audio_path.open("rb") as fh:
            fh.seek(start)
            rem = length
            while rem > 0:
                chunk = fh.read(min(CHUNK_SIZE, rem))
                if not chunk:
                    break
                yield chunk
                rem -= len(chunk)

    headers = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(length),
        "Cache-Control": "private, max-age=3600",
    }
    if etag:
        headers |= {"ETag": etag, "Cache-Control": "no-store"}
    if range_header:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    status, mime = (206 if range_header else 200), audio_mime(audio_path.name)
    if request.method == "HEAD":
        return Response(status_code=status, media_type=mime, headers=headers)
    return StreamingResponse(_iter_range(), status_code=status, media_type=mime, headers=headers)


def transcode_response(audio_path: Path, *, ffmpeg_bin: str, mp3_kbps: int = 0, offset_secs: int = 0) -> Response | None:
    """Pipe the file through ffmpeg: MP3 at ``mp3_kbps``, or FLAC if that is 0. None if ffmpeg cannot do it."""
    codec = ["-c:a", "libmp3lame", "-b:a", f"{mp3_kbps}k", "-f", "mp3"] if mp3_kbps else ["-c:a", "flac", "-f", "flac"]
    cmd = [ffmpeg_bin, "-v", "error", "-nostdin", "-ss", str(offset_secs), "-i", str(audio_path), "-map", "0:a:0", *codec, "-"]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return None
    assert proc.stdout is not None
    first = proc.stdout.read(CHUNK_SIZE)
    if not first:
        proc.stdout.close()
        proc.wait()
        return None

    def _iter_output(head: bytes) -> Iterator[bytes]:
        try:
            chunk = head
            while chunk:
                yield chunk
                chunk = proc.stdout.read(CHUNK_SIZE)
        finally:  # also reached when the client disconnects
            proc.kill()
            proc.stdout.close()
            proc.wait()

    return StreamingResponse(_iter_output(first), media_type="audio/mpeg" if mp3_kbps else "audio/flac")
