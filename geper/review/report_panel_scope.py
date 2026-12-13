"""
geper/review/report_panel_scope.py
──────────────────────────────────
IDENTICAL RULE to `clinical/panel_scope.py::scope_run_document` (this tool never imports the clinical package;
`clinical/tests/test_owner_rule_report_ordered_panel_only.py` pins the two to the same answers).

OWNER RULE: a report is limited to the genes of the ordered panel. The server binds an approval to the panel-limited form of the
stored run document, so a run whose local `geper_results.json` holds a variant outside the panel can only be approved by
binding the same panel-limited form. The sign-off tool reads the panel from the server (`report_scope.genes` of the report's
document read) and limits its local document with this function before hashing it. The server still verifies the hash, so a
local document that differs in any other way is refused exactly as before.

Pure stdlib; no I/O. The input is never mutated.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, Iterable, List, Mapping, Tuple

#: the derived run-level blocks the server drops when any variant is left out (clinical/panel_scope.py::DERIVED_RUN_BLOCKS)
DERIVED_RUN_BLOCKS: Tuple[str, ...] = ("findings_classification",)


def normalise_panel(genes: Iterable[Any]) -> frozenset:
    return frozenset(g.strip().upper() for g in genes if isinstance(g, str) and g.strip())


def _symbols(*values: Any) -> List[str]:
    out: List[str] = []
    for value in values:
        if isinstance(value, str):
            if value.strip():
                out.append(value.strip().upper())
        elif isinstance(value, (list, tuple)):
            out.extend(v.strip().upper() for v in value if isinstance(v, str) and v.strip())
    return out


def variant_gene_symbols(variant_result: Any) -> List[str]:
    if not isinstance(variant_result, Mapping):
        return []
    ir = variant_result.get("interpretation_result")
    interp = variant_result.get("interpretation")
    variant = variant_result.get("variant")
    return _symbols(
        ir.get("gene_symbol") if isinstance(ir, Mapping) else None,
        interp.get("gene") if isinstance(interp, Mapping) else None,
        variant.get("gene") if isinstance(variant, Mapping) else None,
    )


def variant_in_panel(variant_result: Any, panel: frozenset) -> bool:
    symbols = variant_gene_symbols(variant_result)
    return bool(symbols) and all(s in panel for s in symbols)


def scope_run_document(document: Mapping[str, Any], genes: Iterable[Any]) -> Tuple[Mapping[str, Any], bool]:
    """The panel-limited form of `document` and whether anything was left out. An empty panel raises ValueError (the server
    refuses such a report too). When every variant is in the panel the SAME object is returned."""
    panel = normalise_panel(genes)
    if not panel:
        raise ValueError("The ordered test lists no genes, so this report cannot be limited to the ordered panel.")
    variants = document.get("variants") if isinstance(document, Mapping) else None
    if not isinstance(variants, list):
        return document, False
    if all(variant_in_panel(v, panel) for v in variants):
        return document, False
    scoped: Dict[str, Any] = copy.deepcopy(dict(document))
    scoped["variants"] = [v for v in scoped["variants"] if variant_in_panel(v, panel)]
    if "variant_count" in scoped:
        scoped["variant_count"] = len(scoped["variants"])
    for key in DERIVED_RUN_BLOCKS:
        scoped.pop(key, None)
    return scoped, True
