"""Tests for duration-aware title+artist track deduplication consistency across queue, matcher, and subscriptions."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from backend.apple.account_pool import AccountPool
from backend.apple.amp_client import AmpCatalogClient
from backend.apple.hiro_runner import HiroRunner
from backend.apple.subscriptions import SubscriptionService
from backend.config import AuretoneConfig
from backend.db import Database
from backend.pipeline.filters import normalize_artist_token, normalize_title
from backend.pipeline.matcher import (
    TITLE_MATCH_DURATION_TOLERANCE_MS,
    duration_matches,
    match_library_tracks,
)
from backend.pipeline.scanner import LibraryScanner
from backend.workers.queue import JobQueueWorker


def _make_worker(tmp_path: Path) -> tuple[Database, JobQueueWorker, SubscriptionService]:
    cfg = AuretoneConfig(data_dir=tmp_path / "data", music_dir=tmp_path / "music", start_worker=False)
    cfg.ensure_dirs()
    db = Database(cfg.db_path)
    pool = AccountPool(db, cfg)
    amp = AmpCatalogClient(cfg)
    hiro = HiroRunner(cfg)
    scanner = LibraryScanner(db, cfg)
    queue = JobQueueWorker(db, cfg, pool, amp, hiro, scanner)
    subs = SubscriptionService(db, pool, amp, queue)
    return db, queue, subs


def _insert_track(
    db: Database,
    *,
    tid: str,
    title: str,
    artist: str,
    album: str = "",
    album_artist: str = "",
    isrc: str = "",
    apple_song_id: str = "",
    duration_ms: int = 0,
    bit_depth: int = 16,
    sample_rate: int = 44100,
) -> None:
    aa = album_artist or artist
    now = int(time.time())
    with db.write() as conn:
        conn.execute(
            """
            INSERT INTO tracks (
                id, title, title_norm, artist, album, album_artist, album_artist_norm,
                duration_ms, isrc, apple_song_id, bit_depth, sample_rate,
                file_path, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tid,
                title,
                normalize_title(title),
                artist,
                album,
                aa,
                normalize_artist_token(aa),
                duration_ms,
                isrc,
                apple_song_id,
                bit_depth,
                sample_rate,
                f"{tid}.flac",
                now,
                now,
            ),
        )


def _assert_all_three_agree(db: Database, queue: JobQueueWorker, items: list[dict[str, Any]], expected: list[bool]) -> None:
    matcher = queue.library_matcher()
    via_find = [queue.find_existing_track(it) is not None for it in items]
    via_matcher = [matcher(it) for it in items]
    via_annotate = [it["in_library"] for it in queue.annotate_in_library(items)]
    via_batch = [row is not None for row in match_library_tracks(db, items)]
    assert via_find == expected
    assert via_matcher == expected
    assert via_annotate == expected
    assert via_batch == expected


def test_duration_tolerance_constant_and_helper() -> None:
    assert TITLE_MATCH_DURATION_TOLERANCE_MS == 10_000
    # Distinct recordings: studio 264.2s vs jazz 291.0s
    assert duration_matches(264_200, 291_000) is False
    # Single vs album editions: small differences within 3s
    assert duration_matches(296_600, 297_300) is True
    assert duration_matches(255_700, 256_100) is True
    # Boundary checks around 10s tolerance
    assert duration_matches(200_000, 210_000) is True
    assert duration_matches(200_000, 210_001) is False
    # Missing or non-positive duration on either side falls back to matching
    assert duration_matches(0, 264_200) is True
    assert duration_matches(264_200, 0) is True
    assert duration_matches(None, 264_200) is True
    assert duration_matches(264_200, None) is True
    assert duration_matches("", 264_200) is True
    assert duration_matches(-100, 264_200) is True


def test_distinct_recording_not_deduped_and_three_matchers_agree(tmp_path: Path) -> None:
    db, queue, _ = _make_worker(tmp_path)
    # Library has Yoga Lin's "说谎" from《感官/世界》(264.2s) plus two single/album reference tracks
    _insert_track(
        db,
        tid="t_shuo_orig",
        title="说谎",
        artist="林宥嘉",
        album="感官/世界",
        isrc="TW_ORIG_001",
        apple_song_id="1001",
        duration_ms=264_200,
    )
    _insert_track(
        db,
        tid="t_ref_a",
        title="参考曲A",
        artist="林宥嘉",
        album="专辑A",
        isrc="TW_REF_A",
        apple_song_id="1002",
        duration_ms=296_600,
    )
    _insert_track(
        db,
        tid="t_ref_b",
        title="参考曲B",
        artist="林宥嘉",
        album="专辑B",
        isrc="TW_REF_B",
        apple_song_id="1003",
        duration_ms=255_700,
    )

    probes = [
        # 1) Jazz version (291.0s, different ISRC/ID): MUST NOT be treated as existing
        {
            "title": "说谎",
            "artist": "林宥嘉",
            "album": "Jazz Channel",
            "isrc": "TW_JAZZ_002",
            "apple_song_id": "2002",
            "duration_ms": 291_000,
        },
        # 2) Same album name branch in find_existing_track, still distinct duration (>10s diff): NOT existing
        {
            "title": "说谎",
            "artist": "林宥嘉",
            "album": "感官/世界",
            "isrc": "TW_OTHER_003",
            "apple_song_id": "2003",
            "duration_ms": 291_000,
        },
        # 3) Single vs album minor differences (296.6 vs 297.3, 255.7 vs 256.1): existing
        {"title": "参考曲A", "artist": "林宥嘉", "album": "单曲A", "isrc": "OTHER_A", "duration_ms": 297_300},
        {"title": "参考曲B", "artist": "林宥嘉", "album": "单曲B", "isrc": "OTHER_B", "duration_ms": 256_100},
        # 4) Exact boundary: +10.0s matches, +10.001s does not
        {"title": "说谎", "artist": "林宥嘉", "album": "精选", "duration_ms": 274_200},
        {"title": "说谎", "artist": "林宥嘉", "album": "精选", "duration_ms": 274_201},
        # 5) Same ISRC or same Apple ID always matches regardless of duration
        {"title": "说谎", "artist": "林宥嘉", "album": "任何专辑", "isrc": "TW_ORIG_001", "duration_ms": 400_000},
        {"title": "说谎", "artist": "林宥嘉", "album": "任何专辑", "apple_song_id": "1001", "duration_ms": 400_000},
        # 6) Missing duration on candidate keeps previous behavior (matches)
        {"title": "说谎", "artist": "林宥嘉", "album": "Jazz Channel", "isrc": "TW_NO_DUR", "duration_ms": 0},
        {"title": "说谎", "artist": "林宥嘉", "album": "Jazz Channel", "isrc": "TW_NONE_DUR"},
    ]
    expected = [False, False, True, True, True, False, True, True, True, True]
    _assert_all_three_agree(db, queue, probes, expected)

    # Queue enqueue_batch MUST accept the jazz recording and skip the minor-diff same recording
    enq = queue.enqueue_batch([probes[0], probes[2]])
    assert (enq["queued"], enq["skipped"]) == (1, 1)


def test_missing_local_duration_preserves_match_behavior(tmp_path: Path) -> None:
    db, queue, _ = _make_worker(tmp_path)
    _insert_track(
        db,
        tid="t_unknown_dur",
        title="老歌",
        artist="测试歌手",
        album="旧专辑",
        duration_ms=0,
    )
    probes = [
        {"title": "老歌", "artist": "测试歌手", "album": "新专辑", "duration_ms": 291_000},
        {"title": "老歌", "artist": "测试歌手", "album": "新专辑", "duration_ms": 0},
    ]
    _assert_all_three_agree(db, queue, probes, [True, True])


def test_multiple_same_title_tracks_match_if_any_duration_matches(tmp_path: Path) -> None:
    db, queue, _ = _make_worker(tmp_path)
    # Same artist, same title, multiple recordings (including two sharing the same album name)
    _insert_track(
        db,
        tid="t_short",
        title="说谎",
        artist="林宥嘉",
        album="合集",
        isrc="TW_SHORT",
        duration_ms=180_000,
    )
    _insert_track(
        db,
        tid="t_orig",
        title="说谎",
        artist="林宥嘉",
        album="感官/世界",
        isrc="TW_ORIG",
        duration_ms=264_200,
    )
    _insert_track(
        db,
        tid="t_jazz",
        title="说谎",
        artist="林宥嘉",
        album="合集",
        isrc="TW_JAZZ",
        duration_ms=291_000,
    )

    probes = [
        {"title": "说谎", "artist": "林宥嘉", "album": "合集", "isrc": "NEW_1", "duration_ms": 290_500},
        {"title": "说谎", "artist": "林宥嘉", "album": "精选集", "isrc": "NEW_2", "duration_ms": 265_000},
        {"title": "说谎", "artist": "林宥嘉", "album": "合集", "isrc": "NEW_3", "duration_ms": 320_000},
    ]
    _assert_all_three_agree(db, queue, probes, [True, True, False])

    # Both row-returning matchers pick the duration-matching track
    assert queue.find_existing_track(probes[0])["id"] == "t_jazz"
    assert match_library_tracks(db, [probes[0]])[0]["id"] == "t_jazz"
    assert queue.find_existing_track(probes[1])["id"] == "t_orig"
    assert match_library_tracks(db, [probes[1]])[0]["id"] == "t_orig"


def test_subscription_reconcile_uses_duration_for_in_library_check(tmp_path: Path) -> None:
    db, _, subs = _make_worker(tmp_path)
    _insert_track(
        db,
        tid="t_shuo_orig",
        title="说谎",
        artist="林宥嘉",
        album="感官/世界",
        isrc="TW_ORIG_001",
        apple_song_id="1001",
        duration_ms=264_200,
    )

    now = int(time.time())
    with db.write() as conn:
        conn.execute(
            "INSERT INTO subscriptions (artist_id, name, preferred_storefront, created_at, updated_at) "
            "VALUES ('art_yoga', '林宥嘉', 'TW', ?, ?)",
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO subscription_items (
                ref_id, artist_id, apple_song_id, isrc, title, artist, album, album_id,
                duration_ms, state, created_at, updated_at
            ) VALUES
                ('am:TW:1001', 'art_yoga', '1001', 'TW_ORIG_001', '说谎', '林宥嘉', '感官/世界', 'alb1', 264200, 'pending', ?, ?),
                ('am:TW:2002', 'art_yoga', '2002', 'TW_JAZZ_002', '说谎', '林宥嘉', 'Jazz Channel', 'alb2', 291000, 'pending', ?, ?)
            """,
            (now, now, now, now),
        )

    subs._prune_and_reconcile("art_yoga")

    with db.read() as conn:
        states = {
            r["ref_id"]: r["state"]
            for r in conn.execute("SELECT ref_id, state FROM subscription_items WHERE artist_id = 'art_yoga'").fetchall()
        }
    assert states == {"am:TW:1001": "imported", "am:TW:2002": "pending"}
