"""Provider circuit breaking and persistent UTC daily request-budget controls."""
from __future__ import annotations

import math
import os
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


class CircuitOpenError(RuntimeError):
    def __init__(self, retry_after_seconds: int):
        self.retry_after_seconds = max(1, int(retry_after_seconds))
        super().__init__("Provider circuit is open")


class ProviderCircuitBreaker:
    """Closed -> open -> single-probe half-open state machine."""

    def __init__(self, failure_threshold: int = 5, recovery_seconds: float = 30.0, clock=time.monotonic):
        if isinstance(failure_threshold, bool) or not isinstance(failure_threshold, int) or failure_threshold < 1:
            raise ValueError("failure_threshold must be a positive integer")
        if (isinstance(recovery_seconds, bool)
                or not isinstance(recovery_seconds, (int, float))
                or not math.isfinite(float(recovery_seconds))
                or recovery_seconds <= 0):
            raise ValueError("recovery_seconds must be positive and finite")
        self.failure_threshold = failure_threshold
        self.recovery_seconds = float(recovery_seconds)
        self._clock = clock
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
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


def _validate_non_negative_integer(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer")
    return value


class DailyAiCallBudget:
    """Counts upstream attempts by UTC day.

    Supplying db_path makes the counter durable and safe across threads/processes:
    BEGIN IMMEDIATE serializes each read-check-increment transaction. A storage
    error is intentionally propagated so callers fail closed before spending.
    Without db_path, the lightweight in-memory mode remains available for tests.
    """

    def __init__(self, clock=time.time, db_path=None):
        self._clock = clock
        self._lock = threading.Lock()
        self._day = None
        self._calls = 0
        self._db_path = Path(db_path).expanduser().resolve() if db_path is not None else None
        self._db_ready = False

    def reset(self) -> None:
        """Reset only an in-memory test counter; durable quotas cannot be cleared implicitly."""
        if self._db_path is not None:
            raise RuntimeError("A persistent daily AI budget cannot be reset through the runtime API")
        with self._lock:
            self._day = None
            self._calls = 0

    def _current_day(self):
        now = float(self._clock())
        current = datetime.fromtimestamp(now, timezone.utc)
        next_midnight = datetime.combine(current.date() + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc)
        return current.date().isoformat(), max(1, math.ceil(next_midnight.timestamp() - now))

    def _ensure_database(self) -> None:
        if self._db_path is None or self._db_ready:
            return
        with self._lock:
            if self._db_ready:
                return
            self._db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            connection = sqlite3.connect(str(self._db_path), timeout=15.0, isolation_level=None)
            try:
                connection.execute("PRAGMA busy_timeout=15000")
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("PRAGMA synchronous=FULL")
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS daily_ai_calls (
                        utc_day TEXT PRIMARY KEY,
                        calls INTEGER NOT NULL CHECK(calls >= 0),
                        updated_at REAL NOT NULL
                    )
                    """
                )
                try:
                    os.chmod(self._db_path, 0o600)
                except OSError:
                    # Windows ACLs, not POSIX mode bits, control access on Windows.
                    pass
                self._db_ready = True
            finally:
                connection.close()

    def _persistent_count(self, day: str) -> int:
        self._ensure_database()
        connection = sqlite3.connect(str(self._db_path), timeout=15.0, isolation_level=None)
        try:
            connection.execute("PRAGMA busy_timeout=15000")
            row = connection.execute(
                "SELECT calls FROM daily_ai_calls WHERE utc_day = ?", (day,)
            ).fetchone()
            return int(row[0]) if row else 0
        finally:
            connection.close()

    def acquire(self, limit: int = 0) -> dict:
        limit = _validate_non_negative_integer(limit, "daily AI call limit")
        day, retry_after = self._current_day()

        if self._db_path is None:
            with self._lock:
                if self._day != day:
                    self._day, self._calls = day, 0
                if limit and self._calls >= limit:
                    raise DailyCallLimitExceeded(self._calls, limit, retry_after)
                self._calls += 1
                return {"utc_day": self._day, "calls": self._calls, "limit": limit}

        self._ensure_database()
        # SQLite's write transaction protects the limit check and increment
        # across multiple Gunicorn workers, not just threads in this process.
        connection = sqlite3.connect(str(self._db_path), timeout=15.0, isolation_level=None)
        try:
            connection.execute("PRAGMA busy_timeout=15000")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT calls FROM daily_ai_calls WHERE utc_day = ?", (day,)
            ).fetchone()
            used = int(row[0]) if row else 0
            if limit and used >= limit:
                connection.rollback()
                raise DailyCallLimitExceeded(used, limit, retry_after)
            new_count = used + 1
            connection.execute(
                """
                INSERT INTO daily_ai_calls (utc_day, calls, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(utc_day) DO UPDATE SET
                    calls = excluded.calls,
                    updated_at = excluded.updated_at
                """,
                (day, new_count, float(self._clock())),
            )
            cutoff = (date.fromisoformat(day) - timedelta(days=400)).isoformat()
            connection.execute("DELETE FROM daily_ai_calls WHERE utc_day < ?", (cutoff,))
            connection.commit()
            return {"utc_day": day, "calls": new_count, "limit": limit}
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def snapshot(self, limit: int = 0) -> dict:
        limit = _validate_non_negative_integer(limit, "daily AI call limit")
        day, retry_after = self._current_day()
        if self._db_path is not None:
            calls = self._persistent_count(day)
        else:
            with self._lock:
                calls = self._calls if self._day == day else 0
        return {
            "utc_day": day,
            "calls": calls,
            "limit": limit,
            "remaining": None if not limit else max(0, limit - calls),
            "reset_in_seconds": retry_after,
        }
