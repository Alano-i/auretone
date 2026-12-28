"""SQLite WAL persistence layer for Auretone."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    display_name TEXT NOT NULL DEFAULT '',
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'member' CHECK (role IN ('admin', 'member')),
    is_active INTEGER NOT NULL DEFAULT 1,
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

CREATE TABLE IF NOT EXISTS subscriptions (
    artist_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    preferred_storefront TEXT NOT NULL DEFAULT '',
    include_singles INTEGER NOT NULL DEFAULT 1,
    skip_soundtracks INTEGER NOT NULL DEFAULT 1,
    artist_match_only INTEGER NOT NULL DEFAULT 1,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_sync_at INTEGER NOT NULL DEFAULT 0,
    last_error TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS subscription_items (
    ref_id TEXT PRIMARY KEY,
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
    duration_ms INTEGER NOT NULL DEFAULT 0,
    track_no INTEGER NOT NULL DEFAULT 0,
    disc_no INTEGER NOT NULL DEFAULT 1,
    audio_traits_json TEXT NOT NULL DEFAULT '[]',
    cover_url TEXT NOT NULL DEFAULT '',
    view_url TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'pending',
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sub_items_artist_state ON subscription_items(artist_id, state);

CREATE TABLE IF NOT EXISTS synced_albums (
    artist_id TEXT NOT NULL REFERENCES subscriptions(artist_id) ON DELETE CASCADE,
    album_id TEXT NOT NULL,
    synced_at INTEGER NOT NULL,
    PRIMARY KEY (artist_id, album_id)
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
"""


class Database:
    """Thread-safe SQLite WAL helper."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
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
            conn.executescript(SCHEMA_SQL)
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
            track_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(tracks)").fetchall()
            }
            if track_cols and "has_embedded_lyrics" not in track_cols:
                conn.execute("ALTER TABLE tracks ADD COLUMN has_embedded_lyrics INTEGER NOT NULL DEFAULT 0")
                conn.execute("UPDATE tracks SET has_embedded_lyrics = 1 WHERE has_lyrics = 1 AND has_lrc = 0")

            sub_item_cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(subscription_items)").fetchall()
            }
            if sub_item_cols and "genre" not in sub_item_cols:
                conn.execute("ALTER TABLE subscription_items ADD COLUMN genre TEXT NOT NULL DEFAULT ''")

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
            finally:
                conn.close()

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

    def get_all_settings(self, defaults: dict[str, Any]) -> dict[str, Any]:
        out = dict(defaults)
        with self.read() as conn:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
        for row in rows:
            try:
                out[row["key"]] = json.loads(row["value"])
            except Exception:
                out[row["key"]] = row["value"]
        return out

    def replace_track_preserve_userdata(self, old_track_id: str, new_track_id: str) -> None:
        """Migrate per-user favorites and play history to new_track_id before removing old_track_id."""
        if not old_track_id or old_track_id == new_track_id:
            return
        with self.write() as conn:
            if conn.execute("SELECT 1 FROM tracks WHERE id = ?", (new_track_id,)).fetchone():
                conn.execute(
                    "INSERT OR IGNORE INTO user_favorites (user_id, track_id, created_at) "
                    "SELECT user_id, ?, created_at FROM user_favorites WHERE track_id = ?",
                    (new_track_id, old_track_id),
                )
                conn.execute(
                    "UPDATE user_play_history SET track_id = ? WHERE track_id = ?",
                    (new_track_id, old_track_id),
                )
            conn.execute("DELETE FROM tracks WHERE id = ?", (old_track_id,))
