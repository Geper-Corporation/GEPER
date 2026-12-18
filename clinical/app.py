"""
clinical/app.py
───────────────
THE CLINICAL SERVICE'S APPLICATION OBJECT -- the thing that was missing.

`clinical/endpoints.py` has defined a router since before F1, and F1/F2 wired
its three routes to a real session and a request-scoped `DataAccess`. But
`include_router` appeared exactly once in the whole repository, inside
`clinical/tests/test_exception_endpoints_http.py`, where that file's own
docstring said the app was "test-local and deliberately so ... when the real
app lands, these tests should point at it instead". THIS IS THAT APP, and the
test file now points at it.

So the three routes were reachable only from a test. A router nobody mounts
is the same shape of defect as a placeholder nobody implements: every layer
looks present, and the service does not exist.

WHY THE READINESS ROUTE TOUCHES THE DATABASE, WHICH IS THE WHOLE POINT OF IT
A service that boots and returns 500 on every request passes any liveness
probe. That is not hypothetical here -- it is exactly what this service would
have done before F1, when both dependencies raised `NotImplementedError`: the
process would have been up, `/healthz` would have answered 200, and every
real request would have been a 500. A readiness check that only proves the
process is alive measures something real and it is not the thing.

The precedent in this repository is the weaker kind: `kim_pipeline/api/main.py`
`/api/v1/ready` returns `{"status": "ready"}` unconditionally, touching
nothing it claims readiness for. `/readyz` here opens a connection and runs
real SQL, so an unreachable database, a missing DSN, or a database that is up
but was never bootstrapped all return 503 and name which one.

LIVENESS AND READINESS ARE KEPT APART BECAUSE THEY ANSWER TO DIFFERENT
ACTIONS. `/healthz` says "this process is running" -- if it fails, restart the
container. `/readyz` says "this service can do its job" -- if it fails, stop
sending it traffic, because restarting will not fix a database that is down.
Collapsing them means a database outage restart-loops every replica.

THE INTERACTIVE DOCUMENTATION IS OFF UNLESS SOMEBODY TURNS IT ON (w132).
FastAPI mounts `/openapi.json`, `/docs`, `/docs/oauth2-redirect` and `/redoc`
by default, and nobody in this repository ever declared them -- so nobody
decided they were public. They were, and they are the largest anonymous
disclosure on the service: `/openapi.json` alone hands out every path, every
method, every response model field by field (`PortalPatientResponse` ->
patient_id, name, dob, sex), every declared status code and every handler
docstring, to a caller holding no credential.

THE DOCSTRINGS AND RESPONSE MODELS STAY IN THE CODE. What goes is the
anonymous SURFACE, not the documentation: `openapi_url=None` unmounts the
route, it does not delete a schema. Set `CLINICAL_ENABLE_DOCS=1` and all four
come back, unchanged, which is why this is a gate and not a deletion -- a
deletion invites the next developer to re-add them without the gate.

NO API-KEY LAYER, DELIBERATELY. `geper/api/main.py`'s `_require_api_key` is
the repository's ingress pattern and it is FAIL-OPEN by design: with
`GEPER_API_KEYS` unset it allows every request ("dev mode"). That is a
defensible trade for a structure-lookup API and it is the wrong default for
patient data. The clinical routes already authenticate per request through
`_get_session`, which fails CLOSED -- no session, no answer. Adding a
fail-open layer above a fail-closed one would only create a configuration in
which the outer check is off and looks on.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Callable, Dict, Optional, Tuple

import psycopg.errors
from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse

from clinical import migrate, staff_computers, staff_network, support_tickets, trusted_proxies
from clinical.conflict_handler import unique_violation_response
from clinical.admin_endpoints import router as admin_router
from clinical.clinic_endpoints import router as clinic_router
from clinical.credential_endpoints import admin_router as credential_admin_router
from clinical.credential_endpoints import router as credential_router
from clinical.auth_endpoints import router as auth_router
from clinical.endpoints import router, session_router
from clinical.genome_endpoints import clinic_genome_router, patient_routes_enabled, portal_genome_router
from clinical.onboarding_endpoints import router as onboarding_router
from clinical.client_context_dependency import capture_client_context
from clinical.origin_guard import require_same_origin
from clinical.portal_endpoints import router as portal_router
from clinical.review_endpoints import router as review_router
from clinical.workflow_endpoints import router as workflow_router
from clinical.knowledge_endpoints import router as knowledge_router
from clinical.support_endpoints import router as support_router
from clinical.data_access import StaffComputerRefusedError, StaffNetworkRefusedError
from clinical.staff_computer_endpoints import router as staff_computer_router
from clinical.staff_network_endpoints import router as staff_network_router
from clinical.staff_request_endpoints import admin_router as staff_request_admin_router
from clinical.staff_request_endpoints import staff_router as staff_request_router
from clinical.staff_alert_endpoints import router as staff_alert_router
from clinical.privacy_endpoints import router as privacy_router

_DSN_ENV = "CLINICAL_DSN"

# A probe must answer or fail quickly: a readiness check that hangs is
# indistinguishable to an orchestrator from one that is slow to say yes, and
# the default libpq behaviour is to wait far longer than any probe interval.
_PROBE_CONNECT_TIMEOUT_SECONDS = 3

# Bootstrapped by clinical/bootstrap.py from clinical/schema.sql. Its presence
# separates "Postgres is reachable" from "this is the clinical database",
# which is the S4 defect exactly: a server can be up and answer SELECT 1 while
# holding no schema at all.
_SENTINEL_TABLE = "sessions"

_LOG = logging.getLogger("clinical.readyz")

# AUTH-12. `/readyz` is anonymous and did real work per call (up to two connections, the migration files and checksums, the
# catalogue). Its answer is now remembered for a few seconds, per process, success or failure. Read at CALL time so a test or an
# operator signal can change it; 0 turns the cache off (the clinical test suite pins 0, so state changes between calls are seen).
_READYZ_CACHE_ENV = "CLINICAL_READYZ_CACHE_SECONDS"
_DEFAULT_READYZ_CACHE_SECONDS = 5.0
# Opt-in: with CLINICAL_READYZ_MINIMAL=1 a 503 body is `{"status": "not_ready"}` with no reason or detail. OFF by default, because
# the documented design reports the state "by name" to the operator and many existing checks read it; see the register entry.
_READYZ_MINIMAL_ENV = "CLINICAL_READYZ_MINIMAL"


def _readiness_cache_seconds() -> float:
    raw = os.environ.get(_READYZ_CACHE_ENV, "").strip()
    if not raw:
        return _DEFAULT_READYZ_CACHE_SECONDS
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"{_READYZ_CACHE_ENV}={raw!r} is not a number of seconds.") from None
    if not (0 <= value <= 300):
        raise ValueError(f"{_READYZ_CACHE_ENV}={value} must be between 0 and 300 seconds.")
    return value


def _readyz_minimal() -> bool:
    return os.environ.get(_READYZ_MINIMAL_ENV, "").strip().lower() in {"1", "true", "yes"}


class _ReadinessCache:
    """
    One remembered probe outcome, single-flight. The lock is held WHILE the probe runs, so a burst of concurrent callers causes ONE
    probe, not one each: the others wait for it (bounded by the probe's own connect timeouts) and then read its answer. The key is
    the pair of DSNs, so a changed configuration is never answered from a result computed for another one. `clock` is injectable.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._key: object = None
        self._at = 0.0
        self._has_value = False
        self._value: Optional[Tuple[str, str]] = None

    def get(
        self, key: object, ttl_seconds: float, compute: Callable[[], Optional[Tuple[str, str]]]
    ) -> Optional[Tuple[str, str]]:
        if ttl_seconds <= 0:
            return compute()
        with self._lock:
            now = self._clock()
            if self._has_value and self._key == key and 0 <= now - self._at < ttl_seconds:
                return self._value
            value = compute()
            self._key, self._value, self._has_value, self._at = key, value, True, self._clock()
            return value

    def clear(self) -> None:
        """For tests."""
        with self._lock:
            self._has_value = False
            self._key = None


_READINESS_CACHE = _ReadinessCache()

# w132 fix A. Read at import, once, so the served surface cannot change under
# a running process. "1", "true" and "yes" are accepted; anything else, and
# the absence of the variable, leaves all four documentation routes unmounted.
_DOCS_ENV = "CLINICAL_ENABLE_DOCS"
_DOCS_ENABLED = os.environ.get(_DOCS_ENV, "").strip().lower() in {"1", "true", "yes"}

# VF-07 / B8: an invalid reverse-proxy trust setting (a malformed CIDR, `*`, `0.0.0.0/0`) REFUSES TO START the service, with the
# reason. The request-time parser silently drops what it cannot read, which would leave the service running with no trusted
# proxy and nothing saying so (clinical/trusted_proxies.py). `/readyz` repeats the check.
trusted_proxies.require_valid_configuration()
# Migration 0049: the GEPER support contact (`CLINICAL_SUPPORT_EMAIL`, default support@geper.in) must be one email address, or the service REFUSES TO
# START, with the setting's name. `/readyz` repeats the check.
support_tickets.require_valid_configuration()
# HOSPITAL NETWORK ONLY (migration 0051): the setup networks (`CLINICAL_STAFF_SETUP_NETWORKS`) are held to the same rule as the trusted proxies: a
# malformed entry, a wildcard, a /0 or the unspecified address REFUSES TO START the service, with the reason. `/readyz` repeats the check.
staff_network.require_valid_configuration()

# QA audit BE-005: a remote database DSN without sslmode=verify-full refuses to start (clinical/db_transport.py); `/readyz` repeats the check.
from clinical import db_transport as _db_transport  # noqa: E402

_db_transport.require_valid_configuration()

# VF-11: the final-artefact store talks to Amazon S3 only; an ambient AWS_ENDPOINT_URL (or the test-only override) in a configured
# production process is refused at start-up. `/readyz` repeats the check.
from clinical import artifact_store as _artifact_store_startup  # noqa: E402

_artifact_store_startup.require_no_endpoint_override()

# D-09 (two distinct custodians for key access): a PARTIAL or INVALID TOTP key-share configuration (one share only, unreadable files, shares
# that do not combine, or the old single key set beside them) REFUSES TO START the service. `/readyz` repeats the check and also reports a
# key that is not configured at all.
from clinical import key_custody as _key_custody_startup  # noqa: E402

_key_custody_startup.require_valid_configuration()
# QA audit BE-002: an optional key-management provider (clinical/kms.py). Unset is valid; a malformed value refuses to start.
from clinical import kms as _kms_startup  # noqa: E402

_kms_startup.require_valid_configuration()
# 0061 / INDIA DATA RESIDENCY: a region outside India, or an SMS gateway that does not say where it keeps a patient's
# number and one-time code, REFUSES TO START. A wrong region is otherwise invisible -- the service works and the data is
# simply in the wrong country. Nothing configured is nothing to refuse, so development and the tests are unaffected.
from clinical import data_residency as _data_residency_startup  # noqa: E402

_data_residency_startup.require_india()

app = FastAPI(
    title="GEPER Clinical API",
    version="1.0.0",
    description="Clinical ordering, consent and exception handling.",
    # None UNMOUNTS the route. The schema is still built on demand by
    # `app.openapi()`, so the response models and docstrings below are intact
    # and a developer with the flag set sees exactly what they saw before.
    docs_url="/docs" if _DOCS_ENABLED else None,
    redoc_url="/redoc" if _DOCS_ENABLED else None,
    openapi_url="/openapi.json" if _DOCS_ENABLED else None,
    # ONB-64: Origin / Sec-Fetch-Site rule for every state-changing request, as an application-level DEPENDENCY (not middleware: AUTH-11).
    # QA-OBS-004: remember the client address (trusted-proxy aware) and User-Agent so every audit row written while serving the request carries them.
    dependencies=[Depends(require_same_origin), Depends(capture_client_context)],
)

app.include_router(router)

# w130. The patient portal, mounted ALONGSIDE the staff router and never
# through it. Its routes depend on _get_patient_session, which is a separate
# dependency reading a separate cookie and validating against a separate
# session table -- clinical.endpoints._get_session is neither imported by it
# nor widened. See clinical/portal_endpoints.py for why the alternative (one
# dependency accepting either principal) is the cheap move that silently
# destroys per-patient isolation.
app.include_router(portal_router)

# w132. The authentication surface: POST /auth/login and POST /portal/login,
# in ONE module with NO router prefix, each route declaring its full path.
# Two routes rather than one because the route is what names the principal —
# a combined endpoint could not avoid disclosing which credential store an
# address lives in, on a timing channel that no equalisation inside either
# method reaches. See clinical/auth_endpoints.py.
#
# Mounted alongside, never through: it adds no dependency to the two routers
# above, and neither of them imports it.
app.include_router(auth_router)

# w132c. `POST /auth/logout`. It is a SECOND, UNPREFIXED router out of
# clinical/endpoints.py rather than a third route in auth_endpoints.py,
# because logout is the one authentication act that CONSUMES a session
# instead of minting one — it depends on `_get_session`, which lives there,
# and `auth_endpoints.py` is pinned by a structural guard not to import
# either session dependency. `POST /portal/logout` is on `portal_router`
# above for the mirror reason: `_get_patient_session` lives in that file.
app.include_router(session_router)

# w152 (WAVE 2). THE ADMINISTRATIVE SURFACE, and it is the first one this
# service has ever had: at e1be7ab the seventeen production routes contained
# ZERO administrative ones, which is why fourteen domain capabilities were
# unreachable for the SAME reason — no route.
#
# Mounted ALONGSIDE, never through, exactly as the portal and auth routers
# are. It adds no dependency to any router above and none of them imports it.
# What it DOES import, deliberately, is `clinical.endpoints`'s `_get_session`
# and `_get_data_access`: the administrative routes authenticate with the
# SAME staff dependency as the exception routes and authorise through the
# SAME `DataAccess._require_role` inside the same domain methods. A second
# copy of either would be a second security policy, and the weaker one would
# be the one nobody reads.
#
# CORRECTION (IDN-21): the paragraph below records the state when it was written. The first-Administrator deadlock it
# names has since been closed by `clinical/provision.py` (`python -m clinical.provision`, which creates an organisation
# and its first Administrator through `DataAccess.provision_organisation`; w153/w165). These routes ARE reachable in a
# deployment that has been provisioned; they are still unreachable on a fresh database before that step.
#
# NOTHING HERE IS REACHABLE BY A REAL DEPLOYMENT YET. Every administrative
# route requires an Administrator or an Auditor, and no production path makes
# the first one — `assign_role` requires an existing Administrator and is the
# only human-role writer. That deadlock is Wave 3's. Until it lands these
# routes are IMPLEMENTED + UNREACHABLE and are classified that way.
app.include_router(admin_router)

# w157 (WAVE 7). THE LABORATORY BENCH SURFACE -- the Sample and QC stages of
# the `Order -> ... -> Report` chain, and the first routes this service has
# ever served for any operational stage of it.
#
# Measured at 764d646 by an ALIAS-RESOLVING ast.Call census over every non-test
# module: `receive_sample` and `record_qc` each had ZERO production call sites,
# while both were gated, state-checking, audited and tested at the domain
# layer. The missing link was the outermost one, as it was in thirteen of the
# fourteen capabilities w150 counted.
#
# Mounted ALONGSIDE, never through, exactly as the portal, auth and
# administrative routers are. It adds no dependency to any router above and
# none of them imports it. What it DOES import is `clinical.endpoints`'s
# `_get_session`/`_get_data_access` and `clinical.admin_endpoints`'s three
# refusal helpers -- the SAME staff dependency and the SAME three refusals, so
# there is no second security policy and no second refusal vocabulary.
#
# NEITHER ROUTE IS REACHABLE BY A REAL DEPLOYMENT YET, and the reason is
# upstream of them: the first-administrator deadlock is unchanged, and the
# ORDER stage they act on has no production entry point at all -- `create_order`
# requires a `test_id` foreign key into `tests`, a table with no DataAccess
# writer of any kind. Both are IMPLEMENTED + UNREACHABLE and are classified
# that way. See clinical/workflow_endpoints.py for the full measurement and for
# what this wave STOPPED, release included.
app.include_router(workflow_router)

# Migration 0047: Soma's knowledge base (prototype). Search for any staff role, upload by an Administrator, approval by an Approver; see
# clinical/knowledge_endpoints.py. Procedure documents only, never patient data.
app.include_router(knowledge_router)

# Migration 0049: GEPER SUPPORT. A hospital's Administrator raises and follows support tickets with GEPER (`/admin/support/*`); see
# clinical/support_endpoints.py. GEPER works them on the platform plane (clinical/platform_app.py), never here.
app.include_router(support_router)
# Migration 0051: HOSPITAL NETWORK ONLY. The Administrator's list of the networks the organisation's staff may work from (`/admin/network-ranges`);
# see clinical/staff_network_endpoints.py. The gate itself is a dependency (the staff session dependency and the sign-in pre-check), not middleware.
app.include_router(staff_network_router)
# HOSPITAL COMPUTERS ONLY (migration 0058): the Administrator's computer list; see clinical/staff_computer_endpoints.py. The gate itself sits next to the
# network gate (the staff session dependency and the sign-in check), not in middleware.
app.include_router(staff_computer_router)
# Migration 0052: ASK AN ADMINISTRATOR. Any member of staff reaches their own hospital's Administrators (`/help/administrators`,
# `/help/requests/*`); an Administrator answers, resolves or hands a request on to GEPER (`/admin/staff-requests/*`); see
# clinical/staff_request_endpoints.py.
app.include_router(staff_request_router)
app.include_router(staff_request_admin_router)
# Migration 0056: STAFF ALERTS. Each member of staff's own list of alerts (a failed analysis, a report ready for sign-off, a new order),
# shown on their screen by the hospital portal (`/alerts`); see clinical/staff_alert_endpoints.py and clinical/staff_alerts.py.
app.include_router(staff_alert_router)
# Migration 0060: INDIA PRIVACY. The hospital's data contact (Rule 9) and erasure on approval (s.12(3), Rule 8(2)) for Administrators and
# Legal and Privacy (`/admin/data-contact`, `/admin/data-principal-requests/{id}/erasure-approval`, `/admin/erasures/*`); see
# clinical/privacy_endpoints.py.
app.include_router(privacy_router)

# w162. THE ORDERING CLINICIAN'S SURFACE -- patient registration and consent,
# the two acts that precede an order, and the THIRD prefix this service
# serves.
#
# Measured at 44d624b by an ast.Call census over every non-test module:
# `create_patient`, `record_consent` and `withdraw_consent` each had ZERO
# production call sites AND no `_require_role` of any kind, while each already
# took a Session and bound `org_id` from it. w155 met all three and correctly
# REFUSED to invent a role without a ruling. The human ruled on 2026-09-19 --
# the ordering clinician owns both, not a mandatory Administrator and never a
# Lab Technician -- so the gate is now `_require_role(session, "Orderer")`
# inside each method, as its first executable statement, and these three
# routes are the outermost link that was missing.
#
# WHY A THIRD PREFIX rather than `/admin` or `/lab`: the prefix names the
# SURFACE and never the gate (`/admin/audit` is Auditor, retraction is
# Approver, `/lab` is Lab technician). `/admin` would encode in every access
# log and route census the reading the ruling rejects -- that registering a
# patient is an administrative act -- and `/lab` names the bench, whose role
# the ruling explicitly bars from creating a patient identity. `/clinic` is
# also where the Order stage belongs when the `tests` catalogue unblocks it.
#
# Mounted ALONGSIDE, never through, exactly as every router above. It adds no
# dependency to any of them and none of them imports it. What it DOES import
# is `clinical.endpoints`'s `_get_session`/`_get_data_access` and
# `clinical.admin_endpoints`'s three refusal helpers -- the SAME staff
# dependency and the SAME refusals, so there is no second security policy and
# no second refusal vocabulary.
#
# THE FIRST-ADMINISTRATOR DEADLOCK IS UNCHANGED, so an Orderer session is
# still exactly as reachable as an operator invoking `provision_organisation`
# directly. What has changed is that these three verbs are no longer
# unreachable BY DESIGN. See clinical/clinic_endpoints.py.
app.include_router(clinic_router)

# Stage 3. THE REVIEW SURFACE -- claim, submit, approve, release -- the FOURTH
# prefix this service serves. Mounted ALONGSIDE, never through, like every
# router above: it adds no dependency to any of them and none imports it. It
# imports `_get_session`/`_get_data_access` and the three refusal helpers, so
# there is no second security policy and no second refusal vocabulary. The
# gates are the domain methods'. See clinical/review_endpoints.py.
app.include_router(review_router)

# AUTH-14. THE CREDENTIAL LIFECYCLE: a staff user and a patient change their own password, an Administrator creates a staff account,
# resets a staff or patient password (a hand-over) and clears a lockout. Mounted ALONGSIDE, never through, like every router above.
# See clinical/credential_endpoints.py for the two-connection design and for what is deliberately not here.
app.include_router(credential_router)
app.include_router(credential_admin_router)

# HOSPITAL ONBOARDING (migration 0024, work package WP4; docs/review/ONBOARDING_DESIGN.md 2g and "WP4 tenant HTTP contract"). THE ADMINISTRATOR'S
# INVITATION SURFACE: invite / list / revoke / resend, password-reset invitation, the staff directory with invitation state, the printed identity and
# the administration-activity read. API only: no static mount, no UI route, no middleware (section 6). Mounted ALONGSIDE, never through, like every
# router above; it imports the staff session dependency and the three refusals and holds no second security policy. The token-holder's routes
# (`/auth/activate/*`, `/auth/password-reset/complete`) are served from `auth_router`; the role, deactivation and organisation-profile routes from
# `admin_router`.
app.include_router(onboarding_router)

# Genome Analysis, Phase 1. The CLINICIAN router is always mounted (staff
# dependency, role-gated and audited in the data layer). The PATIENT router is
# mounted ONLY when CLINICAL_ENABLE_PATIENT_GENOME is explicitly set, and even
# then serves no patient genomic data -- see clinical/genome_endpoints.py.
app.include_router(clinic_genome_router)
if patient_routes_enabled():
    app.include_router(portal_genome_router)


# ONE SHAPE FOR AN UNEXPECTED FAILURE. A route that does not catch a database or programming error used to answer with
# Starlette's bare `text/plain` "Internal Server Error", while every refusal the service chooses to make is JSON
# `{"detail": ...}` (found when a raced retraction hit a unique violation no handler maps). This handler gives the
# unexpected case the same JSON shape and NOTHING MORE: no exception text, type, SQL, constraint name or stack trace
# reaches the client. The exception is NOT swallowed: Starlette still re-raises it after sending this response, so the
# server log keeps the full traceback (and `@auditable` has already written its `error` audit row). Routes that choose a
# more specific error (the `/exceptions` routes name the exception TYPE, pinned by test_w129) keep it: they raise
# HTTPException, which this handler never sees.
@app.exception_handler(Exception)
async def _unexpected_failure(request, exc) -> JSONResponse:  # noqa: ARG001
    return JSONResponse(status_code=500, content={"detail": "Internal Server Error"})


# BE-021. A unique index the database enforces is a CONFLICT, not a server fault: any UniqueViolation that reaches here (two requests racing to create the same
# thing, one path that has no handler of its own) is answered 409 `{"detail":"conflict"}`, with the constraint name logged for the operator and none of it sent
# to the caller. Registered for the specific class, so it wins over the generic 500 above. clinical/conflict_handler.py.
@app.exception_handler(psycopg.errors.UniqueViolation)
async def _unique_conflict(request, exc) -> JSONResponse:  # noqa: ARG001
    return unique_violation_response(exc)


# A REQUEST BODY NESTED THOUSANDS OF LEVELS DEEP exhausts the interpreter's recursion limit inside the JSON / validation machinery and used to surface as the 500
# above, from every route that takes a body, authenticated or not (found by the platform plane's hostile-input census and reproduced on this app by
# `test_onb_http_structural.py`). It is a malformed REQUEST, not a server fault: 422, one fixed body, nothing of the input. It is not middleware (an exception
# handler, like the one above). Only a request that CARRIES a body is answered this way: a `RecursionError` anywhere else is a defect and stays the 500 (and is
# re-raised, so the server log keeps the traceback).
# HOSPITAL NETWORK ONLY (migration 0051, clinical/staff_network.py). A staff request, sign-in or session from outside the organisation's network: 403 with
# the fixed message and a stable code (`outside_hospital_network`, `hospital_network_not_configured`), in the shape of the coded errors
# (`review_endpoints.CodedErrorResponse`). Raised by the staff session dependency, the sign-in pre-check and the data layer's mint-time check; nothing
# else is in the body (no address, range or organisation). An exception handler, like the two above: not middleware.
@app.exception_handler(StaffNetworkRefusedError)
async def _outside_hospital_network(request, exc) -> JSONResponse:  # noqa: ARG001
    return JSONResponse(
        status_code=403, content=staff_network.refusal_body(exc.code), headers={"Cache-Control": "no-store"}
    )


# HOSPITAL COMPUTERS ONLY (migration 0058, clinical/staff_computers.py): a staff sign-in or session from a browser that is not one of the
# organisation's registered computers (`computer_not_registered`), or a non-Administrator while the organisation has none (`computers_not_set_up`).
# A subclass of the network refusal (so every path that lets that one through lets this one through); its own handler for its own message.
@app.exception_handler(StaffComputerRefusedError)
async def _not_a_hospital_computer(request, exc) -> JSONResponse:  # noqa: ARG001
    return JSONResponse(
        status_code=403, content=staff_computers.refusal_body(exc.code), headers={"Cache-Control": "no-store"}
    )


@app.exception_handler(RecursionError)
async def _too_deeply_nested(request, exc) -> JSONResponse:
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        raise exc
    return JSONResponse(status_code=422, content={"detail": "invalid_request"})


@app.get("/", include_in_schema=False)
async def root() -> Dict[str, str]:
    """
    A landing response so a browser visiting the bare address sees that the service
    is up instead of FastAPI's generic 404. It states nothing about the database,
    the version or the routes: that is `/readyz`'s job, and the route list stays
    unpublished (see `_DOCS_ENABLED`).
    """
    return {"service": "geper-clinical", "status": "running"}


@app.get("/healthz", tags=["health"], summary="Liveness probe")
async def healthz() -> Dict[str, str]:
    """
    Is this PROCESS alive? Nothing more, and the docstring says so because the
    temptation is to make it say more.

    It deliberately touches no dependency. A liveness probe that fails when
    the database is down tells the orchestrator to restart a healthy process,
    which cannot fix the database and will restart every replica in a loop.
    """
    return {"status": "alive"}


@app.get("/readyz", tags=["health"], summary="Readiness probe (touches the database)")
def readyz() -> JSONResponse:
    """
    Can this SERVICE actually serve? Returns 503 when it cannot, and names
    which of the three ways it failed.

    Checked in order, because each step is meaningless without the one before:
      1. `CLINICAL_DSN` is configured at all;
      2. a connection can be opened and `SELECT 1` answered;
      3. the schema is present -- otherwise Postgres is up and this is not the
         clinical database;
      4. the schema is at the VERSION this code was written for (w126m).

    WHY STEP 4 EXISTS, AND IT IS THE WHOLE OF THIS WAVE'S PRODUCTION CHANGE.
    `_SENTINEL_TABLE` is `sessions`, and `sessions` exists in every variant of
    this schema there has ever been -- it is a baseline table no held change
    touches. So steps 1-3 answered 200 for EVERY wrong pairing of code and
    database: a service whose code names a column its database does not have
    reported healthy to Docker's HEALTHCHECK and to any orchestrator, and then
    failed the reads that column is in. Step 3 detects ABSENCE; it has never
    been able to detect a VERSION, and the two are different questions.

    Step 4 asks `clinical/migrate.py` instead, which answers from the
    migration history AND from `pg_catalog` -- so a database that is behind,
    that has never been migrated, whose migration files have been edited since
    they ran, or whose history claims an object the catalog does not have, is
    all reported NOT ready, each by its own name.

    IT DETECTS, IT DOES NOT FIX. Migrating needs privileges the entire
    GRANT/REVOKE block exists to deny `clinical_app`, and `clinical_app` is
    what this connection is. `python -m clinical.migrate` is the other half
    and it is run by an operator with the administrative DSN.

    THE 200 BODY IS UNCHANGED, deliberately: this is a probe other things
    parse, and a new field in the ready response is endpoint behaviour that
    nothing asked to change. Everything new here is a 503.
    """
    from clinical import tenancy

    # VF-07 / B8: a reverse-proxy trust setting that is invalid fails readiness by name (it also refuses to start the service).
    proxy_problems = trusted_proxies.configuration_problems()
    if proxy_problems:
        return _not_ready("trusted_proxies_invalid", "; ".join(proxy_problems))
    # Migration 0049: the GEPER support contact address (it also refuses to start the service).
    support_problems = support_tickets.configuration_problems()
    if support_problems:
        name = (
            "support_email_invalid"
            if support_problems[0].startswith(support_tickets.SUPPORT_EMAIL_ENV)
            else "support_settings_invalid"
        )
        return _not_ready(name, "; ".join(support_problems))
    # Migration 0051: the hospital-network setup networks are held to the same rule (they also refuse to start the service).
    network_problems = staff_network.configuration_problems()
    if network_problems:
        return _not_ready("staff_setup_networks_invalid", "; ".join(network_problems))

    # VF-11: an ambient S3 endpoint override (AWS_ENDPOINT_URL...) or the test-only override in a production configuration, or a
    # half-configured final-artefact store, is NOT READY. Pure configuration check: it does not touch the network.
    from clinical import artifact_store as _artifact_store

    store_problem = _artifact_store.configuration_problem()
    if store_problem:
        return _not_ready("artifact_store_misconfigured", store_problem)

    # D-09: the TOTP key must be configured as TWO shares from two custodians, combining to a valid key (the old single key is not
    # accepted in production). Pure configuration check: it reads the two files and touches nothing else. Names the check, never a value.
    from clinical import kms as _kms

    key_problem = (
        _kms.key_readiness_problem()
    )  # KMS off: the share design as before; KMS on: the provider must be usable and the shares are optional
    if key_problem:
        return _not_ready(*key_problem)

    # QA audit BE-005: the same rule as at start-up, so a probe says so by name.
    from clinical import db_transport as _db_transport_ready

    transport_problem = _db_transport_ready.readiness_problem()
    if transport_problem:
        return _not_ready(*transport_problem)

    # DATA-11 cutover: the probe connects as the REQUEST role (the one that serves), and, in the bound architecture, also proves the
    # AUTHENTICATOR role's DSN is configured and answers -- a service that can read but cannot log anyone in is not ready.
    dsn = tenancy.dsn_for("web")
    if not dsn:
        return _not_ready("dsn_not_configured", f"{tenancy.dsn_env_name('web')} is not set.")
    auth_dsn = None if tenancy.legacy_requested() else tenancy.dsn_for("auth")
    if not tenancy.legacy_requested() and not auth_dsn:
        return _not_ready("dsn_not_configured", f"{tenancy.dsn_env_name('auth')} is not set.")

    # AUTH-12: the probe runs at most once per `CLINICAL_READYZ_CACHE_SECONDS` (default 5; 0 disables) per process and the other
    # callers in the window get the same answer, success or failure. It used to open one or two connections and read the migration
    # files and catalogue on EVERY call, and it is anonymous, so a loop of probes was a loop of database work.
    outcome = _READINESS_CACHE.get((dsn, auth_dsn), _readiness_cache_seconds(), lambda: _probe_database(dsn, auth_dsn))
    if outcome is None:
        return JSONResponse(status_code=200, content={"status": "ready", "database": "ok", "schema": "ok"})
    reason, detail = outcome
    return _not_ready(reason, detail)


def _probe_database(dsn: str, auth_dsn: Optional[str]) -> Optional[Tuple[str, str]]:
    """The probe itself: None when the service can serve, else (reason, detail). Opens its own short-lived connections."""
    import psycopg

    state = None
    try:
        with psycopg.connect(dsn, connect_timeout=_PROBE_CONNECT_TIMEOUT_SECONDS) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
                cursor.fetchone()
                cursor.execute("SELECT to_regclass(%s)", (_SENTINEL_TABLE,))
                row = cursor.fetchone()
            if row is not None and row[0] is not None:
                # Its own try: a failure HERE is not the database being
                # unreachable, and labelling it that way would send an
                # operator to look at the network. Either way it is 503 --
                # a probe that cannot establish the version must not report
                # ready, which is the same fail-closed rule as the rest.
                try:
                    state = migrate.inspect_state(connection)
                except Exception as exc:  # noqa: BLE001
                    return ("schema_state_unreadable", type(exc).__name__)
    except Exception as exc:  # noqa: BLE001 -- a probe reports every failure as not-ready
        # The exception TYPE, never its text: a DSN can carry a password and a
        # libpq error message quotes the connection string back.
        return ("database_unreachable", type(exc).__name__)

    if auth_dsn:
        try:
            with psycopg.connect(auth_dsn, connect_timeout=_PROBE_CONNECT_TIMEOUT_SECONDS) as auth_connection:
                auth_connection.execute("SELECT 1").fetchone()
        except Exception as exc:  # noqa: BLE001
            return ("auth_database_unreachable", type(exc).__name__)

    if row is None or row[0] is None:
        return (
            "schema_missing",
            f"connected, but table {_SENTINEL_TABLE!r} does not exist; run clinical.bootstrap.",
        )

    # w126m. `state.reason` and `state.detail` name migration versions and
    # object names out of this repository's own files -- never a DSN, never a
    # row, never a credential.
    if state is not None and not state.ok:
        return (state.reason or "schema_not_ready", state.detail or "")

    return None


def _not_ready(reason: str, detail: str) -> JSONResponse:
    """503, not 200-with-a-status-field: an orchestrator reads the code."""
    if _readyz_minimal():
        # AUTH-12: the anonymous body says only that the service is not ready. The reason and detail (a missing setting's name,
        # an exception type, a migration version; never a DSN or a row) go to the server log instead, where only an operator reads them.
        _LOG.warning("readiness probe: not ready: %s: %s", reason, detail)
        return JSONResponse(status_code=503, content={"status": "not_ready"})
    return JSONResponse(
        status_code=503,
        content={"status": "not_ready", "reason": reason, "detail": detail},
    )


# QA-F08: declare the answers the routes give that they did not document (FastAPI's body-parse 400, now with `code`,
# and the per-route statuses in clinical/openapi_contract.py). Last, so every route above is mounted. Declarations only.
from clinical import openapi_contract  # noqa: E402

openapi_contract.apply(app)
