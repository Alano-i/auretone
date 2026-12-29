"""Process-wide single-threaded rate-limited client for the public iTunes Search API."""

from __future__ import annotations

import heapq
import http.client
import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from backend.apple.amp_client import read_http_body_limited

logger = logging.getLogger(__name__)

ITUNES_SEARCH_URL = "https://itunes.apple.com/search"
ITUNES_MIN_INTERVAL_SECS = 3.1
ITUNES_COOLDOWN_BASE_SECS = 300.0  # 5 minutes
ITUNES_COOLDOWN_MAX_SECS = 3600.0  # 1 hour
ITUNES_MAX_BYTES = 2 * 1024 * 1024
ITUNES_TIMEOUT_SECS = 15.0
ITUNES_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Priority levels (lower number = higher priority)
PRIORITY_INTERACTIVE = 0  # Apple 429 search fallback
PRIORITY_CHART_SINGLE = 1  # Single-song download from charts
PRIORITY_CHART_BATCH = 2  # Multi-song download from charts
PRIORITY_IMPORT = 3  # Background playlist import


class ItunesSearchError(RuntimeError):
    """Transient network or HTTP failure talking to itunes.apple.com/search."""


class ItunesRateLimitedError(ItunesSearchError):
    """Raised when iTunes returned 403/429 or is currently inside its exponential cooldown window."""

    def __init__(self, cooldown_until: float, retry_after: float, status: int = 429) -> None:
        self.cooldown_until = cooldown_until
        self.retry_after = max(1.0, float(retry_after))
        self.status = status
        mins = max(1, int(round(self.retry_after / 60.0)))
        super().__init__(f"iTunes 搜索触发限流（HTTP {status}），冷却约 {mins} 分钟")


class ItunesWaitTimeoutError(ItunesSearchError):
    """Raised when waiting for a rate-limit slot exceeded caller's max_wait budget."""


class ItunesCancelledError(ItunesSearchError):
    """Raised when caller's stop_event was signalled while waiting for a slot."""


def _real_default_http_get(url: str, timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": ITUNES_USER_AGENT,
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = read_http_body_limited(
                resp,
                ITUNES_MAX_BYTES,
                overflow_error=lambda: ItunesSearchError("iTunes 搜索响应超过体积上限"),
            )
            return int(getattr(resp, "status", 200)), raw
    except urllib.error.HTTPError as exc:
        return int(exc.code), b""
    except (OSError, http.client.HTTPException, urllib.error.URLError) as exc:
        raise ItunesSearchError(f"iTunes 搜索请求失败：{type(exc).__name__}") from exc


_default_http_get = _real_default_http_get


class ItunesSearchClient:
    """Single-threaded, priority-queued, globally rate-limited iTunes Search API client."""

    def __init__(
        self,
        *,
        min_interval_secs: float = ITUNES_MIN_INTERVAL_SECS,
        cooldown_base_secs: float = ITUNES_COOLDOWN_BASE_SECS,
        cooldown_max_secs: float = ITUNES_COOLDOWN_MAX_SECS,
        timeout_secs: float = ITUNES_TIMEOUT_SECS,
        clock: Callable[[], float] | None = None,
        http_get: Callable[[str, float], tuple[int, bytes]] | None = None,
    ) -> None:
        self.min_interval_secs = max(0.0, float(min_interval_secs))
        self.cooldown_base_secs = max(1.0, float(cooldown_base_secs))
        self.cooldown_max_secs = max(self.cooldown_base_secs, float(cooldown_max_secs))
        self.timeout_secs = float(timeout_secs)
        self._clock = clock or time.monotonic
        self._http_get = http_get

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._in_flight = False
        self._waiters: list[tuple[int, int]] = []
        self._seq = 0
        self._last_request_at: float | None = None
        self._cooldown_until: float = 0.0
        self._consecutive_429: int = 0

    def cooldown_remaining(self) -> float:
        with self._lock:
            now = self._clock()
            return max(0.0, self._cooldown_until - now)

    def cooldown_until(self) -> float:
        with self._lock:
            return self._cooldown_until

    def reset_state(self) -> None:
        """Reset limiter timestamps and cooldown (for tests)."""
        with self._cond:
            self._last_request_at = None
            self._cooldown_until = 0.0
            self._consecutive_429 = 0
            self._cond.notify_all()

    def _acquire_slot(
        self,
        *,
        priority: int,
        max_wait: float | None,
        stop_event: threading.Event | None,
    ) -> None:
        with self._cond:
            now = self._clock()
            if self._cooldown_until > now:
                raise ItunesRateLimitedError(self._cooldown_until, self._cooldown_until - now)

            self._seq += 1
            ticket = (int(priority), self._seq)
            heapq.heappush(self._waiters, ticket)
            deadline = (now + float(max_wait)) if max_wait is not None else None
            try:
                while True:
                    if stop_event is not None and stop_event.is_set():
                        raise ItunesCancelledError("请求已取消")
                    now = self._clock()
                    if self._cooldown_until > now:
                        raise ItunesRateLimitedError(self._cooldown_until, self._cooldown_until - now)

                    is_my_turn = not self._in_flight and bool(self._waiters) and self._waiters[0] == ticket
                    wait_secs = 0.0
                    if is_my_turn:
                        if self._last_request_at is None:
                            wait_secs = 0.0
                        else:
                            wait_secs = (self._last_request_at + self.min_interval_secs) - now
                        if wait_secs <= 0.0:
                            heapq.heappop(self._waiters)
                            self._in_flight = True
                            return

                    if deadline is not None:
                        budget = deadline - now
                        if budget <= 0.0 or (is_my_turn and wait_secs > budget):
                            raise ItunesWaitTimeoutError("iTunes 搜索排队等待超时")
                        sleep_for = min(wait_secs if is_my_turn and wait_secs > 0 else 0.1, budget, 0.25)
                    else:
                        sleep_for = min(wait_secs if is_my_turn and wait_secs > 0 else 0.1, 0.25)

                    self._cond.wait(timeout=max(0.005, sleep_for))
            except BaseException:
                if ticket in self._waiters:
                    self._waiters.remove(ticket)
                    heapq.heapify(self._waiters)
                self._cond.notify_all()
                raise

    def _release_slot(self, *, status: int | None) -> ItunesRateLimitedError | None:
        err: ItunesRateLimitedError | None = None
        with self._cond:
            now = self._clock()
            self._last_request_at = now
            if status in (403, 429):
                self._consecutive_429 += 1
                duration = min(
                    self.cooldown_max_secs,
                    self.cooldown_base_secs * (2 ** (self._consecutive_429 - 1)),
                )
                self._cooldown_until = now + duration
                logger.warning(
                    "iTunes public search returned HTTP %s (streak=%s); entering %.0fs cooldown",
                    status,
                    self._consecutive_429,
                    duration,
                )
                err = ItunesRateLimitedError(self._cooldown_until, duration, status=status)
            elif status == 200:
                self._consecutive_429 = 0
                self._cooldown_until = 0.0
            self._in_flight = False
            self._cond.notify_all()
        return err

    def search_songs(
        self,
        term: str,
        country: str,
        *,
        limit: int = 25,
        priority: int = PRIORITY_IMPORT,
        max_wait: float | None = None,
        stop_event: threading.Event | None = None,
    ) -> list[dict[str, Any]]:
        """Query itunes.apple.com/search for songs, enforcing global serialization and rate limits."""
        clean_term = (term or "").strip()
        if not clean_term:
            return []
        cc = (country or "US").strip().upper()
        lim = max(1, min(50, int(limit)))
        qs = urllib.parse.urlencode(
            {
                "media": "music",
                "entity": "song",
                "limit": str(lim),
                "country": cc,
                "term": clean_term,
            }
        )
        url = f"{ITUNES_SEARCH_URL}?{qs}"

        self._acquire_slot(priority=priority, max_wait=max_wait, stop_event=stop_event)
        status: int | None = None
        raw = b""
        try:
            req_timeout = self.timeout_secs
            if max_wait is not None:
                req_timeout = min(req_timeout, max(1.0, float(max_wait)))
            fetcher = self._http_get or _default_http_get
            status, raw = fetcher(url, req_timeout)
        finally:
            rl_err = self._release_slot(status=status)
        if rl_err is not None:
            raise rl_err
        if status != 200:
            raise ItunesSearchError(f"iTunes 搜索返回 HTTP {status}")
        try:
            parsed = json.loads(raw.decode("utf-8", "replace"))
        except Exception as exc:
            raise ItunesSearchError("iTunes 搜索响应解析失败") from exc
        results = parsed.get("results") if isinstance(parsed, dict) else None
        if not isinstance(results, list):
            return []
        return [item for item in results if isinstance(item, dict)]


_GLOBAL_ITUNES_LOCK = threading.Lock()
_GLOBAL_ITUNES_CLIENT: ItunesSearchClient | None = None


def get_global_itunes_client() -> ItunesSearchClient:
    """Return the process-wide shared iTunes search client & rate limiter."""
    global _GLOBAL_ITUNES_CLIENT
    if _GLOBAL_ITUNES_CLIENT is None:
        with _GLOBAL_ITUNES_LOCK:
            if _GLOBAL_ITUNES_CLIENT is None:
                _GLOBAL_ITUNES_CLIENT = ItunesSearchClient()
    return _GLOBAL_ITUNES_CLIENT
