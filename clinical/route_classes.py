"""
clinical/route_classes.py
─────────────────────────
HOSPITAL ONBOARDING (WP4): the one route class the onboarding routes use. It lives in its own module, not in an `*_endpoints.py`, because the route
wrapper it installs is a coroutine (Starlette's route handler is) and the IDN-08 census requires every ENDPOINT module to define no `async def` at all.
The handlers themselves stay plain functions.
"""

from __future__ import annotations


from fastapi import HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from clinical.body_reader import (  # noqa: F401  (re-exported: the body-limit route class lives in body_reader.py, see its docstring)
    DEFAULT_REQUEST_BODY_LIMIT_BYTES,
    REQUEST_BODY_LIMIT_ENV,
    BoundedBodyRoute,
    request_body_limit_bytes,
)


class NoEchoValidationProblem(BaseModel):
    """One entry of `NoEchoRoute`'s 422 for a malformed request: where and what kind, never the value."""

    loc: list[str | int]
    msg: str
    type: str


class UnprocessableResponse(BaseModel):
    """The documented 422 of a `NoEchoRoute` route (QA-F08): the handler's own refusal is a string (`invalid_email`, ...), a malformed
    request is the list `NoEchoRoute` writes. Declaring only `detail: str` made every malformed-request 422 contradict the contract."""

    detail: str | list[NoEchoValidationProblem]


class NoEchoRoute(BoundedBodyRoute):
    """
    A route class whose 422 for a MALFORMED REQUEST carries where and what kind of error (`loc`, `msg`, `type`) and NEVER `input`.

    FastAPI's default 422 echoes the offending value, and for a `missing` field it echoes THE WHOLE BODY: a request with a real invitation token and
    a password but no `ticket` would be answered with both of them in the response. On the token routes and on the Administrator routes that issue
    tokens, nothing a caller sent is ever sent back. `loc` elements are cut to 64 characters and the list to 20 entries (a hostile key name or a
    giant body must not become a giant answer). Per-router, not per-app: no handler is registered and no middleware exists.
    """

    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                response = await original(request)
            except HTTPException as exc:
                self.on_refusal(exc)
                raise
            except RequestValidationError as exc:
                problems = [
                    {
                        "loc": [str(part)[:64] for part in error.get("loc", ())],
                        "msg": str(error.get("msg", ""))[:200],
                        "type": str(error.get("type", ""))[:64],
                    }
                    for error in exc.errors()[:20]
                ]
                response = JSONResponse(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    content={"detail": problems},
                    headers={"Cache-Control": "no-store"},
                )
            self.on_response(response)
            return response

        return handler

    # Hooks for a subclass, plain functions on purpose: the wrapper above stays the one coroutine in the clinical HTTP layer.
    def on_response(self, response: Response) -> None:
        """Every answer this wrapper returns, the 422 included. Nothing to add here."""

    def on_refusal(self, exc: HTTPException) -> None:
        """An `HTTPException` on its way out (a handler's or a dependency's refusal). Nothing to add here."""


# What every answer on the patient surface carries, refusals included: it is private to one person, so nothing may store it.
# Only the caching rule. The security headers stay the reverse proxy's job (AUTH-11, docs/DEPLOYMENT_SECURITY_HEADERS.md).
PRIVATE_RESPONSE_HEADERS = {"Cache-Control": "no-store"}


class PrivateRoute(NoEchoRoute):
    """
    The patient surface's route class: `NoEchoRoute` (a malformed login or password change must never echo the password back) plus
    `PRIVATE_RESPONSE_HEADERS` on every answer, whether the handler returned it or a dependency refused. A route class, not
    middleware (AUTH-11).
    """

    def on_response(self, response: Response) -> None:
        response.headers.update(PRIVATE_RESPONSE_HEADERS)

    def on_refusal(self, exc: HTTPException) -> None:
        exc.headers = {**(exc.headers or {}), **PRIVATE_RESPONSE_HEADERS}


class StaffPrivateRoute(BoundedBodyRoute):
    """
    The route class of the STAFF routers that answer with patient data (`/clinic`, `/lab`, `/review`, and the clinic's genome
    routes): `PRIVATE_RESPONSE_HEADERS` on every answer and every refusal, as `PrivateRoute` does for the patient surface, so a
    patient's identity, results or report never sits in a browser or intermediary cache (QA_REPORT.md QA-F10). Unlike
    `PrivateRoute` it keeps `BoundedBodyRoute`'s ordinary 422 body. Only the caching rule; the other security headers stay the
    reverse proxy's job (AUTH-11).
    """

    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                response = await original(request)
            except HTTPException as exc:
                exc.headers = {**(exc.headers or {}), **PRIVATE_RESPONSE_HEADERS}
                raise
            response.headers.update(PRIVATE_RESPONSE_HEADERS)
            return response

        return handler
