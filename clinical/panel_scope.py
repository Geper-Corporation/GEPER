"""
clinical/panel_scope.py
───────────────────────
OWNER RULE (QA finding: the ordered panel was never applied): a report is limited to the genes of the test that was ORDERED.
A finding in any other gene is not reported -- not in the review document the signer reads, not in the signed results JSON or
either PDF, not in a LIMS export (which may only export that signed results JSON), and not on the patient portal -- until a
consent for secondary findings exists. No such consent exists in this system today; it is a later opt-in and not part of this
module, so nothing here can widen the scope.

WHAT IS FILTERED, AND WHAT IS NOT. Only what is REPORTED. The stored run document (`interpretations.run_document`), the VCF and
every call stay exactly as they were written: this module never writes anything, it returns a filtered COPY. The approval seal
(`reports.content_hash`) still covers the stored document, and the filter is a pure function of that document and the ordered
test's gene list, which is never edited (a test is only ever retired, see `DataAccess.create_test`), so the same sealed inputs
always give the same report.

THE GENE OF A FINDING. A small variant is in the panel only when the gene symbols the engine wrote for it name at least one
panel gene and nothing else: `interpretation_result.gene_symbol` (what both PDFs print), `interpretation.gene` and
`variant.gene` (what the findings classification lists). Symbols compare case-insensitively. A variant with no gene symbol at
all (intergenic, or an annotation that failed) cannot be shown to be in the panel and is NOT reported. A variant whose symbols
disagree, one in the panel and one not, is not reported either.

THE ANALYSIS LAYERS (`geper-genomic-result/1` documents: CNV, SV, mitochondrial, ROH...). Those are genome-wide and their
findings carry no standard gene field. A layer is reportable within the panel only when every one of its findings names its
gene(s) (`gene_symbol`, `gene`, `genes`, or the same under `locus`, where the small-variant adapter writes it) and all of them
are panel genes; a layer with no findings is reportable. Any other
layer is withheld from the report, whole: its findings cannot be limited to the panel, so none is shown.

WHEN THE ORDER HAS NO PANEL. Every order names a test (`orders.test_id` is NOT NULL) and `create_test` refuses a test with no
gene, so a test with an empty gene list can only be a row written outside this code. Nothing in this system defines a
"whole exome" or "no panel" test, so an empty gene list is NOT read as "report everything": the caller refuses
(`PanelNotRecordedError`) and nothing is reported.

THE DERIVED RUN-LEVEL BLOCK. `findings_classification` (counts, the VUS list with genes, the category statement) was computed
by the engine over EVERY variant, so when any variant is left out it describes findings the report does not contain. The server
cannot recompute it (the clinical service does not import the report stack), so it is dropped from the reportable copy, and the
final renderer recomputes it from the panel's variants (`geper/report/final_render_cli.py`). `negative_result` is KEPT: it is
written only for a run with no reportable variant at all, and its outcome, reasons and not-a-clearance statement are run-level
facts (QC, caller completion, records read) that stay true of any subset of the run's variants; dropping it would drop the
not-a-clearance statement the report must carry. When nothing is left out the stored document is returned unchanged, so a report whose
findings are all in the panel binds and renders exactly as before.

Pure stdlib; no I/O.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, Iterable, List, Mapping, Sequence, Tuple

REPORT_SCOPE_KIND = "ordered_panel"

#: the derived run-level blocks that describe every variant and are dropped when any variant is left out (see the module docstring)
DERIVED_RUN_BLOCKS: Tuple[str, ...] = ("findings_classification",)


class PanelNotRecordedError(ValueError):
    """The ordered test lists no gene, so the report cannot be limited to a panel and is not produced (fail closed)."""


PANEL_NOT_RECORDED = (
    "The ordered test lists no genes, so this report cannot be limited to the ordered panel. Nothing is reported: findings "
    "outside an ordered panel are not reported, and no test in this system means 'report every gene'. Record the test's gene "
    "panel (retire the test and create its successor with its genes) before this report is produced."
)


def normalise_panel(genes: Iterable[Any]) -> frozenset:
    """The panel as a set of upper-case symbols (blank and non-text entries ignored)."""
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
    """Every gene symbol the engine wrote for one variant result (see the module docstring for which fields)."""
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
    """
    The reportable form of a run document for an order whose panel is `genes`, and whether anything was left out.

    Raises PanelNotRecordedError when `genes` is empty. When every variant is in the panel the SAME object is returned (nothing
    copied, nothing changed). Otherwise a deep copy with only the panel's variants, `variant_count` set to their number, and the
    derived run-level blocks dropped. The input is never mutated.
    """
    panel = normalise_panel(genes)
    if not panel:
        raise PanelNotRecordedError(PANEL_NOT_RECORDED)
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


def variant_key_in_document(document: Mapping[str, Any], chrom: str, pos: Any, ref: str, alt: str) -> bool:
    """True when the document holds the variant chrom:pos:ref>alt (chromosome compared without a 'chr' prefix, alleles upper-case)."""

    def bare(value: Any) -> str:
        text = str(value or "").strip().upper()
        return text[3:] if text.startswith("CHR") else text

    for v in document.get("variants") or []:
        var = v.get("variant") if isinstance(v, Mapping) else None
        if not isinstance(var, Mapping):
            continue
        if (
            bare(var.get("chrom")) == bare(chrom)
            and str(var.get("pos")) == str(pos)
            and str(var.get("ref") or "").upper() == str(ref).upper()
            and str(var.get("alt") or "").upper() == str(alt).upper()
        ):
            return True
    return False


def _finding_symbols(finding: Mapping[str, Any]) -> List[str]:
    locus = finding.get("locus")
    locus = locus if isinstance(locus, Mapping) else {}
    return _symbols(
        finding.get("gene_symbol"), finding.get("gene"), finding.get("genes"), locus.get("gene"), locus.get("genes")
    )


def layer_reportable_within_panel(layer_document: Any, genes: Iterable[Any]) -> bool:
    """True when an analysis-layer document can be shown in a report limited to `genes` (see the module docstring)."""
    panel = normalise_panel(genes)
    if not panel or not isinstance(layer_document, Mapping):
        return False
    findings = layer_document.get("findings")
    if findings is None:
        return True
    if not isinstance(findings, Sequence) or isinstance(findings, (str, bytes)):
        return False
    for finding in findings:
        if not isinstance(finding, Mapping):
            return False
        symbols = _finding_symbols(finding)
        if not symbols or any(s not in panel for s in symbols):
            return False
    return True


def report_scope_block(test_id: Any, test_name: str, genes: Sequence[str], withheld_layers: Sequence[str] = ()) -> Dict[str, Any]:
    """The statement a panel-limited report carries: which test, which genes, and what is not reported. It names no finding and no
    count of anything left out, so it says the same whether or not anything outside the panel was found."""
    gene_list = list(genes)
    statement = (
        f"This report is limited to the {len(gene_list)} gene(s) of the ordered test '{test_name}'. Variants in genes outside "
        "this panel are not reported, and this report is not a result for any gene outside it."
    )
    block: Dict[str, Any] = {
        "kind": REPORT_SCOPE_KIND,
        "test_id": str(test_id),
        "test_name": test_name,
        "genes": gene_list,
        "statement": statement,
    }
    if withheld_layers:
        block["layers_not_reported"] = sorted(set(withheld_layers))
        block["layers_statement"] = (
            "Genome-wide analyses whose results cannot be limited to the panel are not reported here: "
            + ", ".join(block["layers_not_reported"])
            + "."
        )
    return block


# ── The small-variant result a panel-limited report states (owner rule, Dec 13: "use panel genes") ──────────────────────────
#
# When variants outside the panel were left out, the engine's small-variant layer state (computed over EVERY variant) may come
# from a gene the report does not contain. The patient summary then states the result of the panel's variants instead, worked
# out exactly as the final renderer recomputes the signed report's findings classification (geper/report/final_render_cli.py
# with geper/report/findings_classification.py::classify_findings), then mapped to a layer state as the small-variant adapter
# maps it (shared/genomic_result.py::small_variant_section_state). The clinical service does not import geper/ or shared/, so the
# two rules are mirrored here in the standard library; clinical/tests/test_owner_rule_patient_summary_panel_genes.py checks both
# mirrors against the originals so they cannot drift.

_PLP = frozenset({"Pathogenic", "Likely Pathogenic"})
_VUS = frozenset({"Uncertain Significance"})
_BENIGN = frozenset({"Benign", "Likely Benign"})
_NEGATIVE_ESTABLISHED = ("no_variants_in_validated_scope", "no_reportable_variants")
#: the engine states a recompute may replace; `unavailable` and `not_tested` are run-level and stay as the engine wrote them
_RECOMPUTABLE_STATES = frozenset({"positive", "uncertain", "negative"})


def _variant_class(variant: Any) -> Any:
    interp = variant.get("interpretation") if isinstance(variant, Mapping) else None
    acmg = interp.get("acmg_evaluation") if isinstance(interp, Mapping) else None
    cls = acmg.get("classification") if isinstance(acmg, Mapping) else None
    return cls if isinstance(cls, str) and cls.strip() else None


def panel_findings_category(document: Mapping[str, Any]) -> str:
    """The findings category of a (panel-limited) run document's variants, with the run's own QC, run status, negative outcome and
    calls not assessed: the category the final renderer writes into the signed report."""
    negative = document.get("negative_result") if isinstance(document.get("negative_result"), Mapping) else {}
    qc = document.get("qc_assessment") or negative.get("qc")
    run_status = document.get("run_status")
    negative_outcome = negative.get("outcome")
    calls_not_assessed = document.get("vcf_calls_not_assessed")
    plp = vus = benign = unclassified = 0
    for variant in document.get("variants") or []:
        cls = _variant_class(variant)
        if cls in _PLP:
            plp += 1
        elif cls in _VUS:
            vus += 1
        elif cls in _BENIGN:
            benign += 1
        else:  # no class, or one this code does not know: never benign
            unclassified += 1
    qc_overall = qc.get("overall") if isinstance(qc, Mapping) else None
    if qc_overall == "fail" or negative_outcome == "qc_failed":
        return "qc_failed"
    if (isinstance(run_status, Mapping) and run_status.get("status") == "degraded") or negative_outcome == "analysis_incomplete":
        return "analysis_incomplete"
    if plp and vus:
        category = "mixed_pathogenic_and_vus"
    elif plp:
        category = "pathogenic_or_likely_pathogenic"
    elif unclassified:
        category = "insufficient_evidence"
    elif vus:
        category = "vus_only"
    elif benign:
        category = "no_reportable_findings"
    else:
        category = "no_findings"
    if category in ("no_reportable_findings", "no_findings") and isinstance(calls_not_assessed, Mapping) and calls_not_assessed.get("total"):
        return "analysis_incomplete"
    return category


def small_variant_state_from_category(category: Any, negative_outcome: Any) -> str:
    """The layer state of a findings category (mirror of shared.genomic_result.small_variant_section_state): a negative only when
    the negative-result pathway itself established one; anything unknown fails closed to `unavailable`."""
    if category in ("pathogenic_or_likely_pathogenic", "mixed_pathogenic_and_vus"):
        return "positive"
    if category in ("vus_only", "insufficient_evidence"):
        return "uncertain"
    if category in ("no_reportable_findings", "no_findings") and negative_outcome in _NEGATIVE_ESTABLISHED:
        return "negative"
    return "unavailable"


def panel_small_variant_state(scoped_document: Any, engine_state: str) -> str:
    """The small-variant state a summary limited to the panel states, given the panel-limited run document and the engine's state
    for the whole run. An engine `unavailable` or `not_tested` is kept (its reasons are run-level); a document that cannot be
    read is `unavailable` (fail closed)."""
    if engine_state not in _RECOMPUTABLE_STATES:
        return engine_state
    if not isinstance(scoped_document, Mapping) or not isinstance(scoped_document.get("variants"), list):
        return "unavailable"
    negative = scoped_document.get("negative_result")
    negative_outcome = negative.get("outcome") if isinstance(negative, Mapping) else None
    return small_variant_state_from_category(panel_findings_category(scoped_document), negative_outcome)
