"""Provider circuit breaking and conservative daily request-budget controls."""
from __future__ import annotations

import math
import threading
import time
from datetime import datetime, timedelta, timezone


class CircuitOpenError(RuntimeError):
    def __init__(self, retry_after_seconds: int):
        self.retry_after_seconds = max(1, int(retry_after_seconds))
        super().__init__("Provider circuit is open")


class ProviderCircuitBreaker:
    """Closed -> open -> single-probe half-open state machine."""

    def __init__(self, failure_threshold: int = 5, recovery_seconds: float = 30.0, clock=time.monotonic):
        if isinstance(failure_threshold, bool) or int(failure_threshold) < 1:
            raise ValueError("failure_threshold must be a positive integer")
        if isinstance(recovery_seconds, bool) or not math.isfinite(float(recovery_seconds)) or recovery_seconds <= 0:
            raise ValueError("recovery_seconds must be positive and finite")
        self.failure_threshold = int(failure_threshold)
        self.recovery_seconds = float(recovery_seconds)
        self._clock = clock
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with getattr(self, "_lock", threading.Lock()):
            self._state = "closed"
            self._failures = 0
            self._opened_until = 0.0
            self._probe_in_flight = False

    def before_call(self) -> None:
        now = self._clock()
        with self._lock:
            if self._state == "open":
                if now < self._opened_until:
                    raise CircuitOpenError(math.ceil(self._opened_until - now))
                self._state = "half_open"
                self._probe_in_flight = False
            if self._state == "half_open":
                if self._probe_in_flight:
                    raise CircuitOpenError(1)
                self._probe_in_flight = True

    def record_success(self) -> None:
        with self._lock:
            self._state = "closed"
            self._failures = 0
            self._opened_until = 0.0
            self._probe_in_flight = False

    def record_failure(self) -> None:
        now = self._clock()
        with self._lock:
            self._failures += 1
            if self._state == "half_open" or self._failures >= self.failure_threshold:
                self._state = "open"
                self._opened_until = now + self.recovery_seconds
                self._probe_in_flight = False

    def cancel_probe(self) -> None:
        with self._lock:
            if self._state == "half_open":
                self._probe_in_flight = False

    def snapshot(self) -> dict:
        with self._lock:
            retry_after = max(0, math.ceil(self._opened_until - self._clock())) if self._state == "open" else 0
            return {
                "state": self._state,
                "consecutive_failures": self._failures,
                "retry_after_seconds": retry_after,
                "failure_threshold": self.failure_threshold,
                "recovery_seconds": self.recovery_seconds,
            }


class DailyCallLimitExceeded(RuntimeError):
    def __init__(self, used: int, limit: int, retry_after_seconds: int):
        self.used = used
        self.limit = limit
        self.retry_after_seconds = max(1, int(retry_after_seconds))
        super().__init__("Daily AI call budget exhausted")


class DailyAiCallBudget:
    """Counts actual upstream attempts by UTC day; limit=0 keeps tracking without blocking."""

    def __init__(self, clock=time.time):
        self._clock = clock
        self._lock = threading.Lock()
        self._day = None
        self._calls = 0

    def reset(self) -> None:
        with self._lock:
            self._day = None
            self._calls = 0

    def _current_day(self):
        now = float(self._clock())
        current = datetime.fromtimestamp(now, timezone.utc)
        next_midnight = datetime.combine(current.date() + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
        return current.date().isoformat(), max(1, math.ceil(next_midnight.timestamp() - now))

    def acquire(self, limit: int = 0) -> dict:
        if isinstance(limit, bool) or int(limit) < 0:
            raise ValueError("daily AI call limit must be a non-negative integer")
        day, retry_after = self._current_day()
        with self._lock:
            if self._day != day:
                self._day, self._calls = day, 0
            if limit and self._calls >= int(limit):
                raise DailyCallLimitExceeded(self._calls, int(limit), retry_after)
            self._calls += 1
            return {"utc_day": self._day, "calls": self._calls, "limit": int(limit)}

    def snapshot(self, limit: int = 0) -> dict:
        day, retry_after = self._current_day()
        with self._lock:
            if self._day != day:
                return {"utc_day": day, "calls": 0, "limit": int(limit), "remaining": None if not limit else int(limit)}
            return {
                "utc_day": self._day,
                "calls": self._calls,
                "limit": int(limit),
                "remaining": None if not limit else max(0, int(limit) - self._calls),
                "reset_in_seconds": retry_after,
            }
