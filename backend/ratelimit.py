"""In-memory, thread-safe, bounded brute-force rate limiter for web and Subsonic auth."""

from __future__ import annotations

import math
import threading
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from typing import Callable

from fastapi import Request

# Web auth (login + current-password verification on /api/auth/me and /api/me/subsonic):
# 5 failures within 5 minutes trigger a 5-minute lockout (~1 attempt/min ceiling; tolerant of human typos).
WEB_MAX_FAILURES = 5
WEB_WINDOW_SECS = 300
WEB_LOCKOUT_SECS = 300

# Subsonic /rest/* auth:
# Players often issue several concurrent requests on startup/resume with a stale password right after a password change.
# 10 failures within 60 seconds trigger a short 60-second lockout so the user can update the player and recover quickly.
SUBSONIC_MAX_FAILURES = 10
SUBSONIC_WINDOW_SECS = 60
SUBSONIC_LOCKOUT_SECS = 60

# Bounded in-memory table size to prevent unbounded memory growth under distributed IP/username floods.
MAX_ENTRIES = 10_000


@dataclass(frozen=True)
class RateLimitPolicy:
    max_failures: int
    window_secs: int
    lockout_secs: int
    clear_on_success: bool = True


DEFAULT_POLICIES: dict[str, RateLimitPolicy] = {
    "web": RateLimitPolicy(
        max_failures=WEB_MAX_FAILURES,
        window_secs=WEB_WINDOW_SECS,
        lockout_secs=WEB_LOCKOUT_SECS,
        clear_on_success=True,
    ),
    # Subsonic players continuously send valid requests while playing; under Docker bridge / reverse proxy
    # all devices share one peer IP, so clearing failures on success would let an attacker guess passwords
    # indefinitely alongside active playback. Subsonic failures therefore expire only via the sliding window.
    "subsonic": RateLimitPolicy(
        max_failures=SUBSONIC_MAX_FAILURES,
        window_secs=SUBSONIC_WINDOW_SECS,
        lockout_secs=SUBSONIC_LOCKOUT_SECS,
        clear_on_success=False,
    ),
}


@dataclass
class _Bucket:
    failures: deque[float] = field(default_factory=deque)
    locked_until: float = 0.0
    last_seen: float = 0.0


def client_ip(request: Request) -> str:
    """Return the direct peer IP; X-Forwarded-For / X-Real-IP are intentionally ignored because clients can spoof them."""
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def format_wait_zh(seconds: int) -> str:
    """Format a lockout countdown in concise Chinese, e.g. '5 分钟', '4 分 30 秒', '45 秒'."""
    secs = max(1, int(seconds))
    mins, rem = divmod(secs, 60)
    if mins and rem:
        return f"{mins} 分 {rem} 秒"
    if mins:
        return f"{mins} 分钟"
    return f"{secs} 秒"


class AuthRateLimiter:
    """Thread-safe bounded in-memory rate limiter keyed by (scope, ip, username)."""

    def __init__(
        self,
        policies: dict[str, RateLimitPolicy] | None = None,
        *,
        max_entries: int = MAX_ENTRIES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._policies = dict(policies or DEFAULT_POLICIES)
        self._max_entries = max(1, int(max_entries))
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets: OrderedDict[tuple[str, str, str], _Bucket] = OrderedDict()

    @staticmethod
    def _key(scope: str, ip: str, username: str) -> tuple[str, str, str]:
        return (scope, (ip or "unknown").strip() or "unknown", (username or "").strip().lower())

    def _policy(self, scope: str) -> RateLimitPolicy:
        return self._policies[scope]

    def _is_expired(self, scope: str, bucket: _Bucket, now: float) -> bool:
        if bucket.locked_until > now:
            return False
        policy = self._policy(scope)
        return (now - bucket.last_seen) >= max(policy.window_secs, policy.lockout_secs)

    def _prune_expired_locked(self, now: float) -> None:
        stale_keys = [k for k, b in self._buckets.items() if self._is_expired(k[0], b, now)]
        for k in stale_keys:
            self._buckets.pop(k, None)

    def _ensure_capacity_locked(self, now: float) -> None:
        if len(self._buckets) < self._max_entries:
            return
        self._prune_expired_locked(now)
        while len(self._buckets) >= self._max_entries:
            # Prefer evicting the oldest unlocked entry so flooding random usernames cannot evict active lockouts.
            victim = next((k for k, b in self._buckets.items() if b.locked_until <= now), None)
            if victim is None:
                victim = min(self._buckets, key=lambda k: self._buckets[k].locked_until)
            self._buckets.pop(victim, None)

    def check(self, scope: str, ip: str, username: str) -> int:
        """Return remaining lockout seconds (>0) if locked, or 0 if the attempt is allowed."""
        key = self._key(scope, ip, username)
        now = self._clock()
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                return 0
            if bucket.locked_until > now:
                bucket.last_seen = now
                self._buckets.move_to_end(key)
                return max(1, math.ceil(bucket.locked_until - now))
            if bucket.locked_until > 0:
                # Lockout has expired; clean up immediately so fresh attempts start clean.
                self._buckets.pop(key, None)
            return 0

    def record_failure(self, scope: str, ip: str, username: str) -> int:
        """Record a failed auth attempt. Returns lockout duration (>0) if this failure triggered a lockout."""
        policy = self._policy(scope)
        key = self._key(scope, ip, username)
        now = self._clock()
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                self._ensure_capacity_locked(now)
                bucket = _Bucket()
                self._buckets[key] = bucket
            else:
                self._buckets.move_to_end(key)

            bucket.last_seen = now
            if bucket.locked_until > now:
                return max(1, math.ceil(bucket.locked_until - now))
            if bucket.locked_until > 0:
                bucket.locked_until = 0.0
                bucket.failures.clear()

            cutoff = now - policy.window_secs
            while bucket.failures and bucket.failures[0] <= cutoff:
                bucket.failures.popleft()
            bucket.failures.append(now)

            if len(bucket.failures) >= policy.max_failures:
                bucket.locked_until = now + policy.lockout_secs
                bucket.failures.clear()
                return policy.lockout_secs
            return 0

    def record_success(self, scope: str, ip: str, username: str) -> None:
        """Clear accumulated failures after a valid authentication when the scope policy allows it."""
        if not self._policy(scope).clear_on_success:
            return
        key = self._key(scope, ip, username)
        with self._lock:
            self._buckets.pop(key, None)
