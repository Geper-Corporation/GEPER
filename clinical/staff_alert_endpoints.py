"""
clinical/staff_alert_endpoints.py
─────────────────────────────────
STAFF ALERTS (migration 0055, clinical/staff_alerts.py): the list of alerts the hospital portal shows each member of staff on their screen.
Each route is a TRANSLATION: HTTP in, one DataAccess method, HTTP out. No SQL and no second permission system.

Any member of staff, for THEIR OWN alerts only:
  GET  /alerts                        your alerts, newest first (?unread_only=&limit=&offset=), with how many are unread
  POST /alerts/{alert_id}/read        mark one read (again changes nothing)
  POST /alerts/read-all               mark every unread one read

What raises an alert is the act itself (placing an order, submitting a report for sign-off, an analysis failing for good): nothing here
creates one. An alert names its kind and what it is about by id only (the analysis request, the report or the order, and the order when
there is one); the screen that opens it applies its own role rules. Another person's, another organisation's, an unknown or a malformed
alert is one answer (404 `Not found.`).
"""

from __future__ import annotations

from typing import Any, List, Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel

from clinical.admin_endpoints import _forbidden, _not_found, _target
from clinical.data_access import AuthorizationError, DataAccess, NotFoundError, Session
from clinical.endpoints import ErrorResponse, _get_data_access, _get_session
from clinical.route_classes import NoEchoRoute
from clinical.staff_alerts import LIST_LIMIT_MAX
from clinical.support_endpoints import _plain

router = APIRouter(prefix="/alerts", tags=["alerts"], route_class=NoEchoRoute)


class StaffAlert(BaseModel):
    alert_id: str
    kind: str
    title: str
    subject_type: str
    subject_id: str
    order_id: Optional[str]
    created_at: str
    read_at: Optional[str]
    read: bool


class StaffAlertList(BaseModel):
    alerts: List[StaffAlert]
    total: int
    unread: int
    limit: int
    offset: int


class MarkedRead(BaseModel):
    marked: int


_REFUSALS = {
    401: {"model": ErrorResponse, "description": "Not authenticated"},
    403: {"model": ErrorResponse, "description": "Not a member of staff"},
}
_BY_ID = {**_REFUSALS, 404: {"model": ErrorResponse, "description": "No such alert of yours"}}


@router.get("", response_model=StaffAlertList, summary="Your alerts", responses=_REFUSALS)
def list_alerts(
    unread_only: Optional[bool] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=LIST_LIMIT_MAX),
    offset: int = Query(default=0, ge=0, le=1_000_000),
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> Any:
    try:
        out = dao.list_received_staff_alerts(session, unread_only, limit, offset)
    except AuthorizationError:
        raise _forbidden()
    return StaffAlertList(**_plain(out)).model_dump()


@router.post("/read-all", response_model=MarkedRead, summary="Mark all your alerts read", responses=_REFUSALS)
def mark_all_read(session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)) -> Any:
    try:
        return MarkedRead(**dao.mark_all_staff_alerts_read(session)).model_dump()
    except AuthorizationError:
        raise _forbidden()


@router.post("/{alert_id}/read", response_model=StaffAlert, summary="Mark one of your alerts read", responses=_BY_ID)
def mark_read(alert_id: str, session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)) -> Any:
    try:
        return StaffAlert(**_plain(dao.mark_staff_alert_read(session, _target(alert_id)))).model_dump()
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
