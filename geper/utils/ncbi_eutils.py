"""
Small, shared helpers for NCBI E-utilities HTTP handling, used by every
client that talks to eutils.ncbi.nlm.nih.gov (`database/clinvar_client.py`,
`database/dbsnp_client.py`, `pipeline/ps1_pm5/lookup.py`). Each of those
clients keeps its own `_request_json`/retry loop (an intentionally mirrored
shape, not organic duplication -- see `pipeline/ps1_pm5/lookup.py`'s module
docstring), but the two genuinely reusable pieces of logic -- interpreting
NCBI's `Retry-After` header, and recovering a response body that is valid
data but not strictly valid JSON -- live here once so a fix to either
applies identically everywhere instead of drifting between three copies.
"""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional

from utils import safe_xml
from utils.exceptions import ExternalAPIError
from utils.logger import get_logger

logger = get_logger(__name__)


def parse_retry_after(header_value: Optional[str]) -> Optional[float]:
    """
    Parse an HTTP `Retry-After` header value into a number of seconds
    to wait, or None if the header is absent or unparseable.

    Per RFC 9110 section 10.2.3, `Retry-After` is either a plain
    integer (delay-seconds -- what NCBI's eutils rate limiter actually
    sends, e.g. `Retry-After: 2`) or an HTTP-date. Both are handled;
    an unparseable value returns None rather than raising, so a caller
    can fall back to its own default backoff without this helper ever
    being a new source of failure.
    """
    if not header_value:
        return None
    header_value = header_value.strip()
    try:
        seconds = float(header_value)
        return seconds if seconds >= 0 else None
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(header_value)
    except (TypeError, ValueError):
        return None
    if target is None:
        return None
    now = datetime.now(timezone.utc) if target.tzinfo else datetime.now()
    delta = (target - now).total_seconds()
    return delta if delta >= 0 else 0.0


def lenient_json_loads(text: str, *, source: str = "") -> Any:
    """
    Parse `text` as JSON, tolerating a stray raw control character
    (e.g. a literal tab) inside a string value -- something NCBI's
    eutils responses have been observed to contain (2026-07-31: a
    ClinVar esummary/esearch response failed strict parsing with
    "Invalid control character '\\t'..."). A raw control character
    inside a JSON string is invalid per the JSON spec's strict reading
    but is a well-known, common real-world malformation -- Python's
    `json` module supports parsing it anyway via `strict=False`. This
    is a data-layer quirk to route around, not a network failure to
    retry into oblivion: the same distinction already made for
    InterPro's HTTP 204 "no domains" response (see
    `pipeline/interpro/provider.py`) -- a response that is technically
    non-conformant but semantically complete and answerable should be
    used, not discarded.

    Raises `json.JSONDecodeError` (unchanged) when the body isn't
    recoverable even leniently -- callers should let that propagate to
    their existing retry logic, since that case genuinely might be a
    transient/malformed response worth retrying.

    `source` is an optional label (typically the request URL) included
    in the warning logged when the lenient fallback is what actually
    made parsing succeed, so this doesn't silently mask malformed
    upstream data forever.
    """
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        if "control character" not in str(exc).lower():
            raise
        recovered = json.loads(text, strict=False)
        logger.warning(
            f"Response{f' from {source}' if source else ''} contained a raw control character inside a "
            f"JSON string (strict parse failed: {exc}); recovered by parsing with strict=False rather than "
            "treating this as a network failure."
        )
        return recovered


def describe_request_error(exc: BaseException) -> str:
    """
    A log-safe description of a failed NCBI request: the exception type and,
    when there was a response, its HTTP status. Never the URL.

    The E-utilities query string carries the NCBI `api_key`, the contact
    e-mail and the search term (a variant description), and `requests` /
    urllib3 render the full prepared URL into the exception text
    (`HTTPError: 500 Server Error: ... for url: https://...&api_key=...`,
    `ConnectionError: ... Max retries exceeded with url: /...?term=...`).
    Logging `str(exc)` or the traceback (`exc_info=`) therefore writes the
    key to every log sink (QA_REPORT.md QA-F05). Callers log this instead.
    JSON decode errors keep their message: it names a position in the body,
    not the request.
    """
    name = type(exc).__name__
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if status is not None:
        reason = getattr(response, "reason", None)
        return f"{name} (HTTP {status}{f' {reason}' if reason else ''})"
    if isinstance(exc, json.JSONDecodeError):
        return f"{name}: {exc.msg} at line {exc.lineno} column {exc.colno}"
    return name


def parse_vcv_submitters(xml_text: str) -> Dict[str, List[Dict[str, Optional[str]]]]:
    """
    Parse a ClinVar VCV-XML `efetch` response (`rettype=vcv`) into
    `{variation_id: [{"name", "org_id", "scv"}, ...]}` -- one entry per
    submitting organisation.

    Submitter identity lives ONLY here, not in the `esummary` JSON
    response `database/clinvar_client.py::ClinVarClient._esummary` and
    `pipeline/ps1_pm5/lookup.py::ClinVarCodonLookup._esummary` already
    parse (confirmed live 2026-08-16): an esummary VCV record exposes
    `supporting_submissions.scv` (bare SCV accessions, no org name),
    while this same variation's `efetch&rettype=vcv` XML carries each
    SCV's `SubmitterName`/`OrgID` on its `<ClinVarAccession>` element,
    nested under `<ClinicalAssertionList>/<ClinicalAssertion>`. Getting
    submitter identity therefore requires this second, separate
    request -- it is not an unparsed field sitting in data GEPER
    already has.

    One `VariationArchive` can carry more than one `ClinicalAssertion`
    (one per submitting lab); all are captured here rather than
    collapsed to a single name, since the record's own review-status
    star tier already communicates how ClinVar itself aggregated them
    (round 30 -- retrospective-study submitter-identity capture).

    Malformed/unparseable XML returns `{}` rather than raising -- this
    is supplementary provenance, never required for a criterion's own
    pathogenic/benign classification, and a parse failure here must
    never break the caller's classification-relevant esearch/esummary
    path.
    """
    try:
        root = safe_xml.fromstring(xml_text)  # QA-F16: refuses entity declarations
    except ET.ParseError:
        return {}

    out: Dict[str, List[Dict[str, Optional[str]]]] = {}
    for archive in root.iter("VariationArchive"):
        variation_id = archive.get("VariationID")
        if not variation_id:
            continue
        submitters: List[Dict[str, Optional[str]]] = []
        for assertion in archive.iter("ClinicalAssertion"):
            acc = assertion.find("ClinVarAccession")
            if acc is None:
                continue
            name = acc.get("SubmitterName")
            if not name:
                continue
            submitters.append({"name": name, "org_id": acc.get("OrgID"), "scv": acc.get("Accession")})
        out[variation_id] = submitters
    return out


# IANA-reserved domains (RFC 2606), guaranteed to never resolve to a
# real, deliverable inbox -- GEPER's own documented default
# (`geper.pipeline@example.com`) is one of these on purpose, precisely
# so it's easy to detect and flag here.
_RESERVED_EXAMPLE_DOMAINS = ("example.com", "example.org", "example.net")


def warn_if_placeholder_contact(email: str, *, caller: str) -> None:
    """
    Log a one-time (per client instantiation, not per request) warning
    when `email` is empty or is one of the RFC 2606 reserved "example"
    domains -- i.e. still a placeholder, not a real contact address.

    NCBI's E-utilities usage policy requires a genuine, monitorable
    contact email on every request (`docs.ncbi.nlm.nih.gov` -- "Include
    your email address... NCBI's Administrators may attempt to contact
    a user before blocking access"); GEPER's own default,
    `geper.pipeline@example.com`, satisfies the *parameter* being
    present but not the policy's actual intent, since example.com can
    never receive that contact. This never raises or blocks a
    request -- the pipeline keeps working with the placeholder in a
    dev/sandbox context exactly as it always has -- it only makes the
    gap visible so an operator sets `GEPER_NCBI_EMAIL` to a real
    address before a production run, rather than silently sending a
    dead address to NCBI on every call indefinitely.
    """
    if not email:
        logger.warning(f"{caller}: no NCBI contact email configured (GEPER_NCBI_EMAIL is empty).")
        return
    domain = email.rsplit("@", 1)[-1].lower() if "@" in email else ""
    if domain in _RESERVED_EXAMPLE_DOMAINS:
        logger.warning(
            f"{caller}: NCBI contact email is still the placeholder default ('{email}') -- set "
            "GEPER_NCBI_EMAIL to a real, monitored address before a production run. NCBI's usage policy "
            "requires a genuine contact and may block requests sent with an unreachable one."
        )


# ESearch completeness (Priority 2 ClinVar remediation). An esearch caps the
# returned `idlist` at `retmax` while `count` reports how many records matched.
# Reading only `idlist` silently truncates: ClinVar's +/-1 bp indel window at
# BRCA1 c.68_69del (VCV000017662, Pathogenic, expert panel) holds 20 records,
# and with retmax=10 that record was never fetched, so the variant was reported
# as having no ClinVar record of its own.
ESEARCH_MAX_RECORDS = 500
ESUMMARY_BATCH_SIZE = 200


def complete_esearch_idlist(payload: Dict[str, Any], *, source: str, database: str = "ClinVar") -> List[str]:
    """
    The esearch `idlist`, but only if it is the COMPLETE result set.

    Raises `ExternalAPIError` when the reported `count` exceeds the IDs
    actually returned, so callers fail through their existing error path
    ("lookup failed") instead of presenting a partial search as complete
    ("not found" / "no record for this exact variant"). A missing or
    unparseable `count` is treated as "the list is complete" -- NCBI always
    sends `count`, and refusing every response that lacks it would turn a
    format quirk into an outage. The message never embeds the request URL
    or term (see `ClinVarClient._request_json`'s sanitization note).
    """
    # An error response is a FAILED lookup, never "no records" (PR #51 round 2,
    # F6). NCBI reports some failures as a normal JSON body rather than an HTTP
    # error: a top-level `error` (for example the rate-limit body), or an
    # `ERROR` string inside `esearchresult` (an invalid query). Both carry no
    # `count` and an empty `idlist`, which the code below would otherwise read
    # as a complete, empty result.
    #
    # Deliberately NOT treated as failures: `errorlist` / `warninglist`. NCBI
    # sends `errorlist.phrasesnotfound` with `count: "0"` for a search whose
    # term simply matches nothing (for example a position with no ClinVar
    # record) -- that is a genuine "not found".
    #
    # Messages carry no query text or URL (see `ClinVarClient._request_json`'s
    # sanitization note).
    if not isinstance(payload, dict):
        raise ExternalAPIError(f"{source}: {database} search returned an unreadable response.")
    if payload.get("error") or payload.get("ERROR"):
        raise ExternalAPIError(f"{source}: {database} search returned an error response (no result set).")
    result = payload.get("esearchresult")
    if not isinstance(result, dict):
        raise ExternalAPIError(f"{source}: {database} search response had no result set.")
    if result.get("ERROR"):
        raise ExternalAPIError(f"{source}: {database} rejected the search (error response, no result set).")
    idlist = list(result.get("idlist", []) or [])
    try:
        count = int(result.get("count", len(idlist)))
    except (TypeError, ValueError):
        count = len(idlist)
    if count > len(idlist):
        raise ExternalAPIError(
            f"{source}: {database} search matched {count} records but only {len(idlist)} could be retrieved "
            f"(limit {ESEARCH_MAX_RECORDS}); the search is incomplete, so it is reported as a failed lookup "
            "rather than as a complete result."
        )
    return idlist


def validated_esummary_result(
    payload: Dict[str, Any], requested_uids: List[str], *, source: str, database: str = "ClinVar"
) -> Dict[str, Any]:
    """
    The esummary `result` object, but only if it is a COMPLETE, error-free answer for `requested_uids`.

    Raises `ExternalAPIError` -- so callers fail through their existing "lookup failed" path instead of
    presenting a failed request as "no records" -- when NCBI sent an error body (top-level `error`/`ERROR`),
    no `result` set, a per-record error entry (`{"uid": ..., "error": ...}`), or fewer records than were
    requested. The counterpart of `complete_esearch_idlist`, which hardened esearch only (EVD-04/EVD-17).
    Messages carry no URL, query text or record identifiers.
    """
    if not isinstance(payload, dict):
        raise ExternalAPIError(f"{source}: {database} summary returned an unreadable response.")
    if payload.get("error") or payload.get("ERROR"):
        raise ExternalAPIError(f"{source}: {database} summary returned an error response (no result set).")
    result = payload.get("result")
    if not isinstance(result, dict):
        raise ExternalAPIError(f"{source}: {database} summary response had no result set.")
    uids = result.get("uids")
    if not isinstance(uids, list):
        raise ExternalAPIError(f"{source}: {database} summary response listed no records.")
    returned = {str(u) for u in uids}
    missing = [u for u in requested_uids if str(u) not in returned]
    if missing:
        raise ExternalAPIError(
            f"{source}: {database} summary returned {len(returned)} of {len(set(map(str, requested_uids)))} "
            "requested records; the lookup is incomplete, so it is reported as failed rather than as empty."
        )
    broken = [u for u in uids if not isinstance(result.get(u), dict) or result[u].get("error")]
    if broken:
        raise ExternalAPIError(
            f"{source}: {database} summary was unavailable for {len(broken)} record(s); "
            "the lookup is incomplete, so it is reported as failed rather than as empty."
        )
    return result
