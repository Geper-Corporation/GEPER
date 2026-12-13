"""
geper/review/report_binding.py
──────────────────────────
IDENTICAL COPY of `clinical/report_binding.py` (this tool never imports the clinical package; `clinical/tests/test_stab_overnight_report_workflow.py`
pins the two to the same answers). RPT-01 (founder decision): the report the SERVER stores and the report the PDF is rendered from must be the same document, and
the server verifies that before it accepts a sign-off.

`document_binding_sha256` is the ONE definition of "the same document". The server computes it from the interpretation's stored
`run_document`; the sign-off tool (`geper/review/report_binding.py`, an identical copy that does not import this package) computes
it from the local `geper_results.json` it is about to render. A parity test pins the two copies to the same answers.

What it ignores, and why: the fields the sign-off itself writes (`review_status`, `reviewed_by`, `reviewed_at`, `content_hash`, `content_hash_version`, `patient_meta_sha256`)
and the clinician overrides layered on a variant (`overrides`, `clinician_override`), which the platform stores as reviewer
claims rather than in the run document. It also ignores `report_scope`, the ordered-panel scope the server's final render writes
into the signed JSON (clinical/panel_scope.py): the server derives it from the ordered test, it is not engine output, and the
stored run document never carries it. Everything else (the engine's output) is hashed, in a canonical form (sorted keys,
compact separators, UTF-8).
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any, Dict, List

_SIGNOFF_KEYS = (
    "review_status",
    "reviewed_by",
    "reviewed_at",
    "content_hash",
    "content_hash_version",
    "patient_meta_sha256",
    "report_scope",
)


def binding_document(document: Dict[str, Any]) -> Dict[str, Any]:
    """A copy of `document` without the fields a sign-off, an override or the final render's panel scope adds."""
    clean = copy.deepcopy(document)
    for key in _SIGNOFF_KEYS:
        clean.pop(key, None)
    for variant in clean.get("variants") or []:
        if not isinstance(variant, dict):
            continue
        variant.pop("overrides", None)
        candidate = variant.get("candidate_interpretation")
        if isinstance(candidate, dict):
            acmg = candidate.get("acmg_classification")
            if isinstance(acmg, dict):
                acmg.pop("clinician_override", None)
    return clean


def binding_canonical(document: Dict[str, Any]) -> str:
    """The canonical text of `binding_document(document)`: exactly the bytes `document_binding_sha256` hashes."""
    return json.dumps(binding_document(document), sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def document_binding_sha256(document: Dict[str, Any]) -> str:
    """SHA-256 (hex) of the canonical form of `binding_document(document)`."""
    return hashlib.sha256(binding_canonical(document).encode("utf-8")).hexdigest()


# ── The review a sign-off saw (route 3 of the staff UI plan; PENDING SIGN-OFF REVIEW before real use) ──
#
# `claims_canonical` is the ONE text form of a report's reviewer claims, and `claims_digest` its SHA-256. The server builds the list
# (`DataAccess.read_report_document`, every claim recorded on THE REPORT, oldest first, each with its id) and returns both; a signer's
# client returns the digest with the approval, and the server refuses the approval if the claims have changed since (a claim added,
# or one superseded, after the signer read them). The list is passed in already shaped: plain JSON values (strings, None, numbers,
# lists and dicts), timestamps as the server's UTC ISO-8601 text.


def claims_canonical(claims: List[Dict[str, Any]]) -> str:
    """The canonical text of a claim list (sorted keys, compact separators, UTF-8). Order is the caller's: oldest first."""
    return json.dumps(list(claims), sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def claims_digest(claims: List[Dict[str, Any]]) -> str:
    """SHA-256 (hex) of `claims_canonical(claims)`."""
    return hashlib.sha256(claims_canonical(claims).encode("utf-8")).hexdigest()
