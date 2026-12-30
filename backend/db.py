"""SQLite WAL persistence layer for Auretone."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

EMBEDDED_LYRICS_UNKNOWN = -1  # tracks.has_embedded_lyrics of a migrated row until its file is probed again

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name TEXT NOT NULL DEFAULT '',
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('admin', 'member')),
    is_active INTEGER NOT NULL DEFAULT 1,
    can_ondemand_download INTEGER NOT NULL DEFAULT 0,
    can_web_login INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    user_agent TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
CREATE INDEX IF NOT EXISTS idx_sessions_exp ON sessions(expires_at);

CREATE TABLE IF NOT EXISTS api_tokens (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    token_prefix TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    scope TEXT NOT NULL DEFAULT 'read_only' CHECK (scope IN ('read_only', 'library_write')),
    created_by_user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    last_used_at INTEGER NOT NULL DEFAULT 0,
    revoked_at INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_api_tokens_hash ON api_tokens(token_hash);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    storefront TEXT NOT NULL DEFAULT '',
    state_dir TEXT NOT NULL UNIQUE,
    enabled INTEGER NOT NULL DEFAULT 1,
    priority INTEGER NOT NULL DEFAULT 100,
    region_tags TEXT NOT NULL DEFAULT '[]',
    daily_limit INTEGER NOT NULL DEFAULT 500,
    daily_used INTEGER NOT NULL DEFAULT 0,
    daily_reset_date TEXT NOT NULL DEFAULT '',
    cooldown_until INTEGER NOT NULL DEFAULT 0,
    consecutive_errors INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS tracks (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    title_norm TEXT NOT NULL,
    artist TEXT NOT NULL,
    artists_json TEXT NOT NULL DEFAULT '[]',
    album TEXT NOT NULL DEFAULT '',
    album_artist TEXT NOT NULL DEFAULT '',
    album_artist_norm TEXT NOT NULL DEFAULT '',
    search_pinyin TEXT NOT NULL DEFAULT '',
    initial TEXT NOT NULL DEFAULT '#',
    genre TEXT NOT NULL DEFAULT '',
    release_date TEXT NOT NULL DEFAULT '',
    track_no INTEGER NOT NULL DEFAULT 0,
    disc_no INTEGER NOT NULL DEFAULT 1,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    isrc TEXT NOT NULL DEFAULT '',
    apple_song_id TEXT NOT NULL DEFAULT '',
    source_storefront TEXT NOT NULL DEFAULT '',
    codec TEXT NOT NULL DEFAULT '',
    bit_depth INTEGER NOT NULL DEFAULT 0,
    sample_rate INTEGER NOT NULL DEFAULT 0,
    bitrate_bps INTEGER NOT NULL DEFAULT 0,
    channels INTEGER NOT NULL DEFAULT 2,
    quality_tier TEXT NOT NULL DEFAULT 'UNKNOWN',
    file_path TEXT NOT NULL UNIQUE,
    file_size INTEGER NOT NULL DEFAULT 0,
    mtime_ns INTEGER NOT NULL DEFAULT 0,
    has_cover INTEGER NOT NULL DEFAULT 0,
    cover_hash TEXT NOT NULL DEFAULT '',
    has_lyrics INTEGER NOT NULL DEFAULT 0,
    has_embedded_lyrics INTEGER NOT NULL DEFAULT 0,
    has_lrc INTEGER NOT NULL DEFAULT 0,
    lrc_path TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tracks_isrc ON tracks(isrc);
CREATE INDEX IF NOT EXISTS idx_tracks_apple_id ON tracks(apple_song_id);
CREATE INDEX IF NOT EXISTS idx_tracks_album_artist ON tracks(album_artist_norm, album);
CREATE INDEX IF NOT EXISTS idx_tracks_title_norm ON tracks(title_norm);

CREATE TABLE IF NOT EXISTS user_favorites (
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    track_id TEXT NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (user_id, track_id)
);

CREATE TABLE IF NOT EXISTS user_play_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    track_id TEXT NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    played_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_history_user_time ON user_play_history(user_id, played_at DESC);

-- Client password: Subsonic token auth needs the server to know the plaintext.
-- By default a dedicated random password is used (sync_web_password = 0); a user may opt in to
-- sync_web_password = 1 so their web password is stored here and kept in sync on password changes.
CREATE TABLE IF NOT EXISTS subsonic_credentials (
    user_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    subsonic_password TEXT NOT NULL,
    sync_web_password INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS user_playlists (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    comment TEXT NOT NULL DEFAULT '',
    is_public INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_user_playlists_user ON user_playlists(user_id);

CREATE TABLE IF NOT EXISTS user_playlist_items (
    playlist_id TEXT NOT NULL REFERENCES user_playlists(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    track_id TEXT NOT NULL REFERENCES tracks(id) ON DELETE CASCADE,
    added_at INTEGER NOT NULL,
    PRIMARY KEY (playlist_id, position)
);
CREATE INDEX IF NOT EXISTS idx_user_playlist_items_track ON user_playlist_items(track_id);

CREATE TABLE IF NOT EXISTS subscriptions (
    artist_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    preferred_storefront TEXT NOT NULL DEFAULT '',
    include_singles INTEGER NOT NULL DEFAULT 1,
    skip_soundtracks INTEGER NOT NULL DEFAULT 1,
    artist_match_only INTEGER NOT NULL DEFAULT 1,
    filter_rules_json TEXT NOT NULL DEFAULT '',
    catalog_version INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_sync_at INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    sync_warning TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS subscription_items (
    ref_id TEXT NOT NULL,
    artist_id TEXT NOT NULL REFERENCES subscriptions(artist_id) ON DELETE CASCADE,
    apple_song_id TEXT NOT NULL DEFAULT '',
    isrc TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    artist TEXT NOT NULL,
    album TEXT NOT NULL DEFAULT '',
    album_id TEXT NOT NULL DEFAULT '',
    genre TEXT NOT NULL DEFAULT '',
    release_date TEXT NOT NULL DEFAULT '',
    is_single INTEGER NOT NULL DEFAULT 0,
    is_compilation INTEGER NOT NULL DEFAULT 0,
    filter_categories_json TEXT NOT NULL DEFAULT '[]',
    manual_override TEXT NOT NULL DEFAULT '',
    is_duplicate INTEGER NOT NULL DEFAULT 0,
    duplicate_of TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER NOT NULL DEFAULT 0,
    track_no INTEGER NOT NULL DEFAULT 0,
    disc_no INTEGER NOT NULL DEFAULT 1,
    audio_traits_json TEXT NOT NULL DEFAULT '[]',
    cover_url TEXT NOT NULL DEFAULT '',
    view_url TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'pending',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (artist_id, ref_id)
);
CREATE INDEX IF NOT EXISTS idx_sub_items_artist_state ON subscription_items(artist_id, state);

CREATE TABLE IF NOT EXISTS synced_albums (
    artist_id TEXT NOT NULL REFERENCES subscriptions(artist_id) ON DELETE CASCADE,
    album_id TEXT NOT NULL,
    synced_at INTEGER NOT NULL,
    synced_version INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (artist_id, album_id)
);

CREATE TABLE IF NOT EXISTS synced_region_albums (
    artist_id TEXT NOT NULL REFERENCES subscriptions(artist_id) ON DELETE CASCADE,
    storefront TEXT NOT NULL,
    album_id TEXT NOT NULL,
    synced_at INTEGER NOT NULL,
    synced_version INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (artist_id, storefront, album_id)
);

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL DEFAULT 'download',
    status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'cancelled')),
    priority INTEGER NOT NULL DEFAULT 100,
    account_id TEXT NOT NULL DEFAULT '',
    created_by_user_id TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    result_json TEXT NOT NULL DEFAULT '{}',
    error TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 2,
    scheduled_at INTEGER NOT NULL DEFAULT 0,
    started_at INTEGER NOT NULL DEFAULT 0,
    finished_at INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_status_sched ON jobs(status, scheduled_at, priority, created_at);

CREATE TABLE IF NOT EXISTS region_upgrade_checks (
    track_id TEXT PRIMARY KEY REFERENCES tracks(id) ON DELETE CASCADE,
    target_storefront TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN (
        'pending', 'ready', 'queued', 'upgraded', 'no_upgrade', 'not_in_primary', 'error', 'cancelled'
    )),
    primary_song_id TEXT NOT NULL DEFAULT '',
    primary_view_url TEXT NOT NULL DEFAULT '',
    primary_bit_depth INTEGER NOT NULL DEFAULT 0,
    primary_sample_rate INTEGER NOT NULL DEFAULT 0,
    primary_hi_res INTEGER NOT NULL DEFAULT 0,
    primary_is_lossless INTEGER NOT NULL DEFAULT 0,
    prev_storefront TEXT NOT NULL DEFAULT '',
    prev_bit_depth INTEGER NOT NULL DEFAULT 0,
    prev_sample_rate INTEGER NOT NULL DEFAULT 0,
    prev_quality_tier TEXT NOT NULL DEFAULT '',
    upgraded_bit_depth INTEGER NOT NULL DEFAULT 0,
    upgraded_sample_rate INTEGER NOT NULL DEFAULT 0,
    file_mtime_ns INTEGER NOT NULL DEFAULT 0,
    file_size INTEGER NOT NULL DEFAULT 0,
    checked_at INTEGER NOT NULL DEFAULT 0,
    next_check_at INTEGER NOT NULL DEFAULT 0,
    upgraded_at INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    note TEXT NOT NULL DEFAULT '',
    updated_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_region_upgrade_status_next ON region_upgrade_checks(status, next_check_at);

CREATE TABLE IF NOT EXISTS deleted_recordings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    isrc TEXT NOT NULL DEFAULT '',
    apple_song_id TEXT NOT NULL DEFAULT '',
    title_norm TEXT NOT NULL DEFAULT '',
    artist_norm TEXT NOT NULL DEFAULT '',
    version_flags TEXT NOT NULL DEFAULT '',
    deleted_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_deleted_recordings_isrc ON deleted_recordings(isrc);
CREATE INDEX IF NOT EXISTS idx_deleted_recordings_apple_id ON deleted_recordings(apple_song_id);
CREATE INDEX IF NOT EXISTS idx_deleted_recordings_title_artist ON deleted_recordings(title_norm, artist_norm);

CREATE TABLE IF NOT EXISTS playlist_imports (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('playlist', 'chart', 'text')),
    provider TEXT NOT NULL CHECK (provider IN ('netease', 'qq', 'text')),
    source_url TEXT NOT NULL DEFAULT '',
    source_key TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    cover_url TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'matching' CHECK (status IN ('matching', 'paused', 'ready', 'downloading', 'done')),
    warning TEXT NOT NULL DEFAULT '',
    priority INTEGER NOT NULL DEFAULT 100,
    auto_enqueue INTEGER NOT NULL DEFAULT 0,
    playlist_id TEXT DEFAULT NULL REFERENCES user_playlists(id) ON DELETE SET NULL,
    created_by_user_id TEXT NOT NULL DEFAULT '',
    confirmed_by_user_id TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_playlist_imports_status ON playlist_imports(status, priority, created_at);
CREATE INDEX IF NOT EXISTS idx_playlist_imports_source_key ON playlist_imports(source_key);

CREATE TABLE IF NOT EXISTS playlist_import_items (
    import_id TEXT NOT NULL REFERENCES playlist_imports(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    song_json TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN (
        'pending', 'in_library', 'matched', 'review', 'not_found', 'queued', 'downloaded', 'failed', 'skipped'
    )),
    prev_state TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    track_id TEXT DEFAULT NULL REFERENCES tracks(id) ON DELETE SET NULL,
    match_json TEXT NOT NULL DEFAULT '',
    candidates_json TEXT NOT NULL DEFAULT '[]',
    job_id TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    playlist_synced INTEGER NOT NULL DEFAULT 0,
    force_rematch INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL,
    PRIMARY KEY (import_id, position)
);
CREATE INDEX IF NOT EXISTS idx_import_items_state ON playlist_import_items(import_id, state);
CREATE INDEX IF NOT EXISTS idx_import_items_job ON playlist_import_items(job_id);
CREATE INDEX IF NOT EXISTS idx_import_items_track ON playlist_import_items(track_id);

CREATE TABLE IF NOT EXISTS playlist_match_cache (
    cache_key TEXT PRIMARY KEY,
    outcome TEXT NOT NULL CHECK (outcome IN ('matched', 'review', 'not_found')),
    match_json TEXT NOT NULL DEFAULT '',
    candidates_json TEXT NOT NULL DEFAULT '[]',
    reason TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_match_cache_expires ON playlist_match_cache(expires_at);

CREATE TABLE IF NOT EXISTS external_charts (
    provider TEXT NOT NULL CHECK (provider IN ('netease', 'qq')),
    chart_id TEXT NOT NULL,
    name TEXT NOT NULL,
    cover_url TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    songs_json TEXT NOT NULL DEFAULT '[]',
    updated_at INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (provider, chart_id)
);
"""


class Database:
    """Thread-safe SQLite WAL helper."""

    def __init__(self, db_path: Path, *, music_dir: Path | None = None) -> None:
        self.db_path = Path(db_path)
        self.music_dir = Path(music_dir) if music_dir is not None else None
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        self.generation = 0  # bumped after every committed write, so readers can cache derived snapshots
        self.init_schema()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 10000")
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def init_schema(self) -> None:
        with self.write() as conn:
            existing_tables = {
                r["name"]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
            }
            is_existing_db = bool(existing_tables.intersection({"users", "tracks", "settings", "accounts", "jobs"}))
            conn.executescript(SCHEMA_SQL)
            user_columns = {r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
            if "can_ondemand_download" not in user_columns:
                conn.execute("ALTER TABLE users ADD COLUMN can_ondemand_download INTEGER NOT NULL DEFAULT 0")
            if "can_web_login" not in user_columns:
                conn.execute("ALTER TABLE users ADD COLUMN can_web_login INTEGER NOT NULL DEFAULT 1")
            # Upgrade legacy v0.1.4 api_tokens CHECK constraint so 'library_write' scope is allowed.
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'api_tokens'"
            ).fetchone()
            if row and row["sql"] and "'library_write'" not in row["sql"]:
                conn.executescript(
                    """
                    CREATE TABLE api_tokens_v2 (
                        id TEXT PRIMARY KEY,
                        label TEXT NOT NULL,
                        token_prefix TEXT NOT NULL,
                        token_hash TEXT NOT NULL UNIQUE,
                        scope TEXT NOT NULL DEFAULT 'read_only' CHECK (scope IN ('read_only', 'library_write')),
                        created_by_user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                        last_used_at INTEGER NOT NULL DEFAULT 0,
                        revoked_at INTEGER NOT NULL DEFAULT 0,
                        created_at INTEGER NOT NULL
                    );
                    INSERT INTO api_tokens_v2
                        (id, label, token_prefix, token_hash, scope, created_by_user_id, last_used_at, revoked_at, created_at)
                    SELECT id, label, token_prefix, token_hash, scope, created_by_user_id, last_used_at, revoked_at, created_at
                    FROM api_tokens;
                    DROP TABLE api_tokens;
                    ALTER TABLE api_tokens_v2 RENAME TO api_tokens;
                    CREATE INDEX IF NOT EXISTS idx_api_tokens_hash ON api_tokens(token_hash);
                    """
                )
            track_columns = {r["name"] for r in conn.execute("PRAGMA table_info(tracks)").fetchall()}
            if "has_embedded_lyrics" not in track_columns:
                conn.execute("ALTER TABLE tracks ADD COLUMN has_embedded_lyrics INTEGER NOT NULL DEFAULT 0")
                # With a sidecar .lrc the old has_lyrics flag does not tell whether the file has lyrics too.
                conn.execute(
                    "UPDATE tracks SET has_embedded_lyrics = CASE WHEN has_lrc = 1 THEN ? ELSE 1 END WHERE has_lyrics = 1",
                    (EMBEDDED_LYRICS_UNKNOWN,),
                )
            sub_columns = {r["name"] for r in conn.execute("PRAGMA table_info(subscriptions)").fetchall()}
            if "filter_rules_json" not in sub_columns:
                conn.execute("ALTER TABLE subscriptions ADD COLUMN filter_rules_json TEXT NOT NULL DEFAULT ''")
            if "catalog_version" not in sub_columns:
                conn.execute("ALTER TABLE subscriptions ADD COLUMN catalog_version INTEGER NOT NULL DEFAULT 0")
            if "sync_warning" not in sub_columns:
                conn.execute("ALTER TABLE subscriptions ADD COLUMN sync_warning TEXT NOT NULL DEFAULT ''")
            item_columns = {r["name"] for r in conn.execute("PRAGMA table_info(subscription_items)").fetchall()}
            if "genre" not in item_columns:
                conn.execute("ALTER TABLE subscription_items ADD COLUMN genre TEXT NOT NULL DEFAULT ''")
            if "search_pinyin" not in track_columns:
                conn.execute("ALTER TABLE tracks ADD COLUMN search_pinyin TEXT NOT NULL DEFAULT ''")
            unindexed = conn.execute(
                "SELECT id, title, artist, album, album_artist FROM tracks "
                "WHERE search_pinyin = '' AND (title != '' OR artist != '' OR album != '' OR album_artist != '')"
            ).fetchall()
            if unindexed:
                from backend.pipeline.pinyin_search import build_track_search_pinyin

                conn.executemany(
                    "UPDATE tracks SET search_pinyin = ? WHERE id = ?",
                    [
                        (
                            build_track_search_pinyin(r["title"], r["artist"], r["album"], r["album_artist"]),
                            r["id"],
                        )
                        for r in unindexed
                    ],
                )
            if "is_compilation" not in item_columns:
                conn.execute("ALTER TABLE subscription_items ADD COLUMN is_compilation INTEGER NOT NULL DEFAULT 0")
            if "filter_categories_json" not in item_columns:
                conn.execute("ALTER TABLE subscription_items ADD COLUMN filter_categories_json TEXT NOT NULL DEFAULT '[]'")
            if "manual_override" not in item_columns:
                conn.execute("ALTER TABLE subscription_items ADD COLUMN manual_override TEXT NOT NULL DEFAULT ''")
            if "is_duplicate" not in item_columns:
                conn.execute("ALTER TABLE subscription_items ADD COLUMN is_duplicate INTEGER NOT NULL DEFAULT 0")
            if "duplicate_of" not in item_columns:
                conn.execute("ALTER TABLE subscription_items ADD COLUMN duplicate_of TEXT NOT NULL DEFAULT ''")
            synced_columns = {r["name"] for r in conn.execute("PRAGMA table_info(synced_albums)").fetchall()}
            if "synced_version" not in synced_columns:
                conn.execute("ALTER TABLE synced_albums ADD COLUMN synced_version INTEGER NOT NULL DEFAULT 0")
            subsonic_columns = {r["name"] for r in conn.execute("PRAGMA table_info(subsonic_credentials)").fetchall()}
            if "sync_web_password" not in subsonic_columns:
                conn.execute("ALTER TABLE subsonic_credentials ADD COLUMN sync_web_password INTEGER NOT NULL DEFAULT 0")
            # Fresh installs default delete_replaced_files=True; upgraded existing databases preserve old keep-in-trash behavior (False).
            if conn.execute("SELECT 1 FROM settings WHERE key = 'delete_replaced_files'").fetchone() is None:
                now = int(time.time())
                default_val = "false" if is_existing_db else "true"
                conn.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES ('delete_replaced_files', ?, ?)",
                    (default_val, now),
                )
        self._migrate_subscription_items_pk()

    def _after_sub_items_copy_hook(self, _conn: sqlite3.Connection) -> None:
        """Extension point for tests to verify transactional rollback during table rebuild."""
        return None

    def _migrate_subscription_items_pk(self) -> None:
        """Atomically rebuild subscription_items to use PRIMARY KEY (artist_id, ref_id) if still on ref_id PK."""
        with self._write_lock:
            check = self.connect()
            try:
                pk_cols = [
                    r["name"]
                    for r in sorted(
                        (r for r in check.execute("PRAGMA table_info(subscription_items)").fetchall() if r["pk"] > 0),
                        key=lambda r: r["pk"],
                    )
                ]
            finally:
                check.close()
            if pk_cols == ["artist_id", "ref_id"]:
                return

            tx = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
            tx.row_factory = sqlite3.Row
            try:
                tx.execute("PRAGMA journal_mode = WAL")
                tx.execute("PRAGMA busy_timeout = 10000")
                tx.execute("PRAGMA foreign_keys = ON")
                tx.execute("BEGIN IMMEDIATE")
                old_count = int(tx.execute("SELECT COUNT(*) FROM subscription_items").fetchone()[0])
                tx.execute("DROP TABLE IF EXISTS subscription_items_v2")
                tx.execute(
                    """
                    CREATE TABLE subscription_items_v2 (
                        ref_id TEXT NOT NULL,
                        artist_id TEXT NOT NULL REFERENCES subscriptions(artist_id) ON DELETE CASCADE,
                        apple_song_id TEXT NOT NULL DEFAULT '',
                        isrc TEXT NOT NULL DEFAULT '',
                        title TEXT NOT NULL,
                        artist TEXT NOT NULL,
                        album TEXT NOT NULL DEFAULT '',
                        album_id TEXT NOT NULL DEFAULT '',
                        genre TEXT NOT NULL DEFAULT '',
                        release_date TEXT NOT NULL DEFAULT '',
                        is_single INTEGER NOT NULL DEFAULT 0,
                        is_compilation INTEGER NOT NULL DEFAULT 0,
                        filter_categories_json TEXT NOT NULL DEFAULT '[]',
                        manual_override TEXT NOT NULL DEFAULT '',
                        is_duplicate INTEGER NOT NULL DEFAULT 0,
                        duplicate_of TEXT NOT NULL DEFAULT '',
                        duration_ms INTEGER NOT NULL DEFAULT 0,
                        track_no INTEGER NOT NULL DEFAULT 0,
                        disc_no INTEGER NOT NULL DEFAULT 1,
                        audio_traits_json TEXT NOT NULL DEFAULT '[]',
                        cover_url TEXT NOT NULL DEFAULT '',
                        view_url TEXT NOT NULL DEFAULT '',
                        state TEXT NOT NULL DEFAULT 'pending',
                        created_at INTEGER NOT NULL,
                        updated_at INTEGER NOT NULL,
                        PRIMARY KEY (artist_id, ref_id)
                    )
                    """
                )
                cols = (
                    "ref_id, artist_id, apple_song_id, isrc, title, artist, album, album_id, genre, release_date, "
                    "is_single, is_compilation, filter_categories_json, manual_override, is_duplicate, duplicate_of, "
                    "duration_ms, track_no, disc_no, audio_traits_json, cover_url, view_url, state, created_at, updated_at"
                )
                tx.execute(f"INSERT INTO subscription_items_v2 ({cols}) SELECT {cols} FROM subscription_items")
                new_count = int(tx.execute("SELECT COUNT(*) FROM subscription_items_v2").fetchone()[0])
                if new_count != old_count:
                    raise RuntimeError(f"subscription_items migration count mismatch: {old_count} != {new_count}")
                self._after_sub_items_copy_hook(tx)
                tx.execute("DROP TABLE subscription_items")
                tx.execute("ALTER TABLE subscription_items_v2 RENAME TO subscription_items")
                tx.execute("CREATE INDEX IF NOT EXISTS idx_sub_items_artist_state ON subscription_items(artist_id, state)")
                tx.execute("COMMIT")
                self.generation += 1
            except Exception:
                if tx.in_transaction:
                    tx.execute("ROLLBACK")
                raise
            finally:
                tx.close()

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        with self._write_lock:
            conn = self.connect()
            try:
                with conn:
                    yield conn
                self.generation += 1
            finally:
                conn.close()

    def replace_track_preserve_userdata(self, old_track_id: str, new_track_id: str) -> None:
        """Drop a track whose file moved to a new path (and so a new ID), keeping what users attached to it."""
        if not old_track_id or old_track_id == new_track_id:
            return
        with self.write() as conn:
            if not conn.execute("SELECT 1 FROM tracks WHERE id = ?", (new_track_id,)).fetchone():
                return  # nothing to take over the user data; a scan prunes the old row if its file is gone
            for table in ("user_favorites", "user_play_history", "user_playlist_items", "region_upgrade_checks", "playlist_import_items"):
                conn.execute(f"UPDATE OR IGNORE {table} SET track_id = ? WHERE track_id = ?", (new_track_id, old_track_id))
            conn.execute("DELETE FROM tracks WHERE id = ?", (old_track_id,))

    # ---- settings helpers -------------------------------------------------

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self.read() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(row["value"])
        except Exception:
            return row["value"]

    def set_setting(self, key: str, value: Any) -> None:
        now = int(time.time())
        encoded = json.dumps(value, ensure_ascii=False)
        with self.write() as conn:
            conn.execute(
                "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (key, encoded, now),
            )

    def update_setting(self, key: str, default: Any, updater: Any) -> Any:
        """在写锁与同一事务内原子读-改-写指定设置项，避免并发更新互相覆盖。"""
        now = int(time.time())
        with self.write() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            if row is None:
                cur = default
            else:
                try:
                    cur = json.loads(row["value"])
                except Exception:
                    cur = row["value"]
            nxt = updater(cur)
            if nxt != cur or row is None:
                conn.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                    (key, json.dumps(nxt, ensure_ascii=False), now),
                )
        return nxt

    def get_all_settings(self, defaults: dict[str, Any]) -> dict[str, Any]:
        out = dict(defaults)
        with self.read() as conn:
            # 跳过以 `_` 开头的内部同步状态键（如 `_synced_tombstones`），避免暴露到 `/api/settings` 或增加队列轮询开销
            rows = conn.execute("SELECT key, value FROM settings WHERE key NOT LIKE '\\_%' ESCAPE '\\'").fetchall()
        for row in rows:
            try:
                out[row["key"]] = json.loads(row["value"])
            except Exception:
                out[row["key"]] = row["value"]
        return out

    # ---- deleted recording suppression helpers ----------------------------

    @staticmethod
    def _deleted_recording_identity(item: dict[str, Any]) -> tuple[str, str, str, tuple[str, ...], str]:
        from backend.pipeline.filters import (
            clean_one_line,
            is_various_artists,
            normalize_artist_token,
            normalize_title,
            track_version_flags,
        )

        isrc = clean_one_line(item.get("isrc"), 32).upper()
        apple_id = clean_one_line(item.get("apple_song_id") or item.get("track_id"), 32)
        title_raw = str(item.get("title") or "")
        album_raw = clean_one_line(item.get("album"), 300)
        title_norm = normalize_title(title_raw)
        artist_norms: list[str] = []
        for raw_art in (item.get("album_artist"), item.get("artist")):
            tok = normalize_artist_token(raw_art)
            if tok and tok not in artist_norms:
                artist_norms.append(tok)
        # "Various Artists" names no one: it would miss the song's own album and hit other compilations.
        artist_norms = [tok for tok in artist_norms if not is_various_artists(tok)] or artist_norms
        vflags = ",".join("1" if b else "0" for b in track_version_flags(title_raw, album_raw))
        return isrc, apple_id, title_norm, tuple(artist_norms), vflags

    def record_deleted_recording(self, item: dict[str, Any], *, sync_tombstone: bool = True) -> bool:
        """Record a deleted recording so automatic sources do not re-download it."""
        isrc, apple_id, title_norm, artist_norms, vflags = self._deleted_recording_identity(item)
        artist_norm = artist_norms[0] if artist_norms else ""
        if not (isrc or apple_id or (title_norm and artist_norm)):
            return False
        raw_ts = item.get("deleted_at")
        now = int(raw_ts) if isinstance(raw_ts, (int, float)) and int(raw_ts) > 0 else int(time.time())
        with self.write() as conn:
            exists = conn.execute(
                """
                SELECT 1 FROM deleted_recordings
                WHERE isrc = ? AND apple_song_id = ? AND title_norm = ? AND artist_norm = ? AND version_flags = ?
                LIMIT 1
                """,
                (isrc, apple_id, title_norm, artist_norm, vflags),
            ).fetchone()
            if exists:
                conn.execute(
                    """
                    UPDATE deleted_recordings SET deleted_at = ?
                    WHERE isrc = ? AND apple_song_id = ? AND title_norm = ? AND artist_norm = ? AND version_flags = ?
                    """,
                    (now, isrc, apple_id, title_norm, artist_norm, vflags),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO deleted_recordings (isrc, apple_song_id, title_norm, artist_norm, version_flags, deleted_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (isrc, apple_id, title_norm, artist_norm, vflags, now),
                )
        if sync_tombstone and self.music_dir is not None:
            from backend.pipeline.tombstones import SYNCED_TOMBSTONES_SETTING_KEY, write_deletion_tombstone

            written = write_deletion_tombstone(self.music_dir, item, deleted_at=now)
            if written is not None:
                tid, tpayload = written
                self.update_setting(
                    SYNCED_TOMBSTONES_SETTING_KEY,
                    {},
                    lambda cur: {**(cur if isinstance(cur, dict) else {}), tid: tpayload},
                )
        return True

    def deleted_recording_matcher(self):
        """Return a fast snapshot predicate checking if a catalog item matches any deleted recording."""
        isrcs: set[str] = set()
        apple_ids: set[str] = set()
        songs: set[tuple[str, str, str]] = set()
        songs_any_flags: set[tuple[str, str]] = set()
        with self.read() as conn:
            for r in conn.execute(
                "SELECT UPPER(isrc) AS isrc, apple_song_id, title_norm, artist_norm, version_flags FROM deleted_recordings"
            ):
                if r["isrc"]:
                    isrcs.add(str(r["isrc"]))
                if r["apple_song_id"]:
                    apple_ids.add(str(r["apple_song_id"]))
                if r["title_norm"] and r["artist_norm"]:
                    if r["version_flags"]:
                        songs.add((str(r["title_norm"]), str(r["artist_norm"]), str(r["version_flags"])))
                    else:
                        songs_any_flags.add((str(r["title_norm"]), str(r["artist_norm"])))

        def matches(item: dict[str, Any]) -> bool:
            if not (isrcs or apple_ids or songs or songs_any_flags):
                return False
            isrc, apple_id, title_norm, artist_norms, vflags = self._deleted_recording_identity(item)
            if isrc and isrc in isrcs:
                return True
            if apple_id and apple_id in apple_ids:
                return True
            if title_norm:
                for an in artist_norms:
                    if (title_norm, an, vflags) in songs or (title_norm, an) in songs_any_flags:
                        return True
            return False

        return matches

    def is_recording_deleted(self, item: dict[str, Any]) -> bool:
        return self.deleted_recording_matcher()(item)

    def clear_deleted_recordings_batch(self, items: list[dict[str, Any]], *, sync_tombstone: bool = True) -> int:
        """批量清除匹配的删除抑制记录与共享墓碑文件（整批仅扫描一次墓碑目录，避免 O(N×M) 读文件）。"""
        if not items:
            return 0
        is_deleted = self.deleted_recording_matcher()
        removed = 0
        matched_db_items = [it for it in items if is_deleted(it)]
        if matched_db_items:
            with self.write() as conn:
                for item in matched_db_items:
                    isrc, apple_id, title_norm, artist_norms, vflags = self._deleted_recording_identity(item)
                    clauses: list[str] = []
                    args: list[Any] = []
                    if isrc:
                        clauses.append("UPPER(isrc) = ?")
                        args.append(isrc)
                    if apple_id:
                        clauses.append("apple_song_id = ?")
                        args.append(apple_id)
                    if title_norm and artist_norms:
                        for an in artist_norms:
                            clauses.append("(title_norm = ? AND artist_norm = ? AND (version_flags = '' OR version_flags = ?))")
                            args.extend([title_norm, an, vflags])
                    if clauses:
                        removed += int(
                            conn.execute(f"DELETE FROM deleted_recordings WHERE {' OR '.join(clauses)}", args).rowcount
                        )
        if sync_tombstone and self.music_dir is not None:
            from backend.pipeline.tombstones import (
                SYNCED_TOMBSTONES_SETTING_KEY,
                remove_matching_tombstones_batch,
                tombstone_matches_item,
            )

            removed_ids = set(remove_matching_tombstones_batch(self.music_dir, items))
            if removed_ids or matched_db_items:
                self.update_setting(
                    SYNCED_TOMBSTONES_SETTING_KEY,
                    {},
                    lambda cur: {
                        str(k): v
                        for k, v in (cur.items() if isinstance(cur, dict) else ())
                        if str(k) not in removed_ids
                        and not (isinstance(v, dict) and any(tombstone_matches_item(v, it) for it in items))
                    },
                )
        return removed

    def clear_deleted_recording(self, item: dict[str, Any], *, sync_tombstone: bool = True) -> int:
        """Remove deletion suppression marks matching ``item`` (called on explicit user download/play)."""
        isrc, apple_id, title_norm, artist_norms, vflags = self._deleted_recording_identity(item)
        clauses: list[str] = []
        args: list[Any] = []
        if isrc:
            clauses.append("UPPER(isrc) = ?")
            args.append(isrc)
        if apple_id:
            clauses.append("apple_song_id = ?")
            args.append(apple_id)
        if title_norm and artist_norms:
            for an in artist_norms:
                clauses.append("(title_norm = ? AND artist_norm = ? AND (version_flags = '' OR version_flags = ?))")
                args.extend([title_norm, an, vflags])
        removed = 0
        if clauses:
            with self.write() as conn:
                removed = int(conn.execute(f"DELETE FROM deleted_recordings WHERE {' OR '.join(clauses)}", args).rowcount)
        if sync_tombstone and self.music_dir is not None:
            from backend.pipeline.tombstones import (
                SYNCED_TOMBSTONES_SETTING_KEY,
                remove_matching_tombstones_batch,
                tombstone_matches_item,
            )

            removed_ids = set(remove_matching_tombstones_batch(self.music_dir, [item]))
            self.update_setting(
                SYNCED_TOMBSTONES_SETTING_KEY,
                {},
                lambda cur: {
                    str(k): v
                    for k, v in (cur.items() if isinstance(cur, dict) else ())
                    if str(k) not in removed_ids and not (isinstance(v, dict) and tombstone_matches_item(v, item))
                },
            )
        return removed
