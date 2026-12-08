"""In-memory proxy health router with automatic cooldown and LRU selection."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Iterable


@dataclass
class _ProxyStats:
    successes: int = 0
    failures: int = 0
    consecutive_failures: int = 0
    cooldown_until: float = 0.0
    last_used_at: float = 0.0
    last_error: str = ""


class ProxyHealthRouter:
    """Select healthy proxies from PROXY_POOL and cool down failing nodes."""

    def __init__(self, *, clock=time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.RLock()
        self._stats: dict[str, _ProxyStats] = {}

    def _entry(self, proxy: str) -> _ProxyStats:
        entry = self._stats.get(proxy)
        if entry is None:
            entry = _ProxyStats()
            self._stats[proxy] = entry
        return entry

    def pick(self, pool: Iterable[str], *, exclude: Iterable[str] = ()) -> str:
        candidates = [p for p in pool if p]
        if not candidates:
            return ""
        excluded = {p for p in exclude if p}
        now = self._clock()
        with self._lock:
            fresh = [p for p in candidates if p not in excluded]
            search_set = fresh or candidates
            available = [p for p in search_set if self._entry(p).cooldown_until <= now]
            if available:
                chosen = min(
                    available,
                    key=lambda p: (
                        self._entry(p).consecutive_failures,
                        self._entry(p).last_used_at,
                    ),
                )
            else:
                chosen = min(
                    search_set,
                    key=lambda p: (self._entry(p).cooldown_until, self._entry(p).last_used_at),
                )
            self._entry(chosen).last_used_at = now
            return chosen

    def record_success(self, proxy: str) -> None:
        if not proxy:
            return
        with self._lock:
            st = self._entry(proxy)
            st.successes += 1
            st.consecutive_failures = 0
            st.cooldown_until = 0.0
            st.last_error = ""

    def record_failure(self, proxy: str, reason: str = "", *, cooldown_seconds: float | None = None) -> None:
        if not proxy:
            return
        now = self._clock()
        with self._lock:
            st = self._entry(proxy)
            st.failures += 1
            st.consecutive_failures += 1
            st.last_error = str(reason or "")[:160]
            if cooldown_seconds is not None:
                delay = max(15.0, float(cooldown_seconds))
            else:
                delay = min(600.0, 45.0 * (2 ** min(3, st.consecutive_failures - 1)))
            st.cooldown_until = max(st.cooldown_until, now + delay)

    def snapshot(self, pool: Iterable[str]) -> list[dict]:
        now = self._clock()
        out: list[dict] = []
        with self._lock:
            for proxy in pool:
                st = self._entry(proxy)
                rem = max(0, int(round(st.cooldown_until - now)))
                out.append(
                    {
                        "proxy": proxy,
                        "successes": st.successes,
                        "failures": st.failures,
                        "consecutive_failures": st.consecutive_failures,
                        "cooldown_remaining": rem,
                        "healthy": rem == 0,
                        "last_error": st.last_error,
                    }
                )
        return out
