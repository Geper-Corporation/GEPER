"""
clinical/review_endpoints.py
────────────────────────────
Stage 3: THE REVIEW SURFACE -- the human acts between a draft report and a
released one, over HTTP, and the FOURTH prefix this service serves.

    POST /review/reports/{report_id}/concurrence    Interpreter  record_sole_signatory_claim
    POST /review/reports/{report_id}/disagreement   Interpreter  record_disagreement_claim
    POST /review/reports/{report_id}/submission     Interpreter  submit_for_review
    POST /review/reports/{report_id}/approval       Approver     approve_report   (body: document_sha256, RPT-01)
    POST /review/reports/{report_id}/return         Approver     return_report    (RPT-21: reason + required corrections)
    GET  /review/reports/{report_id}/disagreements  Interpreter, Approver, Auditor, Administrator   list_open_disagreements (RPT-06)
    GET  /review/reports/{report_id}/review-history (same roles)                                    get_report_review_history
    POST /review/claims/{claim_id}/acknowledgement  Approver     acknowledge_disagreement (RPT-06)
    POST /review/claims/{claim_id}/resolution       Approver     resolve_disagreement     (RPT-06)
    POST /review/reports/{report_id}/presented-artifacts            Approver  record_presented_artifacts (RPT-01)
    POST /review/reports/{report_id}/presented-artifacts/verification (Interpreter, Approver, Auditor, Administrator)
    GET  /review/retraction-notifications           Approver, Auditor, Administrator   list_retraction_notifications (RPT-11)
    POST /review/retraction-notifications/{id}/events  Approver, Administrator  record_retraction_notification_event (RPT-11)
    GET  /review/final-report/renderer-status       Approver     final_report_renderer_available (RPT-01)
    POST /review/reports/{report_id}/final-report   the Approver who signed   finalise_report (generates and stores the final signed report)
    GET  /review/reports/{report_id}/final-report-record   Interpreter, Approver, Auditor, Administrator   get_final_report_record (hashes only)
    GET  /review/reports/{report_id}/final-report/{kind}   (same roles)   get_final_report_artifact (the stored bytes; kind = results-json | full-pdf | short-pdf)
    GET  /review/reports/{report_id}/retracted-final-report/{kind}   Auditor, Administrator   get_retracted_final_report_for_audit (RPT-13: AUDIT ONLY, retracted reports only)
    POST /review/reports/{report_id}/legal-holds     Legal and Privacy   place_legal_hold (D-07)
    POST /review/legal-holds/{hold_id}/release-request   Legal and Privacy   request_legal_hold_release (D-07)
    POST /review/legal-holds/{hold_id}/release-review    Legal and Privacy (a DIFFERENT person)   review_legal_hold_release (D-07)
    GET  /review/legal-holds                         Legal and Privacy, Administrator, Auditor   list_legal_holds (D-07)
    GET  /review/final-artifacts/reconciliation      Administrator, Auditor   reconcile_final_artifacts (D-07)
    GET  /review/retraction-reviews                 Approver, Auditor, Administrator   list_retraction_reviews (RPT-04)
    GET  /review/retractions/{id}/review-history    (same roles)                       get_retraction_review_history
    POST /review/retractions/{id}/review-assignment Approver, Administrator   assign_retraction_review
    POST /review/retractions/{id}/review-completion Approver (the assigned reviewer)  complete_retraction_review
    POST /review/reports/{report_id}/release        Approver     release_report  (to the patient portal)
    POST /review/reports/{report_id}/amendment      Approver     create_amendment (a corrected report: a new draft that replaces this one)
    GET  /review/reports/{report_id}                Interpreter, Approver, Auditor, Administrator   read_report_status
    GET  /review/reports/{report_id}/revision       (same roles)                                    read_report_revision
    GET  /review/reports/{report_id}/signoff-state  (same roles)                                    read_signoff_state

EVERY ROUTE IS ONE DOMAIN CALL. `@auditable` commits after each audit row it
writes, so a handler that called two decorated methods ("record the claim, then
read the report back") could commit the first act's audit row and then fail.
Each handler therefore calls exactly one method and returns what it returned.

THE PREFIX NAMES THE SURFACE, NOT THE GATE -- as `/admin`, `/lab` and `/clinic`
already do. The gates are the DOMAIN METHODS', and each is that method's first
executable statement: `_require_role(session, "Interpreter")` for the claim
recorders and `submit_for_review`, `"Approver"` for approval and release. No
role is checked, restated or widened here, and the Approver is not accepted as
a substitute for the Interpreter (nor the reverse): the two-role control spec
13.3 rests on is the domain's.

WHAT THIS SURFACE DOES NOT DO, AND WHY IT IS NOT A GAP IN THE SURFACE:

* IT DOES NOT RUN THE INTERPRETATION. The pipeline run is the background
  worker's (`geper/api/submission_worker.py`), as the organisation's System
  principal, through `record_pipeline_result`. That method takes a server
  filesystem path and a hash; exposing it to an HTTP caller would let a client
  name a path for the server to read and hash. The worker records the draft
  report; this surface starts where the draft exists.
* IT DOES NOT LET A CALLER NAME A RECIPIENT. The patient portal is the only
  delivery path that exists, so `release` takes no body: it releases the
  approved report to the portal (`release_events.consumer` =
  `PORTAL_RELEASE_CONSUMER`), and a request that sends a body is simply not
  read. An external-recipient release (a LIMS, a referring clinician) is a
  separate decision and a separate route; the domain's `_release_report`
  still accepts any consumer for it.
* IT DOES NOT SERVE A REPORT'S CONTENT OR ITS CLAIMS. The two GET routes added for the human
  tools (sign-off, revision refresh, LIMS export) return a report's STATE, its interpretation,
  whether it is retracted, and its authoritative REVISION facts -- what a person's tool needs
  in order to refuse or to state a status, so that tool never holds a database credential. The
  report document itself is rendered outside this schema, and the patient portal serves a
  released report to its patient.
* IT DOES NOT ADD OR REMOVE ANY REPORT STATE. Transitions are the domain's
  (draft -> under_review -> approved -> released) and an out-of-order call is a
  400 carrying the state the report was actually in.

NO BODY CARRIES AN ORGANISATION, AN ACTOR OR A STATE. The organisation is
`Session.org_id`; the actor is `session.user_id`, fixed inside each domain
method (`approve_report`, `release_report` and both claim recorders take no
`actor_id`). A request body naming one is refused with 422 (`extra="forbid"`).
A report, interpretation or user in another organisation reads exactly like one
that does not exist: 404, same body.
"""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict

from clinical.admin_endpoints import _forbidden, _not_found, _target
from clinical.artifact_store import ArtifactStoreError
from clinical.data_access import (
    AuthorizationError,
    BrokenRevisionRecordError,
    DataAccess,
    FinalArtifactNotReadyError,
    FinalReportIntegrityError,
    DataPrincipalRequestError,
    GenomeConsentWithheldError,
    LegalHoldError,
    IncompleteClinicianIdentityError,
    NotAssignedReviewerError,
    NotFoundError,
    PanelNotRecordedError,
    ReportRetractedError,
    ReviewChangedError,
    Session,
    TwoPersonApprovalError,
)
from clinical.endpoints import _get_data_access, _get_session
from clinical import idempotency
from clinical.final_report import FinalReportRendererUnavailable, FinalReportRenderFailed
from clinical.route_classes import StaffPrivateRoute

router = APIRouter(prefix="/review", tags=["review"], route_class=StaffPrivateRoute)


# ─── request and response models ─────────────────────────────────────────────
#
# `str` / `Optional[str]` ONLY, with no default but None and no constraint, for
# the reason w162 gives: Pydantic runs before the role gate, so a value rule
# applied here would answer a caller whose authorisation has not been evaluated.
# Every value rule (a blank reason, a missing classification, a blank consumer)
# is the domain method's and runs after its gate.


class ConcurrenceRequest(BaseModel):
    """`interpretation_id` is the interpretation the report belongs to. It is
    sent, and not derived, because the domain method checks the pair and refuses
    a report that is not a report of that interpretation (400)."""

    model_config = ConfigDict(extra="forbid")

    interpretation_id: str
    reason: str


class DisagreementRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    interpretation_id: str
    variant_key: str
    new_classification: str
    reason: str


class ClaimRecorded(BaseModel):
    claim_id: str


class ReleaseRecorded(BaseModel):
    release_id: str


class CodedErrorResponse(BaseModel):
    detail: str
    code: str


class ErrorResponse(BaseModel):
    detail: str


_COMMON = {
    401: {"model": ErrorResponse, "description": "Not authenticated"},
    403: {"model": ErrorResponse, "description": "Not permitted"},
    404: {"model": ErrorResponse, "description": "Not found, or in another organisation"},
}


def _panel_not_recorded(exc: PanelNotRecordedError) -> JSONResponse:
    """OWNER RULE (clinical/panel_scope.py): the ordered test lists no gene, so the report cannot be limited to its panel and nothing is
    reported. A condition an Administrator puts right (the test's gene panel), not a server fault: a coded 409."""
    return JSONResponse(
        status_code=status.HTTP_409_CONFLICT, content={"detail": str(exc), "code": "panel_not_recorded"}
    )


def _bad_request(exc: ValueError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


# ─── the routes ──────────────────────────────────────────────────────────────


@router.post(
    "/reports/{report_id}/concurrence",
    status_code=status.HTTP_201_CREATED,
    response_model=ClaimRecorded,
    summary="Record the signing clinician's concurrence with a draft report (Interpreter)",
    responses={
        **_COMMON,
        400: {"model": ErrorResponse, "description": "Blank reason, or report/interpretation mismatch"},
    },
)
def record_concurrence(
    report_id: str,
    body: ConcurrenceRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> ClaimRecorded:
    """`DataAccess.record_sole_signatory_claim`, and nothing else. The signatory
    is the session; there is no field by which another user could be named."""
    target = _target(report_id)
    interpretation = _target(body.interpretation_id)
    try:
        claim_id = dao.record_sole_signatory_claim(session, interpretation, target, body.reason)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except ValueError as exc:
        raise _bad_request(exc)
    return ClaimRecorded(claim_id=str(claim_id))


@router.post(
    "/reports/{report_id}/disagreement",
    status_code=status.HTTP_201_CREATED,
    response_model=ClaimRecorded,
    summary="Record a disagreement with one variant's classification (Interpreter)",
    responses={**_COMMON, 400: {"model": ErrorResponse, "description": "Missing variant, classification or reason"}},
)
def record_disagreement(
    report_id: str,
    body: DisagreementRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> ClaimRecorded:
    """`DataAccess.record_disagreement_claim`, and nothing else. The original
    classification is never overwritten; the claim is appended beside it."""
    target = _target(report_id)
    interpretation = _target(body.interpretation_id)
    try:
        claim_id = dao.record_disagreement_claim(
            session, interpretation, target, body.variant_key, body.new_classification, body.reason
        )
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except ValueError as exc:
        raise _bad_request(exc)
    return ClaimRecorded(claim_id=str(claim_id))


@router.post(
    "/reports/{report_id}/submission",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Submit a draft report for review: draft -> under_review (Interpreter)",
    responses={**_COMMON, 400: {"model": ErrorResponse, "description": "Not a draft, or no reviewer claim of its own"}},
)
def submit_for_review(
    report_id: str,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> Response:
    """`DataAccess.submit_for_review`, and nothing else."""
    target = _target(report_id)
    try:
        dao.submit_for_review(session, target)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except ValueError as exc:
        raise _bad_request(exc)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


class ApprovalRequest(BaseModel):
    """RPT-01 (founder decision): the SHA-256 of the report document the signer's tool rendered the PDF from, in the canonical
    form `clinical.report_binding.document_binding_sha256` defines. The server compares it with the document it stores for the
    report BEFORE it accepts the sign-off. Optional in the SCHEMA only so that a missing body reaches the role gate first (a
    required body would answer 422 to a caller whose authorisation has not been evaluated, w162); the domain refuses a
    sign-off that carries none (400, after the gate)."""

    model_config = ConfigDict(extra="forbid")

    document_sha256: Optional[str] = None
    # Staff UI route 3 (PENDING SIGN-OFF REVIEW before real use): the `claims_digest` GET /review/reports/{id}/document returned.
    # Required by the domain (400 after the role gate when missing, like `document_sha256`); the approval is refused with 409
    # `review_changed` if the claims on the report have changed since it was read.
    claims_digest: Optional[str] = None


@router.post(
    "/reports/{report_id}/approval",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Approve a report under review: under_review -> approved (Approver)",
    responses={
        **_COMMON,
        400: {
            "model": ErrorResponse,
            "description": (
                "Not under review; an open disagreement blocks approval (RPT-06); the presented document hash is missing or "
                "is not the stored document (RPT-01); no claims_digest was presented"
            ),
        },
        409: {
            "model": CodedErrorResponse,
            "description": "The claims changed since the presented claims_digest was read (code review_changed)",
        },
    },
)
def approve_report(
    report_id: str,
    body: Optional[ApprovalRequest] = None,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> Response:
    """`DataAccess.approve_report`, and nothing else. The approver recorded on
    the report, and the content hash sealed with it, are the domain's. The route REQUIRES the presented document hash
    (RPT-01) and the claims digest read with the report document; the domain verifies both before anything is written."""
    target = _target(report_id)
    try:
        dao.approve_report(
            session,
            target,
            document_sha256=body.document_sha256 if body is not None else None,
            require_document_sha256=True,
            claims_digest=body.claims_digest if body is not None else None,
            require_claims_digest=True,
        )
    except ReviewChangedError as exc:
        # Nothing was written; the signer reads the report again.
        return JSONResponse(  # type: ignore[return-value]
            status_code=status.HTTP_409_CONFLICT, content={"detail": str(exc), "code": "review_changed"}
        )
    except TwoPersonApprovalError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except PanelNotRecordedError as exc:
        return _panel_not_recorded(exc)  # type: ignore[return-value]
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except ValueError as exc:
        raise _bad_request(exc)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


class ReturnRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str
    required_corrections: str


class AmendmentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str


class AmendmentCreated(BaseModel):
    original_report_id: str
    amendment_report_id: str
    state: str


class NoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note: str


class ResolutionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: str
    note: str


class NotificationEventRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event: str
    note: Optional[str] = None


class PresentedArtifactsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_sha256: str
    results_json_sha256: str
    full_pdf_sha256: str
    short_pdf_sha256: str


class ArtifactVerificationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    results_json_sha256: Optional[str] = None
    full_pdf_sha256: Optional[str] = None
    short_pdf_sha256: Optional[str] = None


class ReviewAssignmentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    assignee_id: str
    note: Optional[str] = None


class ReviewCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: str
    note: str


class RecordedId(BaseModel):
    id: str


@router.post(
    "/reports/{report_id}/return",
    status_code=status.HTTP_201_CREATED,
    response_model=RecordedId,
    summary="Return a report under review to the Interpreter with the reason and the required corrections (Approver)",
    responses={**_COMMON, 400: {"model": ErrorResponse, "description": "Not under review, or a reason is missing"}},
)
def return_report(
    report_id: str,
    body: ReturnRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> RecordedId:
    """`DataAccess.return_report` (RPT-21), and nothing else. The return is a permanent record; the report is revised by
    the Interpreter and resubmitted through `/submission`."""
    target = _target(report_id)
    try:
        return_id = dao.return_report(session, target, body.reason, body.required_corrections)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except ValueError as exc:
        raise _bad_request(exc)
    return RecordedId(id=str(return_id))


@router.post(
    "/claims/{claim_id}/acknowledgement",
    status_code=status.HTTP_201_CREATED,
    response_model=RecordedId,
    summary="Acknowledge an open disagreement (Approver, never its author)",
    responses={
        **_COMMON,
        400: {"model": ErrorResponse, "description": "Already acknowledged, not under review, blank note"},
    },
)
def acknowledge_disagreement(
    claim_id: str,
    body: NoteRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> RecordedId:
    """`DataAccess.acknowledge_disagreement` (RPT-06), and nothing else."""
    target = _target(claim_id)
    try:
        resolution_id = dao.acknowledge_disagreement(session, target, body.note)
    except TwoPersonApprovalError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except ValueError as exc:
        raise _bad_request(exc)
    return RecordedId(id=str(resolution_id))


@router.post(
    "/claims/{claim_id}/resolution",
    status_code=status.HTTP_201_CREATED,
    response_model=RecordedId,
    summary="Resolve an acknowledged disagreement (Approver, never its author)",
    responses={
        **_COMMON,
        400: {"model": ErrorResponse, "description": "Not acknowledged, already resolved, unknown outcome, blank note"},
    },
)
def resolve_disagreement(
    claim_id: str,
    body: ResolutionRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> RecordedId:
    """`DataAccess.resolve_disagreement` (RPT-06), and nothing else."""
    target = _target(claim_id)
    try:
        resolution_id = dao.resolve_disagreement(session, target, body.outcome, body.note)
    except TwoPersonApprovalError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except ValueError as exc:
        raise _bad_request(exc)
    return RecordedId(id=str(resolution_id))


class ReviewClaim(BaseModel):
    claim_id: str
    claim_type: str
    variant_key: Optional[str] = None
    classification: Optional[str] = None
    reason: str
    actor_id: str
    timestamp: str
    evidence_json: Optional[Any] = None
    supersedes: Optional[str] = None
    tombstoned: bool


class ReportDocument(BaseModel):
    """What a reviewer reads before signing (PENDING SIGN-OFF REVIEW before real use). `document_sha256` is the hash approval
    verifies (`document_sha256` in the approval body); `claims_digest` is the value to return as `claims_digest`."""

    report_id: str
    state: str
    interpretation_id: str
    # OWNER RULE: the ordered panel the document is limited to (clinical/panel_scope.py::report_scope_block)
    report_scope: dict[str, Any]
    document_canonical: str
    document_sha256: str
    claims: list[ReviewClaim]
    claims_canonical: str
    claims_digest: str
    prepared_by_me: bool


@router.get(
    "/reports/{report_id}/document",
    response_model=ReportDocument,
    summary="The stored report document and its claims, with the hashes a sign-off returns (Interpreter, Approver)",
    responses={
        **_COMMON,
        403: {
            "model": ErrorResponse,
            "description": "Not permitted, or the patient's consent is withdrawn or not active",
        },
    },
)
def read_report_document(
    report_id: str,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> ReportDocument:
    """`DataAccess.read_report_document`, and nothing else. A withdrawn or inactive consent is its own 403 message (Policy C)."""
    target = _target(report_id)
    try:
        doc = dao.read_report_document(session, target)
    except PanelNotRecordedError as exc:
        return _panel_not_recorded(exc)  # type: ignore[return-value]
    except GenomeConsentWithheldError:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=DataAccess.GENOME_CONSENT_WITHHELD)
    except AuthorizationError:
        raise _forbidden()
    if doc is None:
        raise _not_found()
    return ReportDocument(
        report_id=str(doc["report_id"]),
        state=doc["state"],
        interpretation_id=str(doc["interpretation_id"]),
        report_scope=doc["report_scope"],
        document_canonical=doc["document_canonical"],
        document_sha256=doc["document_sha256"],
        claims=[ReviewClaim(**c) for c in doc["claims"]],
        claims_canonical=doc["claims_canonical"],
        claims_digest=doc["claims_digest"],
        prepared_by_me=doc["prepared_by_me"],
    )


class StaffReportListItem(BaseModel):
    """One report in the staff list. `patient_id` is None for an Auditor (the key is always present)."""

    report_id: str
    state: str
    is_retracted: bool
    created_at: str
    approved_at: Optional[str] = None
    order_id: str
    sample_id: str
    test_id: str
    priority: str
    patient_id: Optional[str] = None
    has_open_disagreement: bool


class StaffReportPage(BaseModel):
    items: list[StaffReportListItem]
    total: int
    limit: int
    offset: int


def _iso_or_none(value):
    return None if value is None else value.isoformat()


@router.get(
    "/reports",
    response_model=StaffReportPage,
    summary="List and filter the caller's own organisation's reports, newest first (Interpreter, Approver, Auditor)",
    responses={
        400: {"model": ErrorResponse, "description": "A list parameter is malformed (checked after the role gate)"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
    },
)
def list_reports(
    state: Optional[str] = None,
    order_id: Optional[str] = None,
    sample_id: Optional[str] = None,
    patient_id: Optional[str] = None,
    created_from: Optional[str] = None,
    created_to: Optional[str] = None,
    retracted: Optional[str] = None,
    awaiting_my_approval: Optional[str] = None,
    limit: Optional[str] = None,
    offset: Optional[str] = None,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> StaffReportPage:
    """
    `DataAccess.list_reports`, and nothing else. Read-only: no report content, claim text, variant or hash. A
    retracted report is listed with `is_retracted` true. `awaiting_my_approval=true` narrows to reports under review
    that the caller (an Approver) neither prepared nor claimed on; approval itself still runs every check.
    """
    try:
        page = dao.list_reports(
            session,
            state=state,
            order_id=order_id,
            sample_id=sample_id,
            patient_id=patient_id,
            created_from=created_from,
            created_to=created_to,
            retracted=retracted,
            awaiting_my_approval=awaiting_my_approval,
            limit=limit,
            offset=offset,
        )
    except AuthorizationError:
        raise _forbidden()
    except ValueError as exc:
        raise _bad_request(exc)
    items = [
        StaffReportListItem(
            report_id=str(r["report_id"]),
            state=r["state"],
            is_retracted=r["is_retracted"],
            created_at=r["created_at"].isoformat(),
            approved_at=_iso_or_none(r["approved_at"]),
            order_id=str(r["order_id"]),
            sample_id=str(r["sample_id"]),
            test_id=str(r["test_id"]),
            priority=r["priority"],
            patient_id=None if r["patient_id"] is None else str(r["patient_id"]),
            has_open_disagreement=r["has_open_disagreement"],
        )
        for r in page["items"]
    ]
    return StaffReportPage(items=items, total=page["total"], limit=page["limit"], offset=page["offset"])


@router.get(
    "/reports/{report_id}/disagreements",
    summary="The disagreements still blocking approval of a report (no reason text)",
    responses=_COMMON,
)
def list_open_disagreements(
    report_id: str,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.list_open_disagreements` (RPT-06), read-only."""
    target = _target(report_id)
    try:
        rows = dao.list_open_disagreements(session, target)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    return JSONResponse(content=jsonable_encoder({"report_id": str(target), "open_disagreements": rows}))


@router.get(
    "/reports/{report_id}/review-history",
    summary="Every reviewer claim, return, acknowledgement and resolution recorded for a report (read-only)",
    responses=_COMMON,
)
def read_review_history(
    report_id: str,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.get_report_review_history` (RPT-21, RPT-06), read-only."""
    target = _target(report_id)
    try:
        history = dao.get_report_review_history(session, target)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    return JSONResponse(content=jsonable_encoder({"report_id": str(target), **history}))


@router.post(
    "/reports/{report_id}/presented-artifacts",
    status_code=status.HTTP_201_CREATED,
    response_model=RecordedId,
    summary="Record the hashes of the artefacts presented at sign-off (the Approver who signed)",
    responses={
        **_COMMON,
        400: {"model": ErrorResponse, "description": "Not approved or released, malformed or mismatching hash"},
    },
)
def record_presented_artifacts(
    report_id: str,
    body: PresentedArtifactsRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> RecordedId:
    """`DataAccess.record_presented_artifacts` (RPT-01), and nothing else."""
    target = _target(report_id)
    try:
        artifact_id = dao.record_presented_artifacts(
            session,
            target,
            document_sha256=body.document_sha256,
            results_json_sha256=body.results_json_sha256,
            full_pdf_sha256=body.full_pdf_sha256,
            short_pdf_sha256=body.short_pdf_sha256,
        )
    except TwoPersonApprovalError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except ValueError as exc:
        raise _bad_request(exc)
    return RecordedId(id=str(artifact_id))


@router.post(
    "/reports/{report_id}/presented-artifacts/verification",
    summary="Compare file hashes a caller holds with those recorded at sign-off (read-only)",
    responses=_COMMON,
)
def verify_presented_artifacts(
    report_id: str,
    body: ArtifactVerificationRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.verify_presented_artifacts` (RPT-01). A POST only because the hashes travel in a body; it writes nothing."""
    target = _target(report_id)
    try:
        verdict = dao.verify_presented_artifacts(
            session,
            target,
            results_json_sha256=body.results_json_sha256,
            full_pdf_sha256=body.full_pdf_sha256,
            short_pdf_sha256=body.short_pdf_sha256,
        )
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except ValueError as exc:
        raise _bad_request(exc)
    return JSONResponse(content=jsonable_encoder({"report_id": str(target), **verdict}))


@router.get(
    "/retraction-notifications",
    summary="The tracked worklist of retraction notifications owed to downstream consumers",
    responses=_COMMON,
)
def list_retraction_notifications(
    state: str = "open",
    limit: Optional[str] = None,
    offset: Optional[str] = None,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.list_retraction_notifications` (RPT-11), read-only; paging is validated by the domain."""
    try:
        rows = dao.list_retraction_notifications(session, state=state, limit=limit, offset=offset)
    except AuthorizationError:
        raise _forbidden()
    except ValueError as exc:
        raise _bad_request(exc)
    return JSONResponse(content=jsonable_encoder({"notifications": rows}))


@router.post(
    "/retraction-notifications/{notification_id}/events",
    status_code=status.HTTP_201_CREATED,
    response_model=RecordedId,
    summary="Record that a retraction notification was delivered, acknowledged or completed (Approver, Administrator)",
    responses={
        **_COMMON,
        400: {"model": ErrorResponse, "description": "Unknown event, wrong order, or already recorded"},
    },
)
def record_retraction_notification_event(
    notification_id: str,
    body: NotificationEventRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> RecordedId:
    """`DataAccess.record_retraction_notification_event` (RPT-11), and nothing else."""
    target = _target(notification_id)
    try:
        event_id = dao.record_retraction_notification_event(session, target, body.event, body.note)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except ValueError as exc:
        raise _bad_request(exc)
    return RecordedId(id=str(event_id))


@router.post(
    "/reports/{report_id}/amendment",
    status_code=status.HTTP_201_CREATED,
    response_model=AmendmentCreated,
    summary="Start a corrected (amended) report for an approved or released report (Approver; reason required)",
    responses={
        **_COMMON,
        400: {
            "model": ErrorResponse,
            "description": "Not approved or released, a missing reason, or amended by another request at the same moment",
        },
    },
)
def create_amendment(
    report_id: str,
    body: AmendmentRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> AmendmentCreated:
    """`DataAccess.create_amendment`, and nothing else.

    The original report is never changed. The amendment is a NEW report in `draft`, on the same interpretation, and goes through the
    same sign-off as any report: an Interpreter records a claim on it and submits it (`/concurrence` or `/disagreement`, then
    `/submission`), an Approver approves it (`/approval`) and releases it (`/release`). A second amendment of the same original chains
    off the current one. The ordering clinician's notice is recorded here (`amendment_notifications`) and shown to them on `GET /clinic/corrected-reports` once the correction is released (founder decision D8); nothing is sent outside GEPER."""
    target = _target(report_id)
    try:
        amendment_report_id, _notification_id = dao.create_amendment(session, target, body.reason)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except ValueError as exc:
        raise _bad_request(exc)
    return AmendmentCreated(original_report_id=str(target), amendment_report_id=str(amendment_report_id), state="draft")


@router.post(
    "/reports/{report_id}/release",
    status_code=status.HTTP_201_CREATED,
    response_model=ReleaseRecorded,
    summary="Release an approved report to the patient portal (Approver)",
    responses={
        **_COMMON,
        400: {"model": ErrorResponse, "description": "Not approved, or already released"},
        409: {
            "model": CodedErrorResponse,
            "description": "No stored, verified final artefact (code final_artifact_not_ready)",
        },
    },
)
def release_report(
    report_id: str,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> ReleaseRecorded:
    """`DataAccess.release_report`, and nothing else. No body: the recipient is
    the patient portal and the releaser is the session user, both fixed by the
    domain method."""
    target = _target(report_id)
    try:
        release_id = dao.release_report(session, target)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except FinalArtifactNotReadyError as exc:
        # D-07, fail closed: no stored, verified final artefact means no delivery. Nothing was written.
        return JSONResponse(  # type: ignore[return-value]
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": str(exc), "code": "final_artifact_not_ready"},
        )
    except ReportRetractedError as exc:
        # RPT-13: a retracted report is not delivered to any consumer. The fixed, non-clinical sentence; nothing was written.
        return JSONResponse(  # type: ignore[return-value]
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": str(exc), "code": "report_retracted"},
        )
    except ValueError as exc:
        raise _bad_request(exc)
    # After the release committed: tell the patient that something new is waiting (no detail of the report; clinical/patient_notices.py).
    # Never turns the release into an error.
    try:
        from clinical import patient_notices

        patient_notices.notify_report_ready_for(dao, session, target)
    except Exception:  # noqa: BLE001
        pass
    return ReleaseRecorded(release_id=str(release_id))


# ─── Staff reads for the human tools ─────────────────────────────────────────


class ReportStatus(BaseModel):
    """A report's state and identity within the CALLER'S organisation. No content, no claims."""

    report_id: str
    interpretation_id: str
    state: str
    is_retracted: bool
    created_at: str


class ReportRevision(BaseModel):
    """
    `revision` is the authoritative revision block. THE KEY IS ALWAYS PRESENT ON A 200, and `{}` means
    the lookup SUCCEEDED and found nothing to say. Every failure is a non-200 status, so an empty
    object can never be mistaken for "the lookup failed".
    """

    report_id: str
    revision: dict[str, Any]


class SignoffClaim(BaseModel):
    """One claim on the report, WITHOUT its reason, variant, classification or evidence."""

    claim_id: str
    claim_type: str
    actor_id: str
    recorded_at: str


class SignoffState(BaseModel):
    """Where a report's sign-off stands. Facts only: no claim text, no report content, no hash value."""

    report_id: str
    interpretation_id: str
    state: str
    is_retracted: bool
    approver_id: Optional[str] = None
    approved_at: Optional[str] = None
    has_content_hash: bool
    claims: list[SignoffClaim]


REVISION_UNREADABLE = "revision_record_unreadable"


@router.get(
    "/reports/{report_id}",
    response_model=ReportStatus,
    summary="A report's state, interpretation and retraction flag in the CALLER'S OWN organisation",
    responses=_COMMON,
)
def read_report_status(
    report_id: str,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> ReportStatus:
    """`DataAccess.read_report_status`, and nothing else. The organisation is `Session.org_id`; a report in
    another organisation is the same 404 as one that does not exist."""
    target = _target(report_id)
    try:
        report = dao.read_report_status(session, target)
    except AuthorizationError:
        raise _forbidden()
    if report is None:
        raise _not_found()
    return ReportStatus(
        report_id=str(report["id"]),
        interpretation_id=str(report["interpretation_id"]),
        state=str(report["state"]),
        is_retracted=bool(report["is_retracted"]),
        created_at=report["created_at"].isoformat(),
    )


@router.get(
    "/reports/{report_id}/revision",
    response_model=ReportRevision,
    summary="A report's authoritative revision facts in the CALLER'S OWN organisation",
    responses={
        **_COMMON,
        500: {
            "model": CodedErrorResponse,
            "description": "The revision record cannot be read (code revision_record_unreadable)",
        },
    },
)
def read_report_revision(
    report_id: str,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.read_report_revision`, and nothing else.

    NO FAILURE BECOMES AN EMPTY ANSWER. An authorization refusal is 403, an unknown or cross-organisation
    report is 404, a revision record that cannot be read into a true sentence is a 500 carrying
    `code: revision_record_unreadable`, and any other failure is the service's ordinary 500. Only a
    lookup that SUCCEEDED returns 200, and then `revision` may legitimately be `{}`."""
    target = _target(report_id)
    try:
        revision = dao.read_report_revision(session, target)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except (BrokenRevisionRecordError, IncompleteClinicianIdentityError) as exc:
        # The second case is a retraction (or amendment) whose author's printed identity is incomplete: the
        # revision cannot be STATED truthfully, which is exactly what "unreadable" means to a tool.
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"detail": str(exc), "code": REVISION_UNREADABLE},
        )
    return JSONResponse(content=jsonable_encoder({"report_id": str(target), "revision": revision}))


@router.get(
    "/reports/{report_id}/signoff-state",
    response_model=SignoffState,
    summary="Where a report's sign-off stands, in the CALLER'S OWN organisation (read-only)",
    responses=_COMMON,
)
def read_signoff_state(
    report_id: str,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> SignoffState:
    """`DataAccess.read_signoff_state`, and nothing else. READ-ONLY: it records no claim, moves no report and
    writes no audit row. The organisation is `Session.org_id`; another organisation's report is the same 404 as
    one that does not exist, and a caller without a reading role gets the uniform 403 before any lookup."""
    target = _target(report_id)
    try:
        sign_off = dao.read_signoff_state(session, target)
    except AuthorizationError:
        raise _forbidden()
    if sign_off is None:
        raise _not_found()
    return SignoffState(
        report_id=str(sign_off["id"]),
        interpretation_id=str(sign_off["interpretation_id"]),
        state=str(sign_off["state"]),
        is_retracted=bool(sign_off["is_retracted"]),
        approver_id=str(sign_off["approver_id"]) if sign_off["approver_id"] is not None else None,
        approved_at=sign_off["approved_at"].isoformat() if sign_off["approved_at"] is not None else None,
        has_content_hash=bool(sign_off["has_content_hash"]),
        claims=[
            SignoffClaim(
                claim_id=str(c["id"]),
                claim_type=str(c["claim_type"]),
                actor_id=str(c["actor_id"]),
                recorded_at=str(c["recorded_at"]),
            )
            for c in sign_off["claims"]
        ],
    )


# ─── RPT-04: the formal clinical review AFTER a retraction (a stage of its own) ───────────────────────────────────


@router.get(
    "/retraction-reviews",
    summary="The worklist of post-retraction clinical reviews",
    responses=_COMMON,
)
def list_retraction_reviews(
    state: str = "open",
    limit: Optional[str] = None,
    offset: Optional[str] = None,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.list_retraction_reviews` (RPT-04), read-only; paging is validated by the domain."""
    try:
        rows = dao.list_retraction_reviews(session, state=state, limit=limit, offset=offset)
    except AuthorizationError:
        raise _forbidden()
    except ValueError as exc:
        raise _bad_request(exc)
    return JSONResponse(content=jsonable_encoder({"reviews": rows}))


@router.get(
    "/retractions/{retraction_id}/review-history",
    summary="The whole life of one retraction's clinical review (read-only)",
    responses=_COMMON,
)
def read_retraction_review_history(
    retraction_id: str,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.get_retraction_review_history` (RPT-04), read-only."""
    target = _target(retraction_id)
    try:
        history = dao.get_retraction_review_history(session, target)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    return JSONResponse(content=jsonable_encoder(history))


@router.post(
    "/retractions/{retraction_id}/review-assignment",
    status_code=status.HTTP_201_CREATED,
    response_model=RecordedId,
    summary="Assign the clinical reviewer of a retraction (Approver, Administrator)",
    responses={
        **_COMMON,
        400: {"model": ErrorResponse, "description": "Assignee not an enabled Approver, or already completed"},
    },
)
def assign_retraction_review(
    retraction_id: str,
    body: ReviewAssignmentRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> RecordedId:
    """`DataAccess.assign_retraction_review` (RPT-04), and nothing else."""
    target = _target(retraction_id)
    try:
        event_id = dao.assign_retraction_review(session, target, _target(body.assignee_id), body.note)
    except TwoPersonApprovalError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except ValueError as exc:
        raise _bad_request(exc)
    return RecordedId(id=str(event_id))


@router.post(
    "/retractions/{retraction_id}/review-completion",
    status_code=status.HTTP_201_CREATED,
    response_model=RecordedId,
    summary="Record the outcome of a retraction's clinical review (the assigned reviewer)",
    responses={
        **_COMMON,
        400: {
            "model": ErrorResponse,
            "description": "Unknown outcome, blank notes, not assigned, or already completed",
        },
    },
)
def complete_retraction_review(
    retraction_id: str,
    body: ReviewCompletionRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> RecordedId:
    """`DataAccess.complete_retraction_review` (RPT-04), and nothing else."""
    target = _target(retraction_id)
    try:
        event_id = dao.complete_retraction_review(session, target, body.outcome, body.note)
    except TwoPersonApprovalError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except NotAssignedReviewerError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except ValueError as exc:
        raise _bad_request(exc)
    return RecordedId(id=str(event_id))


# ─── RPT-01: the FINAL signed report, generated server-side after sign-off and stored byte for byte ──────────────────

_FINAL_MEDIA = {
    "results-json": ("application/json", "geper_results.json"),
    "full-pdf": ("application/pdf", "geper_report_full.pdf"),
    "short-pdf": ("application/pdf", "geper_report_short.pdf"),
}


@router.get(
    "/final-report/renderer-status",
    summary="Can this service generate the final signed report? (Approver)",
    responses=_COMMON,
)
def final_report_renderer_status(
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.final_report_renderer_available` (RPT-01), read-only. A sign-off tool asks before it approves."""
    try:
        available = dao.final_report_renderer_available(session)
    except AuthorizationError:
        raise _forbidden()
    return JSONResponse(content={"available": bool(available)})


@router.get(
    "/reports/{report_id}/patient-summary",
    summary="The sealed patient summary of a report, or the preview of what sealing would store (nothing is written)",
    responses={
        **_COMMON,
        400: {"model": ErrorResponse, "description": "The report has no result document to summarise"},
    },
)
def get_patient_summary(
    report_id: str,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.get_report_patient_summary`, and nothing else. The body is built only from fixed sentences (clinical/patient_summary.py)."""
    target = _target(report_id)
    try:
        record = dao.get_report_patient_summary(session, target)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except ValueError as exc:
        raise _bad_request(exc)
    return JSONResponse(status_code=status.HTTP_200_OK, content=jsonable_encoder(record))


@router.post(
    "/reports/{report_id}/patient-summary",
    summary="Seal the patient summary of an approved report (the Approver who signed). It is shown to the patient only if the deployment switch is on",
    responses={
        **_COMMON,
        400: {
            "model": ErrorResponse,
            "description": "Not approved, retracted, already sealed, or no result document to summarise",
        },
    },
)
def seal_patient_summary(
    report_id: str,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.seal_patient_summary`, and nothing else. The caller supplies no text: the body is built by the server."""
    target = _target(report_id)
    try:
        record = dao.seal_patient_summary(session, target)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except ValueError as exc:
        raise _bad_request(exc)
    return JSONResponse(status_code=status.HTTP_201_CREATED, content=jsonable_encoder(record))


@router.post(
    "/reports/{report_id}/final-report",
    summary="Generate and store the final signed report of an approved report (the Approver who signed)",
    responses={
        **_COMMON,
        400: {"model": ErrorResponse, "description": "Not approved, retracted, or its seal no longer verifies"},
        409: {
            "model": CodedErrorResponse,
            "description": "The signing clinician's printed identity is incomplete (code signing_identity_incomplete)",
        },
        502: {"model": CodedErrorResponse, "description": "The renderer failed (code final_report_render_failed)"},
        503: {"model": CodedErrorResponse, "description": "No renderer here (code final_report_renderer_unavailable)"},
    },
)
def finalise_report(
    report_id: str,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.finalise_report` (RPT-01), and nothing else. Idempotent: a second call returns the stored record."""
    target = _target(report_id)
    try:
        record = dao.finalise_report(session, target)
    except PanelNotRecordedError as exc:
        return _panel_not_recorded(exc)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except FinalReportRendererUnavailable as exc:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"detail": str(exc), "code": "final_report_renderer_unavailable"},
        )
    except IncompleteClinicianIdentityError as exc:
        # R10: the signing clinician's name, registration number and hospital must all be on file before a report is rendered. This is a
        # condition the caller can put right (an Administrator sets the identity), not a server fault: a coded 409, never a bare 500.
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": str(exc), "code": "signing_identity_incomplete"},
        )
    except FinalReportRenderFailed as exc:
        return JSONResponse(
            status_code=status.HTTP_502_BAD_GATEWAY,
            content={"detail": str(exc), "code": "final_report_render_failed"},
        )
    except ArtifactStoreError as exc:
        # D-07: the immutable store is not configured, unreachable, or returned bytes that did not verify. Nothing was recorded.
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "detail": f"the final-artefact store could not store and verify the report ({type(exc).__name__})",
                "code": "final_artifact_store_unavailable",
            },
        )
    except ValueError as exc:
        raise _bad_request(exc)
    return JSONResponse(
        status_code=status.HTTP_201_CREATED if record.get("created") else status.HTTP_200_OK,
        content=jsonable_encoder(record),
    )


@router.get(
    "/reports/{report_id}/final-report-record",
    summary="The integrity record of a report's stored final artefacts (hashes only)",
    responses=_COMMON,
)
def read_final_report_record(
    report_id: str,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.get_final_report_record` (RPT-01), read-only: the canonical pre-sign-off `document_sha256` and the three
    final-file hashes, kept as distinct records."""
    target = _target(report_id)
    try:
        record = dao.get_final_report_record(session, target)
    except AuthorizationError:
        raise _forbidden()
    if record is None:
        raise _not_found()
    return JSONResponse(content=jsonable_encoder(record))


@router.get(
    "/reports/{report_id}/final-report/{kind}",
    summary="Download one stored final artefact, byte for byte (results-json, full-pdf, short-pdf)",
    responses={**_COMMON, 500: {"model": CodedErrorResponse, "description": "Stored bytes no longer match their hash"}},
)
def download_final_report(
    report_id: str,
    kind: str,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.get_final_report_artifact` (RPT-01). The body is exactly the stored bytes; `X-Content-SHA256` carries their
    hash, which the server re-verified on this read. An unknown `kind` is the same 404 as a missing report."""
    target = _target(report_id)
    if kind not in _FINAL_MEDIA:
        raise _not_found()
    try:
        data, digest = dao.get_final_report_artifact(session, target, kind)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except ReportRetractedError as exc:
        # RPT-13: a retracted report's artefact is never served by this route again (the original stays in the store; internal
        # audit reads it through `/retracted-final-report/{kind}`).
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={"detail": str(exc), "code": "report_retracted"},
            headers={"Cache-Control": "no-store"},
        )
    except FinalReportIntegrityError as exc:
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"detail": str(exc), "code": "final_report_integrity_failure"},
        )
    except ArtifactStoreError as exc:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "detail": f"the final-artefact store could not be read ({type(exc).__name__})",
                "code": "final_artifact_store_unavailable",
            },
        )
    media, filename = _FINAL_MEDIA[kind]
    return Response(
        content=data,
        media_type=media,
        headers={
            "X-Content-SHA256": digest,
            "Cache-Control": "no-store",
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )


@router.get(
    "/reports/{report_id}/retracted-final-report/{kind}",
    summary="AUDIT ONLY: read the original signed artefact of a RETRACTED report (Auditor, Administrator)",
    responses={
        **_COMMON,
        400: {
            "model": ErrorResponse,
            "description": "The report is not retracted (this path serves retracted reports only)",
        },
        500: {"model": CodedErrorResponse, "description": "Stored bytes no longer match their hash"},
    },
)
def read_retracted_final_report_for_audit(
    report_id: str,
    kind: str,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.get_retracted_final_report_for_audit` (RPT-13 d). NOT a download: the body is a JSON envelope that says RETRACTED /
    WITHDRAWN, that it is an audit copy and not to be used, the original bytes' SHA-256 and size, and the bytes themselves
    base64-encoded (decode to get the original signed file, byte for byte, and hash it). Every read is audited."""
    import base64

    target = _target(report_id)
    if kind not in _FINAL_MEDIA:
        raise _not_found()
    try:
        record = dao.get_retracted_final_report_for_audit(session, target, kind)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except FinalReportIntegrityError as exc:
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"detail": str(exc), "code": "final_report_integrity_failure"},
        )
    except ArtifactStoreError as exc:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "detail": f"the final-artefact store could not be read ({type(exc).__name__})",
                "code": "final_artifact_store_unavailable",
            },
        )
    except ValueError as exc:
        raise _bad_request(exc)
    data = record.pop("data")
    body = {**record, "content_base64": base64.b64encode(data).decode("ascii")}
    return JSONResponse(
        content=jsonable_encoder(body),
        headers={
            "Cache-Control": "no-store",
            "X-Report-Status": "RETRACTED-WITHDRAWN",
            "X-Audit-Copy-Only": "true",
            "X-Content-SHA256": str(record["sha256"]),
            "X-Content-Type-Options": "nosniff",
        },
    )


# ─── D-07: legal holds on final signed artefacts, and the reconciliation check ───────────────────────────────────────────────


class LegalHoldPlacementRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str
    scope: str
    reference: Optional[str] = None


class LegalHoldReleaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str


class LegalHoldReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    authorise: bool
    reason: str


class LegalHoldPlaced(BaseModel):
    hold_id: str


def _hold_conflict(exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=status.HTTP_409_CONFLICT, content={"detail": str(exc), "code": "legal_hold_state"})


@router.post(
    "/reports/{report_id}/legal-holds",
    status_code=status.HTTP_201_CREATED,
    response_model=LegalHoldPlaced,
    summary="Place a legal hold on a report's final signed artefacts (Legal and Privacy)",
    responses={**_COMMON, 400: {"model": ErrorResponse, "description": "A reason and a scope are required"}},
)
def place_legal_hold(
    report_id: str,
    body: LegalHoldPlacementRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.place_legal_hold` (D-07), and nothing else: the actor is the session user, fixed by the domain method."""
    target = _target(report_id)
    try:
        hold_id = dao.place_legal_hold(session, target, body.reason, body.scope, body.reference)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except ArtifactStoreError as exc:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "detail": f"the hold could not be mirrored to the artefact store ({type(exc).__name__}); nothing was recorded",
                "code": "final_artifact_store_unavailable",
            },
        )
    except ValueError as exc:
        raise _bad_request(exc)
    return LegalHoldPlaced(hold_id=str(hold_id))


@router.post(
    "/legal-holds/{hold_id}/release-request",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Request release of a legal hold (Legal and Privacy)",
    responses={
        **_COMMON,
        409: {
            "model": CodedErrorResponse,
            "description": "Not in a state that can be requested (code legal_hold_state)",
        },
    },
)
def request_legal_hold_release(
    hold_id: str,
    body: LegalHoldReleaseRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    target = _target(hold_id)
    try:
        dao.request_legal_hold_release(session, target, body.reason)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except LegalHoldError as exc:
        return _hold_conflict(exc)
    except ValueError as exc:
        raise _bad_request(exc)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/legal-holds/{hold_id}/release-review",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Authorise or decline a hold-release request (a different Legal and Privacy person)",
    responses={
        **_COMMON,
        409: {
            "model": CodedErrorResponse,
            "description": "No pending request, or the reviewer is the requester (code legal_hold_state)",
        },
    },
)
def review_legal_hold_release(
    hold_id: str,
    body: LegalHoldReviewRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    target = _target(hold_id)
    try:
        dao.review_legal_hold_release(session, target, body.authorise, body.reason)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except LegalHoldError as exc:
        return _hold_conflict(exc)
    except ArtifactStoreError as exc:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "detail": f"the hold could not be cleared in the artefact store ({type(exc).__name__}); it stays in force",
                "code": "final_artifact_store_unavailable",
            },
        )
    except ValueError as exc:
        raise _bad_request(exc)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/legal-holds",
    summary="List legal holds with their derived status and full event history",
    responses=_COMMON,
)
def list_legal_holds(
    report_id: Optional[str] = None,
    in_force_only: bool = False,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    target = _target(report_id) if report_id else None
    try:
        holds = dao.list_legal_holds(session, target, in_force_only)
    except AuthorizationError:
        raise _forbidden()
    return JSONResponse(content=jsonable_encoder(holds))


@router.get(
    "/final-artifacts/reconciliation",
    summary="Reconcile the recorded final artefacts with the object store (Administrator, Auditor)",
    responses=_COMMON,
)
def reconcile_final_artifacts(
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.reconcile_final_artifacts` (D-07): reads back and re-hashes every recorded object, lists orphans, and compares the
    store's legal-hold flags and lock dates with the database. A clean organisation returns empty lists."""
    try:
        findings = dao.reconcile_final_artifacts(session)
    except AuthorizationError:
        raise _forbidden()
    except ArtifactStoreError as exc:
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "detail": f"the artefact store could not be examined ({type(exc).__name__})",
                "code": "final_artifact_store_unavailable",
            },
        )
    return JSONResponse(content=jsonable_encoder(findings))


class DataPrincipalRequestRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    patient_id: str
    kind: str
    details: str


class DataPrincipalRequestEventBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event: str
    note: str


def _dpr_conflict(exc: Exception) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_409_CONFLICT, content={"detail": str(exc), "code": "data_principal_request_state"}
    )


@router.post(
    "/data-principal-requests",
    status_code=status.HTTP_201_CREATED,
    summary="Record a Data Principal request received off the portal (Legal and Privacy, Administrator)",
    responses={**_COMMON, 400: {"model": ErrorResponse, "description": "Unknown kind or empty details"}},
)
def record_data_principal_request(
    body: DataPrincipalRequestRecord,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    target = _target(body.patient_id)
    try:
        created = dao.record_data_principal_request(session, target, body.kind, body.details)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except ValueError as exc:
        raise _bad_request(exc)
    return JSONResponse(status_code=status.HTTP_201_CREATED, content=jsonable_encoder(created))


@router.get(
    "/data-principal-requests",
    summary="List Data Principal requests with status, due date and overdue flag (Legal and Privacy, Administrator, Auditor)",
    responses=_COMMON,
)
def list_data_principal_requests(
    open_only: bool = False,
    overdue_only: bool = False,
    patient_id: Optional[str] = None,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    target = _target(patient_id) if patient_id else None
    try:
        rows = dao.list_data_principal_requests(session, open_only, overdue_only, target)
    except AuthorizationError:
        raise _forbidden()
    return JSONResponse(content=jsonable_encoder(rows))


@router.get(
    "/data-principal-requests/inbox",
    summary="Staff inbox: open requests of one kind (default patient cancel requests) with what needs attention; sends nothing (Legal and Privacy, Administrator, Auditor)",
    responses={
        **_COMMON,
        400: {"model": ErrorResponse, "description": "Unknown kind"},
    },  # QA-F08: `_bad_request` sends no `code`
)
def data_principal_request_inbox(
    kind: str = "order_cancellation",
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    try:
        out = dao.get_data_principal_request_inbox(session, kind)
    except AuthorizationError:
        raise _forbidden()
    except ValueError as exc:
        raise _bad_request(exc)
    return JSONResponse(content=jsonable_encoder(out))


class DataPrincipalRequestPeriodBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: str
    due_days: int
    basis_note: str


@router.get(
    "/data-principal-request-periods",
    summary="The response period in force for each kind of Data Principal request (Legal and Privacy, Administrator, Auditor)",
    responses=_COMMON,
)
def read_data_principal_request_periods(
    session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)
):
    try:
        rows = dao.get_data_principal_request_periods(session)
    except AuthorizationError:
        raise _forbidden()
    return JSONResponse(content=jsonable_encoder(rows))


@router.put(
    "/data-principal-request-periods",
    summary="Set the response period for one kind of request, as a new version with its basis (Legal and Privacy, Administrator)",
    responses=_COMMON,
)
def set_data_principal_request_period(
    body: DataPrincipalRequestPeriodBody,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    try:
        row = dao.set_data_principal_request_period(session, body.kind, body.due_days, body.basis_note)
    except AuthorizationError:
        raise _forbidden()
    except ValueError as exc:
        raise _bad_request(exc)
    return JSONResponse(content=jsonable_encoder(row))


@router.post(
    "/data-principal-requests/{request_id}/events",
    summary="Acknowledge, resolve or reject a Data Principal request (Legal and Privacy)",
    responses={
        **_COMMON,
        409: {
            "model": CodedErrorResponse,
            "description": "Already closed or already acknowledged (code data_principal_request_state)",
        },
    },
)
def record_data_principal_request_event(
    request_id: str,
    body: DataPrincipalRequestEventBody,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    target = _target(request_id)
    try:
        updated = dao.record_data_principal_request_event(session, target, body.event, body.note)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except DataPrincipalRequestError as exc:
        return _dpr_conflict(exc)
    except ValueError as exc:
        raise _bad_request(exc)
    return JSONResponse(content=jsonable_encoder(updated))


@router.get(
    "/reports/{report_id}/render-gate",
    summary="Whether a report may be rendered, for whom, and why not (read from the database, never from the caller)",
    responses=_COMMON,
)
def get_report_render_gate(
    report_id: str,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """`DataAccess.get_report_render_gate`: what a renderer must ask before rendering any section. Returns no report content."""
    target = _target(report_id)
    try:
        gate = dao.get_report_render_gate(session, target)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    return JSONResponse(content=jsonable_encoder(gate))


# ─── breach operations (migration 0031): a ledger; this API submits and sends nothing ───────────────────────────────────────────────────


class BreachIncidentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str
    summary: str
    incident_type: str
    aware_at: AwareDatetime
    occurred_at: Optional[AwareDatetime] = None
    incident_category: Optional[str] = None
    affected_systems: Optional[list[str]] = None
    detected_at: Optional[AwareDatetime] = None
    reporter_user_id: Optional[str] = None


class BreachEvidenceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    description: str
    sha256: str
    location_ref: str


class BreachAffectedEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    patient_id: str
    basis: str


class BreachAffectedBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    patients: list[BreachAffectedEntry]


class BreachReportBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    regime: str
    content: dict[str, str]


class BreachDecisionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: str
    note: str


class BreachSubmissionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    happened_at: AwareDatetime
    note: str
    reference: Optional[str] = None


class BreachAcknowledgementBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    happened_at: AwareDatetime
    reference: str
    note: str


class BreachDeliveryBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    patient_id: str
    outcome: str
    channel: str
    note: Optional[str] = None


def _breach_call(call, status_code: int = status.HTTP_200_OK):
    """Runs one domain call (passed as a thunk so the handler itself still contains exactly one `dao.` call) and maps its refusals."""
    try:
        out = call()
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except ValueError as exc:
        raise _bad_request(exc)
    return JSONResponse(status_code=status_code, content=jsonable_encoder(out))


@router.get(
    "/breach-incidents", summary="List breach incidents (Legal and Privacy, Administrator, Auditor)", responses=_COMMON
)
def list_breach_incidents(session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)):
    return _breach_call(lambda: dao.list_breach_incidents(session))


@router.post(
    "/breach-incidents",
    status_code=status.HTTP_201_CREATED,
    summary="Declare an incident and start its clocks (Legal and Privacy, Administrator). Records only; reports nothing.",
    responses=_COMMON,
)
def declare_breach_incident(
    body: BreachIncidentBody,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    return idempotency.run(
        dao,
        session,
        "POST /review/breach-incidents",
        idempotency_key,
        body,
        lambda: _breach_call(
            lambda: dao.declare_breach_incident(
                session,
                body.title,
                body.summary,
                body.incident_type,
                body.aware_at,
                body.occurred_at,
                body.incident_category,
                body.affected_systems,
                body.detected_at,
                _target(body.reporter_user_id) if body.reporter_user_id else None,
            ),
            status_code=status.HTTP_201_CREATED,
        ),
    )


@router.get(
    "/breach-incidents/due-soon",
    summary="Obligations that are overdue or fall due within the warning window (a read: this API sends nothing)",
    responses=_COMMON,
)
def list_breach_due_soon(
    within_hours: Optional[float] = None,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    return _breach_call(lambda: dao.list_breach_due_soon(session, within_hours))


@router.get(
    "/breach-incidents/{incident_id}/evidence-bundle",
    summary="Everything recorded about one incident, with a digest of it (unsigned; counts of people, never names)",
    responses=_COMMON,
)
def export_breach_evidence_bundle(
    incident_id: str, session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)
):
    return _breach_call(lambda: dao.export_breach_evidence_bundle(session, _target(incident_id)))


@router.get(
    "/breach-incidents/{incident_id}/draft",
    summary="A pre-filled report for one regime, to edit and then prepare (writes nothing)",
    responses=_COMMON,
)
def read_breach_report_draft(
    incident_id: str,
    regime: str = "",
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    """INDIA PRIVACY (DPDP Rules 2025, Rule 7). `regime` is `dpdp_principal_notice`, `dpdp_board_initial`, `dpdp_board_detailed` or
    `cert_in`. The answer's `content` is what `POST /review/breach-incidents/{id}/reports` takes, with what the record already says."""
    return _breach_call(lambda: dao.get_breach_report_draft(session, _target(incident_id), regime))


@router.get(
    "/breach-incidents/{incident_id}", summary="One incident and where each obligation stands", responses=_COMMON
)
def read_breach_incident(
    incident_id: str, session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)
):
    return _breach_call(lambda: dao.get_breach_incident(session, _target(incident_id)))


@router.post(
    "/breach-incidents/{incident_id}/evidence",
    status_code=status.HTTP_201_CREATED,
    summary="Attach evidence by SHA-256 and location (the file is never stored here)",
    responses=_COMMON,
)
def add_breach_evidence(
    incident_id: str,
    body: BreachEvidenceBody,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    return idempotency.run(
        dao,
        session,
        f"POST /review/breach-incidents/{incident_id}/evidence",
        idempotency_key,
        body,
        lambda: _breach_call(
            lambda: dao.add_breach_evidence(
                session, _target(incident_id), body.description, body.sha256, body.location_ref
            ),
            status_code=status.HTTP_201_CREATED,
        ),
    )


@router.post(
    "/breach-incidents/{incident_id}/affected",
    status_code=status.HTTP_201_CREATED,
    summary="Record the affected patients (confirmed or possible), as produced by the breach-impact tool",
    responses=_COMMON,
)
def record_breach_affected(
    incident_id: str,
    body: BreachAffectedBody,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    return _breach_call(
        lambda: dao.record_breach_affected(session, _target(incident_id), [e.model_dump() for e in body.patients]),
        status_code=status.HTTP_201_CREATED,
    )


@router.get(
    "/breach-incidents/{incident_id}/notice-worklist",
    summary="Affected patients not yet recorded as notified (identifiers only)",
    responses=_COMMON,
)
def breach_notice_worklist(
    incident_id: str, session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)
):
    return _breach_call(lambda: dao.list_breach_notice_worklist(session, _target(incident_id)))


@router.post(
    "/breach-incidents/{incident_id}/notice-deliveries",
    status_code=status.HTTP_201_CREATED,
    summary="Record that the approved notice reached, or could not reach, one affected patient (a person did it; this API sends nothing)",
    responses=_COMMON,
)
def record_breach_notice_delivery(
    incident_id: str,
    body: BreachDeliveryBody,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    return _breach_call(
        lambda: dao.record_breach_notice_delivery(
            session, _target(incident_id), _target(body.patient_id), body.outcome, body.channel, body.note
        ),
        status_code=status.HTTP_201_CREATED,
    )


@router.post(
    "/breach-incidents/{incident_id}/reports",
    status_code=status.HTTP_201_CREATED,
    summary="Prepare a report (CERT-In, DPDP Board initial or detailed, or the notice to affected people) for approval",
    responses=_COMMON,
)
def prepare_breach_report(
    incident_id: str,
    body: BreachReportBody,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
):
    return idempotency.run(
        dao,
        session,
        f"POST /review/breach-incidents/{incident_id}/reports",
        idempotency_key,
        body,
        lambda: _breach_call(
            lambda: dao.prepare_breach_report(session, _target(incident_id), body.regime, body.content),
            status_code=status.HTTP_201_CREATED,
        ),
    )


@router.post(
    "/breach-reports/{report_id}/decision",
    status_code=status.HTTP_201_CREATED,
    summary="Approve or reject a prepared report (not the person who prepared it)",
    responses=_COMMON,
)
def decide_breach_report(
    report_id: str,
    body: BreachDecisionBody,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    return _breach_call(
        lambda: dao.decide_breach_report(session, _target(report_id), body.decision, body.note),
        status_code=status.HTTP_201_CREATED,
    )


@router.post(
    "/breach-reports/{report_id}/submission",
    status_code=status.HTTP_201_CREATED,
    summary="RECORD that an approved report was submitted elsewhere, by a person, at a stated time. Submits nothing.",
    responses=_COMMON,
)
def record_breach_report_submission(
    report_id: str,
    body: BreachSubmissionBody,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    return _breach_call(
        lambda: dao.record_breach_report_submission(
            session, _target(report_id), body.happened_at, body.note, body.reference
        ),
        status_code=status.HTTP_201_CREATED,
    )


@router.post(
    "/breach-reports/{report_id}/acknowledgement",
    status_code=status.HTTP_201_CREATED,
    summary="RECORD the receiving body's acknowledgement and its reference",
    responses=_COMMON,
)
def record_breach_report_acknowledgement(
    report_id: str,
    body: BreachAcknowledgementBody,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
):
    return _breach_call(
        lambda: dao.record_breach_report_acknowledgement(
            session, _target(report_id), body.happened_at, body.reference, body.note
        ),
        status_code=status.HTTP_201_CREATED,
    )


@router.post(
    "/breach-reports/{report_id}/send-to-affected",
    summary="Give the APPROVED notice to affected people to every affected patient: portal, and e-mail where switched on",
    responses=_COMMON,
)
def send_breach_notice_to_affected(
    report_id: str, session: Session = Depends(_get_session), dao: DataAccess = Depends(_get_data_access)
):
    """INDIA PRIVACY (DPDP Rules 2025, Rule 7(1)). Only an approved `dpdp_principal_notice`. Records a delivery per patient (`delivered`
    with a portal login, `could_not_deliver` without one) and is safe to repeat: a patient already notified is not notified again."""
    return _breach_call(lambda: dao.send_breach_notice_to_affected(session, _target(report_id)))
