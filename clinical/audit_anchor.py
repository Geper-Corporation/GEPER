"""
clinical/audit_anchor.py
────────────────────────
TAMPER-EVIDENT AUDIT LOG, part 1 of 3: the canonical forms, the signed-anchor format and the INDEPENDENT VERIFIER.
(Part 2: clinical/audit_anchor_signing.py -- keys, signatures, the trust registry. Part 3: clinical/audit_anchor_service.py -- the
sealing/publishing service, configuration and command line. Design: docs/AUDIT_LOG_EXTERNAL_ANCHOR_DESIGN.md.)

WHAT AN ANCHOR IS. The database seals the audit rows into ordered, contiguous batches (migration 0028). For each batch this module builds
a small JSON document -- sequence number, the id range, the row count, a digest over the range, the previous batch's digest, the sealing
time, the deployment and the signing key id -- that is SIGNED with a key the database administrator does not hold and WRITTEN to storage
the database administrator cannot rewrite. The verifier below needs nothing from the database but the audit rows themselves.

THE VERIFIER DOES NOT TRUST POSTGRESQL'S FUNCTIONS. It reads raw columns, rebuilds the canonical form of every row in Python, hashes it
here, and compares with the signed copies. A superuser who redefines `audit_log_row_canonical()` or rewrites the ledger tables changes
nothing the verifier relies on: the only inputs it takes from the database are the audit rows it is asked to vouch for.

WHAT IT DETECTS (finding kinds, `TAMPER` / `MISSING` / `WARNING` below)
  * a row UPDATED, DELETED, INSERTED into a sealed range, or two rows' contents swapped (reordered)   -> rows_modified / rows_deleted / rows_inserted
  * a sealed range truncated away entirely (the table is shorter than the anchors say)                -> table_behind_anchor
  * an external anchor whose signature is wrong, whose key is unknown, retired or revoked for its seq -> signature_invalid / key_not_trusted
  * a forged or reordered chain, a hole in the sequence, a time that runs backwards                   -> chain_break / missing_anchor / time_regression
  * two different valid anchors for one seq (an attempted rewrite of the external record)             -> anchor_conflict
  * the database ledger disagreeing with the external record                                          -> ledger_mismatch / ledger_missing
  * anchors that stopped arriving while audit rows kept coming                                        -> anchor_lag (MISSING class)

WHAT IT CANNOT DETECT, STATED PLAINLY. (1) A row altered BEFORE the batch containing it was sealed. (2) Anything in the tail not yet
anchored (bounded by the anchor interval and reported as the lag). (3) A compromise of the signing key together with the external store.
(4) A malicious verifier host: whoever runs the verifier decides what it prints; the independence is that it runs under a principal the
database administrator does not control, against a trust registry pinned outside the database.
"""

from __future__ import annotations

import base64
import dataclasses
import datetime as _dt
import hashlib
import json
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import audit_anchor_signing as signing

ANCHOR_SCHEMA = "geper-audit-anchor/1"
ROW_TAG = "geper-audit-row/1"
ROW_TAG_V2 = "geper-audit-row/2"  # migration 0034: a row that carries a user_agent hashes with it; a row without one stays /1, byte for byte
BATCH_TAG = "geper-audit-batch/1"
ZERO_DIGEST = "0" * 64
KEY_PREFIX = "audit-anchors"

#: finding kinds, grouped by what the caller should do. TAMPER: evidence was altered or forged. MISSING: evidence is absent or late.
TAMPER = frozenset(
    {
        "rows_modified",
        "rows_deleted",
        "rows_inserted",
        "table_behind_anchor",
        "signature_invalid",
        "key_not_trusted",
        "chain_break",
        "time_regression",
        "anchor_conflict",
        "ledger_mismatch",
        "malformed_anchor",
        "store_not_immutable",
    }
)
MISSING = frozenset({"missing_anchor", "ledger_missing", "anchor_lag", "store_unreadable", "no_anchors"})
WARNING = frozenset({"unanchored_tail", "store_emulated", "governance_mode", "superseded_anchor"})

SELECT_ROWS_SQL = (
    'SELECT log_id::text AS id_text, org_id::text, user_id::text, "timestamp", actor_role, action, resource_type, resource_id, outcome, '
    "details::text, ip_address::text, user_agent FROM public.audit_log WHERE log_id > %s AND log_id <= %s ORDER BY public.audit_log.log_id"
)


# ─────────────────────────────────────────────────────────────────────────────
# canonical forms (must equal migration 0028's audit_log_row_canonical / audit_anchor_batch_digest byte for byte)
# ─────────────────────────────────────────────────────────────────────────────


def canon_field(value: Optional[str]) -> str:
    """Length-prefixed in UTF-8 bytes; NULL is '-'. No value can shift a field boundary."""
    if value is None:
        return "-"
    return f"{len(value.encode('utf-8'))}:{value}"


def format_timestamp(value: _dt.datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("an audit timestamp must carry a time zone")
    return value.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def canonical_row(
    log_id: str,
    org_id: Optional[str],
    user_id: Optional[str],
    timestamp: _dt.datetime,
    actor_role: Optional[str],
    action: Optional[str],
    resource_type: Optional[str],
    resource_id: Optional[str],
    outcome: Optional[str],
    details_text: Optional[str],
    ip_text: Optional[str],
    user_agent: Optional[str] = None,
) -> str:
    fields = (
        canon_field(log_id),
        canon_field(org_id),
        canon_field(user_id),
        canon_field(format_timestamp(timestamp)),
        canon_field(actor_role),
        canon_field(action),
        canon_field(resource_type),
        canon_field(resource_id),
        canon_field(outcome),
        canon_field(details_text),
        canon_field(ip_text),
    )
    if user_agent is not None:
        return "\n".join((ROW_TAG_V2, *fields, canon_field(user_agent)))
    return "\n".join((ROW_TAG, *fields))


def row_digest(row: Sequence[Any]) -> str:
    return hashlib.sha256(canonical_row(*row).encode("utf-8")).hexdigest()


def range_digest(pairs: Iterable[Tuple[int, str]]) -> str:
    """SHA-256 over 'log_id:rowdigest\\n' lines in log_id order (pairs must already be ordered; this refuses a repeat or a step back)."""
    h = hashlib.sha256()
    last = None
    for log_id, digest in pairs:
        if last is not None and log_id <= last:
            raise ValueError("range_digest needs strictly increasing log ids")
        last = log_id
        h.update(f"{log_id}:{digest}\n".encode("ascii"))
    return h.hexdigest()


def epoch_us(value: _dt.datetime) -> int:
    """Integer microseconds since the epoch, exactly (no float)."""
    if value.tzinfo is None:
        raise ValueError("a time must carry a time zone")
    delta = value.astimezone(_dt.timezone.utc) - _dt.datetime(1970, 1, 1, tzinfo=_dt.timezone.utc)
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def batch_digest(seq: int, after_log_id: int, first_log_id: int, last_log_id: int, row_count: int, range_dig: str, prev_digest: str, sealed_at_us: int) -> str:
    text = "\n".join(
        (
            BATCH_TAG,
            f"seq={seq}",
            f"after_log_id={after_log_id}",
            f"first_log_id={first_log_id}",
            f"last_log_id={last_log_id}",
            f"row_count={row_count}",
            f"range_digest={range_dig}",
            f"prev_batch_digest={prev_digest}",
            f"sealed_at_us={sealed_at_us}",
        )
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ─────────────────────────────────────────────────────────────────────────────
# the anchor document
# ─────────────────────────────────────────────────────────────────────────────


@dataclasses.dataclass(frozen=True)
class Batch:
    seq: int
    after_log_id: int
    first_log_id: int
    last_log_id: int
    row_count: int
    range_digest: str
    prev_batch_digest: str
    batch_digest: str
    sealed_at: _dt.datetime

    @property
    def sealed_at_us(self) -> int:
        return epoch_us(self.sealed_at)

    def recomputed_digest(self) -> str:
        return batch_digest(self.seq, self.after_log_id, self.first_log_id, self.last_log_id, self.row_count, self.range_digest, self.prev_batch_digest, self.sealed_at_us)

    @classmethod
    def from_row(cls, row: Sequence[Any]) -> "Batch":
        seq, after, first, last, count, rd, prev, bd, sealed = row[:9]
        return cls(int(seq), int(after), int(first), int(last), int(count), str(rd).strip(), str(prev).strip(), str(bd).strip(), sealed)


def canonical_json(obj: Mapping[str, Any]) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def object_key(deployment_id: str, seq: int, prefix: str = KEY_PREFIX) -> str:
    return f"{prefix}/{deployment_id}/{seq:012d}.json"


def anchor_body(batch: Batch, deployment_id: str, key_id: str, algorithm: str, signed_at: _dt.datetime) -> Dict[str, Any]:
    return {
        "schema": ANCHOR_SCHEMA,
        "deployment_id": deployment_id,
        "seq": batch.seq,
        "after_log_id": batch.after_log_id,
        "first_log_id": batch.first_log_id,
        "last_log_id": batch.last_log_id,
        "row_count": batch.row_count,
        "range_digest": batch.range_digest,
        "prev_batch_digest": batch.prev_batch_digest,
        "batch_digest": batch.batch_digest,
        "sealed_at_us": batch.sealed_at_us,
        "signed_at_us": epoch_us(signed_at),
        "key_id": key_id,
        "algorithm": algorithm,
    }


def signing_message(body: Mapping[str, Any]) -> bytes:
    """What the signature covers: a domain tag and the canonical JSON of the body (every field above, key id and algorithm included)."""
    return b"geper-audit-anchor-signature/1\n" + canonical_json(body)


def build_envelope(body: Mapping[str, Any], signature: bytes) -> bytes:
    return canonical_json({"anchor": dict(body), "signature": base64.b64encode(signature).decode("ascii")})


_BODY_INTS = ("seq", "after_log_id", "first_log_id", "last_log_id", "row_count", "sealed_at_us", "signed_at_us")
_BODY_STRS = ("schema", "deployment_id", "range_digest", "prev_batch_digest", "batch_digest", "key_id", "algorithm")


class MalformedAnchor(ValueError):
    pass


@dataclasses.dataclass(frozen=True)
class ParsedAnchor:
    body: Mapping[str, Any]
    signature: bytes
    raw_sha256: str
    key: str = ""
    version_id: str = ""

    @property
    def seq(self) -> int:
        return int(self.body["seq"])


def parse_envelope(data: bytes, key: str = "", version_id: str = "") -> ParsedAnchor:
    try:
        doc = json.loads(data.decode("utf-8"))
        body = doc["anchor"]
        sig = base64.b64decode(doc["signature"], validate=True)
        if set(doc) != {"anchor", "signature"} or not isinstance(body, dict):
            raise ValueError("unexpected envelope fields")
        for name in _BODY_INTS:
            if type(body.get(name)) is not int or body[name] < 0:
                raise ValueError(f"{name} is not a non-negative integer")
        for name in _BODY_STRS:
            if not isinstance(body.get(name), str):
                raise ValueError(f"{name} is not a string")
        if set(body) != set(_BODY_INTS) | set(_BODY_STRS):
            raise ValueError("unexpected anchor fields")
        if body["schema"] != ANCHOR_SCHEMA:
            raise ValueError("unknown schema")
        for name in ("range_digest", "prev_batch_digest", "batch_digest"):
            if len(body[name]) != 64 or any(c not in "0123456789abcdef" for c in body[name]):
                raise ValueError(f"{name} is not a SHA-256 hex digest")
    except (ValueError, KeyError, TypeError, UnicodeDecodeError) as exc:
        raise MalformedAnchor(str(exc)) from exc
    return ParsedAnchor(body=body, signature=sig, raw_sha256=hashlib.sha256(data).hexdigest(), key=key, version_id=version_id)


def verify_anchor_signature(anchor: ParsedAnchor, registry: "signing.TrustRegistry") -> Optional[str]:
    """None when the signature verifies under a key trusted for this seq; otherwise the reason (a kind prefix, then a colon)."""
    body = anchor.body
    problem = registry.check_key(body["key_id"], body["algorithm"], int(body["seq"]))
    if problem:
        return "key_not_trusted: " + problem
    if not registry.verify(body["key_id"], signing_message(body), anchor.signature):
        return "signature_invalid: the signature does not verify under the registered public key"
    return None


# ─────────────────────────────────────────────────────────────────────────────
# findings
# ─────────────────────────────────────────────────────────────────────────────


@dataclasses.dataclass(frozen=True)
class Finding:
    kind: str
    seq: Optional[int]
    detail: str

    @property
    def severity(self) -> str:
        return "tamper" if self.kind in TAMPER else "missing" if self.kind in MISSING else "warning"


@dataclasses.dataclass
class VerificationReport:
    findings: List[Finding] = dataclasses.field(default_factory=list)
    anchors_checked: int = 0
    rows_checked: int = 0
    last_verified_seq: int = 0
    last_verified_log_id: int = 0
    store_id: str = ""

    def add(self, kind: str, seq: Optional[int], detail: str) -> None:
        self.findings.append(Finding(kind, seq, detail))

    @property
    def tampered(self) -> bool:
        return any(f.severity == "tamper" for f in self.findings)

    @property
    def missing(self) -> bool:
        return any(f.severity == "missing" for f in self.findings)

    @property
    def exit_code(self) -> int:
        """0 verified (warnings allowed) · 2 evidence of tampering · 3 evidence missing or late (and no tampering found)."""
        return 2 if self.tampered else 3 if self.missing else 0

    def as_dict(self) -> Dict[str, Any]:
        return {
            "verdict": "TAMPERING_DETECTED" if self.tampered else "ANCHORS_MISSING_OR_LATE" if self.missing else "VERIFIED",
            "anchors_checked": self.anchors_checked,
            "rows_checked": self.rows_checked,
            "last_verified_seq": self.last_verified_seq,
            "last_verified_log_id": self.last_verified_log_id,
            "store_id": self.store_id,
            "findings": [dataclasses.asdict(f) | {"severity": f.severity} for f in self.findings],
        }


# ─────────────────────────────────────────────────────────────────────────────
# reading the external record
# ─────────────────────────────────────────────────────────────────────────────


def load_external_anchors(store: Any, deployment_id: str, report: VerificationReport, prefix: str = KEY_PREFIX) -> Dict[int, List[ParsedAnchor]]:
    """Every object version under this deployment's prefix, parsed. An unreadable store is reported, never treated as 'no anchors'."""
    listing = f"{prefix}/{deployment_id}/"
    out: Dict[int, List[ParsedAnchor]] = {}
    try:
        versions = list(store.list_versions(listing))
    except Exception as exc:  # noqa: BLE001 - any provider failure is a store_unreadable finding
        report.add("store_unreadable", None, f"could not list {listing}: {type(exc).__name__}")
        return out
    for key, version_id, _size in versions:
        try:
            data = store.read(key, version_id)
        except Exception as exc:  # noqa: BLE001
            report.add("store_unreadable", None, f"could not read {key}@{version_id}: {type(exc).__name__}")
            continue
        try:
            anchor = parse_envelope(data, key, version_id)
        except MalformedAnchor as exc:
            report.add("malformed_anchor", None, f"{key}@{version_id}: {exc}")
            continue
        if anchor.body["deployment_id"] != deployment_id:
            report.add("malformed_anchor", anchor.seq, f"{key}@{version_id} names deployment {anchor.body['deployment_id']!r}, not {deployment_id!r}")
            continue
        if key != object_key(deployment_id, anchor.seq, prefix):
            report.add("malformed_anchor", anchor.seq, f"{key}@{version_id} is stored under a key that does not match its own seq")
            continue
        out.setdefault(anchor.seq, []).append(anchor)
    return out


def accepted_anchors(
    external: Mapping[int, List[ParsedAnchor]], registry: "signing.TrustRegistry", report: VerificationReport
) -> Dict[int, ParsedAnchor]:
    """One accepted anchor per seq: signature and key window verified, and every valid copy of a seq must agree."""
    accepted: Dict[int, ParsedAnchor] = {}
    for seq in sorted(external):
        valid: List[ParsedAnchor] = []
        untrusted: List[Tuple[str, str]] = []
        for anchor in external[seq]:
            problem = verify_anchor_signature(anchor, registry)
            if problem:
                kind, _, detail = problem.partition(": ")
                if kind == "key_not_trusted" and registry.knows(anchor.body["key_id"]):
                    untrusted.append((kind, f"{anchor.key}@{anchor.version_id}: {detail}"))  # judged below, once we know if a trusted copy exists
                else:
                    report.add(kind, seq, f"{anchor.key}@{anchor.version_id}: {detail}")
                continue
            if anchor.body["batch_digest"] != batch_digest(
                anchor.body["seq"], anchor.body["after_log_id"], anchor.body["first_log_id"], anchor.body["last_log_id"],
                anchor.body["row_count"], anchor.body["range_digest"], anchor.body["prev_batch_digest"], anchor.body["sealed_at_us"],
            ):
                report.add("signature_invalid", seq, f"{anchor.key}@{anchor.version_id}: the signed batch_digest does not match its own fields")
                continue
            valid.append(anchor)
        # a copy under a retired or revoked key is harmless beside a copy that verifies (that is what re-attestation produces); with no
        # trusted copy it is the only evidence there is, and it is not trusted: a finding
        for kind, detail in untrusted:
            report.add("superseded_anchor" if valid else kind, seq, detail)
        if not valid:
            continue
        core = {a.raw_sha256: {k: a.body[k] for k in a.body if k not in ("signed_at_us", "key_id", "algorithm")} for a in valid}
        distinct = {json.dumps(v, sort_keys=True) for v in core.values()}
        if len(distinct) > 1:
            report.add("anchor_conflict", seq, f"{len(valid)} validly signed anchors for seq {seq} disagree about its content")
        accepted[seq] = sorted(valid, key=lambda a: a.body["signed_at_us"])[0]
    return accepted


def check_chain(accepted: Mapping[int, ParsedAnchor], report: VerificationReport, first_expected_seq: int = 1) -> None:
    """The external record on its own: contiguous seqs, each continuing the last, time never running backwards."""
    if not accepted:
        return
    previous: Optional[ParsedAnchor] = None
    expected = first_expected_seq
    for seq in sorted(accepted):
        if seq > expected:
            report.add("missing_anchor", expected, f"no valid anchor for seq {expected}" + (f" through {seq - 1}" if seq - 1 > expected else ""))
        a = accepted[seq]
        b = a.body
        if previous is None:
            if seq == 1 and (b["after_log_id"] != 0 or b["prev_batch_digest"] != ZERO_DIGEST):
                report.add("chain_break", seq, "the first anchor must start at log id 0 with the zero previous digest")
        elif seq == previous.seq + 1:
            if b["prev_batch_digest"] != previous.body["batch_digest"] or b["after_log_id"] != previous.body["last_log_id"]:
                report.add("chain_break", seq, f"anchor {seq} does not continue anchor {previous.seq} (previous digest or id range)")
            if b["sealed_at_us"] < previous.body["sealed_at_us"]:
                report.add("time_regression", seq, f"sealed time of {seq} precedes that of {previous.seq}")
        elif b["after_log_id"] < previous.body["last_log_id"]:
            report.add("chain_break", seq, f"anchor {seq} starts inside the range of anchor {previous.seq}")
        if b["signed_at_us"] < b["sealed_at_us"]:
            report.add("time_regression", seq, "an anchor was signed before it was sealed")
        previous = a
        expected = seq + 1


# ─────────────────────────────────────────────────────────────────────────────
# reading the database
# ─────────────────────────────────────────────────────────────────────────────


def iter_range_digest(conn: Any, after_log_id: int, last_log_id: int) -> Tuple[int, Optional[int], Optional[int], str]:
    """(row_count, first_id, last_id, range_digest) of the live rows in (after_log_id, last_log_id], hashed HERE from raw columns."""
    count = 0
    first = last = None
    h = hashlib.sha256()
    with conn.cursor() as cur:  # streamed row by row (works on an autocommit connection): a large range is never loaded whole
        for row in cur.stream(SELECT_ROWS_SQL, (after_log_id, last_log_id)):
            log_id = int(row[0])
            h.update(f"{log_id}:{row_digest(row)}\n".encode("ascii"))
            count += 1
            first = log_id if first is None else first
            last = log_id
    return count, first, last, h.hexdigest()


def classify_mismatch(anchor_count: int, live_count: int) -> str:
    return "rows_deleted" if live_count < anchor_count else "rows_inserted" if live_count > anchor_count else "rows_modified"


def verify_database_against_anchors(conn: Any, accepted: Mapping[int, ParsedAnchor], report: VerificationReport) -> None:
    for seq in sorted(accepted):
        b = accepted[seq].body
        count, first, last, digest = iter_range_digest(conn, b["after_log_id"], b["last_log_id"])
        report.rows_checked += count
        if count == b["row_count"] and first == b["first_log_id"] and last == b["last_log_id"] and digest == b["range_digest"]:
            report.last_verified_seq = max(report.last_verified_seq, seq)
            report.last_verified_log_id = max(report.last_verified_log_id, b["last_log_id"])
            continue
        kind = classify_mismatch(b["row_count"], count)
        report.add(kind, seq, f"batch {seq} (log ids {b['after_log_id'] + 1}..{b['last_log_id']}): anchored {b['row_count']} rows, found {count}"
                              + ("" if kind != "rows_modified" else "; same count, different content or ids (modified, replaced or reordered)"))


def verify_ledger_against_anchors(conn: Any, accepted: Mapping[int, ParsedAnchor], report: VerificationReport) -> None:
    """The database ledger (audit_anchor_batches) against the external record: it must hold the same batches."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT seq, after_log_id, first_log_id, last_log_id, row_count, range_digest, prev_batch_digest, batch_digest, sealed_at "
            "FROM public.audit_anchor_batches ORDER BY seq"
        )
        db = {int(r[0]): Batch.from_row(r) for r in cur.fetchall()}
    for seq, anchor in accepted.items():
        local = db.get(seq)
        if local is None:
            report.add("ledger_missing", seq, f"batch {seq} is in the external record but not in the database ledger")
            continue
        b = anchor.body
        if (local.after_log_id, local.first_log_id, local.last_log_id, local.row_count, local.range_digest, local.prev_batch_digest, local.batch_digest, local.sealed_at_us) != (
            b["after_log_id"], b["first_log_id"], b["last_log_id"], b["row_count"], b["range_digest"], b["prev_batch_digest"], b["batch_digest"], b["sealed_at_us"]
        ):
            report.add("ledger_mismatch", seq, f"database ledger batch {seq} differs from the externally signed anchor")
    for seq in sorted(set(db) - set(accepted)):
        report.add("missing_anchor", seq, f"batch {seq} is in the database ledger but has no valid external anchor (never published, or removed)")


def verify_tail(conn: Any, accepted: Mapping[int, ParsedAnchor], report: VerificationReport, max_lag_seconds: Optional[int], now: Optional[_dt.datetime] = None) -> None:
    """Rows after the newest accepted anchor are not covered; report them, and their age against the allowed lag."""
    last_log_id = max((a.body["last_log_id"] for a in accepted.values()), default=0)
    with conn.cursor() as cur:
        cur.execute('SELECT max(log_id), count(*), min("timestamp") FROM public.audit_log WHERE log_id > %s', (last_log_id,))
        top, tail_rows, oldest = cur.fetchone()
        cur.execute("SELECT max(log_id) FROM public.audit_log")
        table_max = cur.fetchone()[0]
        cur.execute("SELECT clock_timestamp()")
        db_now = cur.fetchone()[0]
    if last_log_id and (table_max is None or table_max < last_log_id):
        report.add("table_behind_anchor", None, f"the audit table's highest id is {table_max}, below the anchored {last_log_id}: rows were removed or the table was reset")
    if not tail_rows:
        return
    now = now or db_now
    age = (now - oldest).total_seconds() if oldest is not None else 0
    report.add("unanchored_tail", None, f"{tail_rows} rows after log id {last_log_id} are not yet covered by an accepted anchor (oldest {int(age)} s old)")
    if max_lag_seconds is not None and age > max_lag_seconds:
        report.add("anchor_lag", None, f"the oldest unanchored audit row is {int(age)} s old, over the allowed {max_lag_seconds} s")


def verify(
    conn: Any,
    store: Any,
    registry: "signing.TrustRegistry",
    deployment_id: str,
    max_lag_seconds: Optional[int] = None,
    prefix: str = KEY_PREFIX,
) -> VerificationReport:
    """The whole independent verification. `conn` is a read-only connection (role clinical_audit_verifier, or an auditor's own)."""
    report = VerificationReport(store_id=str(getattr(store, "store_id", "")))
    mode = getattr(store, "lock_mode", None)
    if str(report.store_id).startswith(("memory:", "s3-emulated:")):
        report.add("store_emulated", None, f"{report.store_id} is a test or emulated store: its anchors prove nothing about a production deployment")
    elif mode == "GOVERNANCE":
        report.add("governance_mode", None, "the store uses GOVERNANCE-mode retention: a principal holding the bypass permission can remove or rewrite anchors")
    elif mode != "COMPLIANCE":
        report.add("store_not_immutable", None, f"the store reports lock mode {mode!r}; only COMPLIANCE-mode retention is immutable against its administrators")
    external = load_external_anchors(store, deployment_id, report, prefix)
    accepted = accepted_anchors(external, registry, report)
    report.anchors_checked = len(accepted)
    if not accepted and not any(f.kind in ("store_unreadable", "malformed_anchor") for f in report.findings):
        report.add("no_anchors", None, "the external store holds no anchor for this deployment")
    check_chain(accepted, report)
    verify_database_against_anchors(conn, accepted, report)
    verify_ledger_against_anchors(conn, accepted, report)
    verify_tail(conn, accepted, report, max_lag_seconds)
    return report
