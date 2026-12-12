"""
clinical/conflict_handler.py
────────────────────────────
QA audit BE-021: a unique index the database enforces must never surface as an HTTP 500.

Two requests that try to create the same thing at the same moment both pass the application's own "does it exist?" check; the database lets one
through and refuses the other with SQLSTATE 23505. Most call sites map that to a stable 409 (see the census in
`tests/test_be021_unique_conflicts.py`). This handler is the net under the ones that do not: ANY `UniqueViolation` that reaches the HTTP layer is answered
`409 {"detail": "conflict"}` and nothing more.

WHAT IT DOES NOT DO. It does not tell the caller which constraint, table, column or value collided (the body is one fixed string; a constraint name can
reveal that an identifier exists, which the specific handlers take care to hide or reveal deliberately). It does not hide the event from the operator:
the constraint name and SQLSTATE are logged at WARNING on `clinical.conflict` (no values, no SQL text), so a path that depends on this net instead of its
own handler is visible and can be given a precise answer. It does not decide that a conflict is harmless: the transaction has already been rolled back by
the time the exception reaches here, and no partial write remains.
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi.responses import JSONResponse

_LOG = logging.getLogger("clinical.conflict")

CONFLICT_BODY = {"detail": "conflict"}


def unique_violation_response(exc: Any, *, no_store: bool = False) -> JSONResponse:
    diag = getattr(exc, "diag", None)
    _LOG.warning(
        "unique violation answered 409: sqlstate=%s constraint=%s",
        getattr(exc, "sqlstate", None),
        getattr(diag, "constraint_name", None),
    )
    headers = {"Cache-Control": "no-store"} if no_store else None
    return JSONResponse(status_code=409, content=dict(CONFLICT_BODY), headers=headers)
