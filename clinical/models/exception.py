"""
clinical/models/exception.py
────────────────────────────
Exception workflow — vocabulary and enums for blocked orders.

Exceptions are work items (owned, stateful, visible), not log lines.
Each exception tracks why an order is blocked, who owns resolution, and the
resolution history. Reason codes map to owners; reopening on same reason is
tracked per exception to show repeated failures.

Schema:
  CREATE TABLE exceptions (
    id UUID PRIMARY KEY,
    org_id TEXT NOT NULL,
    order_id UUID NOT NULL REFERENCES orders(id),
    category TEXT NOT NULL,
    reason_code TEXT NOT NULL,
    error_message TEXT,
    status TEXT NOT NULL,
    owner TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    last_resolved_by TEXT,
    last_resolved_at TIMESTAMPTZ,
    resolution_action TEXT,
    resolution_note TEXT
  );

  CREATE TABLE exception_events (
    id UUID PRIMARY KEY,
    org_id UUID NOT NULL REFERENCES organisations(org_id),
    exception_id UUID NOT NULL,
    actor TEXT NOT NULL,
    timestamp TIMESTAMPTZ NOT NULL,
    action TEXT NOT NULL,
    action_note TEXT,
    -- w129 GAP-1: composite, so a cross-tenant event row is inexpressible
    -- rather than merely unwritten. The single-column FK it replaces was
    -- satisfied by a row that existed in ANY organisation.
    FOREIGN KEY (exception_id, org_id) REFERENCES exceptions(id, org_id)
  );

Exception methods belong in clinical/data_access.py following the existing
org-isolation pattern (Session-based, org_id from session, no raw queries).
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Optional


class ExceptionCategory(str, enum.Enum):
    """Why the order is blocked."""

    PRECONDITION_FAILURE = "precondition_failure"
    VALIDATION_FAILURE = "validation_failure"
    TRANSIENT_SUBMISSION_FAILURE = "transient_submission_failure"
    INTERPRETATION_FAILURE = "interpretation_failure"


class ExceptionReasonCode(str, enum.Enum):
    """Closed vocabulary of failure reasons, each mapping to an owner."""

    # Precondition failures (orderer owns)
    CONSENT_MISSING = "consent_missing"
    CONSENT_WITHDRAWN = "consent_withdrawn"

    # Validation failures (lab_operator owns) — identity checks
    PATIENT_UNRESOLVED = "patient_unresolved"
    SAMPLE_UNRESOLVED = "sample_unresolved"
    # Test-expected aliases for validation layer
    SAMPLE_NOT_FOUND = "sample_not_found"

    # Validation failures (lab_operator owns) — order checks
    INDICATION_MISSING = "indication_missing"
    ORDER_CANCELLED = "order_cancelled"

    # Validation failures (lab_operator owns) — QC checks
    QC_PENDING = "qc_pending"
    QC_FAILED = "qc_failed"

    # Validation failures (lab_operator owns) — VCF file checks
    VCF_MISSING = "vcf_missing"
    VCF_UNREADABLE = "vcf_unreadable"
    VCF_FORMAT_INVALID = "vcf_format_invalid"
    # Test-expected alias for validation layer
    VCF_INVALID = "vcf_invalid"

    # Validation failures (lab_operator owns) — VCF header checks
    VCF_HEADER_MISSING = "vcf_header_missing"
    VCF_HEADER_MALFORMED = "vcf_header_malformed"
    # Test-expected alias
    VCF_HEADER_INVALID = "vcf_header_invalid"

    # Validation failures (lab_operator owns) — VCF assembly checks
    VCF_BUILD_NOT_DECLARED = "vcf_build_not_declared"
    VCF_BUILD_NOT_RECOGNISED = "vcf_build_not_recognised"
    VCF_BUILD_MISMATCH = "vcf_build_mismatch"
    # Test-expected alias
    ASSEMBLY_MISMATCH = "assembly_mismatch"

    # Validation failures (lab_operator owns) — VCF sample column checks
    VCF_SAMPLE_COLUMN_MISSING = "vcf_sample_column_missing"
    # D-02 (founder decision): the VCF's single sample column IS the platform-controlled sample UUID
    VCF_MULTI_SAMPLE = "vcf_multi_sample"
    VCF_SAMPLE_MISMATCH = "vcf_sample_mismatch"
    # Test-expected alias
    SAMPLE_COLUMN_MISSING = "sample_column_missing"

    # Validation failures (lab_operator owns) — VCF variant count checks
    VCF_NO_VARIANTS = "vcf_no_variants"
    # Test-expected alias
    VARIANT_COUNT_ZERO = "variant_count_zero"

    # Submission failures (lab_operator owns)
    BIJ_AI_TIMEOUT = "bij_ai_timeout"
    BIJ_AI_ERROR_OTHER = "bij_ai_error_other"
    # The pipeline run succeeded but its result could not be written as
    # clinical records (2026-09-12, D0). Not a Bij AI error: reporting it as
    # bij_ai_error_other would send the lab looking at the engine.
    CLINICAL_RECORD_WRITE_FAILED = "clinical_record_write_failed"
    # The VCF's content differed after the engine ran from what the worker hashed before it (or the file could no
    # longer be read from its approved path). The result describes bytes we cannot vouch for, so nothing is recorded
    # and nothing retries it: a person looks at who touched the file.
    VCF_CHANGED_DURING_RUN = "vcf_changed_during_run"

    # FOUNDER DECISION (DATA-01): a patient born on 29 February is routed to MANUAL REVIEW until Clinical and Legal/Privacy
    # approve an age-calculation policy (which day is the 18th birthday of a 29-February birth is a policy choice, not an
    # engineering one). A precondition failure, NOT a transient one: the retry scheduler retries only the transient category,
    # so this is never retried automatically and the engine is never run for it.
    MANUAL_REVIEW_REQUIRED = "manual_review_required"

    # DATA-15: the FASTQ scanner found a pair of files whose bytes are already recorded under a DIFFERENT sample id of the same
    # organisation. Identical sequencing data under two sample ids is a sample mix-up or a duplicate submission until a person says
    # otherwise; the second sample is never given a FASTQ set automatically.
    FASTQ_DUPLICATE_CONTENT_OTHER_SAMPLE = "fastq_duplicate_content_other_sample"

    # The submitted vcf_path was refused by the storage policy (geper/api/vcf_paths.py) when the worker re-checked it
    # before touching the file. The path is deliberately NOT in the exception text. VCF_ROOT_NOT_CONFIGURED is the
    # deployment's fault (GEPER_VCF_ROOT unset or not a directory), the rest are the submission's.
    VCF_ROOT_NOT_CONFIGURED = "vcf_root_not_configured"
    VCF_PATH_INVALID = "vcf_path_invalid"
    VCF_PATH_TRAVERSAL = "vcf_path_traversal"
    VCF_PATH_OUTSIDE_ORGANISATION_DIRECTORY = "vcf_path_outside_organisation_directory"
    VCF_PATH_NOT_A_VCF = "vcf_path_not_a_vcf"
    VCF_PATH_NOT_A_FILE = "vcf_path_not_a_file"

    # Migration 0056: the FASTQ-to-VCF pipeline refused a run, the run failed, or its VCF could not be put in the organisation's VCF
    # directory. A person looks at the sequencing data or the pipeline; nothing retries it automatically.
    PIPELINE_RUN_FAILED = "pipeline_run_failed"
    # The pipeline's own QC failed the FASTQ files although the lab's QC passed the sample: nothing is interpreted until a person has
    # compared the two (resequence, or start the analysis again once the files are confirmed).
    PIPELINE_QC_FAILED = "pipeline_qc_failed"
    # A run made no progress (no new stage or percentage, or no answer from the pipeline) for PIPELINE_STARTER_MAX_STALL_HOURS and was
    # stopped as hung. The sample can be started again.
    PIPELINE_NO_PROGRESS = "pipeline_no_progress"


# Reason code to owner mapping (immutable after creation)
REASON_CODE_TO_OWNER = {
    # Precondition failures (orderer)
    ExceptionReasonCode.CONSENT_MISSING: "orderer",
    ExceptionReasonCode.CONSENT_WITHDRAWN: "orderer",
    # Validation failures (lab_operator)
    ExceptionReasonCode.PATIENT_UNRESOLVED: "lab_operator",
    ExceptionReasonCode.SAMPLE_UNRESOLVED: "lab_operator",
    ExceptionReasonCode.SAMPLE_NOT_FOUND: "lab_operator",
    ExceptionReasonCode.INDICATION_MISSING: "lab_operator",
    ExceptionReasonCode.ORDER_CANCELLED: "lab_operator",
    ExceptionReasonCode.QC_PENDING: "lab_operator",
    ExceptionReasonCode.QC_FAILED: "lab_operator",
    ExceptionReasonCode.VCF_MISSING: "lab_operator",
    ExceptionReasonCode.VCF_UNREADABLE: "lab_operator",
    ExceptionReasonCode.VCF_FORMAT_INVALID: "lab_operator",
    ExceptionReasonCode.VCF_INVALID: "lab_operator",
    ExceptionReasonCode.VCF_HEADER_MISSING: "lab_operator",
    ExceptionReasonCode.VCF_HEADER_MALFORMED: "lab_operator",
    ExceptionReasonCode.VCF_HEADER_INVALID: "lab_operator",
    ExceptionReasonCode.VCF_BUILD_NOT_DECLARED: "lab_operator",
    ExceptionReasonCode.VCF_BUILD_NOT_RECOGNISED: "lab_operator",
    ExceptionReasonCode.VCF_BUILD_MISMATCH: "lab_operator",
    ExceptionReasonCode.ASSEMBLY_MISMATCH: "lab_operator",
    ExceptionReasonCode.VCF_SAMPLE_COLUMN_MISSING: "lab_operator",
    ExceptionReasonCode.VCF_MULTI_SAMPLE: "lab_operator",
    ExceptionReasonCode.VCF_SAMPLE_MISMATCH: "lab_operator",
    ExceptionReasonCode.SAMPLE_COLUMN_MISSING: "lab_operator",
    ExceptionReasonCode.VCF_NO_VARIANTS: "lab_operator",
    ExceptionReasonCode.VARIANT_COUNT_ZERO: "lab_operator",
    # Submission failures (lab_operator)
    ExceptionReasonCode.BIJ_AI_TIMEOUT: "lab_operator",
    ExceptionReasonCode.BIJ_AI_ERROR_OTHER: "lab_operator",
    ExceptionReasonCode.CLINICAL_RECORD_WRITE_FAILED: "lab_operator",
    ExceptionReasonCode.VCF_CHANGED_DURING_RUN: "lab_operator",
    ExceptionReasonCode.MANUAL_REVIEW_REQUIRED: "lab_operator",
    ExceptionReasonCode.FASTQ_DUPLICATE_CONTENT_OTHER_SAMPLE: "lab_operator",
    ExceptionReasonCode.VCF_ROOT_NOT_CONFIGURED: "lab_operator",
    ExceptionReasonCode.VCF_PATH_INVALID: "lab_operator",
    ExceptionReasonCode.VCF_PATH_TRAVERSAL: "lab_operator",
    ExceptionReasonCode.VCF_PATH_OUTSIDE_ORGANISATION_DIRECTORY: "lab_operator",
    ExceptionReasonCode.VCF_PATH_NOT_A_VCF: "lab_operator",
    ExceptionReasonCode.VCF_PATH_NOT_A_FILE: "lab_operator",
    ExceptionReasonCode.PIPELINE_RUN_FAILED: "lab_operator",
    ExceptionReasonCode.PIPELINE_QC_FAILED: "lab_operator",
    ExceptionReasonCode.PIPELINE_NO_PROGRESS: "lab_operator",
}

# Reason code to category mapping (immutable after creation)
REASON_CODE_TO_CATEGORY = {
    # Precondition failures (consent-related)
    ExceptionReasonCode.CONSENT_MISSING: ExceptionCategory.PRECONDITION_FAILURE,
    ExceptionReasonCode.CONSENT_WITHDRAWN: ExceptionCategory.PRECONDITION_FAILURE,
    # Validation failures (data quality issues) — identity
    ExceptionReasonCode.PATIENT_UNRESOLVED: ExceptionCategory.VALIDATION_FAILURE,
    ExceptionReasonCode.SAMPLE_UNRESOLVED: ExceptionCategory.VALIDATION_FAILURE,
    ExceptionReasonCode.SAMPLE_NOT_FOUND: ExceptionCategory.VALIDATION_FAILURE,
    # Validation failures (data quality issues) — order
    ExceptionReasonCode.INDICATION_MISSING: ExceptionCategory.VALIDATION_FAILURE,
    ExceptionReasonCode.ORDER_CANCELLED: ExceptionCategory.VALIDATION_FAILURE,
    # Validation failures (data quality issues) — QC
    ExceptionReasonCode.QC_PENDING: ExceptionCategory.VALIDATION_FAILURE,
    ExceptionReasonCode.QC_FAILED: ExceptionCategory.VALIDATION_FAILURE,
    # Validation failures (data quality issues) — VCF file
    ExceptionReasonCode.VCF_MISSING: ExceptionCategory.VALIDATION_FAILURE,
    ExceptionReasonCode.VCF_UNREADABLE: ExceptionCategory.VALIDATION_FAILURE,
    ExceptionReasonCode.VCF_FORMAT_INVALID: ExceptionCategory.VALIDATION_FAILURE,
    ExceptionReasonCode.VCF_INVALID: ExceptionCategory.VALIDATION_FAILURE,
    # Validation failures (data quality issues) — VCF header
    ExceptionReasonCode.VCF_HEADER_MISSING: ExceptionCategory.VALIDATION_FAILURE,
    ExceptionReasonCode.VCF_HEADER_MALFORMED: ExceptionCategory.VALIDATION_FAILURE,
    ExceptionReasonCode.VCF_HEADER_INVALID: ExceptionCategory.VALIDATION_FAILURE,
    # Validation failures (data quality issues) — VCF assembly
    ExceptionReasonCode.VCF_BUILD_NOT_DECLARED: ExceptionCategory.VALIDATION_FAILURE,
    ExceptionReasonCode.VCF_BUILD_NOT_RECOGNISED: ExceptionCategory.VALIDATION_FAILURE,
    ExceptionReasonCode.VCF_BUILD_MISMATCH: ExceptionCategory.VALIDATION_FAILURE,
    ExceptionReasonCode.ASSEMBLY_MISMATCH: ExceptionCategory.VALIDATION_FAILURE,
    # Validation failures (data quality issues) — VCF sample column
    ExceptionReasonCode.VCF_SAMPLE_COLUMN_MISSING: ExceptionCategory.VALIDATION_FAILURE,
    ExceptionReasonCode.VCF_MULTI_SAMPLE: ExceptionCategory.VALIDATION_FAILURE,
    ExceptionReasonCode.VCF_SAMPLE_MISMATCH: ExceptionCategory.VALIDATION_FAILURE,
    ExceptionReasonCode.SAMPLE_COLUMN_MISSING: ExceptionCategory.VALIDATION_FAILURE,
    # Validation failures (data quality issues) — VCF variant count
    ExceptionReasonCode.VCF_NO_VARIANTS: ExceptionCategory.VALIDATION_FAILURE,
    ExceptionReasonCode.VARIANT_COUNT_ZERO: ExceptionCategory.VALIDATION_FAILURE,
    # Submission failures
    ExceptionReasonCode.BIJ_AI_TIMEOUT: ExceptionCategory.TRANSIENT_SUBMISSION_FAILURE,
    ExceptionReasonCode.BIJ_AI_ERROR_OTHER: ExceptionCategory.INTERPRETATION_FAILURE,
    # Transient: nothing was recorded, so a later attempt (a re-run and a
    # fresh record) is safe -- the worker's idempotency lookup makes a
    # retry that finds an earlier record adopt it instead of duplicating.
    ExceptionReasonCode.CLINICAL_RECORD_WRITE_FAILED: ExceptionCategory.TRANSIENT_SUBMISSION_FAILURE,
    # Not transient: re-running on a file someone is changing would not make the record trustworthy.
    ExceptionReasonCode.VCF_CHANGED_DURING_RUN: ExceptionCategory.INTERPRETATION_FAILURE,
    ExceptionReasonCode.MANUAL_REVIEW_REQUIRED: ExceptionCategory.PRECONDITION_FAILURE,
    ExceptionReasonCode.FASTQ_DUPLICATE_CONTENT_OTHER_SAMPLE: ExceptionCategory.VALIDATION_FAILURE,
    # Permanent until a person fixes the file's location or the deployment: never scheduled for automatic retry.
    ExceptionReasonCode.VCF_ROOT_NOT_CONFIGURED: ExceptionCategory.VALIDATION_FAILURE,
    ExceptionReasonCode.VCF_PATH_INVALID: ExceptionCategory.VALIDATION_FAILURE,
    ExceptionReasonCode.VCF_PATH_TRAVERSAL: ExceptionCategory.VALIDATION_FAILURE,
    ExceptionReasonCode.VCF_PATH_OUTSIDE_ORGANISATION_DIRECTORY: ExceptionCategory.VALIDATION_FAILURE,
    ExceptionReasonCode.VCF_PATH_NOT_A_VCF: ExceptionCategory.VALIDATION_FAILURE,
    ExceptionReasonCode.VCF_PATH_NOT_A_FILE: ExceptionCategory.VALIDATION_FAILURE,
    ExceptionReasonCode.PIPELINE_RUN_FAILED: ExceptionCategory.INTERPRETATION_FAILURE,
    ExceptionReasonCode.PIPELINE_QC_FAILED: ExceptionCategory.VALIDATION_FAILURE,
    ExceptionReasonCode.PIPELINE_NO_PROGRESS: ExceptionCategory.INTERPRETATION_FAILURE,
}


class ExceptionEventAction(str, enum.Enum):
    """
    What happened to the exception. THE MIRROR OF THE `action` COLUMN'S CHECK
    CONSTRAINT, and it has to stay one.

    WHY THIS MEMBER IS PART OF MIGRATION 0005's COMMIT AND NOT A LATER ONE.
    This enum is a DECLARATION OF THE COLUMN'S DOMAIN -- which strings
    `exception_events.action` admits -- and nothing else. It is not a
    dispatcher: no branch, no match, no loop over its members exists anywhere
    in the tree (measured, w161: three non-test references, all of the form
    `ExceptionEventAction.<MEMBER>.value` as a SQL parameter). Adding a member
    therefore adds no code path and no behaviour, and the amendment VERB is
    still absent: nothing in this repository writes `'amend_resolution'`.

    What splitting it across two commits WOULD add is a window in which the
    database admits four values and this module names three -- the drift the
    schema and the code are supposed to be immune to. `clinical/tests/
    test_w161_migration_0005_vocabulary.py` asserts the two agree by reading
    the CHECK's token set out of a real database and comparing it to this
    enum's values, so the pairing is enforced rather than remembered.

    THE TOKEN: from the held branch `w126-reresolve-amendment` (95a33be),
    whose own `ExceptionEventAction` writes exactly
    `AMEND_RESOLUTION = "amend_resolution"`. See
    `clinical/migrations/0005_exception_amendment_vocabulary.sql` for the full
    derivation and for the three other sources that were read.
    """

    OPEN = "open"
    RESOLVE = "resolve"
    REOPEN = "reopen"
    # w161 (migration 0005). WRITABLE, AND UNWRITTEN: the column accepts it,
    # and the verb that would produce it is the next authorisation's.
    AMEND_RESOLUTION = "amend_resolution"


class ExceptionStatus(str, enum.Enum):
    """Current state of the exception."""

    OPEN = "open"
    RESOLVED = "resolved"


class ResolutionAction(str, enum.Enum):
    """How the exception was resolved."""

    RETRY_CHECK = "retry_check"
    ACCEPT_FAILURE = "accept_failure"


@dataclass
class ExceptionDTO:
    """Data transfer object for exception responses."""

    id: str
    order_id: str
    category: str
    reason_code: str
    error_message: Optional[str]
    status: str
    owner: str
    created_at: str
    last_resolved_by: Optional[str]
    last_resolved_at: Optional[str]
    resolution_action: Optional[str]
    resolution_note: Optional[str]
    attempt_count: int = 0
    next_retry_at: Optional[str] = None
    events: list["ExceptionEventDTO"] = None

    def __post_init__(self):
        if self.events is None:
            self.events = []


@dataclass
class ExceptionEventDTO:
    """Data transfer object for exception events."""

    id: str
    action: str
    actor: str
    timestamp: str
    action_note: Optional[str]
