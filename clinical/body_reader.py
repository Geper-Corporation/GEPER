"""
clinical/body_reader.py
───────────────────────
QA audit BE-006: the counting `receive` callable behind `route_classes.BoundedBodyRoute`. It lives here, not in `route_classes.py`, because that module is pinned
to ONE coroutine (the `NoEchoRoute` handler; `test_onb_http_structural`), so the route-class module holds no logic of its own. This module holds the body ceiling:
its configuration, the counting `receive` and the route class that applies them. It reads nothing else and keeps nothing.
"""
from __future__ import annotations

import os
from typing import Any, Awaitable, Callable, Dict

from fastapi import HTTPException, Request, Response, status
from fastapi.routing import APIRoute

TOO_LARGE_DETAIL = "request_too_large"
_TOO_LARGE_DETAIL = TOO_LARGE_DETAIL


class BoundedReceive:
    def __init__(self, upstream: Callable[[], Awaitable[Dict[str, Any]]], limit: int) -> None:
        self._upstream = upstream
        self._limit = limit
        self._received = 0

    async def __call__(self) -> Dict[str, Any]:
        message = await self._upstream()
        if message.get("type") == "http.request":
            self._received += len(message.get("body", b""))
            if self._received > self._limit:
                raise HTTPException(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=TOO_LARGE_DETAIL)
        return message


# QA audit BE-006. No route of the clinical API takes an upload: its bodies are small JSON documents (the largest free text a route accepts is a few
# thousand characters). Before this, a body of any size was read and parsed before any size rule applied. The ceiling is an ENGINEERING DEFAULT, not a
# clinical or legal figure; an operator can set it. It is enforced by a ROUTE CLASS (like `NoEchoRoute`): there is no middleware (AUTH-11) and no
# handler is registered. Both the declared `Content-Length` and the bytes actually received are checked, so a chunked body with no length is bounded too.
REQUEST_BODY_LIMIT_ENV = "CLINICAL_MAX_REQUEST_BODY_BYTES"
# 4 MiB, not smaller: `test_stab_auth09_input_bounds` pins that a 2,000,000-character field reaches the field validators (400) and the role gate (403), so the
# ceiling must sit above a body that size. It is still a real bound: nothing larger than a few thousand characters is a legitimate value anywhere in this API.
DEFAULT_REQUEST_BODY_LIMIT_BYTES = 4 * 1024 * 1024
_MAX_CONFIGURABLE_BODY_BYTES = 64 * 1024 * 1024  # the largest single value the data layer stores (a call-set source); never raise the HTTP ceiling past it


def request_body_limit_bytes(environ=None) -> int:
    """The request body ceiling. Unset or empty: the default. A value that is SET but is not a whole number in range REFUSES TO START (naming the variable), as
    every other limit in this service does: an operator who typed `1O` must not believe a limit is in force while the default runs."""
    raw = (os.environ if environ is None else environ).get(REQUEST_BODY_LIMIT_ENV, "").strip()
    if not raw:
        return DEFAULT_REQUEST_BODY_LIMIT_BYTES
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{REQUEST_BODY_LIMIT_ENV}={raw!r} is not a whole number of bytes.") from None
    if not 1 <= value <= _MAX_CONFIGURABLE_BODY_BYTES:
        raise ValueError(f"{REQUEST_BODY_LIMIT_ENV}={value} must be between 1 and {_MAX_CONFIGURABLE_BODY_BYTES} bytes.")
    return value


request_body_limit_bytes()  # a malformed value stops the service at import, not at the first request



class BoundedBodyRoute(APIRoute):
    """
    A route class that refuses a request body larger than `request_body_limit_bytes()` with 413 and one fixed body, BEFORE it is parsed, and stops reading a
    streamed (chunked) body at the ceiling. Per-router, not per-app: no middleware exists. Every router of the clinical API uses it (a census test pins that).
    """

    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            limit = request_body_limit_bytes()
            declared = request.headers.get("content-length")
            if declared is not None:
                try:
                    too_large = int(declared) > limit
                except ValueError:
                    too_large = False  # a malformed length is the server's to refuse; the received bytes below still bound the body
                if too_large:
                    raise HTTPException(status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=_TOO_LARGE_DETAIL)
            return await original(Request(request.scope, BoundedReceive(request.receive, limit), request._send))

        return handler
