"""
geper/api/pipeline_run_starter.py
─────────────────────────────────

From sequencer files to a draft report (clinical table `pipeline_runs`, migration 0057). A Lab technician or Interpreter presses
Start analysis on a QC-passed sample that has a FASTQ set; this worker runs the FASTQ-to-VCF pipeline (kim_pipeline,
`POST /api/v1/pipeline/start`) on it, follows it (`GET /api/v1/pipeline/{run_id}/status`), and when it has finished copies its VCF
into the organisation's approved VCF directory and records the analysis request (migration 0046) in the name of the person who
pressed Start. From there the analysis-request sender (geper/api/analysis_request_sender.py) takes over, unchanged.

One pass, per active organisation:
  0. when GEPER_FASTQ_ROOT is set, the FASTQ scanner (clinical/ingestion.py) sweeps `<GEPER_FASTQ_ROOT>/<org_id>/incoming/` and
     records each complete pair of sequencer files as a `fastq_sets` row (read-only on the files; a pair is admitted only once a later
     sweep sees the same sizes, so a file still being written is never taken);
  1. `claim_due_pipeline_runs` (the database re-checks the order and the consent, cancels what may no longer run, counts the attempt
     and pushes the next one back);
  2. for each claimed run, `POST /api/v1/pipeline/start` with the run's own sample name (`GEPER-<run id>`): the pipeline writes it into
     the VCF header and keeps the run's work under it, so two runs never share a working directory. 202 -> running. 400/422 (the
     pipeline refused the files or the reference) -> failed, with a clinical exception on the order. 401/403, 5xx or no answer ->
     retry (the attempts run out);
  3. for each running run: if the order was cancelled or the consent WITHDRAWN (Policy C) the pipeline run is stopped
     (`DELETE /api/v1/pipeline/{id}`, which also removes the pipeline's working files) and the run CANCELLED, with a clinical
     exception on the order. Otherwise `GET .../status`: the stage and percentage are recorded; `completed` with a VCF -> the VCF is
     copied to `<GEPER_VCF_ROOT>/<org_id>/pipeline/<run_id>/filtered_variants.vcf` and `complete_pipeline_run` records the analysis
     request (re-checking consent once more); `failed`, `cancelled`, a completion with no VCF, or a run the pipeline no longer knows
     (404) -> failed, with a clinical exception.

Nothing here deletes sequencing data or VCFs: what the lab keeps, and for how long, follows its retention rules (NABL 112A).

Where the pipeline runs: like the Bij AI service (decision D7, docs/FOUNDER_ENGINEERING_DECISIONS.md), on GEPER's own servers in
India. GEPER_PIPELINE_STARTER_DATA_CLASS says which data the worker may send and it refuses to start without it:
  synthetic  test data only; KIM_PIPELINE_API_URL may be any service (a test stack).
  patient    real patient data; KIM_PIPELINE_API_URL must be a loopback or private-network address, or a host named in
             KIM_PIPELINE_GEPER_HOSTS.

The pipeline must SEE the same files as this worker: its upload directory (GEPER_UPLOAD_DIR on the pipeline) is GEPER_FASTQ_ROOT (or
contains it), the reference FASTA lies inside one of the pipeline's approved directories, and its output directory is readable here.

Configuration (nothing has a default that starts anything):
  KIM_PIPELINE_API_URL                 the pipeline service's base URL. https, or http only with PIPELINE_STARTER_ALLOW_HTTP=1.
  KIM_PIPELINE_API_KEY(_FILE)          the pipeline's API key (GEPER_API_KEYS on the pipeline side).
  GEPER_PIPELINE_STARTER_DATA_CLASS    "synthetic" or "patient" (see above).
  KIM_PIPELINE_GEPER_HOSTS             with "patient": host names of GEPER's own pipeline service, unless the URL is a private address.
  GEPER_PIPELINE_REFERENCE_GRCH38      absolute path of the GRCh38 reference FASTA, as the pipeline sees it.
  GEPER_PIPELINE_REFERENCE_GRCH37      the same for GRCh37 (optional; a GRCh37 run without it fails with a clinical exception).
  GEPER_VCF_ROOT                       the approved VCF directory (the Bij AI service's own); VCFs go under <org_id>/pipeline/.
  GEPER_FASTQ_ROOT                     optional: where the sequencers write; set it to have this worker run the FASTQ scanner.
  CLINICAL_WORKER_DSN(_FILE)           the clinical database, as the other workers.
  PIPELINE_STARTER_POLL_INTERVAL       seconds between passes (default 60).
  PIPELINE_STARTER_MAX_STALL_HOURS     hours a run may go without moving (no new stage or percentage, or no answer from the
                                       pipeline) before it is stopped as hung (default 48; a whole genome's alignment stage alone
                                       can take most of a day).
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

logger = logging.getLogger("geper.api.pipeline_run_starter")

API_URL_ENV = "KIM_PIPELINE_API_URL"
API_KEY_ENV = "KIM_PIPELINE_API_KEY"
ALLOW_HTTP_ENV = "PIPELINE_STARTER_ALLOW_HTTP"
DATA_CLASS_ENV = "GEPER_PIPELINE_STARTER_DATA_CLASS"
GEPER_HOSTS_ENV = "KIM_PIPELINE_GEPER_HOSTS"
VCF_ROOT_ENV = "GEPER_VCF_ROOT"
FASTQ_ROOT_ENV = "GEPER_FASTQ_ROOT"
MAX_STALL_ENV = "PIPELINE_STARTER_MAX_STALL_HOURS"
DEFAULT_MAX_STALL_HOURS = 48.0
REFERENCE_ENVS = {"GRCh38": "GEPER_PIPELINE_REFERENCE_GRCH38", "GRCh37": "GEPER_PIPELINE_REFERENCE_GRCH37"}
DATA_CLASSES = ("synthetic", "patient")
EXCEPTION_KEY_PREFIX = "geper-pr-"
VCF_NAME = "filtered_variants.vcf"
_HTTP_TIMEOUT_SECONDS = 30
_FOLLOW_PAGE = 100
_FOLLOW_MAX_PAGES = 20
_SYSTEM_SESSION_REUSE_SECONDS = 12 * 3600  # as exception_retry_worker (IDN-13)
_DB_LOSS_LIMIT = 3

# (status code, parsed JSON body or None). Raises OSError when there is no answer at all.
Transport = Callable[[str, str, Dict[str, str], Optional[Dict[str, Any]]], Tuple[int, Optional[Any]]]


class StarterConfigError(ValueError):
    """The starter's configuration is unusable. The message names the variable, never its value."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: following one would resend the API key, and the files' paths, to a host the D7 check never saw."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def urllib_transport(method: str, url: str, headers: Dict[str, str], body: Optional[Dict[str, Any]]) -> Tuple[int, Optional[Any]]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method, headers={**headers, "Content-Type": "application/json"})
    try:
        with _OPENER.open(request, timeout=_HTTP_TIMEOUT_SECONDS) as response:  # noqa: S310 -- scheme checked in load_config
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read()
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, None


def exception_key(run_id: Any) -> str:
    return f"{EXCEPTION_KEY_PREFIX}{run_id}"


def _stage(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    cleaned = value.strip().lower().replace("-", "_").replace(" ", "_")
    return cleaned[:64] or None


class PipelineRunStarter:
    def __init__(
        self,
        data_access,
        base_url: str,
        api_key: str,
        references: Dict[str, str],
        vcf_root: Path | str,
        fastq_root: Optional[Path | str] = None,
        transport: Transport = urllib_transport,
        scanner_factory: Optional[Callable[[Any, Path], Any]] = None,
        max_stall_hours: float = DEFAULT_MAX_STALL_HOURS,
    ):
        self.data_access = data_access
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.references = dict(references)
        self.vcf_root = Path(vcf_root)
        self.fastq_root = None if fastq_root is None else Path(fastq_root)
        self.transport = transport
        self.max_stall_hours = float(max_stall_hours)
        self._scanner = None
        if self.fastq_root is not None:
            if scanner_factory is None:
                from clinical.ingestion import FastqScanner

                scanner_factory = FastqScanner
            self._scanner = scanner_factory(data_access, self.fastq_root)
        self._stop = threading.Event()
        self.exit_code = 0
        self.heartbeat = None
        self._system_sessions: dict = {}

    def request_stop(self) -> None:
        self._stop.set()

    def run_loop(self, poll_interval: int = 60) -> None:
        logger.info("Starting pipeline-run starter loop")
        lost = 0
        while not self._stop.is_set():
            if not self.data_access.ping():
                lost += 1
                logger.error(f"Clinical database unreachable ({lost}/{_DB_LOSS_LIMIT})")
                if lost >= _DB_LOSS_LIMIT:
                    self.exit_code = 1
                    break
                self._stop.wait(poll_interval)
                continue
            lost = 0
            if self.heartbeat is not None:
                self.heartbeat()
            try:
                self.run_once()
            except Exception as exc:  # one bad pass is logged; the loop goes on
                logger.exception(f"Starter pass failed: {type(exc).__name__}")
            self._stop.wait(poll_interval)
        logger.info("Pipeline-run starter stopped")

    def _session(self, org_id):
        cached = self._system_sessions.get(org_id)
        if cached is None or time.monotonic() - cached[1] >= _SYSTEM_SESSION_REUSE_SECONDS:
            session = self.data_access._create_system_session(org_id)
            self._system_sessions[org_id] = (session, time.monotonic())
            return session
        return cached[0]

    def run_once(self) -> Dict[str, int]:
        """One pass over every active organisation. Returns counts, for logs and tests."""
        counts = {"scanned": 0, "started": 0, "running": 0, "completed": 0, "failed": 0, "cancelled": 0, "retry": 0}
        for org_id in self.data_access.list_active_organisation_ids():
            try:
                session = self._session(org_id)
                if self._scanner is not None:
                    try:
                        result = self._scanner.scan_org(session)
                        counts["scanned"] += len(getattr(result, "ingested", []) or [])
                    except Exception as exc:  # a bad sweep never stops the runs already asked for
                        logger.error(f"Organisation {org_id}: FASTQ scan failed ({type(exc).__name__})")
                for run in self.data_access.claim_due_pipeline_runs(session):
                    counts[self._start(session, run)] += 1
                after = None
                for _ in range(_FOLLOW_MAX_PAGES):
                    page = self.data_access.list_running_pipeline_runs(
                        session, limit=_FOLLOW_PAGE, after=after, stalled_after_seconds=int(self.max_stall_hours * 3600)
                    )
                    for run in page:
                        counts[self._follow(session, org_id, run)] += 1
                    if len(page) < _FOLLOW_PAGE:
                        break
                    after = page[-1]["cursor"]
            except Exception as exc:
                logger.error(f"Organisation {org_id}: starter pass failed ({type(exc).__name__})")
        return counts

    # ── talking to the pipeline ──────────────────────────────────────────────

    def _call(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Tuple[Optional[int], Optional[Any]]:
        try:
            return self.transport(method, f"{self.base_url}{path}", {"X-API-Key": self.api_key}, body)
        except OSError:
            return None, None

    def _record(self, session, run_id, outcome, **kwargs) -> bool:
        changed = self.data_access.record_pipeline_run_outcome(session, run_id, outcome, **kwargs)
        if not changed:
            logger.info(f"Pipeline run {run_id}: {outcome} not recorded (its status changed meanwhile)")
        return changed

    def _start(self, session, run: Dict[str, Any]) -> str:
        run_id = run["run_id"]
        reference = self.references.get(run["assembly"])
        if not reference:
            self._record(session, run_id, "failed", error_code="pipeline_reference_missing")
            self._exception(session, run, f"No {run['assembly']} reference genome is configured for the pipeline.")
            return "failed"
        body = {
            "fastq_r1_path": run["r1_path"],
            "fastq_r2_path": run["r2_path"],
            "reference_fasta_path": reference,
            "sample_id": run["pipeline_sample_ref"],
        }
        status, answer = self._call("POST", "/api/v1/pipeline/start", body)
        if status is None:
            self._record(session, run_id, "retry", error_code="pipeline_unreachable")
            return "retry"
        if status in (200, 202) and isinstance(answer, dict) and isinstance(answer.get("run_id"), str) and answer["run_id"]:
            self._record(session, run_id, "started", pipeline_run_ref=answer["run_id"][:128])
            return "started"
        if status in (400, 404, 422):
            self._record(session, run_id, "failed", error_code=f"pipeline_refused_{status}")
            self._exception(session, run, f"The pipeline refused to start on these sequencing files (HTTP {status}).")
            return "failed"
        if status in (401, 403):
            logger.error(f"Pipeline run {run_id}: the pipeline refused the API key (HTTP {status})")
            self._record(session, run_id, "retry", error_code="pipeline_key_refused")
            return "retry"
        self._record(session, run_id, "retry", error_code=f"pipeline_http_{status}" if 100 <= status <= 599 else "pipeline_bad_answer")
        return "retry"

    def _follow(self, session, org_id, run: Dict[str, Any]) -> str:
        run_id, ref = run["run_id"], run["pipeline_run_ref"]
        quoted = urllib.parse.quote(str(ref), safe="")
        if not run["active"]:
            # Policy C: the consent was withdrawn (or the order cancelled) while the pipeline ran. Stop it, then cancel ours. A stop
            # that fails is logged; the run is cancelled all the same, so nothing it produces is ever handed on.
            stop_status, _ = self._call("DELETE", f"/api/v1/pipeline/{quoted}")
            if stop_status not in (200, 404):
                logger.error(f"Pipeline run {run_id}: the pipeline did not confirm the stop ({stop_status})")
            reason = run["inactive_reason"] or "consent_withdrawn"
            if self._record(session, run_id, "cancelled", error_code=reason):
                message = (
                    "The patient's consent was withdrawn while the pipeline ran; it was stopped and nothing was sent on."
                    if reason == "consent_withdrawn"
                    else "The order was cancelled while the pipeline ran; it was stopped and nothing was sent on."
                )
                self._exception(session, run, message, reason_code=reason)
            return "cancelled"
        status, answer = self._call("GET", f"/api/v1/pipeline/{quoted}/status")
        if status == 404:
            self._record(session, run_id, "failed", error_code="pipeline_run_lost")
            self._exception(session, run, "The pipeline no longer knows this run.")
            return "failed"
        if status != 200 or not isinstance(answer, dict):
            if run.get("stalled"):
                return self._stop_stalled(session, run, quoted, "the pipeline has not answered")
            return "running"  # no answer this pass; asked again next pass
        state = answer.get("status")
        if state in ("pending", "running"):
            pct = answer.get("progress_pct")
            moved = self.data_access.record_pipeline_run_progress(session, run_id, _stage(answer.get("stage")), pct)
            if run.get("stalled") and not moved:
                return self._stop_stalled(session, run, quoted, "the pipeline reports no new stage or progress")
            return "running"
        if answer.get("qc_passed") is False:
            # The pipeline's own QC failed the FASTQ files although the lab's QC passed them: nothing is interpreted until a person
            # has looked at both. A run the QC stage stopped lands here too (status failed).
            self._record(session, run_id, "failed", error_code="pipeline_qc_failed")
            self._exception(session, run, _qc_message(answer.get("qc_failures")), reason_code="pipeline_qc_failed")
            return "failed"
        if state == "completed":
            return self._complete(session, org_id, run, answer.get("vcf_path"))
        code = "pipeline_run_cancelled" if state == "cancelled" else "pipeline_run_failed"
        self._record(session, run_id, "failed", error_code=code)
        self._exception(session, run, "The pipeline run did not finish." if state == "cancelled" else "The pipeline run failed.")
        return "failed"

    def _stop_stalled(self, session, run: Dict[str, Any], quoted: str, why: str) -> str:
        """A run that has not moved for max_stall_hours: stop it on the pipeline (best effort) and fail ours, so the sample can be
        started again instead of showing "Running" for ever."""
        run_id = run["run_id"]
        stop_status, _ = self._call("DELETE", f"/api/v1/pipeline/{quoted}")
        if stop_status not in (200, 404):
            logger.error(f"Pipeline run {run_id}: the pipeline did not confirm the stop of a hung run ({stop_status})")
        if self._record(session, run_id, "failed", error_code="pipeline_no_progress"):
            hours = f"{self.max_stall_hours:g}"
            self._exception(
                session,
                run,
                f"The pipeline run made no progress for {hours} hours ({why}); it was stopped. Start the analysis again once the "
                "pipeline is healthy.",
                reason_code="pipeline_no_progress",
            )
        return "failed"

    def _complete(self, session, org_id, run: Dict[str, Any], source: Any) -> str:
        run_id = run["run_id"]
        if not isinstance(source, str) or not source.startswith("/") or not os.path.isfile(source):
            self._record(session, run_id, "failed", error_code="pipeline_no_vcf")
            self._exception(session, run, "The pipeline finished but its VCF could not be found.")
            return "failed"
        target_dir = self.vcf_root / str(org_id) / "pipeline" / str(run_id)
        target = target_dir / VCF_NAME
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            partial = target_dir / (VCF_NAME + ".partial")
            shutil.copyfile(source, partial)
            os.replace(partial, target)
        except OSError as exc:
            logger.error(f"Pipeline run {run_id}: the VCF could not be copied ({type(exc).__name__})")
            self._record(session, run_id, "failed", error_code="pipeline_vcf_copy_failed")
            self._exception(session, run, "The pipeline's VCF could not be put in the approved VCF directory.")
            return "failed"
        done = self.data_access.complete_pipeline_run(session, run_id, str(target))
        if done is None:
            return "running"  # ended by someone else meanwhile
        if done["status"] == "completed":
            logger.info(f"Pipeline run {run_id}: completed; analysis request {done['analysis_request_id']} recorded")
            return "completed"
        if done["status"] == "cancelled":
            self._exception(
                session,
                run,
                "The patient's consent was withdrawn before the result could be sent on; nothing was sent.",
                reason_code=done["error_code"],
            )
            return "cancelled"
        self._exception(session, run, "The pipeline finished, but an analysis request for this sample is already active.")
        return "failed"

    def _exception(self, session, run: Dict[str, Any], message: str, reason_code: str = "pipeline_run_failed") -> None:
        from .failure_exceptions import record_failure_exception

        try:
            record_failure_exception(
                self.data_access,
                session,
                submission_id=exception_key(run["run_id"]),
                order_id=str(run["order_id"]),
                reason_code=reason_code,
                error_message=message,
            )
        except Exception as exc:  # the run is already recorded; the exception is best effort and logged
            logger.error(f"Pipeline run {run['run_id']}: clinical exception not recorded ({type(exc).__name__})")


def _qc_message(failures: Any) -> str:
    checks = [str(f)[:120] for f in failures if isinstance(f, str) and f.strip()][:10] if isinstance(failures, list) else []
    message = "The pipeline's own quality check failed the sequencing files, although the lab's QC passed the sample"
    return message + (": " + "; ".join(checks) + "." if checks else ".") + " Nothing was sent on for interpretation."


def _require_geper_host(base_url: str, geper_hosts: Optional[str]) -> None:
    import ipaddress

    host = (urllib.parse.urlparse(base_url).hostname or "").lower().rstrip(".")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None:
        if address.is_loopback or (address.is_private and not address.is_unspecified and not address.is_link_local):
            return
    elif host in {h.strip().lower().rstrip(".") for h in (geper_hosts or "").split(",") if h.strip()}:
        return
    raise StarterConfigError(
        f"{DATA_CLASS_ENV}=patient sends real patient data, which go only to GEPER's own pipeline service: {API_URL_ENV} must be a "
        f"loopback or private-network address, or a host listed in {GEPER_HOSTS_ENV}"
    )


def load_config(environ=None) -> Dict[str, Any]:
    """The starter's settings, or StarterConfigError naming the variable (never its value)."""
    from clinical import secret_files

    env = os.environ if environ is None else environ
    data_class = env.get(DATA_CLASS_ENV) or ""
    if data_class not in DATA_CLASSES:
        raise StarterConfigError(f"{DATA_CLASS_ENV} must be 'synthetic' or 'patient'")
    raw = (env.get(API_URL_ENV) or "").strip()
    if not raw:
        raise StarterConfigError(f"{API_URL_ENV} is not set")
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("https", "http") or not parsed.netloc or parsed.query or parsed.fragment:
        raise StarterConfigError(f"{API_URL_ENV} must be an https URL with no query or fragment")
    allow_http = (env.get(ALLOW_HTTP_ENV) or "").strip().lower() in {"1", "true", "yes", "on"}
    if parsed.scheme == "http" and not allow_http:
        raise StarterConfigError(f"{API_URL_ENV} is http; set {ALLOW_HTTP_ENV}=1 only for a local stack")
    if data_class == "patient":
        _require_geper_host(raw, env.get(GEPER_HOSTS_ENV))
    try:
        key = (secret_files.read(API_KEY_ENV, env) or "").strip()
    except secret_files.SecretFileError as exc:
        raise StarterConfigError(str(exc)) from None
    if not key:
        raise StarterConfigError(f"{API_KEY_ENV} is not set")
    references = {}
    for assembly, name in REFERENCE_ENVS.items():
        value = (env.get(name) or "").strip()
        if value:
            if not value.startswith("/"):
                raise StarterConfigError(f"{name} must be an absolute path")
            references[assembly] = value
    if not references:
        raise StarterConfigError(f"set {REFERENCE_ENVS['GRCh38']} (or {REFERENCE_ENVS['GRCh37']}) to the reference FASTA")
    vcf_root = (env.get(VCF_ROOT_ENV) or "").strip()
    if not vcf_root or not os.path.isdir(vcf_root):
        raise StarterConfigError(f"{VCF_ROOT_ENV} must name an existing directory")
    fastq_root = (env.get(FASTQ_ROOT_ENV) or "").strip() or None
    if fastq_root is not None and not os.path.isdir(fastq_root):
        raise StarterConfigError(f"{FASTQ_ROOT_ENV} must name an existing directory")
    stall_raw = (env.get(MAX_STALL_ENV) or "").strip()
    try:
        max_stall_hours = float(stall_raw) if stall_raw else DEFAULT_MAX_STALL_HOURS
    except ValueError:
        raise StarterConfigError(f"{MAX_STALL_ENV} must be a number of hours") from None
    if not (1 <= max_stall_hours <= 24 * 14):
        raise StarterConfigError(f"{MAX_STALL_ENV} must be between 1 and 336 hours")
    return {
        "base_url": raw.rstrip("/"),
        "api_key": key,
        "references": references,
        "vcf_root": vcf_root,
        "fastq_root": fastq_root,
        "max_stall_hours": max_stall_hours,
    }


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    from .service_health import CLINICAL_CONNECT_KWARGS, heartbeat_path, install_stop_handlers, load_secret_files, start_watchdog

    try:
        config = load_config()
    except StarterConfigError as exc:
        sys.stderr.write(f"ERROR: refusing to start (pipeline_run_starter) -- {exc}\n")
        sys.exit(1)
    problems = load_secret_files()
    for code, message in problems:
        sys.stderr.write(f"ERROR: refusing to start (pipeline_run_starter) -- {code}: {message}\n")
    if problems:
        sys.exit(1)

    from clinical import tenancy

    dsn = tenancy.dsn_for("worker")
    if not dsn:
        sys.stderr.write(f"ERROR: refusing to start -- {tenancy.dsn_env_name('worker')} is not set.\n")
        sys.exit(1)
    try:
        import psycopg

        from clinical.data_access import DataAccess

        connection = psycopg.connect(dsn, autocommit=False, **CLINICAL_CONNECT_KWARGS)
        data_access = DataAccess(connection, tenant_mode=tenancy.data_access_mode("worker"))
    except Exception as exc:
        sys.stderr.write(f"ERROR: refusing to start -- initialization failed: {type(exc).__name__}\n")
        sys.exit(1)

    starter = PipelineRunStarter(data_access, **config)
    beat_file = heartbeat_path("pipeline_run_starter")

    def beat() -> None:
        try:
            beat_file.write_text(repr(time.time()), encoding="utf-8")
        except OSError:
            pass

    starter.heartbeat = beat
    start_watchdog("pipeline_run_starter")
    install_stop_handlers(starter)
    starter.run_loop(poll_interval=int(os.getenv("PIPELINE_STARTER_POLL_INTERVAL", "60")))
    if starter.exit_code:
        sys.exit(starter.exit_code)


if __name__ == "__main__":
    main()
