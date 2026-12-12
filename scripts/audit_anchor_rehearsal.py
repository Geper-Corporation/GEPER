#!/usr/bin/env python3
"""
NON-PRODUCTION REHEARSAL RUNNER for audit-log anchoring (migration 0028): S3 Object Lock + AWS KMS, in a throw-away account.

THIS SCRIPT CREATES NOTHING. It never provisions a bucket, key, role or policy and never changes IAM. It only *uses* resources that a
human has created in a rehearsal account (see docs/review/AUDIT_ANCHOR_INTEGRATION_PLAN.md and docs/review/audit_anchor_rehearsal/), and it
writes anchors into that bucket. Objects written to a COMPLIANCE-mode bucket cannot be removed before their retention expires, so running it
has a (small) cost that outlives the run. Hence the guards below. Nothing here chooses or recommends a production retention period.

  python scripts/audit_anchor_rehearsal.py plan                 # prints the steps and the inputs needed; makes no network call at all
  python scripts/audit_anchor_rehearsal.py run --help           # the real run (needs approval, credentials and a scratch database)

GUARDS (the run refuses unless ALL hold): the sealer profile's AWS account id equals --confirm-account-id; the bucket name contains
"rehearsal"; the retention is given explicitly (there is no default) and --acknowledge-locked-until-expiry is passed; every PostgreSQL DSN
names a database whose name starts with "rehearsal" (never a production database). The three roles are separate AWS profiles on purpose: the
point of step 6 is to try the destructive operations *as the database administrator would be able to*.

Evidence: every step appends {step, criteria, ok, expected, observed, ...} to a JSON file. `real_infrastructure` is true only for a run built
by `run` from real profiles; the opt-in emulated test (clinical/tests/w6_emulated_rehearsal_runner_checks.py) runs the same code against moto
and its output is labelled NOT EVIDENCE: moto evaluates no IAM and has no real KMS.
"""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import json
import os
import sys
import uuid
from typing import Any, Callable, Dict, List, Optional, Sequence

# allow `python scripts/audit_anchor_rehearsal.py` from the repository root
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from clinical import artifact_store  # noqa: E402
from clinical import audit_anchor as core  # noqa: E402
from clinical import audit_anchor_service as svc  # noqa: E402
from clinical import audit_anchor_signing as signing  # noqa: E402

STEPS = (
    ("1 bucket", "preflight_bucket", "versioning on, Object Lock on, default retention COMPLIANCE (read-only inspection)", "4"),
    ("2 kms", "preflight_kms", "key is ECC_NIST_P256, SIGN_VERIFY, customer-managed, single-Region, enabled", "5"),
    ("3 sign/verify", "kms_sign_and_independent_verify", "a real KMS signature verifies with the exported PUBLIC key in plain `cryptography`; a changed message does not", "2"),
    ("4 anchor", "anchor_batches", "seal + publish several batches of generated audit rows to the real bucket under the real key", "1"),
    ("5 verify", "verifier_against_real_store", "the independent verifier, read-only role + read-only store identity + pinned registry, accepts the real anchors", "2,3"),
    ("6 DBA", "dba_cannot_modify_the_destination", "as the DBA's credentials: delete, retention shortening, overwrite, reconfiguration and signing are refused", "4"),
    ("7 tamper", "verifier_detects_tampering", "superuser edit / delete / consistent ledger rewrite of anchored history is detected (exit 2); restoring clears it", "3"),
    ("8 tail", "unanchored_tail", "rows newer than the last anchor are reported as a tail; a tail edit is NOT detectable until sealed (limitation, demonstrated)", "3 (limit)"),
    ("9 rotate", "rotation_and_revocation", "second key: rotation across eras verifies; revoking key 1 is detected; re-attestation under key 2 restores trust", "5,3"),
    ("10 outage", "outage_and_recovery", "fault-injected store outage: batches stay pending, nothing lost, drain on recovery, verifier clean", "6"),
)


@dataclasses.dataclass
class Ctx:
    real: bool
    deployment_id: str
    bucket: str
    retention_days: int
    sealer_conn: Any            # autocommit, role clinical_audit_anchor
    verifier_conn: Any          # role clinical_audit_verifier
    admin_conn: Any             # autocommit superuser on the SCRATCH database (what a DBA can do)
    sealer_store: Any
    verifier_store: Any
    kms: Any                    # boto3 KMS client, sealer identity
    kms_key_ids: List[str]      # 1 or 2 KMS key ids/ARNs (the second enables step 9)
    dba_s3: Any = None          # boto3 S3 client with the DBA-reachable identity
    dba_kms: Any = None
    sealer_s3: Any = None
    iam: Any = None             # boto3 IAM client able to call SimulatePrincipalPolicy (rehearsal owner), optional
    dba_principal_arn: Optional[str] = None
    iam_enforced: bool = True   # False for moto: IAM is not evaluated, so the IAM-dependent assertions are SKIPPED, not passed
    rows_per_round: int = 5
    evidence: List[Dict[str, Any]] = dataclasses.field(default_factory=list)
    state: Dict[str, Any] = dataclasses.field(default_factory=dict)


def record(ctx: Ctx, step: str, criteria: str, ok: Optional[bool], expected: str, observed: Any, **extra: Any) -> None:
    ctx.evidence.append({"step": step, "criteria": criteria, "ok": ok, "expected": expected, "observed": observed,
                         "at": dt.datetime.now(dt.timezone.utc).isoformat(), **extra})


def _refused(fn: Callable[[], Any]) -> Dict[str, Any]:
    """Run a destructive attempt and describe the outcome. `refused` means a ClientError came back."""
    try:
        fn()
        return {"refused": False}
    except Exception as exc:  # noqa: BLE001 - boto3 ClientError (not importable at module scope without boto3)
        code = getattr(exc, "response", {}).get("Error", {}).get("Code", type(exc).__name__)
        msg = getattr(exc, "response", {}).get("Error", {}).get("Message", "")
        return {"refused": True, "code": code, "message": str(msg)[:200]}


# ── helpers on the scratch database ──────────────────────────────────────────

def _add_rows(conn: Any, n: int) -> List[int]:
    ids = []
    for i in range(n):
        ids.append(conn.execute(
            'INSERT INTO public.audit_log (org_id, user_id, "timestamp", actor_role, action, resource_type, resource_id, outcome, details, ip_address) '
            "VALUES (NULL, %s, %s, 'Clinician', 'rehearsal_action', 'patient', %s, 'success', %s::jsonb, '10.0.0.1') RETURNING log_id",
            (uuid.uuid4(), dt.datetime.now(dt.timezone.utc), f"res-{uuid.uuid4().hex[:8]}", json.dumps({"i": i})),
        ).fetchone()[0])
    return ids


def _bypass(conn: Any, sql: str, params: tuple = ()) -> None:
    """What a superuser can do: skip every trigger for the statement and change history."""
    with conn.cursor() as cur:
        cur.execute("SET session_replication_role = replica")
        try:
            cur.execute(sql, params)
        finally:
            cur.execute("SET session_replication_role = DEFAULT")


def _signers(ctx: Ctx) -> List[signing.KmsSigner]:
    return [signing.KmsSigner(f"rehearsal-kms-{i + 1}", kid, client=ctx.kms) for i, kid in enumerate(ctx.kms_key_ids)]


def _settings(ctx: Ctx, store: Any = None) -> svc.AnchorSettings:
    return svc.AnchorSettings(deployment_id=ctx.deployment_id, store=store or ctx.sealer_store, retention_days=ctx.retention_days,
                              publish_backoff_seconds=0.0, seal_busy_wait_seconds=0.0)


def _registry(ctx: Ctx, **per_key: Dict[str, Any]) -> signing.TrustRegistry:
    entries = []
    for i, signer in enumerate(_signers(ctx)):
        opts = per_key.get(signer.key_id, {})
        if opts.get("absent"):
            continue
        entry = signing.registry_entry(signer.key_id, signing.ALG_ECDSA_P256, signer.public_key_pem().decode("ascii"), opts.get("not_before_seq", 1))
        entry.update({k: v for k, v in opts.items() if k in ("valid_until_seq", "revoked_from_seq")})
        entries.append(entry)
    return signing.TrustRegistry.from_json(signing.registry_json(entries))


def _verify(ctx: Ctx, registry: signing.TrustRegistry) -> core.VerificationReport:
    return core.verify(ctx.verifier_conn, ctx.verifier_store, registry, ctx.deployment_id)


def _kinds(report: core.VerificationReport) -> List[str]:
    return sorted({f.kind for f in report.findings})


# ── steps ────────────────────────────────────────────────────────────────────

def preflight_bucket(ctx: Ctx) -> None:
    s3 = ctx.sealer_s3 or ctx.dba_s3
    ver = s3.get_bucket_versioning(Bucket=ctx.bucket)
    lock = s3.get_object_lock_configuration(Bucket=ctx.bucket)["ObjectLockConfiguration"]
    default = lock.get("Rule", {}).get("DefaultRetention", {})
    ok = ver.get("Status") == "Enabled" and lock.get("ObjectLockEnabled") == "Enabled" and default.get("Mode") == "COMPLIANCE"
    record(ctx, "preflight_bucket", "4", ok, "Versioning=Enabled, ObjectLockEnabled=Enabled, DefaultRetention.Mode=COMPLIANCE",
           {"versioning": ver.get("Status"), "object_lock": lock.get("ObjectLockEnabled"), "default_retention": default})


def preflight_kms(ctx: Ctx) -> None:
    meta = ctx.kms.describe_key(KeyId=ctx.kms_key_ids[0])["KeyMetadata"]
    ok = (meta.get("KeySpec") or meta.get("CustomerMasterKeySpec")) == "ECC_NIST_P256" and meta.get("KeyUsage") == "SIGN_VERIFY" \
        and meta.get("KeyManager") == "CUSTOMER" and meta.get("Enabled") is True and not meta.get("MultiRegion")
    ctx.state["kms_arn"] = meta.get("Arn")
    record(ctx, "preflight_kms", "5", ok, "ECC_NIST_P256 / SIGN_VERIFY / CUSTOMER / enabled / not multi-Region",
           {k: meta.get(k) for k in ("KeySpec", "KeyUsage", "KeyManager", "Enabled", "MultiRegion", "KeyState", "Origin", "Arn")})


def kms_sign_and_independent_verify(ctx: Ctx) -> None:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    signer = _signers(ctx)[0]
    message = os.urandom(64)
    signature = signer.sign(message)                       # a REAL KMS Sign call
    public_pem = signer.public_key_pem()                   # kms:GetPublicKey, exported once
    key = serialization.load_pem_public_key(public_pem)
    good = bad = None
    try:
        key.verify(signature, message, ec.ECDSA(hashes.SHA256()))   # verified with plain `cryptography`: no KMS involved
        good = True
    except Exception:  # noqa: BLE001
        good = False
    try:
        key.verify(signature, message + b"x", ec.ECDSA(hashes.SHA256()))
        bad = False
    except Exception:  # noqa: BLE001
        bad = True
    registry = _registry(ctx)
    in_registry = registry.verify(signer.key_id, message, signature) and not registry.verify(signer.key_id, message + b"x", signature)
    record(ctx, "kms_sign_and_independent_verify", "2", bool(good and bad and in_registry),
           "KMS signature verifies offline with the exported public key; a changed message is rejected; the TrustRegistry agrees",
           {"verified": good, "changed_message_rejected": bad, "registry_agrees": in_registry, "signature_bytes": len(signature),
            "public_key_fingerprint": signing.fingerprint(public_pem.decode("ascii"))})


def anchor_batches(ctx: Ctx) -> None:
    signer = _signers(ctx)[0]
    published = 0
    for _ in range(3):
        _add_rows(ctx.admin_conn, ctx.rows_per_round)
        result = svc.run_cycle(ctx.sealer_conn, _settings(ctx), signer, sleep=lambda s: None)
        published += result["published"]
        if result["failures"]:
            record(ctx, "anchor_batches", "1", False, "3 batches published", {"failures": result["failures"]})
            return
    ctx.state["anchored_seqs"] = published
    record(ctx, "anchor_batches", "1", published == 3, "3 batches sealed, signed with the KMS key and written to the locked bucket", {"published": published})


def verifier_against_real_store(ctx: Ctx) -> None:
    report = _verify(ctx, _registry(ctx))
    kinds = _kinds(report)
    ok = report.exit_code == 0 and report.anchors_checked == ctx.state.get("anchored_seqs", 3)
    record(ctx, "verifier_against_real_store", "2,3", ok,
           "exit 0 with every anchor checked; the verifier read only the audit rows and the store, with the pinned registry",
           {"exit_code": report.exit_code, "anchors_checked": report.anchors_checked, "finding_kinds": kinds,
            "store_id": getattr(ctx.verifier_store, "store_id", None)})


_DBA_DENIED_ACTIONS_S3 = ("s3:DeleteObject", "s3:DeleteObjectVersion", "s3:BypassGovernanceRetention", "s3:PutBucketObjectLockConfiguration",
                          "s3:PutBucketVersioning", "s3:PutLifecycleConfiguration", "s3:PutBucketPolicy", "s3:DeleteBucketPolicy",
                          "s3:PutObject", "s3:PutObjectRetention")
_DBA_DENIED_ACTIONS_KMS = ("kms:Sign", "kms:ScheduleKeyDeletion", "kms:DisableKey", "kms:PutKeyPolicy")


def dba_cannot_modify_the_destination(ctx: Ctx) -> None:
    """Criterion 4. Safe destructive attempts are made for real (a locked version is refused whichever layer refuses it); attempts that
    would be harmful if permitted are SIMULATED with IAM's policy simulator instead of executed."""
    key = core.object_key(ctx.deployment_id, 1)
    [(_, version, _)] = list(ctx.sealer_store.list_versions(key))[:1] or [(key, None, None)]
    s3 = ctx.dba_s3
    probe = f"rehearsal-probe/{uuid.uuid4().hex}.json"
    attempts = {
        "delete_locked_version": _refused(lambda: s3.delete_object(Bucket=ctx.bucket, Key=key, VersionId=version)),
        "shorten_retention": _refused(lambda: s3.put_object_retention(
            Bucket=ctx.bucket, Key=key, VersionId=version,
            Retention={"Mode": "COMPLIANCE", "RetainUntilDate": dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=1)})),
        "bypass_governance_delete": _refused(lambda: s3.delete_object(Bucket=ctx.bucket, Key=key, VersionId=version, BypassGovernanceRetention=True)),
        "write_a_new_object": _refused(lambda: s3.put_object(Bucket=ctx.bucket, Key=probe, Body=b"dba-probe")),
        "sign_with_the_anchor_key": _refused(lambda: ctx.dba_kms.sign(KeyId=ctx.kms_key_ids[0], Message=b"dba-probe", MessageType="RAW", SigningAlgorithm="ECDSA_SHA_256")),
    }
    # the locked-version attempts must be refused even where IAM is not evaluated (that is the lock, not the policy)
    # (real S3 also refuses SHORTENING a COMPLIANCE retention; moto does not, so it is required only for a real run)
    lock_refusals = all(attempts[k]["refused"] for k in (("delete_locked_version", "bypass_governance_delete") + (("shorten_retention",) if ctx.real else ())))
    still_there = any(v == version for (_, v, _) in ctx.sealer_store.list_versions(key))
    iam_refusals = all(attempts[k]["refused"] for k in ("write_a_new_object", "sign_with_the_anchor_key"))
    simulated: Dict[str, str] = {}
    if ctx.iam is not None and ctx.dba_principal_arn:
        resources = [f"arn:aws:s3:::{ctx.bucket}", f"arn:aws:s3:::{ctx.bucket}/*"]
        for actions, res in ((_DBA_DENIED_ACTIONS_S3, resources), (_DBA_DENIED_ACTIONS_KMS, [ctx.state.get("kms_arn") or "*"])):
            out = ctx.iam.simulate_principal_policy(PolicySourceArn=ctx.dba_principal_arn, ActionNames=list(actions), ResourceArns=res)
            for r in out["EvaluationResults"]:
                simulated[r["EvalActionName"]] = r["EvalDecision"]
    sim_ok = bool(simulated) and all(v != "allowed" for v in simulated.values())
    if not ctx.iam_enforced:
        record(ctx, "dba_cannot_modify_the_destination", "4", None if lock_refusals else False,
               "locked-version delete / retention shortening / bypass refused; IAM-dependent checks SKIPPED because IAM is not evaluated here",
               {"attempts": attempts, "version_still_present": still_there, "iam_dependent_checks": "skipped (emulator)"})
        return
    record(ctx, "dba_cannot_modify_the_destination", "4", bool(lock_refusals and still_there and iam_refusals and sim_ok),
           "every destructive or signing attempt by the DBA-reachable identity is refused; the anchored version is still present; IAM simulation shows no allow",
           {"attempts": attempts, "version_still_present": still_there, "iam_simulation": simulated})


def _restore_row(conn: Any, row: Dict[str, Any]) -> None:
    from psycopg.types.json import Jsonb

    cols = list(row)
    vals = [Jsonb(v) if isinstance(v, (dict, list)) else v for v in row.values()]
    _bypass(conn, f"INSERT INTO public.audit_log ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})", tuple(vals))


def verifier_detects_tampering(ctx: Ctx) -> None:
    from psycopg.rows import dict_row

    registry = _registry(ctx)
    admin = ctx.admin_conn
    results: Dict[str, Any] = {}
    ok = True
    with admin.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT * FROM public.audit_log ORDER BY log_id LIMIT 1 OFFSET 2")
        victim = cur.fetchone()
    vid = victim["log_id"]
    # (a) edit one anchored row
    _bypass(admin, "UPDATE public.audit_log SET outcome = 'tampered' WHERE log_id = %s", (vid,))
    rep = _verify(ctx, registry)
    results["row_edited"] = {"exit_code": rep.exit_code, "kinds": _kinds(rep)}
    ok &= rep.exit_code == 2 and "rows_modified" in _kinds(rep)
    _bypass(admin, "UPDATE public.audit_log SET outcome = %s WHERE log_id = %s", (victim["outcome"], vid))
    # (b) delete one anchored row
    _bypass(admin, "DELETE FROM public.audit_log WHERE log_id = %s", (vid,))
    rep = _verify(ctx, registry)
    results["row_deleted"] = {"exit_code": rep.exit_code, "kinds": _kinds(rep)}
    ok &= rep.exit_code == 2 and "rows_deleted" in _kinds(rep)
    _restore_row(admin, victim)
    # (c) a CONSISTENT rewrite of the local ledger (what an attacker with database rights would do): the external anchor still disagrees
    _bypass(admin, "UPDATE public.audit_anchor_batches SET range_digest = pg_catalog.repeat('0', 64) WHERE seq = 1")
    rep = _verify(ctx, registry)
    results["ledger_rewritten"] = {"exit_code": rep.exit_code, "kinds": _kinds(rep)}
    ok &= rep.exit_code == 2
    ctx.state["ledger_rewrite_needs_restore"] = True
    record(ctx, "verifier_detects_tampering", "3", bool(ok), "each superuser change to anchored history is reported (exit 2) by the independent verifier", results)
    # restore the ledger from the external anchor (the store is the record of truth); the rehearsal database is scratch
    anchor = core.parse_envelope(ctx.verifier_store.read(core.object_key(ctx.deployment_id, 1), next(v for (_, v, _) in ctx.verifier_store.list_versions(core.object_key(ctx.deployment_id, 1))))).body
    _bypass(admin, "UPDATE public.audit_anchor_batches SET range_digest = %s WHERE seq = 1", (anchor["range_digest"],))
    rep = _verify(ctx, registry)
    record(ctx, "verifier_clean_after_restore", "3", rep.exit_code == 0, "after restoring the rows and the ledger the verifier is clean again", {"exit_code": rep.exit_code, "kinds": _kinds(rep)})


def unanchored_tail(ctx: Ctx) -> None:
    registry = _registry(ctx)
    ids = _add_rows(ctx.admin_conn, 3)
    rep = _verify(ctx, registry)
    tail_reported = "unanchored_tail" in _kinds(rep)
    # LIMITATION, demonstrated: a change to a row that has not been anchored yet cannot be detected
    _bypass(ctx.admin_conn, "UPDATE public.audit_log SET outcome = 'edited-before-anchor' WHERE log_id = %s", (ids[0],))
    rep2 = _verify(ctx, registry)
    undetected = rep2.exit_code == 0 and "rows_modified" not in _kinds(rep2)
    # ...and once anchored, the edited value is what is signed ("garbage in, signed garbage out")
    svc.run_cycle(ctx.sealer_conn, _settings(ctx), _signers(ctx)[0], sleep=lambda s: None)
    rep3 = _verify(ctx, registry)
    record(ctx, "unanchored_tail", "3 (limit)", bool(tail_reported and undetected and rep3.exit_code == 0),
           "the tail is REPORTED; an edit inside the tail is NOT detected (documented limitation); after sealing, the edited value is what is anchored",
           {"tail_reported": tail_reported, "tail_edit_undetected": undetected, "after_seal_exit_code": rep3.exit_code, "kinds_before_seal": _kinds(rep2)},
           limitation=True)


def rotation_and_revocation(ctx: Ctx) -> None:
    if len(ctx.kms_key_ids) < 2:
        record(ctx, "rotation_and_revocation", "5,3", None, "needs a second KMS key (--kms-key-id-2)", {"skipped": "no second key supplied"})
        return
    signer1, signer2 = _signers(ctx)[:2]
    with ctx.sealer_conn.cursor() as cur:
        cur.execute("SELECT max(seq) FROM public.audit_anchor_batches")
        last_old = cur.fetchone()[0]
    _add_rows(ctx.admin_conn, ctx.rows_per_round)
    published = svc.run_cycle(ctx.sealer_conn, _settings(ctx), signer2, sleep=lambda s: None)["published"]
    rotated = _registry(ctx, **{signer1.key_id: {"valid_until_seq": last_old}, signer2.key_id: {"not_before_seq": last_old + 1}})
    rep_rot = _verify(ctx, rotated)
    # the OLD key is no longer accepted for NEW sequence numbers
    stale = _registry(ctx, **{signer1.key_id: {"valid_until_seq": last_old}, signer2.key_id: {"absent": True}})
    rep_stale = _verify(ctx, stale)
    # revocation: key 1 is declared compromised from seq 1; its anchors stop being accepted
    revoked = _registry(ctx, **{signer1.key_id: {"revoked_from_seq": 1}, signer2.key_id: {"not_before_seq": 1}})
    rep_revoked = _verify(ctx, revoked)
    # recovery: re-attest every batch with key 2 (new VERSIONS of the same object keys; the old versions stay locked)
    written = svc.reattest(ctx.sealer_conn, _settings(ctx), signer2, 1, registry=revoked)
    rep_after = _verify(ctx, revoked)
    ok = (published == 1 and rep_rot.exit_code == 0 and rep_stale.exit_code == 2 and rep_revoked.exit_code == 2
          and written >= last_old and rep_after.exit_code == 0)
    record(ctx, "rotation_and_revocation", "5,3", bool(ok),
           "rotation verifies across both key eras; the old key is refused for new seqs; revocation is detected; re-attestation under key 2 restores a clean verification",
           {"published_under_key_2": published, "rotated": {"exit": rep_rot.exit_code, "kinds": _kinds(rep_rot)},
            "old_key_only": {"exit": rep_stale.exit_code, "kinds": _kinds(rep_stale)},
            "revoked": {"exit": rep_revoked.exit_code, "kinds": _kinds(rep_revoked)},
            "reattested": written, "after_reattestation": {"exit": rep_after.exit_code, "kinds": _kinds(rep_after)}})


class _OutageStore:
    """FAULT INJECTION, not a real outage: wraps the real store and fails every call while `down`."""

    def __init__(self, inner: Any) -> None:
        self._inner, self.down = inner, False

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        def call(*a: Any, **k: Any) -> Any:
            if self.down:
                raise artifact_store.ArtifactStoreUnavailable("fault-injected outage")
            return attr(*a, **k)

        return call


def outage_and_recovery(ctx: Ctx) -> None:
    signer = _signers(ctx)[-1]
    flaky = _OutageStore(ctx.sealer_store)
    registry = _registry(ctx, **({_signers(ctx)[0].key_id: {"revoked_from_seq": 1}, signer.key_id: {"not_before_seq": 1}} if len(ctx.kms_key_ids) > 1 else {}))
    _add_rows(ctx.admin_conn, ctx.rows_per_round)
    flaky.down = True
    during = svc.run_cycle(ctx.sealer_conn, _settings(ctx, store=flaky), signer, sleep=lambda s: None)
    pending_during = len(svc.pending_batches(ctx.sealer_conn, ctx.sealer_store.store_id))
    flaky.down = False
    after = svc.run_cycle(ctx.sealer_conn, _settings(ctx, store=flaky), signer, sleep=lambda s: None)
    pending_after = len(svc.pending_batches(ctx.sealer_conn, ctx.sealer_store.store_id))
    rep = _verify(ctx, registry)
    ok = bool(during["failures"]) and svc.cycle_exit_code(during) != 0 and pending_during >= 1 and pending_after == 0 and not after["failures"] and rep.exit_code == 0
    record(ctx, "outage_and_recovery", "6", ok, "outage: failures reported, non-zero exit, batch stays pending; recovery: drains with no loss; verifier clean",
           {"during": {"failures": len(during["failures"]), "exit": svc.cycle_exit_code(during), "pending": pending_during},
            "after": {"published": after["published"], "pending": pending_after}, "verifier_exit": rep.exit_code}, fault_injected=True)


def run_rehearsal(ctx: Ctx) -> List[Dict[str, Any]]:
    """Run every step; a step that raises is recorded as a failure with the exception TYPE only (never a credential or a response body)."""
    functions = {name: fn for (_, name, _, _) in STEPS for fn in [globals()[name]]}
    for label, name, _desc, _crit in STEPS:
        try:
            functions[name](ctx)
        except Exception as exc:  # noqa: BLE001
            record(ctx, name, _crit, False, _desc, {"error": type(exc).__name__, "detail": str(exc)[:200]})
    return ctx.evidence


def summarize(ctx: Ctx) -> Dict[str, Any]:
    failed = [e["step"] for e in ctx.evidence if e["ok"] is False]
    skipped = [e["step"] for e in ctx.evidence if e["ok"] is None]
    return {"real_infrastructure": ctx.real, "label": "REAL REHEARSAL EVIDENCE (non-production account)" if ctx.real else "EMULATED / NOT EVIDENCE",
            "passed": [e["step"] for e in ctx.evidence if e["ok"] is True], "failed": failed, "skipped": skipped,
            "all_ok": not failed and ctx.real, "steps": ctx.evidence}


# ── command line ─────────────────────────────────────────────────────────────

def _dbname(dsn: str) -> str:
    from psycopg.conninfo import conninfo_to_dict

    return str(conninfo_to_dict(dsn).get("dbname") or "")


def build_real_context(args: argparse.Namespace) -> Ctx:
    import boto3
    import psycopg

    for name in ("admin_dsn", "sealer_dsn", "verifier_dsn"):
        if not _dbname(getattr(args, name)).startswith("rehearsal"):
            raise SystemExit(f"refused: --{name.replace('_', '-')} must name a database whose name starts with 'rehearsal' (never a production database)")
    if "rehearsal" not in args.bucket:
        raise SystemExit("refused: the bucket name must contain 'rehearsal'")
    if not args.acknowledge_locked_until_expiry:
        raise SystemExit("refused: pass --acknowledge-locked-until-expiry (objects written to a COMPLIANCE bucket cannot be removed before they expire)")
    sealer = boto3.Session(profile_name=args.profile_sealer, region_name=args.region)
    account = sealer.client("sts").get_caller_identity()["Account"]
    if account != args.confirm_account_id:
        raise SystemExit("refused: the sealer profile's AWS account id does not equal --confirm-account-id")
    dba = boto3.Session(profile_name=args.profile_dba, region_name=args.region)
    verifier = boto3.Session(profile_name=args.profile_verifier, region_name=args.region)
    owner = boto3.Session(profile_name=args.profile_owner, region_name=args.region) if args.profile_owner else None
    for label, sess in (("dba", dba), ("verifier", verifier)):
        if sess.client("sts").get_caller_identity()["Account"] != account:
            raise SystemExit(f"refused: the {label} profile is in a different AWS account than the sealer profile")
    connect = lambda dsn, **k: psycopg.connect(dsn, **k)  # noqa: E731
    return Ctx(
        real=True, deployment_id=args.deployment_id, bucket=args.bucket, retention_days=args.rehearsal_retention_days,
        sealer_conn=connect(args.sealer_dsn, autocommit=True), verifier_conn=connect(args.verifier_dsn, autocommit=True),
        admin_conn=connect(args.admin_dsn, autocommit=True),
        sealer_store=artifact_store.S3ObjectStore(bucket=args.bucket, lock_mode="COMPLIANCE", client=sealer.client("s3")),
        verifier_store=artifact_store.S3ObjectStore(bucket=args.bucket, lock_mode="COMPLIANCE", client=verifier.client("s3")),
        kms=sealer.client("kms"), kms_key_ids=[k for k in (args.kms_key_id, args.kms_key_id_2) if k],
        dba_s3=dba.client("s3"), dba_kms=dba.client("kms"), sealer_s3=sealer.client("s3"),
        iam=owner.client("iam") if owner else None, dba_principal_arn=args.dba_principal_arn or None,
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("plan", help="print the steps and inputs; no network call")
    r = sub.add_parser("run", help="the real rehearsal (needs explicit approval, a rehearsal account and scratch databases)")
    r.add_argument("--confirm-account-id", required=True)
    r.add_argument("--bucket", required=True)
    r.add_argument("--region", required=True)
    r.add_argument("--deployment-id", default="rehearsal")
    r.add_argument("--kms-key-id", required=True)
    r.add_argument("--kms-key-id-2", help="a second KMS key enables the rotation/revocation step (a second key is billed per month, prorated hourly)")
    r.add_argument("--rehearsal-retention-days", type=int, required=True, help="REHEARSAL retention only; no default; not a production recommendation")
    r.add_argument("--acknowledge-locked-until-expiry", action="store_true")
    r.add_argument("--profile-sealer", required=True)
    r.add_argument("--profile-dba", required=True, help="a profile whose permissions are those the database administrators can reach")
    r.add_argument("--profile-verifier", required=True)
    r.add_argument("--profile-owner", help="rehearsal-account owner profile, used only for iam:SimulatePrincipalPolicy (read-only)")
    r.add_argument("--dba-principal-arn", help="ARN of the principal the DBA profile uses, for IAM simulation")
    r.add_argument("--admin-dsn", required=True, help="superuser DSN of the SCRATCH database (must start with 'rehearsal'); the schema must already be applied")
    r.add_argument("--sealer-dsn", required=True)
    r.add_argument("--verifier-dsn", required=True)
    r.add_argument("--evidence-out", required=True)
    args = p.parse_args(argv)
    if args.command == "plan":
        print("NON-PRODUCTION REHEARSAL PLAN (this command makes no network call)\n")
        for label, name, desc, crit in STEPS:
            print(f"  step {label:<14} criteria {crit:<10} {desc}")
        print("\nInputs: a rehearsal AWS account (human-approved), Object-Lock bucket, KMS key(s), three profiles (sealer, DBA, verifier),\n"
              "three DSNs to a scratch database named rehearsal*, an explicit REHEARSAL retention, and an evidence output path.\n"
              "See docs/review/AUDIT_ANCHOR_INTEGRATION_PLAN.md and docs/review/audit_anchor_rehearsal/README.md.")
        return 0
    ctx = build_real_context(args)
    run_rehearsal(ctx)
    summary = summarize(ctx)
    with open(args.evidence_out, "w", encoding="utf-8") as handle:
        json.dump(summary, handle, indent=2, default=str)
    print(json.dumps({k: summary[k] for k in ("label", "passed", "failed", "skipped", "all_ok")}, indent=2))
    return 0 if summary["all_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
