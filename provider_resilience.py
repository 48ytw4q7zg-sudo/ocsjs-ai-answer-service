"""Provider circuit breaking and persistent UTC daily request-budget controls."""
from __future__ import annotations

import math
import os
import sqlite3
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path


class CircuitOpenError(RuntimeError):
    def __init__(self, retry_after_seconds: int):
        self.retry_after_seconds = max(1, int(retry_after_seconds))
        super().__init__("Provider circuit is open")


class ProviderCircuitBreaker:
    """Closed -> open -> single-probe half-open state machine.

    Each admitted call receives a generation-scoped permit. A late response from
    an older generation cannot close or re-open a circuit after a newer state
    transition has already taken place.
    """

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
        self._generation = 0
        self._half_open_token = None
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._generation += 1
            self._state = "closed"
            self._failures = 0
            self._opened_until = 0.0
            self._probe_in_flight = False
            self._half_open_token = None

    def _open_locked(self, now: float) -> None:
        self._state = "open"
        self._opened_until = now + self.recovery_seconds
        self._probe_in_flight = False
        self._half_open_token = None
        # Invalidate every closed-state request that is still in flight.
        self._generation += 1

    def before_call(self):
        now = self._clock()
        with self._lock:
            if self._state == "open":
                if now < self._opened_until:
                    raise CircuitOpenError(math.ceil(self._opened_until - now))
                self._state = "half_open"
                self._probe_in_flight = False
                self._half_open_token = None
                self._generation += 1
            if self._state == "half_open":
                if self._probe_in_flight:
                    raise CircuitOpenError(1)
                token = uuid.uuid4().hex
                self._probe_in_flight = True
                self._half_open_token = token
                return (self._generation, "half_open", token)
            return (self._generation, "closed", uuid.uuid4().hex)

    @staticmethod
    def _unpack_permit(permit):
        try:
            generation, kind, token = permit
        except (TypeError, ValueError):
            raise ValueError("invalid provider circuit permit") from None
        if (isinstance(generation, bool) or not isinstance(generation, int)
                or kind not in ("closed", "half_open") or not isinstance(token, str) or not token):
            raise ValueError("invalid provider circuit permit")
        return generation, kind, token

    def record_success(self, permit=None) -> None:
        with self._lock:
            # Retain the legacy no-permit interface for external callers. Runtime
            # requests always pass the permit returned by before_call().
            if permit is None:
                self._state = "closed"
                self._failures = 0
                self._opened_until = 0.0
                self._probe_in_flight = False
                self._half_open_token = None
                self._generation += 1
                return
            generation, kind, token = self._unpack_permit(permit)
            if generation != self._generation:
                return
            if kind == "closed":
                if self._state == "closed":
                    self._failures = 0
                return
            if self._state == "half_open" and self._probe_in_flight and token == self._half_open_token:
                self._state = "closed"
                self._failures = 0
                self._opened_until = 0.0
                self._probe_in_flight = False
                self._half_open_token = None
                self._generation += 1

    def record_failure(self, permit=None) -> None:
        now = self._clock()
        with self._lock:
            if permit is None:
                self._failures += 1
                if self._state == "half_open" or self._failures >= self.failure_threshold:
                    self._open_locked(now)
                return
            generation, kind, token = self._unpack_permit(permit)
            if generation != self._generation:
                return
            if kind == "closed":
                if self._state != "closed":
                    return
                self._failures += 1
                if self._failures >= self.failure_threshold:
                    self._open_locked(now)
                return
            if self._state == "half_open" and self._probe_in_flight and token == self._half_open_token:
                self._failures += 1
                self._open_locked(now)

    def cancel_probe(self, permit=None) -> None:
        with self._lock:
            if permit is None:
                if self._state == "half_open":
                    self._probe_in_flight = False
                    self._half_open_token = None
                return
            generation, kind, token = self._unpack_permit(permit)
            if (generation == self._generation and kind == "half_open"
                    and self._state == "half_open" and self._probe_in_flight
                    and token == self._half_open_token):
                self._probe_in_flight = False
                self._half_open_token = None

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

        if self._db_path is None or limit == 0:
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
        if self._db_path is not None and limit > 0:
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


class PersistentRequestCoordinator:
    """Cross-process single-flight coordination backed by a shared SQLite file.

    Only request hashes and validated answers are stored. A completed flight is
    retained only while already-registered waiters consume it; new requests can
    immediately become a new leader. Expired leader leases fail closed and let a
    later request take over after a crashed worker.
    """

    def __init__(self, db_path, clock=time.time, poll_interval: float = 0.05):
        self._db_path = Path(db_path).expanduser().resolve()
        self._clock = clock
        self._poll_interval = max(0.01, float(poll_interval))
        self._init_lock = threading.Lock()
        self._db_ready = False

    def _connect(self):
        self._ensure_database()
        connection = sqlite3.connect(str(self._db_path), timeout=15.0, isolation_level=None)
        connection.execute("PRAGMA busy_timeout=15000")
        return connection

    def _ensure_database(self):
        if self._db_ready:
            return
        with self._init_lock:
            if self._db_ready:
                return
            self._db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            connection = sqlite3.connect(str(self._db_path), timeout=15.0, isolation_level=None)
            try:
                connection.execute("PRAGMA busy_timeout=15000")
                connection.execute("PRAGMA journal_mode=WAL")
                connection.execute("PRAGMA synchronous=FULL")
                connection.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS request_flights (
                        token TEXT PRIMARY KEY,
                        request_key TEXT NOT NULL,
                        state TEXT NOT NULL CHECK(state IN ('running', 'complete', 'failed')),
                        answer TEXT,
                        waiter_count INTEGER NOT NULL DEFAULT 0 CHECK(waiter_count >= 0),
                        lease_until REAL NOT NULL,
                        created_at REAL NOT NULL,
                        completed_at REAL
                    );
                    CREATE INDEX IF NOT EXISTS idx_request_flights_key
                        ON request_flights(request_key, created_at);
                    CREATE TABLE IF NOT EXISTS active_request_flights (
                        request_key TEXT PRIMARY KEY,
                        token TEXT NOT NULL UNIQUE,
                        FOREIGN KEY(token) REFERENCES request_flights(token) ON DELETE CASCADE
                    );
                    CREATE TABLE IF NOT EXISTS provider_slots (
                        token TEXT PRIMARY KEY,
                        acquired_at REAL NOT NULL,
                        lease_until REAL NOT NULL
                    );
                    """
                )
                columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(request_flights)").fetchall()
                }
                if "completed_at" not in columns:
                    connection.execute("ALTER TABLE request_flights ADD COLUMN completed_at REAL")
                try:
                    os.chmod(self._db_path, 0o600)
                except OSError:
                    pass
                self._db_ready = True
            finally:
                connection.close()

    def claim(self, request_key: str, lease_seconds: float = 300.0) -> dict:
        if not isinstance(request_key, str) or not request_key:
            raise ValueError("request_key must be a non-empty string")
        if (isinstance(lease_seconds, bool) or not isinstance(lease_seconds, (int, float))
                or not math.isfinite(float(lease_seconds)) or lease_seconds <= 0):
            raise ValueError("lease_seconds must be positive and finite")
        now = float(self._clock())
        token = uuid.uuid4().hex
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            # A worker may disappear without running Flask teardown. Expired
            # leases become failed flights; existing waiters can then exit.
            connection.execute(
                "UPDATE request_flights SET state='failed', answer=NULL "
                "WHERE state='running' AND lease_until <= ?", (now,)
            )
            connection.execute(
                "DELETE FROM active_request_flights WHERE token IN "
                "(SELECT token FROM request_flights WHERE state <> 'running')"
            )
            connection.execute(
                "DELETE FROM request_flights WHERE state <> 'running' AND created_at < ?",
                (now - 600.0,)
            )
            active = connection.execute(
                """
                SELECT f.token
                FROM active_request_flights a
                JOIN request_flights f ON f.token = a.token
                WHERE a.request_key = ? AND f.state = 'running' AND f.lease_until > ?
                """,
                (request_key, now),
            ).fetchone()
            if active:
                existing_token = active[0]
                connection.execute(
                    "UPDATE request_flights SET waiter_count=waiter_count+1 WHERE token=?",
                    (existing_token,),
                )
                connection.commit()
                return {"owner": False, "token": existing_token}
            # A tiny completed-flight handoff closes the cache-miss/teardown race
            # across processes without becoming a durable answer cache.
            completed = connection.execute(
                """
                SELECT token FROM request_flights
                WHERE request_key = ? AND state = 'complete' AND completed_at >= ?
                ORDER BY completed_at DESC LIMIT 1
                """,
                (request_key, now - 5.0),
            ).fetchone()
            if completed:
                existing_token = completed[0]
                connection.execute(
                    "UPDATE request_flights SET waiter_count=waiter_count+1 WHERE token=?",
                    (existing_token,),
                )
                connection.commit()
                return {"owner": False, "token": existing_token}
            connection.execute(
                """
                INSERT INTO request_flights
                    (token, request_key, state, answer, waiter_count, lease_until, created_at)
                VALUES (?, ?, 'running', NULL, 0, ?, ?)
                """,
                (token, request_key, now + float(lease_seconds), now),
            )
            connection.execute(
                "INSERT INTO active_request_flights(request_key, token) VALUES (?, ?)",
                (request_key, token),
            )
            connection.commit()
            return {"owner": True, "token": token}
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def _consume_waiter(self, connection, token: str):
        row = connection.execute(
            "SELECT waiter_count FROM request_flights WHERE token=?", (token,)
        ).fetchone()
        if row is None:
            return
        remaining = max(0, int(row[0]) - 1)
        if remaining == 0:
            connection.execute("DELETE FROM request_flights WHERE token=?", (token,))
        else:
            connection.execute(
                "UPDATE request_flights SET waiter_count=? WHERE token=?", (remaining, token)
            )

    def wait(self, token: str, timeout: float = 120.0):
        if not isinstance(timeout, (int, float)) or timeout < 0 or not math.isfinite(float(timeout)):
            raise ValueError("timeout must be non-negative and finite")
        deadline = time.monotonic() + float(timeout)
        while True:
            connection = self._connect()
            try:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT state, answer, lease_until FROM request_flights WHERE token=?", (token,)
                ).fetchone()
                if row is None:
                    connection.commit()
                    return None
                state, answer, lease_until = row
                now = float(self._clock())
                if state == "running" and float(lease_until) <= now:
                    # A follower must recover even when no third request arrives
                    # to call claim(). Otherwise a crashed leader strands all
                    # existing followers until their much longer HTTP timeout.
                    connection.execute(
                        "UPDATE request_flights SET state='failed', answer=NULL "
                        "WHERE token=? AND state='running' AND lease_until <= ?",
                        (token, now),
                    )
                    connection.execute(
                        "DELETE FROM active_request_flights WHERE token=?", (token,)
                    )
                    state, answer = "failed", None
                if state != "running":
                    self._consume_waiter(connection, token)
                    connection.commit()
                    return answer if state == "complete" else None
                connection.commit()
            except Exception:
                if connection.in_transaction:
                    connection.rollback()
                raise
            finally:
                connection.close()
            if time.monotonic() >= deadline:
                self.cancel_waiter(token)
                return None
            time.sleep(min(self._poll_interval, max(0.0, deadline - time.monotonic())))

    def cancel_waiter(self, token: str):
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            self._consume_waiter(connection, token)
            connection.commit()
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def complete(self, token: str, answer: str):
        if not isinstance(answer, str) or not answer:
            raise ValueError("answer must be a non-empty string")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE request_flights SET state='complete', answer=?, completed_at=? "
                "WHERE token=? AND state='running'",
                (answer, float(self._clock()), token)
            )
            connection.execute("DELETE FROM active_request_flights WHERE token=?", (token,))
            row = connection.execute(
                "SELECT waiter_count FROM request_flights WHERE token=?", (token,)
            ).fetchone()
            # Keep a zero-waiter completion briefly for a request that missed
            # the cache just before this leader finished in another worker.
            connection.commit()
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def fail(self, token: str):
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "UPDATE request_flights SET state='failed', answer=NULL "
                "WHERE token=? AND state='running'", (token,)
            )
            connection.execute("DELETE FROM active_request_flights WHERE token=?", (token,))
            row = connection.execute(
                "SELECT waiter_count FROM request_flights WHERE token=?", (token,)
            ).fetchone()
            if row is not None and int(row[0]) == 0:
                connection.execute("DELETE FROM request_flights WHERE token=?", (token,))
            connection.commit()
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()


    def acquire_provider_slot(self, limit: int, lease_seconds: float = 300.0):
        """Acquire one deployment-wide Provider slot, or return None when full."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("provider slot limit must be a positive integer")
        if (isinstance(lease_seconds, bool) or not isinstance(lease_seconds, (int, float))
                or not math.isfinite(float(lease_seconds)) or lease_seconds <= 0):
            raise ValueError("lease_seconds must be positive and finite")
        now = float(self._clock())
        token = uuid.uuid4().hex
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            # Expire permits left behind by a worker that was killed abruptly.
            connection.execute("DELETE FROM provider_slots WHERE lease_until <= ?", (now,))
            count = connection.execute("SELECT COUNT(*) FROM provider_slots").fetchone()[0]
            if int(count) >= limit:
                connection.commit()
                return None
            connection.execute(
                "INSERT INTO provider_slots(token, acquired_at, lease_until) VALUES (?, ?, ?)",
                (token, now, now + float(lease_seconds)),
            )
            connection.commit()
            return token
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def release_provider_slot(self, token: str):
        """Idempotently release a deployment-wide Provider slot."""
        connection = self._connect()
        try:
            connection.execute("DELETE FROM provider_slots WHERE token=?", (token,))
        finally:
            connection.close()
