"""BE-019: the `Idempotency-Key` header for writes a client may retry.

How it behaves, for a route that opts in:
  * no header: nothing changes;
  * a header that is not 8-128 characters of letters, digits and `._~-`: 400;
  * a key seen before FOR THE SAME REQUEST (same organisation, user, route and body): the FIRST result is returned again, with the header
    `Idempotent-Replay: true`, and nothing is done a second time;
  * the same key for a DIFFERENT request: 422 `idempotency_key_reused`;
  * the same key while the first call is still running: 409 `request_in_progress` with `Retry-After: 1`;
  * only a SUCCESSFUL (2xx) result is remembered. A refused or failed request releases the key, so a corrected retry runs.
Only a hash of the key is stored, never the key. Limits: a crash after the work but before the result is recorded leaves an unfinished claim,
which a retry takes over once it is older than `CLINICAL_IDEMPOTENCY_STALE_SECONDS` (default 300), so that one rare case can run twice.
This is not middleware (the application has none, by rule): a route passes its call to `run`.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any, Callable, Optional

from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

_KEY = re.compile(r"^[A-Za-z0-9._~-]{8,128}$")


def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def request_fingerprint(route: str, body: Any) -> str:
    """SHA-256 of the route and the canonical JSON of the request body."""
    payload = jsonable_encoder(body) if body is not None else None
    return hashlib.sha256(json.dumps([route, payload], sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


def _refusal(status_code: int, detail: str, headers: Optional[dict[str, str]] = None) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"detail": detail}, headers=headers)


def run(dao: Any, session: Any, route: str, key: Optional[str], body: Any, call: Callable[[], JSONResponse]) -> JSONResponse:
    """Run `call` (which returns the route's normal JSONResponse) under the key, or plainly when there is no key."""
    if key is None:
        return call()
    if not _KEY.match(key):
        return _refusal(400, "invalid_idempotency_key")
    hashed = key_hash(key)
    claim = dao.idempotency_begin(session, route, hashed, request_fingerprint(route, body))
    outcome = claim["outcome"]
    if outcome == "mismatch":
        return _refusal(422, "idempotency_key_reused")
    if outcome == "in_progress":
        return _refusal(409, "request_in_progress", {"Retry-After": "1"})
    if outcome == "replay":
        return JSONResponse(status_code=claim["status_code"], content=claim["response"], headers={"Idempotent-Replay": "true"})
    try:
        response = call()
    except BaseException:
        dao.idempotency_release(session, route, hashed)
        raise
    if 200 <= response.status_code < 300:
        dao.idempotency_finish(session, route, hashed, response.status_code, json.loads(response.body))
    else:
        dao.idempotency_release(session, route, hashed)
    return response
