"""Adapter: the existing small-variant pipeline's outputs -> ``geper-genomic-result/1`` (analysis_type ``small_variant``).

Inputs (what ``geper/pipeline/orchestrator.py`` already writes; nothing new is produced upstream)
  * ``geper_results.json`` (``report/json_builder.py``), or the negative-result document that the orchestrator writes in its
    place when the VCF has no records (``report/negative_result.py``, ``report_type == "negative_result"``);
  * optionally a separate negative-result document (its outcome is cross-checked against any embedded one);
  * optionally the caller manifest (``shared/caller_manifest.py``), validated here against the VCF when the VCF is supplied;
  * optionally the QC metrics JSON the run was given (cross-checked against the values the document recorded).

What is copied, never recomputed
  * each finding's ACMG class: ``variant["interpretation"]["acmg_evaluation"]["classification"]`` (the same field
    ``report/findings_classification.py::variant_class`` reads). P/LP -> positive, VUS -> uncertain, B/LB -> benign, anything
    else (missing, error, unknown word) -> unclassified, which is never benign;
  * the criteria the ACMG engine marked triggered / not_triggered / not_evaluated (carried in the finding's interpretation and
    as per-source evidence entries);
  * the QC verdicts ``report/negative_result.py::evaluate_qc`` recorded (``qc_assessment`` or ``negative_result.qc``), with
    the threshold only when it was EXPLICITLY configured;
  * the findings category (``findings_classification.category``) and negative outcome (``negative_result.outcome``).

The cross-check that makes this fail closed
  The shared format derives a section state from the document's facts (``shared.genomic_result.derive_section_state``). The
  existing pipeline has its own answer, read by ``shared.genomic_result.small_variant_section_state(category, outcome)``.
  The adapter computes both. If they differ, or the per-class counts the pipeline recorded differ from the findings read
  here, the document carries a FAILED QC metric ``existing_pathway_agreement`` and its section state is therefore
  ``unavailable``; the disagreement is written into ``limitations``. A disagreement is never resolved in either direction.

What this does not do
  It does not call variants, does not evaluate ACMG criteria, does not apply QC thresholds of its own, and does not decide
  whether a result may be shown to anyone (``shared.analysis_registry.presented_section_state`` does).

Pure stdlib + ``shared/``; reads files only in ``adapt_files``; no network.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from shared import analysis_registry as ar
from shared import caller_manifest as cm
from shared import genomic_result as gr

ADAPTER_NAME = "geper.engines.small_variant"
ADAPTER_VERSION = "1.0.0"
ACMG_SCHEME = "ACMG/AMP 2015 (Richards et al.), points combination (Tavtigian et al.)"
ACMG_RULESET = "geper/pipeline/acmg_rules.py ACMGRuleEngine"
AGREEMENT_METRIC = "existing_pathway_agreement"
QC_FILE_METRIC = "qc_metrics_file_agrees_with_document"
_AGREEMENT_SOURCE = (
    "geper/engines/small_variant/adapter.py: derive_section_state must equal small_variant_section_state(findings "
    "category, negative outcome) and the recorded class counts must equal the findings; any disagreement fails closed"
)
_QC_FILE_SOURCE = "geper/engines/small_variant/adapter.py: every measured value in the supplied QC metrics JSON must equal the value the run recorded"

# The class words report/findings_classification.py uses (test_engine_small_variant_alignment.py pins them to that module).
PLP_CLASSES = frozenset({"Pathogenic", "Likely Pathogenic"})
VUS_CLASSES = frozenset({"Uncertain Significance"})
BENIGN_CLASSES = frozenset({"Benign", "Likely Benign"})

# geper/pipeline/vcf_parser.py skip reasons that mean the record itself is malformed (the rest are valid VCF the small-variant
# pipeline does not analyse: symbolic/structural alleles, '*', breakends ...).
INVALID_SKIP_REASONS = frozenset({"invalid_position", "missing_ref_alt", "invalid_allele_sequence"})

# geper/report/negative_result.py QC_METRICS (pinned by test_engine_small_variant_integration.py)
RUN_QC_METRICS = ("mean_coverage_depth", "bases_at_20x", "q30_score")

MITOCHONDRIAL_CONTIGS = frozenset({"M", "MT", "CHRM", "CHRMT"})

UNANALYSED_SCOPE = (
    (
        "structural_variants",
        "Structural variants and copy-number changes are not called by the small-variant pipeline.",
    ),
    ("repeat_expansions", "Repeat expansions are not genotyped by the small-variant pipeline."),
    (
        "deep_intronic_and_regulatory",
        "Deep-intronic and regulatory variants are not interpreted beyond splice prediction.",
    ),
    (
        "low_level_mosaicism",
        "Low-level mosaic variants below the caller's alternate-fraction floor are not called "
        "(kim_pipeline FreeBayes --min-alternate-fraction; see docs/engines/ADDITIONAL_CAPABILITIES.md).",
    ),
    (
        "uncalled_regions",
        "Regions without a variant call are not distinguished from regions without coverage; per-region callability "
        "was not assessed.",
    ),
)


class AdapterRefusal(ValueError):
    """The inputs cannot be expressed as a valid document (contradictory identity, assembly, checksum, malformed input).
    ``reasons`` are machine codes. Nothing is repaired or defaulted."""

    def __init__(self, reasons: Sequence[str]) -> None:
        self.reasons = list(reasons)
        super().__init__("small-variant adapter refused: " + ", ".join(self.reasons))


@dataclass(frozen=True)
class InputFile:
    role: str
    name: str
    sha256: str
    size_bytes: Optional[int]

    def to_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"role": self.role, "name": self.name, "sha256": self.sha256}
        if self.size_bytes is not None:
            out["size_bytes"] = self.size_bytes
        return out


def _m(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _canonical_sha256(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str).encode("ascii")
    ).hexdigest()


def category_for_class(classification: Any) -> str:
    """The shared interpretation category of an ACMG class word, without reinterpreting it."""
    if classification in PLP_CLASSES:
        return gr.CATEGORY_POSITIVE
    if classification in VUS_CLASSES:
        return gr.CATEGORY_UNCERTAIN
    if classification in BENIGN_CLASSES:
        return gr.CATEGORY_BENIGN
    return gr.CATEGORY_UNCLASSIFIED


def _class_of(variant: Mapping[str, Any]) -> Optional[str]:
    acmg = _m(_m(variant.get("interpretation")).get("acmg_evaluation"))
    cls = acmg.get("classification")
    return cls if isinstance(cls, str) and cls.strip() else None


def finding_id_for(variant_dict: Mapping[str, Any]) -> str:
    """Stable finding id of one variant record: ``chrom:pos:ref>alt`` exactly as the pipeline recorded it."""
    return f"{variant_dict.get('chrom')}:{variant_dict.get('pos')}:{variant_dict.get('ref')}>{variant_dict.get('alt')}"


def _is_mito(chrom: Any) -> bool:
    return isinstance(chrom, str) and chrom.upper() in MITOCHONDRIAL_CONTIGS


# ── provenance ───────────────────────────────────────────────────────────────────────────────────────────────────────────────

_PROV_KEYS = ("source", "status", "version", "release_date", "content_hash", "hash_algorithm", "notes")


def _map_provenance(entries: Any) -> List[Dict[str, Any]]:
    """The run's DataSourceProvenance records in the shared subset. A status the shared format does not know becomes
    ``unknown`` with the original value in ``notes``; a record that needs notes and has none gets an explicit one."""
    out: List[Dict[str, Any]] = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("source"), str) or not entry["source"].strip():
            continue
        rec: Dict[str, Any] = {k: entry.get(k) for k in _PROV_KEYS}
        rec["source"] = entry["source"].strip()
        for extra in ("retrieval", "query_timestamp", "endpoint"):
            if entry.get(extra) is not None:
                rec[extra] = entry.get(extra)
        if rec["status"] not in gr.PROVENANCE_STATUSES:
            rec["notes"] = f"status {rec['status']!r} recorded by the run is not a known provenance status. " + str(
                rec.get("notes") or ""
            )
            rec["status"] = "unknown"
        if rec["status"] in ("unknown", "timestamp_only") and not (
            isinstance(rec["notes"], str) and rec["notes"].strip()
        ):
            rec["notes"] = "The run recorded no explanation for this status."
        if isinstance(rec["notes"], str):
            rec["notes"] = rec["notes"].strip()
        if rec.get("content_hash") is not None and not rec.get("hash_algorithm"):
            rec["hash_algorithm"] = "unrecorded"
        out.append(rec)
    return out


def _match_provenance(cited: str, run_prov: Sequence[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
    c = cited.lower()
    exact = [p for p in run_prov if str(p.get("source", "")).lower() == c]
    if exact:
        return exact[0]
    loose = [p for p in run_prov if str(p.get("source", "")).lower().startswith(c)]
    return loose[0] if len(loose) == 1 else None


def _criteria(acmg: Mapping[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    def rows(key: str) -> List[Dict[str, Any]]:
        out = []
        for c in acmg.get(key) or []:
            if isinstance(c, Mapping) and isinstance(c.get("code"), str):
                row: Dict[str, Any] = {"code": c["code"], "strength": c.get("strength")}
                if c.get("category") is not None:
                    row["not_evaluated_category"] = c.get("category")
                row["evidence_sources"] = [s for s in (c.get("evidence_sources") or []) if isinstance(s, str)]
                out.append(row)
        return out

    return {
        "met": rows("triggered_criteria"),
        "not_met": rows("not_triggered_criteria"),
        "not_evaluated": rows("not_evaluated_criteria"),
    }


def _finding_evidence(
    criteria: Mapping[str, List[Dict[str, Any]]], run_prov: Sequence[Mapping[str, Any]]
) -> List[Dict[str, Any]]:
    """One provenance-shaped entry per data source an evaluated criterion cites, with the criteria that cite it."""
    cited: Dict[str, Dict[str, List[str]]] = {}
    for status in ("met", "not_met"):
        for row in criteria[status]:
            for src in row["evidence_sources"]:
                cited.setdefault(src, {"met": [], "not_met": []})[status].append(row["code"])
    out: List[Dict[str, Any]] = []
    for src in sorted(cited):
        match = _match_provenance(src, run_prov)
        if match is not None:
            entry = {k: match.get(k) for k in _PROV_KEYS if k in match}
            entry["run_provenance_source"] = match.get("source")
            entry["source"] = src
        else:
            entry = {
                "source": src,
                "status": "unknown",
                "notes": "Cited by the ACMG engine for this variant; no record with this name in the run's provenance block.",
            }
        entry["criteria_met"] = sorted(set(cited[src]["met"]))
        entry["criteria_not_met"] = sorted(set(cited[src]["not_met"]))
        out.append(entry)
    return out


# ── QC ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────────


def _qc_metrics_from_assessment(assessment: Mapping[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    raw_metrics = assessment.get("metrics")
    metrics: Mapping[str, Any] = raw_metrics if isinstance(raw_metrics, Mapping) else {}
    for name in sorted(metrics):
        m = _m(metrics[name])
        threshold = m.get("threshold")
        configured = m.get("threshold_configured") is True and isinstance(threshold, (int, float))
        verdict = m.get("verdict") if m.get("verdict") in gr.QC_VERDICTS else gr.QC_NOT_ASSESSED
        if verdict != gr.QC_NOT_ASSESSED and not configured:
            verdict = gr.QC_NOT_ASSESSED  # a verdict without an explicit threshold is not a verdict
        out.append(
            {
                "name": str(name),
                "value": m.get("value"),
                "threshold": threshold if configured else None,
                "comparison": ">=",
                "threshold_source": (
                    f"GEPER_{'QC_' + str(name).upper()}_PASS_MIN (explicitly configured; recorded by "
                    "geper/report/negative_result.py::evaluate_qc)"
                )
                if configured
                else None,
                "verdict": verdict,
                "status": m.get("status"),
            }
        )
    return out


def _qc_file_values(raw: Mapping[str, Any]) -> Dict[str, Optional[float]]:
    out: Dict[str, Optional[float]] = {}
    for key, entry in raw.items():
        value = entry.get("value") if isinstance(entry, Mapping) else entry
        status = entry.get("status", "found") if isinstance(entry, Mapping) else "found"
        out[str(key)] = _num(value) if status == "found" else None
    return out


def _num(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _overall(metrics: Sequence[Mapping[str, Any]]) -> str:
    if any(m.get("verdict") == gr.QC_FAIL for m in metrics):
        return gr.QC_FAIL
    if metrics and all(m.get("verdict") == gr.QC_PASS for m in metrics):
        return gr.QC_PASS
    return gr.QC_NOT_ASSESSED


# ── core ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────


def _record_counts(not_analysed: Any) -> Tuple[int, int, List[str]]:
    """(unsupported, invalid, problems) from geper/pipeline/vcf_parser.py::unanalysed_summary."""
    if not_analysed is None:
        return 0, 0, []
    if not isinstance(not_analysed, Mapping):
        return 0, 1, ["vcf_records_not_analysed_malformed"]
    by_reason = not_analysed.get("by_reason")
    unsupported = invalid = 0
    if isinstance(by_reason, Mapping) and by_reason:
        for reason, n in by_reason.items():
            if not isinstance(n, int) or isinstance(n, bool) or n < 0:
                return 0, 1, [f"vcf_records_not_analysed_count_invalid:{reason}"]
            if reason in INVALID_SKIP_REASONS:
                invalid += n
            else:
                unsupported += n
        return unsupported, invalid, []
    total = not_analysed.get("total")
    if isinstance(total, int) and not isinstance(total, bool) and total >= 0:
        return total, 0, []  # counts without reasons: not analysed, reason unknown
    return 0, 1, ["vcf_records_not_analysed_malformed"]


def _not_assessed_count(summary: Any) -> Tuple[int, List[str]]:
    """(count, problems) from geper/pipeline/vcf_parser.py::not_assessed_summary: no-call genotypes and FILTER-failed records."""
    if summary is None:
        return 0, []
    if not isinstance(summary, Mapping):
        return 0, ["vcf_calls_not_assessed_malformed"]
    total = summary.get("total")
    if not isinstance(total, int) or isinstance(total, bool) or total < 0:
        return 0, ["vcf_calls_not_assessed_malformed"]
    return total, []


def _negative_block(doc: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    block = doc.get("negative_result")
    return block if isinstance(block, Mapping) else None


def adapt_results(
    results: Mapping[str, Any],
    *,
    results_input: Optional[InputFile] = None,
    negative_result: Optional[Mapping[str, Any]] = None,
    negative_result_input: Optional[InputFile] = None,
    caller_manifest: Optional[Mapping[str, Any]] = None,
    caller_manifest_input: Optional[InputFile] = None,
    vcf_path: Optional[str] = None,
    qc_metrics: Optional[Mapping[str, Any]] = None,
    qc_metrics_input: Optional[InputFile] = None,
    sample_id: Optional[str] = None,
    run_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the ``small_variant`` document for one run. Raises ``AdapterRefusal`` when identity, assembly or input checksums
    contradict each other or the input is not a geper results / negative-result document."""
    if not isinstance(results, Mapping):
        raise AdapterRefusal(["results_not_a_mapping"])
    is_negative_doc = results.get("report_type") == "negative_result"
    variants = results.get("variants")
    if not isinstance(variants, list):
        raise AdapterRefusal(["variants_missing_or_not_a_list"])
    refusals: List[str] = []
    limitations: List[str] = []
    manifest = caller_manifest if isinstance(caller_manifest, Mapping) else None
    if caller_manifest is not None and manifest is None:
        refusals.append("caller_manifest_not_a_mapping")

    # ── assembly and reference ─────────────────────────────────────────────────────────────────────────────────────────────
    assembly = results.get("assembly")
    if assembly not in gr.ASSEMBLIES:
        refusals.append(f"assembly_not_declared_or_unsupported:{assembly}")
    m_ref = _m(_m(manifest).get("reference"))
    if m_ref.get("assembly") is not None and m_ref.get("assembly") != assembly:
        refusals.append(f"assembly_conflict:results={assembly}:caller_manifest={m_ref.get('assembly')}")
    if negative_result is not None:
        if not isinstance(negative_result, Mapping) or negative_result.get("report_type") != "negative_result":
            refusals.append("negative_result_document_malformed")
        elif negative_result.get("assembly") != assembly:
            refusals.append(f"assembly_conflict:results={assembly}:negative_result={negative_result.get('assembly')}")

    # ── identity ────────────────────────────────────────────────────────────────────────────────────────────────────────────
    vcf_samples = [s for s in (results.get("vcf_samples") or []) if isinstance(s, str)]
    m_sample = _m(manifest).get("sample_id")
    if sample_id is None:
        if isinstance(m_sample, str) and m_sample:
            sample_id = m_sample
        elif len(vcf_samples) == 1:
            sample_id = vcf_samples[0]
        elif len(vcf_samples) > 1:
            refusals.append("multi_sample_vcf_requires_explicit_sample_id")
        else:
            refusals.append("sample_id_unknown")
    if sample_id is not None:
        if isinstance(m_sample, str) and m_sample and m_sample != sample_id:
            refusals.append("sample_id_conflict:caller_manifest")
        if vcf_samples and sample_id not in vcf_samples:
            refusals.append("sample_id_not_in_vcf_header")
    m_run = _m(manifest).get("run_id")
    if run_id is None:
        if isinstance(m_run, str) and m_run:
            run_id = m_run
        elif results_input is not None:
            run_id = f"geper-results-{results_input.sha256[:16]}"
        else:
            run_id = f"geper-results-{_canonical_sha256(results)[:16]}"
    elif isinstance(m_run, str) and m_run and m_run != run_id:
        refusals.append("run_id_conflict:caller_manifest")

    # ── input identities ────────────────────────────────────────────────────────────────────────────────────────────────────
    vcf_candidates: Dict[str, str] = {}
    m_out = _m(_m(manifest).get("output"))
    if isinstance(m_out.get("vcf_sha256"), str):
        vcf_candidates["caller_manifest"] = m_out["vcf_sha256"]
    vcf_size: Optional[int] = m_out.get("vcf_size_bytes") if isinstance(m_out.get("vcf_size_bytes"), int) else None
    if vcf_path is not None:
        if not os.path.isfile(vcf_path):
            refusals.append("vcf_path_missing")
        else:
            vcf_candidates["computed_from_vcf"] = cm.sha256_file(vcf_path)
            vcf_size = os.path.getsize(vcf_path)
    fp_sha = _m(results.get("run_fingerprint")).get("vcf_sha256")
    if isinstance(fp_sha, str):
        vcf_candidates["run_fingerprint"] = fp_sha
    if len(set(vcf_candidates.values())) > 1:
        refusals.append("vcf_checksum_conflict:" + ",".join(f"{k}={v[:12]}" for k, v in sorted(vcf_candidates.items())))
    if refusals:
        raise AdapterRefusal(refusals)
    assert isinstance(sample_id, str) and isinstance(assembly, str)

    inputs: List[Dict[str, Any]] = []
    if vcf_candidates:
        vcf_name = m_out.get("vcf_name") or os.path.basename(str(vcf_path or results.get("input_vcf") or "input.vcf"))
        sha_source = sorted(vcf_candidates)[0] if "caller_manifest" not in vcf_candidates else "caller_manifest"
        inputs.append(
            {
                **InputFile(
                    "variant_calls_vcf", str(vcf_name), next(iter(set(vcf_candidates.values()))), vcf_size
                ).to_dict(),
                "sha256_source": sha_source,
                "sha256_agreeing_sources": sorted(vcf_candidates),
            }
        )
    else:
        limitations.append(
            "The input VCF's checksum is unknown: no caller manifest, VCF file or run fingerprint was supplied."
        )
    results_input = results_input or InputFile(
        "interpretation_results", "geper_results.json (canonical JSON digest)", _canonical_sha256(results), None
    )
    inputs.append(results_input.to_dict())
    for extra in (negative_result_input, caller_manifest_input, qc_metrics_input):
        if extra is not None:
            inputs.append(extra.to_dict())

    # ── completion ──────────────────────────────────────────────────────────────────────────────────────────────────────────
    completion_reasons: List[str] = []
    attested_by: List[str] = []
    neg_block = _negative_block(results)
    if manifest is not None and vcf_path is not None:
        verdict = cm.validate_manifest(
            manifest,
            vcf_path=vcf_path,
            expected_sample_id=sample_id,
            expected_run_id=run_id,
            expected_assembly=assembly,
        )
        if verdict.valid:
            attested_by.append(
                f"caller manifest {cm.SCHEMA_VERSION} validated against the VCF by this adapter "
                f"(digest {str(_m(manifest.get('integrity')).get('digest_sha256'))[:16]})"
            )
        else:
            completion_reasons.extend(f"caller_manifest_invalid:{r}" for r in verdict.reasons)
    else:
        recorded = _m(_m(neg_block).get("analysis")).get("caller_attestation") if neg_block else None
        if isinstance(recorded, Mapping) and recorded.get("valid") is True:
            attested_by.append(
                "caller manifest validated by the run itself (negative_result.analysis.caller_attestation)"
            )
        elif manifest is not None:
            completion_reasons.append("caller_manifest_supplied_without_vcf:cannot_validate")
        else:
            completion_reasons.append("caller_completion_not_attested")
    if results.get("run_complete") is not True:
        completion_reasons.append("run_complete_not_true")
    if not is_negative_doc:
        status = _m(results.get("run_status")).get("status")
        if status != "complete":
            completion_reasons.append(f"run_status:{status}")
            completion_reasons.extend(f"run_degraded:{r}" for r in (_m(results.get("run_status")).get("reasons") or []))
    if completion_reasons:
        completion: Dict[str, Any] = {"status": gr.COMPLETION_NOT_ATTESTED, "reasons": completion_reasons}
    else:
        completion = {
            "status": gr.COMPLETION_COMPLETED,
            "attested_by": "; ".join(attested_by + ["geper_results run_complete=true"]),
        }

    # ── QC ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────
    assessment = results.get("qc_assessment")
    if not isinstance(assessment, Mapping) and neg_block is not None:
        assessment = neg_block.get("qc")
    qc_metrics_out: List[Dict[str, Any]] = []
    if isinstance(assessment, Mapping):
        qc_metrics_out = _qc_metrics_from_assessment(assessment)
    else:
        qc_metrics_out = [
            {
                "name": name,
                "value": None,
                "threshold": None,
                "comparison": ">=",
                "threshold_source": None,
                "verdict": gr.QC_NOT_ASSESSED,
                "status": "not_recorded_by_the_run",
            }
            for name in RUN_QC_METRICS
        ]
        limitations.append("The run recorded no QC assessment; QC is not assessed (the adapter applies no thresholds).")
    if qc_metrics is not None:
        file_values = _qc_file_values(qc_metrics) if isinstance(qc_metrics, Mapping) else {}
        recorded_values = {m["name"]: _num(m.get("value")) for m in qc_metrics_out}
        mismatches = sorted(k for k, v in file_values.items() if v is not None and recorded_values.get(k) != v)
        if not isinstance(qc_metrics, Mapping):
            mismatches = ["qc_metrics_file_not_an_object"]
        qc_metrics_out.append(
            {
                "name": QC_FILE_METRIC,
                "value": 0 if mismatches else 1,
                "threshold": 1,
                "comparison": ">=",
                "threshold_source": _QC_FILE_SOURCE,
                "verdict": gr.QC_FAIL if mismatches else gr.QC_PASS,
                "mismatched_metrics": mismatches,
            }
        )
        if mismatches:
            limitations.append(
                "The supplied QC metrics JSON does not match what the run recorded for: " + ", ".join(mismatches) + "."
            )

    # ── findings ────────────────────────────────────────────────────────────────────────────────────────────────────────────
    run_prov = _map_provenance(results.get("provenance"))
    findings: List[Dict[str, Any]] = []
    seen: Dict[str, int] = {}
    class_counts = {
        "pathogenic_or_likely_pathogenic": 0,
        "uncertain_significance": 0,
        "benign_or_likely_benign": 0,
        "unclassified": 0,
    }
    non_pass = 0
    for index, variant in enumerate(variants):
        vd = _m(variant.get("variant")) if isinstance(variant, Mapping) else {}
        if not vd or not all(vd.get(k) not in (None, "") for k in ("chrom", "pos", "ref", "alt")):
            raise AdapterRefusal([f"variant_result_malformed:{index}"])
        assert isinstance(variant, Mapping)
        cls = _class_of(variant)
        category = category_for_class(cls)
        class_counts[
            {
                gr.CATEGORY_POSITIVE: "pathogenic_or_likely_pathogenic",
                gr.CATEGORY_UNCERTAIN: "uncertain_significance",
                gr.CATEGORY_BENIGN: "benign_or_likely_benign",
                gr.CATEGORY_UNCLASSIFIED: "unclassified",
            }[category]
        ] += 1
        acmg = _m(_m(variant.get("interpretation")).get("acmg_evaluation"))
        criteria = _criteria(acmg)
        fid = finding_id_for(vd)
        seen[fid] = seen.get(fid, 0) + 1
        if seen[fid] > 1:
            fid = f"{fid}#{seen[fid]}"
        filt = vd.get("filter")
        call_status = gr.CALL_DETECTED if filt == "PASS" else gr.CALL_UNCERTAIN
        if call_status != gr.CALL_DETECTED:
            non_pass += 1
        interp = _m(variant.get("interpretation"))
        gene = interp.get("gene") or _m(variant.get("interpretation_result")).get("gene_symbol") or vd.get("gene")
        findings.append(
            {
                "finding_id": fid,
                "locus": {
                    "chrom": vd.get("chrom"),
                    "pos": vd.get("pos"),
                    "ref": vd.get("ref"),
                    "alt": vd.get("alt"),
                    "assembly": assembly,
                    "gene": gene,
                    "compartment": "mitochondrial" if _is_mito(vd.get("chrom")) else "nuclear",
                },
                "call_status": call_status,
                "call_status_basis": f"VCF FILTER={filt!r}"
                + ("" if call_status == gr.CALL_DETECTED else " (only PASS is a detected call)"),
                "interpretation": {
                    "scheme": ACMG_SCHEME,
                    "classification": cls,
                    "category": category,
                    "ruleset": ACMG_RULESET,
                    "source_field": "variants[].interpretation.acmg_evaluation.classification",
                    "net_points": acmg.get("net_points"),
                    "interpretation_outcome": acmg.get("interpretation_outcome"),
                    "review_required_reasons": list(acmg.get("review_required_reasons") or []),
                    "criteria_met": [r["code"] for r in criteria["met"]],
                    "criteria_not_met": [r["code"] for r in criteria["not_met"]],
                    "criteria_not_evaluated": [
                        {"code": r["code"], "category": r.get("not_evaluated_category")}
                        for r in criteria["not_evaluated"]
                    ],
                    "acmg_engine_error": acmg.get("error"),
                },
                "evidence": _finding_evidence(criteria, run_prov),
                "raw_record": {
                    k: vd.get(k) for k in ("chrom", "pos", "id", "ref", "alt", "qual", "filter", "variant_type")
                },
            }
        )
    if non_pass:
        limitations.append(
            f"{non_pass} call(s) without FILTER=PASS are reported as uncertain calls; their interpretation is never promoted "
            "to a positive section state."
        )

    unsupported, invalid, count_problems = _record_counts(results.get("vcf_records_not_analysed"))
    # RULE: calls the sequencer could not make (no-call GT, FILTER not PASS) were not analysed. They are valid VCF records
    # the pipeline did not assess, so they count as unsupported: the section can then never be negative.
    not_assessed, not_assessed_problems = _not_assessed_count(results.get("vcf_calls_not_assessed"))
    count_problems = list(count_problems) + not_assessed_problems
    unsupported += not_assessed
    if not_assessed:
        limitations.append(
            f"{not_assessed} call(s) were not assessed (no-call genotype or failed FILTER); they are not findings and are "
            "never read as negative. See vcf_calls_not_assessed in the results."
        )
    detected = sum(1 for f in findings if f["call_status"] == gr.CALL_DETECTED)
    record_counts = {
        gr.CALL_DETECTED: detected,
        gr.CALL_UNCERTAIN: len(findings) - detected,
        gr.CALL_UNSUPPORTED: unsupported,
        gr.CALL_INVALID: invalid,
    }
    if unsupported or invalid:
        limitations.append(
            f"{unsupported + invalid} VCF record(s) were not analysed by the small-variant pipeline "
            f"({unsupported} unsupported, {invalid} invalid); see vcf_records_not_analysed in the results."
        )

    # ── scope ───────────────────────────────────────────────────────────────────────────────────────────────────────────────
    scope_text = _m(_m(neg_block).get("analysis")).get("scope") if neg_block else None
    analysed_scope = [
        {
            "kind": "genome",
            "id": f"{assembly}:small_variant_records_in_input_vcf",
            "description": scope_text
            or "SNV, indel and MNV records present in the supplied VCF; regions without calls are not distinguished from "
            "regions without coverage.",
        }
    ]
    unanalysed_scope = [{"kind": "genome", "id": i, "reason": r} for i, r in UNANALYSED_SCOPE]
    if not_assessed:
        unanalysed_scope.append(
            {
                "kind": "genome",
                "id": "vcf_calls_not_assessed",
                "reason": f"{not_assessed} call(s) the sequencer could not make (no-call genotype or failed FILTER).",
            }
        )
    if unsupported or invalid:
        unanalysed_scope.append(
            {
                "kind": "genome",
                "id": "vcf_records_not_analysed",
                "reason": f"{unsupported} unsupported and {invalid} invalid VCF record(s) skipped by the VCF parser.",
            }
        )

    # ── the existing pathway's own answer ───────────────────────────────────────────────────────────────────────────────────
    fc = _m(results.get("findings_classification"))
    fc_category = fc.get("category") if isinstance(fc.get("category"), str) else None
    outcomes: Dict[str, Optional[str]] = {}
    if neg_block is not None:
        outcomes["embedded"] = neg_block.get("outcome")
    if isinstance(negative_result, Mapping):
        outcomes["separate_document"] = _m(negative_result.get("negative_result")).get("outcome")
    disagreements: List[str] = list(count_problems)
    neg_outcome: Optional[str] = None
    if len(set(outcomes.values())) > 1:
        disagreements.append("negative_outcome_conflict:" + ",".join(f"{k}={v}" for k, v in sorted(outcomes.items())))
    elif outcomes:
        neg_outcome = next(iter(outcomes.values()))
    existing_state, existing_reasons = gr.small_variant_section_state(fc_category, neg_outcome)

    recorded_counts = fc.get("counts")
    if isinstance(recorded_counts, Mapping):
        diff = sorted(k for k in class_counts if recorded_counts.get(k) != class_counts[k])
        if diff:
            disagreements.append("findings_classification_counts_differ:" + ",".join(diff))
    elif fc:
        disagreements.append("findings_classification_counts_missing")

    sequencing_qc = list(qc_metrics_out)
    draft = {
        "performed": True,
        "qc": {"verdict": _overall(sequencing_qc), "metrics": sequencing_qc},
        "completion": completion,
        "inputs": inputs,
        "analysed_scope": analysed_scope,
        "record_counts": record_counts,
        "findings": findings,
    }
    derived_state, derived_reasons = gr.derive_section_state(draft)
    if derived_state != existing_state:
        disagreements.append(
            f"section_state_differs:shared_derivation={derived_state}:existing_pathway={existing_state}"
        )
    agreement = {
        "name": AGREEMENT_METRIC,
        "value": 0 if disagreements else 1,
        "threshold": 1,
        "comparison": ">=",
        "threshold_source": _AGREEMENT_SOURCE,
        "verdict": gr.QC_FAIL if disagreements else gr.QC_PASS,
        "existing_pathway": {
            "findings_category": fc_category,
            "negative_result_outcome": neg_outcome,
            "section_state": existing_state,
            "reasons": existing_reasons,
        },
        "shared_derivation": {"section_state": derived_state, "reasons": derived_reasons},
        "disagreements": disagreements,
    }
    if disagreements:
        limitations.append(
            "Fail-closed: the shared derivation and the existing small-variant pathway do not agree ("
            + "; ".join(disagreements)
            + "). The section is unavailable until the discrepancy is resolved by a reviewer."
        )
    qc_all = sequencing_qc + [agreement]

    registry_row = ar.capability(gr.SMALL_VARIANT)
    limitations = list(registry_row.limitations) + _existing_limitations(results, negative_result) + limitations

    code_version = results.get("code_version") or results.get("geper_version")
    engine = {
        "name": "geper small-variant pipeline (geper/pipeline/orchestrator.py)",
        "version": str(code_version) if code_version else "unrecorded",
        "ruleset_version": ACMG_RULESET + (f" @ {code_version}" if code_version else " (code version unrecorded)"),
        "adapter": {"name": ADAPTER_NAME, "version": ADAPTER_VERSION},
    }
    reference: Dict[str, Any] = {
        "name": str(m_ref.get("fasta_name") or f"{assembly} (declared by the run; FASTA identity not recorded)"),
        "version": assembly,
        "assembly": assembly,
    }
    if isinstance(m_ref.get("fasta_sha256"), str) and len(m_ref["fasta_sha256"]) == 64:
        reference["fasta_sha256"] = m_ref["fasta_sha256"]

    doc = ar.build_result(
        analysis_type=gr.SMALL_VARIANT,
        performed=True,
        sample_id=sample_id,
        run_id=run_id,
        engine=engine,
        assembly=assembly,
        reference=reference,
        inputs=inputs,
        completion=completion,
        qc={"verdict": _overall(qc_all), "metrics": qc_all},
        analysed_scope=analysed_scope,
        unanalysed_scope=unanalysed_scope,
        record_counts=record_counts,
        findings=findings,
        provenance=run_prov,
        limitations=_dedupe(limitations),
    )
    expected = gr.STATE_UNAVAILABLE if disagreements else existing_state
    if doc["section_state"] != expected:  # defensive: the construction above guarantees this
        raise AdapterRefusal([f"internal_state_mismatch:{doc['section_state']}!={expected}"])
    return doc


def _existing_limitations(results: Mapping[str, Any], negative_result: Optional[Mapping[str, Any]]) -> List[str]:
    out: List[str] = []
    for source in (results, negative_result):
        block = _negative_block(source) if isinstance(source, Mapping) else None
        if block is not None:
            out.extend(x for x in (block.get("limitations") or []) if isinstance(x, str) and x.strip())
    return out


def _dedupe(items: Sequence[str]) -> List[str]:
    seen = set()
    out = []
    for item in items:
        text = item.strip()
        if text and text not in seen:
            seen.add(text)
            out.append(text)
    return out


# ── file entry point ─────────────────────────────────────────────────────────────────────────────────────────────────────────


def _load_json(path: str, role: str) -> Tuple[Any, InputFile]:
    with open(path, "rb") as fh:
        data = fh.read()
    try:
        parsed = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise AdapterRefusal([f"{role}_not_json:{type(exc).__name__}"]) from exc
    return parsed, InputFile(role, os.path.basename(path), hashlib.sha256(data).hexdigest(), len(data))


def adapt_files(
    results_path: str,
    *,
    negative_result_path: Optional[str] = None,
    caller_manifest_path: Optional[str] = None,
    qc_metrics_path: Optional[str] = None,
    vcf_path: Optional[str] = None,
    sample_id: Optional[str] = None,
    run_id: Optional[str] = None,
) -> Dict[str, Any]:
    """``adapt_results`` from files; every file read is recorded as an input with its sha256 and size."""
    results, results_input = _load_json(results_path, "interpretation_results")
    neg = neg_input = manifest = manifest_input = qc = qc_input = None
    if negative_result_path is not None:
        neg, neg_input = _load_json(negative_result_path, "negative_result_document")
    if caller_manifest_path is not None:
        manifest, manifest_input = _load_json(caller_manifest_path, "caller_manifest")
    if qc_metrics_path is not None:
        qc, qc_input = _load_json(qc_metrics_path, "qc_metrics")
    return adapt_results(
        results,
        results_input=results_input,
        negative_result=neg,
        negative_result_input=neg_input,
        caller_manifest=manifest,
        caller_manifest_input=manifest_input,
        vcf_path=vcf_path,
        qc_metrics=qc,
        qc_metrics_input=qc_input,
        sample_id=sample_id,
        run_id=run_id,
    )


# ── supplementary sections (genome-wide observations; no registry layer yet) ───────────────────────────────────────────────

SUPPLEMENTARY_KEY = "supplementary_sections"


def attach_supplementary_sections(document: Mapping[str, Any], sections: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """A copy of a small-variant document with genome-wide observation sections (ROH, aneuploidy screen, mosaicism flags;
    ``geper/engines/genome_wide``) attached under ``supplementary_sections``, digest re-sealed.

    These sections are NOT findings of the small-variant layer: they do not enter ``findings``, ``record_counts`` or the
    section-state derivation, and no registry layer exists for them (an owner decision, docs/engines/ADDITIONAL_CAPABILITIES.md).
    Each section must say so itself (``registry_status``). Raises ValueError when the base document or a section is invalid.
    """
    problems = gr.validate_document(document)
    if problems:
        raise ValueError("base document invalid: " + ", ".join(problems))
    if document.get("analysis_type") != gr.SMALL_VARIANT:
        raise ValueError("supplementary sections attach only to small_variant documents")
    checked: List[Dict[str, Any]] = []
    for i, section in enumerate(sections):
        if not isinstance(section, Mapping) or not isinstance(section.get("analysis"), str):
            raise ValueError(f"section[{i}] has no analysis name")
        if section.get("registry_status") != "no_registry_layer":
            raise ValueError(f"section[{i}] must declare registry_status 'no_registry_layer'")
        if not isinstance(section.get("findings"), list) or not isinstance(section.get("limitations"), list):
            raise ValueError(f"section[{i}] findings/limitations must be lists")
        checked.append(copy.deepcopy(dict(section)))
    out = copy.deepcopy(dict(document))
    out[SUPPLEMENTARY_KEY] = list(out.get(SUPPLEMENTARY_KEY) or []) + checked
    out["digest_sha256"] = gr.document_digest(out)
    problems = gr.validate_document(out)
    if problems:
        raise ValueError("document invalid after attaching sections: " + ", ".join(problems))
    return out
