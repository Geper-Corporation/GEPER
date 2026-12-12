"""
clinical/directory_app.py
─────────────────────────
THE PUBLIC DIRECTORY'S APPLICATION OBJECT: `clinical.directory_app:app`. A separate ASGI app, like `platform_app`, so that anonymous
internet traffic never shares a process or a database credential with patient, staff or operator data. It holds only
`CLINICAL_DIRECTORY_DSN` (role `clinical_directory`), mounts only `/directory/*`, adds no middleware (AUTH-11) and serves no documentation
route unless `CLINICAL_ENABLE_DOCS` is set.
"""

from __future__ import annotations

import os
from typing import Dict

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from clinical import deployment_environment, migrate, tenancy, trusted_proxies
from clinical.directory_endpoints import router

_DOCS_ENABLED = os.environ.get("CLINICAL_ENABLE_DOCS", "").strip().lower() in {"1", "true", "yes"}

trusted_proxies.require_valid_configuration()
deployment_environment.require_valid_configuration()

app = FastAPI(
    title="GEPER Hospital Directory",
    version="1.0.0",
    description="Public, read-only list of hospitals that agreed to be listed.",
    docs_url="/docs" if _DOCS_ENABLED else None,
    redoc_url="/redoc" if _DOCS_ENABLED else None,
    openapi_url="/openapi.json" if _DOCS_ENABLED else None,
)
app.include_router(router)


@app.exception_handler(Exception)
async def _unexpected_failure(request, exc) -> JSONResponse:  # noqa: ARG001
    return JSONResponse(status_code=500, content={"detail": "Internal Server Error"}, headers={"Cache-Control": "no-store"})


@app.get("/healthz", tags=["health"], summary="Liveness probe")
async def healthz() -> Dict[str, str]:
    return {"status": "alive"}


@app.get("/readyz", tags=["health"], summary="Readiness probe (touches the database)")
def readyz() -> JSONResponse:
    """503 with the name of the failed check, never a DSN or a row."""

    def not_ready(reason: str) -> JSONResponse:
        return JSONResponse(status_code=503, content={"status": "not_ready", "reason": reason})

    dsn = tenancy.dsn_for("directory")
    if not dsn:
        return not_ready("dsn_not_configured")
    try:
        import psycopg

        with psycopg.connect(dsn, connect_timeout=3, prepare_threshold=None) as connection:
            state = migrate.inspect_state(connection)
    except Exception:  # noqa: BLE001 -- a libpq message can quote the DSN
        return not_ready("database_unreachable")
    if not state.ok:
        return not_ready(state.reason or "schema_not_ready")
    return JSONResponse(status_code=200, content={"status": "ready"})
