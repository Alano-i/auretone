"""增量文件系统扫描器：无损索引现有 /music 曲库，并支持多实例共享目录（如 Syncthing 双向同步）。

核心多端协同能力：
- 自动跳过隐藏目录（``.stversions``、``.stfolder``、``.auretone``、``.trash``）与同步临时文件。
- 自动裁决 ``*.sync-conflict-*`` 冲突音频副本：按完整解码完好性、无损规格、内嵌元数据完整度择优保留，
  次优或损坏副本安全移入本端 ``trash_dir`` 回收站。
- 双向对齐 ``/music/.auretone/tombstones/`` 下的跨端可逆删除墓碑。
- 提供 ~1 ms 级目录树结构指纹检测，使后台周期性自动扫盘在无外部变动时几乎零开销。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from backend.config import AuretoneConfig
from backend.db import EMBEDDED_LYRICS_UNKNOWN, Database
from backend.pipeline.audio import (
    AUDIO_EXTENSIONS,
    prepare_cover_bytes,
    probe_audio_file,
    verify_audio_full_decode,
)
from backend.pipeline.filters import artist_matches, is_various_artists, normalize_title, track_version_flags
from backend.pipeline.matcher import duration_matches
from backend.pipeline.tombstones import (
    load_disk_tombstones,
    parse_sync_conflict_filename,
    reconcile_disk_tombstones,
    tombstone_matches_item,
    tombstones_dir_for,
)
from backend.pipeline.trash import backup_file_to_trash, move_file_to_trash

logger = logging.getLogger(__name__)

_TIER_SCORES = {"HIRES": 3, "LOSSLESS": 2, "LOSSY": 1}

# 自动扫描发现文件消失后，先保留索引这么久再删除，等改名或转格式后的新文件到达（须小于 10 分钟的兜底复检间隔）
MISSING_GRACE_SECS = 300.0


def _is_temp_or_hidden_filename(name: str) -> bool:
    lower = name.lower()
    return (
        name.startswith(".")
        or lower.startswith("~syncthing~")
        or lower.endswith(".part")
        or lower.endswith(".tmp")
    )


def _is_ignored_dirname(name: str) -> bool:
    return name.startswith(".") or name.lower().startswith("~syncthing~")


def _are_same_recording(info_a: dict[str, Any], info_b: dict[str, Any]) -> bool:
    """判断两份探测出的曲目信息是否属于同一个录音版本。"""
    isrc_a = str(info_a.get("isrc") or "").strip().upper()
    isrc_b = str(info_b.get("isrc") or "").strip().upper()
    if isrc_a and isrc_b:
        return isrc_a == isrc_b

    aid_a = str(info_a.get("apple_song_id") or "").strip()
    aid_b = str(info_b.get("apple_song_id") or "").strip()
    if aid_a and aid_b:
        return aid_a == aid_b

    title_a = str(info_a.get("title_norm") or "") or normalize_title(info_a.get("title"))
    title_b = str(info_b.get("title_norm") or "") or normalize_title(info_b.get("title"))
    if not title_a or title_a != title_b:
        return False

    aa_a = str(info_a.get("album_artist_norm") or "").strip()
    aa_b = str(info_b.get("album_artist_norm") or "").strip()
    if aa_a and aa_b and aa_a != aa_b:
        return False
    # 合辑的专辑艺人都是「群星」，同名歌还要看演唱者
    art_a, art_b = str(info_a.get("artist") or ""), str(info_b.get("artist") or "")
    if is_various_artists(aa_a or aa_b) and art_a and art_b and not artist_matches(art_a, art_b):
        return False

    flags_a = track_version_flags(str(info_a.get("title") or ""), str(info_a.get("album") or ""))
    flags_b = track_version_flags(str(info_b.get("title") or ""), str(info_b.get("album") or ""))
    if flags_a != flags_b:
        return False

    dur_a = int(info_a.get("duration_ms") or 0)
    dur_b = int(info_b.get("duration_ms") or 0)
    return bool(dur_a > 0 and dur_b > 0 and duration_matches(dur_a, dur_b))


class _RecordingIndex:
    """按 ISRC、Apple ID、歌名分桶，快速查找与某行同一录音的曲目，避免整库改名时两两比较。"""

    def __init__(self, tracks: list[dict[str, Any]]) -> None:
        self._buckets: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for track in tracks:
            for key in self._keys(track):
                self._buckets.setdefault(key, []).append(track)

    @staticmethod
    def _keys(track: dict[str, Any]) -> list[tuple[str, str]]:
        keys = (
            ("isrc", str(track.get("isrc") or "").strip().upper()),
            ("apple", str(track.get("apple_song_id") or "").strip()),
            ("title", str(track.get("title_norm") or "") or normalize_title(track.get("title"))),
        )
        return [key for key in keys if key[1]]

    def find(self, old_row: dict[str, Any], *, same_album: bool, exclude: set[str] | None = None) -> dict[str, Any] | None:
        """返回与 ``old_row`` 同一录音的曲目；``same_album`` 表示只在同一张专辑里找。"""
        for key in self._keys(old_row):
            for track in self._buckets.get(key, ()):
                if exclude and track["file_path"] in exclude:
                    continue
                if same_album and str(track.get("album") or "") != str(old_row.get("album") or ""):
                    continue
                if _are_same_recording(old_row, track):
                    return track
        return None


def _recording_order_key(info: dict[str, Any], path: Path) -> tuple[Any, ...]:
    """为同名不同录音生成与当前文件名无关的双端确定性排序键，确保多端独立重命名结果一致。"""
    disc = int(info.get("disc_no") or 0)
    disc_k = disc if disc > 0 else 999999
    trk = int(info.get("track_no") or 0)
    trk_k = trk if trk > 0 else 999999
    isrc = str(info.get("isrc") or "").strip().upper()
    aid = str(info.get("apple_song_id") or "").strip()
    dur = int(info.get("duration_ms") or 0)
    content_hash = ""
    if not isrc and not aid:
        try:
            content_hash = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            content_hash = ""
    return (disc_k, trk_k, 0 if isrc else 1, isrc, 0 if aid else 1, aid, dur, content_hash)


class LibraryScanner:
    def __init__(self, db: Database, cfg: AuretoneConfig) -> None:
        self.db = db
        self.cfg = cfg
        self._has_pinyin_col = False
        self._scan_lock = threading.RLock()
        self._last_fingerprint: tuple[Any, ...] | None = None
        self._last_scan_monotonic: float = 0.0
        self._missing_since: dict[str, float] = {}  # 自动扫描发现文件消失、仍在等待期内的曲目路径
        # 可选回调 `(changed_summary_dict) -> None`，当 scan() 发现曲库或墓碑发生实际变更时触发。
        self.on_library_changed: Callable[[dict[str, Any]], None] | None = None

    def _supports_search_pinyin(self, conn: Any) -> bool:
        if not self._has_pinyin_col:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(tracks)").fetchall()}
            self._has_pinyin_col = "search_pinyin" in cols
        return self._has_pinyin_col

    def _cache_cover(self, cover_hash: str, cover_bytes: bytes) -> None:
        if not cover_hash or not cover_bytes:
            return
        target = self.cfg.covers_dir / f"{cover_hash}.jpg"
        if target.is_file() and target.stat().st_size > 0:
            return
        try:
            data, _mime = prepare_cover_bytes(cover_bytes, max_bytes=600_000)
            if data:
                target.write_bytes(data)
        except Exception:
            pass

    def _upsert_track_row(self, conn: Any, info: dict[str, Any], now: int) -> None:
        with_pinyin = self._supports_search_pinyin(conn)
        extra_col = "search_pinyin, " if with_pinyin else ""
        extra_ph = "?, " if with_pinyin else ""
        extra_upd = "search_pinyin = excluded.search_pinyin," if with_pinyin else ""
        extra_val = (info.get("search_pinyin") or "",) if with_pinyin else ()
        conn.execute(
            f"""
            INSERT INTO tracks (
                id, title, title_norm, artist, artists_json, album, album_artist, album_artist_norm,
                {extra_col}initial, genre, release_date, track_no, disc_no, duration_ms,
                isrc, apple_song_id, source_storefront,
                codec, bit_depth, sample_rate, bitrate_bps, channels, quality_tier,
                file_path, file_size, mtime_ns,
                has_cover, cover_hash, has_lyrics, has_embedded_lyrics, has_lrc, lrc_path,
                created_at, updated_at
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?,
                {extra_ph}?, ?, ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?, ?, ?,
                ?, ?, ?,
                ?, ?, ?, ?, ?, ?,
                ?, ?
            )
            ON CONFLICT(file_path) DO UPDATE SET
                title = excluded.title,
                title_norm = excluded.title_norm,
                artist = excluded.artist,
                artists_json = excluded.artists_json,
                album = excluded.album,
                album_artist = excluded.album_artist,
                album_artist_norm = excluded.album_artist_norm,
                {extra_upd}
                initial = excluded.initial,
                genre = excluded.genre,
                release_date = excluded.release_date,
                track_no = excluded.track_no,
                disc_no = excluded.disc_no,
                duration_ms = excluded.duration_ms,
                isrc = excluded.isrc,
                apple_song_id = excluded.apple_song_id,
                source_storefront = excluded.source_storefront,
                codec = excluded.codec,
                bit_depth = excluded.bit_depth,
                sample_rate = excluded.sample_rate,
                bitrate_bps = excluded.bitrate_bps,
                channels = excluded.channels,
                quality_tier = excluded.quality_tier,
                file_size = excluded.file_size,
                mtime_ns = excluded.mtime_ns,
                has_cover = excluded.has_cover,
                cover_hash = excluded.cover_hash,
                has_lyrics = excluded.has_lyrics,
                has_embedded_lyrics = excluded.has_embedded_lyrics,
                has_lrc = excluded.has_lrc,
                lrc_path = excluded.lrc_path,
                updated_at = excluded.updated_at
            """,
            (
                info["id"],
                info["title"],
                info["title_norm"],
                info["artist"],
                json.dumps(info["artists"], ensure_ascii=False),
                info["album"],
                info["album_artist"],
                info["album_artist_norm"],
                *extra_val,
                info["initial"],
                info["genre"],
                info["release_date"],
                info["track_no"],
                info["disc_no"],
                info["duration_ms"],
                info["isrc"],
                info["apple_song_id"],
                info["source_storefront"],
                info["codec"],
                info["bit_depth"],
                info["sample_rate"],
                info["bitrate_bps"],
                info["channels"],
                info["quality_tier"],
                info["file_path"],
                info["file_size"],
                info["mtime_ns"],
                1 if info["has_cover"] else 0,
                info["cover_hash"],
                1 if info["has_lyrics"] else 0,
                1 if info["has_embedded_lyrics"] else 0,
                1 if info["has_lrc"] else 0,
                info["lrc_path"],
                now,
                now,
            ),
        )

    def index_single_file(self, path: Path) -> dict[str, Any]:
        info = probe_audio_file(path, self.cfg.music_dir)
        self._cache_cover(info["cover_hash"], info["cover_bytes"])
        now = int(time.time())
        with self.db.write() as conn:
            self._upsert_track_row(conn, info, now)
        info.pop("cover_bytes", None)
        info.pop("embedded_lyrics", None)
        info.pop("assumed", None)
        return info

    def compute_tree_fingerprint(self) -> tuple[Any, ...]:
        """计算可见曲库目录树与共享墓碑目录的轻量级结构指纹（空闲曲库耗时约 1 ms）。"""
        music_root = self.cfg.music_dir.resolve()
        if not music_root.is_dir():
            return ()
        assert self.cfg.trash_dir is not None
        trash_root = self.cfg.trash_dir.resolve()
        trash_in_music = trash_root != music_root and trash_root.is_relative_to(music_root)

        entries: list[tuple[str, int, int]] = []
        for dirpath, dirnames, filenames in os.walk(music_root):
            cur_dir = Path(dirpath)
            dirnames[:] = sorted(
                d
                for d in dirnames
                if not _is_ignored_dirname(d)
                and not (trash_in_music and (cur_dir / d).resolve().is_relative_to(trash_root))
            )
            visible_files = sum(1 for f in filenames if not _is_temp_or_hidden_filename(f))
            try:
                mtime_ns = cur_dir.stat().st_mtime_ns
            except OSError:
                mtime_ns = 0
            rel_dir = "." if cur_dir == music_root else str(cur_dir.relative_to(music_root))
            entries.append((rel_dir, mtime_ns, visible_files))

        tdir = tombstones_dir_for(music_root)
        if tdir.is_dir():
            try:
                t_stat = tdir.stat()
                t_files = tuple(sorted(p.name for p in tdir.iterdir() if not p.name.startswith(".") and p.name.endswith(".json")))
                entries.append((".auretone/tombstones", t_stat.st_mtime_ns, hash(t_files)))
            except OSError:
                pass
        return tuple(entries)

    def has_external_changes(self, *, full_recheck_secs: float = 600.0) -> bool:
        """若从未扫盘、目录树指纹发生变化，或已到达周期性兜底复检间隔，则返回 True。"""
        if self._last_fingerprint is None:
            return True
        if full_recheck_secs > 0 and (time.monotonic() - self._last_scan_monotonic) >= full_recheck_secs:
            return True
        return self.compute_tree_fingerprint() != self._last_fingerprint

    def _probe_and_score_candidate(
        self,
        path: Path,
        music_root: Path,
        *,
        is_canonical: bool,
    ) -> tuple[tuple[Any, ...], dict[str, Any] | None]:
        """探测并为冲突候选文件打分：完整解码完好性 > 音频规格 > 元数据完整度 > 原主文件平局优先。"""
        zero = (0, 0, 0, 0, 0, 0, 0, 0, 1 if is_canonical else 0, 0)
        try:
            st = path.stat()
            if st.st_size <= 0:
                return zero, None
            info = probe_audio_file(path, music_root)
        except Exception:
            return zero, None

        decode_status, _ = verify_audio_full_decode(path, ffmpeg_bin=self.cfg.ffmpeg_bin, timeout_secs=30.0)
        is_intact = decode_status != "corrupt" and int(info.get("duration_ms") or 0) > 0
        if not is_intact:
            return zero, None

        tier = _TIER_SCORES.get(str(info.get("quality_tier") or "").upper(), 0)
        score = (
            1,
            tier,
            int(info.get("bit_depth") or 0),
            int(info.get("sample_rate") or 0),
            1 if info.get("has_cover") else 0,
            1 if info.get("has_embedded_lyrics") else 0,
            1 if str(info.get("isrc") or "").strip() else 0,
            1 if str(info.get("source_storefront") or "").strip() else 0,
            1 if is_canonical else 0,
            int(info.get("file_size") or 0),
        )
        return score, info

    def _resolve_directory_sync_conflicts(
        self,
        cur_dir: Path,
        filenames: list[str],
        music_root: Path,
    ) -> tuple[list[str], int]:
        """检测并自动裁决 ``cur_dir`` 中的 ``*.sync-conflict-*`` 文件，返回 ``(清理后文件名列表, 裁决数量)``。

        - 同录音冲突：按完整解码完好性、无损规格、元数据完整度择优，淘汰副本移入回收站。
        - 不同录音同名冲突：两首都完整保留，按双端确定性顺序分配为 ``歌名`` 与 ``歌名 (2)`` 等一致文件名。
        """
        conflict_groups: dict[str, list[Path]] = {}
        sidecar_lrc_by_stem: dict[str, Path] = {}
        for name in filenames:
            if _is_temp_or_hidden_filename(name):
                continue
            parsed = parse_sync_conflict_filename(name)
            if parsed is None:
                continue
            canonical_name, ext = parsed
            if ext in AUDIO_EXTENSIONS:
                conflict_groups.setdefault(canonical_name, []).append(cur_dir / name)
            elif ext == ".lrc":
                sidecar_lrc_by_stem[Path(name).stem] = cur_dir / name

        if not conflict_groups and not sidecar_lrc_by_stem:
            return filenames, 0

        assert self.cfg.trash_dir is not None
        trash_dir = self.cfg.trash_dir
        resolved = 0
        consumed_lrc_stems: set[str] = set()

        for canonical_name, cpaths in conflict_groups.items():
            canonical_path = cur_dir / canonical_name
            candidates: list[tuple[Path, bool]] = []
            if canonical_path.is_file():
                candidates.append((canonical_path, True))
            for cp in sorted(cpaths, key=lambda p: p.name):
                if cp.is_file():
                    candidates.append((cp, False))
            if not candidates:
                continue

            evaluated = [
                (*self._probe_and_score_candidate(p, music_root, is_canonical=is_canon), p, is_canon)
                for p, is_canon in candidates
            ]
            intact = [(sc, info, p, is_canon) for sc, info, p, is_canon in evaluated if sc[0] > 0 and info is not None]
            corrupt = [(sc, info, p, is_canon) for sc, info, p, is_canon in evaluated if sc[0] == 0 or info is None]

            try:
                if not intact:
                    # 所有候选均未通过完整性校验：仅将冲突副本移入回收站，保留原主文件不动
                    for _sc, _inf, p, is_canon in corrupt:
                        if not is_canon and p.is_file():
                            move_file_to_trash(p, trash_dir, music_root, tag="sync-conflict-corrupt")
                            consumed_lrc_stems.add(p.stem)
                            resolved += 1
                    continue

                for _sc, _inf, p, is_canon in corrupt:
                    if not is_canon and p.is_file():
                        move_file_to_trash(p, trash_dir, music_root, tag="sync-conflict-corrupt")
                        consumed_lrc_stems.add(p.stem)
                        resolved += 1
                    elif is_canon and p.is_file():
                        backup_file_to_trash(p, trash_dir, tag="sync-conflict-corrupt")

                # 将完好候选按同一录音聚类：簇内择优淘汰重复，跨簇保留不同录音
                clusters: list[list[tuple[tuple[Any, ...], dict[str, Any], Path, bool]]] = []
                for item in intact:
                    placed = False
                    for cluster in clusters:
                        if _are_same_recording(cluster[0][1], item[1]):
                            cluster.append(item)
                            placed = True
                            break
                    if not placed:
                        clusters.append([item])

                cluster_winners: list[tuple[tuple[Any, ...], dict[str, Any], Path, bool]] = []
                for cluster in clusters:
                    cluster.sort(key=lambda it: it[0], reverse=True)
                    winner = cluster[0]
                    cluster_winners.append(winner)
                    for _sc, _inf, loser_p, loser_is_canon in cluster[1:]:
                        if not loser_is_canon and loser_p.is_file():
                            move_file_to_trash(loser_p, trash_dir, music_root, tag="sync-conflict")
                            consumed_lrc_stems.add(loser_p.stem)
                            resolved += 1
                        elif loser_is_canon and loser_p.is_file():
                            backup_file_to_trash(loser_p, trash_dir, tag="sync-conflict")

                # 主文件不在、文件名却被另一格式（如 .m4a）占着时，不能直接放到主文件名，要走下面的槽位分配
                name_taken = not canonical_path.is_file() and any(
                    canonical_path.with_suffix(ext).is_file() for ext in AUDIO_EXTENSIONS
                )
                if len(cluster_winners) == 1 and not name_taken:
                    best_score, _win_info, winner_path, winner_is_canon = cluster_winners[0]
                    if not winner_is_canon:
                        had_canonical = canonical_path.is_file()
                        winner_lrc = sidecar_lrc_by_stem.get(winner_path.stem)
                        winner_has_embedded_lyrics = bool(best_score[5])
                        os.replace(str(winner_path), str(canonical_path))
                        canonical_lrc = canonical_path.with_suffix(".lrc")
                        if winner_lrc is not None and winner_lrc.is_file():
                            os.replace(str(winner_lrc), str(canonical_lrc))
                            consumed_lrc_stems.add(winner_path.stem)
                        elif winner_has_embedded_lyrics and canonical_lrc.is_file():
                            if had_canonical:
                                canonical_lrc.unlink(missing_ok=True)
                            else:
                                move_file_to_trash(canonical_lrc, trash_dir, music_root, tag="sync-conflict")
                        resolved += 1
                    continue

                # 存在多个同名不同录音：按双端一致的确定性顺序分配到 `歌名`、`歌名 (2)` 等槽位，全部保留
                cluster_winners.sort(key=lambda it: _recording_order_key(it[1], it[2]))
                winner_paths_set = {it[2].resolve() for it in cluster_winners}
                base_stem = re.sub(r"( \(\d+\))+$", "", canonical_path.stem) or canonical_path.stem
                reserved_stems: set[str] = set()
                move_plan: list[tuple[Path, Path | None, Path, bool]] = []

                for win_score, win_info, win_path, win_is_canon in cluster_winners:
                    paired_lrc = (
                        canonical_path.with_suffix(".lrc")
                        if win_is_canon
                        else sidecar_lrc_by_stem.get(win_path.stem)
                    )
                    if not win_is_canon:
                        consumed_lrc_stems.add(win_path.stem)

                    slot_num = 1
                    while True:
                        cand_stem = base_stem if slot_num == 1 else f"{base_stem} ({slot_num})"
                        if cand_stem.lower() in reserved_stems:
                            slot_num += 1
                            continue
                        other_existing = [
                            p
                            for ext in sorted(AUDIO_EXTENSIONS)
                            if (p := cur_dir / f"{cand_stem}{ext}").is_file() and p.resolve() not in winner_paths_set
                        ]
                        if not other_existing:
                            target_audio = cur_dir / f"{cand_stem}{win_path.suffix.lower()}"
                            reserved_stems.add(cand_stem.lower())
                            move_plan.append((win_path, paired_lrc, target_audio, bool(win_score[5])))
                            break

                        # 检查已占用该槽位的文件是否是对端已先一步重命名好的同一录音
                        matched_existing: tuple[Path, tuple[Any, ...]] | None = None
                        for other_p in other_existing:
                            other_sc, other_info = self._probe_and_score_candidate(
                                other_p, music_root, is_canonical=True
                            )
                            if other_sc[0] > 0 and other_info is not None and _are_same_recording(win_info, other_info):
                                matched_existing = (other_p, other_sc)
                                break
                        if matched_existing is not None:
                            exist_p, exist_sc = matched_existing
                            reserved_stems.add(cand_stem.lower())
                            if win_score > exist_sc:
                                backup_file_to_trash(exist_p, trash_dir, tag="sync-conflict")
                                move_plan.append((win_path, paired_lrc, exist_p.with_suffix(win_path.suffix.lower()), bool(win_score[5])))
                                if exist_p.suffix.lower() != win_path.suffix.lower() and exist_p.is_file():
                                    exist_p.unlink(missing_ok=True)
                            else:
                                move_file_to_trash(win_path, trash_dir, music_root, tag="sync-conflict")
                                resolved += 1
                            break

                        slot_num += 1

                # 两阶段同目录原子重命名，安全支持原位互换（如主文件退居 `(2)`、冲突副本进驻主文件名）。
                # 中转名沿用 Syncthing 冲突副本格式：中途出错或进程退出时，下次扫描会当作冲突副本继续处理
                staged_moves: list[tuple[Path, Path | None, Path, bool]] = []
                for src_audio, src_lrc, dst_audio, has_emb_lyrics in move_plan:
                    if src_audio.resolve() == dst_audio.resolve():
                        continue
                    tmp_stem = f"{canonical_path.stem}.sync-conflict-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:7]}"
                    tmp_audio = cur_dir / f"{tmp_stem}{src_audio.suffix.lower()}"
                    tmp_lrc: Path | None = None
                    if src_lrc is not None and src_lrc.is_file():
                        tmp_lrc = cur_dir / f"{tmp_stem}.lrc"
                        os.replace(str(src_lrc), str(tmp_lrc))
                    os.replace(str(src_audio), str(tmp_audio))
                    staged_moves.append((tmp_audio, tmp_lrc, dst_audio, has_emb_lyrics))

                # 主文件名最后落位：中途出错时原录音已在新文件名上，收藏能跟着它走
                staged_moves.sort(key=lambda move: move[2] == canonical_path)
                for tmp_audio, tmp_lrc, dst_audio, has_emb_lyrics in staged_moves:
                    dst_lrc = dst_audio.with_suffix(".lrc")
                    if tmp_lrc is not None and tmp_lrc.is_file():
                        os.replace(str(tmp_lrc), str(dst_lrc))
                    elif has_emb_lyrics and dst_lrc.is_file():
                        move_file_to_trash(dst_lrc, trash_dir, music_root, tag="sync-conflict")
                    os.replace(str(tmp_audio), str(dst_audio))
                    resolved += 1
            except OSError as exc:
                logger.warning("Aborting sync-conflict resolution for %s (trash unavailable?): %s", canonical_path, exc)

        # 清理其余未晋升或孤立的 `*.sync-conflict-*.lrc` 边车冲突文件
        for stem_key, lrc_conflict in sidecar_lrc_by_stem.items():
            if stem_key in consumed_lrc_stems or not lrc_conflict.is_file():
                continue
            try:
                move_file_to_trash(lrc_conflict, trash_dir, music_root, tag="sync-conflict")
            except OSError as exc:
                logger.warning("Failed moving sidecar .lrc conflict %s to trash: %s", lrc_conflict, exc)

        try:
            refreshed = sorted(p.name for p in cur_dir.iterdir() if p.is_file() or p.is_symlink())
        except OSError:
            refreshed = [f for f in filenames if parse_sync_conflict_filename(f) is None]
        return refreshed, resolved

    @staticmethod
    def _migrate_userdata_in_tx(conn: Any, pairs: list[tuple[str, str]]) -> None:
        """在事务内按 ``(旧曲目 ID, 新曲目 ID)`` 移动收藏、历史、歌单与升级检查记录。

        先全部移到临时 ID 再移到新 ID，两首歌互换文件名时才不会混在一起；新曲目已有的收藏等不重复添加。
        """
        moves = [(f"moving:{old}", old, new) for old, new in dict(pairs).items() if old and new and old != new]
        if not moves:
            return
        if not conn.in_transaction:
            conn.execute("BEGIN")
        conn.execute("PRAGMA defer_foreign_keys = ON")  # 临时 ID 不在 tracks 里，提交时再检查；事务结束自动恢复
        conn.execute("CREATE TEMP TABLE track_moves (tmp TEXT PRIMARY KEY, old TEXT UNIQUE, new TEXT)")
        conn.executemany("INSERT INTO track_moves VALUES (?, ?, ?)", moves)
        for table in (
            "user_favorites",
            "user_play_history",
            "user_playlist_items",
            "region_upgrade_checks",
            "playlist_import_items",
        ):
            conn.execute(
                f"UPDATE {table} SET track_id = (SELECT tmp FROM track_moves WHERE old = track_id) "
                "WHERE track_id IN (SELECT old FROM track_moves)"
            )
            conn.execute(
                f"UPDATE OR IGNORE {table} SET track_id = (SELECT new FROM track_moves WHERE tmp = track_id) "
                "WHERE track_id IN (SELECT tmp FROM track_moves)"
            )
            conn.execute(f"DELETE FROM {table} WHERE track_id IN (SELECT tmp FROM track_moves)")
        conn.execute("DROP TABLE track_moves")

    def scan(self, *, auto: bool = False) -> dict[str, Any]:
        """增量扫描 music_dir：自动裁决 Syncthing 冲突副本、迁移重命名曲目、更新索引并对齐共享删除墓碑。

        当 ``auto=True``（后台自动扫描）遇到曲库变空或无墓碑解释的大比例文件消失时，自动保护现有索引与删除记录，
        防止硬盘临时未挂载导致用户收藏、播放记录和歌单被级联清空。
        """
        with self._scan_lock:
            started = time.monotonic()
            music_root = self.cfg.music_dir.resolve()
            if not music_root.is_dir():
                return {
                    "scanned": 0,
                    "added_or_updated": 0,
                    "skipped_unchanged": 0,
                    "removed": 0,
                    "guarded_missing": 0,
                    "conflicts_resolved": 0,
                    "tombstones_applied": 0,
                    "tombstones_cleared": 0,
                    "errors": 0,
                    "duration_ms": 0,
                }

            # 在遍历磁盘开始前采集目录树指纹，确保扫描中途新到达的文件能在下一轮被立即检测到
            pre_scan_fingerprint = self.compute_tree_fingerprint()

            with self.db.read() as conn:
                existing_rows = {
                    str(row["file_path"]): dict(row)
                    for row in conn.execute(
                        "SELECT id, file_path, mtime_ns, file_size, has_lrc, has_embedded_lyrics, "
                        "isrc, apple_song_id, title, title_norm, artist, album, album_artist, album_artist_norm, duration_ms FROM tracks"
                    ).fetchall()
                }
            existing = {
                fp: (int(r["mtime_ns"]), int(r["file_size"]), int(r["has_lrc"]))
                if r["has_embedded_lyrics"] != EMBEDDED_LYRICS_UNKNOWN
                else None
                for fp, r in existing_rows.items()
            }

            seen_paths: set[str] = set()
            unresolved_stems: set[Path] = set()  # 冲突还没处理完的主文件（不含扩展名）
            to_upsert: list[dict[str, Any]] = []
            skipped = 0
            errors = 0
            conflicts_resolved = 0
            assert self.cfg.trash_dir is not None
            trash_root = self.cfg.trash_dir.resolve()
            trash_in_music = trash_root != music_root and trash_root.is_relative_to(music_root)

            for dirpath, dirnames, filenames in os.walk(music_root):
                cur_dir = Path(dirpath)
                dirnames[:] = sorted(
                    d
                    for d in dirnames
                    if not _is_ignored_dirname(d)
                    and not (trash_in_music and (cur_dir / d).resolve().is_relative_to(trash_root))
                )
                clean_names, resolved_here = self._resolve_directory_sync_conflicts(cur_dir, sorted(filenames), music_root)
                conflicts_resolved += resolved_here

                for name in clean_names:
                    if _is_temp_or_hidden_filename(name):
                        continue
                    # 若回收站不可写导致冲突副本仍留在原地，跳过索引避免曲库出现重复歌曲
                    if (conflict := parse_sync_conflict_filename(name)) is not None:
                        if conflict[1] in AUDIO_EXTENSIONS:
                            unresolved_stems.add((cur_dir / conflict[0]).relative_to(music_root).with_suffix(""))
                        continue
                    path = cur_dir / name
                    if path.suffix.lower() not in AUDIO_EXTENSIONS:
                        continue
                    resolved_path = path.resolve()
                    if trash_in_music and resolved_path.is_relative_to(trash_root):
                        continue
                    if not resolved_path.is_relative_to(music_root):
                        continue
                    rel = str(resolved_path.relative_to(music_root))
                    seen_paths.add(rel)
                    try:
                        st = path.stat()
                        lrc_exists = (
                            1
                            if (path.with_suffix(".lrc").is_file() and path.with_suffix(".lrc").stat().st_size > 0)
                            else 0
                        )
                        prev = existing.get(rel)
                        if prev and prev == (st.st_mtime_ns, st.st_size, lrc_exists):
                            skipped += 1
                            continue
                        info = probe_audio_file(path, music_root)
                        self._cache_cover(info["cover_hash"], info["cover_bytes"])
                        to_upsert.append(info)
                    except Exception:
                        errors += 1

            missing = [p for p in existing_rows if p not in seen_paths and not (music_root / p).is_file()]

            # 识别对端重命名、整理目录或转换格式（如 .flac -> .m4a）以及冲突分流让位的同一录音，迁移收藏与历史数据
            newly_added_infos = [info for info in to_upsert if info["file_path"] not in existing_rows]
            displaced_old_rows: list[tuple[str, dict[str, Any], bool]] = [
                (rel, existing_rows[rel], True) for rel in missing
            ]
            for info in to_upsert:
                old_at_path = existing_rows.get(info["file_path"])
                if old_at_path is not None and not _are_same_recording(old_at_path, info):
                    displaced_old_rows.append((info["file_path"], old_at_path, False))

            migrated_pairs: list[tuple[str, str]] = []
            migrated_missing_paths: set[str] = set()
            claimed_new_paths: set[str] = set()
            new_index = _RecordingIndex(newly_added_infos if displaced_old_rows else [])
            # 新文件可能在上一次扫描时就已入库，旧文件这次才消失或被顶替，因此也要在现有曲目里找
            updated_infos = {info["file_path"]: info for info in to_upsert}
            live_index = _RecordingIndex(
                [{**row, **updated_infos.get(fp, {}), "id": row["id"]} for fp, row in existing_rows.items() if fp in seen_paths]
                if displaced_old_rows
                else []
            )
            for rel, old_row, is_missing_path in displaced_old_rows:
                target = (
                    new_index.find(old_row, same_album=True, exclude=claimed_new_paths)
                    or live_index.find(old_row, same_album=True)
                    or new_index.find(old_row, same_album=False, exclude=claimed_new_paths)
                )
                if target is None:
                    continue
                claimed_new_paths.add(target["file_path"])
                migrated_pairs.append((str(old_row["id"]), str(target["id"])))
                if is_missing_path:
                    migrated_missing_paths.add(rel)

            truly_missing = [p for p in missing if p not in migrated_missing_paths]
            disk_tombstones = load_disk_tombstones(music_root)

            def deleted_on_purpose(rel: str) -> bool:
                return any(tombstone_matches_item(t, existing_rows[rel]) for t in disk_tombstones.values())

            # 自动扫描防脱挂保护：当曲库变空，或大量曲目在无删除墓碑解释的情况下同时消失时，不删索引也不撤销删除记录
            guarded_missing = 0
            allow_clear_missing_tombstones = True
            # 冲突改名中途出错时主文件只是暂时不在，处理完之前任何扫描都不删它的索引
            pending_missing = {p for p in truly_missing if Path(p).with_suffix("") in unresolved_stems}
            if auto:
                existing_total = len(existing_rows)
                unexplained = [p for p in truly_missing if not deleted_on_purpose(p)]
                if existing_total > 0 and len(seen_paths) == 0 and len(unexplained) > 0:
                    guarded_missing = len(truly_missing)
                    allow_clear_missing_tombstones = False
                elif existing_total >= 3 and len(unexplained) >= 2 and len(unexplained) * 2 >= existing_total:
                    guarded_missing = len(truly_missing)
                    allow_clear_missing_tombstones = False
                elif len(seen_paths) == 0 and not tombstones_dir_for(music_root).is_dir():
                    allow_clear_missing_tombstones = False

                if guarded_missing > 0:
                    logger.warning(
                        "自动扫描检测到曲库疑似未挂载或异常大比例缺失（磁盘可见 %d 首，待移除 %d/%d 首），"
                        "已暂缓删除曲库索引与撤销删除记录以保护收藏、歌单和播放历史；如确需清理请手动执行曲库扫描",
                        len(seen_paths),
                        guarded_missing,
                        existing_total,
                    )
                else:
                    # 有删除墓碑的立即移除；其余先等一段时间，改名后的新文件稍后到达时仍能接上收藏和歌单
                    seen_missing_at = time.monotonic()
                    self._missing_since = {p: self._missing_since.get(p, seen_missing_at) for p in unexplained}
                    pending_missing |= {
                        p for p, since in self._missing_since.items() if seen_missing_at - since < MISSING_GRACE_SECS
                    }
            else:
                self._missing_since = {}

            removable = [] if guarded_missing > 0 else [p for p in truly_missing if p not in pending_missing]
            # 确定不会再回来、又不是主动删除的：别的专辑里有同一首歌时，把收藏和歌单转过去
            for rel in removable:
                target = live_index.find(existing_rows[rel], same_album=False)
                if target is not None and not deleted_on_purpose(rel):
                    migrated_pairs.append((str(existing_rows[rel]["id"]), str(target["id"])))
            paths_to_delete = [*migrated_missing_paths, *removable]

            now = int(time.time())
            if to_upsert or paths_to_delete or migrated_pairs:
                with self.db.write() as conn:
                    for info in to_upsert:
                        self._upsert_track_row(conn, info, now)
                    self._migrate_userdata_in_tx(conn, migrated_pairs)
                    for rel in paths_to_delete:
                        if not (music_root / rel).is_file():
                            conn.execute("DELETE FROM tracks WHERE file_path = ?", (rel,))

            with self.db.read() as conn:
                live_tracks = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT id, title, title_norm, artist, album, album_artist, album_artist_norm, "
                        "isrc, apple_song_id, duration_ms, mtime_ns FROM tracks"
                    ).fetchall()
                ]
            tomb_res = reconcile_disk_tombstones(
                self.db,
                music_root,
                live_tracks,
                allow_clear_missing=allow_clear_missing_tombstones,
                preloaded_disk_map=disk_tombstones,
            )

            self._last_fingerprint = pre_scan_fingerprint
            self._last_scan_monotonic = time.monotonic()

            removed_count = len(removable)
            summary = {
                "scanned": len(seen_paths),
                "added_or_updated": len(to_upsert),
                "skipped_unchanged": skipped,
                "removed": removed_count,
                "migrated": len(migrated_pairs),
                "guarded_missing": guarded_missing,
                "conflicts_resolved": conflicts_resolved,
                "tombstones_applied": int(tomb_res["applied"]),
                "tombstones_cleared": int(tomb_res["cleared"]) + int(tomb_res["healed"]),
                "errors": errors,
                "duration_ms": int((time.monotonic() - started) * 1000),
            }

            has_changes = bool(
                to_upsert
                or removed_count
                or migrated_pairs
                or conflicts_resolved
                or tomb_res["applied"]
                or tomb_res["cleared"]
                or tomb_res["healed"]
            )
            if has_changes and self.on_library_changed:
                try:
                    self.on_library_changed(summary)
                except Exception:
                    logger.debug("on_library_changed hook failed after scan", exc_info=True)

            return summary
