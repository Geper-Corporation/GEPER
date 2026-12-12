"""
clinical/genomic_results.py
───────────────────────────
The clinical service's OWN minimal check of an analysis-layer result document (`geper-genomic-result/1`) before it is stored
(migration 0026, `genomic_result_documents`) and again whenever it is read back.

WHY A SECOND, SMALLER VALIDATOR. The format and its full validator live in `shared/genomic_result.py`, but the clinical service
must not import `shared/` or `geper/` at runtime: the slim image ships `clinical/` (plus a renderer closure under /app/geper) and
`shared/` is absent from it. So this module re-implements exactly what storage needs, in the standard library only:

  * the ENVELOPE: schema version, analysis type, the pipeline's opaque sample / run / analysis identifiers, `performed`,
    `section_state`, `validation_status.validation_state`, the list-valued fields, and that `performed` agrees with
    `section_state` (only an analysis that was not performed may be `not_tested`, and it must be);
  * the VOCABULARIES of analysis type, section state and validation state (the same words as shared/genomic_result.py);
  * the DIGEST: `digest_sha256` must equal sha256 over the canonical JSON of the document WITHOUT its `digest_sha256` key,
    canonical = `json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=True)` (shared/caller_manifest.py::_canonical,
    the convention `shared.genomic_result.document_digest` uses). `clinical/tests/test_genomic_results.py` cross-checks this
    canonicaliser against the shared one on many documents, so the two cannot drift silently;
  * what PostgreSQL's JSONB cannot hold faithfully: non-finite numbers (NaN, Infinity) and the NUL character.

WHAT IT DOES NOT DO, ON PURPOSE. It does not re-derive the section state from the document's facts (that fail-closed rule is the
producer's, `shared.genomic_result.validate_document`, which refuses a document whose declared state its facts do not support);
it does not decide whether a layer may be shown to a patient (no patient route reads these documents) or to a clinician without a
RESEARCH USE ONLY label (`research_use_only` below is that label's rule for this service). The digest detects damage and naive
edits; it is NOT a signature.
"""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Dict, List, Mapping, Tuple

SCHEMA_VERSION = "geper-genomic-result/1"

ANALYSIS_TYPES: Tuple[str, ...] = (
    "small_variant",
    "copy_number_variant",
    "structural_variant",
    "mitochondrial",
    "repeat_expansion",
    "rna",
    "methylation",
    "roh",
    "aneuploidy",
)
SECTION_STATES: Tuple[str, ...] = ("positive", "negative", "uncertain", "unavailable", "not_tested")
VALIDATION_STATES: Tuple[str, ...] = (
    "not_validated",
    "technically_tested",
    "analytically_validated",
    "clinically_validated",
)
CLINICALLY_VALIDATED = "clinically_validated"
# The one layer whose existing reporting basis (a DRAFT for mandatory human review) lets it be read without the research label.
SMALL_VARIANT = "small_variant"

# The identifier columns of migration 0026 hold 1..200 characters with no surrounding whitespace.
MAX_IDENTIFIER_LENGTH = 200
# migration 0026's CHECK on octet_length(document::text); refused here first, with a reason, instead of by the database.
MAX_DOCUMENT_BYTES = 32 * 1024 * 1024

_LIST_FIELDS = ("inputs", "analysed_scope", "unanalysed_scope", "findings", "provenance", "limitations")
_HEX = frozenset("0123456789abcdef")


def canonical_json(body: Mapping[str, Any]) -> bytes:
    """The canonical bytes the digest is taken over (identical to shared/caller_manifest.py::_canonical)."""
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def document_digest(document: Mapping[str, Any]) -> str:
    """sha256 hex over the canonical JSON of `document` without its `digest_sha256` key (shared.genomic_result.document_digest)."""
    body = {k: v for k, v in document.items() if k != "digest_sha256"}
    return hashlib.sha256(canonical_json(body)).hexdigest()


def _identifier(value: Any) -> bool:
    return (
        isinstance(value, str)
        and value != ""
        and value == value.strip()
        and len(value) <= MAX_IDENTIFIER_LENGTH
    )


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and set(value) <= _HEX


def _unstorable(node: Any) -> List[str]:
    """Reasons PostgreSQL's JSONB could not hold `node` byte-for-byte: a non-finite number, a NUL character, a non-string key."""
    out: List[str] = []
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, float) and not math.isfinite(item):
            out.append("non_finite_number")
        elif isinstance(item, str) and "\x00" in item:
            out.append("nul_character")
        elif isinstance(item, Mapping):
            for key, value in item.items():
                if not isinstance(key, str):
                    out.append("non_string_key")
                elif "\x00" in key:
                    out.append("nul_character")
                stack.append(value)
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
    return sorted(set(out))


def validate_document(document: Any) -> List[str]:
    """Every reason `document` may not be stored as a `geper-genomic-result/1` document; empty when it may. Reason codes only:
    nothing of the document's content is echoed."""
    if not isinstance(document, Mapping):
        return ["document_not_a_mapping"]
    d = document
    out: List[str] = []
    if d.get("schema_version") != SCHEMA_VERSION:
        out.append("schema_version_unsupported")
    if d.get("analysis_type") not in ANALYSIS_TYPES:
        out.append("analysis_type_unknown")
    for key in ("analysis_id", "sample_id", "run_id"):
        if not _identifier(d.get(key)):
            out.append(f"{key}_missing_or_malformed")
    performed = d.get("performed")
    if not isinstance(performed, bool):
        out.append("performed_not_boolean")
    state = d.get("section_state")
    if state not in SECTION_STATES:
        out.append("section_state_unknown")
    elif isinstance(performed, bool) and (state == "not_tested") == performed:
        out.append("section_state_contradicts_performed")
    if not isinstance(d.get("section_state_reasons"), list):
        out.append("section_state_reasons_not_a_list")
    vs = d.get("validation_status")
    if not isinstance(vs, Mapping) or vs.get("validation_state") not in VALIDATION_STATES:
        out.append("validation_state_unknown")
    for key in _LIST_FIELDS:
        if not isinstance(d.get(key), list):
            out.append(f"{key}_not_a_list")
    out.extend(_unstorable(d))
    digest = d.get("digest_sha256")
    if not _is_sha256(digest):
        out.append("digest_missing_or_malformed")
    elif not [r for r in out if r in ("non_finite_number", "non_string_key")]:
        if digest != document_digest(d):
            out.append("digest_mismatch")
        elif len(canonical_json(d)) > MAX_DOCUMENT_BYTES:
            out.append("document_too_large")
    return out


def envelope(document: Mapping[str, Any]) -> Dict[str, Any]:
    """The column values migration 0026 stores beside the document. Call only on a document `validate_document` accepted."""
    return {
        "analysis_type": document["analysis_type"],
        "schema_version": document["schema_version"],
        "pipeline_sample_id": document["sample_id"],
        "pipeline_run_id": document["run_id"],
        "section_state": document["section_state"],
        "validation_state": document["validation_status"]["validation_state"],
        "digest_sha256": document["digest_sha256"],
    }


def research_use_only(analysis_type: str, validation_state: str) -> bool:
    """True unless the layer is clinically validated or is the small-variant layer (whose existing reporting basis is a draft for
    mandatory review). Every clinician response carries this flag next to the layer's validation state."""
    return not (validation_state == CLINICALLY_VALIDATED or analysis_type == SMALL_VARIANT)
