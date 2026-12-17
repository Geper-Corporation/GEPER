"""
The answers the clinical API really gives that its routes did not declare (QA_REPORT.md QA-F08). Schemathesis, run over every operation,
found responses missing from the OpenAPI contract or contradicting it. They come in two kinds, both closed here:

  * FastAPI's own 400 for a body it cannot read ("There was an error parsing the body": bytes that are not UTF-8, a form that cannot be
    parsed; a JSON syntax error is a 422). Any route with a request body can send it,
    and a route that declared its 400 with a coded model (`detail` + `code`) got a body without `code`. `body_parse_refusal` gives that
    400 the code `invalid_json`, and `apply` declares it on every route with a body that had no 400 of its own. The body stays the
    same as before apart from the added code.
  * Statuses one route answers by design (a value check's 400, a 404, a deliberate 401, a 409, a 429, a 503). They are listed in
    `UNDECLARED_ANSWERS` with what they mean and added to the route's declared responses. A test checks that every entry names a
    mounted route, so the table cannot drift into describing routes that are gone.

Declarations only: no route changes what it answers. Entries are added only where the route declares nothing for that status, so a
route's own declaration always wins.
"""

from __future__ import annotations

from typing import Any, Iterator

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.routing import APIRoute
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse, Response

# FastAPI's text for a body it could not decode (fastapi/routing.py). Matched exactly: no other 400 is touched.
BODY_PARSE_DETAIL = "There was an error parsing the body"
BODY_PARSE_CODE = "invalid_json"

_DETAIL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"detail": {"type": "string"}},
    "required": ["detail"],
}
_CODED_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"detail": {"type": "string"}, "code": {"type": "string"}},
    "required": ["detail", "code"],
}

# (METHOD, path) -> {status: what it means}. Every entry was observed by the 2026-12-17 Schemathesis run and read in the route's code.
UNDECLARED_ANSWERS: dict[tuple[str, str], dict[int, str]] = {
    ("DELETE", "/portal/phone"): {429: "Too many password attempts; try again shortly"},
    ("GET", "/clinic/patients/{patient_id}/guardian-authorisations"): {
        404: "Not found (absent, malformed or another organisation's)"
    },
    ("GET", "/exceptions/orders/{order_id}"): {400: "The order id is not valid"},
    ("GET", "/portal/me/reports/{report_id}/document"): {
        401: "Authentication failed, or not one of the caller's own released reports: the same answer as an anonymous request's"
    },
    ("GET", "/portal/me/reports/{report_id}/summary"): {
        401: "Authentication failed, or not one of the caller's own released reports: the same answer as an anonymous request's"
    },
    ("GET", "/review/breach-incidents/due-soon"): {400: "`within_hours` is outside 1..168"},
    ("GET", "/review/final-artifacts/reconciliation"): {
        503: "The artefact store is not configured or could not be examined"
    },
    ("GET", "/review/retraction-notifications"): {400: "Unknown `state`"},
    ("GET", "/review/retraction-reviews"): {400: "Unknown `state`"},
    ("POST", "/clinic/guardian-authorisations/{authorisation_id}/verification"): {
        400: "`outcome` must be verified or rejected"
    },
    ("POST", "/clinic/guardian-authorisations/{authorisation_id}/withdrawal"): {
        400: "A reason is required",
        404: "Not found (absent, malformed or another organisation's)",
    },
    ("POST", "/clinic/patients/{patient_id}/guardian-authorisations"): {
        400: "A required field is missing or not valid"
    },
    ("POST", "/clinic/patients/{patient_id}/guardians"): {400: "A required field is missing or not valid"},
    ("POST", "/clinic/patients/{patient_id}/guardians/{guardian_id}/portal-login"): {403: "Not permitted"},
    ("POST", "/lab/samples/{sample_id}/analysis-requests"): {400: "`invalid_idempotency_key`"},
    ("POST", "/lab/samples/{sample_id}/pipeline-runs"): {400: "`invalid_idempotency_key`"},
    ("POST", "/portal/me/requests"): {400: "Unknown request `kind`"},
    ("POST", "/portal/me/tests/{order_id}/cancellation-requests"): {
        401: "Authentication failed, or not one of the caller's own orders: the same answer as an anonymous request's",
        409: "The order has already been cancelled",
    },
    ("POST", "/review/breach-incidents"): {400: "A required field is missing or not valid"},
    ("POST", "/review/breach-incidents/{incident_id}/evidence"): {
        400: "`invalid_idempotency_key` or a value that is not valid"
    },
    ("POST", "/review/breach-incidents/{incident_id}/reports"): {
        400: "`invalid_idempotency_key` or a value that is not valid"
    },
    ("POST", "/review/data-principal-requests/{request_id}/events"): {400: "Unknown `event`"},
    ("POST", "/review/legal-holds/{hold_id}/release-request"): {400: "A reason is required"},
    ("POST", "/review/legal-holds/{hold_id}/release-review"): {400: "A reason is required"},
    ("PUT", "/clinic/guardian-consent-policy"): {403: "Not permitted (Administrator only)"},
    ("PUT", "/review/data-principal-request-periods"): {400: "Unknown request `kind` or a period that is not valid"},
}


async def body_parse_refusal(request: Request, exc: StarletteHTTPException) -> Response:
    """FastAPI's default HTTPException answer, unchanged (headers included), except that its body-parse 400 carries `code`."""
    if exc.status_code == 400 and exc.detail == BODY_PARSE_DETAIL:
        return JSONResponse(
            status_code=400,
            content={"detail": BODY_PARSE_DETAIL, "code": BODY_PARSE_CODE},
            headers=getattr(exc, "headers", None),
        )
    return await http_exception_handler(request, exc)


def _has_body(route: APIRoute) -> bool:
    return route.body_field is not None


def api_routes(app: FastAPI) -> Iterator[APIRoute]:
    """Every served APIRoute. FastAPI 0.141 keeps an included router as one wrapper entry in `app.routes` (its `original_router` holds
    the routes), so this descends into them, as the census tests do. Every router here is included without a prefix of its own."""

    def walk(routes) -> Iterator[APIRoute]:
        for route in routes:
            inner = getattr(route, "original_router", None)
            if inner is not None:
                yield from walk(inner.routes)
            elif isinstance(route, APIRoute):
                yield route

    yield from walk(app.routes)


def apply(app: FastAPI) -> None:
    """Add the declarations above to the mounted routes. Call once, after every router is included and before the schema is built."""
    app.add_exception_handler(StarletteHTTPException, body_parse_refusal)
    for route in api_routes(app):
        for method in route.methods:
            for status_code, description in UNDECLARED_ANSWERS.get((method, route.path), {}).items():
                if status_code not in route.responses and str(status_code) not in route.responses:
                    route.responses[status_code] = {
                        "description": description,
                        "content": {"application/json": {"schema": _DETAIL_SCHEMA}},
                    }
        if _has_body(route) and 400 not in route.responses and "400" not in route.responses:
            route.responses[400] = {
                "description": f"The request body could not be read (`{BODY_PARSE_CODE}`)",
                "content": {"application/json": {"schema": _CODED_SCHEMA}},
            }
    app.openapi_schema = None  # built lazily from the routes; drop any copy made before this ran


def mounted_operations(app: FastAPI) -> set[tuple[str, str]]:
    return {(m, r.path) for r in api_routes(app) for m in r.methods}
