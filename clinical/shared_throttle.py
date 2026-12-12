"""
clinical/shared_throttle.py
───────────────────────────
QA audit BE-008: login and credential throttling that holds ACROSS WORKERS AND INSTANCES.

The throttle in `auth_endpoints._InProcessLoginThrottle` counts in one process. Two uvicorn workers are two counters, N replicas are N counters (every
limit multiplied by N), and a restart clears them. This module puts a SHARED counter behind it, in the database every instance already uses (migration
0032: one table, one atomic SECURITY DEFINER function, EXECUTE granted to `clinical_auth` and `clinical_platform` only). No new service, no new dependency.

HOW A REQUEST IS COUNTED (two layers, in this order)

  1. The in-process counter, with the same limit. It is cheap, needs no connection, and refuses a flood from one source without touching the database
     (so an unauthenticated caller cannot turn the throttle into a database load). One worker alone can therefore never admit more than the limit.
  2. The shared counter: ONE statement, `rate_limit_hit(scope, key_hash, window, limit)`. The database clock picks the window (workers' clocks need not
     agree), the row lock decides who gets the last slot (concurrent callers cannot all take it), and a REFUSED attempt is not counted (hammering a refused
     key does not extend its lock-out). The refusal carries the real seconds until the window ends, which becomes `Retry-After`.

WHAT THE KEY IS. The same key as before (the attributed source address, or the account for the password routes), hashed with the scope before it leaves
the process. Nothing readable is stored. An IPv4 address is still recoverable from its hash by enumeration, so call it pseudonymised, not anonymous; rows
live for at most two windows.

WHEN THE SHARED STORE IS UNAVAILABLE (a decision, written down, and configurable):
  `CLINICAL_THROTTLE_ON_STORE_FAILURE=local` (the default). The in-process layer keeps protecting that worker at the old per-process level and the
     failure is logged ONCE per outage (no DSN, no key). Login itself needs the same database, so this mostly covers a degraded database, a missing grant or
     an un-migrated schema; failing CLOSED there would let an auxiliary counter take the clinicians' sign-in down, which is an availability attack on a
     clinical system, so it is not the default.
  `=deny` refuses with 429 until the store answers again. For an operator who prefers to lose availability over losing the shared limit.
  After a failure the store is not retried for `CLINICAL_THROTTLE_RETRY_SECONDS` (default 5), so an outage costs one short connect attempt per interval and
  per worker, not one per request; the first success afterwards ends the outage.

SELECTING THE BACKEND. `CLINICAL_THROTTLE_BACKEND`:
  `auto` (default)  the database when the process runs on its role credentials (the production arrangement); in-process when
                    `CLINICAL_TENANT_MODE=legacy` (the legacy single-DSN arrangement used by the test suite and by nothing in production).
  `database`        the database; a process without its role DSN falls back (or denies) per the failure rule above.
  `memory`          the in-process counter only: the pre-0032 behaviour, per worker.
Any other value refuses to start, naming the variable.

WHAT IS NOT CHANGED. The per-account lockout (5 failures, 30 minutes) is untouched and sits behind this; this limits attempts, it does not examine
credentials. A fixed window admits up to twice the limit across a window boundary. The trusted-proxy handling that decides the source address is
unchanged (`auth_endpoints._effective_client_host`).
"""
from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
import weakref
from typing import Any, Callable, Optional

from clinical import tenancy

_LOG = logging.getLogger("clinical.shared_throttle")

BACKEND_ENV = "CLINICAL_THROTTLE_BACKEND"
FAILURE_ENV = "CLINICAL_THROTTLE_ON_STORE_FAILURE"
RETRY_ENV = "CLINICAL_THROTTLE_RETRY_SECONDS"
CONNECT_TIMEOUT_SECONDS = 2
STATEMENT_TIMEOUT_MS = 1000

BACKENDS = ("auto", "database", "memory")
FAILURE_MODES = ("local", "deny")


def _choice(name: str, allowed: tuple, default: str) -> str:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw not in allowed:
        raise ValueError(f"{name}={raw!r} is not one of {', '.join(allowed)}; set one of them or unset it to use {default!r}.")
    return raw


def backend_choice() -> str:
    return _choice(BACKEND_ENV, BACKENDS, "auto")


def failure_mode() -> str:
    return _choice(FAILURE_ENV, FAILURE_MODES, "local")


def retry_seconds() -> float:
    raw = os.environ.get(RETRY_ENV, "").strip()
    if not raw:
        return 5.0
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{RETRY_ENV}={raw!r} is not a number of seconds.") from None
    if not (0 <= value <= 3600):
        raise ValueError(f"{RETRY_ENV}={value} must be between 0 and 3600 seconds.")
    return value


def validate_configuration() -> None:
    """Refuse to start on an unreadable setting (never echoes anything but the variable and the offending text)."""
    backend_choice()
    failure_mode()
    retry_seconds()


def key_hash(scope: str, key: str) -> str:
    return hashlib.sha256(f"{scope}|{key}".encode("utf-8")).hexdigest()


class DatabaseCounter:
    """One lazily opened, autocommit connection per process (reopened after a fork or an error), used only to call `rate_limit_hit`."""

    def __init__(self, role: str) -> None:
        self._role = role
        self._lock = threading.Lock()
        self._conn: Any = None
        self._pid = os.getpid()

    def dsn(self) -> Optional[str]:
        return tenancy.dsn_for(self._role)

    def _connect(self) -> Any:
        import psycopg

        dsn = self.dsn()
        if not dsn:
            raise RuntimeError("no DSN configured for the throttle's role")
        return psycopg.connect(dsn, autocommit=True, connect_timeout=CONNECT_TIMEOUT_SECONDS,
                               options=f"-c statement_timeout={STATEMENT_TIMEOUT_MS}")

    def hit(self, scope: str, hashed: str, window_seconds: int, max_attempts: int) -> int:
        """0 = admitted, n > 0 = refused for n more seconds. Raises on any store problem (the caller applies the failure rule)."""
        with self._lock:
            if self._conn is not None and (self._pid != os.getpid() or getattr(self._conn, "closed", True)):
                self._conn = None
            if self._conn is None:
                self._conn = self._connect()
                self._pid = os.getpid()
            try:
                row = self._conn.execute(
                    "SELECT public.rate_limit_hit(%s, %s, %s, %s)", (scope, hashed, int(window_seconds), int(max_attempts))
                ).fetchone()
            except Exception:
                try:
                    self._conn.close()
                except Exception:  # noqa: BLE001
                    pass
                self._conn = None
                raise
        return int(row[0])

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:  # noqa: BLE001
                    pass
                self._conn = None


#: every throttle built in this process, so a test harness can start each test from empty counters (nothing in a request path reads it)
_ALL: "weakref.WeakSet[SharedThrottle]" = weakref.WeakSet()


def reset_all() -> None:
    """For tests: clear the in-process layer and the outage state of every throttle."""
    for throttle in list(_ALL):
        throttle.reset()


class SharedThrottle:
    """
    Drop-in for `_InProcessLoginThrottle`: `check(source, now=None)` returns None to admit or the seconds to wait; `reset()` clears the in-process layer.
    `role` is the database role whose DSN the counter uses ('auth' for the tenant process, 'platform' for the operator service).
    """

    def __init__(
        self,
        scope: str,
        local: Any,
        *,
        max_attempts: int,
        window_seconds: int,
        role: str,
        store: Optional[Any] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.scope = scope
        self._local = local
        self._max_attempts = max_attempts
        self._window_seconds = window_seconds
        self._role = role
        self._store = store if store is not None else DatabaseCounter(role)
        self._clock = clock
        self._state_lock = threading.Lock()
        self._down_until = 0.0
        self._in_outage = False
        self.failures = 0  # for tests and for an operator's debugger; not exported anywhere
        _ALL.add(self)

    def _database_wanted(self) -> bool:
        choice = backend_choice()
        if choice == "memory":
            return False
        if choice == "auto" and self._role not in tenancy.PLATFORM_ROLES and tenancy.legacy_requested():
            return False
        return True

    def check(self, source: str, now: Optional[float] = None) -> Optional[int]:
        refused = self._local.check(source, now)
        if refused is not None:
            return refused
        if not self._database_wanted():
            return None
        moment = self._clock()
        with self._state_lock:
            cooling = moment < self._down_until
        if cooling:
            return self._on_outage_request()
        try:
            wait = self._store.hit(self.scope, key_hash(self.scope, source), self._window_seconds, self._max_attempts)
        except Exception as exc:  # noqa: BLE001 -- ANY store problem is an outage; the message may carry connection text, so only the class is logged
            self._record_failure(type(exc).__name__)
            return self._on_outage_request()
        self._record_success()
        return wait if wait > 0 else None

    def _on_outage_request(self) -> Optional[int]:
        if failure_mode() == "deny":
            return max(1, int(retry_seconds()) or 1)
        return None

    def _record_failure(self, kind: str) -> None:
        with self._state_lock:
            self.failures += 1
            self._down_until = self._clock() + retry_seconds()
            first = not self._in_outage
            self._in_outage = True
        if first:
            _LOG.warning(
                "shared login throttle unavailable (%s) for scope %s: %s",
                kind,
                self.scope,
                "refusing" if failure_mode() == "deny" else "continuing with the in-process limit on this worker",
            )

    def _record_success(self) -> None:
        with self._state_lock:
            recovered = self._in_outage
            self._in_outage = False
            self._down_until = 0.0
        if recovered:
            _LOG.warning("shared login throttle recovered for scope %s", self.scope)

    @property
    def degraded(self) -> bool:
        return self._in_outage

    def reset(self) -> None:
        """For tests. Clears the in-process layer and the outage state; the shared rows are the database's (tests clear them as the owner)."""
        self._local.reset()
        with self._state_lock:
            self._down_until = 0.0
            self._in_outage = False
            self.failures = 0
