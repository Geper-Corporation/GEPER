"""
clinical/audit_anchor_service.py
────────────────────────────────
TAMPER-EVIDENT AUDIT LOG, part 3 of 3: the sealing and publishing SERVICE, its configuration and its command line.
(Part 1: clinical/audit_anchor.py -- canonical forms and the independent verifier. Part 2: clinical/audit_anchor_signing.py.)

ONE CYCLE (`run_cycle`), under the database role `clinical_audit_anchor` (EXECUTE on six functions, no access to any audit row):
  1. SEAL     call `audit_anchor_seal` until it reports nothing more (or the store/signer is down: sealing continues regardless, because a
              sealed batch is only a row in the ledger; its publication is what is retried). A 'busy' answer (an INSERT into audit_log is
              in flight) is retried briefly and then reported, never skipped.
  2. PUBLISH  for each batch with no receipt for this store, in order: build the anchor document, SIGN it, and write it to the external
              store with a retention lock, reading it back by version id. Then record the receipt. IDEMPOTENT: if an object for this seq
              already exists (a crash between the write and the receipt), a valid matching one is ADOPTED and a differing one is a
              CONFLICT -- an immutable-store write is never retried over an existing key.
  3. REPORT   facts for lag and backlog alarms (`evaluate_health`); every failure is also written to the append-only event table.

NOTHING IS SILENTLY DISCARDED. A failed publish leaves the batch pending (it has no receipt), records an event, and makes `run_cycle` return a
non-empty `failures` list so the process exits non-zero; the next cycle publishes it. Sealing never depends on the store being up, so an
outage delays ANCHORING but never loses or skips an audit row: the rows are still in audit_log, still covered by the next sealed range.

CONFIGURATION is by environment variable, and NEVER holds a secret: the file signer takes a PATH to a mounted key file, the KMS signer an
identifier. A key given as a literal value in the environment is refused. The object store needs explicit settings with no defaults and,
by default, refuses GOVERNANCE-mode retention (it is bypassable by anyone with the bypass permission).

    CLINICAL_AUDIT_ANCHOR_DSN                      the connection string for role clinical_audit_anchor        (sealer)
    CLINICAL_AUDIT_VERIFIER_DSN                    the connection string for role clinical_audit_verifier      (verifier)
    CLINICAL_AUDIT_ANCHOR_DEPLOYMENT_ID            a stable name for this deployment (part of every object key)
    CLINICAL_AUDIT_ANCHOR_STORE=s3                 CLINICAL_AUDIT_ANCHOR_S3_BUCKET   CLINICAL_AUDIT_ANCHOR_S3_REGION
    CLINICAL_AUDIT_ANCHOR_LOCK_MODE=COMPLIANCE     CLINICAL_AUDIT_ANCHOR_RETENTION_DAYS
    CLINICAL_AUDIT_ANCHOR_SIGNER=kms|file          kms: CLINICAL_AUDIT_ANCHOR_KMS_KEY_ID + CLINICAL_AUDIT_ANCHOR_KEY_ID
                                                   file: CLINICAL_AUDIT_ANCHOR_SIGNING_KEY_FILE + CLINICAL_AUDIT_ANCHOR_KEY_ID
    CLINICAL_AUDIT_ANCHOR_MAX_LAG_SECONDS          alarm when the oldest unanchored audit row is older than this        (default 900)
    CLINICAL_AUDIT_ANCHOR_MAX_UNPUBLISHED_SECONDS  alarm when a sealed batch has waited this long for publication       (default 1800)

    python -m clinical.audit_anchor_service run-once | run-loop --interval 60 | monitor | verify --trust FILE [--max-lag S] | reattest --from-seq N | keygen --private P --public Q
    exit codes: 0 ok · 1 operational failure (retry) · 2 TAMPERING DETECTED · 3 anchors missing or late · 4 configuration error
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as _dt
import json
import logging
import os
import sys
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from . import artifact_store
from . import audit_anchor as core
from . import audit_anchor_signing as signing

log = logging.getLogger("clinical.audit_anchor")

ENV = "CLINICAL_AUDIT_ANCHOR_"
FORBIDDEN_SECRET_ENVS = (ENV + "SIGNING_KEY", ENV + "PRIVATE_KEY", ENV + "SIGNING_KEY_PEM", ENV + "SECRET")
EXIT_OK, EXIT_OPERATIONAL, EXIT_TAMPER, EXIT_MISSING, EXIT_CONFIG = 0, 1, 2, 3, 4


class AnchorConfigurationError(RuntimeError):
    pass


class AnchorConflict(RuntimeError):
    """An object already stored under a batch's key does not match that batch. Never retried, never overwritten."""


@dataclasses.dataclass(frozen=True)
class AnchorSettings:
    deployment_id: str
    store: Any
    retention_days: int
    max_lag_seconds: int = 900
    max_unpublished_seconds: int = 1800
    seal_batch_rows: int = 50000
    seal_busy_retries: int = 5
    seal_busy_wait_seconds: float = 0.2
    publish_attempts: int = 3
    publish_backoff_seconds: float = 1.0


def _int(env: Mapping[str, str], name: str, default: Optional[int] = None) -> int:
    raw = (env.get(name) or "").strip()
    if not raw:
        if default is None:
            raise AnchorConfigurationError(f"{name} is required (no default)")
        return default
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value <= 0:
        raise AnchorConfigurationError(f"{name} must be a positive whole number")
    return value


def reject_secret_environment(env: Mapping[str, str]) -> None:
    present = [n for n in FORBIDDEN_SECRET_ENVS if (env.get(n) or "").strip()]
    present += [n for n, v in env.items() if n.startswith(("CLINICAL_AUDIT_ANCHOR_", "CLINICAL_AUDIT_VERIFIER_")) and n not in present and "PRIVATE KEY" in (v or "")]
    if present:
        raise AnchorConfigurationError(
            "a signing secret must never be passed through the environment (" + ", ".join(present) + "): mount a key file and name its PATH, or use KMS"
        )


def store_from_environment(env: Optional[Mapping[str, str]] = None) -> Any:
    env = os.environ if env is None else env
    kind = (env.get(ENV + "STORE") or "").strip().lower()
    if kind != "s3":
        raise AnchorConfigurationError(f"{ENV}STORE must be 's3' (the only supported provider); it is {kind!r}")
    bucket = (env.get(ENV + "S3_BUCKET") or "").strip()
    mode = (env.get(ENV + "LOCK_MODE") or "").strip().upper()
    if not bucket or mode not in artifact_store.LOCK_MODES:
        raise AnchorConfigurationError(f"{ENV}S3_BUCKET and {ENV}LOCK_MODE (one of {artifact_store.LOCK_MODES}) are required, with no default")
    if mode == "GOVERNANCE" and (env.get(ENV + "ACCEPT_GOVERNANCE_MODE") or "").strip() != "1":
        raise AnchorConfigurationError(
            "GOVERNANCE-mode retention can be bypassed by any principal holding s3:BypassGovernanceRetention, so it is not accepted for audit anchors; "
            f"use COMPLIANCE, or set {ENV}ACCEPT_GOVERNANCE_MODE=1 to accept the weaker guarantee knowingly"
        )
    ambient = artifact_store.ambient_endpoint_problem(env)
    if ambient:
        raise AnchorConfigurationError(ambient)
    if (env.get(ENV + "S3_TEST_ENDPOINT_URL") or "").strip():
        # the anchor service has no emulator path at all: an emulated endpoint is injected by tests as a ready-made store object, never selected by configuration
        raise AnchorConfigurationError(f"{ENV}S3_TEST_ENDPOINT_URL is not supported: the anchor service never talks to an emulated endpoint; unset it")
    region = (env.get(ENV + "S3_REGION") or "").strip() or None
    store = artifact_store.S3ObjectStore(bucket=bucket, lock_mode=mode, prefix="", region=region)
    return store


def signer_from_environment(env: Optional[Mapping[str, str]] = None) -> signing.Signer:
    env = os.environ if env is None else env
    reject_secret_environment(env)
    kind = (env.get(ENV + "SIGNER") or "").strip().lower()
    key_id = (env.get(ENV + "KEY_ID") or "").strip()
    if not key_id:
        raise AnchorConfigurationError(f"{ENV}KEY_ID is required (it names the key in the trust registry)")
    try:
        if kind == "kms":
            kms_id = (env.get(ENV + "KMS_KEY_ID") or "").strip()
            if not kms_id:
                raise AnchorConfigurationError(f"{ENV}KMS_KEY_ID is required for the kms signer")
            return signing.KmsSigner(key_id, kms_id, region=(env.get(ENV + "S3_REGION") or "").strip() or None)
        if kind == "file":
            path = (env.get(ENV + "SIGNING_KEY_FILE") or "").strip()
            if not path:
                raise AnchorConfigurationError(f"{ENV}SIGNING_KEY_FILE (a path) is required for the file signer")
            return signing.Ed25519FileSigner(key_id, path)
    except signing.SigningError as exc:
        raise AnchorConfigurationError(str(exc)) from exc
    raise AnchorConfigurationError(f"{ENV}SIGNER must be 'kms' or 'file'")


def settings_from_environment(env: Optional[Mapping[str, str]] = None) -> AnchorSettings:
    env = os.environ if env is None else env
    deployment = (env.get(ENV + "DEPLOYMENT_ID") or "").strip()
    if not deployment or not all(c.isalnum() or c in "-_." for c in deployment) or len(deployment) > 100:
        raise AnchorConfigurationError(f"{ENV}DEPLOYMENT_ID is required: 1 to 100 characters from letters, digits, '-', '_' and '.'")
    return AnchorSettings(
        deployment_id=deployment,
        store=store_from_environment(env),
        retention_days=_int(env, ENV + "RETENTION_DAYS"),
        max_lag_seconds=_int(env, ENV + "MAX_LAG_SECONDS", 900),
        max_unpublished_seconds=_int(env, ENV + "MAX_UNPUBLISHED_SECONDS", 1800),
    )


def configuration_problem(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """For a readiness probe: why the anchoring configuration is unusable, or None. Touches no network."""
    env = os.environ if env is None else env
    try:
        settings_from_environment(env)
        reject_secret_environment(env)
        kind = (env.get(ENV + "SIGNER") or "").strip().lower()
        if kind not in ("kms", "file"):
            raise AnchorConfigurationError(f"{ENV}SIGNER must be 'kms' or 'file'")
    except AnchorConfigurationError as exc:
        return str(exc)
    return None


# ─────────────────────────────────────────────────────────────────────────────
# database calls (the six functions; nothing else)
# ─────────────────────────────────────────────────────────────────────────────

_BATCH_COLS = "seq, after_log_id, first_log_id, last_log_id, row_count, range_digest, prev_batch_digest, batch_digest, sealed_at"


def record_event(conn: Any, seq: Optional[int], kind: str, detail: Mapping[str, Any]) -> None:
    from psycopg.types.json import Jsonb

    with conn.cursor() as cur:
        cur.execute("SELECT public.audit_anchor_record_event(%s, %s, %s)", (seq, kind, Jsonb(dict(detail))))


def seal_all(conn: Any, settings: AnchorSettings, sleep: Callable[[float], None] = time.sleep) -> Dict[str, Any]:
    """Seal until nothing is left to seal. Returns {'sealed': n, 'busy': bool}."""
    sealed = 0
    busy_tries = 0
    while True:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM public.audit_anchor_seal(%s)", (settings.seal_batch_rows,))
            row = cur.fetchone()
        status = row[0]
        if status == "sealed":
            sealed += 1
            busy_tries = 0
            continue
        if status == "busy":
            busy_tries += 1
            if busy_tries > settings.seal_busy_retries:
                record_event(conn, None, "seal_busy", {"tries": busy_tries})
                return {"sealed": sealed, "busy": True}
            sleep(settings.seal_busy_wait_seconds * busy_tries)
            continue
        return {"sealed": sealed, "busy": False}  # 'nothing' or 'locked' (another sealer is working)


def pending_batches(conn: Any, store_id: str) -> List[core.Batch]:
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM public.audit_anchor_pending(%s)", (store_id,))
        return [core.Batch.from_row(r) for r in cur.fetchall()]


def _signature_problem(parsed: Any, signer: Optional[signing.Signer], registry: Optional[signing.TrustRegistry]) -> Optional[str]:
    """Why an object found in the store cannot be adopted as ours, or None when its signature is confirmed (GAP-3). FAIL CLOSED: with
    neither a registry nor a signer able to check its own key, an existing object is NOT adopted -- recording a receipt for a signature
    nobody checked would make the ledger vouch for it."""
    if registry is not None:
        return core.verify_anchor_signature(parsed, registry)
    body = parsed.body
    verify_own = getattr(signer, "verify_own", None)
    if signer is None or verify_own is None:
        return "signature_unchecked: no trust registry and the signer cannot check its own signatures"
    if body["key_id"] != signer.key_id or body["algorithm"] != signer.algorithm:
        return f"signature_unchecked: the object names key {body['key_id']!r}, not this service's key, and no trust registry was given"
    if not verify_own(core.signing_message(body), parsed.signature):
        return "signature_invalid: the stored signature does not verify under this service's key"
    return None


def _matching_existing(
    store: Any, key: str, batch: core.Batch, deployment_id: str, registry: Optional[signing.TrustRegistry], signer: Optional[signing.Signer] = None
) -> Dict[str, Any]:
    """Versions already stored under `key`: ({'adopt': (version_id, data) | None, 'conflict': [version ids]})."""
    adopt = None
    conflict: List[str] = []
    for k, version_id, _size in store.list_versions(key):
        if k != key:
            continue
        data = store.read(key, version_id)
        try:
            parsed = core.parse_envelope(data, key, version_id)
        except core.MalformedAnchor:
            conflict.append(version_id)
            continue
        b = parsed.body
        same = (
            b["deployment_id"] == deployment_id and b["seq"] == batch.seq and b["after_log_id"] == batch.after_log_id
            and b["first_log_id"] == batch.first_log_id and b["last_log_id"] == batch.last_log_id and b["row_count"] == batch.row_count
            and b["range_digest"] == batch.range_digest and b["prev_batch_digest"] == batch.prev_batch_digest
            and b["batch_digest"] == batch.batch_digest and b["sealed_at_us"] == batch.sealed_at_us
        )
        if not same or _signature_problem(parsed, signer, registry):
            conflict.append(version_id)
        elif adopt is None:
            adopt = (version_id, data, parsed)
    return {"adopt": adopt, "conflict": conflict}


def publish_batch(
    conn: Any,
    batch: core.Batch,
    settings: AnchorSettings,
    signer: signing.Signer,
    now: Callable[[], _dt.datetime] = lambda: _dt.datetime.now(_dt.timezone.utc),
    registry: Optional[signing.TrustRegistry] = None,
) -> str:
    """Publish one batch. Returns 'published' or 'adopted'. Raises on any failure (the batch stays pending)."""
    store = settings.store
    key = core.object_key(settings.deployment_id, batch.seq)
    if batch.recomputed_digest() != batch.batch_digest:
        raise RuntimeError(f"batch {batch.seq}: the ledger row does not hash to its own batch_digest; refusing to sign it")
    existing = _matching_existing(store, key, batch, settings.deployment_id, registry, signer)
    if existing["conflict"]:
        record_event(conn, batch.seq, "publish_conflict", {"key": key, "versions": existing["conflict"][:10]})
        raise AnchorConflict(f"batch {batch.seq}: {key} already holds {len(existing['conflict'])} object version(s) that do not match this batch; refusing to write")
    if existing["adopt"] is not None:
        version_id, data, parsed = existing["adopt"]
        with conn.cursor() as cur:
            cur.execute(
                "SELECT public.audit_anchor_record_receipt(%s, %s, %s, %s, %s, %s)",
                (batch.seq, store.store_id, key, version_id, parsed.raw_sha256, parsed.body["key_id"]),
            )
        record_event(conn, batch.seq, "publish_adopted", {"key": key, "version_id": version_id})
        return "adopted"
    body = core.anchor_body(batch, settings.deployment_id, signer.key_id, signer.algorithm, now())
    envelope = core.build_envelope(body, signer.sign(core.signing_message(body)))
    retain_until = now() + _dt.timedelta(days=settings.retention_days)
    stored = artifact_store.verified_put(store, key, envelope, retain_until)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT public.audit_anchor_record_receipt(%s, %s, %s, %s, %s, %s)",
            (batch.seq, store.store_id, stored.key, stored.version_id, stored.sha256, signer.key_id),
        )
    return "published"


def publish_pending(
    conn: Any, settings: AnchorSettings, signer: signing.Signer, sleep: Callable[[float], None] = time.sleep, registry: Optional[signing.TrustRegistry] = None
) -> Dict[str, Any]:
    """Publish every pending batch in order, retrying each with back-off; stop at the first one that will not publish (order matters
    for the verifier's hole detection) and say so. Returns {'published': n, 'adopted': n, 'failures': [...]}."""
    result: Dict[str, Any] = {"published": 0, "adopted": 0, "failures": []}
    for batch in pending_batches(conn, settings.store.store_id):
        last_error: Optional[Exception] = None
        for attempt in range(1, settings.publish_attempts + 1):
            try:
                outcome = publish_batch(conn, batch, settings, signer, registry=registry)
                result["adopted" if outcome == "adopted" else "published"] += 1
                last_error = None
                break
            except Exception as exc:  # noqa: BLE001 - recorded below, then retried or reported
                last_error = exc
                log.warning("audit anchor %s: publish attempt %d/%d failed: %s", batch.seq, attempt, settings.publish_attempts, type(exc).__name__)
                if isinstance(exc, AnchorConflict):
                    break  # a conflict is not retried
                if attempt < settings.publish_attempts:
                    sleep(settings.publish_backoff_seconds * (2 ** (attempt - 1)))
        if last_error is not None:
            kind = "store_unreachable" if isinstance(last_error, artifact_store.ArtifactStoreUnavailable) else "publish_failed"
            try:
                record_event(conn, batch.seq, kind, {"error": type(last_error).__name__, "attempts": settings.publish_attempts})
            except Exception:  # noqa: BLE001 - the failure is still returned and logged; never swallowed
                log.exception("audit anchor %s: could not record the failure event", batch.seq)
            result["failures"].append({"seq": batch.seq, "error": type(last_error).__name__, "detail": str(last_error)[:300]})
            break
    return result


@dataclasses.dataclass(frozen=True)
class Alert:
    kind: str
    detail: str


def evaluate_health(status: Mapping[str, Any], settings: AnchorSettings) -> List[Alert]:
    """Pure: alarms from `audit_anchor_status()` facts."""
    alerts: List[Alert] = []
    now = status["db_now"]
    if status["last_sealed_log_id"] and (status["max_log_id"] is None or status["max_log_id"] < status["last_sealed_log_id"]):
        alerts.append(Alert("table_behind_anchor", f"the highest audit id {status['max_log_id']} is below the sealed {status['last_sealed_log_id']}"))
    if status["oldest_unanchored_at"] is not None:
        age = (now - status["oldest_unanchored_at"]).total_seconds()
        if age > settings.max_lag_seconds:
            alerts.append(Alert("anchor_lag", f"{status['unanchored_rows']} audit rows are unanchored; the oldest is {int(age)} s old (limit {settings.max_lag_seconds} s)"))
    if status["oldest_unpublished_at"] is not None:
        age = (now - status["oldest_unpublished_at"]).total_seconds()
        if age > settings.max_unpublished_seconds:
            alerts.append(Alert("publish_backlog", f"{status['unpublished_batches']} sealed batches are unpublished; the oldest has waited {int(age)} s (limit {settings.max_unpublished_seconds} s)"))
    return alerts


def read_status(conn: Any) -> Dict[str, Any]:
    with conn.cursor() as cur:
        cur.execute("SELECT * FROM public.audit_anchor_status()")
        cols = [d.name for d in cur.description]
        return dict(zip(cols, cur.fetchone()))


def late_row_findings(conn: Any, batches: int = 5) -> List[Dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute("SELECT seq, expected_rows, actual_rows, digest_matches FROM public.audit_anchor_recent_check(%s)", (batches,))
        return [
            {"seq": r[0], "expected_rows": r[1], "actual_rows": r[2], "digest_matches": r[3]}
            for r in cur.fetchall()
            if r[1] != r[2] or not r[3]
        ]


def run_cycle(conn: Any, settings: AnchorSettings, signer: signing.Signer, sleep: Callable[[float], None] = time.sleep) -> Dict[str, Any]:
    """One seal-publish-check cycle on an AUTOCOMMIT connection as role clinical_audit_anchor. Never raises for a store or signer failure:
    it returns them in `failures` so the caller exits non-zero, and the batches stay pending for the next cycle."""
    sealed = seal_all(conn, settings, sleep)
    published = publish_pending(conn, settings, signer, sleep)
    status = read_status(conn)
    alerts = evaluate_health(status, settings)
    for late in late_row_findings(conn):
        alerts.append(Alert("late_rows_detected", f"batch {late['seq']}: sealed {late['expected_rows']} rows, now {late['actual_rows']}; digest {'matches' if late['digest_matches'] else 'DIFFERS'}"))
    for alert in alerts:
        try:
            record_event(conn, None, alert.kind, {"detail": alert.detail})
        except Exception:  # noqa: BLE001
            log.exception("audit anchor: could not record alert %s", alert.kind)
        log.error("AUDIT ANCHOR ALERT %s: %s", alert.kind, alert.detail)
    return {
        "sealed": sealed["sealed"], "seal_busy": sealed["busy"], "published": published["published"], "adopted": published["adopted"],
        "failures": published["failures"], "alerts": [dataclasses.asdict(a) for a in alerts], "status": {k: (str(v) if v is not None else None) for k, v in status.items()},
    }


def cycle_exit_code(result: Mapping[str, Any]) -> int:
    if any(a["kind"] in ("late_rows_detected", "table_behind_anchor") for a in result["alerts"]):
        return EXIT_TAMPER
    if result["failures"] or result["seal_busy"]:
        return EXIT_OPERATIONAL
    if result["alerts"]:
        return EXIT_MISSING
    return EXIT_OK


def reattest(conn: Any, settings: AnchorSettings, signer: signing.Signer, from_seq: int, registry: Optional[signing.TrustRegistry] = None) -> int:
    """After a key REVOCATION: write a second anchor for every batch with seq >= from_seq under the NEW key. It is a NEW VERSION of the same
    object key (the store is versioned and locked, so the old version stays); the verifier accepts the version that verifies under a
    trusted key and reports a conflict if the two disagree about content. Returns how many were written."""
    count = 0
    if from_seq < 1:
        raise ValueError("--from-seq must be 1 or greater")
    with conn.cursor() as cur:
        cur.execute(f"SELECT {_BATCH_COLS} FROM public.audit_anchor_batches WHERE seq >= %s ORDER BY seq", (from_seq,))
        batches = [core.Batch.from_row(r) for r in cur.fetchall()]
    # GAP-1: the same refusal publish_batch makes, applied to EVERY batch before ANY is signed, so a doctored ledger row is never given a
    # fresh signature and a refusal leaves the store untouched (a partial re-attestation would be harder to reason about than none).
    for batch in batches:
        if batch.recomputed_digest() != batch.batch_digest:
            try:
                record_event(conn, batch.seq, "publish_failed", {"error": "ledger_row_digest_mismatch", "during": "reattest"})
            except Exception:  # noqa: BLE001 - the refusal below is what matters
                log.exception("audit anchor %s: could not record the refused re-attestation", batch.seq)
            raise RuntimeError(f"batch {batch.seq}: the ledger row does not hash to its own batch_digest; refusing to re-sign it")
    for batch in batches:
        key = core.object_key(settings.deployment_id, batch.seq)  # the verifier requires this key
        body = core.anchor_body(batch, settings.deployment_id, signer.key_id, signer.algorithm, _dt.datetime.now(_dt.timezone.utc))
        envelope = core.build_envelope(body, signer.sign(core.signing_message(body)))
        artifact_store.verified_put(settings.store, key, envelope, _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(days=settings.retention_days))
        record_event(conn, batch.seq, "publish_adopted", {"reattested_by": signer.key_id})
        count += 1
    return count


# ─────────────────────────────────────────────────────────────────────────────
# command line
# ─────────────────────────────────────────────────────────────────────────────


def run_loop(
    settings: AnchorSettings,
    signer: signing.Signer,
    interval: int,
    max_consecutive_failures: int = 10,
    connect: Optional[Callable[[], Any]] = None,
    sleep: Optional[Callable[[float], None]] = None,
    stop: Optional[Callable[[], bool]] = None,
    first_connection: Any = None,
) -> int:
    """The daemon loop (GAP-2). A database error in one cycle (a dropped connection, a failover, a restart) is logged, the connection is
    discarded, and the next cycle reconnects after `interval` seconds -- the loop no longer dies on the first one. After
    `max_consecutive_failures` cycles in a row the process exits EXIT_OPERATIONAL so a supervisor restarts it and the failure is visible
    (0 means never give up). A `stop()` that returns True (SIGTERM) ends the loop after the current cycle and returns the worst exit code
    seen. Store and signer failures are not caught here: run_cycle already returns them in `failures`. Anything else is a bug and propagates."""
    import psycopg

    connect = connect or (lambda: _connect("CLINICAL_AUDIT_ANCHOR_DSN"))
    sleep = sleep or time.sleep
    stop = stop or (lambda: False)
    worst = EXIT_OK
    failures_in_a_row = 0
    conn = first_connection
    try:
        while not stop():
            try:
                if conn is None:
                    conn = connect()
                result = run_cycle(conn, settings, signer)
                print(json.dumps(result, default=str), flush=True)
                worst = max(worst, cycle_exit_code(result))
                failures_in_a_row = 0
            except (psycopg.Error, OSError) as exc:
                failures_in_a_row += 1
                worst = max(worst, EXIT_OPERATIONAL)
                log.error("audit anchor: cycle failed (%s), %d in a row", type(exc).__name__, failures_in_a_row)
                try:
                    if conn is not None:
                        conn.close()
                except Exception:  # noqa: BLE001 - the connection is already unusable
                    pass
                conn = None
                if max_consecutive_failures and failures_in_a_row >= max_consecutive_failures:
                    log.error("audit anchor: giving up after %d consecutive failed cycles", failures_in_a_row)
                    return EXIT_OPERATIONAL
            if stop():
                break
            sleep(interval)
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:  # noqa: BLE001
            pass
    return worst


def _connect(dsn_env: str):
    import psycopg

    dsn = (os.environ.get(dsn_env) or "").strip()
    if not dsn:
        raise AnchorConfigurationError(f"{dsn_env} is required")
    return psycopg.connect(dsn, autocommit=True)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m clinical.audit_anchor_service", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run-once")
    loop = sub.add_parser("run-loop")
    loop.add_argument("--interval", type=int, default=60)
    loop.add_argument("--max-consecutive-failures", type=int, default=10, help="exit non-zero after this many cycles in a row end in a database error (0 = never)")
    sub.add_parser("monitor")
    ver = sub.add_parser("verify")
    ver.add_argument("--trust", required=True, help="the trust registry file (public keys), pinned outside the database")
    ver.add_argument("--max-lag", type=int, default=None, help="seconds; default CLINICAL_AUDIT_ANCHOR_MAX_LAG_SECONDS (900)")
    rea = sub.add_parser("reattest", help="after a key revocation: re-sign every batch from --from-seq with the CURRENT key (a new object version)")
    rea.add_argument("--from-seq", type=int, required=True)
    kg = sub.add_parser("keygen")
    kg.add_argument("--private", required=True)
    kg.add_argument("--public", required=True)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        if args.command == "keygen":
            print("public key fingerprint (sha256):", signing.generate_ed25519_keypair(args.private, args.public))
            return EXIT_OK
        if args.command == "verify":
            settings = settings_from_environment()
            registry = signing.TrustRegistry.from_file(args.trust)
            with _connect("CLINICAL_AUDIT_VERIFIER_DSN") as conn:
                report = core.verify(conn, settings.store, registry, settings.deployment_id, args.max_lag if args.max_lag is not None else settings.max_lag_seconds)
            print(json.dumps(report.as_dict(), indent=2, default=str))
            return report.exit_code
        settings = settings_from_environment()
        if args.command == "run-loop":
            import signal

            stopping = {"now": False}

            def _request_stop(_signum, _frame):  # SIGTERM / SIGINT: finish the current cycle, then exit with the worst code seen
                stopping["now"] = True

            signal.signal(signal.SIGTERM, _request_stop)
            signal.signal(signal.SIGINT, _request_stop)
            return run_loop(settings, signer_from_environment(), args.interval, args.max_consecutive_failures, stop=lambda: stopping["now"])
        with _connect("CLINICAL_AUDIT_ANCHOR_DSN") as conn:
            if args.command == "monitor":
                status = read_status(conn)
                alerts = evaluate_health(status, settings) + [Alert("late_rows_detected", json.dumps(x)) for x in late_row_findings(conn)]
                print(json.dumps({"status": {k: str(v) for k, v in status.items()}, "alerts": [dataclasses.asdict(a) for a in alerts]}, indent=2))
                return EXIT_OK if not alerts else EXIT_MISSING
            signer = signer_from_environment()
            if args.command == "reattest":
                print(json.dumps({"reattested": reattest(conn, settings, signer, args.from_seq)}))
                return EXIT_OK
            if args.command == "run-once":
                result = run_cycle(conn, settings, signer)
                print(json.dumps(result, indent=2, default=str))
                return cycle_exit_code(result)
            raise AssertionError(f"unhandled command {args.command}")  # pragma: no cover - argparse restricts the choices
    except AnchorConfigurationError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    except signing.SigningError as exc:
        print(f"signing error: {exc}", file=sys.stderr)
        return EXIT_CONFIG


if __name__ == "__main__":
    sys.exit(main())
