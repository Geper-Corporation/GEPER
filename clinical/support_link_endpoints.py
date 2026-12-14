"""
clinical/support_link_endpoints.py
──────────────────────────────────
THE APPROVED LINK (clinical/support_exchange.py), on GEPER's platform service: the two calls a hospital in `CLINICAL_SUPPORT_TICKETS=link`
mode makes from its own servers. There is no session here and no database connection: the caller proves who it is by its hospital's
signature (and, for the replies, a signature fresh within five minutes), and the hospital must be listed in `CLINICAL_SUPPORT_LINK_ORGS`.

  POST /support-link/v1/deliver   a signed ticket file; kept in the inbox until an operator imports it (`/platform/support/inbox`)
  POST /support-link/v1/replies   a signed, fresh reply request; answers GEPER's signed reply files for that hospital's tickets

Every refusal is one answer (403 `not_accepted`), whatever the cause, so the link tells a stranger nothing.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import APIRouter, HTTPException, Request, status

from clinical import support_exchange as sx
from clinical.route_classes import NoEchoRoute

router = APIRouter(prefix="/support-link/v1", tags=["support link"], route_class=NoEchoRoute)

_LOG = logging.getLogger("clinical.support_link")
_REFUSED = {403: {"description": "`not_accepted`: not a linked hospital, not signed by it, or not fresh"}}


def _refused() -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="not_accepted", headers={"Cache-Control": "no-store"})


async def _checked(request: Request, direction: str) -> Dict[str, Any]:
    raw = await request.body()
    if len(raw) > sx.MAX_FILE_BYTES:
        raise _refused()
    try:
        data = sx.parse(raw)
        if data["org_id"] not in sx.linked_orgs():
            raise sx.SupportExchangeError(sx.WRONG_HOSPITAL)
        sx.verify(data, sx.geper_key_for(data["org_id"]), direction)
    except sx.SupportExchangeError:
        raise _refused() from None
    return data


@router.post("/deliver", summary="A linked hospital delivers a signed ticket file", responses=_REFUSED)
async def deliver(request: Request) -> Dict[str, Any]:
    data = await _checked(request, sx.TO_GEPER)
    try:
        sx.import_rows(data)  # the same checks the operator's import makes, so the inbox holds only importable files
        sx.inbox_save(data)
    except sx.SupportExchangeError:
        raise _refused() from None
    except OSError:
        _LOG.error("support link: the inbox could not be written")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="service_unavailable") from None
    return {"accepted": True}


@router.post("/replies", summary="A linked hospital fetches GEPER's signed reply files", responses=_REFUSED)
async def replies(request: Request) -> Dict[str, Any]:
    data = await _checked(request, sx.REPLY_REQUEST)
    if not sx.fresh(data):
        raise _refused()
    return {"replies": sx.outbox_for(data["org_id"])}
