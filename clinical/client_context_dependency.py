"""
clinical/client_context_dependency.py: the global FastAPI dependency that fills `clinical.request_context` (QA-OBS-004). See that module.
"""

from __future__ import annotations

from fastapi import Request

from clinical import request_context


async def capture_client_context(request: Request) -> None:
    """Global dependency: remember where this request came from (see the module docstring). Never raises and never refuses a request."""
    try:
        from clinical.auth_endpoints import (
            _effective_client_host,
        )  # lazy: auth_endpoints imports the data layer, which imports this module

        host = _effective_client_host(request)
        request_context.set_client(host, request.headers.get("user-agent"))
    except Exception:  # noqa: BLE001 - attribution is best-effort; it must never be the thing that fails a request
        request_context.set_client(None, None)
