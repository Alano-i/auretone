"""共享曲库跨端可逆删除墓碑与 Syncthing 冲突文件名解析工具。

当多个 Auretone 实例通过 Syncthing 等工具双向同步 ``/music`` 目录、同时各自维护独立的
``/data/auretone.db`` 数据库时，单曲删除记录以每首歌一个独立小 JSON 文件的形式存放在
``/music/.auretone/tombstones/<id>.json``：
- 单曲单文件设计避免多端同时写同一个共享文件导致合并冲突。
- 任意一端删除歌曲时写入墓碑文件，对端增量扫盘后自动将该曲标记为已删除并跳过订阅自动重下。
- 任意一端主动重新下载或在歌手订阅页取消跳过时，立即删除对应墓碑文件，对端下次增量扫盘自动解除抑制。
- 若用户直接向 ``/music`` 拷入更新的音频文件（``mtime >= deleted_at + 2``），自动自愈清理过期墓碑。
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

from backend.pipeline.filters import (
    clean_one_line,
    is_various_artists,
    normalize_artist_token,
    normalize_title,
    track_version_flags,
)
from backend.pipeline.matcher import _coerce_duration_ms, duration_matches

logger = logging.getLogger(__name__)

TOMBSTONES_SUBDIR = Path(".auretone") / "tombstones"
SYNCED_TOMBSTONES_SETTING_KEY = "_synced_tombstones"
_AUTO_JOB_SOURCES = frozenset(("prefetch", "album_open", "album_autocomplete", "auto_region_upgrade"))

# 匹配 Syncthing 冲突副本文件名，例如：
#   `01 - 青花瓷.sync-conflict-20261230-140211-ABCDEFG.flac`
#   `01 - 青花瓷.sync-conflict-20261230-140211-ABCDEFG.sync-conflict-20261230-140215-HIJKLMN.flac`
SYNC_CONFLICT_RE = re.compile(
    r"^(?P<stem>.+?)\.sync-conflict-\d{8}-\d{6}-[A-Za-z0-9_-]+"
    r"(?:\.sync-conflict-\d{8}-\d{6}-[A-Za-z0-9_-]+)*(?P<ext>\.[^.]+)$",
    re.IGNORECASE,
)


def parse_sync_conflict_filename(filename: str) -> tuple[str, str] | None:
    """若 ``filename`` 是 Syncthing 冲突副本文件名，返回 ``(原主文件名, 小写扩展名)``，否则返回 ``None``。"""
    if ".sync-conflict-" not in filename.lower():
        return None
    m = SYNC_CONFLICT_RE.match(filename)
    if not m:
        return None
    stem = m.group("stem")
    ext = m.group("ext")
    if not stem or not ext:
        return None
    return f"{stem}{ext}", ext.lower()


def extract_recording_identity(item: dict[str, Any]) -> tuple[str, str, str, tuple[str, ...], str]:
    """提取统一的曲目录音身份元组 ``(isrc, apple_song_id, title_norm, artist_norms, version_flags_csv)``。"""
    isrc = clean_one_line(item.get("isrc"), 32).upper()
    apple_id = clean_one_line(item.get("apple_song_id") or item.get("track_id"), 32)
    title_raw = str(item.get("title") or "")
    album_raw = clean_one_line(item.get("album"), 300)
    title_norm = normalize_title(title_raw)
    if not title_norm and item.get("title_norm"):
        title_norm = clean_one_line(item.get("title_norm"), 300)

    artist_norms: list[str] = []
    for raw_art in (item.get("album_artist"), item.get("artist"), item.get("artist_norm")):
        tok = normalize_artist_token(raw_art)
        if tok and tok not in artist_norms:
            artist_norms.append(tok)
    artist_norms = [tok for tok in artist_norms if not is_various_artists(tok)] or artist_norms

    raw_vflags = str(item.get("version_flags") or "").strip()
    if raw_vflags and re.fullmatch(r"[01](?:,[01]){3}", raw_vflags):
        vflags = raw_vflags
    else:
        vflags = ",".join("1" if b else "0" for b in track_version_flags(title_raw, album_raw))
    return isrc, apple_id, title_norm, tuple(artist_norms), vflags


def compute_tombstone_id(item: dict[str, Any]) -> str:
    """根据曲目最强唯一标识计算确定性的 24 位十六进制墓碑 ID。"""
    isrc, apple_id, title_norm, artist_norms, vflags = extract_recording_identity(item)
    primary_artist = artist_norms[0] if artist_norms else ""
    if isrc:
        seed = f"isrc:{isrc}"
    elif apple_id:
        seed = f"apple:{apple_id}"
    elif title_norm and primary_artist:
        seed = f"title:{title_norm}|{primary_artist}|{vflags}"
    else:
        return ""
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:24]


def _parse_positive_ts(raw: Any) -> int | None:
    """安全解析正整数 Unix 秒级时间戳；遇到损坏格式（如日期字符串、NaN、非正数）返回 None。"""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        if isinstance(raw, int):
            val = raw
        elif isinstance(raw, float):
            if not math.isfinite(raw):
                return None
            val = int(raw)
        elif isinstance(raw, str):
            s = raw.strip()
            if not s:
                return None
            fval = float(s)
            if not math.isfinite(fval):
                return None
            val = int(fval)
        else:
            return None
    except (TypeError, ValueError, OverflowError):
        return None
    return val if val > 0 else None


def tombstone_matches_item(tombstone: dict[str, Any], item: dict[str, Any]) -> bool:
    """判断磁盘墓碑记录 ``tombstone`` 与曲目 ``item`` 是否指向同一录音版本。

    - 若两边都有 ISRC 或都有 Apple ID，必须严格相等，不同时绝不退回按歌名匹配（避免同名长短版误判）。
    - 仅靠歌名+歌手+版本标记判断时，额外使用 ``duration_matches`` 核对时长。
    """
    t_isrc = clean_one_line(tombstone.get("isrc"), 32).upper()
    t_apple = clean_one_line(tombstone.get("apple_song_id"), 32)
    i_isrc, i_apple, i_title, i_artists, i_vflags = extract_recording_identity(item)

    if t_isrc and i_isrc:
        return t_isrc == i_isrc
    if t_apple and i_apple:
        return t_apple == i_apple

    t_title = clean_one_line(tombstone.get("title_norm"), 300) or normalize_title(str(tombstone.get("title") or ""))
    t_artist = clean_one_line(tombstone.get("artist_norm"), 200) or normalize_artist_token(tombstone.get("artist"))
    t_vflags = str(tombstone.get("version_flags") or "").strip()

    if t_title and t_artist and i_title and t_title == i_title and t_artist in i_artists:
        if t_vflags and i_vflags and t_vflags != i_vflags:
            return False
        return duration_matches(tombstone.get("duration_ms"), item.get("duration_ms"))
    return False


def build_tombstone_payload(item: dict[str, Any], *, deleted_at: int | None = None) -> tuple[str, dict[str, Any]] | None:
    tid = compute_tombstone_id(item)
    if not tid:
        return None
    isrc, apple_id, title_norm, artist_norms, vflags = extract_recording_identity(item)
    primary_artist = artist_norms[0] if artist_norms else ""
    parsed_ts = _parse_positive_ts(deleted_at) if deleted_at is not None else None
    ts = parsed_ts if parsed_ts is not None else int(time.time())
    payload = {
        "v": 1,
        "id": tid,
        "isrc": isrc,
        "apple_song_id": apple_id,
        "title": clean_one_line(item.get("title"), 300),
        "artist": clean_one_line(item.get("artist") or item.get("album_artist"), 200),
        "album": clean_one_line(item.get("album"), 300),
        "title_norm": title_norm,
        "artist_norm": primary_artist,
        "version_flags": vflags,
        "duration_ms": _coerce_duration_ms(item.get("duration_ms")),
        "deleted_at": ts,
    }
    return tid, payload


def tombstones_dir_for(music_dir: Path) -> Path:
    return music_dir / TOMBSTONES_SUBDIR


def write_deletion_tombstone(
    music_dir: Path,
    item: dict[str, Any],
    *,
    deleted_at: int | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """在 ``/music/.auretone/tombstones/`` 下原子写入单曲删除墓碑 JSON。

    若 ``music_dir`` 不存在或以只读方式挂载，安全降级返回 ``None``。
    """
    built = build_tombstone_payload(item, deleted_at=deleted_at)
    if not built:
        return None
    tid, payload = built
    tdir = tombstones_dir_for(music_dir)
    target = tdir / f"{tid}.json"
    tmp = tdir / f".tmp-{uuid.uuid4().hex}.part"
    try:
        tdir.mkdir(parents=True, exist_ok=True)
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(str(tmp), str(target))
        return tid, payload
    except OSError as exc:
        logger.debug("Skipping shared deletion tombstone write in %s: %s", tdir, exc)
        return None
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def remove_matching_tombstones_batch(music_dir: Path, items: list[dict[str, Any]]) -> list[str]:
    """批量删除 ``/music/.auretone/tombstones/`` 中匹配 ``items`` 任意一首的墓碑文件（每个墓碑文件最多读取一次）。"""
    if not items:
        return []
    tdir = tombstones_dir_for(music_dir)
    if not tdir.is_dir():
        return []

    try:
        entries = list(tdir.iterdir())
    except OSError:
        return []
    if not entries:
        return []

    direct_ids = {cid for it in items if (cid := compute_tombstone_id(it))}
    removed_ids: list[str] = []

    for fp in entries:
        name = fp.name
        if name.startswith(".") or not name.lower().endswith(".json"):
            continue
        matched = False
        stem_id = fp.stem.split(".sync-conflict-", 1)[0]
        if stem_id and stem_id in direct_ids:
            matched = True
        else:
            try:
                data = json.loads(fp.read_text(encoding="utf-8"))
                if isinstance(data, dict) and any(tombstone_matches_item(data, it) for it in items):
                    matched = True
            except (OSError, ValueError):  # ValueError 含 JSON 格式错误和非 UTF-8 内容
                continue
        if matched:
            try:
                fp.unlink()
                if stem_id and stem_id not in removed_ids:
                    removed_ids.append(stem_id)
            except OSError:
                pass
    return removed_ids


def remove_matching_tombstones(music_dir: Path, item: dict[str, Any]) -> list[str]:
    """删除 ``/music/.auretone/tombstones/`` 中所有与 ``item`` 匹配的墓碑 JSON 文件。"""
    return remove_matching_tombstones_batch(music_dir, [item])


def load_disk_tombstones(music_dir: Path) -> dict[str, dict[str, Any]]:
    """读取磁盘上所有有效墓碑，跳过损坏记录并自动合并可能出现的 Syncthing 冲突 JSON 副本。"""
    tdir = tombstones_dir_for(music_dir)
    if not tdir.is_dir():
        return {}
    by_id: dict[str, dict[str, Any]] = {}
    conflict_files: list[Path] = []
    try:
        entries = sorted(tdir.iterdir(), key=lambda p: p.name)
    except OSError:
        return {}

    for fp in entries:
        name = fp.name
        if name.startswith(".") or not name.lower().endswith(".json") or not fp.is_file():
            continue
        is_conflict = parse_sync_conflict_filename(name) is not None
        if is_conflict:
            conflict_files.append(fp)
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
        except (OSError, ValueError):  # ValueError 含 JSON 格式错误和非 UTF-8 内容
            continue
        if not isinstance(data, dict):
            continue
        tid = clean_one_line(data.get("id"), 64) or fp.stem.split(".sync-conflict-", 1)[0]
        if not tid:
            continue
        ts = _parse_positive_ts(data.get("deleted_at"))
        if ts is None:
            logger.warning("跳过 deleted_at 无效的删除墓碑文件 %s: %r", fp, data.get("deleted_at"))
            continue
        data["id"] = tid
        data["deleted_at"] = ts
        prev = by_id.get(tid)
        if prev is None or ts > int(prev["deleted_at"]):
            by_id[tid] = data

    # 合并保留最新 deleted_at 后，清理多余的 `.sync-conflict-*.json` 墓碑冲突文件
    for cfp in conflict_files:
        stem_id = cfp.stem.split(".sync-conflict-", 1)[0]
        merged = by_id.get(stem_id)
        if merged is not None:
            canon = tdir / f"{stem_id}.json"
            if not canon.is_file():
                try:
                    canon.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                except OSError:
                    continue
            try:
                cfp.unlink()
            except OSError:
                pass
    return by_id


def reconcile_disk_tombstones(
    db: Any,
    music_dir: Path,
    live_tracks: list[dict[str, Any]],
    *,
    allow_clear_missing: bool = True,
    preloaded_disk_map: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """将 ``/music/.auretone/tombstones/`` 与本端 ``deleted_recordings`` 及歌手订阅状态双向对齐。

    1. 时间戳自愈：若磁盘存活音频文件匹配某条墓碑且 ``mtime >= deleted_at + 2``，视为用户拷入新文件恢复，
       自动清理过期墓碑并解除本地删除抑制。
    2. 应用新增墓碑：将对端新增的删除墓碑写入本端 ``deleted_recordings``，并将对应订阅曲目标记为跳过。
    3. 解除已撤销墓碑：当 ``allow_clear_missing=True`` 且此前已同步的墓碑文件从磁盘消失时，同步解除本端抑制。
    """
    if not hasattr(db, "get_setting") or not hasattr(db, "record_deleted_recording"):
        return {"applied": 0, "cleared": 0, "healed": 0, "affected_artists": set()}

    from backend.apple.subscriptions import (
        clear_subscription_recording_skips,
        mark_subscription_recording_skipped,
    )

    disk_map = dict(preloaded_disk_map) if preloaded_disk_map is not None else load_disk_tombstones(music_dir)
    raw_known = db.get_setting(SYNCED_TOMBSTONES_SETTING_KEY, {})
    known_map: dict[str, dict[str, Any]] = (
        {str(k): dict(v) for k, v in raw_known.items() if isinstance(v, dict)}
        if isinstance(raw_known, dict)
        else {}
    )

    if not disk_map and not known_map:
        return {"applied": 0, "cleared": 0, "healed": 0, "affected_artists": set()}

    # 若当前有活跃的手动重下任务（created_at >= deleted_at + 2），保护该任务不被延迟同步到达的旧墓碑反向抑制
    active_manual_jobs: list[tuple[int, dict[str, Any]]] = []
    if disk_map and hasattr(db, "read"):
        try:
            with db.read() as conn:
                for jr in conn.execute(
                    "SELECT created_at, payload_json FROM jobs WHERE status IN ('queued', 'running')"
                ).fetchall():
                    try:
                        jpayload = json.loads(jr["payload_json"] or "{}")
                    except Exception:
                        continue
                    if isinstance(jpayload, dict) and jpayload.get("source") not in _AUTO_JOB_SOURCES and not jpayload.get("replace_track_id"):
                        active_manual_jobs.append((int(jr["created_at"] or 0), jpayload))
        except Exception:
            active_manual_jobs = []

    applied = 0
    cleared = 0
    healed = 0
    affected_artists: set[str] = set()
    to_unskip: list[dict[str, Any]] = []
    healed_or_cleared_ids: set[str] = set()
    upserted_known: dict[str, dict[str, Any]] = {}

    for tid, tdata in list(disk_map.items()):
        deleted_at = _parse_positive_ts(tdata.get("deleted_at"))
        if deleted_at is None:
            continue
        # 检查磁盘上是否有时间戳更新的同曲存活音频文件（手动拷回恢复自愈），或正在排队的显式手动重下任务
        newer_live = any(
            (int(tr.get("mtime_ns") or 0) // 1_000_000_000) >= (deleted_at + 2)
            and tombstone_matches_item(tdata, tr)
            for tr in live_tracks
        )
        newer_manual_job = any(
            j_created >= (deleted_at + 2) and tombstone_matches_item(tdata, j_payload)
            for j_created, j_payload in active_manual_jobs
        )
        if newer_live or newer_manual_job:
            remove_matching_tombstones(music_dir, tdata)
            db.clear_deleted_recording(tdata, sync_tombstone=False)
            healed_or_cleared_ids.add(tid)
            to_unskip.append(tdata)
            healed += 1
            continue

        upserted_known[tid] = tdata
        prev_known = known_map.get(tid)
        prev_ts = (_parse_positive_ts(prev_known.get("deleted_at")) or 0) if isinstance(prev_known, dict) else 0
        if prev_known is None or prev_ts < deleted_at or not db.is_recording_deleted(tdata):
            db.record_deleted_recording(tdata, sync_tombstone=False)
            for aid in mark_subscription_recording_skipped(db, tdata):
                affected_artists.add(aid)
            applied += 1

    # 此前已在磁盘同步过（记录在 known_map）、如今已从磁盘移除的墓碑，说明已被某端显式重下或恢复
    if allow_clear_missing:
        for old_tid, old_data in known_map.items():
            if old_tid not in disk_map and old_tid not in upserted_known:
                removed_rows = db.clear_deleted_recording(old_data, sync_tombstone=False)
                healed_or_cleared_ids.add(old_tid)
                to_unskip.append(old_data)
                if removed_rows > 0:
                    cleared += 1
    else:
        for old_tid, old_data in known_map.items():
            if old_tid not in upserted_known:
                upserted_known[old_tid] = old_data

    if to_unskip:
        for aid in clear_subscription_recording_skips(db, to_unskip):
            affected_artists.add(aid)

    def _merge_known(cur: Any) -> dict[str, dict[str, Any]]:
        base = {str(k): dict(v) for k, v in cur.items() if isinstance(v, dict)} if isinstance(cur, dict) else {}
        for drop_id in healed_or_cleared_ids:
            base.pop(drop_id, None)
        if allow_clear_missing:
            for old_tid in known_map:
                if old_tid not in upserted_known:
                    base.pop(old_tid, None)
        base.update(upserted_known)
        return base

    if hasattr(db, "update_setting"):
        db.update_setting(SYNCED_TOMBSTONES_SETTING_KEY, {}, _merge_known)
    elif upserted_known != known_map:
        db.set_setting(SYNCED_TOMBSTONES_SETTING_KEY, upserted_known)

    return {
        "applied": applied,
        "cleared": cleared,
        "healed": healed,
        "affected_artists": affected_artists,
    }
