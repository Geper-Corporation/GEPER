"""
clinical/privacy_endpoints.py
─────────────────────────────
INDIA PRIVACY (migration 0060; clinical/india_privacy.py): the staff routes for the hospital's data contact and for erasure. Each route is a
TRANSLATION: HTTP in, one DataAccess method, HTTP out. No SQL here. PROTOTYPE DEFAULTS a lawyer must confirm:
docs/india_readiness/56_INDIA_PRIVACY_DEFAULTS.md.

  GET  /admin/data-contact                                            the published data contact and its history (Administrator,
                                                                      Legal and Privacy, Auditor)
  PUT  /admin/data-contact                                            publish a new version (Administrator) (DPDP Rules 2025, Rule 9)
  POST /admin/data-principal-requests/{request_id}/erasure-approval   approve an open erasure request: the record is restricted at once
                                                                      and deletion is scheduled 48 hours later (Administrator, Legal and
                                                                      Privacy) (DPDP Act s.12(3); Rule 8(2))
  GET  /admin/erasures                                                every approved erasure and its state (Administrator, Legal and
                                                                      Privacy, Auditor)
  POST /admin/erasures/{erasure_id}/cancellation                      cancel a scheduled erasure before its time (Administrator, Legal
                                                                      and Privacy)
  POST /admin/erasures/run-due                                        carry out the erasures whose 48 hours have passed (Administrator);
                                                                      the retention run does the same on its schedule

Refusals: 401, 403 `Not permitted.`, 404 (unknown, malformed or another organisation's id: one answer), 400 for bad input, 409 for an act
out of order (a closed request, an erasure already in force, one already completed or past its time).
"""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from clinical.admin_endpoints import _forbidden, _not_found, _target
from clinical.data_access import AuthorizationError, DataAccess, DataPrincipalRequestError, NotFoundError, Session
from clinical.endpoints import ErrorResponse, _get_data_access, _get_session
from clinical.route_classes import BoundedBodyRoute

router = APIRouter(prefix="/admin", tags=["administration"], route_class=BoundedBodyRoute)

_REFUSALS: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorResponse, "description": "Bad input"},
    401: {"model": ErrorResponse, "description": "Not authenticated"},
    403: {"model": ErrorResponse, "description": "Not permitted"},
    404: {"model": ErrorResponse, "description": "Not found (absent, malformed or another organisation's)"},
    409: {"model": ErrorResponse, "description": "Out of order: closed request, erasure already in force, completed or past its time"},
}


class DataContactBody(BaseModel):
    """Rule 9: the business contact of the person who answers questions about the processing of patients' data."""

    model_config = ConfigDict(extra="forbid")

    name: str
    title: str
    email: str
    phone: Optional[str] = None
    address: Optional[str] = None


class ErasureApprovalBody(BaseModel):
    """`note` is for staff (why it is approved); it is not shown to the patient."""

    model_config = ConfigDict(extra="forbid")

    note: str


class ErasureCancellationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str


def _call(call, status_code: int = status.HTTP_200_OK) -> JSONResponse:
    """Runs one domain call (a thunk, so each handler still makes exactly one `dao.` call) and maps its refusals."""
    try:
        out = call()
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except DataPrincipalRequestError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return JSONResponse(status_code=status_code, content=jsonable_encoder(out))


@router.get("/data-contact", summary="The published data contact and its earlier versions (Rule 9)", responses=_REFUSALS)
def read_data_contact(session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)) -> JSONResponse:
    return _call(lambda: dao.get_data_contact(session))


@router.put("/data-contact", summary="Publish a new version of the data contact (Administrator)", responses=_REFUSALS)
def set_data_contact(
    body: DataContactBody, session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)
) -> JSONResponse:
    return _call(lambda: dao.set_data_contact(session, body.name, body.title, body.email, body.phone, body.address))


@router.post(
    "/data-principal-requests/{request_id}/erasure-approval",
    status_code=status.HTTP_201_CREATED,
    summary="Approve an erasure request: the record is restricted now and the data is deleted 48 hours later unless cancelled",
    responses=_REFUSALS,
)
def approve_erasure(
    request_id: str, body: ErasureApprovalBody, session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)
) -> JSONResponse:
    return _call(lambda: dao.approve_erasure(session, _target(request_id), body.note), status_code=status.HTTP_201_CREATED)


@router.get("/erasures", summary="Every approved erasure and where it stands", responses=_REFUSALS)
def list_erasures(session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)) -> JSONResponse:
    return _call(lambda: dao.list_erasures(session))


@router.post(
    "/erasures/run-due",
    summary="Carry out every erasure whose 48 hours have passed (Administrator; the retention run does this on its schedule)",
    responses=_REFUSALS,
)
def run_due_erasures(session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)) -> JSONResponse:
    return _call(lambda: dao.run_due_erasures(session))


@router.post(
    "/erasures/{erasure_id}/cancellation",
    summary="Cancel a scheduled erasure before its deletion time; the restriction is lifted",
    responses=_REFUSALS,
)
def cancel_erasure(
    erasure_id: str, body: ErasureCancellationBody, session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)
) -> JSONResponse:
    return _call(lambda: dao.cancel_erasure(session, _target(erasure_id), body.reason))
