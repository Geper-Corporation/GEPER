"""
clinical/patient_summary.py -- the plain-language patient summary of a report (option B1 of docs/india_readiness/50_PATIENT_REPORT_AND_SUMMARY_OPTIONS.md).

PURE: no database, no clock, no environment. It turns a list of (analysis_type, section_state, validation_state) triples into a sealed-able body
made ONLY of the fixed sentences below. Nothing of a document's content reaches the output: no gene, no variant, no classification, no count, no
free text, no model-written text. The set of sentences is closed, so a reviewer can read every word a patient could ever be shown in this file.

EVERY SENTENCE HERE IS PROPOSED WORDING. It is taken from the existing patient explainer (geper/report/bij_explainer.py) and has NOT been approved by a
clinical lead. Changing `TEMPLATE_VERSION` when any sentence changes is what keeps an already sealed summary describing the words that were approved
when it was sealed.

A layer that is not clinically validated for reporting (`genomic_results.research_use_only`) is shown as "no conclusion can be given", never with its
derived state: the same rule the patient explainer applies through the analysis registry.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Dict, Iterable, List, Mapping, Tuple

from clinical import genomic_results as gr

TEMPLATE_VERSION = "patient-summary/1"

# analysis_type -> what was looked at, in plain words (the explainer's patient titles).
LAYER_TITLES: Dict[str, str] = {
    "small_variant": "Small changes in genes",
    "copy_number_variant": "Missing or extra pieces of DNA",
    "structural_variant": "Rearranged pieces of DNA",
    "mitochondrial": "DNA in the cell's energy centres (mitochondria)",
    "repeat_expansion": "Repeated stretches of DNA",
    "rna": "How genes are read (RNA)",
    "methylation": "Chemical tags on DNA (methylation)",
    "roh": "Long stretches of matching DNA",
    "aneuploidy": "Extra or missing whole chromosomes",
}

STATE_TEXT: Dict[str, str] = {
    "positive": (
        "The laboratory found a genetic change in this area that is considered to be, or likely to be, linked to a health "
        "condition. Your clinician will explain what it means for you."
    ),
    "uncertain": (
        "The laboratory found a genetic change in this area, but there is not enough evidence yet to say whether it affects "
        "health. An uncertain result is not a positive result and not a negative result."
    ),
    "negative": (
        "No reportable change was found in the parts of this area that the test could examine. This does not rule out every "
        "genetic cause, because no test examines everything."
    ),
    "unavailable": (
        "A result for this area cannot be given in this report. This is not a negative result: it means no conclusion can be "
        "drawn from this part of the testing."
    ),
    "not_tested": "This area was not part of the testing that was done.",
}

NEXT_STEPS = "Please speak with your clinician about this summary. They will explain what it means for you and what, if anything, happens next."
LIMITS = (
    "This is a short summary written in plain words. It is not your full report and it is not medical advice. "
    "If anything here worries you, please speak with your clinician."
)


def _shown_state(analysis_type: str, section_state: str, validation_state: str) -> str:
    """The state a patient may be shown for one layer: the derived state only for a layer that is clinically validated for reporting."""
    if section_state not in gr.SECTION_STATES:
        return "unavailable"
    if section_state == "not_tested":
        return "not_tested"
    if gr.research_use_only(analysis_type, validation_state):
        return "unavailable"
    return section_state


def build_summary(documents: Iterable[Tuple[str, str, str]], withheld: Iterable[str] = ()) -> Dict[str, Any]:
    """The sealed-able body for one report. `documents` are (analysis_type, section_state, validation_state) of the report's LIVE result documents.
    `withheld` names layers whose engine state is not what the signed report says (a reviewer's upheld disagreement changed a
    classification the fixed sentences cannot describe); each is shown as unavailable, never as the engine's state.
    Raises ValueError on no document, an unknown analysis type, or a duplicate layer: nothing is guessed."""
    withheld = frozenset(withheld)
    seen: Dict[str, Tuple[str, str]] = {}
    for analysis_type, section_state, validation_state in documents:
        if analysis_type not in gr.ANALYSIS_TYPES:
            raise ValueError("unknown analysis type")
        if analysis_type in seen:
            raise ValueError("more than one live result document for an analysis type")
        seen[analysis_type] = (section_state, validation_state)
    if not seen:
        raise ValueError("the report has no result document to summarise")
    items: List[Dict[str, str]] = []
    for analysis_type in gr.ANALYSIS_TYPES:  # fixed order, never the order the database returned
        if analysis_type not in seen:
            continue
        state = "unavailable" if analysis_type in withheld else _shown_state(analysis_type, *seen[analysis_type])
        items.append({"analysis_type": analysis_type, "title": LAYER_TITLES[analysis_type], "state": state, "text": STATE_TEXT[state]})
    return {"template_version": TEMPLATE_VERSION, "items": items, "next_steps": NEXT_STEPS, "limits": LIMITS}


def body_digest(body: Mapping[str, Any]) -> str:
    """SHA-256 (hex) of the body's canonical JSON."""
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest()


def is_well_formed(body: Any) -> bool:
    """True when `body` is exactly a body this module could have built: only closed-set texts, in the fixed order. Used before serving a stored row."""
    if not isinstance(body, dict) or set(body) != {"template_version", "items", "next_steps", "limits"}:
        return False
    if body["template_version"] != TEMPLATE_VERSION or body["next_steps"] != NEXT_STEPS or body["limits"] != LIMITS:
        return False
    items = body["items"]
    if not isinstance(items, list) or not items:
        return False
    order = [i for i in gr.ANALYSIS_TYPES]
    last = -1
    for it in items:
        if not isinstance(it, dict) or set(it) != {"analysis_type", "title", "state", "text"}:
            return False
        at = it["analysis_type"]
        if at not in order or order.index(at) <= last:
            return False
        last = order.index(at)
        if it["title"] != LAYER_TITLES[at] or it["state"] not in STATE_TEXT or it["text"] != STATE_TEXT[it["state"]]:
            return False
    return True
