"""
geper/api/submission_store.py
────────────────────────────
SQLite-backed store for GEPER interpretation submissions.

Enforces idempotency via UNIQUE(org_id, submission_key) constraint.
Marks submissions interrupted at startup if worker crashed mid-execution.
Persists on all paths (queued, running, complete, failed).
No in-memory cache — load from store at startup or don't cache.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional, Tuple

logger = logging.getLogger("geper.api.submission_store")


class Submission:
    """Represents one interpretation submission."""

    def __init__(
        self,
        id: str,
        org_id: str,
        submission_key: str,
        vcf_path: str,
        assembly: str,
        sample_ref: str,
        consent_ref: str,
        status: str,
        order_id: Optional[str] = None,
        interpretation_id: Optional[str] = None,
        run_document_ref: Optional[str] = None,
        error_message: Optional[str] = None,
        hpo_terms: Optional[dict] = None,
        qc_metrics: Optional[dict] = None,
        created_at: Optional[str] = None,
        updated_at: Optional[str] = None,
        sample_id: Optional[str] = None,
        caller_manifest: Optional[dict] = None,
        analysis_inputs: Optional[dict] = None,
    ):
        self.id = id
        self.org_id = org_id
        self.submission_key = submission_key
        self.vcf_path = vcf_path
        self.assembly = assembly
        self.sample_ref = sample_ref
        self.consent_ref = consent_ref
        self.status = status
        self.order_id = order_id
        # The clinical samples.sample_id this submission interprets (a UUID
        # string). Distinct from sample_ref, the submitter's own free-text
        # reference, which is kept as before.
        self.sample_id = sample_id
        self.interpretation_id = interpretation_id
        self.run_document_ref = run_document_ref
        self.error_message = error_message
        self.hpo_terms = hpo_terms or {}
        self.qc_metrics = qc_metrics or {}
        # The variant caller's completion MANIFEST as submitted (shared/caller_manifest.py). It is evidence to be validated against
        # the VCF by the worker, never a verdict: None (absent, and every row written before the column existed) means no
        # attestation. A bare boolean is no longer accepted; the legacy `variant_caller_completed` column is ignored.
        self.caller_manifest = caller_manifest if isinstance(caller_manifest, dict) else None
        # Per-case inputs for the analysis workflow (geper/api/analysis_workflow_step.py), as submitted: which layers were ordered
        # for this sample, the sample's declared sex, and organisation-relative paths to idxstats / chrM pileup / PED / parental VCF
        # files. Evidence to be resolved and checked by the worker, never trusted. NULL = none supplied: only the small-variant
        # layer is ordered (what every submission did before this existed).
        self.analysis_inputs = analysis_inputs if isinstance(analysis_inputs, dict) else None
        self.created_at = created_at or datetime.utcnow().isoformat()
        self.updated_at = updated_at or datetime.utcnow().isoformat()


def _loads_or_none(raw):
    """The caller manifest stored as JSON text, or None when absent or not a JSON object (never raises)."""
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


class SubmissionKeyConflictError(Exception):
    """JOB-05: the `submission_key` is already on file for this organisation but the new request describes DIFFERENT work (another
    VCF, build, order, sample, consent, phenotype or QC). Replaying a key is only idempotent for the SAME request; answering a
    different one with the first submission's id would tell the caller its new work was accepted and attribute the result to
    the wrong sample."""


class InvalidStatusTransition(Exception):
    """JOB-13: a status change the store refuses (a `complete` submission is terminal; see `SubmissionStore.update_status`)."""


class SubmissionStore:
    """SQLite-backed store for GEPER interpretation submissions.

    Design properties:
    - Idempotency: UNIQUE(org_id, submission_key) enforced at database level
    - Persistence: All paths persist (queued, running, complete, failed)
    - Startup reconciliation: rows with status='running' marked 'interrupted'
      with reason; this is only safe at startup before workers can exist
    - No in-memory cache divergence: load from store at startup, don't cache
    """

    # JOB-10: ONE place that opens the store. Some call sites waited the default 5 s for a lock and some 30 s, so a writer that held
    # the file for more than 5 s (the API insert, a long claim) made the worker's FINISH write fail with "database is locked"
    # after the clinical record had already been written. Every connection now waits up to 30 s.
    SQLITE_BUSY_TIMEOUT_SECONDS = 30

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path, timeout=self.SQLITE_BUSY_TIMEOUT_SECONDS)

    def __init__(self, db_path: Path | str, *, reconcile_on_open: bool = True):
        """Initialize the submission store.

        Args:
            db_path: Path to SQLite database file (created if not exists)
            reconcile_on_open: mark rows left 'running' as 'interrupted' (see `_reconcile_interrupted`). True for the
                one process that OWNS execution (the worker). The HTTP API passes False: it never runs a job, and
                opening the store there must not reclassify a job a live worker is in the middle of.
        """
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        if reconcile_on_open:
            self._reconcile_interrupted()

    def _init_schema(self) -> None:
        """Create the submissions table if it doesn't exist."""
        with closing(self._connect()) as conn, conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS submissions (
                    id TEXT PRIMARY KEY,
                    org_id TEXT NOT NULL,
                    order_id TEXT,
                    submission_key TEXT NOT NULL,
                    vcf_path TEXT NOT NULL,
                    assembly TEXT NOT NULL,
                    sample_ref TEXT NOT NULL,
                    consent_ref TEXT NOT NULL,
                    status TEXT NOT NULL,
                    interpretation_id TEXT,
                    run_document_ref TEXT,
                    error_message TEXT,
                    hpo_terms TEXT,
                    qc_metrics TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(org_id, submission_key)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_org_submission ON submissions(org_id, submission_key)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_status ON submissions(status)")
            # 2026-09-12: sample_id (the clinical sample a submission
            # interprets). CREATE TABLE IF NOT EXISTS does not add a column
            # to a store file created before it existed, so add it in place;
            # rows written before then keep NULL and are refused by the
            # worker as not linked to a clinical record.
            columns = {row[1] for row in conn.execute("PRAGMA table_info(submissions)")}
            if "sample_id" not in columns:
                conn.execute("ALTER TABLE submissions ADD COLUMN sample_id TEXT")
            # caller_manifest: the submitted caller-completion manifest as JSON (NULL = none supplied = not attested). Added in
            # place. The earlier `variant_caller_completed` INTEGER column, if present in an existing file, is left untouched and
            # unused: a boolean never attests completion.
            if "caller_manifest" not in columns:
                conn.execute("ALTER TABLE submissions ADD COLUMN caller_manifest TEXT")
            # analysis_inputs: the per-case analysis-workflow inputs as JSON (NULL = none supplied). Added in place like the above.
            if "analysis_inputs" not in columns:
                conn.execute("ALTER TABLE submissions ADD COLUMN analysis_inputs TEXT")
            # Retry/claim bookkeeping (added in place, like sample_id; older rows read as NULL / 0):
            #   failure_code  the clinical exception reason code of the last failure (what makes a retry eligible)
            #   claimed_by    the worker that holds (or last held) the job
            #   attempts      how many times a worker has claimed it
            for name, ddl in (
                ("failure_code", "TEXT"),
                ("claimed_by", "TEXT"),
                ("attempts", "INTEGER NOT NULL DEFAULT 0"),
                # WRK-07: when the clinical exception for the submission's CURRENT failure was confirmed to exist (NULL
                # = not confirmed). Set by whoever creates the exception; reset to NULL by every status change, because
                # a new failure is a new event. Lets the retry worker give a failure its exception late, after a
                # clinical-database outage swallowed the first attempt.
                ("exception_recorded_at", "TEXT"),
            ):
                if name not in columns:
                    conn.execute(f"ALTER TABLE submissions ADD COLUMN {name} {ddl}")
                    if name == "exception_recorded_at":
                        # Rows that failed BEFORE this column existed are treated as already handled. Their exceptions
                        # were created (or not) by the old code and may since have been resolved by an operator;
                        # re-creating them now would open a fresh exception for a failure somebody already dealt with.
                        conn.execute(
                            "UPDATE submissions SET exception_recorded_at = updated_at "
                            "WHERE status = 'failed' AND exception_recorded_at IS NULL"
                        )
            conn.commit()

    def _reconcile_interrupted(self) -> None:
        """Mark any rows with status='running' as 'interrupted' at startup.

        This is only safe at startup before any worker processes can exist.
        A process that died underneath an interpretation didn't fail — nobody
        knows what it reached or whether output is valid. Mark as interrupted
        with reason naming the restart, not as failed.
        """
        with closing(self._connect()) as conn, conn:
            now = datetime.utcnow().isoformat()
            conn.execute(
                """
                UPDATE submissions
                SET status = 'interrupted',
                    error_message = 'Worker died mid-execution at startup reconciliation',
                    updated_at = ?
                WHERE status = 'running'
                """,
                (now,),
            )
            affected = conn.total_changes
            conn.commit()

        if affected > 0:
            logger.warning(f"Startup reconciliation: marked {affected} submission(s) as interrupted")

    def create_submission(
        self,
        org_id: str,
        submission_key: str,
        vcf_path: str,
        assembly: str,
        sample_ref: str,
        consent_ref: str,
        order_id: Optional[str] = None,
        hpo_terms: Optional[dict] = None,
        qc_metrics: Optional[dict] = None,
        sample_id: Optional[str] = None,
        caller_manifest: Optional[dict] = None,
        analysis_inputs: Optional[dict] = None,
    ) -> Submission:
        """Create a new submission or return existing if submission_key is known.

        Idempotency enforced by UNIQUE(org_id, submission_key) constraint.

        Returns:
            Submission object (new with status='queued' or existing)

        Raises:
            sqlite3.IntegrityError: Should not happen (caught by constraint)
        """
        submission, _replayed = self.create_or_replay_submission(
            org_id=org_id,
            submission_key=submission_key,
            vcf_path=vcf_path,
            assembly=assembly,
            sample_ref=sample_ref,
            consent_ref=consent_ref,
            order_id=order_id,
            hpo_terms=hpo_terms,
            qc_metrics=qc_metrics,
            sample_id=sample_id,
            caller_manifest=caller_manifest,
            analysis_inputs=analysis_inputs,
        )
        return submission

    def create_or_replay_submission(
        self,
        org_id: str,
        submission_key: str,
        vcf_path: str,
        assembly: str,
        sample_ref: str,
        consent_ref: str,
        order_id: Optional[str] = None,
        hpo_terms: Optional[dict] = None,
        qc_metrics: Optional[dict] = None,
        sample_id: Optional[str] = None,
        caller_manifest: Optional[dict] = None,
        analysis_inputs: Optional[dict] = None,
    ) -> Tuple[Submission, bool]:
        """Same as `create_submission`, but also says WHICH of the two things
        happened: `(submission, replayed)` where `replayed` is True when this
        org's `submission_key` was already on file and the returned Submission
        is the one that already existed.

        Why this exists (2026-09-13): `create_submission` returns the same
        object either way, so `POST /interpretations` could not tell a new
        submission from a replay and answered 202 to both -- including the
        branch whose own comment said "return 200". The distinction is decided
        HERE, inside the same connection and transaction as the existence
        check and the INSERT, so it cannot disagree with what was actually
        written; recomputing it in the caller with a second SELECT would race
        two identical POSTs against each other.

        The idempotency key is UNIQUE(org_id, submission_key): another
        organisation sending the same key is NOT a replay, gets its own row,
        and so comes back `replayed=False`.
        """
        submission_id = str(uuid.uuid4())
        now = datetime.utcnow().isoformat()

        # JOB-09: the check and the INSERT are ONE write transaction. Python's sqlite3 opens a transaction only at the INSERT,
        # so the SELECT ran outside it and two identical requests both saw "no such key" (measured: 55 IntegrityErrors and 7
        # "database is locked" in 320 simultaneous identical requests). BEGIN IMMEDIATE takes the write lock first; the 30 s
        # busy timeout matches `claim`.
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            # Check if submission_key already exists
            cursor = conn.execute(
                """
                SELECT id, order_id, status, interpretation_id, error_message, sample_id,
                       vcf_path, assembly, sample_ref, consent_ref, hpo_terms, qc_metrics,
                       caller_manifest, analysis_inputs
                FROM submissions
                WHERE org_id = ? AND submission_key = ?
                """,
                (org_id, submission_key),
            )
            existing = cursor.fetchone()
            if existing:
                (
                    existing_id,
                    existing_order_id,
                    status,
                    interp_id,
                    error_msg,
                    existing_sample_id,
                    stored_vcf,
                    stored_assembly,
                    stored_sample_ref,
                    stored_consent_ref,
                    stored_hpo,
                    stored_qc,
                    stored_manifest,
                    stored_analysis_inputs,
                ) = existing
                # JOB-05: a replay must be the SAME request. Compare what is stored with what was sent.
                differences = [
                    name
                    for name, stored, sent in (
                        ("vcf_path", stored_vcf, vcf_path),
                        ("assembly", stored_assembly, assembly),
                        ("sample_ref", stored_sample_ref, sample_ref),
                        ("consent_ref", stored_consent_ref, consent_ref),
                        ("order_id", existing_order_id, order_id),
                        ("sample_id", existing_sample_id, sample_id),
                        ("hpo_terms", json.loads(stored_hpo or "{}"), hpo_terms or {}),
                        ("qc_metrics", json.loads(stored_qc or "{}"), qc_metrics or {}),
                        ("caller_manifest", _loads_or_none(stored_manifest), caller_manifest),
                        ("analysis_inputs", _loads_or_none(stored_analysis_inputs), analysis_inputs),
                    )
                    if stored != sent
                ]
                if differences:
                    raise SubmissionKeyConflictError(
                        "submission_key is already used by this organisation for different work "
                        f"(differs in: {', '.join(differences)})."
                    )
                return (
                    Submission(
                        id=existing_id,
                        org_id=org_id,
                        submission_key=submission_key,
                        vcf_path=stored_vcf,
                        assembly=stored_assembly,
                        sample_ref=stored_sample_ref,
                        consent_ref=stored_consent_ref,
                        status=status,
                        order_id=existing_order_id,
                        sample_id=existing_sample_id,
                        interpretation_id=interp_id,
                        error_message=error_msg,
                        hpo_terms=hpo_terms,
                        qc_metrics=qc_metrics,
                        caller_manifest=_loads_or_none(stored_manifest),
                        analysis_inputs=_loads_or_none(stored_analysis_inputs),
                    ),
                    True,
                )

            # Insert new submission
            conn.execute(
                """
                INSERT INTO submissions (
                    id, org_id, order_id, submission_key, vcf_path, assembly, sample_ref,
                    consent_ref, status, hpo_terms, qc_metrics, created_at, updated_at,
                    sample_id, caller_manifest, analysis_inputs
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    submission_id,
                    org_id,
                    order_id,
                    submission_key,
                    vcf_path,
                    assembly,
                    sample_ref,
                    consent_ref,
                    "queued",
                    json.dumps(hpo_terms or {}),
                    json.dumps(qc_metrics or {}),
                    now,
                    now,
                    sample_id,
                    None if caller_manifest is None else json.dumps(caller_manifest, sort_keys=True),
                    None if analysis_inputs is None else json.dumps(analysis_inputs, sort_keys=True),
                ),
            )
            conn.commit()

        return (
            Submission(
                id=submission_id,
                org_id=org_id,
                submission_key=submission_key,
                vcf_path=vcf_path,
                assembly=assembly,
                sample_ref=sample_ref,
                consent_ref=consent_ref,
                status="queued",
                order_id=order_id,
                sample_id=sample_id,
                hpo_terms=hpo_terms,
                qc_metrics=qc_metrics,
                created_at=now,
                updated_at=now,
                caller_manifest=caller_manifest,
                analysis_inputs=analysis_inputs,
            ),
            False,
        )

    def get_submission(self, submission_id: str) -> Optional[Submission]:
        """Get a submission by ID."""
        with closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                """
                SELECT id, org_id, order_id, submission_key, vcf_path, assembly, sample_ref,
                       consent_ref, status, interpretation_id, run_document_ref,
                       error_message, hpo_terms, qc_metrics, created_at, updated_at,
                       sample_id, caller_manifest, analysis_inputs
                FROM submissions
                WHERE id = ?
                """,
                (submission_id,),
            )
            row = cursor.fetchone()

        if not row:
            return None

        return Submission(
            id=row[0],
            org_id=row[1],
            order_id=row[2],
            submission_key=row[3],
            vcf_path=row[4],
            assembly=row[5],
            sample_ref=row[6],
            consent_ref=row[7],
            status=row[8],
            interpretation_id=row[9],
            run_document_ref=row[10],
            error_message=row[11],
            hpo_terms=json.loads(row[12]) if row[12] else {},
            qc_metrics=json.loads(row[13]) if row[13] else {},
            created_at=row[14],
            updated_at=row[15],
            sample_id=row[16],
            caller_manifest=_loads_or_none(row[17]),
            analysis_inputs=_loads_or_none(row[18]),
        )

    def get_queued_submissions(self, limit: int = 10) -> list[Submission]:
        """
        Get submissions with status='queued' for the worker to process.

        JOB-02 (fairness): taken ROUND-ROBIN ACROSS ORGANISATIONS -- every organisation's oldest queued job first, then
        every organisation's second oldest, and so on -- instead of strictly oldest-first overall. With one
        single-threaded worker and a strict global ordering, one organisation's backlog (or one job that always times out
        and is re-queued) sat at the head of the line and every other organisation waited behind it. Within an
        organisation the order is still oldest first.
        """
        with closing(self._connect()) as conn, conn:
            rows = conn.execute(
                """
                SELECT id, org_id, order_id, submission_key, vcf_path, assembly, sample_ref,
                       consent_ref, status, interpretation_id, run_document_ref,
                       error_message, hpo_terms, qc_metrics, created_at, updated_at,
                       sample_id, caller_manifest, analysis_inputs
                FROM (
                    SELECT *, ROW_NUMBER() OVER (PARTITION BY org_id ORDER BY created_at ASC, id ASC) AS org_rank
                    FROM submissions
                    WHERE status = 'queued'
                )
                ORDER BY org_rank ASC, created_at ASC, id ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [self._row_to_submission(row) for row in rows]

    def failure_code_of(self, submission_id: str) -> Optional[str]:
        """The reason code of the submission's last failure or cancellation (None when it has none, or the id is unknown). The
        status route reports it so a caller can tell a failure the service may retry from one it never will."""
        with closing(self._connect()) as conn, conn:
            row = conn.execute("SELECT failure_code FROM submissions WHERE id = ?", (submission_id,)).fetchone()
        return row[0] if row else None

    def get_submissions_with_status(self, status: str, limit: int = 10) -> list[Submission]:
        """Oldest first. The worker also reads 'interrupted' rows at startup,
        to reconcile any whose clinical record was written before it died."""
        with closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                """
                SELECT id, org_id, order_id, submission_key, vcf_path, assembly, sample_ref,
                       consent_ref, status, interpretation_id, run_document_ref,
                       error_message, hpo_terms, qc_metrics, created_at, updated_at,
                       sample_id, caller_manifest, analysis_inputs
                FROM submissions
                WHERE status = ?
                ORDER BY created_at ASC
                LIMIT ?
                """,
                (status, limit),
            )
            rows = cursor.fetchall()

        return [self._row_to_submission(row) for row in rows]

    def get_submissions_for_sample(self, org_id: str, sample_id: str) -> list[Submission]:
        """QA-R3: every submission of this organisation for one clinical sample, oldest first, whatever its status. The worker
        reads it before adopting an existing clinical record, to find which submission produced that record and with which
        inputs."""
        with closing(self._connect()) as conn, conn:
            rows = conn.execute(
                """
                SELECT id, org_id, order_id, submission_key, vcf_path, assembly, sample_ref,
                       consent_ref, status, interpretation_id, run_document_ref,
                       error_message, hpo_terms, qc_metrics, created_at, updated_at,
                       sample_id, caller_manifest, analysis_inputs
                FROM submissions
                WHERE org_id = ? AND sample_id = ?
                ORDER BY created_at ASC, id ASC
                """,
                (org_id, sample_id),
            ).fetchall()
        return [self._row_to_submission(row) for row in rows]

    @staticmethod
    def _row_to_submission(row) -> Submission:
        return Submission(
            id=row[0],
            org_id=row[1],
            order_id=row[2],
            submission_key=row[3],
            vcf_path=row[4],
            assembly=row[5],
            sample_ref=row[6],
            consent_ref=row[7],
            status=row[8],
            interpretation_id=row[9],
            run_document_ref=row[10],
            error_message=row[11],
            hpo_terms=json.loads(row[12]) if row[12] else {},
            qc_metrics=json.loads(row[13]) if row[13] else {},
            created_at=row[14],
            updated_at=row[15],
            sample_id=row[16],
            caller_manifest=_loads_or_none(row[17]),
            analysis_inputs=_loads_or_none(row[18]),
        )

    def update_status(
        self,
        submission_id: str,
        status: str,
        interpretation_id: Optional[str] = None,
        run_document_ref: Optional[str] = None,
        error_message: Optional[str] = None,
        failure_code: Optional[str] = None,
        *,
        force: bool = False,
    ) -> None:
        """Update submission status and related fields. `failure_code` is the reason code of a failure (None for any
        other transition).

        JOB-13 (transition guard): `complete` is TERMINAL. A completed submission is bound to a recorded clinical interpretation,
        so it may be re-recorded as `complete` (idempotent) but is not moved back to queued / running / failed / interrupted:
        that raises `InvalidStatusTransition` and changes nothing. `cancelled` (founder decision: an order cancelled or a
        consent withdrawn stops the job) is TERMINAL in the same way: it may be re-recorded as `cancelled`, never moved to
        queued / running / failed / interrupted / complete. `force=True` is the explicit repair/test override (for
        example simulating a worker that died after the clinical record was committed). Other transitions are deliberately
        not restricted here: a full predecessor table was tried and 19 existing tests seed arbitrary statuses through this
        method, so it is recorded as a decision rather than imposed.

        JOB-13: the two REFERENCE columns (`interpretation_id`, `run_document_ref`) are only ever set here, never cleared: a
        call that does not repeat them (a later `queued`/`failed`/`interrupted`) used to wipe a completed submission's link to
        its clinical interpretation. `error_message`/`failure_code` still reset on every transition, as before."""
        now = datetime.utcnow().isoformat()
        with closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                """
                UPDATE submissions
                SET status = ?,
                    interpretation_id = COALESCE(?, interpretation_id),
                    run_document_ref = COALESCE(?, run_document_ref),
                    error_message = ?,
                    failure_code = ?,
                    exception_recorded_at = NULL,
                    updated_at = ?
                WHERE id = ? AND (? = 1 OR (status != 'complete' AND status != 'cancelled') OR ? = status)
                """,
                (
                    status,
                    interpretation_id,
                    run_document_ref,
                    error_message,
                    failure_code,
                    now,
                    submission_id,
                    1 if force else 0,
                    status,
                ),
            )
            if cursor.rowcount == 0:
                current = conn.execute("SELECT status FROM submissions WHERE id = ?", (submission_id,)).fetchone()
                if current is not None:  # a missing id keeps its old behaviour (a silent no-op)
                    raise InvalidStatusTransition(
                        f"submission {submission_id} is '{current[0]}' and cannot move to '{status}'."
                    )
            conn.commit()

    def claim(self, submission_id: str, worker_id: str) -> Optional[int]:
        """
        Atomically take a QUEUED submission for execution: one compare-and-set UPDATE (`status` queued -> running), so
        of any number of workers racing for the same row exactly one succeeds. Returns the new attempt number (1 for
        the first run) when this caller won, None when the row was not queued (already claimed, finished, or gone).
        The guarantee is the database's: it holds across threads and across processes sharing the store file.
        """
        now = datetime.utcnow().isoformat()
        with closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                """
                UPDATE submissions
                SET status = 'running', claimed_by = ?, attempts = attempts + 1, updated_at = ?
                WHERE id = ? AND status = 'queued'
                """,
                (worker_id, now, submission_id),
            )
            won = cursor.rowcount == 1
            attempts = None
            if won:
                attempts = conn.execute("SELECT attempts FROM submissions WHERE id = ?", (submission_id,)).fetchone()[0]
            conn.commit()
        return attempts

    # JOB-02: a hard bound on how many times ONE submission may be handed to the engine, independent of the exception
    # scheduler's own counter (which is reset whenever a new exception row is opened). 1 first run + 6 scheduled retries
    # = 7; the default leaves room for a few deliberate operator retries. `GEPER_MAX_ENGINE_ATTEMPTS`, a positive integer;
    # an invalid value refuses to start rather than silently running unbounded.
    DEFAULT_MAX_ENGINE_ATTEMPTS = 10

    @classmethod
    def max_engine_attempts(cls) -> int:
        raw = (os.environ.get("GEPER_MAX_ENGINE_ATTEMPTS") or "").strip()
        if not raw:
            return cls.DEFAULT_MAX_ENGINE_ATTEMPTS
        try:
            value = int(raw)
        except ValueError:
            raise ValueError(f"GEPER_MAX_ENGINE_ATTEMPTS={raw!r} is not a whole number.") from None
        if value < 1:
            raise ValueError("GEPER_MAX_ENGINE_ATTEMPTS must be at least 1.")
        return value

    def requeue(self, submission_id: str) -> bool:
        """
        Put a FAILED submission back in the queue for another attempt. Only a failed row moves, and nothing else about
        it changes: its error message and failure code stay, so the record of why it failed survives the retry (they
        are replaced when the next attempt succeeds or fails). Returns whether a row was re-queued.

        JOB-02: a row that has already been claimed `max_engine_attempts()` times is NOT re-queued (False). It stays
        `failed` with its reason, waiting for a person, instead of cycling through the engine for ever.
        """
        now = datetime.utcnow().isoformat()
        with closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "UPDATE submissions SET status = 'queued', updated_at = ? "
                "WHERE id = ? AND status = 'failed' AND attempts < ?",
                (now, submission_id, self.max_engine_attempts()),
            )
            conn.commit()
            return cursor.rowcount == 1

    # WRK-07: `exception_recorded_at` has three states. NULL = the exception for the CURRENT failure is not confirmed;
    # "claimed:<ISO time>" = somebody is creating it right now; an ISO time = confirmed. The claim exists because two
    # creators (the submission worker at failure time, the retry worker's recovery pass) can reach the same failure at the
    # same moment, and `create_or_reopen_exception` is check-then-insert (nothing in the clinical schema makes a second
    # open exception for the same order and reason impossible), so two concurrent calls CAN create two. One atomic UPDATE
    # here decides who creates.
    _CLAIM_PREFIX = "claimed:"
    CLAIM_STALE_SECONDS = 600  # a claim older than this is presumed abandoned (the claimer died) and may be taken over

    def claim_exception_creation(self, submission_id: str) -> bool:
        """
        Atomically take the right to create the clinical exception for this FAILED submission's current failure. True for
        exactly one caller; False when the row is not failed, is already confirmed, or is claimed by someone whose claim is
        not stale.
        """
        now = datetime.utcnow()
        stale_before = (now - timedelta(seconds=self.CLAIM_STALE_SECONDS)).isoformat()
        with closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "UPDATE submissions SET exception_recorded_at = ? WHERE id = ? AND status = 'failed' AND ("
                "exception_recorded_at IS NULL OR (exception_recorded_at LIKE 'claimed:%' AND substr(exception_recorded_at, 9) < ?))",
                (self._CLAIM_PREFIX + now.isoformat(), submission_id, stale_before),
            )
            return cursor.rowcount == 1

    def release_exception_claim(self, submission_id: str) -> None:
        """Give the claim back after a failed attempt, so the recovery pass can try again."""
        with closing(self._connect()) as conn, conn:
            conn.execute(
                "UPDATE submissions SET exception_recorded_at = NULL WHERE id = ? AND exception_recorded_at LIKE 'claimed:%'",
                (submission_id,),
            )

    def mark_exception_recorded(self, submission_id: str) -> bool:
        """
        Record that the clinical exception for this FAILED submission's current failure exists (from unconfirmed or from
        a claim). Only a row that is still `failed` is marked (a row that moved on since is a different event).
        Idempotent; returns whether a row changed.
        """
        with closing(self._connect()) as conn, conn:
            cursor = conn.execute(
                "UPDATE submissions SET exception_recorded_at = ? WHERE id = ? AND status = 'failed' "
                "AND (exception_recorded_at IS NULL OR exception_recorded_at LIKE 'claimed:%')",
                (datetime.utcnow().isoformat(), submission_id),
            )
            return cursor.rowcount == 1

    def failed_without_exception(self, org_id: str, since: str, codes, limit: int = 20) -> list:
        """
        This organisation's FAILED submissions that carry an order and one of `codes` as their failure code, whose
        exception is neither confirmed nor under a live claim, and that failed at or after `since` (a naive-UTC ISO
        timestamp, the form `updated_at` is stored in). Oldest first, at most `limit`. Rows are
        `(id, order_id, failure_code, error_message)`.
        """
        codes = list(codes)
        if not codes or limit <= 0:
            return []
        marks = ", ".join("?" for _ in codes)
        stale_before = (datetime.utcnow() - timedelta(seconds=self.CLAIM_STALE_SECONDS)).isoformat()
        with closing(self._connect()) as conn, conn:
            return conn.execute(
                "SELECT id, order_id, failure_code, error_message FROM submissions "
                "WHERE org_id = ? AND status = 'failed' AND order_id IS NOT NULL AND ("
                "exception_recorded_at IS NULL OR (exception_recorded_at LIKE 'claimed:%' AND substr(exception_recorded_at, 9) < ?)) "
                f"AND failure_code IN ({marks}) AND updated_at >= ? ORDER BY updated_at ASC LIMIT ?",
                [org_id, stale_before, *codes, since, limit],
            ).fetchall()

    def has_in_flight_submission(self, org_id: str, order_id: str) -> bool:
        """
        True when this organisation has a submission for this order that is queued or running, i.e. one a retry has
        already put back (or that is still working), so a further retry pass has nothing to do and must not be counted as
        an attempt (WRK-08).
        """
        with closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT 1 FROM submissions WHERE org_id = ? AND order_id = ? AND status IN ('queued', 'running') LIMIT 1",
                (org_id, order_id),
            ).fetchone()
        return row is not None

    def failed_submission_ids(
        self, org_id: str, order_id: str, failure_code: str, failed_before: Optional[str] = None
    ) -> list[str]:
        """
        Ids of this organisation's FAILED submissions of one order that failed for exactly `failure_code`. With
        `failed_before` (a naive-UTC ISO timestamp, the form `updated_at` is stored in) only rows whose failure was
        recorded earlier than that: the way a resolution is matched to the failures it came after, and not to a later
        failure of the same kind that nobody has looked at.
        """
        sql = "SELECT id FROM submissions WHERE org_id = ? AND order_id = ? AND status = 'failed' AND failure_code = ?"
        params: list = [org_id, order_id, failure_code]
        if failed_before is not None:
            sql += " AND updated_at < ?"
            params.append(failed_before)
        with closing(self._connect()) as conn, conn:
            rows = conn.execute(sql + " ORDER BY created_at ASC", params).fetchall()
        return [row[0] for row in rows]
