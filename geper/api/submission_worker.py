"""
geper/api/submission_worker.py
──────────────────────────────
Background worker for GEPER interpretation submissions.

Polls submissions with status='queued', invokes geper/main.py via spawn_tracked
(so interpretations are killable), handles timeouts, and updates submission status.
On failure, creates exceptions in the clinical database to notify lab operators.

2026-09-08: this file used to shell out to a binary named "bij-interpret"
that has never existed anywhere in this repo (hive finding
meredith-establish-what-bij-interpret-is-the-last-missing-link). The
human ruled: geper/main.py is proven (ran end to end on 2026-09-05) and
this worker has never executed against anything real, so THE WORKER
ADAPTS TO geper/main.py'S CONTRACT, not the other way around. This
revision makes three changes, all traceable to that ruling: (1) invokes
geper/main.py directly via the running interpreter instead of a
nonexistent named binary -- geper/ has no [project.scripts] entry
anywhere (confirmed in the same finding), so there is no real console
script to point at without inventing packaging; (2) drops --sample-ref/
--consent-ref from the command line (geper/main.py's build_arg_parser(),
geper/main.py:43-203, has never accepted either) while leaving them on the
Submission object, the DB schema, and the API model untouched -- the
platform already knows which submission it started and does not need
the CLI to correlate it; (3) reads success/failure from the exit code
and the run document from disk instead of parsing a stdout JSON envelope
geper/main.py has never produced (geper/main.py:206-281 never prints to
stdout; its output is files under --output-dir plus an exit code).

2026-09-12 (D0, "build the link"): a completed run is now RECORDED as
clinical records -- sequencing run, VCF, interpretation, draft report, in
one transaction (clinical/data_access.py::record_pipeline_result) -- as the
organisation's system principal, after the Phase 5 preconditions pass, and
the submission's interpretation_id is that clinical interpretation (it was
a uuid4 naming nothing). A retry, a re-queue or a restart adopts an
existing record for the same VCF bytes and sample instead of running the
engine twice. Scope (ruling D1): runs whose patient/order/sample records
already exist. (DBP-33: "nothing in production creates those yet" described the state on 2026-09-12; the clinic
routes in `clinical/clinic_endpoints.py` now create patients, orders and place them. Re-check before relying on it.)
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import socket
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from component_identity import SHORT_NAME
from pipeline.hpo.utils import is_well_formed_hpo_id
from report import negative_result as _negative_result
from report import findings_classification as _findings
from report.clinical_report_builder import _QC_METRIC_ORDER
from shared import caller_manifest as _caller_manifest
from shared.process_control import spawn_tracked, kill_process_tree_now, request_termination_async

from .bounded_capture import open_capture
from .failure_exceptions import record_failure_exception
from .submission_store import SubmissionStore
from .vcf_paths import VcfPathError, resolve_vcf_path

logger = logging.getLogger("geper.api.submission_worker")

# Consecutive polls with the clinical database unreachable before the loop gives up (and the process exits 1).
_DB_LOSS_LIMIT = 3

# Timeout for a single interpretation run (30 minutes)
INTERPRETATION_TIMEOUT_SECONDS = 1800

# FOUNDER DECISION (cancellation, DATA-03/DATA-04/TST-N01): while the engine runs, the order and its consent are re-read
# (read-only) every this many seconds, and the run is stopped safely if the order was cancelled or the consent withdrawn.
CANCEL_POLL_SECONDS = float(os.getenv("GEPER_CANCEL_POLL_SECONDS", "10"))
# The two reasons that mean "stop, do not interpret". They are existing clinical-exception reason codes.
_CANCELLATION_REASONS = ("order_cancelled", "consent_withdrawn")

# geper/main.py itself -- the proven CLI. No console-script entry exists
# for it anywhere in the repo (geper/ has no pyproject.toml/setup.py of
# its own; only shared/ is packaged at the repo root), so this points at
# the file directly rather than a name on PATH. BIJ_AI_CLI_PATH is kept
# as an override (now a path to main.py, not a bare command name) in
# case a future packaged install wants to point elsewhere.
_DEFAULT_GEPER_MAIN_PATH = str((Path(__file__).resolve().parent.parent / "main.py"))

# Root directory under which each submission gets its own --output-dir
# (submission.id-scoped). geper/main.py's own default (./geper_output,
# geper/config.py:2706) is a single shared relative path -- concurrent
# submissions would silently overwrite each other's geper_results.json.
# Same env-var-with-file-relative-default pattern main() below already
# uses for GEPER_SUBMISSION_STORE_PATH.
_DEFAULT_OUTPUT_ROOT = str(Path(__file__).parent / ".submission_outputs")

# Written into each submission's output directory once its run is recorded:
# which clinical organisation, order, sample, interpretation, report and VCF
# the directory's files became. Anything that later acts on the directory
# can tell a run governed by the clinical record from a standalone one by
# this file alone. (Nothing reads it yet: how review/signoff.py should treat
# a linked run is a separate, pending design.)
CLINICAL_LINK_FILENAME = "clinical_link.json"

# RPT-14: a SECOND, independent record that this directory was linked, written beside the link. `review/signoff.py` treats a run
# whose link file is absent but whose marker (or manifest, or audit log) says it was linked as linked-and-damaged, never as
# unlinked. Same name as `review.signoff.CLINICAL_LINK_MARKER_FILENAME` (a test pins them equal).
CLINICAL_LINK_MARKER_FILENAME = "clinical_link_marker.json"

# Provenance of the attempt that owns the files in an output directory.
ATTEMPT_FILENAME = "attempt.json"

# WRK-07: written by the worker AFTER an engine run exited 0, passed output validation and the VCF was confirmed unchanged,
# and BEFORE the clinical write is attempted. If the write then fails (the clinical database is down), the validated output
# is kept and this file says exactly which output and which VCF bytes it is, so a retry can record it instead of running a
# 30-minute engine again. It is removed (renamed aside) once the record exists.
RECORD_PENDING_FILENAME = "record_pending.json"

# Migration 0026: OPTIONAL analysis-layer result documents (`geper-genomic-result/1`) a workflow runner may leave in the output
# directory, one file per layer: `<output>/genomic_results/<analysis_type>.json`. When the directory exists, its documents are
# stored with clinical.data_access.DataAccess.record_genomic_result_documents right after the run is recorded; when it does not,
# nothing happens (every run before the runner existed). See _store_genomic_results.
GENOMIC_RESULTS_DIRNAME = "genomic_results"
# Files the analysis workflow (geper/engines/workflow.py write_bundle) writes next to the layer documents. They are not layer
# documents (the unified report, the checksummed bundle manifest and the sample-QC gate have no storage table yet) and are
# skipped by name; any OTHER file that is not named after a layer still refuses the whole batch.
_GENOMIC_BUNDLE_FILES = frozenset({"unified_report.json", "bundle_manifest.json", "sample_qc.json"})
# The largest layer document read from disk (migration 0026's CHECK on the stored document is the same 32 MiB).
_GENOMIC_RESULT_MAX_FILE_BYTES = 32 * 1024 * 1024

# Files an earlier attempt may have left in a submission's output directory that a later attempt must NOT be able to
# mistake for its own. Before an engine run they are renamed aside (never deleted: they are the record of what the
# earlier attempt produced); the renamed names are not `geper_results.json`, so `review list-pending` cannot find them.
_STALE_OUTPUT_NAMES = (
    "geper_results.json",
    "geper_report.md",
    "geper_report_full.pdf",
    "geper_report_short.pdf",
    "qc_metrics.json",
    RECORD_PENDING_FILENAME,
    CLINICAL_LINK_FILENAME,
    CLINICAL_LINK_MARKER_FILENAME,
    GENOMIC_RESULTS_DIRNAME,  # a directory; renamed aside whole, like the files
)


def _contains_non_finite_number(node) -> bool:
    """True when a NaN or an Infinity appears anywhere in a parsed JSON document (Python's json accepts both literals)."""
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, float):
            if item != item or item in (float("inf"), float("-inf")):
                return True
        elif isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return False


def validate_engine_output(document, vcf_path: str) -> list:
    """
    The problems with an engine's `geper_results.json`, as stable codes; an empty list means the document satisfies the
    contract `geper/main.py` produces (report/json_builder.py::JSONResultBuilder.build). The existence of the file is not
    evidence of a finished run: the engine writes the same file as a periodic CHECKPOINT while it works, and an empty
    or partial document must never become an accepted interpretation and a draft report.

      output_not_an_object          the JSON is not an object
      run_incomplete                `run_complete` is not exactly true (a mid-run checkpoint, or a file from before the key)
      run_degraded                  `run_status.status` is "degraded" (PIPE-13): never accepted, whatever the exit code was
      variants_not_a_list           `variants` missing or not a list
      variant_entry_malformed       an entry that is not an object carrying a `variant` object
      variant_count_inconsistent    `variant_count` missing, not an integer, or not the number of variants listed
      engine_output_claims_review   the document says it was reviewed: an engine run is always a draft
      input_vcf_missing             no `input_vcf_absolute_path`
      output_is_for_a_different_vcf `input_vcf_absolute_path` is not the VCF this submission named
      non_finite_number             a NaN or Infinity anywhere in the document (WRK-13): not storable as JSON, so the
                                    clinical write would fail on every retry
      negative_result_not_established  a `negative_result` block whose outcome is not an established negative
                                    (qc_failed / analysis_incomplete / unknown): an audit document, never recorded
      negative_result_inconsistent  a clean `no_variants_in_validated_scope` that lists variants or whose completion
                                    attestation is not true
      negative_result_contradicts_findings  an established negative whose own variants (re-classified here, not read from the
                                    document's claim) include a pathogenic, likely pathogenic, uncertain-significance or
                                    unclassified variant (D3: a VUS is never a negative)
    """
    if not isinstance(document, dict):
        return ["output_not_an_object"]
    problems = []
    if _contains_non_finite_number(document):
        problems.append("non_finite_number")
    if document.get("run_complete") is not True:
        problems.append("run_incomplete")
    run_status = document.get("run_status")
    if isinstance(run_status, dict) and run_status.get("status") == "degraded":
        problems.append("run_degraded")  # PIPE-13: exit 0 with a document that says degraded is a contradiction, never accepted
    variants = document.get("variants")
    if not isinstance(variants, list):
        problems.append("variants_not_a_list")
    else:
        if any(not (isinstance(v, dict) and isinstance(v.get("variant"), dict)) for v in variants):
            problems.append("variant_entry_malformed")
        count = document.get("variant_count")
        if isinstance(count, bool) or not isinstance(count, int) or count != len(variants):
            problems.append("variant_count_inconsistent")
    if (
        document.get("review_status") != "draft"
        or document.get("reviewed_by") is not None
        or document.get("reviewed_at") is not None
    ):
        problems.append("engine_output_claims_review")
    neg = document.get("negative_result")
    if neg is not None:
        # A negative-result block is accepted only when it establishes a negative: an outcome of qc_failed/analysis_incomplete
        # (or anything unknown) is an audit document, never a recordable interpretation. Fail closed.
        if not isinstance(neg, dict) or neg.get("outcome") not in (
            _negative_result.NO_VARIANTS_IN_VALIDATED_SCOPE,
            _negative_result.NO_REPORTABLE_VARIANTS,
        ):
            problems.append("negative_result_not_established")
        elif neg.get("outcome") == _negative_result.NO_VARIANTS_IN_VALIDATED_SCOPE and (
            isinstance(variants, list) and variants or not (isinstance(neg.get("analysis"), dict) and neg["analysis"].get("variant_caller_completion_attested") is True)
        ):
            problems.append("negative_result_inconsistent")
        elif isinstance(variants, list) and not _findings.classify_findings(variants)["negative_eligible"]:
            problems.append("negative_result_contradicts_findings")
    named = document.get("input_vcf_absolute_path")
    if not isinstance(named, str) or not named:
        problems.append("input_vcf_missing")
    elif os.path.normcase(os.path.abspath(named)) != os.path.normcase(os.path.abspath(vcf_path)):
        problems.append("output_is_for_a_different_vcf")
    return problems


@dataclass(frozen=True)
class _ClinicalLink:
    """One submission resolved to its clinical identity (see
    InterpretationWorker._clinical_preflight)."""

    session: Any
    org_id: uuid.UUID
    order_id: uuid.UUID
    sample_id: uuid.UUID
    vcf_hash: str
    submission_key: str
    # True ONLY when the preflight proved a well-formed zero-record VCF AND resolved QC AND an attested caller completion: the
    # engine is then run with the negative-result pathway. False for every other submission (the default pathway).
    negative_pathway: bool = False
    # The validated caller manifest (a plain dict) the negative pathway was permitted on, and the verdict of validating it. None
    # on every other submission. The engine is handed the manifest file and re-validates it itself.
    caller_manifest: Optional[dict] = None
    caller_attestation: Optional[dict] = None


def _sha256_file(path: str) -> str:
    """Streamed: a VCF can be large. Same digest create_vcf records."""
    hasher = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _write_clinical_link(output_dir: str, link: dict) -> None:
    """Atomic: written to a temporary name and renamed, so a reader never
    sees half a file."""
    os.makedirs(output_dir, exist_ok=True)
    final = os.path.join(output_dir, CLINICAL_LINK_FILENAME)
    tmp = final + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(link, fh, indent=2)
    os.replace(tmp, final)
    # RPT-14: the marker is written AFTER the link, so a marker never exists without the link having been written. Its content
    # is informational; its existence is the evidence.
    marker = os.path.join(output_dir, CLINICAL_LINK_MARKER_FILENAME)
    marker_tmp = marker + ".tmp"
    with open(marker_tmp, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "kind": "geper_clinical_link_marker",
                "report_id": link.get("report_id"),
                "interpretation_id": link.get("interpretation_id"),
                "org_id": link.get("org_id"),
                "written_at": datetime.now(timezone.utc).isoformat(),
                "notice": "This run directory was recorded in the clinical platform. If clinical_link.json is missing, "
                "restore it; do not sign off or export this run as an unlinked one.",
            },
            fh,
            indent=2,
        )
    os.replace(marker_tmp, marker)


def _hpo_terms_to_cli_arg(hpo_terms) -> str:
    """
    Converts the platform's `hpo_terms` JSON into the comma-separated
    "HP:#######" string geper/main.py's --hpo-terms wants
    (geper/main.py:175-189's own help text). The platform spec declares
    hpo_terms as an OBJECT -- `"hpo_terms": { ... }`
    (GEPER_CLINICAL_PLATFORM_SPEC.md:526, in the POST /interpretations
    contract block) -- and the implemented request model
    (geper/api/main.py:358) agrees: Optional[Dict[str, Any]]. The one
    concrete shape attested anywhere in this repo
    (geper/api/tests/test_interpretations_api.py:197,
    geper/api/tests/test_submission_worker.py) is {"terms": [...]}.
    A bare list is also accepted, defensively; it is not a declared
    shape and nothing on the wire produces one.

    CORRECTED 2026-09-13 (wave 117): this docstring used to say the spec
    "declares hpo_terms as a plain list -- ["HP:0000001", ...]" and cited
    GEPER_CLINICAL_PLATFORM_SPEC.md:457 for it. That was true when
    written and stopped being true when the POST /interpretations
    contract block was reconciled against geper/api/main.py on
    2026-09-13 and the field became an object; :457 is now section 10.2's
    build-mismatch paragraph and says nothing about hpo_terms at all.
    Ruled: the object shipping today is correct, so the false CLAIM is
    what gets fixed, not the API -- "the fix is to correct the comment,
    not to change the API to match a document that already changed."
    Nothing about the shapes this function accepts changed here.
    TestHpoTermsDocstringCitations
    (geper/api/tests/test_submission_worker.py) now re-checks the
    citations above, so the next time the spec moves, a test says so.

    Raises ValueError, naming exactly what's wrong, on anything that
    isn't a non-empty list of well-formed HPO IDs -- ruled 2026-09-08:
    "the silent degradation is the real defect... convert, and IF
    CONVERSION FAILS, RAISE RATHER THAN PROCEED. A submission that can't
    pass its phenotype data is a precondition failure, not a degraded
    run." Deliberately does NOT reuse geper/main.py's own malformed-ID
    handling (geper/pipeline/hpo/utils.py::parse_hpo_terms_arg, which
    logs a warning and silently drops bad IDs, geper/main.py:183-187) --
    that silent-drop behavior is exactly what this conversion exists to
    keep this caller from ever triggering. Reuses is_well_formed_hpo_id
    (geper/pipeline/hpo/utils.py:84-87) for the same "HP:" + 7 digits
    check geper/main.py's own parsing uses, rather than a second regex.
    """
    if isinstance(hpo_terms, dict):
        terms = hpo_terms.get("terms")
    else:
        terms = hpo_terms

    if not isinstance(terms, list) or not terms:
        raise ValueError(
            f"hpo_terms did not contain a non-empty list of HPO IDs (got {hpo_terms!r}); "
            "expected {'terms': ['HP:#######', ...]} or ['HP:#######', ...]."
        )

    malformed = [t for t in terms if not (isinstance(t, str) and is_well_formed_hpo_id(t))]
    if malformed:
        raise ValueError(f"hpo_terms contained malformed HPO ID(s): {malformed!r} (expected 'HP:#######').")

    return ",".join(terms)


def _qc_metrics_validated(qc_metrics) -> dict:
    """
    Validate and normalize clinical submission QC into the report's
    three-state {status, value, reason} contract.

    Accepts the bridge's canonical rich entries (found/not_run/error)
    and the legacy platform {metric_name: number} shape. Legacy numbers
    are treated as found measurements for backwards compatibility.
    Non-found states never retain a numeric value, so they cannot pass a
    threshold comparison. Unknown metric names and malformed entries
    fail closed; metric names are never guessed or aliased.
    """
    if not isinstance(qc_metrics, dict):
        raise ValueError(f"qc_metrics must be a JSON object keyed by metric name, got {qc_metrics!r}.")

    unrecognized = [k for k in qc_metrics if k not in _QC_METRIC_ORDER]
    if unrecognized:
        raise ValueError(
            f"qc_metrics contained unrecognized key(s) {unrecognized!r}; "
            f"recognized metric names are {list(_QC_METRIC_ORDER)!r}."
        )

    valid_statuses = {"found", "not_run", "error"}
    converted = {}
    for key, entry in qc_metrics.items():
        # Backwards-compatible flat numeric submission.
        if isinstance(entry, (int, float)) and not isinstance(entry, bool) and math.isfinite(entry):
            converted[key] = {"status": "found", "value": float(entry), "reason": None}
            continue

        if not isinstance(entry, dict):
            raise ValueError(
                f"qc_metrics[{key!r}] must be a finite real number or a status/value/reason object, got {entry!r}."
            )
        if isinstance(entry, (int, float)) and not isinstance(entry, bool):
            raise ValueError(f"qc_metrics[{key!r}] must be finite.")
        extra = set(entry) - {"status", "value", "reason"}
        if extra:
            raise ValueError(f"qc_metrics[{key!r}] contains unsupported field(s): {sorted(extra)!r}.")
        status = entry.get("status")
        if status not in valid_statuses:
            raise ValueError(
                f"qc_metrics[{key!r}].status must be one of {sorted(valid_statuses)!r}, got {status!r}."
            )
        reason = entry.get("reason")
        if reason is not None and not isinstance(reason, str):
            raise ValueError(f"qc_metrics[{key!r}].reason must be a string or null.")
        if status == "found":
            value = entry.get("value")
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                raise ValueError(f"qc_metrics[{key!r}].value must be a real number when status is 'found'.")
            if not math.isfinite(value):
                raise ValueError(f"qc_metrics[{key!r}].value must be finite when status is 'found'.")
            converted[key] = {"status": "found", "value": float(value), "reason": reason}
        else:
            # Only FOUND measurements may reach QC threshold comparisons.
            if entry.get("value") is not None:
                raise ValueError(f"qc_metrics[{key!r}].value must be null when status is {status!r}.")
            converted[key] = {"status": status, "value": None, "reason": reason}
    return converted


# PIPE-13: the engine's "finished, but degraded" exit code (pipeline/run_status.py::EXIT_DEGRADED); kept as a literal here
# because the worker and the engine are separate processes that share a contract, not a module.
ENGINE_EXIT_DEGRADED = 3


def _degraded_reasons_of(results_path: str) -> list:
    """The reason codes the engine recorded in `run_status` of its results file; [] when it cannot be read (the exit code
    alone already decided the outcome)."""
    try:
        with open(results_path, "r", encoding="utf-8") as fh:
            document = json.load(fh)
        reasons = document["run_status"]["reasons"]
        return [str(r) for r in reasons][:20] if isinstance(reasons, list) else []
    except (OSError, ValueError, KeyError, TypeError):
        return []


ENGINE_STDERR_FILENAME = "engine_stderr.log"
# JOB-08: how much of the engine's stderr is kept on disk (the head); the end of the stream is always kept as well. An
# operational value, overridable per deployment.
try:
    ENGINE_STDERR_MAX_BYTES = max(0, int(os.environ.get("GEPER_ENGINE_STDERR_MAX_BYTES", str(4 * 1024 * 1024))))
except ValueError:
    ENGINE_STDERR_MAX_BYTES = 4 * 1024 * 1024
_STDERR_TAIL_BYTES = 500

# OPS-N01: the environment the ENGINE child gets. The engine loads third-party model code at run time and has no use for any
# clinical-database or platform credential, so those never reach it. This is a DENY list, not an allow list, on purpose: the
# engine reads several hundred GEPER_* tunables plus the libraries' own (HF_*, TORCH_*, proxy and certificate settings), and an
# allow list that silently dropped one would change a clinical threshold. Everything the engine could be given on purpose is
# therefore passed unchanged; only the credentials below are removed.
_ENGINE_ENV_DENY_PREFIXES = ("CLINICAL_", "GEPER_CLINICAL_", "PG")  # libpq settings (PGPASSWORD, PGSERVICE, ...) and every clinical DSN / password / *_FILE / TOTP key / tenant switch
_ENGINE_ENV_DENY_NAMES = frozenset({"GEPER_API_KEYS", "DATABASE_URL"})
_ENGINE_ENV_DENY_MARKERS = ("DSN", "PASSWORD", "PASSWD", "PGPASS", "SECRET")  # any variable whose name says it holds one
# Credentials the engine DOES use for its own network calls: named, so the markers above cannot remove them.
_ENGINE_ENV_KEEP_NAMES = frozenset({"GEPER_NCBI_API_KEY", "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN"})


def engine_environment(environ: Optional[dict] = None) -> dict:
    """A copy of `environ` (default: this process's) without any database or platform credential (OPS-N01)."""
    source = os.environ if environ is None else environ
    kept = {}
    for name, value in source.items():
        upper = name.upper()
        if upper in _ENGINE_ENV_KEEP_NAMES:
            kept[name] = value
        elif (
            upper.startswith(_ENGINE_ENV_DENY_PREFIXES)
            or upper in _ENGINE_ENV_DENY_NAMES
            or any(marker in upper for marker in _ENGINE_ENV_DENY_MARKERS)
        ):
            continue
        else:
            kept[name] = value
    return kept


def _tail_of_file(path: str, size: int = _STDERR_TAIL_BYTES) -> str:
    """The last `size` bytes of a file as text (JOB-08), '' when it cannot be read. The END of an engine's stderr is where
    its traceback is, and reading only the tail keeps the worker's memory flat however much the engine wrote."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - size))
            return fh.read().decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


def _is_infrastructure_fault(exc: BaseException) -> bool:
    """
    JOB-06: True for a fault of the SURROUNDINGS rather than of the engine: the clinical database connection (psycopg
    OperationalError / InterfaceError) or a full or failing disk (ENOSPC, EDQUOT, EIO). Anything else stays an unexpected
    error under the engine code, so a real defect is still seen by a person.
    """
    import errno

    try:
        import psycopg

        if isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError)):
            return True
    except ImportError:  # pragma: no cover - the worker needs psycopg for the clinical link anyway
        pass
    return isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT, errno.EIO)


class InterpretationWorker:
    """Poll and process GEPER interpretation submissions."""

    def __init__(self, store: SubmissionStore, data_access=None):
        self.store = store
        self.data_access = data_access
        self.geper_main_path = os.getenv("BIJ_AI_CLI_PATH", _DEFAULT_GEPER_MAIN_PATH)
        self.output_root = os.getenv("GEPER_SUBMISSION_OUTPUT_ROOT", _DEFAULT_OUTPUT_ROOT)
        # Names this worker on the jobs it claims (a record of who held a job; the claim itself is the store's).
        self.worker_id = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        # Set by a stop signal: the loop finishes the job it is on and takes no more. `heartbeat` (set by main) is
        # called on every pass of the loop so a supervisor can tell a live loop from a stuck process.
        self._stop = threading.Event()
        self.heartbeat = None
        # Set to 1 when the loop ends because the clinical database was lost (see run_loop); main() exits with it so the
        # supervisor starts a fresh process, which reconnects.
        self.exit_code = 0

    def _create_submission_failure_exception(self, submission, reason_code: str, error_message: str) -> None:
        """
        Create an exception for a submission failure.

        Only called if data_access is available and submission has order_id.
        If either is missing, logs a warning but continues (doesn't block).

        WRK-07: when the exception (or, for a failure with no usable order, the audit record) was actually written, the
        submission row is marked (`exception_recorded_at`). When it could not be written (the clinical database is
        unreachable) the row is left unmarked, and the retry worker's recovery pass creates the exception later.
        """
        if not self.data_access:
            logger.warning(f"[{submission.id}] Cannot create exception: data_access unavailable")
            return
        # One creator per failure: the retry worker's recovery pass may reach the same failure at the same moment, and two
        # concurrent creations can produce two open exceptions. If somebody else holds (or has finished) it, do nothing.
        if not self.store.claim_exception_creation(submission.id):
            logger.info(
                f"[{submission.id}] its failure exception is already being, or has been, created; not repeating it"
            )
            return
        if not submission.order_id:
            try:
                session = self.data_access._create_system_session(
                    uuid.UUID(submission.org_id), job_key=f"submission:{submission.id}"
                )
                self.data_access.record_unlinked_submission_failure(session, submission.id, reason_code, None)
                self.store.mark_exception_recorded(submission.id)
            except Exception as e:
                self.store.release_exception_claim(submission.id)
                logger.error(f"[{submission.id}] Failed with {reason_code}; no order and no audit record: {e}")
            return

        try:
            # Get system session for this org
            system_session = self.data_access._create_system_session(
                uuid.UUID(submission.org_id), job_key=f"submission:{submission.id}"
            )
            record_failure_exception(
                self.data_access,
                system_session,
                submission_id=submission.id,
                order_id=submission.order_id,
                reason_code=reason_code,
                error_message=error_message,
            )
            self.store.mark_exception_recorded(submission.id)
        except Exception as e:
            self.store.release_exception_claim(submission.id)  # unconfirmed again: the recovery pass will retry it
            logger.error(f"[{submission.id}] Failed to create exception: {e}", exc_info=True)

    # ── The clinical link (2026-09-12, D0 "build the link") ──────────────────
    #
    # A submission is a clinical act: the run's result becomes a clinical
    # interpretation of one sample, with a draft report, inside the
    # organisation that owns the submission. The worker acts as that
    # organisation's SYSTEM PRINCIPAL (Phase 5c) -- the same principal it
    # already used for failure exceptions -- because no human session
    # exists for an automatic submission.
    #
    # SCOPE (human ruling D1, 2026-09-12): this links runs whose patient,
    # order and sample ALREADY EXIST as clinical records. Nothing in
    # production creates those records yet (order entry is its own card), so
    # until it does every real submission is refused here as not linked.

    def _fail(self, submission, message: str, reason_code: Optional[str] = None) -> None:
        logger.error(f"[{submission.id}] {message}")
        self.store.update_status(submission.id, "failed", error_message=message, failure_code=reason_code)
        if reason_code:
            self._create_submission_failure_exception(submission, reason_code, message)

    def _cancel(self, submission, reason_code: str, message: str, session=None) -> None:
        """
        FOUNDER DECISION (cancellation): the order was cancelled or its consent withdrawn, so the submission is STOPPED, not
        failed: status `cancelled` is terminal (it is never re-queued, retried or recovered), the order keeps the matching
        clinical exception (the audit history), and nothing is deleted.
        """
        logger.warning(f"[{submission.id}] cancelled ({reason_code}): {message}")
        self.store.update_status(submission.id, "cancelled", error_message=message, failure_code=reason_code)
        # The exception machinery of a FAILED submission (claim / confirm / recovery) does not apply to a cancelled one, so
        # the order's exception is written directly with the run's own system session (never a new one: the places that may
        # mint system sessions are pinned by name). It is idempotent; if the clinical database cannot take it now, the
        # cancellation itself is already recorded on the submission and is logged here.
        if self.data_access is not None and session is not None and submission.order_id:
            try:
                record_failure_exception(
                    self.data_access,
                    session,
                    submission_id=submission.id,
                    order_id=submission.order_id,
                    reason_code=reason_code,
                    error_message=message,
                )
            except Exception as exc:  # noqa: BLE001
                logger.error(f"[{submission.id}] cancelled, but its order exception could not be written: {exc}")

    def _cancellation_reason(self, link: "_ClinicalLink") -> Optional[str]:
        """
        `order_cancelled` or `consent_withdrawn` when the order behind this run was cancelled or its own consent withdrawn,
        else None. READ-ONLY (neither read is audited) and never raises: a read that fails is "cannot tell", which never
        stops a run; the result that follows is still blocked from approval and release.
        """
        try:
            order = self.data_access.get_order(link.session, link.order_id)
            if order is None:
                return None
            if order.get("state") == "cancelled" or order.get("cancelled_at") is not None:
                return "order_cancelled"
            # Policy C (founder decision, DATA-04): the order's own consent AND the patient's latest for the scope.
            if self.data_access.get_order_consent_state(link.session, link.order_id) == "consent_withdrawn":
                return "consent_withdrawn"
        except Exception as exc:  # noqa: BLE001 -- see the docstring
            logger.warning(f"could not re-check the order/consent during a run: {type(exc).__name__}")
        return None

    def _start_cancellation_watch(self, proc, link: "_ClinicalLink"):
        """
        A daemon thread that, every CANCEL_POLL_SECONDS while the engine runs, asks `_cancellation_reason`; on a reason it
        requests a graceful stop of the engine's process group (escalating to a hard kill after a grace period, via
        `request_termination_async`) and records the reason. Returns (stop, found): `stop.set()` ends the watch; `found` holds
        the reason (empty when the run was not cancelled). The main thread is blocked in `proc.communicate` meanwhile, so the
        clinical connection is not used by two threads at once; the caller stops and joins the watch before using it again.
        """
        stop = threading.Event()
        found: list[str] = []

        def _watch() -> None:
            while not stop.wait(CANCEL_POLL_SECONDS):
                reason = self._cancellation_reason(link)
                if reason:
                    found.append(reason)
                    request_termination_async(proc)
                    return

        thread = threading.Thread(target=_watch, name="geper-cancel-watch", daemon=True)
        thread.start()
        return stop, found, thread

    def _fail_engine(self, submission, reason_code: str, error_msg: str) -> None:
        """An engine-side failure: the submission fails WITH its reason code (which is what decides whether a retry
        is ever eligible) and the order gets the matching clinical exception."""
        self.store.update_status(submission.id, "failed", error_message=error_msg, failure_code=reason_code)
        self._create_submission_failure_exception(submission, reason_code, error_msg)

    def _vcf_changed_since_preflight(self, submission, link: "_ClinicalLink") -> Optional[str]:
        """
        None when the submitted VCF is still the file preflight hashed; otherwise a short reason (no file content, no
        path). The path policy is applied again first, so a link retargeted during the run is caught as well as a
        content change, and the hash is taken from the same validated path preflight used.
        """
        try:
            resolved = str(resolve_vcf_path(submission.vcf_path, link.org_id))
        except VcfPathError as exc:
            return f"its path no longer passes the storage policy: {exc.code}"
        if os.path.normcase(resolved) != os.path.normcase(submission.vcf_path):
            return "its path now resolves somewhere else"
        try:
            now_hash = _sha256_file(resolved)
        except OSError as exc:
            return f"it could not be read again: {type(exc).__name__}"
        if now_hash != link.vcf_hash:
            return "its content differs from the content hashed before the run"
        return None

    def _set_aside_stale_outputs(self, output_dir: str, attempt: int) -> list:
        """
        Make this attempt's output directory its own. Anything an earlier attempt left under the names the engine and
        this worker write is renamed aside with a suffix naming the earlier attempt and the time (never deleted), so a
        later `geper_results.json` can only be this attempt's. Returns the new names.
        """
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        moved = []
        for name in _STALE_OUTPUT_NAMES:
            path = os.path.join(output_dir, name)
            if os.path.exists(path):
                aside = f"{path}.stale-before-attempt{attempt}-{stamp}"
                os.replace(path, aside)
                moved.append(aside)
        return moved

    def _identity(self, submission) -> Optional[tuple[uuid.UUID, uuid.UUID, uuid.UUID]]:
        """(org_id, order_id, sample_id) as UUIDs, or None when the submission
        does not carry all three -- every row from before 2026-09-12 (org
        "default", no sample_id) and any row written without them."""
        try:
            return (
                uuid.UUID(str(submission.org_id)),
                uuid.UUID(str(submission.order_id)),
                uuid.UUID(str(submission.sample_id)),
            )
        except (TypeError, ValueError, AttributeError):
            return None

    def _clinical_preflight(self, submission) -> Optional["_ClinicalLink"]:
        """Everything that must hold before the engine runs. Returns None
        after marking the submission failed (with an exception on the order
        wherever the order exists to carry one)."""
        from clinical.data_access import interpretation_submission_key

        if self.data_access is None:
            self._fail(
                submission,
                "No clinical record store is configured: refusing to run an interpretation "
                "whose result cannot be recorded as a clinical record.",
            )
            return None

        identity = self._identity(submission)
        if identity is None:
            self._fail(
                submission,
                "Submission is not linked to a clinical record: it must name a clinical "
                f"organisation, order and sample (org_id={submission.org_id!r}, "
                f"order_id={submission.order_id!r}, sample_id={getattr(submission, 'sample_id', None)!r}).",
            )
            return None
        org_id, order_id, sample_id = identity

        # The API checked this path when it accepted the submission; check again before the file is touched (a row may
        # predate the policy, and a symlink can change in between). Nothing below reads a path that has not passed.
        try:
            submission.vcf_path = str(resolve_vcf_path(submission.vcf_path, org_id))
        except VcfPathError as exc:
            self._fail(submission, f"vcf_path rejected ({exc.code}); the file was not read.", exc.code)
            return None

        session = self.data_access._create_system_session(org_id, job_key=f"submission:{submission.id}")
        order = self.data_access.get_order(session, order_id)
        if order is None:
            # No exception: exceptions hang off an order, and this
            # organisation has none by that id.
            self._fail(submission, f"Order {order_id} not found in this submission's organisation.", "order_not_found")
            return None

        sample = self.data_access.get_sample(session, sample_id)
        if sample is None or sample.get("order_id") != order_id:
            self._fail(
                submission,
                f"Sample {sample_id} is not a sample of order {order_id} in this organisation.",
                "sample_unresolved",
            )
            return None

        # QC GATE. A LIMS `passed` is never trusted on its own: the submission's measurements are judged against EXPLICITLY
        # configured thresholds only (never the placeholder defaults). `blocked` (a measurement contradicts `passed`) stops
        # the order on the existing `qc_failed` code; `unresolved` stops the NEGATIVE pathway and adds a reviewer flag to a
        # variant run's document; `resolved` + an attested caller completion is what permits the negative pathway.
        gate = self._qc_gate_for(submission)
        # The completion attestation is a validated MANIFEST (shared/caller_manifest.py), never a flag: it must match this VCF's
        # bytes, the sample the VCF names and the submission's sample reference. No manifest, or one that does not validate = not
        # attested, with the exact reasons recorded.
        caller_verdict = _caller_manifest.validate_manifest(
            getattr(submission, "caller_manifest", None),
            vcf_path=submission.vcf_path,
            expected_sample_id=submission.sample_ref,
            expected_assembly=submission.assembly,
        )
        attested = caller_verdict.valid
        permitted = gate["state"] == "resolved" and attested
        blocked_reasons = [] if permitted else list(gate["reasons"])
        if not attested:
            blocked_reasons.append("variant_caller_completion_not_attested")
            if getattr(submission, "caller_manifest", None) is not None:
                blocked_reasons.extend(f"caller_manifest_invalid:{r}" for r in caller_verdict.reasons)
        if gate["state"] == "unresolved" and not gate["reasons"]:
            blocked_reasons.append("qc_unresolved")
        passed, exception_id = self.data_access.validate_order_for_submission(
            session,
            order_id,
            order["patient_id"],
            sample_id,
            submission.vcf_path,
            submission.assembly,
            order["required_scope"],
            "system",
            qc_gate=gate,
            zero_variant_pathway_permitted=permitted,
            zero_variant_blocked_reasons=blocked_reasons,
        )
        if not passed:
            # validate_order_for_submission has already recorded its own
            # exception, with the precise reason code.
            # The failure code is the reason of the exception just recorded, so that when an operator resolves that
            # exception the recovery step can find this submission again.
            reason = None
            try:
                recorded = self.data_access.get_exception_by_id(session, exception_id)
                reason = recorded.reason_code if recorded else None
            except Exception as e:
                logger.warning(f"[{submission.id}] Could not read back exception {exception_id}: {e}")
            # FOUNDER DECISION (cancellation: stop queued jobs): an order that was cancelled, or whose consent was withdrawn,
            # while the job waited is STOPPED (terminal `cancelled`, never retried), not left as a failure that a retry or a
            # resolved exception could bring back. The exception recorded above stays: it is the audit trail.
            self.store.update_status(
                submission.id,
                "cancelled" if reason in _CANCELLATION_REASONS else "failed",
                error_message=f"Submission preconditions not met; see clinical exception {exception_id}.",
                failure_code=reason,
            )
            return None

        vcf_hash = _sha256_file(submission.vcf_path)
        # The negative pathway is taken only when the file is PROVEN intact with zero records (the strict check, not the
        # lenient count) and the gate above permitted it. A VCF with variants never takes it, whatever was attested.
        negative = permitted and (
            self.data_access.validate_vcf_zero_records_wellformed(submission.vcf_path) == "zero_records_wellformed"
        )
        return _ClinicalLink(
            session=session,
            org_id=org_id,
            order_id=order_id,
            sample_id=sample_id,
            vcf_hash=vcf_hash,
            submission_key=interpretation_submission_key(vcf_hash, sample_id),
            negative_pathway=negative,
            caller_manifest=submission.caller_manifest if negative else None,
            caller_attestation=caller_verdict.to_dict() if negative else None,
        )

    @staticmethod
    def _qc_gate_for(submission) -> dict:
        """The conservative QC gate (`report.negative_result.qc_gate`) for this submission's measurements. Measurements that
        cannot be validated (malformed, unknown keys) are treated as UNVERIFIED = unresolved, never as a pass; the engine
        invocation later refuses such a submission outright, as before."""
        try:
            normalised = _qc_metrics_validated(submission.qc_metrics) if submission.qc_metrics else None
        except ValueError:
            normalised = None
        return _negative_result.qc_gate(normalised, lims_status_passed=True)

    def _complete(self, submission, link: "_ClinicalLink", output_dir: str, record: dict, results_path) -> None:
        """Write clinical_link.json, then mark the submission complete with the
        clinical interpretation id. The file comes first: a submission must
        never read 'complete' while its output directory cannot say which
        clinical records it became."""
        _write_clinical_link(
            output_dir,
            {
                "submission_id": submission.id,
                "org_id": str(link.org_id),
                "order_id": str(link.order_id),
                "sample_id": str(link.sample_id),
                "interpretation_id": str(record["interpretation_id"]),
                "report_id": str(record["report_id"]) if record.get("report_id") else None,
                "vcf_id": str(record["vcf_id"]),
                "submission_key": link.submission_key,
            },
        )
        logger.info(f"[{submission.id}] Recorded as clinical interpretation {record['interpretation_id']}")
        self.store.update_status(
            submission.id,
            "complete",
            interpretation_id=str(record["interpretation_id"]),
            run_document_ref=results_path,
        )

    # ── Adopting an existing record (QA-R3) ──────────────────────────────────
    #
    # uk_interp_submission allows ONE original interpretation per (VCF bytes, sample), so a run that finds one already recorded
    # cannot record another. Adopting it is right only when it is THIS work's result: the same submission recovering from a
    # crash or a re-queue, or another submission with the same result-affecting inputs. A submission whose inputs differ (a
    # corrected assembly, phenotype, QC or ordered layers) must never be completed with the earlier result: it is REFUSED, with
    # a clinical exception that sends a person to the existing interpretation (a change of inputs is a re-analysis, which staff
    # order). Automatic re-analysis is a product decision this worker does not take.

    ADOPTED = "adopted"
    REFUSED = "refused"

    @staticmethod
    def _result_inputs(submission) -> dict:
        """Everything a submission carries that changes the interpretation the engine and the analysis workflow produce for the
        same VCF bytes and sample (normalised the way SubmissionStore stores them)."""
        return {
            "assembly": submission.assembly,
            "hpo_terms": getattr(submission, "hpo_terms", None) or {},
            "qc_metrics": getattr(submission, "qc_metrics", None) or {},
            "analysis_inputs": getattr(submission, "analysis_inputs", None) or None,
            "caller_manifest": getattr(submission, "caller_manifest", None) or None,
        }

    @classmethod
    def _differing_inputs(cls, a, b) -> list:
        left, right = cls._result_inputs(a), cls._result_inputs(b)
        return [
            name
            for name in left
            if json.dumps(left[name], sort_keys=True, default=str) != json.dumps(right[name], sort_keys=True, default=str)
        ]

    def _has_pending_record_note(self, other, vcf_hash: str) -> bool:
        """True when `other`'s output directory holds a pending-record note (WRK-07) for these VCF bytes: that submission
        reached the recording step for them and may have committed the record before it died."""
        try:
            with open(os.path.join(self.output_root, other.id, RECORD_PENDING_FILENAME), "r", encoding="utf-8") as fh:
                marker = json.load(fh)
        except (OSError, ValueError):
            return False
        return isinstance(marker, dict) and marker.get("submission_id") == other.id and marker.get("vcf_sha256") == vcf_hash

    def _earlier_run_verdict(self, submission, link: "_ClinicalLink", found: dict) -> tuple:
        """("same" | "different" | "unknown", detail) for a record this submission did not produce itself. The producer is the
        submission the store says completed with it, else one that reached recording for these bytes and never completed."""
        others = [
            s
            for s in self.store.get_submissions_for_sample(submission.org_id, submission.sample_id)
            if s.id != submission.id
        ]
        producers = [s for s in others if s.interpretation_id and s.interpretation_id == str(found["interpretation_id"])]
        if not producers:
            producers = [s for s in others if not s.interpretation_id and self._has_pending_record_note(s, link.vcf_hash)]
        if not producers:
            return "unknown", ""
        differing = sorted({name for s in producers for name in self._differing_inputs(submission, s)})
        if differing:
            return "different", ", ".join(differing)
        return "same", ""

    def _refuse_adoption(self, submission, link: "_ClinicalLink", output_dir: str, found: dict, why: str) -> None:
        path = os.path.join(output_dir, RECORD_PENDING_FILENAME)
        try:
            if os.path.exists(path):
                os.replace(path, path + ".refused")  # never recorded by this submission; never deleted
        except OSError as exc:
            logger.warning(f"[{submission.id}] could not set {RECORD_PENDING_FILENAME} aside: {exc}")
        self._fail(
            submission,
            f"Sample {link.sample_id} already has a clinical interpretation ({found['interpretation_id']}) of these same VCF "
            f"bytes, {why}. This submission was NOT completed with that result and nothing new was recorded: only one "
            "original interpretation exists per VCF and sample, so a change of inputs needs a re-analysis of the existing "
            "interpretation, ordered by staff.",
            "manual_review_required",
        )

    @staticmethod
    def _load_json_or_none(path: str):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    def _ensure_ordered_layers(self, submission, link: "_ClinicalLink", output_dir: str, found: dict, state, results_path, resume: bool):
        """
        QA-R3 (crash after the record committed). record_pipeline_result commits BEFORE the analysis workflow runs and its
        layer documents are stored, so a worker that died in between left a record without its layers, and adoption used to
        complete it silently. When this submission produced the record itself (`resume`) and NO layer document is stored for its
        run, the two skipped steps are run now from its saved output -- exactly what the original attempt would have done; they
        never raise and open their own exceptions on failure. Afterwards, any layer the submission ordered that is still not
        stored opens a clinical exception on the order (`bij_ai_error_other`, not retried automatically), so staff see it.
        Never raises; the small-variant record stands either way.
        """
        if state is None:
            return
        stored = set(state.get("genomic_result_layers") or ())
        resumed = False
        if resume and not stored and results_path:
            stale = os.path.join(output_dir, GENOMIC_RESULTS_DIRNAME)
            if os.path.exists(stale):
                aside = f"{stale}.stale-before-adoption-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')}"
                try:
                    os.replace(stale, aside)
                except OSError as exc:
                    logger.warning(f"[{submission.id}] could not set the earlier {GENOMIC_RESULTS_DIRNAME}/ aside: {exc}")
            logger.info(f"[{submission.id}] adopted record has no analysis-layer documents; running the skipped steps now")
            self._run_analysis_workflow(submission, link, output_dir, results_path)
            self._store_genomic_results(submission, link, output_dir, state["sequencing_run_id"])
            resumed = True
            try:
                again = self.data_access.get_recorded_run_state(link.session, found["interpretation_id"])
                stored = set((again or {}).get("genomic_result_layers") or ())
            except Exception as exc:  # noqa: BLE001 -- cannot tell: reported as missing below
                logger.error(f"[{submission.id}] could not re-read the stored layers: {exc}")
        inputs = getattr(submission, "analysis_inputs", None)
        ordered = inputs.get("ordered_layers") if isinstance(inputs, dict) else None
        if ordered:
            missing = sorted(set(ordered) - stored)
        elif inputs and not stored:
            missing = ["the laboratory's default layers"]
        else:
            missing = []
        if not missing or not submission.order_id:
            return
        message = (
            f"This submission was completed with clinical interpretation {found['interpretation_id']}, recorded by an earlier "
            f"attempt that did not finish, but analysis-layer results it ordered are not stored for that run "
            f"(missing: {', '.join(missing)}). "
            + (
                "Running the skipped analysis step again did not store them. "
                if resumed
                else "They could not be produced again from this submission's saved output. "
            )
            + "The small-variant record is unaffected; the missing layers must be run before the case is reported."
        )
        logger.error(f"[{submission.id}] {message}")
        try:
            record_failure_exception(
                self.data_access,
                link.session,
                submission_id=submission.id,
                order_id=submission.order_id,
                reason_code="bij_ai_error_other",
                error_message=message,
            )
        except Exception as record_exc:  # noqa: BLE001
            logger.error(f"[{submission.id}] the order exception for the missing layers could not be written: {record_exc}")

    def _adopt_existing_record(
        self, submission, link: "_ClinicalLink", output_dir: str, *, concurrent_duplicate: bool = False
    ) -> Optional[str]:
        """If this run (same VCF bytes, same sample) is already recorded -- an earlier attempt committed and then lost its
        SQLite update, or the row was re-queued after success -- complete the submission with that record instead of running
        the engine again (ADOPTED). QA-R3: only when the record is this work's result; a record from DIFFERENT result-affecting
        inputs, or one whose inputs cannot be confirmed, fails the submission for manual review instead (REFUSED). None when
        there is no record. Both non-None values are truthy: the submission is finished either way.

        `concurrent_duplicate`: called from _record_run after the database refused this attempt's own insert as a duplicate.
        Another writer is recording the same run at this moment; a record of unknown provenance is adopted (as before), and the
        layer documents are left to that writer."""
        found = self.data_access.find_interpretation_by_submission_key(link.session, link.submission_key)
        if found is None:
            return None
        results_path = os.path.join(output_dir, "geper_results.json")
        has_results = os.path.isfile(results_path)
        state = self.data_access.get_recorded_run_state(link.session, found["interpretation_id"])
        own_document = self._load_json_or_none(results_path) if has_results else None
        self_produced = (
            getattr(submission, "interpretation_id", None) == str(found["interpretation_id"])
            or (state is not None and own_document is not None and own_document == state.get("run_document"))
        )
        if not self_produced:
            verdict, detail = self._earlier_run_verdict(submission, link, found)
            if verdict == "different":
                self._refuse_adoption(
                    submission, link, output_dir, found, f"recorded from different analysis inputs (differs in: {detail})"
                )
                return self.REFUSED
            if verdict == "unknown" and not concurrent_duplicate:
                self._refuse_adoption(
                    submission, link, output_dir, found, "recorded by no submission whose inputs could be compared with this one's"
                )
                return self.REFUSED
        if not concurrent_duplicate:
            self._ensure_ordered_layers(
                submission,
                link,
                output_dir,
                found,
                state,
                results_path if (self_produced and has_results) else None,
                resume=self_produced,
            )
        self._complete(submission, link, output_dir, found, results_path if has_results else None)
        self._clear_record_pending(output_dir)
        return self.ADOPTED

    def _write_record_pending(self, output_dir: str, submission, link: "_ClinicalLink", results_path: str) -> None:
        """WRK-07: note which validated output, for which VCF bytes, is about to be recorded. Never raises: failing to
        write the note only means a later retry runs the engine again, as before."""
        try:
            marker = {
                "submission_id": submission.id,
                "vcf_sha256": link.vcf_hash,
                "results_sha256": _sha256_file(results_path),
                "written_at": datetime.now(timezone.utc).isoformat(),
            }
            tmp = os.path.join(output_dir, RECORD_PENDING_FILENAME + ".tmp")
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(marker, fh)
            os.replace(tmp, os.path.join(output_dir, RECORD_PENDING_FILENAME))
        except OSError as exc:
            logger.warning(f"[{submission.id}] could not write {RECORD_PENDING_FILENAME}: {exc}")

    def _clear_record_pending(self, output_dir: str) -> None:
        """WRK-07: the record exists, so the note is spent. Renamed aside, never deleted."""
        path = os.path.join(output_dir, RECORD_PENDING_FILENAME)
        try:
            if os.path.exists(path):
                os.replace(path, path + ".recorded")
        except OSError as exc:
            logger.warning(f"could not set {RECORD_PENDING_FILENAME} aside: {exc}")

    def _record_saved_output(self, submission, link: "_ClinicalLink", output_dir: str) -> bool:
        """
        WRK-07. A clinical-database outage during the (up to 30-minute) engine run used to lose the result: the write
        failed, the output sat on disk, and the retry ran the whole engine again. If an earlier attempt of THIS
        submission left a validated output and a pending-record note, and both still describe exactly what is here now,
        record that output instead of running the engine. True if this call finished the submission (recorded or failed
        on recording), False to carry on with a normal engine run.

        EVERY condition must hold, otherwise the engine runs as before: the note names this submission; the VCF bytes
        hashed by this attempt's preflight are the bytes the note was written for; the results file is byte-identical to
        what was validated (its SHA-256 matches); and it passes the same output validation a fresh run's does.
        """
        marker_path = os.path.join(output_dir, RECORD_PENDING_FILENAME)
        results_path = os.path.join(output_dir, "geper_results.json")
        if not (os.path.isfile(marker_path) and os.path.isfile(results_path)):
            return False
        try:
            with open(marker_path, "r", encoding="utf-8") as fh:
                marker = json.load(fh)
            if (
                not isinstance(marker, dict)
                or marker.get("submission_id") != submission.id
                or marker.get("vcf_sha256") != link.vcf_hash
                or marker.get("results_sha256") != _sha256_file(results_path)
            ):
                return False
            with open(results_path, "r", encoding="utf-8") as fh:
                run_document = json.load(fh)
        except (OSError, ValueError):
            return False
        if validate_engine_output(run_document, submission.vcf_path):
            return False
        changed = self._vcf_changed_since_preflight(submission, link)
        if changed is not None:
            return False
        logger.info(
            f"[{submission.id}] recording the validated output an earlier attempt saved; the engine is not run again"
        )
        return self._record_run(submission, link, output_dir, results_path, run_document)

    def _record_run(self, submission, link: "_ClinicalLink", output_dir: str, results_path: str, run_document) -> bool:
        from clinical.data_access import ConsentNoLongerValidError, DuplicateInterpretationError, RunDocumentTooLargeError
        from clinical.retention import ManualReviewRequiredError

        try:
            recorded = self.data_access.record_pipeline_result(
                link.session, link.sample_id, submission.vcf_path, link.vcf_hash, run_document
            )
            record = {
                "interpretation_id": recorded.interpretation_id,
                "report_id": recorded.report_id,
                "vcf_id": recorded.vcf_id,
            }
        except DuplicateInterpretationError:
            # A concurrent attempt recorded this run first; adopt it.
            if self._adopt_existing_record(submission, link, output_dir, concurrent_duplicate=True):
                return True
            record = None
            failure = "the clinical record refused a duplicate it then could not find"
        except ConsentNoLongerValidError as e:
            # INDIA-READINESS / DPDP s.6(6): the record step re-applies Policy C before writing anything. A withdrawal (or a
            # cancellation) the cancellation watch did not see in time stops the submission exactly as the watch would:
            # terminal `cancelled`, the order's exception recorded, nothing written, the output directory kept as the trail.
            self._clear_record_pending(output_dir)
            self._cancel(
                submission,
                e.reason,
                f"The interpretation finished, but nothing was recorded: {e}",
                session=link.session,
            )
            return True
        except ManualReviewRequiredError as e:
            # FOUNDER DECISION (DATA-01): a 29-February birth date is decided by a person, not retried. Preflight normally
            # stops this before the engine runs; this is the backstop for a run that reached recording.
            self._fail(
                submission,
                f"The interpretation ran but needs manual review before it can be recorded: {e}",
                "manual_review_required",
            )
            return True
        except RunDocumentTooLargeError as e:
            # DBP-23: a document that is too large will be too large on every attempt, so this is NOT the transient
            # `clinical_record_write_failed` (which is retried blindly): it fails once, with the engine-output code, and
            # names the reason.
            self._fail(
                submission,
                f"The interpretation ran but could not be recorded: {e}",
                "bij_ai_error_other",
            )
            return True
        except Exception as e:
            record = None
            failure = f"{type(e).__name__}: {e}"

        if record is None:
            self._fail(
                submission,
                f"The interpretation ran but could not be recorded as a clinical record ({failure}). "
                "Nothing was recorded; a retry will record the saved output without running the engine again if it is "
                "still valid for this VCF, and otherwise run it again.",
                "clinical_record_write_failed",
            )
            return True

        # Migration 0026: the run is recorded; store its analysis-layer documents, if the run left any. Never raises: a failure
        # here leaves the small-variant record (already committed) untouched and is reported on the order instead.
        self._run_analysis_workflow(submission, link, output_dir, results_path)
        self._store_genomic_results(submission, link, output_dir, recorded.sequencing_run_id)

        try:
            self._complete(submission, link, output_dir, record, results_path)
            self._clear_record_pending(output_dir)
        except OSError as e:
            self._fail(
                submission,
                f"Recorded as clinical interpretation {record['interpretation_id']}, but "
                f"clinical_link.json could not be written ({e}). A retry will adopt the record.",
                "clinical_record_write_failed",
            )
        return True

    @staticmethod
    def _read_genomic_result_documents(directory: str) -> tuple:
        """(documents, problems) from `<output>/genomic_results/`. Every `*.json` file must be named after a known analysis layer,
        hold one JSON object at most _GENOMIC_RESULT_MAX_FILE_BYTES long, and declare that same layer; anything else is a problem
        (reason text without document content). Files that are not `*.json` are ignored."""
        from clinical.genomic_results import ANALYSIS_TYPES

        documents, problems = [], []
        for name in sorted(os.listdir(directory)):
            if not name.endswith(".json") or name in _GENOMIC_BUNDLE_FILES:
                continue
            layer = name[: -len(".json")]
            path = os.path.join(directory, name)
            if layer not in ANALYSIS_TYPES:
                problems.append(f"{name}: not named after a known analysis layer")
                continue
            if os.path.islink(path) or not os.path.isfile(path):
                problems.append(f"{name}: not a regular file")
                continue
            if os.path.getsize(path) > _GENOMIC_RESULT_MAX_FILE_BYTES:
                problems.append(f"{name}: larger than {_GENOMIC_RESULT_MAX_FILE_BYTES} bytes")
                continue
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    document = json.load(fh)
            except (OSError, ValueError) as exc:
                problems.append(f"{name}: unreadable ({type(exc).__name__})")
                continue
            if not isinstance(document, dict) or document.get("analysis_type") != layer:
                problems.append(f"{name}: does not hold a {layer} document")
                continue
            documents.append(document)
        return documents, problems

    def _run_analysis_workflow(self, submission, link: "_ClinicalLink", output_dir: str, results_path) -> None:
        """
        Run the analysis workflow (api/analysis_workflow_step.py) for a run that has just been recorded, so its layer documents are
        in `<output>/genomic_results/` for `_store_genomic_results`. Never raises. If the step could not produce its documents,
        nothing is stored and the order gets an exception (the same reason code as an unstored batch); a layer that was ordered but
        could not run is already `unavailable` inside its own document, never absent and never negative.
        """
        from .analysis_workflow_step import run_step

        if not results_path or not os.path.isfile(results_path):
            return
        geper_root = os.path.dirname(os.path.abspath(self.geper_main_path))
        step = run_step(submission=submission, output_dir=output_dir, results_path=results_path, geper_root=geper_root)
        if step.problems:
            logger.warning(f"[{submission.id}] analysis workflow inputs: {'; '.join(step.problems)}")
        if step.error is None:
            return
        message = (
            "The run was recorded, but its analysis-layer results could not be produced "
            f"({step.error}). None was stored; the small-variant record is unaffected."
        )
        logger.error(f"[{submission.id}] {message}")
        if submission.order_id:
            try:
                record_failure_exception(
                    self.data_access,
                    link.session,
                    submission_id=submission.id,
                    order_id=submission.order_id,
                    reason_code="bij_ai_error_other",
                    error_message=message,
                )
            except Exception as record_exc:  # noqa: BLE001
                logger.error(f"[{submission.id}] the order exception for the failed analysis step could not be written: {record_exc}")

    def _store_genomic_results(self, submission, link: "_ClinicalLink", output_dir: str, sequencing_run_id) -> None:
        """
        Migration 0026. If the run left `<output>/genomic_results/<analysis_type>.json` documents, store them for the sequencing run
        just recorded (DataAccess.record_genomic_result_documents: System role, all or nothing, digest and sample binding checked).
        No directory: nothing to do (backwards compatible). NEVER RAISES and never changes the submission's outcome: the
        small-variant record is already committed. A failure (unreadable or invalid documents, a refusal, the database) is logged
        and recorded as a clinical exception on the order (`bij_ai_error_other`: engine output that cannot be stored, which is
        not retried automatically -- the documents stay on disk for an operator), through the same idempotent path a cancelled
        run uses, with the run's own system session. The refused attempt is also in the audit log (`genomic_results_recorded`,
        outcome error), written by the data layer.
        """
        directory = os.path.join(output_dir, GENOMIC_RESULTS_DIRNAME)
        if not os.path.isdir(directory):
            return
        try:
            documents, problems = self._read_genomic_result_documents(directory)
            if problems:
                raise ValueError("; ".join(problems))
            if not documents:
                logger.info(f"[{submission.id}] {GENOMIC_RESULTS_DIRNAME}/ holds no layer document; nothing to store")
                return
            stored = self.data_access.record_genomic_result_documents(link.session, sequencing_run_id, documents)
            layers = ", ".join(d["analysis_type"] for d in stored["documents"])
            logger.info(f"[{submission.id}] stored {len(stored['documents'])} analysis-layer result document(s): {layers}")
        except Exception as exc:  # noqa: BLE001 -- reported below; the recorded small-variant result stands
            reasons = getattr(exc, "reasons", None)
            detail = ", ".join(reasons) if reasons else str(exc)
            message = (
                f"The run was recorded, but its analysis-layer result documents ({GENOMIC_RESULTS_DIRNAME}/) could not be "
                f"stored ({type(exc).__name__}: {detail}). None of them was stored; the small-variant record is unaffected, and "
                "the documents remain in the run's output directory for review."
            )
            logger.error(f"[{submission.id}] {message}")
            if submission.order_id:
                try:
                    record_failure_exception(
                        self.data_access,
                        link.session,
                        submission_id=submission.id,
                        order_id=submission.order_id,
                        reason_code="bij_ai_error_other",
                        error_message=message,
                    )
                except Exception as record_exc:  # noqa: BLE001
                    logger.error(
                        f"[{submission.id}] the order exception for the unstored layer documents could not be written: {record_exc}"
                    )

    def reconcile_interrupted_submissions(self, limit: int = 100) -> int:
        """
        Startup: SubmissionStore marks rows left 'running' by a dead worker as 'interrupted' -- nobody knows how far they
        got. For each one, ask the clinical record: if this run was recorded before the worker died, complete the row with
        that record (returned count). JOB-03: a row for which NO record exists is no longer left `interrupted` for ever:
          * it fails with `clinical_record_write_failed`, the TRANSIENT reason ("nothing was recorded, so a later attempt is
            safe"), so the order gets an exception and the existing retry path (bounded by its attempt cap, JOB-02) owns it;
          * a row with no usable order or sample identity, or whose VCF has gone, fails visibly instead of waiting silently.
        Every interrupted row is visited, `limit` at a time (the old single read of the 100 oldest let unrecoverable rows
        hide newer ones). Never runs the engine. Returns how many were completed from a record.
        """
        from clinical.data_access import interpretation_submission_key

        if self.data_access is None:
            return 0
        completed = 0
        visited: set = set()
        while True:
            batch = [
                sub for sub in self.store.get_submissions_with_status("interrupted", limit) if sub.id not in visited
            ]
            if not batch:
                break
            for submission in batch:
                visited.add(submission.id)
                identity = self._identity(submission)
                if identity is None:
                    self._fail(
                        submission,
                        "Worker died mid-execution and this submission carries no usable order/sample identity, so its "
                        "clinical record cannot be looked up. Resubmit it.",
                    )
                    continue
                org_id, order_id, sample_id = identity
                try:
                    submission.vcf_path = str(resolve_vcf_path(submission.vcf_path, org_id))
                except VcfPathError as exc:
                    # Fails with the policy's reason and opens an exception for the operator; recoverable like any failed
                    # row (resolve the exception with retry_check).
                    self._fail(submission, f"vcf_path rejected ({exc.code}); the file was not read.", exc.code)
                    continue
                if not os.path.isfile(submission.vcf_path):
                    self._fail(
                        submission,
                        "Worker died mid-execution and the submitted VCF is no longer present; the run cannot be repeated.",
                        "vcf_missing",
                    )
                    continue
                try:
                    vcf_hash = _sha256_file(submission.vcf_path)
                    link = _ClinicalLink(
                        session=self.data_access._create_system_session(org_id, job_key=f"submission:{submission.id}"),
                        org_id=org_id,
                        order_id=order_id,
                        sample_id=sample_id,
                        vcf_hash=vcf_hash,
                        submission_key=interpretation_submission_key(vcf_hash, sample_id),
                    )
                    adopted = self._adopt_existing_record(submission, link, os.path.join(self.output_root, submission.id))
                    if adopted == self.ADOPTED:
                        completed += 1
                    elif adopted is None:
                        self._fail(
                            submission,
                            "Worker died mid-execution and no clinical record of this run exists; nothing was recorded, "
                            "so the run is re-attempted by the retry path (bounded by its attempt cap).",
                            "clinical_record_write_failed",
                        )
                except Exception as e:
                    logger.error(f"[{submission.id}] Could not reconcile interrupted submission: {e}", exc_info=True)
        return completed

    def process_queued_submission(self, submission) -> bool:
        """Process a single queued submission.

        Returns True if processed (succeeded or failed), False if skipped.
        """
        logger.info(f"Processing submission {submission.id}")

        # One atomic compare-and-set (queued -> running) decides which worker runs this submission; a caller that loses,
        # because the row is no longer queued, does nothing.
        attempt = self.store.claim(submission.id, self.worker_id)
        if attempt is None:
            logger.info(f"[{submission.id}] not claimed (no longer queued); skipping")
            return False

        try:
            # One output directory per submission -- see
            # _DEFAULT_OUTPUT_ROOT. Scoped by submission.id, which the
            # platform already generated and uses to correlate this run
            # (same reasoning behind dropping --sample-ref/--consent-ref
            # below).
            output_dir = os.path.join(self.output_root, submission.id)
            os.makedirs(output_dir, exist_ok=True)

            # THE CLINICAL LINK (2026-09-12, D0). Before the engine runs:
            # resolve the submission to its organisation, order and sample,
            # run the Phase 5 preconditions, and ask whether this exact run
            # (same VCF bytes, same sample) is already recorded. A refusal
            # here marks the submission failed and returns; the engine never
            # starts for a run that could not be recorded.
            link = self._clinical_preflight(submission)
            if link is None:
                return True
            if self._adopt_existing_record(submission, link, output_dir):
                return True
            if self._record_saved_output(submission, link, output_dir):
                return True

            # Build the geper/main.py invocation. sys.executable, not a
            # bare command name -- see _DEFAULT_GEPER_MAIN_PATH.
            attempt_started = time.time()
            self._set_aside_stale_outputs(output_dir, attempt)
            with open(os.path.join(output_dir, ATTEMPT_FILENAME), "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "submission_id": submission.id,
                        "attempt": attempt,
                        "worker_id": self.worker_id,
                        "started_at": datetime.fromtimestamp(attempt_started, timezone.utc).isoformat(),
                        "vcf_path": submission.vcf_path,
                        "vcf_sha256": link.vcf_hash,
                    },
                    fh,
                )
            cmd = [
                sys.executable,
                self.geper_main_path,
                "--vcf",
                submission.vcf_path,
                "--assembly",
                submission.assembly,
                "--output-dir",
                output_dir,
                # never resume from a checkpoint: a file an earlier attempt left is not this attempt's result
                "--no-resume",
            ]
            if getattr(link, "negative_pathway", False) is True:
                # Owner decision: a valid zero-variant sample goes to the negative-result pathway. The flag and the manifest are added ONLY
                # on the proven path (see _clinical_preflight); the engine re-judges QC and re-validates the manifest itself and exits 4 with
                # an audit document, never a recordable one, if either does not hold.
                manifest_path = os.path.join(output_dir, _caller_manifest.MANIFEST_FILENAME)
                _caller_manifest.write_manifest(link.caller_manifest or {}, manifest_path)
                cmd.extend(["--negative-result-report", "--caller-manifest", manifest_path])
            # --sample-ref / --consent-ref DELIBERATELY DROPPED (2026-09-08
            # ruling): geper/main.py's build_arg_parser() has never accepted
            # either flag. They exist on the Submission/API/DB so the
            # platform can correlate a submission without passing patient
            # identity to the CLI -- the platform already knows which
            # submission it started (submission.id, used for output_dir
            # above), so the CLI does not need them. The columns, the API
            # fields, and submission.sample_ref/consent_ref themselves are
            # UNCHANGED -- only the command-line invocation stops passing them.

            # Add optional parameters. Both of these can raise (ValueError
            # from the hpo conversion below, OSError from the qc sidecar
            # write) -- deliberately built INSIDE this try block (moved
            # here 2026-09-08) so any such failure is caught by this
            # function's own existing generic `except Exception` handler
            # below: "an exception via the same path you already use"
            # (2026-09-08 ruling), rather than a second, bespoke
            # error-handling block for this one precondition.
            if submission.hpo_terms:
                # CONVERT, DO NOT DEGRADE (2026-09-08 ruling, correcting
                # this file's own prior "not fixed in this change" note):
                # geper/main.py:175-189's --hpo-terms wants a
                # comma-separated "HP:#######" string, not JSON. Passing
                # the JSON blob through unconverted wouldn't crash --
                # geper/main.py's own malformed-ID handling
                # (geper/main.py:183-187) would silently drop it and
                # report PP4 as "not_evaluated" -- which is the actual
                # defect: "a submission with clinical phenotype data
                # produces an interpretation that ignored it, and nothing
                # says so... a wrong clinical answer delivered quietly."
                # So: convert for real (_hpo_terms_to_cli_arg), and if
                # conversion fails, this raises -- caught below,
                # submission marked failed with a clear reason, exception
                # created. A submission that can't pass its phenotype
                # data is a precondition failure, not a degraded run.
                #
                # NOT FIXED, FLAGGED INSTEAD (checked per the same
                # ruling): bridge/combined_pipeline.py:394/448-449 passes
                # its own `hpo_terms: Optional[str]` straight through to
                # --hpo-terms with zero conversion or validation --
                # whatever string its own caller
                # (bridge/run_combined.py:76-83, 112) hands it reaches
                # geper/main.py unchecked. That caller reads a text/JSON
                # FILE of HPO IDs (bridge/run_combined.py's own
                # --hpo-terms help text), not this submission's JSON
                # shape, so it isn't exposed to the SAME bug this fix
                # closes -- but geper/main.py:183-187's
                # silent-drop-and-warn behavior itself is still live and
                # unremoved (the CLI does not move, per every prior
                # ruling this phase) and still reachable by ANY caller
                # that hands it a malformed ID,
                # bridge/combined_pipeline.py included if its own caller
                # ever passes one. That underlying engine behavior is out
                # of this diff's scope -- reported here, not touched.
                cmd.extend(["--hpo-terms", _hpo_terms_to_cli_arg(submission.hpo_terms)])
            if submission.qc_metrics:
                # --qc-metrics-json (renamed from --qc-metrics, 2026-09-08
                # ruling) wants a PATH TO A JSON FILE
                # (geper/main.py:157-173's own help text), not inline
                # JSON -- confirmed by _parse_qc_metrics's file-open
                # branch (geper/report/clinical_report_builder.py:
                # 1519-1524, `with open(qc_metrics, "r")` when the value
                # isn't already a dict). bridge/combined_pipeline.py:452,
                # the reference implementation the human named for this
                # flag, never passes qc_metrics inline either -- it
                # writes a sidecar file first (write_qc_metrics_sidecar,
                # bridge/combined_pipeline.py:228-236) and passes that
                # path. Mirrored here (not reused directly --
                # that helper is shaped around a kim_pipeline checkpoint
                # dict, not this submission's already-final qc_metrics dict).
                #
                # CONVERT, DO NOT DEGRADE (2026-09-11 ruling, PHASE8-
                # bij-interpret option A, same pattern as hpo_terms
                # above): _qc_metrics_validated raises ValueError, caught
                # by this function's own existing generic `except
                # Exception` handler below, on any key it doesn't
                # recognize -- rather than writing the platform's raw
                # dict through unconverted, which is what let
                # {"depth": 50} reach `_parse_qc_metrics` as a silent
                # `.get()` miss and render a false "not reported" for a
                # value that was, in fact, reported.
                qc_metrics_path = os.path.join(output_dir, "qc_metrics.json")
                with open(qc_metrics_path, "w", encoding="utf-8") as fh:
                    json.dump(_qc_metrics_validated(submission.qc_metrics), fh)
                cmd.extend(["--qc-metrics-json", qc_metrics_path])

            logger.info(f"Executing: {' '.join(cmd)}")

            # Spawn process — must be tracked for cancellation support
            # JOB-08: the engine's stderr goes to a FILE in its output directory (kept with the rest of the run's audit
            # trail), not to a pipe the worker buffers whole -- an engine that wrote 400 MB to stderr made the worker's
            # memory grow by about 1.2 GB. stdout is discarded: the engine's output is files plus its exit code.
            # The file is BOUNDED too (the first ENGINE_STDERR_MAX_BYTES, then a marker and the end of the stream): a
            # runaway engine must not fill the output volume with log lines (api/bounded_capture.py).
            stderr_path = os.path.join(output_dir, ENGINE_STDERR_FILENAME)
            capture = open_capture(stderr_path, head_bytes=ENGINE_STDERR_MAX_BYTES)
            try:
                proc = spawn_tracked(
                    cmd,
                    stdout=subprocess.DEVNULL,
                    stderr=capture.child_fd,
                    env=engine_environment(),  # OPS-N01: no clinical-database credential for the engine child
                )
            except BaseException:
                capture.finish(0)
                raise
            finally:
                capture.parent_done()
            capture.start()

            watch_stop, watch_found, watch_thread = self._start_cancellation_watch(proc, link)
            try:
                try:
                    stdout, stderr = proc.communicate(timeout=INTERPRETATION_TIMEOUT_SECONDS)
                finally:
                    watch_stop.set()
                    watch_thread.join(timeout=30)  # the clinical connection must not be used by two threads at once
            except subprocess.TimeoutExpired:
                # Process timed out — kill it and mark submission as failed
                kill_process_tree_now(proc)
                capture.finish()
                error_msg = f"Interpretation timed out after {INTERPRETATION_TIMEOUT_SECONDS}s"
                logger.warning(f"[{submission.id}] {error_msg}")
                self._fail_engine(submission, "bij_ai_timeout", error_msg)
                return True

            capture.finish()

            if watch_found:
                # The watcher saw the order cancelled or the consent withdrawn and stopped the run (decision 2). Nothing
                # the engine wrote is recorded; its output directory is kept as the audit trail.
                self._clear_record_pending(output_dir)
                self._cancel(
                    submission,
                    watch_found[0],
                    f"The interpretation was stopped because the order was cancelled or its consent withdrawn "
                    f"({watch_found[0]}); nothing was recorded.",
                    session=link.session,
                )
                return True

            # Success/failure is the EXIT CODE (2026-09-08 ruling):
            # geper/main.py:206-281 returns 0 on success, 1 on
            # PipelineError, 130 on KeyboardInterrupt -- not a stdout
            # run_complete flag. main.py never prints JSON to stdout
            # (grepped main.py for run_complete/run_document/
            # print(json/json.dumps-as-output -- zero hits); its output
            # is files under --output-dir plus this exit code. stderr is
            # still surfaced in the error message for diagnosis, as before.
            if proc.returncode == ENGINE_EXIT_DEGRADED:
                # PIPE-13: the engine FINISHED and wrote its outputs, but says they are degraded (a required evidence source
                # was offline, a variant failed, a report artefact could not be rendered). Nothing is recorded or published:
                # an incomplete interpretation must not become a draft report. The output directory is kept as the audit
                # trail, and a person sees it as an engine failure with the engine's own reasons.
                reasons = _degraded_reasons_of(os.path.join(output_dir, "geper_results.json"))
                error_msg = (
                    f"{SHORT_NAME} finished DEGRADED (exit code {proc.returncode}); nothing was recorded"
                    + (f": {', '.join(reasons)}" if reasons else "")
                )
                logger.error(f"[{submission.id}] {error_msg}")
                self._fail_engine(submission, "bij_ai_error_other", error_msg)
                return True
            if proc.returncode != 0:
                error_msg = f"{SHORT_NAME} returned exit code {proc.returncode}"
                detail = stderr if stderr else (capture.tail() or _tail_of_file(stderr_path))
                if detail:
                    error_msg += f": {detail[:500]}"
                logger.error(f"[{submission.id}] {error_msg}")
                self._fail_engine(submission, "bij_ai_error_other", error_msg)
                return True

            # The engine read the VCF at some point during the run; the record will say it analysed the file whose hash
            # was taken before it started. Check that it still is that file, from the same approved path, before any
            # output is read or accepted. This DETECTS a change that is still in place now; it cannot prove which
            # bytes the engine itself read (a file changed and restored mid-run is not seen).
            changed = self._vcf_changed_since_preflight(submission, link)
            if changed:
                error_msg = f"The VCF changed while {SHORT_NAME} was running ({changed}); nothing was recorded."
                logger.error(f"[{submission.id}] {error_msg}")
                self._fail_engine(submission, "vcf_changed_during_run", error_msg)
                return True

            # The run document is a FILE geper/main.py already writes
            # (geper_results.json, geper/pipeline/orchestrator.py:712)
            # under the
            # --output-dir this call passed -- not a second, stdout-based
            # output path to keep consistent with the first (human's
            # reasoning, 2026-09-08 ruling: "a stdout JSON envelope is
            # the wrong thing to add"). Exit 0 without that file existing
            # is a contract violation worth surfacing distinctly rather
            # than crashing on open() below.
            results_path = os.path.join(output_dir, "geper_results.json")
            if not os.path.isfile(results_path) or os.path.getmtime(results_path) < attempt_started - 2:
                error_msg = f"{SHORT_NAME} exited 0 but did not write {results_path}"
                logger.error(f"[{submission.id}] {error_msg}")
                self._fail_engine(submission, "bij_ai_error_other", error_msg)
                return True

            # interpretation_id: THE CLINICAL INTERPRETATION THIS RUN IS
            # RECORDED AS (2026-09-12, D0 "build the link"). This replaces
            # the uuid4 the 2026-09-08 ruling had this worker mint here --
            # that id named nothing in the clinical record, which is the
            # gap D0 closes. The 2026-09-08 ruling's actual point survives:
            # the id is genuinely distinct from submission.id (the API's
            # own response `id`), not a borrowed copy of it.
            #
            # run_document_ref stays the PATH to the file main.py wrote;
            # the clinical record holds the content.
            try:
                with open(results_path, "r", encoding="utf-8") as fh:
                    run_document = json.load(fh)
            except (OSError, ValueError) as e:
                self._fail_engine(
                    submission, "bij_ai_error_other", f"{SHORT_NAME} wrote output that is not valid JSON: {e}"
                )
                return True
            problems = validate_engine_output(run_document, submission.vcf_path)
            if problems:
                self._fail_engine(
                    submission,
                    "bij_ai_error_other",
                    f"{SHORT_NAME} exited 0 but its output failed validation ({', '.join(problems)}); nothing was recorded.",
                )
                return True
            self._write_record_pending(output_dir, submission, link, results_path)
            return self._record_run(submission, link, output_dir, results_path, run_document)

        except FileNotFoundError as e:
            # NOTE (2026-09-08): with cmd = [sys.executable, main_path,
            # ...], this branch no longer fires for "main.py doesn't
            # exist at that path" -- sys.executable itself always exists,
            # so Popen succeeds; Python then exits nonzero when it can't
            # open the script argument, which surfaces via the exit-code
            # branch above instead, with a less specific message. This
            # branch still covers spawn_tracked/subprocess machinery
            # itself being unavailable.
            error_msg = f"{SHORT_NAME} CLI not found: {e}"
            logger.error(f"[{submission.id}] {error_msg}")
            self._fail_engine(submission, "bij_ai_error_other", error_msg)
            return True
        except Exception as e:
            if _is_infrastructure_fault(e):
                # JOB-06: a clinical-database blip or a full/failing output volume is an INFRASTRUCTURE condition that clears,
                # not an engine failure waiting for a person. It is the transient code (nothing was recorded, so a later
                # attempt is safe) and so goes through the bounded retry path (JOB-02).
                error_msg = f"Infrastructure fault, not an engine failure: {type(e).__name__}: {e}"
                logger.error(f"[{submission.id}] {error_msg}")
                self._fail_engine(submission, "clinical_record_write_failed", error_msg)
                return True
            error_msg = f"Unexpected error: {type(e).__name__}: {e}"
            logger.error(f"[{submission.id}] {error_msg}")
            self._fail_engine(submission, "bij_ai_error_other", error_msg)
            return True

    def request_stop(self) -> None:
        """Ask the loop to stop: the job in progress is finished, no new one is claimed."""
        self._stop.set()

    def _beat(self) -> None:
        if self.heartbeat is not None:
            self.heartbeat()

    def run_loop(self, poll_interval: int = 5, batch_size: int = 10) -> None:
        """Run the main worker loop until `request_stop` (or Ctrl-C).

        Args:
            poll_interval: Seconds between polls for queued submissions
            batch_size: Max submissions to process per poll
        """
        logger.info("Starting interpretation worker loop")
        self._beat()

        # Before taking new work: complete any submission a dead worker left
        # interrupted AFTER its clinical record was already written.
        try:
            reconciled = self.reconcile_interrupted_submissions()
            if reconciled:
                logger.warning(
                    f"Startup reconciliation: {reconciled} interrupted submission(s) completed from the clinical record"
                )
        except Exception as e:
            logger.exception(f"Startup reconciliation failed: {e}")

        lost = 0
        while not self._stop.is_set():
            # Look at the clinical database BEFORE claiming anything. With it gone, a claimed job would run the engine
            # for nothing or fail for a reason that is not its own, and a heartbeat would say all was well. So: no
            # beat and no claim while it is unreachable, and after _DB_LOSS_LIMIT passes in a row the loop ends with a
            # non-zero exit code (the connection object is dead for good; a new process reconnects).
            if self.data_access is not None and not self.data_access.ping():
                lost += 1
                logger.error(f"Clinical database unreachable ({lost}/{_DB_LOSS_LIMIT}); not claiming work")
                if lost >= _DB_LOSS_LIMIT:
                    self.exit_code = 1
                    break
                self._stop.wait(poll_interval)
                continue
            lost = 0
            self._beat()
            try:
                queued = self.store.get_queued_submissions(limit=batch_size)
                if not queued:
                    logger.debug(f"No queued submissions (sleeping {poll_interval}s)")
                    self._stop.wait(poll_interval)
                    continue

                logger.info(f"Processing {len(queued)} queued submission(s)")
                for submission in queued:
                    if self._stop.is_set():
                        break  # asked to stop: what is not started stays queued
                    self.process_queued_submission(submission)
                    self._beat()

            except KeyboardInterrupt:
                logger.info("Worker interrupted by user")
                break
            except Exception as e:
                logger.exception(f"Worker loop error: {e}")
                self._stop.wait(poll_interval)
        logger.info("Interpretation worker stopped")


def main():
    """Entry point for submission worker process."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

    # Refuse to start on bad configuration BEFORE touching the store or the database (api/service_health.py).
    from .service_health import (
        CLINICAL_CONNECT_KWARGS,
        install_stop_handlers,
        make_heartbeat,
        poll_interval,
        require_valid,
        start_watchdog,
    )

    require_valid("submission_worker")

    # Get store path from env var or default
    store_path = os.getenv(
        "GEPER_SUBMISSION_STORE_PATH",
        str(Path(__file__).parent / ".submissions.db"),
    )
    store = SubmissionStore(store_path)

    # Initialize DataAccess: the clinical record every completed run is written
    # into (D0), and the exceptions every failure raises. NOT optional -- see below.
    #
    # 2026-09-08 (F4), fail-closed. This block used to log a warning and carry
    # on when CLINICAL_DSN was unset or the connection failed, leaving
    # data_access=None. The worker then ran normally, processed submissions,
    # and silently created no clinical exception records at all: the clinical
    # trail simply absent, with one startup log line as the only evidence.
    # The adjacent exception_retry_worker.py refused to start in exactly that
    # situation -- one failure, two opposite policies, chosen by nobody. The
    # refusing policy wins, in both files.
    #
    # Raising the log level would not have been a fix: a warning nobody reads
    # and an error nobody reads fail identically. The control has to be that
    # the worker does not proceed.
    #
    # Deliberately NO opt-out env var here (contrast GEPER_DEV_INSECURE in
    # api/main.py). exception_retry_worker.py has never had one, and adding a
    # bypass to only this worker would re-open the very divergence this change
    # closes. A supported no-clinical-database mode should be an explicit
    # decision applied to BOTH workers, not a flag that grows on one of them.
    from clinical import tenancy

    # DATA-11 cutover: the worker connects as `clinical_worker` (CLINICAL_WORKER_DSN) and binds each organisation through the database.
    # With CLINICAL_TENANT_MODE=legacy (explicit; tests) it reads CLINICAL_DSN as before. It never falls back from one to the other.
    dsn = tenancy.dsn_for("worker")
    dsn_env = tenancy.dsn_env_name("worker")
    if not dsn:
        sys.stderr.write(
            f"ERROR: refusing to start -- {dsn_env} is not set. Without it this "
            "worker would process submissions normally and silently create no "
            f"clinical exception records at all. Set {dsn_env} to the clinical "
            "database DSN.\n"
        )
        sys.exit(1)

    try:
        import psycopg

        connection = psycopg.connect(dsn, autocommit=False, **CLINICAL_CONNECT_KWARGS)
        from clinical.data_access import DataAccess

        data_access = DataAccess(connection, tenant_mode=tenancy.data_access_mode("worker"))
        logger.info("DataAccess initialized for clinical records and exceptions")
    except Exception as e:
        # Second route to the same silent-nothing state: with CLINICAL_DSN set
        # but the database unreachable (or psycopg missing), this handler used
        # to downgrade a genuine connection failure to a warning and carry on.
        # Fixing only the missing-DSN branch above would have left this route
        # open one step later.
        sys.stderr.write(
            f"ERROR: refusing to start -- {dsn_env} is set but the clinical "
            f"DataAccess could not be initialized: {e}\n"
        )
        sys.exit(1)

    worker = InterpretationWorker(store, data_access)
    worker.heartbeat = make_heartbeat("submission_worker")
    start_watchdog("submission_worker")  # OPS-N06: opt-in (GEPER_WORKER_WATCHDOG=1)
    install_stop_handlers(worker)
    worker.run_loop(poll_interval=poll_interval(5))
    if worker.exit_code:
        sys.exit(worker.exit_code)


if __name__ == "__main__":
    main()
