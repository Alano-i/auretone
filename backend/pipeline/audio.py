"""Audio transcode/remux, mutagen tagging, cover compression, TTML->LRC, and probing."""

from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import subprocess
import threading
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from mutagen import File as MutagenFile
from mutagen.flac import FLAC, Picture
from mutagen.mp4 import MP4, MP4Cover
from opencc import OpenCC
from PIL import Image

from backend.pipeline.filters import clean_one_line, compute_initial, normalize_artist_token, normalize_title
from backend.pipeline.matcher import duration_matches
from backend.pipeline.pinyin_search import build_track_search_pinyin

AUDIO_EXTENSIONS = {".flac", ".m4a", ".mp4", ".mp3", ".wav", ".ogg", ".opus", ".aac"}
LOSSLESS_CODECS = {"flac", "alac", "wav", "pcm", "aiff"}
MAX_EMBEDDED_COVER_BYTES = 1_800_000  # Keep safely under FN-02 2 MiB ceiling
_JA_KANA_RE = re.compile(r"[\u3040-\u30ff\u31f0-\u31ff\uff66-\uff9f]")
_KO_HANGUL_RE = re.compile(r"[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]")
_ZH_FUNCTION_CHAR_RE = re.compile(r"[的了在是我你妳他她它不這这那們们着著過过把被讓让給给卻却與与於于嗎吗呢吧啊]")
_LRC_STAMP_STRIP_RE = re.compile(r"\[\d{1,3}:\d{1,2}(?:[.:]\d{1,3})?\]")
_HK_VARIANT_TABLE = str.maketrans({"衞": "卫", "粧": "妆", "邨": "村", "滙": "汇", "峯": "峰", "羣": "群", "裏": "里", "線": "线", "麪": "面"})
# OpenCC tw2s maps these simplified characters to rare variants (么→幺, 抬→擡, 潀→潨), so they are hidden from it. 擡 is what it left behind.
_OPENCC_HIDE_TABLE = str.maketrans({"么": "\ue000", "抬": "\ue001", "擡": "\ue001", "潀": "\ue002"})
_OPENCC_SHOW_TABLE = str.maketrans({"\ue000": "么", "\ue001": "抬", "\ue002": "潀", "\ue003": "著"})
# 著 stays only where it is read zhù (显著, 原著, 著名 ...); everywhere else in lyrics it is the particle 着 (看著, 写著名字, 骑著白马).
_ZHU_WORD_RE = re.compile(
    r"(?<=[显顯土卓昭巨拙遗遺专專编译论])著|(?<=(?<![还還])原)著|(?<=名)著(?![迷急魔火凉涼])"
    r"|著(?=[称稱述录錄者]|[书書]立)|(?<![执執])著(?=作(?![业業]))|著(?=名(?![字为為单單]))"
)
# 什幺 / 怎幺 ... written by earlier versions; 幺妹, 幺儿 etc. are real words.
_WRONG_YAO_RE = re.compile(r"(?<=[什甚怎那这這要多呀意分])幺(?![妹儿兒女爸叔姨娘弟哥姑舅婶嬸蛾])")
_OPENCC_LOCK = threading.Lock()
_OPENCC_TW2S: OpenCC | None = None
_OPENCC_T2S: OpenCC | None = None


# ---------------------------------------------------------------------------
# TTML synced lyrics -> standard LRC
# ---------------------------------------------------------------------------


def _parse_ttml_time(raw: str) -> float | None:
    text = (raw or "").strip().lower()
    if not text:
        return None
    if text.endswith("ms"):
        try:
            return float(text[:-2]) / 1000.0
        except ValueError:
            return None
    if text.endswith("s"):
        try:
            return float(text[:-1])
        except ValueError:
            return None
    parts = text.split(":")
    try:
        if len(parts) == 4:
            return int(parts[0]) * 3600.0 + int(parts[1]) * 60.0 + float(parts[2]) + (float(parts[3]) / 30.0)
        if len(parts) == 3:
            return int(parts[0]) * 3600.0 + int(parts[1]) * 60.0 + float(parts[2])
        if len(parts) == 2:
            return int(parts[0]) * 60.0 + float(parts[1])
        return float(parts[0])
    except ValueError:
        return None


def _fmt_lrc_ts(secs: float) -> str:
    secs = max(0.0, secs)
    mins = int(secs // 60)
    rem = secs - mins * 60
    return f"[{mins:02d}:{rem:05.2f}]"


def ttml_to_lrc(ttml_xml: str) -> str:
    """Convert Apple Music TTML lyrics XML into standard `[mm:ss.xx] line` LRC (or plain lyrics when untimed)."""
    text = (ttml_xml or "").strip()
    if not text:
        return ""
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return ""
    lines: list[tuple[float, str]] = []
    plain_lines: list[str] = []
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1].lower()
        if tag != "p":
            continue
        begin = elem.attrib.get("begin") or ""
        ts = _parse_ttml_time(begin)
        content = "".join(elem.itertext())
        content = re.sub(r"\s+", " ", content).strip()
        if not content:
            continue
        if ts is not None:
            lines.append((ts, content))
        else:
            plain_lines.append(content)
    if lines:
        lines.sort(key=lambda item: item[0])
        return "\n".join(f"{_fmt_lrc_ts(ts)}{line}" for ts, line in lines) + "\n"
    if plain_lines:
        return "\n".join(plain_lines) + "\n"
    return ""


def normalize_lyrics_text(raw: str) -> str:
    """Normalize raw lyrics string (converting embedded TTML XML to LRC/plain text when needed)."""
    text = (raw or "").strip()
    if not text:
        return ""
    if text.startswith("<") and "<tt" in text[:300].lower():
        converted = ttml_to_lrc(text)
        if converted:
            return converted
    cleaned_lines = [line.rstrip() for line in text.splitlines()]
    joined = "\n".join(cleaned_lines).strip()
    return (joined + "\n") if joined else ""


def _get_opencc_tw2s() -> OpenCC:
    global _OPENCC_TW2S
    if _OPENCC_TW2S is None:
        with _OPENCC_LOCK:
            if _OPENCC_TW2S is None:
                converter = OpenCC("tw2s")
                converter.convert("")  # it loads its dictionaries on first use, which is not thread-safe
                _OPENCC_TW2S = converter
    return _OPENCC_TW2S


def _get_opencc_t2s() -> OpenCC:
    global _OPENCC_T2S
    if _OPENCC_T2S is None:
        with _OPENCC_LOCK:
            if _OPENCC_T2S is None:
                converter = OpenCC("t2s")
                converter.convert("")  # it loads its dictionaries on first use, which is not thread-safe
                _OPENCC_T2S = converter
    return _OPENCC_T2S


def simplify_text_t2s(raw: object) -> str:
    """Convert Traditional Chinese text to Simplified Chinese using OpenCC t2s (thread-safe)."""
    text = str(raw or "")
    if not text:
        return ""
    return _get_opencc_t2s().convert(text.translate(_HK_VARIANT_TABLE))


def simplify_chinese_lyrics(raw: str) -> str:
    """Convert Traditional Chinese lyrics to Simplified Chinese line-by-line while preserving LRC timestamps, line endings, and Japanese/Korean lyrics."""
    if not raw or not raw.strip():
        return raw

    parts: list[tuple[str, str]] = []
    content_lines = 0
    kana_lines = 0
    for full_line in raw.splitlines(keepends=True):
        body = full_line.rstrip("\r\n")
        ending = full_line[len(body) :]
        parts.append((body, ending))
        lyric_body = _LRC_STAMP_STRIP_RE.sub("", body).strip()
        if lyric_body and not (lyric_body.startswith("[") and lyric_body.endswith("]")):
            content_lines += 1
            if _JA_KANA_RE.search(lyric_body):
                kana_lines += 1

    mostly_japanese = content_lines >= 3 and (kana_lines / content_lines) >= 0.55
    converter = _get_opencc_tw2s()
    out_chunks: list[str] = []
    any_changed = False

    for body, ending in parts:
        if (
            not body
            or _JA_KANA_RE.search(body)
            or _KO_HANGUL_RE.search(body)
            or (mostly_japanese and not _ZH_FUNCTION_CHAR_RE.search(body))
        ):
            out_chunks.append(body + ending)
            continue
        had_rare_go = "\U00020bb6" in body
        source = _ZHU_WORD_RE.sub("\ue003", _WRONG_YAO_RE.sub("么", body)).replace("著", "着")
        converted = converter.convert(source.translate(_HK_VARIANT_TABLE).translate(_OPENCC_HIDE_TABLE)).translate(_OPENCC_SHOW_TABLE)
        if not had_rare_go and "\U00020bb6" in converted:
            converted = converted.replace("\U00020bb6", "嗰")
        if converted != body:
            any_changed = True
        out_chunks.append(converted + ending)

    return "".join(out_chunks) if any_changed else raw


def maybe_simplify_lyrics(raw: str, *, enabled: bool = False) -> str:
    if not raw or not enabled:
        return raw
    return simplify_chinese_lyrics(raw)


# ---------------------------------------------------------------------------
# Cover compression (<= 1.8 MiB JPEG/PNG)
# ---------------------------------------------------------------------------


def prepare_cover_bytes(raw_bytes: bytes, *, max_bytes: int = MAX_EMBEDDED_COVER_BYTES) -> tuple[bytes, str]:
    """Validate and optionally resize/compress cover art to stay under FN-02 ceiling."""
    if not raw_bytes:
        return b"", ""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        fmt = (img.format or "JPEG").upper()
        if len(raw_bytes) <= max_bytes and fmt in ("JPEG", "PNG") and max(img.size) <= 1600:
            mime = "image/png" if fmt == "PNG" else "image/jpeg"
            return raw_bytes, mime
        rgb = img.convert("RGB")
        if max(rgb.size) > 1200:
            rgb.thumbnail((1200, 1200), Image.Resampling.LANCZOS)
        for quality in (92, 85, 78, 70):
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=quality, optimize=True)
            data = buf.getvalue()
            if len(data) <= max_bytes:
                return data, "image/jpeg"
        rgb.thumbnail((800, 800), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=75, optimize=True)
        return buf.getvalue(), "image/jpeg"


# ---------------------------------------------------------------------------
# ffmpeg transcode / remux
# ---------------------------------------------------------------------------


def transcode_or_remux(
    src: Path,
    work_dir: Path,
    *,
    output_format: str,
    effective_quality: str,
    ffmpeg_bin: str = "ffmpeg",
    timeout_secs: float = 300.0,
) -> Path:
    """Convert lossless ALAC M4A to FLAC when output_format='flac', or stream-copy M4A for 'alac'/AAC."""
    work_dir.mkdir(parents=True, exist_ok=True)
    want_flac = output_format == "flac" and effective_quality in ("hi-res", "alac", "flac", "lossless")
    if want_flac:
        dst = work_dir / "processed.flac"
        cmd = [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(src),
            "-map",
            "0:a:0",
            "-vn",
            "-c:a",
            "flac",
            "-compression_level",
            "0",  # just as lossless; twice as fast on a NAS for about 3% more space
            "-map_metadata",
            "-1",
            str(dst),
        ]
    else:
        ext = src.suffix.lower() if src.suffix.lower() in (".m4a", ".mp4", ".flac") else ".m4a"
        dst = work_dir / f"processed{ext}"
        cmd = [
            ffmpeg_bin,
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(src),
            "-map",
            "0:a:0",
            "-vn",
            "-c:a",
            "copy",
            "-map_metadata",
            "-1",
        ]
        if ext in (".m4a", ".mp4"):
            cmd.extend(["-movflags", "+faststart"])
        cmd.append(str(dst))

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_secs)
    if proc.returncode != 0 or not dst.is_file() or dst.stat().st_size <= 0:
        raise RuntimeError(f"ffmpeg 处理失败：{(proc.stderr or '')[-400:]}")
    return dst


# ---------------------------------------------------------------------------
# mutagen tagging (FLAC + MP4/ALAC)
# ---------------------------------------------------------------------------


def _split_artists(raw_artists: Any, fallback_artist: str) -> list[str]:
    out: list[str] = []
    if isinstance(raw_artists, list):
        for item in raw_artists:
            raw_text = clean_one_line(item.get("name") if isinstance(item, dict) else item, 200)
            for part in re.split(r"\s*[;；]\s*", raw_text):
                name = clean_one_line(part, 200)
                if name and name not in out:
                    out.append(name)
    if not out and fallback_artist:
        for part in re.split(r"\s*[;；]\s*", fallback_artist):
            name = clean_one_line(part, 200)
            if name and name not in out:
                out.append(name)
    return out or ["未知艺人"]


def detect_image_mime(data: bytes | None, fallback: str = "image/jpeg") -> str:
    if data:
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return "image/png"
        if data[:3] == b"\xff\xd8\xff":
            return "image/jpeg"
    return fallback or "image/jpeg"


def _mp4_total(audio: MP4, key: str) -> int:
    """The "of N" part of an M4A track or disc number."""
    pairs = audio.get(key)
    return int(pairs[0][1] or 0) if pairs else 0


def write_tags_and_cover(
    audio_path: Path,
    *,
    meta: dict[str, Any],
    cover_bytes: bytes | None = None,
    cover_mime: str = "image/jpeg",
    lyrics_lrc: str = "",
) -> None:
    """Write FN-03/FN-05 compliant localized metadata, cover art, and synced lyrics into FLAC or M4A.

    Tags that ``meta`` lacks or leaves empty stay as they are in the file, so a partial ``meta`` fills in single tags.
    """
    ext = audio_path.suffix.lower()
    effective_cover_mime = detect_image_mime(cover_bytes, cover_mime)
    title = clean_one_line(meta.get("title"), 300)
    has_artist = "artists" in meta or "artist" in meta
    artists = _split_artists(meta.get("artists"), clean_one_line(meta.get("artist"), 200)) if has_artist else []
    album = clean_one_line(meta.get("album"), 300)
    album_artist = clean_one_line(meta.get("album_artist") or next(iter(artists), ""), 200)
    genre = clean_one_line(meta.get("genre"), 80)
    release_date = clean_one_line(meta.get("release_date"), 20)
    isrc = clean_one_line(meta.get("isrc"), 32)
    apple_song_id = clean_one_line(meta.get("apple_song_id") or meta.get("track_id"), 32)
    source_storefront = clean_one_line(meta.get("source_storefront"), 16).upper()
    track_no = int(meta.get("track_no") or 0)
    disc_no = int(meta.get("disc_no") or 0)

    if ext == ".flac":
        audio = FLAC(str(audio_path))
        if title:
            audio["title"] = [title]
        if artists:
            audio["artist"] = artists  # FN-05: multi-value Vorbis Comment frames
        if album:
            audio["album"] = [album]
        if album_artist:
            audio["albumartist"] = [album_artist]
            if "album_artist" in audio:
                del audio["album_artist"]
        if genre:
            audio["genre"] = [genre]
        if release_date:
            audio["date"] = [release_date]
        if track_no > 0:
            audio["tracknumber"] = [str(track_no)]
        if disc_no > 0:
            audio["discnumber"] = [str(disc_no)]
        if isrc:
            audio["isrc"] = [isrc]
        if apple_song_id:
            audio["apple_song_id"] = [apple_song_id]
        if source_storefront:
            audio["source_storefront"] = [source_storefront]
        if lyrics_lrc:
            audio["lyrics"] = [lyrics_lrc]
        if cover_bytes:
            audio.clear_pictures()
            pic = Picture()
            pic.type = 3  # Front cover
            pic.mime = effective_cover_mime
            pic.desc = "Front Cover"
            pic.data = cover_bytes
            try:
                with Image.open(io.BytesIO(cover_bytes)) as im:
                    pic.width, pic.height = im.size
            except Exception:
                pass
            audio.add_picture(pic)
        audio.save()
        return

    if ext in (".m4a", ".mp4"):
        audio = MP4(str(audio_path))
        if title:
            audio["\xa9nam"] = [title]
        if artists:
            audio["\xa9ART"] = ["; ".join(artists)]  # FN-05: "; " separator for M4A
        if album:
            audio["\xa9alb"] = [album]
        if album_artist:
            audio["aART"] = [album_artist]
        if genre:
            audio["\xa9gen"] = [genre]
        if release_date:
            audio["\xa9day"] = [release_date]
        if track_no > 0:
            audio["trkn"] = [(track_no, _mp4_total(audio, "trkn"))]
        if disc_no > 0:
            audio["disk"] = [(disc_no, _mp4_total(audio, "disk"))]
        if lyrics_lrc:
            audio["\xa9lyr"] = [lyrics_lrc]
        if isrc:
            audio["----:com.apple.iTunes:ISRC"] = [isrc.encode("utf-8")]
        if apple_song_id:
            audio["----:com.auretone:APPLE_SONG_ID"] = [apple_song_id.encode("utf-8")]
        if source_storefront:
            audio["----:com.auretone:SOURCE_STOREFRONT"] = [source_storefront.encode("utf-8")]
        if cover_bytes:
            fmt = MP4Cover.FORMAT_PNG if effective_cover_mime == "image/png" else MP4Cover.FORMAT_JPEG
            audio["covr"] = [MP4Cover(cover_bytes, imageformat=fmt)]
        audio.save()
        return

    raise ValueError(f"暂不支持写入该音频格式标签：{ext}")


def atomic_write_tags_and_cover(
    audio_path: Path,
    *,
    meta: dict[str, Any],
    cover_bytes: bytes | None = None,
    cover_mime: str = "image/jpeg",
    lyrics_lrc: str = "",
) -> None:
    """Atomically rewrite tags/cover/lyrics via a hidden same-directory temp copy so active readers or crashes never corrupt audio.

    If another job (such as a quality upgrade) replaces the file meanwhile, the copy is stale and must not overwrite it.
    """
    ext = audio_path.suffix.lower()
    before = audio_path.stat()
    tmp_audio = audio_path.parent / f".auretone.{uuid.uuid4().hex}{ext}"
    try:
        shutil.copy2(str(audio_path), str(tmp_audio))
        write_tags_and_cover(
            tmp_audio,
            meta=meta,
            cover_bytes=cover_bytes,
            cover_mime=cover_mime,
            lyrics_lrc=lyrics_lrc,
        )
        now = audio_path.stat()
        if (now.st_ino, now.st_mtime_ns, now.st_size) != (before.st_ino, before.st_mtime_ns, before.st_size):
            raise RuntimeError("文件刚被其他任务更新，本次未写入，请稍后重试")
        os.replace(str(tmp_audio), str(audio_path))
    finally:
        if tmp_audio.exists():
            try:
                tmp_audio.unlink()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Atomic FN-01 file installation
# ---------------------------------------------------------------------------


def atomic_install_track(
    staged_audio: Path,
    dest_audio: Path,
    *,
    lyrics_lrc: str = "",
    write_lrc: bool = True,
) -> Path | None:
    """Atomically install audio (and optional sidecar .lrc) via same-directory .part swap."""
    dest_audio.parent.mkdir(parents=True, exist_ok=True)
    tmp_audio = dest_audio.parent / f".auretone.{uuid.uuid4().hex}.part"
    try:
        shutil.copy2(str(staged_audio), str(tmp_audio))
        os.replace(str(tmp_audio), str(dest_audio))
    finally:
        if tmp_audio.exists():
            try:
                tmp_audio.unlink()
            except OSError:
                pass

    if write_lrc and lyrics_lrc.strip():
        dest_lrc = dest_audio.with_suffix(".lrc")
        tmp_lrc = dest_lrc.parent / f".auretone.{uuid.uuid4().hex}.lrc.part"
        try:
            tmp_lrc.write_text(lyrics_lrc, encoding="utf-8")
            os.replace(str(tmp_lrc), str(dest_lrc))
            return dest_lrc
        finally:
            if tmp_lrc.exists():
                try:
                    tmp_lrc.unlink()
                except OSError:
                    pass
    return None


def verify_audio_full_decode(
    audio_path: Path,
    *,
    ffmpeg_bin: str = "ffmpeg",
    timeout_secs: float = 60.0,
) -> tuple[str, str]:
    """Decode ``audio_path`` end-to-end with ``ffmpeg -xerror`` to detect truncated or corrupt frames.

    Returns ``(status, detail)`` where ``status`` is one of:
    - ``"ok"``: full stream decoded cleanly without errors.
    - ``"corrupt"``: ffmpeg exited non-zero (corrupt/truncated/unreadable audio).
    - ``"timeout"``: decode timed out (treated as unverified, not corrupt).
    - ``"unverified"``: ffmpeg could not be executed (treated as unverified).
    """
    # Only the audio stream: an odd embedded cover must not make intact audio look corrupt.
    cmd = [ffmpeg_bin, "-v", "error", "-xerror", "-i", str(audio_path), "-map", "0:a:0", "-f", "null", "-"]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=max(1.0, float(timeout_secs)),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "timeout", "完整解码核对超时"
    except OSError as exc:
        return "unverified", clean_one_line(str(exc), 200)
    if proc.returncode != 0:
        detail = clean_one_line(proc.stderr or proc.stdout or f"ffmpeg exit {proc.returncode}", 200)
        return "corrupt", detail
    return "ok", ""


# ---------------------------------------------------------------------------
# Probing existing or newly-installed audio files
# ---------------------------------------------------------------------------


def _first_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", "replace").strip()
    if isinstance(val, (list, tuple)):
        return _first_str(val[0]) if val else ""
    return str(val).strip()


def _parse_int_prefix(raw: Any) -> int:
    text = _first_str(raw)
    if not text:
        return 0
    m = re.match(r"(\d+)", text)
    return int(m.group(1)) if m else 0


def _is_same_song(path: Path, other: Path) -> bool:
    try:
        one, two = probe_audio_file(path, path.parent), probe_audio_file(other, other.parent)
    except Exception:  # noqa: BLE001 - unreadable, so never assume it may be overwritten
        return False
    isrc = one["isrc"].strip().upper()
    if isrc and isrc == two["isrc"].strip().upper():
        return True
    return bool(
        one["duration_ms"]
        and two["duration_ms"]
        and normalize_title(one["title"]) == normalize_title(two["title"])
        and duration_matches(one["duration_ms"], two["duration_ms"])
    )


def choose_track_path(target: Path, song: Path, *, current: Path | None = None, find_copy: bool = True) -> Path:
    """Where the tagged file ``song`` goes: ``target``, or ``target (2)`` and so on while another song has that name.

    One album can hold two songs with the same title, such as a song and its reprise. A name also counts as taken by a
    file of another audio format, because both would share one ``.lrc``. ``current`` is the file the song already has in
    the library and never stands in its way. With ``find_copy``, another copy of the same song in one of these places is
    returned instead, so the caller must not write to a returned path that exists and is not ``current``.
    """
    path, number = target, 1
    while True:
        others = [
            p
            for p in (path.with_suffix(ext) for ext in sorted(AUDIO_EXTENSIONS))
            if p.exists() and not (current and p.resolve() == current.resolve())
        ]
        if not others:
            return path
        copy = next((p for p in others if _is_same_song(p, song)), None) if find_copy else None
        if copy:
            return copy
        number += 1
        path = target.with_name(f"{target.stem} ({number}){target.suffix}")


def probe_audio_file(path: Path, music_root: Path) -> dict[str, Any]:
    """Extract normalized track metadata, audio specs, cover bytes, and lyrics from disk."""
    st = path.stat()
    rel_path = str(path.resolve().relative_to(music_root.resolve()))
    ext = path.suffix.lower()

    mf = MutagenFile(str(path), easy=False)
    title = ""
    artists: list[str] = []
    album = ""
    album_artist = ""
    genre = ""
    release_date = ""
    track_no = 0
    disc_no = 0
    isrc = ""
    apple_song_id = ""
    source_storefront = ""
    lyrics = ""
    cover_bytes = b""

    codec = ext.lstrip(".")
    bit_depth = 0
    sample_rate = 0
    bitrate_bps = 0
    channels = 2
    duration_ms = 0

    if mf is not None and mf.info is not None:
        info = mf.info
        duration_ms = int(round(float(getattr(info, "length", 0.0) or 0.0) * 1000))
        sample_rate = int(getattr(info, "sample_rate", 0) or 0)
        bit_depth = int(getattr(info, "bits_per_sample", 0) or 0)
        bitrate_bps = int(getattr(info, "bitrate", 0) or 0)
        channels = int(getattr(info, "channels", 2) or 2)
        if isinstance(mf, FLAC):
            codec = "flac"
        elif isinstance(mf, MP4):
            c_raw = str(getattr(info, "codec", "") or "").lower()
            codec = "alac" if "alac" in c_raw else ("aac" if "mp4a" in c_raw else (c_raw or "m4a"))

    if isinstance(mf, FLAC):
        title = _first_str(mf.get("title"))
        raw_arts = mf.get("artist") or []
        for a in raw_arts:
            for part in re.split(r"\s*;\s*", str(a)):
                c = clean_one_line(part, 200)
                if c and c not in artists:
                    artists.append(c)
        album = _first_str(mf.get("album"))
        album_artist = _first_str(mf.get("albumartist") or mf.get("album_artist"))
        genre = _first_str(mf.get("genre"))
        release_date = _first_str(mf.get("date") or mf.get("year"))[:10]
        track_no = _parse_int_prefix(mf.get("tracknumber"))
        disc_no = _parse_int_prefix(mf.get("discnumber"))
        isrc = _first_str(mf.get("isrc"))
        apple_song_id = _first_str(mf.get("apple_song_id"))
        source_storefront = _first_str(mf.get("source_storefront")).upper()
        lyrics = _first_str(mf.get("lyrics") or mf.get("unsyncedlyrics"))
        if mf.pictures:
            cover_bytes = bytes(mf.pictures[0].data)
    elif isinstance(mf, MP4):
        tags = mf.tags or {}
        title = _first_str(tags.get("\xa9nam"))
        raw_art = _first_str(tags.get("\xa9ART"))
        if raw_art:
            artists = [clean_one_line(p, 200) for p in re.split(r"\s*;\s*", raw_art) if clean_one_line(p, 200)]
        album = _first_str(tags.get("\xa9alb"))
        album_artist = _first_str(tags.get("aART"))
        genre = _first_str(tags.get("\xa9gen"))
        release_date = _first_str(tags.get("\xa9day"))[:10]
        trkn = tags.get("trkn")
        if isinstance(trkn, list) and trkn and isinstance(trkn[0], tuple):
            track_no = int(trkn[0][0] or 0)
        disk = tags.get("disk")
        if isinstance(disk, list) and disk and isinstance(disk[0], tuple):
            disc_no = int(disk[0][0] or 0)
        isrc = _first_str(tags.get("----:com.apple.iTunes:ISRC"))
        apple_song_id = _first_str(tags.get("----:com.auretone:APPLE_SONG_ID"))
        source_storefront = _first_str(tags.get("----:com.auretone:SOURCE_STOREFRONT")).upper()
        lyrics = _first_str(tags.get("\xa9lyr"))
        covr = tags.get("covr")
        if isinstance(covr, list) and covr:
            cover_bytes = bytes(covr[0])
    elif mf is not None and mf.tags:
        easy = MutagenFile(str(path), easy=True)
        if easy:
            title = _first_str(easy.get("title"))
            raw_arts = easy.get("artist") or []
            artists = [clean_one_line(a, 200) for a in raw_arts if clean_one_line(a, 200)]
            album = _first_str(easy.get("album"))
            album_artist = _first_str(easy.get("albumartist"))
            genre = _first_str(easy.get("genre"))
            release_date = _first_str(easy.get("date"))[:10]
            track_no = _parse_int_prefix(easy.get("tracknumber"))
            disc_no = _parse_int_prefix(easy.get("discnumber"))

    # Fallbacks from filename when tags are incomplete
    assumed = {name for name, value in (("album", album), ("disc_no", disc_no)) if not value}
    disc_no = disc_no or 1
    if not title:
        stem = path.stem
        if " - " in stem:
            a_part, t_part = stem.split(" - ", 1)
            title = clean_one_line(t_part, 300) or stem
            if not artists:
                artists = [clean_one_line(a_part, 200)]
        else:
            title = clean_one_line(stem, 300)
    if not artists:
        artists = ["未知艺人"]
    if not album_artist:
        album_artist = artists[0]
    if not album:
        album = path.parent.name if path.parent != music_root else "Singles"

    if codec in LOSSLESS_CODECS:
        quality_tier = "HIRES" if (bit_depth >= 24 or sample_rate > 48000) else "LOSSLESS"
    elif codec:
        quality_tier = "LOSSY"
    else:
        quality_tier = "UNKNOWN"

    music_root_resolved = music_root.resolve()
    sidecar_lrc = path.with_suffix(".lrc")
    resolved_lrc = sidecar_lrc.resolve() if sidecar_lrc.is_file() else None
    has_lrc = bool(
        resolved_lrc
        and resolved_lrc.is_relative_to(music_root_resolved)
        and resolved_lrc.stat().st_size > 0
    )
    lrc_rel = str(resolved_lrc.relative_to(music_root_resolved)) if (has_lrc and resolved_lrc) else ""

    norm_lyrics = normalize_lyrics_text(lyrics)
    has_embedded_lyrics = bool(norm_lyrics.strip())

    cover_hash = hashlib.sha256(cover_bytes).hexdigest()[:24] if cover_bytes else ""
    track_id = "trk_" + hashlib.sha256(rel_path.encode("utf-8")).hexdigest()[:20]

    return {
        "id": track_id,
        "title": title,
        "title_norm": normalize_title(title),
        "artist": "; ".join(artists),
        "artists": artists,
        "album": album,
        "album_artist": album_artist,
        "album_artist_norm": normalize_artist_token(album_artist),
        "search_pinyin": build_track_search_pinyin(title, "; ".join(artists), album, album_artist),
        "initial": compute_initial(album_artist),
        "genre": genre,
        "release_date": release_date,
        "track_no": track_no,
        "disc_no": disc_no,
        "duration_ms": duration_ms,
        "isrc": isrc,
        "apple_song_id": apple_song_id,
        "source_storefront": source_storefront,
        "codec": codec,
        "bit_depth": bit_depth,
        "sample_rate": sample_rate,
        "bitrate_bps": bitrate_bps,
        "channels": channels,
        "quality_tier": quality_tier,
        "file_path": rel_path,
        "file_size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "has_cover": bool(cover_bytes),
        "cover_hash": cover_hash,
        "cover_bytes": cover_bytes,
        "has_lyrics": has_embedded_lyrics or has_lrc,
        "has_embedded_lyrics": has_embedded_lyrics,
        "embedded_lyrics": norm_lyrics,
        "has_lrc": has_lrc,
        "lrc_path": lrc_rel,
        "assumed": assumed,  # which of album and disc_no are fallbacks rather than tags of the file
    }
