"""Multi-region Apple Music account pool with per-account daily quotas and 429 cooldowns."""

from __future__ import annotations

import json
import os
import shutil
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from backend.apple.storefronts import detect_storefront_from_state_dir, is_state_ready, normalize_storefront
from backend.config import AuretoneConfig
from backend.db import Database


class AccountPoolError(Exception):
    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _today_str() -> str:
    return datetime.now().strftime("%Y-%m-%d")


_INSERT_ACCOUNT_SQL = """
INSERT INTO accounts (
    id, label, storefront, state_dir, enabled, priority, region_tags,
    daily_limit, daily_used, daily_reset_date, cooldown_until,
    consecutive_errors, last_error, created_at, updated_at
) VALUES (?, ?, ?, ?, 1, ?, ?, ?, 0, ?, 0, 0, '', ?, ?)
"""

# Single source of truth for the pool order shown in the UI and rewritten by reorder_accounts().
_POOL_ORDER = "ORDER BY priority ASC, created_at ASC, rowid ASC"


class AccountPool:
    def __init__(self, db: Database, cfg: AuretoneConfig) -> None:
        self.db = db
        self.cfg = cfg

    def _hydrate(self, row: Any, *, now: int, today: str) -> dict[str, Any]:
        state_dir = Path(row["state_dir"])
        ready = is_state_ready(state_dir)
        detected = detect_storefront_from_state_dir(state_dir)
        storefront = detected or str(row["storefront"] or "").upper()
        daily_used = int(row["daily_used"]) if str(row["daily_reset_date"] or "") == today else 0
        daily_limit = max(1, int(row["daily_limit"] or 500))
        cooldown_until = int(row["cooldown_until"] or 0)
        cooldown_left = max(0, cooldown_until - now)
        try:
            region_tags = json.loads(row["region_tags"] or "[]")
            if not isinstance(region_tags, list):
                region_tags = []
        except Exception:
            region_tags = []
        return {
            "id": row["id"],
            "label": row["label"],
            "storefront": storefront,
            "detected_storefront": detected,
            "state_dir": str(state_dir),
            "state_ready": ready,
            "enabled": bool(row["enabled"]),
            "priority": int(row["priority"]),
            "region_tags": region_tags,
            "daily_limit": daily_limit,
            "daily_used": daily_used,
            "daily_remaining": max(0, daily_limit - daily_used),
            "in_cooldown": cooldown_left > 0,
            "cooldown_remaining_secs": cooldown_left,
            "consecutive_errors": int(row["consecutive_errors"] or 0),
            "last_error": str(row["last_error"] or ""),
            "created_at": int(row["created_at"]),
            "updated_at": int(row["updated_at"]),
        }

    def add_account(
        self,
        label: str,
        *,
        storefront: str = "",
        priority: int = 100,
        daily_limit: int = 500,
        region_tags: list[str] | None = None,
        state_dir: str | None = None,
    ) -> dict[str, Any]:
        clean_label = (label or "").strip()[:80]
        if not clean_label:
            raise AccountPoolError("invalid_label", "请填写账号别名（例如：美区主号 / 港区备用）")
        aid = f"acc_{uuid.uuid4().hex[:12]}"
        if state_dir and state_dir.strip():
            raw_sd = state_dir.strip()
            p = Path(raw_sd).expanduser()
            sdir = p.resolve() if p.is_absolute() else (self.cfg.accounts_dir / p).resolve()
        else:
            sdir = (self.cfg.accounts_dir / aid).resolve()
        sdir.mkdir(parents=True, exist_ok=True)
        sf = normalize_storefront(storefront) or detect_storefront_from_state_dir(sdir)
        prio = max(1, min(1000, int(priority)))
        limit = max(1, min(5000, int(daily_limit)))
        tags = [str(t).strip()[:32] for t in (region_tags or []) if str(t).strip()][:10]
        now = int(time.time())
        today = _today_str()
        with self.db.write() as conn:
            dup = conn.execute("SELECT id FROM accounts WHERE state_dir = ?", (str(sdir),)).fetchone()
            if dup:
                raise AccountPoolError("duplicate_state_dir", "该 Hiro state 目录已绑定其他账号", 409)
            conn.execute(
                _INSERT_ACCOUNT_SQL,
                (aid, clean_label, sf, str(sdir), prio, json.dumps(tags, ensure_ascii=False), limit, today, now, now),
            )
            row = conn.execute("SELECT * FROM accounts WHERE id = ?", (aid,)).fetchone()
        return self._hydrate(row, now=now, today=today)

    def adopt_state_dir(self, staged_dir: Path, label: str) -> dict[str, Any]:
        """Register a freshly logged-in staging dir as a new account, moving it to ``accounts_dir/acc_<id>``.

        The rename happens inside the write transaction: a concurrent directory discovery either does not
        see the final directory yet, or is rejected by the unique ``state_dir`` row; a failed rename or
        commit leaves neither a row nor a final directory behind.
        """
        clean_label = (label or "").strip()[:80]
        aid = f"acc_{uuid.uuid4().hex[:12]}"
        final_dir = (self.cfg.accounts_dir / aid).resolve()
        sf = detect_storefront_from_state_dir(staged_dir)
        now = int(time.time())
        today = _today_str()
        moved = False
        try:
            with self.db.write() as conn:
                last = conn.execute("SELECT COALESCE(MAX(priority), 0) FROM accounts").fetchone()[0]
                prio = max(100, int(last) + 10)  # new accounts join at the end of the current order
                conn.execute(
                    _INSERT_ACCOUNT_SQL, (aid, clean_label, sf, str(final_dir), prio, "[]", 500, today, now, now)
                )
                row = conn.execute("SELECT * FROM accounts WHERE id = ?", (aid,)).fetchone()
                os.rename(staged_dir, final_dir)
                moved = True
        except BaseException:
            if moved:
                shutil.rmtree(final_dir, ignore_errors=True)
            raise
        return self._hydrate(row, now=now, today=today)

    def discover_existing_state_dirs(self) -> list[dict[str, Any]]:
        """Auto-register any subdirectories under accounts_dir that already contain a ready Hiro session.json."""
        root = self.cfg.accounts_dir.resolve()
        if not root.is_dir():
            return []
        with self.db.read() as conn:
            known_dirs = {
                str(Path(r["state_dir"]).resolve())
                for r in conn.execute("SELECT state_dir FROM accounts").fetchall()
            }
        added: list[dict[str, Any]] = []
        for sub in sorted(root.iterdir()):
            if not sub.is_dir() or sub.name.startswith("."):
                continue
            resolved = str(sub.resolve())
            if resolved in known_dirs or not is_state_ready(sub):
                continue
            sf = detect_storefront_from_state_dir(sub)
            label = f"{sf} · {sub.name}" if sf else sub.name
            try:
                acc = self.add_account(label, storefront=sf, priority=50, daily_limit=500, state_dir=resolved)
                added.append(acc)
                known_dirs.add(resolved)
            except AccountPoolError:
                continue
        return added

    def get_account(self, account_id: str) -> dict[str, Any] | None:
        now = int(time.time())
        today = _today_str()
        with self.db.read() as conn:
            row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        return self._hydrate(row, now=now, today=today) if row else None

    def list_accounts(self) -> list[dict[str, Any]]:
        now = int(time.time())
        today = _today_str()
        with self.db.read() as conn:
            rows = conn.execute(f"SELECT * FROM accounts {_POOL_ORDER}").fetchall()
        out = [self._hydrate(r, now=now, today=today) for r in rows]
        # Persist any newly detected storefronts lazily
        updates = [(a["storefront"], a["id"]) for a, r in zip(out, rows) if a["detected_storefront"] and a["storefront"] != r["storefront"]]
        if updates:
            with self.db.write() as conn:
                for sf, aid in updates:
                    conn.execute("UPDATE accounts SET storefront = ? WHERE id = ? AND storefront != ?", (sf, aid, sf))
        return out

    def update_account(
        self,
        account_id: str,
        *,
        label: str | None = None,
        storefront: str | None = None,
        enabled: bool | None = None,
        priority: int | None = None,
        daily_limit: int | None = None,
        region_tags: list[str] | None = None,
        clear_cooldown: bool = False,
    ) -> dict[str, Any]:
        now = int(time.time())
        today = _today_str()
        with self.db.write() as conn:
            row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
            if not row:
                raise AccountPoolError("not_found", "账号不存在", 404)
            new_label = row["label"] if label is None else ((label or "").strip()[:80] or row["label"])
            new_sf = row["storefront"] if storefront is None else (normalize_storefront(storefront) or row["storefront"])
            new_en = row["enabled"] if enabled is None else (1 if enabled else 0)
            new_prio = row["priority"] if priority is None else max(1, min(1000, int(priority)))
            new_limit = row["daily_limit"] if daily_limit is None else max(1, min(5000, int(daily_limit)))
            new_tags = row["region_tags"] if region_tags is None else json.dumps(
                [str(t).strip()[:32] for t in region_tags if str(t).strip()][:10], ensure_ascii=False
            )
            new_cd = 0 if clear_cooldown else row["cooldown_until"]
            new_errs = 0 if clear_cooldown else row["consecutive_errors"]
            new_lerr = "" if clear_cooldown else row["last_error"]
            conn.execute(
                """
                UPDATE accounts SET
                    label = ?, storefront = ?, enabled = ?, priority = ?, daily_limit = ?,
                    region_tags = ?, cooldown_until = ?, consecutive_errors = ?, last_error = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_label, new_sf, new_en, new_prio, new_limit, new_tags, new_cd, new_errs, new_lerr, now, account_id),
            )
            updated = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
        return self._hydrate(updated, now=now, today=today)

    def reorder_accounts(self, account_ids: list[str]) -> list[dict[str, Any]]:
        """Rewrite priorities to 10, 20, 30… in the given order; unlisted accounts keep their order after them."""
        ids = [str(i) for i in account_ids or []]
        if not ids:
            raise AccountPoolError("invalid_order", "排序列表不能为空", 400)
        if len(set(ids)) != len(ids):
            raise AccountPoolError("invalid_order", "排序列表包含重复账号", 400)
        now = int(time.time())
        with self.db.write() as conn:
            current = [r["id"] for r in conn.execute(f"SELECT id FROM accounts {_POOL_ORDER}").fetchall()]
            if set(ids) - set(current):
                raise AccountPoolError("not_found", "排序列表包含不存在的账号，请刷新后重试", 404)
            listed = set(ids)
            ordered = ids + [aid for aid in current if aid not in listed]
            conn.executemany(
                "UPDATE accounts SET priority = ?, updated_at = ? WHERE id = ?",
                [((idx + 1) * 10, now, aid) for idx, aid in enumerate(ordered)],
            )
        return self.list_accounts()

    def delete_account(self, account_id: str) -> None:
        """Remove an account; its session dir under accounts_dir is parked as ``.removed_*``.

        Without parking it, the next discover_existing_state_dirs() would re-register the account at once.
        """
        root = self.cfg.accounts_dir.resolve()
        with self.db.write() as conn:
            row = conn.execute("SELECT state_dir FROM accounts WHERE id = ?", (account_id,)).fetchone()
            if not row:
                raise AccountPoolError("not_found", "账号不存在", 404)
            conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
            state_dir = Path(row["state_dir"])
            if state_dir.parent == root and state_dir.is_dir():
                try:
                    state_dir.rename(root / f".removed_{state_dir.name}_{uuid.uuid4().hex[:8]}")
                except OSError as exc:
                    raise AccountPoolError("state_dir_busy", "无法移走该账号的会话目录，账号未删除", 500) from exc

    def select_candidates(
        self,
        *,
        preferred_storefront: str = "",
        exclude_ids: set[str] | None = None,
        strict_storefront: bool = False,
    ) -> list[dict[str, Any]]:
        """Return healthy, ready, quota-available accounts ordered by storefront match, priority, and usage."""
        pref = normalize_storefront(preferred_storefront)
        if strict_storefront and not pref:
            return []
        excluded = exclude_ids or set()
        accounts = self.list_accounts()
        eligible = [
            a
            for a in accounts
            if a["id"] not in excluded
            and a["enabled"]
            and a["state_ready"]
            and not a["in_cooldown"]
            and a["daily_remaining"] > 0
            and a["storefront"]
            and (not strict_storefront or a["storefront"] == pref)
        ]
        eligible.sort(
            key=lambda a: (
                0 if (pref and a["storefront"] == pref) else 1,
                a["priority"],
                a["daily_used"],
                a["id"],
            )
        )
        return eligible

    def _ready_storefronts(self) -> list[str]:
        """Deduplicated storefronts of enabled, ready accounts ordered by (priority, id).

        Unaffected by daily quota or cooldowns; returns [] when no enabled, logged-in account has a storefront.
        """
        accounts = [
            a
            for a in self.list_accounts()
            if a["enabled"] and a["state_ready"] and a["storefront"]
        ]
        accounts.sort(key=lambda a: (a["priority"], a["id"]))
        seen: set[str] = set()
        out: list[str] = []
        for a in accounts:
            sf = normalize_storefront(a["storefront"])
            if sf and sf not in seen:
                seen.add(sf)
                out.append(sf)
        return out

    def import_storefronts(self) -> list[str]:
        """Ready storefronts with the largest total daily limit first, then in account order.

        A playlist can hold hundreds of songs; starting with the roomiest storefront keeps small quotas for songs
        that exist nowhere else. Uses the configured limits, not today's usage, so the order is stable.
        """
        order = self.subscription_storefronts()
        limits: dict[str, int] = {}
        for a in self.list_accounts():
            if a["enabled"] and a["state_ready"] and a["storefront"]:
                sf = normalize_storefront(a["storefront"])
                limits[sf] = limits.get(sf, 0) + int(a["daily_limit"] or 0)
        return sorted(order, key=lambda sf: -limits.get(sf, 0))

    def primary_storefront(self) -> str:
        """Stable primary storefront matching subscription_storefronts()[0], or '' if no ready account exists."""
        sfs = self._ready_storefronts()
        return sfs[0] if sfs else ""

    def remaining_quota(self) -> int:
        """Songs all usable accounts together may still download today."""
        return sum(a["daily_remaining"] for a in self.select_candidates())

    def remaining_quota_for_storefront(self, storefront: str) -> int:
        """Songs usable (non-cooldown) accounts of a specific storefront may still download today."""
        sf = normalize_storefront(storefront)
        if not sf:
            return 0
        return sum(
            a["daily_remaining"]
            for a in self.select_candidates(preferred_storefront=sf, strict_storefront=True)
        )

    def next_storefront_available_at(self, storefront: str, *, min_remaining: int = 1) -> int | None:
        """Earliest unix timestamp when enabled, ready accounts of ``storefront`` can satisfy ``min_remaining``.

        Returns None if no enabled, ready account exists for that storefront.
        """
        sf = normalize_storefront(storefront)
        if not sf:
            return None
        accs = [
            a
            for a in self.list_accounts()
            if a["enabled"] and a["state_ready"] and a["storefront"] == sf
        ]
        if not accs:
            return None
        need = max(1, int(min_remaining))
        now = int(time.time())
        ready_now = sum(a["daily_remaining"] for a in accs if not a["in_cooldown"])
        if ready_now >= need:
            return now
        total_today = sum(a["daily_remaining"] for a in accs)
        if total_today >= need:
            # Waiting on one or more accounts to leave cooldown
            cooling = sorted(
                (a for a in accs if a["in_cooldown"] and a["daily_remaining"] > 0),
                key=lambda a: a["cooldown_remaining_secs"],
            )
            accum = ready_now
            for a in cooling:
                accum += a["daily_remaining"]
                if accum >= need:
                    return now + int(a["cooldown_remaining_secs"])
        dt = datetime.now()
        next_midnight = dt.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1, seconds=5)
        return int(next_midnight.timestamp())

    def next_available_at(self) -> int | None:
        """Earliest unix timestamp when any enabled, ready account can download again; None if there is no such account."""
        times = (self.next_storefront_available_at(sf) for sf in self._ready_storefronts())
        return min((t for t in times if t is not None), default=None)

    def default_storefront(self) -> str:
        cands = self.select_candidates()
        if cands:
            return cands[0]["storefront"]
        for acc in self.list_accounts():
            if acc["storefront"]:
                return acc["storefront"]
        return "US"

    def subscription_storefronts(self) -> list[str]:
        """Return deduplicated storefronts of enabled, ready accounts ordered by (priority, id).

        Unaffected by daily quota or cooldowns so automatic multi-region subscription syncing stays stable.
        Falls back to ['US'] when no enabled, logged-in account has a storefront.
        """
        return self._ready_storefronts() or ["US"]

    def record_success(self, account_id: str) -> None:
        now = int(time.time())
        today = _today_str()
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT daily_used, daily_reset_date FROM accounts WHERE id = ?", (account_id,)
            ).fetchone()
            if not row:
                return
            used = (int(row["daily_used"] or 0) + 1) if str(row["daily_reset_date"] or "") == today else 1
            conn.execute(
                "UPDATE accounts SET daily_used = ?, daily_reset_date = ?, consecutive_errors = 0, last_error = '', updated_at = ? "
                "WHERE id = ?",
                (used, today, now, account_id),
            )

    def record_failure(self, account_id: str, error_msg: str, *, rate_limited: bool = False) -> None:
        now = int(time.time())
        with self.db.write() as conn:
            row = conn.execute(
                "SELECT consecutive_errors FROM accounts WHERE id = ?", (account_id,)
            ).fetchone()
            if not row:
                return
            errs = int(row["consecutive_errors"] or 0) + 1
            cooldown_secs = 0
            if rate_limited:
                cooldown_secs = 300 if errs <= 1 else (900 if errs == 2 else 3600)
            elif errs >= 3:
                cooldown_secs = 300 if errs == 3 else 900
            cooldown_until = (now + cooldown_secs) if cooldown_secs > 0 else 0
            conn.execute(
                "UPDATE accounts SET consecutive_errors = ?, cooldown_until = MAX(cooldown_until, ?), last_error = ?, updated_at = ? "
                "WHERE id = ?",
                (errs, cooldown_until, (error_msg or "")[:300], now, account_id),
            )
