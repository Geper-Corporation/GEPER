"""
clinical/platform_app.py
────────────────────────
THE PLATFORM PLANE'S APPLICATION OBJECT: `clinical.platform_app:app` (hospital onboarding, work package WP2; design docs/review/ONBOARDING_DESIGN.md 2a, 2i).

A SECOND ASGI APP, NOT A SECOND ROUTER ON THE TENANT APP. The tenant API (`clinical.app:app`) connects as `clinical_web` / `clinical_auth` and serves the
hospitals' staff and patients on the hospitals' proxy. This one connects as `clinical_platform` ONLY (`CLINICAL_PLATFORM_DSN`), serves the platform
operators on its own listener (and, in production, its own host name: cookies are per host, not per port, so a shared host name would share cookie jars),
and has NO tenant route. Neither process holds the other's credential, and neither mounts the other's router (a census test reads both route tables). A
compromise of the public tenant listener therefore cannot reach the operator namespace, and the platform process cannot read a tenant row.

  * `/healthz`  liveness: the process is up. Touches nothing.
  * `/readyz`   readiness: the platform DSN is configured and answers, the schema is at the version this code was written for (as the platform role
                sees it), the TOTP key custody is valid and the proxy-trust setting is valid. It needs NO tenant DSN.
  * `/platform/*` the routes of `clinical/platform_endpoints.py`.

Like the tenant app it adds no middleware (AUTH-11: a fail-open layer above a fail-closed one only creates a configuration in which the outer check is
off and looks on) and serves no documentation route unless `CLINICAL_ENABLE_DOCS` is set (the same switch and the same default as the tenant app).
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Callable, Dict, Optional, Tuple

from fastapi import FastAPI
import psycopg.errors
from fastapi.exception_handlers import http_exception_handler, request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from clinical import key_custody as _key_custody
from clinical import tenancy, trusted_proxies
from clinical.conflict_handler import unique_violation_response
from clinical.platform_endpoints import router as platform_router
from clinical.support_link_endpoints import router as support_link_router

_LOG = logging.getLogger("clinical.platform.readyz")

_PROBE_CONNECT_TIMEOUT_SECONDS = 3
_DOCS_ENV = "CLINICAL_ENABLE_DOCS"
_DOCS_ENABLED = os.environ.get(_DOCS_ENV, "").strip().lower() in {"1", "true", "yes"}
_READYZ_CACHE_ENV = "CLINICAL_READYZ_CACHE_SECONDS"
_DEFAULT_READYZ_CACHE_SECONDS = 5.0
_READYZ_MINIMAL_ENV = "CLINICAL_READYZ_MINIMAL"

# A misconfiguration of the reverse-proxy trust list or of the TOTP key custody REFUSES TO START this service (as for the tenant app); `/readyz`
# repeats both checks by name.
trusted_proxies.require_valid_configuration()
from clinical import db_transport as _db_transport  # noqa: E402  (QA audit BE-005)

_db_transport.require_valid_configuration(variables=(tenancy.dsn_env_name("platform"),))
_key_custody.require_valid_configuration()
from clinical import kms as _kms  # noqa: E402  (QA audit BE-002: an optional key-management provider; malformed refuses to start)

_kms.require_valid_configuration()

app = FastAPI(
    title="GEPER Platform API",
    version="1.0.0",
    description="Platform operators: hospital registration, suspension, first-administrator invitation.",
    docs_url="/docs" if _DOCS_ENABLED else None,
    redoc_url="/redoc" if _DOCS_ENABLED else None,
    openapi_url="/openapi.json" if _DOCS_ENABLED else None,
)

app.include_router(platform_router)
# the approved link of a hospital on its own servers (CLINICAL_SUPPORT_TICKETS=link): signed files only, no session, no database
app.include_router(support_link_router)


@app.exception_handler(StarletteHTTPException)
async def _refusal_is_not_cached(request, exc):
    """FastAPI's default refusal answer, plus `Cache-Control: no-store` (a router dependency does not reach an error response); no body change."""
    response = await http_exception_handler(request, exc)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(RequestValidationError)
async def _validation_failure_is_not_cached(request, exc):
    response = await request_validation_exception_handler(request, exc)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(Exception)
async def _unexpected_failure(request, exc) -> JSONResponse:  # noqa: ARG001
    """One shape for an unexpected failure, and nothing more: no exception text, type, SQL or constraint name reaches the client (the exception is
    still re-raised by Starlette, so the server log keeps the traceback)."""
    return JSONResponse(status_code=500, content={"detail": "Internal Server Error"})


@app.exception_handler(psycopg.errors.UniqueViolation)
async def _unique_conflict(request, exc) -> JSONResponse:  # noqa: ARG001
    """BE-021: a unique index the database enforces is a conflict (409, one fixed body, constraint name logged for the operator only), never a 500."""
    return unique_violation_response(exc, no_store=True)


@app.exception_handler(RecursionError)
async def _too_deeply_nested(request, exc) -> JSONResponse:  # noqa: ARG001
    """A request body nested thousands of levels deep exhausts the JSON parser's recursion limit. That is a malformed request (422), not a server fault
    (found by the hostile-input census, `test_onb_platform_hostile_inputs.py`); the answer carries nothing of the input."""
    return JSONResponse(status_code=422, content={"detail": "invalid_request"})


@app.get("/healthz", tags=["health"], summary="Liveness probe")
async def healthz() -> Dict[str, str]:
    """Is this PROCESS alive? Nothing more, and it touches no dependency (a liveness probe that fails when the database is down restarts a healthy
    process in a loop)."""
    return {"status": "alive"}


def _readiness_cache_seconds() -> float:
    raw = os.environ.get(_READYZ_CACHE_ENV, "").strip()
    if not raw:
        return _DEFAULT_READYZ_CACHE_SECONDS
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{_READYZ_CACHE_ENV}={raw!r} is not a number of seconds.") from None
    if not (0 <= value <= 300):
        raise ValueError(f"{_READYZ_CACHE_ENV}={value} must be between 0 and 300 seconds.")
    return value


class _ReadinessCache:
    """One remembered probe outcome per process, single-flight (the lock is held while the probe runs), keyed by the DSN."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._key: object = None
        self._at = 0.0
        self._has_value = False
        self._value: Optional[Tuple[str, str]] = None

    def get(
        self, key: object, ttl_seconds: float, compute: Callable[[], Optional[Tuple[str, str]]]
    ) -> Optional[Tuple[str, str]]:
        if ttl_seconds <= 0:
            return compute()
        with self._lock:
            now = self._clock()
            if self._has_value and self._key == key and 0 <= now - self._at < ttl_seconds:
                return self._value
            value = compute()
            self._key, self._value, self._has_value, self._at = key, value, True, self._clock()
            return value

    def clear(self) -> None:
        with self._lock:
            self._has_value = False
            self._key = None


_READINESS_CACHE = _ReadinessCache()


def _not_ready(reason: str, detail: str) -> JSONResponse:
    if os.environ.get(_READYZ_MINIMAL_ENV, "").strip().lower() in {"1", "true", "yes"}:
        _LOG.warning("platform readiness probe: not ready: %s: %s", reason, detail)
        return JSONResponse(status_code=503, content={"status": "not_ready"})
    return JSONResponse(status_code=503, content={"status": "not_ready", "reason": reason, "detail": detail})


def _probe_database(dsn: str) -> Optional[Tuple[str, str]]:
    """None when the platform role can serve, else (reason, detail). The detail is a migration version, an object name or an exception TYPE: never a
    DSN, a row or a credential."""
    import psycopg

    from clinical.platform_access import PlatformAccess

    try:
        with psycopg.connect(dsn, connect_timeout=_PROBE_CONNECT_TIMEOUT_SECONDS, prepare_threshold=None) as connection:
            access = PlatformAccess(connection)
            access.ping()
            try:
                state = access.schema_state()
            except Exception as exc:  # noqa: BLE001
                return ("schema_state_unreadable", type(exc).__name__)
    except Exception as exc:  # noqa: BLE001 -- a probe reports every failure as not-ready, by type only (a libpq message can quote the DSN)
        return ("database_unreachable", type(exc).__name__)
    if not state.ok:
        return (state.reason or "schema_not_ready", state.detail or "")
    return None


@app.get("/readyz", tags=["health"], summary="Readiness probe (touches the database)")
def readyz() -> JSONResponse:
    """Can this SERVICE do its job? 503 naming the check that failed, in this order: proxy trust, TOTP key custody, the platform DSN, the database and
    its schema version. Only the PLATFORM role's DSN is needed."""
    proxy_problems = trusted_proxies.configuration_problems()
    if proxy_problems:
        return _not_ready("trusted_proxies_invalid", "; ".join(proxy_problems))
    key_problem = _kms.key_readiness_problem()
    if key_problem:
        return _not_ready(*key_problem)
    dsn = tenancy.dsn_for("platform")
    if not dsn:
        return _not_ready("dsn_not_configured", f"{tenancy.dsn_env_name('platform')} is not set.")
    transport_problem = _db_transport.readiness_problem(variables=(tenancy.dsn_env_name("platform"),))
    if transport_problem:
        return _not_ready(*transport_problem)
    outcome = _READINESS_CACHE.get(dsn, _readiness_cache_seconds(), lambda: _probe_database(dsn))
    if outcome is None:
        return JSONResponse(status_code=200, content={"status": "ready", "database": "ok", "schema": "ok"})
    reason, detail = outcome
    return _not_ready(reason, detail)
