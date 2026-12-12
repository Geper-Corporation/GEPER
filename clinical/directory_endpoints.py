"""
clinical/directory_endpoints.py
───────────────────────────────
THE PUBLIC HOSPITAL DIRECTORY (migration 0044): anonymous, read-only, GET only. Served by `clinical/directory_app.py` and by nothing else.

It connects as `clinical_directory`, whose whole reach is the four `directory_*` functions: they alone decide what is public (published, not
withdrawn, organisation active, synthetic only in a non-production database) and which columns leave. It reads no cookie and sets none. No
patient, staff or operator route is mounted beside it.
"""

from __future__ import annotations

import datetime as _dt
import logging
import threading
import uuid
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel

from clinical import deployment_environment, tenancy
from clinical.auth_endpoints import _InProcessLoginThrottle, _int_env, _throttle_source
from clinical.route_classes import NoEchoRoute

_LOG = logging.getLogger("clinical.directory")

#: public data, but a withdrawal has to take effect soon: a browser or proxy may keep an answer for one minute
CACHE_HEADERS = {"Cache-Control": "public, max-age=60", "X-Content-Type-Options": "nosniff"}

# Per process and per source address, as the login throttle is: it blunts casual scraping. The real limit belongs at the reverse proxy.
_THROTTLE = _InProcessLoginThrottle(
    max_attempts=_int_env("CLINICAL_DIRECTORY_MAX_REQUESTS_PER_WINDOW", 120),
    window_seconds=_int_env("CLINICAL_DIRECTORY_WINDOW_SECONDS", 60),
    max_tracked_sources=_int_env("CLINICAL_DIRECTORY_MAX_TRACKED_SOURCES", 4096),
)
_CONNECTIONS = threading.BoundedSemaphore(_int_env("CLINICAL_DIRECTORY_MAX_CONNECTIONS", 8))


def _rate_limit(request: Request) -> None:
    retry_after = _THROTTLE.check(_throttle_source(request))
    if retry_after is not None:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests. Try again shortly.",
            headers={"Retry-After": str(retry_after)},
        )


router = APIRouter(prefix="/directory", tags=["directory"], route_class=NoEchoRoute, dependencies=[Depends(_rate_limit)])


def _unavailable() -> HTTPException:
    return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="service_unavailable")


@contextmanager
def _database() -> Iterator[Any]:
    """One read-only connection for one request. Every failure is the same 503: nothing about the database reaches the caller."""
    dsn = tenancy.dsn_for("directory")
    if not dsn or not _CONNECTIONS.acquire(timeout=2.0):
        raise _unavailable()
    try:
        import psycopg

        try:
            with psycopg.connect(dsn, connect_timeout=5, prepare_threshold=None) as connection:
                connection.read_only = True
                yield connection
        except psycopg.Error as exc:
            _LOG.error("directory: database failure: %s", type(exc).__name__)
            raise _unavailable() from None
    finally:
        _CONNECTIONS.release()


def _rows(sql: str, params: tuple) -> List[Dict[str, Any]]:
    with _database() as connection:
        cursor = connection.execute(sql, params)
        names = [column.name for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]


def _synthetic() -> bool:
    # the database ALSO requires its own non-production marker before it shows a synthetic organisation
    return deployment_environment.synthetic_data_allowed(True)


class HospitalCard(BaseModel):
    listing_id: uuid.UUID
    name: str
    city: str
    region: Optional[str] = None
    country: str
    services: List[str]
    has_logo: bool
    synthetic: bool


class HospitalPage(BaseModel):
    items: List[HospitalCard]
    has_more: bool


class HospitalDetail(HospitalCard):
    address_line1: Optional[str] = None
    address_line2: Optional[str] = None
    postal_code: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    website: Optional[str] = None
    confirmed_on: _dt.date


class Location(BaseModel):
    country: str
    region: Optional[str] = None
    city: str


def _text(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    if "\x00" in value:
        raise HTTPException(status_code=422, detail="invalid_request")
    return value.strip() or None


def _not_found() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not_found")


@router.get("/hospitals", response_model=HospitalPage, summary="Listed hospitals, by name")
def search_hospitals(
    response: Response,
    q: Optional[str] = Query(default=None, max_length=100),
    country: Optional[str] = Query(default=None, pattern=r"^[A-Z]{2}$"),
    region: Optional[str] = Query(default=None, max_length=100),
    city: Optional[str] = Query(default=None, max_length=100),
    limit: int = Query(default=12, ge=1, le=24),
    offset: int = Query(default=0, ge=0, le=1000),
) -> HospitalPage:
    rows = _rows(
        "SELECT * FROM directory_search(%s::text, %s::text, %s::text, %s::text, %s::int, %s::int, %s::boolean)",
        (_text(q), country, _text(region), _text(city), limit + 1, offset, _synthetic()),
    )
    response.headers.update(CACHE_HEADERS)
    return HospitalPage(items=[HospitalCard(**row) for row in rows[:limit]], has_more=len(rows) > limit)


@router.get(
    "/hospitals/{listing_id}",
    response_model=HospitalDetail,
    summary="One listed hospital",
    responses={404: {"description": "Not listed (unknown, draft, withdrawn and suspended are the same answer)"}},
)
def hospital_detail(listing_id: uuid.UUID, response: Response) -> HospitalDetail:
    rows = _rows("SELECT * FROM directory_detail(%s, %s::boolean)", (listing_id, _synthetic()))
    if not rows:
        raise _not_found()
    response.headers.update(CACHE_HEADERS)
    return HospitalDetail(**rows[0])


@router.get("/hospitals/{listing_id}/logo", response_class=Response, summary="The hospital's logo (PNG)")
def hospital_logo(listing_id: uuid.UUID) -> Response:
    logo = _rows("SELECT directory_logo(%s, %s::boolean) AS logo", (listing_id, _synthetic()))[0]["logo"]
    if logo is None:
        raise _not_found()
    return Response(content=bytes(logo), media_type="image/png", headers=CACHE_HEADERS)


@router.get("/locations", response_model=List[Location], summary="Where listed hospitals are, for the location filter")
def locations(response: Response) -> List[Location]:
    rows = _rows("SELECT * FROM directory_locations(%s::boolean)", (_synthetic(),))
    response.headers.update(CACHE_HEADERS)
    return [Location(**row) for row in rows]
