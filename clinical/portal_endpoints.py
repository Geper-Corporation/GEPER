"""
clinical/portal_endpoints.py
────────────────────────────
THE PATIENT PORTAL SURFACE (w130). A separate router, a separate dependency,
a separate cookie, a separate session table — and NO WIDENING of
`clinical.endpoints._get_session`.

WHY A SEPARATE DEPENDENCY, STATED FIRST BECAUSE IT IS THE CHEAP MOVE THAT
DESTROYS THE DESIGN. The quickest way to serve a patient would be to widen
`_get_session` to accept either principal, or to point a patient session at an
existing staff route such as the held `GET /patients/{patient_id}/
variant-trends`. Either yields a working portal in which patient A reads
patient B's data by editing a URL, because every staff route takes the
resource id from the caller and binds only `org_id`. That version passes
essentially every test anybody would think to write: measured on this wave,
the argument-bound data layer passed 41 of 46.

So: a patient session reaches a DIFFERENT dependency and a DIFFERENT handler,
and the handlers below take no patient identifier from the request in any
form — not from the path, not from the query string, not from a body, not from
a header.

WHAT IS NOT HERE, AND WHY EACH ABSENCE IS DELIBERATE:

  * NO LOGIN ROUTE **IN THIS FILE** — and the reason has changed, so it is
    rewritten rather than left standing (w138, Rule 3: fix the claim).

    WHAT THIS PARAGRAPH USED TO SAY, AND WHY IT IS NOW FALSE: "There is no
    HTTP authentication endpoint in this repository for ANYONE." That was
    true at w130 and is FALSE from w132 onwards — `POST /auth/login` and
    `POST /portal/login` are both served, from `clinical/auth_endpoints.py`.
    Leaving the old sentence here was the live hazard: this is the file an
    implementer opens to add a patient route, and its header told them the
    patient login route they were about to duplicate did not exist.

    THE ORIGINAL REASONING SURVIVED INTACT AND IS WHY THE ROUTE IS NOT HERE.
    Adding the first HTTP login for patients only would have made the patient
    surface the reference implementation for staff authentication over HTTP,
    which is a decision about the whole service. w132 did not do that: it
    added BOTH routes, in ONE module, over ONE mechanism, so that neither is
    the other's precedent. `auth_endpoints.py`'s own header records the rest —
    why a single combined route would be a timing oracle, and why the two
    handlers must never consult each other's store.

    WHAT REMAINS ABSENT HERE, unchanged: any route in THIS router that
    authenticates. A patient session arrives already minted.
  * NO REGISTRATION ROUTE. Enrolment is a staff act (decision 4), performed
    through `enrol_patient_login` by an authenticated staff Administrator.
    A public self-registration route would be the first session-free method
    ever reachable over HTTP in this repository.
  * STILL NO REPORT CONTENT, AND w135 ADDED TWO ROUTES WITHOUT CHANGING THAT
    — so the paragraph is rewritten rather than left standing (Rule 3: fix
    the claim), because what it says is still true and what it implies no
    longer is.

    UNCHANGED AND RE-COUNTED AT d6246cd: `reports` has no content column. Its
    columns are org_id, id, interpretation_id, created_at, created_by, state,
    approver_id, approved_at, content_hash, tombstoned_at, tombstoned_by and
    retention_days. A row there is a governance record ABOUT a document, not
    the document; the document is rendered outside this schema by
    geper/report/clinical_report_builder.py and stored nowhere in it.

    AND `get_interpretation` IS STILL NOT THE SUBSTITUTE, which is the whole
    reason this paragraph is kept: it returns the entire raw `run_document`
    with NO report-state check, so routing a patient through it would hand
    over the unapproved pipeline output of a DRAFT. Neither route below
    touches `interpretations`, `vcfs`, `variants` or `run_document`, and
    neither returns an `interpretation_id` — the handle that would make that
    bypass one route away instead of zero.

    WHAT w135 DID ADD: `GET /portal/me/reports` and
    `GET /portal/me/reports/{report_id}`, carrying metadata and release state
    and nothing else, because metadata and release state are the whole of what
    this model stores about a released report. No content storage was
    invented to make the surface look richer.

    AND w136 ADDED `GET /portal/me/trends` WITHOUT CHANGING THAT EITHER.
    The held trends work builds a series of ACMG CLASSIFICATIONS out of raw
    `run_document`; it is not served here, and the refusal is the same one
    stated two paragraphs up, unreversed. What IS served is a series whose
    points are the patient's own RELEASED REPORTS, in first-delivery order,
    with the amendment edge between them — the same fields the two w135
    routes already carry, plus one supersession edge whose both ends are
    reports the same response already lists. It exposes no new class of
    information, and its node key is a `report_id`, which is the object
    retraction attaches to. See `PortalTrendPoint` and the long note above
    `DataAccess._MY_RELEASED_REPORTS_SQL`.
  * NO TRENDS ROUTE THAT TAKES A PATIENT IDENTIFIER, and this is the one
    absence this file's design most depends on. The held
    `GET /patients/{patient_id}/variant-trends` is a STAFF route on a STAFF
    router with a STAFF dependency; nothing in this wave mounted it here,
    widened `_get_session`, or gave any handler in this file a patient
    parameter in any channel.
  * NO TRANSLITERATED STATUS. `orders.state` still does not appear here and
    never will: three of its seven values have no writer, and `sample_awaited`
    is written AFTER the specimen arrives, so the column's vocabulary is
    inverted as well as stalled. w134 adds a DERIVED `stages` list instead —
    six stages, each carrying a value the repository's writers support — and
    `clinical.data_access.derive_order_stages` records the census and the
    refusals value by value. No status column was added, no status table, and
    no transition: the derivation is a pure function over a tally of rows that
    already exist.
"""

from __future__ import annotations

import re
import uuid
from typing import List, Literal, Optional, Union

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from clinical import password_policy as _password_policy
from clinical import patient_summary_pdf as _summary_pdf
from clinical.data_access import (
    GENERIC_AUTH_ERROR,
    DataPrincipalRequestError,
    GuardianConsentRequired,
    AuthenticationError,
    AuthorizationError,
    DataAccess,
    NotFoundError,
    PatientSession,
    portal_report_is_replaced,
    portal_report_is_withdrawn,
)
from clinical.endpoints import _anonymous_refusal, _clear_session_cookie, _credential, _get_data_access
from clinical.route_classes import PrivateRoute

router = APIRouter(prefix="/portal", tags=["portal"], route_class=PrivateRoute)

_CORRELATION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _correlation_id(request: Request) -> str:
    """D5: the id that ties an audit row to the request that caused it. The caller's `X-Request-ID` / `X-Correlation-ID` is used only
    if it is a short token of safe characters (it ends up in an append-only row); anything else, or none, gets a fresh id."""
    for name in ("x-request-id", "x-correlation-id"):
        value = request.headers.get(name)
        if value and _CORRELATION_ID_RE.match(value):
            return value
    return uuid.uuid4().hex


# A DISTINCT COOKIE NAME. The staff cookie is `clinical_session`. The two id
# spaces are different TABLES, so presenting one where the other is expected
# already fails to find anything — the distinct name means the browser does not
# send a staff session to the portal by accident in the first place.
_PATIENT_SESSION_COOKIE = "clinical_patient_session"


class PortalDataHeld(BaseModel):
    """DPDP s.11(1)(a): counts per class of record this service holds about the patient (counts only, never content)."""

    identity_record: int
    external_identifiers: int
    test_orders: int
    samples: int
    variant_files: int
    interpretations: int
    reports: int


class PortalConsentSummary(BaseModel):
    scope: str
    recorded_at: str
    status: Literal["active", "withdrawn", "superseded"]
    withdrawn_at: Optional[str] = None


class PortalRecipientSummary(BaseModel):
    """DPDP s.11(1)(b): one recipient a report of this patient's was released to, from `release_events`."""

    recipient: str
    release_count: int
    first_released_at: str
    last_released_at: str


class PortalProcessorEntry(BaseModel):
    name: str
    role: str
    data_shared: str


class PortalProcessorsDeclaration(BaseModel):
    """The deployment's DECLARED Data Processors. `declared: false` means none was declared, which is NOT "nobody"."""

    declared: bool
    declared_by_deployment: bool
    entries: List[PortalProcessorEntry]


class PortalDataPrincipalSummary(BaseModel):
    """
    INDIA-READINESS / DPDP Act 2023 s.11 (docs/india_readiness/06_DPDP_GAP_CLOSURE.md, gap G-3). A summary the patient can
    request at any time. It is engineering support for the right, not a determination that the right is met: data held
    outside this database is not counted, and processors are as declared by the deploying hospital.
    """

    patient_id: str
    record_created_at: str
    held: PortalDataHeld
    genomic_file_retention_days: List[int]
    consents: List[PortalConsentSummary]
    released_to: List[PortalRecipientSummary]
    processors: PortalProcessorsDeclaration
    scope_notice: str


class PortalDataPrincipalRequestBody(BaseModel):
    """DPDP ss.12-14: a request the patient makes about their own data. `kind` is one of DATA_PRINCIPAL_REQUEST_KINDS."""

    kind: str
    details: str


class PortalDataPrincipalRequestEvent(BaseModel):
    event: str
    recorded_at: str
    note: str


class PortalDataPrincipalRequest(BaseModel):
    request_id: str
    kind: str
    channel: str
    details: str
    submitted_at: str
    due_by: str
    status: str
    overdue: bool
    events: List[PortalDataPrincipalRequestEvent]
    # Only an `order_cancellation` request names an order (migration 0039); null for every other kind.
    order_id: Optional[str] = None


PORTAL_DATA_PRINCIPAL_REQUEST_NOTICE = (
    "Your request has been recorded and will be answered by your hospital's data protection contact person. Recording a "
    "request does not by itself correct, erase or withdraw anything. The date it is due is shown on the request; how long each "
    "kind of request takes is listed at /portal/me/request-timelines."
)


PORTAL_DATA_SUMMARY_SCOPE_NOTICE = (
    "This summary covers the records this laboratory system holds about you. It does not cover copies held in other "
    "hospital systems. To ask a question, correct your data or make a complaint, contact your hospital's data protection "
    "contact person."
)


class PortalActingAs(BaseModel):
    """INDIA PRIVACY (migration 0060; DPDP Rules 2025, Rule 10): the session is a parent's or guardian's, acting for the child whose record
    this is, until `until` (the day before the child's 18th birthday, or an earlier end of the guardian's authorisation)."""

    kind: Literal["guardian"]
    guardian_name: str
    relationship: str
    until: Optional[str] = None


class PortalPatientResponse(BaseModel):
    """
    The patient's own record. NO IDENTIFIER IS ACCEPTED TO PRODUCE THIS, and
    the fields are the whole of what a `patients` row holds -- plus `acting_as`, which is about the SESSION: null for the patient's
    own login, and who is acting for a guardian's login (migration 0060).
    """

    patient_id: str
    name: str
    dob: str
    sex: str
    acting_as: Optional[PortalActingAs] = None


class PortalStage(BaseModel):
    """
    One derived stage of one order, and the value derived for it.

    TWO PLAIN STRINGS, NOT AN ENUM CLASS, and not because an enum would be
    hard. The permitted values live in ONE place — `PORTAL_STAGES` and
    `PORTAL_STAGE_STATES` in `clinical.data_access`, beside the writer census
    that justifies each of them. A second enumeration here would be a second
    place to add a value, and the whole point of this wave is that a value is
    added only when a writer for it has been counted first.
    """

    stage: str
    state: str


class PortalProgress(BaseModel):
    current_stage: str
    situation: str
    message: str
    attention: str


class PortalOrderItem(BaseModel):
    """
    One of the patient's test orders.

    THERE IS STILL NO `status` FIELD, AND ITS ABSENCE IS STILL THE POINT — the
    same shape as ResolutionRequest's missing `actor` in clinical/endpoints.py.
    `orders.state` is not returned, not renamed and not transliterated: three
    of its seven declared values (in_progress, reported, closed) are written by
    no code anywhere, so an order stalls at `sample_awaited`; and w134 counted
    the sharper reason, which is that `sample_awaited` is itself written AFTER
    the specimen arrives. Rendering that column would tell a patient whose
    sample is already sequenced that the laboratory is still waiting for it.

    `stages` IS NOT THAT COLUMN UNDER ANOTHER NAME (w134). It is derived, by
    `clinical.data_access.derive_order_stages`, from counts of rows that
    already exist and two timestamps; every value it can emit has a writer
    counted in that function's header, and the seven writerless values appear
    nowhere in it. Where the underlying state does not support the three-state
    distinction, the stage does not emit the missing value: `sample` and
    `analysis` are NEVER `in_progress`, because this platform never observes
    them that way.
    """

    order_id: str
    created_at: str
    placed_at: Optional[str] = None
    cancelled_at: Optional[str] = None
    # Why the hospital cancelled it, in the words it recorded; None when it recorded none (the portal then says it is not sure).
    cancellation_reason: Optional[str] = None
    stages: List[PortalStage] = []
    # Where the order is, in plain words, derived from `stages` alone (`describe_order_progress`): the stage it is waiting at, which fixed
    # sentence applies, the sentence, and whether it has stopped for a reason the patient must be told about. No record's free text is in it.
    progress: Optional[PortalProgress] = None
    # The two milestone times that are recorded as such (None until they exist): the first sample's arrival and the last QC verdict.
    sample_received_at: Optional[str] = None
    qc_recorded_at: Optional[str] = None
    # A report released to the patient was later withdrawn and no current one has replaced it (the test must not read "in progress").
    report_withdrawn: bool = False


class PortalSummaryItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    analysis_type: str
    title: str
    state: str
    text: str


class PortalReportSummary(BaseModel):
    """
    Option B1: the sealed plain-language summary of ONE released report. Fixed sentences only (clinical/patient_summary.py): no gene, no variant, no
    classification, no clinician or approver name, no hash. Served only when the deployment switch is on and the sealed text still matches the report
    that was approved; every other case is the same anonymous refusal as an unknown report.
    """

    model_config = ConfigDict(extra="forbid")

    report_id: str
    released_at: str
    template_version: str
    items: List[PortalSummaryItem]
    next_steps: str
    limits: str


class PortalReportItem(BaseModel):
    """
    One RELEASED report of the patient's own — the whole of it.

    FOUR FIELDS, AND THE SHORTNESS IS STILL THE MEASUREMENT, NOT AN OMISSION.
    `reports` has no content column, so there is no document here to withhold
    half of: what this model stores about a released report is that it exists,
    which test it came from, and when it was first delivered. That is these
    three fields.

    NO `interpretation_id`, NO `content_hash`, NO APPROVER, NO `state`. Each
    refusal has its own reason and they are recorded beside the query, in
    `DataAccess.list_my_released_reports`, so the justification cannot ship
    separately from the thing it justifies. The first is the one that matters:
    an interpretation id addresses the raw `run_document`, and
    `get_interpretation` reads that with no report-state check whatsoever.

    `released_at` IS THE FIRST DELIVERY, not the most recent. Releasing the
    same report to a second consumer inserts a second `release_events` row
    (see `_release_report`) and must not change what the patient is told about
    when their own report was issued — the same anchor the retention clock
    uses, ruling D3.

    `is_retracted` — w148, human decision 1: "patient-facing report responses
    must expose a simple retraction status/flag. Do NOT expose internal
    retraction reasons, internal review details, or `replacement_report_id`."
    So the flag is a BOOLEAN and the model has no fifth field: no `reason`, no
    `retracted_by`, no `retracted_at`, no `retracted_from_state`, no
    `replacement_report_id`. All five exist on the row the query already
    touches and all five are deliberately left there — see
    `DataAccess.list_my_released_reports`, whose refusal list carries the
    reason for each, so the justification cannot ship separately from the
    thing it justifies.

    IT IS REQUIRED, NOT DEFAULTED. A handler that forgot to pass it would
    raise here rather than quietly telling every patient that nothing has
    been retracted — which is the wrong answer that every absence test and
    every isolation test in w135 and w136 would pass.
    """

    report_id: str
    order_id: str
    released_at: str
    is_retracted: bool


# RPT-19 (founder decision, final). What a patient is shown IN PLACE OF a report that has been withdrawn (retracted). ONE fixed text,
# the same for every withdrawn report: it says the report was withdrawn and is no longer valid and where to turn. It is NOT built
# from the report, the retraction reason, the retractor, the approver or any finding, so it cannot carry any of them.
PORTAL_REPORT_WITHDRAWN_NOTICE = (
    "This report has been withdrawn by the laboratory and is no longer valid. Please do not rely on it. "
    "Contact the laboratory or your clinician for more information."
)


class PortalWithdrawnReportItem(BaseModel):
    """
    DATA-16 / RPT-19. The whole of what a patient is told about a WITHDRAWN report, on the list and on the single read alike.

    FIVE FIELDS AND NO MORE: `status` (always "withdrawn"), the fixed `notice`, and the three non-clinical facts that let the patient
    recognise WHICH report it was -- its `report_id`, the date it was first released to them and the date it was withdrawn.
    There is NO order id, no `is_retracted` flag (the status says it), no classification, variant, gene, interpretation text, hash,
    approver, retractor, reason or replacement id. The model has no field for any of them, and the handlers build it from the
    three facts and the constant above, never from the report row.
    """

    status: Literal["withdrawn"] = "withdrawn"
    report_id: str
    released_at: str
    withdrawn_at: str
    notice: str = PORTAL_REPORT_WITHDRAWN_NOTICE


def _withdrawn_item(item: dict) -> PortalWithdrawnReportItem:
    return PortalWithdrawnReportItem(
        report_id=str(item["report_id"]),
        released_at=item["released_at"].isoformat(),
        withdrawn_at=item["withdrawn_at"].isoformat(),
    )


# Replaced-report rule (founder decision). What a patient is shown IN PLACE OF a report that a corrected version has replaced. Fixed
# texts, the same for every replaced report, built from nothing of the report, the correction or its reason. The second is used when
# the corrected version is not yet released to the patient, so no link can be given.
PORTAL_REPORT_REPLACED_NOTICE = (
    "This report has been replaced by a corrected version from the laboratory and is no longer current. Please do not rely on it; "
    "use the corrected version instead. Contact the laboratory or your clinician for more information."
)
PORTAL_REPORT_REPLACED_PENDING_NOTICE = (
    "This report has been replaced by a corrected version from the laboratory and is no longer current. Please do not rely on it. "
    "The corrected version is not yet available to you here; contact the laboratory or your clinician for more information."
)


class PortalReplacedReportItem(BaseModel):
    """
    Replaced-report rule, built the way `PortalWithdrawnReportItem` is. The whole of what a patient is told about a report that an
    approved corrected version (an amendment) has REPLACED, on the list and on the single read alike. The original stays in the
    record and stays listed, marked replaced; it is not served as a current report and its summary is not served.

    `replaced_by_report_id` is the corrected version's id, which the patient can open at `/portal/me/reports/{id}`, and it is given
    ONLY when that version is released to this patient and not withdrawn; otherwise it is None and `notice` says the corrected
    version is not yet available. No order id, no classification, finding, hash, approver or amendment reason.
    """

    status: Literal["replaced"] = "replaced"
    report_id: str
    released_at: str
    replaced_at: Optional[str] = None
    replaced_by_report_id: Optional[str] = None
    notice: str = PORTAL_REPORT_REPLACED_NOTICE


def _replaced_item(item: dict) -> PortalReplacedReportItem:
    replaced_by = item["replaced_by_report_id"]
    return PortalReplacedReportItem(
        report_id=str(item["report_id"]),
        released_at=item["released_at"].isoformat(),
        replaced_at=item["replaced_at"].isoformat() if item["replaced_at"] else None,
        replaced_by_report_id=str(replaced_by) if replaced_by else None,
        notice=PORTAL_REPORT_REPLACED_NOTICE if replaced_by else PORTAL_REPORT_REPLACED_PENDING_NOTICE,
    )


class PortalTrendPoint(BaseModel):
    """
    One point in the patient's own report series (w136).

    THE NODE IS A REPORT, NOT AN INTERPRETATION AND NOT A VARIANT, and that
    is the whole reconciliation with the retraction model rather than a
    stylistic choice. Retraction attaches to a `reports` row
    (`report_retractions.report_id` on the held w122 branch); so does
    amendment; so does release. An interpretation-keyed point — which is what
    the held w127 trends work produces — has no retraction status at all,
    because one interpretation carries many reports.

    SIX FIELDS, AND FOUR OF THEM ARE ALREADY ON `PortalReportItem`. The one
    new datum is the supersession edge, and it exposes no new class of
    information: both ends of every edge are reports this same response
    already lists, and an edge whose other end is a report the caller was
    never sent is excluded in the SQL rather than here.

    `superseded_by_report_id` is DERIVED FROM THIS LIST, not queried. It can
    only ever name a report already in the answer.

    `is_retracted` — w148, human decision 2: "a trend point originating from a
    retracted report REMAINS in the patient's longitudinal data but carries an
    `is_retracted` flag. Do NOT expose `replacement_report_id` or other
    internal retraction details." The point is not filtered out (E7: never
    unfindable) and the flag is the whole of what is exposed.

    AND `replacement_report_id` IS THE ONE FIELD THIS MODEL WAS PREDICTED TO
    GAIN AND DID NOT. The note that stood here said the flag would arrive "and
    E4's optional `replacement_report_id`, which is the same edge shape as
    `amends_report_id`". The edge shape was indeed available; the human
    declined it. Recorded rather than quietly dropped, because the next reader
    will find the prediction in the history and wonder.

    NO CLASSIFICATION, NO `interpretation_id`, NO `variant_key`. See
    `list_my_trends` and w135's refusal, which this wave did not reverse.
    """

    report_id: str
    order_id: str
    released_at: str
    # The caller's own released report this one was created to correct.
    amends_report_id: Optional[str] = None
    # Its inverse. Derived from the same list; never from a second query.
    superseded_by_report_id: Optional[str] = None
    # Required, not defaulted — same reason as on `PortalReportItem`.
    is_retracted: bool


def _presented_patient_session_id(
    authorization: str = Header(default=""),
    clinical_patient_session: str = Cookie(default="", alias=_PATIENT_SESSION_COOKIE),
):
    """
    The opaque patient session id the caller presented, or 401 — AND NOTHING
    ELSE HAPPENS HERE. w132 fix B, the patient mirror of
    `clinical.endpoints._presented_session_id`, and a mirror rather than an
    import for the same reason the dependency below is one: the staff module's
    version reads the staff cookie.

    NO DATABASE IS TOUCHED. Declared first in the dependency below, so a
    caller with no cookie and no bearer header is refused before a connection
    is opened. A caller who presents a well-formed id cannot be refused
    without a read, and for that caller the guarantee is that every refusal is
    the same `_anonymous_refusal` — same status, same body — whatever the
    database's state.
    """
    raw = clinical_patient_session
    if not raw and authorization.lower().startswith("bearer "):
        raw = authorization[len("bearer ") :].strip()
    if not raw:
        raise _anonymous_refusal()
    return _credential(raw)


PASSWORD_CHANGE_REQUIRED = "password_change_required"


def _get_patient_session_password_change_allowed(
    session_id=Depends(_presented_patient_session_id),
    dao: DataAccess = Depends(_get_data_access),
) -> PatientSession:
    """
    FastAPI dependency: the authenticated PATIENT session, or 401 -- and nothing else (it does not look at `password_reset_required`).

    A DELIBERATE MIRROR of `_get_session_password_change_allowed`, against `patient_session_valid` and a different cookie. EVERY FAILURE
    RETURNS THE SAME MESSAGE -- the identical `GENERIC_AUTH_ERROR` constant staff authentication uses, so a malformed id, an unknown
    id, an expired one, a terminated one, AND A PERFECTLY VALID STAFF SESSION ID are indistinguishable to the caller. That last one
    matters: a portal that answered differently for a valid staff session id would confirm that the id names a real session somewhere.

    AUTH-14: used by exactly two routes -- `POST /portal/password` and `POST /portal/logout` -- and by `_get_patient_session`. A patient
    whose password an Administrator chose may do nothing else until they have replaced it.

    `_get_session` IS NOT IMPORTED AND IS NOT WIDENED. This function exists so that it does not have to be.
    """
    try:
        return dao.patient_session_valid(session_id)
    except AuthenticationError:
        raise _anonymous_refusal()


def _get_patient_session(
    patient_session: PatientSession = Depends(_get_patient_session_password_change_allowed),
    dao: DataAccess = Depends(_get_data_access),
) -> PatientSession:
    """
    FastAPI dependency: the authenticated PATIENT session whose login may use the portal normally, or 401, or 403 `password_change_required`.

    AUTH-14 (founder decision): enforced password reset before normal access, centrally, for the portal. When the patient login's
    `password_reset_required` is set the answer is 403 with the fixed body `password_change_required` and the route body never runs.
    The flag is read from the patient's own `patient_logins` row by a separate read (`patient_session_valid` itself still reads only
    the sessions tables, the w133 ruling). A no-op while the policy pin is off (the older suites).
    """
    if _password_policy.PASSWORD_POLICY_ENFORCED:
        try:
            required = dao.patient_password_change_required(patient_session)
        except AuthenticationError:
            raise _anonymous_refusal()
        if required:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=PASSWORD_CHANGE_REQUIRED)
    return patient_session


@router.get("/me", response_model=PortalPatientResponse, summary="The authenticated patient's own record")
def get_my_record(
    patient_session: PatientSession = Depends(_get_patient_session),
    dao: DataAccess = Depends(_get_data_access),
) -> PortalPatientResponse:
    """
    THE HANDLER TAKES NO PATIENT IDENTIFIER. There is no path parameter, no
    query parameter and no body — so a caller has no way to name a patient, and
    a query string that invents one is ignored by construction rather than by a
    check somebody has to remember to write.
    """
    try:
        record = dao.get_my_patient_record(patient_session)
    except (NotFoundError, AuthorizationError):
        # Both collapse to the same 401-shaped refusal deliberately: a portal
        # session whose patient has gone, and a non-patient session that
        # reached here, are the same amount of information to give out.
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=GENERIC_AUTH_ERROR)

    acting_as = None
    if patient_session.acting_guardian_id is not None:
        from clinical import india_privacy

        acting_as = PortalActingAs(
            kind="guardian",
            guardian_name=patient_session.acting_guardian_name or "",
            relationship=india_privacy.GUARDIAN_RELATIONSHIP_WORDS.get(
                patient_session.acting_guardian_relationship or "", patient_session.acting_guardian_relationship or ""
            ),
            until=_iso(patient_session.acting_until),
        )
    return PortalPatientResponse(
        patient_id=str(record["patient_id"]),
        name=record["name"],
        dob=record["dob"].isoformat(),
        sex=record["sex"],
        acting_as=acting_as,
    )


@router.get("/me/tests", response_model=List[PortalOrderItem], summary="The authenticated patient's own test orders")
def list_my_tests(
    patient_session: PatientSession = Depends(_get_patient_session),
    dao: DataAccess = Depends(_get_data_access),
) -> List[PortalOrderItem]:
    """No patient identifier, for the same reason. See `get_my_record`."""
    try:
        orders = dao.list_my_test_orders(patient_session)
    except AuthorizationError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=GENERIC_AUTH_ERROR)

    return [
        PortalOrderItem(
            order_id=str(o["order_id"]),
            created_at=o["created_at"].isoformat(),
            placed_at=o["placed_at"].isoformat() if o["placed_at"] else None,
            cancelled_at=o["cancelled_at"].isoformat() if o["cancelled_at"] else None,
            cancellation_reason=o["cancellation_reason"],
            # PASSED THROUGH, NOT RE-DERIVED. The derivation happens once, in
            # the data layer, beside the census that justifies it. A second
            # derivation here would be a second answer to maintain, and the two
            # would disagree the first time one of them was edited.
            stages=[PortalStage(stage=s["stage"], state=s["state"]) for s in o["stages"]],
            progress=PortalProgress(**o["progress"]),
            sample_received_at=o["sample_received_at"].isoformat() if o["sample_received_at"] else None,
            qc_recorded_at=o["qc_recorded_at"].isoformat() if o["qc_recorded_at"] else None,
            report_withdrawn=o["report_withdrawn"],
        )
        for o in orders
    ]


@router.get(
    "/me/reports",
    response_model=List[Union[PortalReportItem, PortalWithdrawnReportItem, PortalReplacedReportItem]],
    summary="The authenticated patient's own RELEASED reports (a withdrawn or replaced report is a notice item)",
)
def list_my_reports(
    request: Request,
    patient_session: PatientSession = Depends(_get_patient_session),
    dao: DataAccess = Depends(_get_data_access),
) -> List[Union[PortalReportItem, PortalWithdrawnReportItem, PortalReplacedReportItem]]:
    """
    DATA-16 / RPT-19: a report that has been WITHDRAWN (retracted) is listed as a `PortalWithdrawnReportItem` -- the fixed notice and
    the report id and two dates, nothing else. A report REPLACED by an approved corrected version is listed as a
    `PortalReplacedReportItem` (the replaced notice, and the corrected version's id once it is released to the patient). Every other
    report is exactly the `PortalReportItem` it always was.

    NO IDENTIFIER OF ANY KIND. Same shape as `list_my_tests`, same reason: a
    caller has no way to name a patient, so an invented one is ignored by
    construction rather than by a check somebody has to remember to write.

    AND NO RELEASE DECISION IS MADE HERE. The handler renders what the data
    layer returned; the release predicate lives once, in the SQL, shared by
    both report routes, so the two cannot come to disagree about what
    "released" and "mine" mean.
    """
    try:
        reports = dao.list_my_released_reports(patient_session, correlation_id=_correlation_id(request))
    except AuthorizationError:
        # `_anonymous_refusal()` and the literal HTTPException used by
        # `list_my_tests` above produce the same object; this one is named so
        # that both w135 routes visibly answer with THE refusal rather than
        # with two independently-maintained copies of it.
        raise _anonymous_refusal()

    return [
        _withdrawn_item(r)
        if portal_report_is_withdrawn(r)
        else _replaced_item(r)
        if portal_report_is_replaced(r)
        else PortalReportItem(
            report_id=str(r["report_id"]),
            order_id=str(r["order_id"]),
            released_at=r["released_at"].isoformat(),
            # PASSED THROUGH, NOT RE-DERIVED — the same rule as `stages`
            # above. The derivation is one scalar subquery in the shared SQL,
            # beside the patient anchor that binds it; a second derivation
            # here would be a second answer to maintain.
            is_retracted=r["is_retracted"],
        )
        for r in reports
    ]


@router.get(
    "/me/reports/{report_id}",
    response_model=PortalReportItem,
    summary="One RELEASED report of the authenticated patient's own (410 with the withdrawal or replaced notice once it is withdrawn or replaced)",
    responses={
        # QA-F20: documented, not changed. Any id that is not one of the caller's own released reports (absent, malformed,
        # another patient's, or own but not released) gets the same answer as an anonymous request, so nothing about it leaks.
        401: {
            "description": (
                "Authentication failed, or the id is not one of the caller's own released reports: deliberately the same answer as an "
                "anonymous request's, so a report's existence is never confirmed"
            )
        },
        410: {
            "model": Union[PortalWithdrawnReportItem, PortalReplacedReportItem],
            "description": (
                "The report has been withdrawn and is no longer valid (the withdrawal notice), or it has been replaced by a corrected "
                "version (the replaced notice, with the corrected version's id once it is released to the patient); nothing of the report"
            ),
        },
    },
)
def get_my_report(
    report_id: str,
    request: Request,
    patient_session: PatientSession = Depends(_get_patient_session),
    dao: DataAccess = Depends(_get_data_access),
) -> Union[PortalReportItem, JSONResponse]:
    """
    THE ONE ROUTE ON THIS SURFACE THAT TAKES AN IDENTIFIER FROM THE CALLER,
    and it is a RESOURCE identifier, never an IDENTITY one. The patient is
    still bound from the session alone; `report_id` narrows rows that the
    session's own patient and organisation predicates have ALREADY selected,
    so it can only ever pick from among the caller's own released reports. A
    `patient_id` parameter does not exist here any more than it exists
    anywhere else in this file.

    EVERY REFUSAL IS THE ANONYMOUS REFUSAL — 401, `GENERIC_AUTH_ERROR` — and
    that is deliberate rather than sloppy. `get_my_record` above already
    collapses `NotFoundError` onto the same 401-shaped answer for the same
    reason, and it makes the refusal set here a SET OF SIZE ONE that includes
    the anonymous case: an unauthenticated caller, a malformed session, a
    valid session asking for a nonexistent report, for another patient's
    report, for another organisation's report, and for the caller's OWN
    unreleased report all receive byte-identical answers. A 404 that differed
    from the 401 would tell an unauthenticated prober nothing new, but a 404
    that differed BETWEEN those last four would tell an authenticated one
    which report ids are real — and "my own report exists but is not released"
    is a clinical fact the release gate exists to withhold.

    `report_id` IS A `str` AND IS PARSED HERE, NOT DECLARED AS `uuid.UUID`.
    FastAPI's own path coercion answers a malformed id with a 422 whose body
    ECHOES THE INPUT BACK and differs in shape from every other refusal on
    this route — a second pair in a set that is supposed to have one member.
    Parsing it here, exactly as `_presented_patient_session_id` parses the
    session id, keeps the set at one.
    """
    try:
        wanted = uuid.UUID(report_id)
    except ValueError:
        raise _anonymous_refusal()

    try:
        report = dao.get_my_released_report(patient_session, wanted, correlation_id=_correlation_id(request))
    except (NotFoundError, AuthorizationError):
        raise _anonymous_refusal()

    if portal_report_is_withdrawn(report):
        # DATA-16 / RPT-19. 410 GONE with the SAME fixed notice item the list carries, whether the id was typed, bookmarked or
        # followed from a link issued before the withdrawal. Nothing of the report is in it, and the access has been audited
        # by the data layer. It is reachable only for the caller's OWN report: every other id is the anonymous refusal above.
        return JSONResponse(status_code=status.HTTP_410_GONE, content=_withdrawn_item(report).model_dump(mode="json"))

    if portal_report_is_replaced(report):
        # Replaced-report rule, the same way: 410 GONE with the replaced notice item the list carries, pointing at the corrected
        # version when the patient may open it. The original stays in the record; it is just not served as the current report.
        return JSONResponse(status_code=status.HTTP_410_GONE, content=_replaced_item(report).model_dump(mode="json"))

    return PortalReportItem(
        report_id=str(report["report_id"]),
        order_id=str(report["order_id"]),
        released_at=report["released_at"].isoformat(),
        is_retracted=report["is_retracted"],
    )


@router.get(
    "/me/reports/{report_id}/summary",
    response_model=PortalReportSummary,
    summary="The sealed plain-language summary of one RELEASED report of the authenticated patient's own (one anonymous refusal for every miss)",
)
def get_my_report_summary(
    report_id: str,
    request: Request,
    patient_session: PatientSession = Depends(_get_patient_session),
    dao: DataAccess = Depends(_get_data_access),
) -> PortalReportSummary:
    """Option B1. `report_id` is a resource identifier parsed here (as `get_my_report`), never an identity; the patient comes from the session alone.
    Switch off, unknown, foreign, unreleased, withdrawn, replaced, retracted, never sealed, hash mismatch: ONE answer, the anonymous
    refusal. A replaced report's summary is refused so the summary a patient reads is always the current (corrected) version's own."""
    try:
        wanted = uuid.UUID(report_id)
    except ValueError:
        raise _anonymous_refusal()
    try:
        result = dao.get_my_report_summary(patient_session, wanted, correlation_id=_correlation_id(request))
    except (NotFoundError, AuthorizationError):
        raise _anonymous_refusal()
    body = result["summary"]
    return PortalReportSummary(
        report_id=str(result["report_id"]),
        released_at=result["released_at"].isoformat(),
        template_version=body["template_version"],
        items=[PortalSummaryItem(**i) for i in body["items"]],
        next_steps=body["next_steps"],
        limits=body["limits"],
    )


@router.get(
    "/me/reports/{report_id}/document",
    summary="The patient's downloadable report: the sealed plain-language summary of one RELEASED report of their own, as a PDF",
    response_class=Response,
    responses={
        200: {"content": {"application/pdf": {}}, "description": "The PDF, as an attachment"},
        503: {"description": "No PDF can be made on this server (code report_document_temporarily_unavailable)"},
    },
)
def get_my_report_document(
    report_id: str,
    request: Request,
    patient_session: PatientSession = Depends(_get_patient_session),
    dao: DataAccess = Depends(_get_data_access),
) -> Response:
    """The SAME gate as `/summary`, through the same audited `DataAccess.get_my_report_summary`: switch off, unknown, foreign, unreleased,
    withdrawn, replaced, retracted, never sealed or seal mismatch are ONE answer, the anonymous refusal. What is laid out is only the
    sealed fixed sentences (clinical/patient_summary_pdf.py). The signed clinical artefacts are never served here; they stay staff-only."""
    try:
        wanted = uuid.UUID(report_id)
    except ValueError:
        raise _anonymous_refusal()
    try:
        result = dao.get_my_report_summary(patient_session, wanted, correlation_id=_correlation_id(request))
    except (NotFoundError, AuthorizationError):
        raise _anonymous_refusal()
    try:
        pdf = _summary_pdf.render(result["summary"], result["released_at"])
    except _summary_pdf.SummaryPdfUnavailable:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": "report_document_temporarily_unavailable"},
        )
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{_summary_pdf.file_name(result["released_at"])}"'},
    )


@router.get(
    "/me/trends",
    response_model=List[PortalTrendPoint],
    summary="The authenticated patient's own released reports AS A SERIES",
)
def list_my_trends(
    patient_session: PatientSession = Depends(_get_patient_session),
    dao: DataAccess = Depends(_get_data_access),
) -> List[PortalTrendPoint]:
    """
    NO IDENTIFIER OF ANY KIND — not a patient id, not a report id, not a date
    range. Same shape as `list_my_tests` and `list_my_reports`, same reason.

    THIS IS NOT THE HELD TRENDS ROUTE AND IT IS NOT A PORT OF IT. The held
    `GET /patients/{patient_id}/variant-trends` (w127-trends, 861e59f, never
    merged) is a STAFF route — its dependency is
    `clinical.endpoints._get_session`, the staff session — that takes a
    patient id from the URL. This file's own header names pointing a patient
    session at that route as the cheap move that destroys the portal design,
    and this wave did not make it: no dependency was widened, no staff router
    was mounted at `/portal`, and nothing here accepts a patient identifier.

    AND IT SERVES NO CLASSIFICATIONS. The held work's series is one point per
    variant per interpretation, read out of raw `run_document`. w135 refused
    exactly that to a patient one wave ago and this wave does not reverse it —
    see the long note above `DataAccess._MY_RELEASED_REPORTS_SQL` for the two
    independent reasons, the second of which is that a series keyed on
    interpretations cannot carry a retraction at all.
    """
    try:
        series = dao.list_my_report_trend(patient_session)
    except AuthorizationError:
        raise _anonymous_refusal()

    return [
        PortalTrendPoint(
            report_id=str(point["report_id"]),
            order_id=str(point["order_id"]),
            released_at=point["released_at"].isoformat(),
            amends_report_id=(str(point["amends_report_id"]) if point["amends_report_id"] else None),
            superseded_by_report_id=(
                str(point["superseded_by_report_id"]) if point["superseded_by_report_id"] else None
            ),
            is_retracted=point["is_retracted"],
        )
        for point in series
    ]


class PortalAccountResponse(BaseModel):
    """The patient's own sign-in address and how to reach the organisation. Nothing about any member of staff."""

    email: str
    password_changed_at: str
    organisation_name: str
    organisation_phone: Optional[str] = None
    organisation_email: Optional[str] = None


class PortalTestDetail(BaseModel):
    """The name of one of the patient's tests and the dates of the events its `stages` already report."""

    order_id: str
    test_name: str
    sample_received_at: Optional[str] = None
    quality_checked_at: Optional[str] = None
    analysis_completed_at: Optional[str] = None


class PortalConsentItem(BaseModel):
    """One of the patient's own consent records. Who recorded or withdrew it is not served."""

    scope: str
    recorded_at: str
    withdrawn_at: Optional[str] = None
    status: Literal["active", "withdrawn", "replaced"]
    # INDIA PRIVACY (migration 0060): the version of the privacy notice the consent was given under; null for older consents
    notice_version: Optional[str] = None


def _iso(value) -> Optional[str]:
    return value.isoformat() if value else None


@router.get(
    "/me/account", response_model=PortalAccountResponse, summary="The authenticated patient's own sign-in details"
)
def get_my_account(
    patient_session: PatientSession = Depends(_get_patient_session),
    dao: DataAccess = Depends(_get_data_access),
) -> PortalAccountResponse:
    """No identifier of any kind; see `get_my_record`."""
    try:
        account = dao.get_my_account(patient_session)
    except (NotFoundError, AuthorizationError):
        raise _anonymous_refusal()
    return PortalAccountResponse(
        email=account["email"],
        password_changed_at=account["password_changed_at"].isoformat(),
        organisation_name=account["organisation_name"],
        organisation_phone=account["organisation_phone"],
        organisation_email=account["organisation_email"],
    )


@router.get(
    "/me/test-details",
    response_model=List[PortalTestDetail],
    summary="Names and event dates of the patient's own tests",
)
def list_my_test_details(
    patient_session: PatientSession = Depends(_get_patient_session),
    dao: DataAccess = Depends(_get_data_access),
) -> List[PortalTestDetail]:
    """No identifier of any kind; see `get_my_record`."""
    try:
        details = dao.list_my_test_details(patient_session)
    except AuthorizationError:
        raise _anonymous_refusal()
    return [
        PortalTestDetail(
            order_id=str(d["order_id"]),
            test_name=d["test_name"],
            sample_received_at=_iso(d["sample_received_at"]),
            quality_checked_at=_iso(d["quality_checked_at"]),
            analysis_completed_at=_iso(d["analysis_completed_at"]),
        )
        for d in details
    ]


@router.get(
    "/me/consents", response_model=List[PortalConsentItem], summary="The authenticated patient's own consent records"
)
def list_my_consents(
    patient_session: PatientSession = Depends(_get_patient_session),
    dao: DataAccess = Depends(_get_data_access),
) -> List[PortalConsentItem]:
    """Read only. No identifier of any kind; see `get_my_record`."""
    try:
        consents = dao.list_my_consents(patient_session)
    except AuthorizationError:
        raise _anonymous_refusal()
    return [
        PortalConsentItem(
            scope=c["scope"],
            recorded_at=c["recorded_at"].isoformat(),
            withdrawn_at=_iso(c["withdrawn_at"]),
            status=c["status"],
            notice_version=c.get("notice_version"),
        )
        for c in consents
    ]


@router.post(
    "/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="End the calling PATIENT session",
    responses={
        204: {"description": "The session is terminated and the cookie cleared"},
        401: {"description": "Not authenticated"},
    },
)
def patient_logout(
    patient_session: PatientSession = Depends(
        _get_patient_session_password_change_allowed
    ),  # AUTH-14: may log out while required
    dao: DataAccess = Depends(_get_data_access),
) -> Response:
    """
    End the calling patient session and clear the portal cookie.

    THE MIRROR OF `/auth/logout`, and a mirror rather than a shared handler
    for the reason the whole portal is: `_get_patient_session` is not
    `_get_session`, the cookie is not the staff cookie, and the table is not
    `sessions`. A staff session id presented here is refused exactly as an
    unknown id is — same status, same body — so this route cannot be used to
    confirm that an id names a real session somewhere.

    NO BODY, NO PATH PARAMETER. See `/auth/logout`: there is nothing to name,
    so there is nothing to check.

    THE COOKIE IS CLEARED ON `/portal`, THE PATH IT WAS SET WITH. A deletion
    sent on `/` would add a second, empty cookie and leave the live one in the
    jar — harmless here because the server-side row is what actually ends the
    session, and still worth getting right, because a credential sitting in a
    browser that everyone believes was cleared is its own kind of hazard.
    """
    try:
        dao.terminate_my_patient_session(patient_session)
    except AuthorizationError:
        raise _anonymous_refusal()
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    _clear_session_cookie(response, _PATIENT_SESSION_COOKIE, path="/portal")
    return response


@router.get(
    "/me/data-summary",
    response_model=PortalDataPrincipalSummary,
    summary="DPDP s.11: a summary of the personal data held about the authenticated patient and who it was released to",
)
def get_my_data_summary(
    request: Request,
    patient_session: PatientSession = Depends(_get_patient_session),
    dao: DataAccess = Depends(_get_data_access),
) -> PortalDataPrincipalSummary:
    """No patient identifier, for the same reason as `get_my_record`. Every request is audited (`portal_data_summary_read`)."""
    try:
        summary = dao.get_my_data_principal_summary(patient_session, correlation_id=_correlation_id(request))
    except (NotFoundError, AuthorizationError):
        raise _anonymous_refusal()

    def _iso(value):
        return value.isoformat() if value is not None else None

    return PortalDataPrincipalSummary(
        patient_id=str(summary["patient_id"]),
        record_created_at=_iso(summary["record_created_at"]),
        held=PortalDataHeld(**summary["held"]),
        genomic_file_retention_days=summary["genomic_file_retention_days"],
        consents=[
            PortalConsentSummary(
                scope=c["scope"],
                recorded_at=_iso(c["recorded_at"]),
                status=c["status"],
                withdrawn_at=_iso(c["withdrawn_at"]),
            )
            for c in summary["consents"]
        ],
        released_to=[
            PortalRecipientSummary(
                recipient=r["recipient"],
                release_count=r["release_count"],
                first_released_at=_iso(r["first_released_at"]),
                last_released_at=_iso(r["last_released_at"]),
            )
            for r in summary["released_to"]
        ],
        processors=PortalProcessorsDeclaration(
            declared=summary["processors"]["declared"],
            declared_by_deployment=summary["processors"]["declared_by_deployment"],
            entries=[PortalProcessorEntry(**e) for e in summary["processors"]["entries"]],
        ),
        scope_notice=PORTAL_DATA_SUMMARY_SCOPE_NOTICE,
    )


def _portal_dpr(r: dict) -> PortalDataPrincipalRequest:
    return PortalDataPrincipalRequest(
        request_id=str(r["request_id"]),
        kind=r["kind"],
        channel=r["channel"],
        details=r.get("details", ""),
        submitted_at=r["submitted_at"].isoformat(),
        due_by=r["due_by"].isoformat(),
        status=r["status"],
        overdue=bool(r.get("overdue", False)),
        events=[
            PortalDataPrincipalRequestEvent(event=e["event"], recorded_at=e["recorded_at"].isoformat(), note=e["note"])
            for e in r.get("events", [])
        ],
        order_id=str(r["order_id"]) if r.get("order_id") else None,
    )


@router.post(
    "/me/requests",
    status_code=status.HTTP_201_CREATED,
    response_model=PortalDataPrincipalRequest,
    summary="DPDP ss.12-14: record a grievance, correction, erasure, consent-withdrawal or other request about the patient's own data",
)
def submit_my_data_principal_request(
    request: Request,
    body: PortalDataPrincipalRequestBody,
    patient_session: PatientSession = Depends(_get_patient_session),
    dao: DataAccess = Depends(_get_data_access),
) -> PortalDataPrincipalRequest:
    """No patient identifier: the request is about the session's own patient. Recording it changes nothing else (see the notice)."""
    try:
        created = dao.submit_my_data_principal_request(
            patient_session, body.kind, body.details, correlation_id=_correlation_id(request)
        )
    except (NotFoundError, AuthorizationError):
        raise _anonymous_refusal()
    except DataPrincipalRequestError as exc:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc))
    except GuardianConsentRequired:
        # DPDP s.9: this patient is a minor with no valid guardian authorisation; a guardian's request is recorded at the hospital desk
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Requests for a patient under 18 are made by their parent or guardian through the hospital's data protection contact.",
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    created["details"] = body.details.strip()
    return _portal_dpr(created)


class PortalOrderCancellationBody(BaseModel):
    """An optional reason, in the patient's own words. Nothing else: the order comes from the path, the patient from the session."""

    reason: Optional[str] = None


@router.post(
    "/me/tests/{order_id}/cancellation-requests",
    status_code=status.HTTP_201_CREATED,
    response_model=PortalDataPrincipalRequest,
    summary="Ask for one of the patient's own test orders to be cancelled (staff review it; nothing is cancelled by asking)",
)
def request_my_order_cancellation(
    order_id: str,
    request: Request,
    body: PortalOrderCancellationBody = PortalOrderCancellationBody(),
    patient_session: PatientSession = Depends(_get_patient_session),
    dao: DataAccess = Depends(_get_data_access),
) -> PortalDataPrincipalRequest:
    """`order_id` is a RESOURCE identifier that can only pick among the caller's own orders (the lookup is bound to the session's patient and
    organisation). An unknown id, a malformed id and another patient's order are the same anonymous refusal. A second request while one is open,
    or for an order already cancelled, is a 409. A minor without a valid guardian authorisation is a 403, as for every portal request."""
    try:
        target = uuid.UUID(order_id)
    except ValueError:
        raise _anonymous_refusal()
    try:
        created = dao.submit_my_order_cancellation_request(
            patient_session, target, body.reason, correlation_id=_correlation_id(request)
        )
    except (NotFoundError, AuthorizationError):
        raise _anonymous_refusal()
    except DataPrincipalRequestError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except GuardianConsentRequired:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Requests for a patient under 18 are made by their parent or guardian through the hospital's data protection contact.",
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    created["details"] = (body.reason or "").strip() or "The patient asks for this order to be cancelled."
    return _portal_dpr(created)


class PortalRequestTimeline(BaseModel):
    kind: str
    respond_within_days: int
    legal_maximum_days: Optional[int] = None


@router.get(
    "/me/request-timelines",
    response_model=List[PortalRequestTimeline],
    summary="How long each kind of request takes at the patient's hospital (published, DPDP Rule 14)",
)
def list_my_request_timelines(
    request: Request,
    patient_session: PatientSession = Depends(_get_patient_session),
    dao: DataAccess = Depends(_get_data_access),
) -> List[PortalRequestTimeline]:
    """The period the hospital has set for each kind of request (or its default), and, for a grievance, the legal maximum of 90 days. The
    hospital's internal basis note is not shown. No patient identifier."""
    try:
        rows = dao.get_my_request_timelines(patient_session, correlation_id=_correlation_id(request))
    except (NotFoundError, AuthorizationError):
        raise _anonymous_refusal()
    return [PortalRequestTimeline(**r) for r in rows]


@router.get(
    "/me/requests",
    response_model=List[PortalDataPrincipalRequest],
    summary="The authenticated patient's own data-principal requests, with status and replies",
)
def list_my_data_principal_requests(
    request: Request,
    patient_session: PatientSession = Depends(_get_patient_session),
    dao: DataAccess = Depends(_get_data_access),
) -> List[PortalDataPrincipalRequest]:
    try:
        rows = dao.list_my_data_principal_requests(patient_session, correlation_id=_correlation_id(request))
    except (NotFoundError, AuthorizationError):
        raise _anonymous_refusal()
    return [_portal_dpr(r) for r in rows]


# ─── INDIA PRIVACY (migration 0060): the data contact, the privacy notice, erasure, breach notices ───────────────────────────────
# DPDP Rules 2025, Rules 9, 3, 8 and 7(1). Every route takes no patient identifier; a miss is the anonymous refusal, as everywhere here.


class PortalDataContact(BaseModel):
    """Rule 9: the person at the hospital who answers questions about how the patient's data is used."""

    name: str
    title: str
    email: str
    phone: Optional[str] = None
    address: Optional[str] = None
    updated_at: str


class PortalDataContactResponse(BaseModel):
    contact: Optional[PortalDataContact] = None


@router.get(
    "/me/data-contact",
    response_model=PortalDataContactResponse,
    summary="Who to ask about how the patient's data is used (null until the hospital publishes a contact)",
)
def get_my_data_contact(
    request: Request,
    patient_session: PatientSession = Depends(_get_patient_session),
    dao: DataAccess = Depends(_get_data_access),
) -> PortalDataContactResponse:
    try:
        contact = dao.get_my_data_contact(patient_session, correlation_id=_correlation_id(request))
    except (NotFoundError, AuthorizationError):
        raise _anonymous_refusal()
    if contact is None:
        return PortalDataContactResponse(contact=None)
    return PortalDataContactResponse(
        contact=PortalDataContact(**{**contact, "updated_at": contact["updated_at"].isoformat()})
    )


class PortalConsentNotice(BaseModel):
    """The privacy notice in force: the one a consent recorded now is given under (its version is on each consent)."""

    version: str
    text: str
    effective_from: str


@router.get(
    "/me/consent-notice", response_model=PortalConsentNotice, summary="The privacy notice consents are recorded under"
)
def get_my_consent_notice(
    request: Request,
    patient_session: PatientSession = Depends(_get_patient_session),
    dao: DataAccess = Depends(_get_data_access),
) -> PortalConsentNotice:
    try:
        notice = dao.get_my_consent_notice(patient_session, correlation_id=_correlation_id(request))
    except (NotFoundError, AuthorizationError):
        raise _anonymous_refusal()
    return PortalConsentNotice(
        version=notice["version"], text=notice["text"], effective_from=notice["effective_from"].isoformat()
    )


class PortalErasure(BaseModel):
    """An approved request to delete the patient's information: when it takes effect, and what is deleted and what is kept."""

    state: Literal["scheduled", "cancelled", "completed"]
    approved_at: str
    delete_after: str
    what_is_deleted: List[str]
    what_is_kept: List[str]


class PortalErasureResponse(BaseModel):
    erasure: Optional[PortalErasure] = None


@router.get(
    "/me/erasure",
    response_model=PortalErasureResponse,
    summary="The patient's approved erasure, if any: when it happens, what is deleted and what is kept",
)
def get_my_erasure(
    request: Request,
    patient_session: PatientSession = Depends(_get_patient_session),
    dao: DataAccess = Depends(_get_data_access),
) -> PortalErasureResponse:
    try:
        erasure = dao.get_my_erasure(patient_session, correlation_id=_correlation_id(request))
    except (NotFoundError, AuthorizationError):
        raise _anonymous_refusal()
    if erasure is None:
        return PortalErasureResponse(erasure=None)
    return PortalErasureResponse(
        erasure=PortalErasure(
            state=erasure["state"],
            approved_at=erasure["approved_at"].isoformat(),
            delete_after=erasure["delete_after"].isoformat(),
            what_is_deleted=erasure["what_is_deleted"],
            what_is_kept=erasure["what_is_kept"],
        )
    )


class PortalBreachNotice(BaseModel):
    """Rule 7(1): a notice the hospital gave the patient about a breach that affected their data, in the approved words."""

    notice_id: str
    sent_at: str
    description: str
    consequences: str
    mitigation: str
    safety_measures: str
    contact: str


class PortalBreachNotices(BaseModel):
    notices: List[PortalBreachNotice]


@router.get(
    "/me/breach-notices",
    response_model=PortalBreachNotices,
    summary="Notices about data breaches that affected the patient",
)
def list_my_breach_notices(
    request: Request,
    patient_session: PatientSession = Depends(_get_patient_session),
    dao: DataAccess = Depends(_get_data_access),
) -> PortalBreachNotices:
    try:
        rows = dao.list_my_breach_notices(patient_session, correlation_id=_correlation_id(request))
    except (NotFoundError, AuthorizationError):
        raise _anonymous_refusal()
    return PortalBreachNotices(
        notices=[
            PortalBreachNotice(**{**r, "notice_id": str(r["notice_id"]), "sent_at": r["sent_at"].isoformat()})
            for r in rows
        ]
    )
