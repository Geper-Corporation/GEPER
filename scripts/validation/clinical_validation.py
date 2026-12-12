#!/usr/bin/env python3
"""
GEPER clinical validation evidence framework: runs the studies of docs/india_readiness/03_CLINICAL_VALIDATION_PROGRAMME.md
on the data a laboratory supplies, judges each against acceptance criteria the laboratory director approved, and writes an
evidence pack (JSON + Markdown).

What it refuses to do
---------------------
* **Invent acceptance criteria.** Thresholds come only from a criteria file signed by a named approver
  (``geper.validation_acceptance/1``). A study with no approved threshold is reported ``CRITERIA_NOT_SET``, never ``PASS``.
  ``acceptance_criteria.template.json`` ships with every threshold null.
* **Count demonstration data as clinical evidence.** Every input declares its ``data_origin``: ``laboratory_specimen``,
  ``reference_material`` (e.g. GIAB) or ``synthetic``. A study run on synthetic data is ``DEMONSTRATION_ONLY`` whatever its
  numbers, and the pack's header says it is not clinical evidence.
* **Declare GEPER validated.** The pack's overall status is at best ``ALL_CRITERIA_MET_PENDING_SIGN_OFF``: a laboratory
  director and the clinical lead must sign it (doc 03 §6). Software cannot.

Studies and the metric each computes
------------------------------------
* V-1 analytical accuracy: query VCF vs truth VCF in confident regions (scripts/validation/vcf_concordance.py). SNV and
  INDEL recall (sensitivity), precision (PPV), F1, genotype concordance, each with a Wilson 95% interval.
* V-2 reproducibility: every pair of replicate VCFs; genotype concordance and the minimum across pairs. Plus identical
  classification output on identical input, if run documents are given.
* V-3 / V-4 classification concordance: GEPER's classification per variant vs a blinded truth label set. Five-tier and
  three-tier agreement, Cohen's kappa, and every P/LP <-> B/LB "major" discordance listed (acceptance needs zero unexplained).
* V-6 negative samples: specificity at sample level, (samples with no reportable P/LP finding) / (known-negative samples).
* V-5 (EQA) and V-7 (post-installation verification) are recorded as externally performed: the pack carries their reference
  and outcome as the laboratory reports them; software computes nothing for them.

Usage::

    python scripts/validation/clinical_validation.py --plan plan.json --criteria criteria.json --out-dir evidence/

Pure stdlib; no network.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import itertools
import json
import math
import os
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

FRAMEWORK_VERSION = "1.0.0"
PLAN_SCHEMA = "geper.validation_plan/1"
CRITERIA_SCHEMA = "geper.validation_acceptance/1"
PACK_SCHEMA = "geper.validation_evidence_pack/1"

DATA_ORIGINS = ("laboratory_specimen", "reference_material", "synthetic")

NOT_RUN = "NOT_RUN"
CRITERIA_NOT_SET = "CRITERIA_NOT_SET"
DEMONSTRATION_ONLY = "DEMONSTRATION_ONLY"
PASS = "PASS"
FAIL = "FAIL"
EXTERNAL_RECORDED = "EXTERNAL_RESULT_RECORDED"

#: Which metric each acceptance key constrains, and its direction. A criteria file may set only these keys.
CRITERIA_KEYS: Dict[str, Dict[str, Tuple[str, str]]] = {
    "V-1": {
        "snv_recall_min": ("SNV.recall", "min"),
        "snv_precision_min": ("SNV.precision", "min"),
        "indel_recall_min": ("INDEL.recall", "min"),
        "indel_precision_min": ("INDEL.precision", "min"),
        "snv_recall_ci_lower_min": ("SNV.recall_ci_lower", "min"),
        "indel_recall_ci_lower_min": ("INDEL.recall_ci_lower", "min"),
        "genotype_concordance_min": ("SNV.genotype_concordance", "min"),
    },
    "V-2": {
        "min_pairwise_genotype_concordance": ("min_pairwise_genotype_concordance", "min"),
        "classification_reproducible_required": ("classification_reproducible", "true"),
    },
    "V-3": {
        "three_tier_agreement_min": ("three_tier_agreement", "min"),
        "five_tier_agreement_min": ("five_tier_agreement", "min"),
        "kappa_min": ("five_tier_kappa", "min"),
        "major_discordances_max": ("major_discordances", "max"),
        "min_variants": ("n", "min"),
    },
    "V-4": {
        "three_tier_agreement_min": ("three_tier_agreement", "min"),
        "major_discordances_max": ("major_discordances", "max"),
        "min_variants": ("n", "min"),
    },
    "V-6": {
        "specificity_min": ("specificity", "min"),
        "min_samples": ("n", "min"),
    },
}

STUDY_TITLES = {
    "V-1": "Analytical accuracy (variant calling vs truth set)",
    "V-2": "Reproducibility (replicates)",
    "V-3": "ACMG classification concordance (expert panel truth)",
    "V-4": "Indian cohort classification concordance",
    "V-5": "External quality assessment",
    "V-6": "Negative and limit samples",
    "V-7": "Post-installation software verification",
}

FIVE_TIER = ("Pathogenic", "Likely Pathogenic", "Uncertain Significance", "Likely Benign", "Benign")
_TIER_ALIASES = {
    "pathogenic": "Pathogenic",
    "p": "Pathogenic",
    "likely pathogenic": "Likely Pathogenic",
    "likely_pathogenic": "Likely Pathogenic",
    "lp": "Likely Pathogenic",
    "uncertain significance": "Uncertain Significance",
    "uncertain_significance": "Uncertain Significance",
    "vus": "Uncertain Significance",
    "likely benign": "Likely Benign",
    "likely_benign": "Likely Benign",
    "lb": "Likely Benign",
    "benign": "Benign",
    "b": "Benign",
}
_THREE = {
    "Pathogenic": "P/LP",
    "Likely Pathogenic": "P/LP",
    "Uncertain Significance": "VUS",
    "Likely Benign": "B/LB",
    "Benign": "B/LB",
}


class ValidationInputError(ValueError):
    pass


# ── statistics ────────────────────────────────────────────────────────────────────────────────────────────────────────
def wilson_interval(successes: int, n: int, z: float = 1.959964) -> Tuple[Optional[float], Optional[float]]:
    """Wilson score interval for a binomial proportion (two-sided 95% by default). (None, None) when n == 0."""
    if n <= 0:
        return None, None
    p = successes / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def cohen_kappa(pairs: Sequence[Tuple[str, str]], labels: Sequence[str]) -> Optional[float]:
    n = len(pairs)
    if n == 0:
        return None
    observed = sum(1 for a, b in pairs if a == b) / n
    expected = sum(
        (sum(1 for a, _ in pairs if a == lab) / n) * (sum(1 for _, b in pairs if b == lab) / n) for lab in labels
    )
    if expected >= 1.0:
        return 1.0 if observed == 1.0 else None
    return (observed - expected) / (1 - expected)


def normalise_tier(label: Any) -> str:
    tier = _TIER_ALIASES.get(str(label).strip().lower().replace("-", " "))
    if tier is None:
        raise ValidationInputError(f"unrecognised classification label {label!r}")
    return tier


# ── V-1 analytical accuracy ───────────────────────────────────────────────────────────────────────────────────────────
def _concordance_module() -> Any:
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vcf_concordance.py")
    spec = importlib.util.spec_from_file_location("geper_vcf_concordance", path)
    if spec is None or spec.loader is None:
        raise ValidationInputError("scripts/validation/vcf_concordance.py not found")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault("geper_vcf_concordance", module)
    spec.loader.exec_module(module)
    return module


def accuracy_metrics(concordance_report: Mapping[str, Any]) -> Dict[str, Any]:
    """Recall/precision with Wilson intervals for SNV and INDEL from a vcf_concordance report."""
    out: Dict[str, Any] = {}
    categories = concordance_report.get("per_category") or {}
    for cat in ("SNV", "INDEL"):
        m = categories.get(cat) or {}
        tp, fp, fn = int(m.get("TP", 0)), int(m.get("FP", 0)), int(m.get("FN", 0))
        r_lo, r_hi = wilson_interval(tp, tp + fn)
        p_lo, p_hi = wilson_interval(tp, tp + fp)
        out[cat] = {
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "recall": tp / (tp + fn) if tp + fn else None,
            "recall_ci_lower": r_lo,
            "recall_ci_upper": r_hi,
            "precision": tp / (tp + fp) if tp + fp else None,
            "precision_ci_lower": p_lo,
            "precision_ci_upper": p_hi,
            "f1": m.get("F1"),
            "genotype_concordance": m.get("genotype_concordance"),
        }
    return out


def run_accuracy(inputs: Mapping[str, Any], base: str) -> Dict[str, Any]:
    vc = _concordance_module()
    report = vc.compare_files(
        truth_path=_path(inputs, "truth_vcf", base),
        query_path=_path(inputs, "query_vcf", base),
        regions_path=_path(inputs, "confident_regions_bed", base) if inputs.get("confident_regions_bed") else None,
    )
    return {"metrics": accuracy_metrics(report), "limitations": [vc.DISCLAIMER], "concordance": report}


# ── V-2 reproducibility ───────────────────────────────────────────────────────────────────────────────────────────────
def classifications_from_results(document: Mapping[str, Any]) -> Dict[str, str]:
    """finding id (chrom:pos:ref>alt) -> five-tier class, from a GEPER geper_results.json document."""
    out: Dict[str, str] = {}
    for item in document.get("variants") or []:
        variant = item.get("variant") if isinstance(item.get("variant"), Mapping) else item
        acmg = ((item.get("interpretation") or {}).get("acmg_evaluation")) or {}
        cls = acmg.get("classification")
        if isinstance(cls, str) and cls.strip():
            key = f"{variant.get('chrom')}:{variant.get('pos')}:{variant.get('ref')}>{variant.get('alt')}"
            out[key] = normalise_tier(cls)
    return out


def run_reproducibility(inputs: Mapping[str, Any], base: str) -> Dict[str, Any]:
    vc = _concordance_module()
    replicates = [os.path.join(base, p) for p in inputs.get("replicate_vcfs") or []]
    if len(replicates) < 2:
        raise ValidationInputError("V-2 needs at least two replicate_vcfs")
    pairs = []
    for a, b in itertools.combinations(replicates, 2):
        report = vc.compare_files(truth_path=a, query_path=b, regions_path=None)
        totals = report["per_category"]
        gc = [totals[c]["genotype_concordance"] for c in ("SNV", "INDEL") if totals.get(c, {}).get("genotype_concordance") is not None]
        pairs.append({"a": os.path.basename(a), "b": os.path.basename(b), "SNV": totals.get("SNV"), "INDEL": totals.get("INDEL"), "genotype_concordance": min(gc) if gc else None})
    values = [p["genotype_concordance"] for p in pairs if p["genotype_concordance"] is not None]
    metrics: Dict[str, Any] = {"pairs": pairs, "min_pairwise_genotype_concordance": min(values) if values else None}
    docs = inputs.get("replicate_result_documents") or []
    if docs:
        classes = [classifications_from_results(_load_json(os.path.join(base, d))) for d in docs]
        metrics["classification_reproducible"] = all(c == classes[0] for c in classes[1:])
    return {"metrics": metrics, "limitations": [vc.DISCLAIMER]}


# ── V-3 / V-4 classification concordance ──────────────────────────────────────────────────────────────────────────────
def classification_concordance(geper: Mapping[str, str], truth: Mapping[str, str]) -> Dict[str, Any]:
    shared = sorted(set(geper) & set(truth))
    pairs = [(normalise_tier(geper[k]), normalise_tier(truth[k])) for k in shared]
    five = sum(1 for a, b in pairs if a == b)
    three = sum(1 for a, b in pairs if _THREE[a] == _THREE[b])
    majors = [
        {"variant": k, "geper": a, "truth": b}
        for k, (a, b) in zip(shared, pairs)
        if {_THREE[a], _THREE[b]} == {"P/LP", "B/LB"}
    ]
    confusion = {t: {u: 0 for u in FIVE_TIER} for t in FIVE_TIER}
    for a, b in pairs:
        confusion[b][a] += 1
    n = len(pairs)
    lo3, hi3 = wilson_interval(three, n)
    return {
        "n": n,
        "truth_without_geper_call": sorted(set(truth) - set(geper)),
        "five_tier_agreement": five / n if n else None,
        "three_tier_agreement": three / n if n else None,
        "three_tier_agreement_ci_lower": lo3,
        "three_tier_agreement_ci_upper": hi3,
        "five_tier_kappa": cohen_kappa(pairs, FIVE_TIER),
        "major_discordances": len(majors),
        "major_discordance_list": majors,
        "confusion_truth_rows_geper_columns": confusion,
    }


def _labels_csv(path: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    with open(path, encoding="utf-8") as handle:
        header = handle.readline().strip().split(",")
        if header[:2] != ["variant", "classification"]:
            raise ValidationInputError(f"{path}: header must start 'variant,classification'")
        for line in handle:
            if line.strip():
                key, label = line.strip().split(",")[:2]
                out[key.strip()] = normalise_tier(label)
    return out


def run_classification(inputs: Mapping[str, Any], base: str) -> Dict[str, Any]:
    truth = _labels_csv(_path(inputs, "truth_labels_csv", base))
    if inputs.get("geper_results_json"):
        geper = classifications_from_results(_load_json(_path(inputs, "geper_results_json", base)))
    else:
        geper = _labels_csv(_path(inputs, "geper_labels_csv", base))
    limitations = [
        "Truth labels must be locked before GEPER output is seen (blinding), and must exclude variants whose classification "
        "GEPER reads back from ClinVar (circularity rule, VALIDATION_STUDY_DESIGN.md).",
    ]
    if inputs.get("blinded") is not True:
        limitations.append("The plan does not record that truth labels were locked before GEPER output was seen.")
    return {"metrics": classification_concordance(geper, truth), "limitations": limitations}


# ── V-6 negative samples ──────────────────────────────────────────────────────────────────────────────────────────────
def run_negatives(inputs: Mapping[str, Any], base: str) -> Dict[str, Any]:
    docs = inputs.get("negative_result_documents") or []
    if not docs:
        raise ValidationInputError("V-6 needs negative_result_documents")
    false_positive = []
    for d in docs:
        classes = classifications_from_results(_load_json(os.path.join(base, d)))
        if any(_THREE[c] == "P/LP" for c in classes.values()):
            false_positive.append(d)
    n = len(docs)
    lo, hi = wilson_interval(n - len(false_positive), n)
    return {
        "metrics": {
            "n": n,
            "specificity": (n - len(false_positive)) / n,
            "specificity_ci_lower": lo,
            "specificity_ci_upper": hi,
            "samples_with_reportable_finding": false_positive,
        },
        "limitations": ["Sample-level specificity: a known-negative sample counts as a false positive if any P/LP call is made."],
    }


RUNNERS = {"V-1": run_accuracy, "V-2": run_reproducibility, "V-3": run_classification, "V-4": run_classification, "V-6": run_negatives}


# ── acceptance ────────────────────────────────────────────────────────────────────────────────────────────────────────
def load_criteria(document: Mapping[str, Any]) -> Dict[str, Any]:
    if document.get("schema") != CRITERIA_SCHEMA:
        raise ValidationInputError(f"criteria 'schema' must be {CRITERIA_SCHEMA!r}")
    studies = document.get("studies") or {}
    for study, values in studies.items():
        allowed = CRITERIA_KEYS.get(study, {})
        for key in values:
            if key not in allowed:
                raise ValidationInputError(f"criteria {study}: unknown key {key!r}; allowed: {', '.join(allowed)}")
    approved = bool(str(document.get("approved_by") or "").strip()) and bool(str(document.get("approved_at") or "").strip())
    return {"approved": approved, "approved_by": document.get("approved_by"), "approved_at": document.get("approved_at"), "role": document.get("approver_role"), "studies": studies}


def _lookup(metrics: Mapping[str, Any], dotted: str) -> Any:
    value: Any = metrics
    for part in dotted.split("."):
        value = value.get(part) if isinstance(value, Mapping) else None
    return value


def judge(study: str, metrics: Mapping[str, Any], criteria: Mapping[str, Any], data_origin: str) -> Tuple[str, List[Dict[str, Any]]]:
    set_values = {k: v for k, v in (criteria["studies"].get(study) or {}).items() if v is not None}
    checks: List[Dict[str, Any]] = []
    for key, threshold in set_values.items():
        metric, direction = CRITERIA_KEYS[study][key]
        observed = _lookup(metrics, metric)
        if direction == "min":
            ok = observed is not None and observed >= threshold
        elif direction == "max":
            ok = observed is not None and observed <= threshold
        else:
            ok = (observed is True) if threshold else True
        checks.append({"criterion": key, "metric": metric, "threshold": threshold, "observed": observed, "met": ok})
    if data_origin == "synthetic":
        return DEMONSTRATION_ONLY, checks
    if not criteria["approved"] or not set_values:
        return CRITERIA_NOT_SET, checks
    return (PASS if all(c["met"] for c in checks) else FAIL), checks


# ── the pack ──────────────────────────────────────────────────────────────────────────────────────────────────────────
def _path(inputs: Mapping[str, Any], key: str, base: str) -> str:
    value = inputs.get(key)
    if not value:
        raise ValidationInputError(f"input {key!r} is required")
    return os.path.join(base, value)


def _load_json(path: str) -> Any:
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _input_hashes(inputs: Mapping[str, Any], base: str) -> Dict[str, str]:
    hashes: Dict[str, str] = {}
    for value in inputs.values():
        for item in value if isinstance(value, list) else [value]:
            if isinstance(item, str) and os.path.isfile(os.path.join(base, item)):
                hashes[item] = _sha256(os.path.join(base, item))
    return hashes


def build_pack(plan: Mapping[str, Any], criteria_doc: Mapping[str, Any], base: str) -> Dict[str, Any]:
    if plan.get("schema") != PLAN_SCHEMA:
        raise ValidationInputError(f"plan 'schema' must be {PLAN_SCHEMA!r}")
    criteria = load_criteria(criteria_doc)
    studies_out: Dict[str, Any] = {}
    plan_studies = plan.get("studies") or {}
    for study in STUDY_TITLES:
        entry = plan_studies.get(study)
        record: Dict[str, Any] = {"title": STUDY_TITLES[study]}
        if entry is None:
            record["status"] = NOT_RUN
            studies_out[study] = record
            continue
        origin = entry.get("data_origin")
        if origin not in DATA_ORIGINS:
            raise ValidationInputError(f"{study}: data_origin must be one of {', '.join(DATA_ORIGINS)}")
        inputs = entry.get("inputs") or {}
        record.update({"data_origin": origin, "site": entry.get("site"), "performed_by": entry.get("performed_by"), "input_sha256": _input_hashes(inputs, base)})
        if study in ("V-5", "V-7"):
            record.update({"status": EXTERNAL_RECORDED if origin != "synthetic" else DEMONSTRATION_ONLY, "external": entry.get("external_result") or {}})
        else:
            result = RUNNERS[study](inputs, base)
            status, checks = judge(study, result["metrics"], criteria, origin)
            record.update({"status": status, "metrics": result["metrics"], "acceptance_checks": checks, "limitations": result["limitations"]})
            if "concordance" in result:
                record["concordance_report"] = result["concordance"]
        studies_out[study] = record
    statuses = [s["status"] for s in studies_out.values()]
    if any(s == DEMONSTRATION_ONLY for s in statuses):
        overall = "NOT_CLINICAL_EVIDENCE"
    elif any(s == FAIL for s in statuses):
        overall = "CRITERIA_FAILED"
    elif all(s in (PASS, EXTERNAL_RECORDED) for s in statuses):
        overall = "ALL_CRITERIA_MET_PENDING_SIGN_OFF"
    else:
        overall = "INCOMPLETE"
    return {
        "schema": PACK_SCHEMA,
        "framework_version": FRAMEWORK_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "geper_version": plan.get("geper_version"),
        "laboratory": plan.get("laboratory"),
        "overall_status": overall,
        "criteria_approval": {k: criteria[k] for k in ("approved", "approved_by", "approved_at", "role")},
        "studies": studies_out,
        "sign_off": {
            "laboratory_director": None,
            "clinical_lead": None,
            "note": "GEPER is not clinically validated by this pack. Validation exists only when both sign it (doc 03 §6).",
        },
    }


def _fmt(value: Any) -> str:
    if isinstance(value, float):
        return f"{value:.4f}"
    return "—" if value is None else str(value)


def to_markdown(pack: Mapping[str, Any]) -> str:
    lines = [
        "# GEPER clinical validation evidence pack",
        "",
        f"**Overall: {pack['overall_status']}.** Generated {pack['generated_at']} by framework {pack['framework_version']}.",
        "",
        "> This pack is evidence for review. It does not validate GEPER. Validation exists only when the laboratory director and",
        "> the clinical lead sign it, after every study has passed criteria they approved.",
        "",
    ]
    if pack["overall_status"] == "NOT_CLINICAL_EVIDENCE":
        lines += ["> **At least one study ran on synthetic data. Nothing in this pack is clinical evidence.**", ""]
    approval = pack["criteria_approval"]
    lines += [f"Acceptance criteria approved: {'yes, by ' + str(approval['approved_by']) if approval['approved'] else 'NO'}", ""]
    lines += ["| Study | Title | Data | Status |", "|---|---|---|---|"]
    for sid, s in pack["studies"].items():
        lines.append(f"| {sid} | {s['title']} | {s.get('data_origin', '—')} | **{s['status']}** |")
    for sid, s in pack["studies"].items():
        if "acceptance_checks" not in s:
            continue
        lines += ["", f"## {sid}: {s['title']}", "", "| Criterion | Metric | Threshold | Observed | Met |", "|---|---|---|---|---|"]
        for c in s["acceptance_checks"]:
            lines.append(f"| {c['criterion']} | {c['metric']} | {_fmt(c['threshold'])} | {_fmt(c['observed'])} | {'yes' if c['met'] else 'NO'} |")
        if not s["acceptance_checks"]:
            lines.append("| (no approved criteria) | | | | |")
        for lim in s.get("limitations", []):
            lines.append(f"\n*Limitation:* {lim}")
    return "\n".join(lines) + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run GEPER validation studies and write an evidence pack.")
    parser.add_argument("--plan", required=True)
    parser.add_argument("--criteria", required=True)
    parser.add_argument("--out-dir", required=True)
    args = parser.parse_args(argv)
    try:
        pack = build_pack(_load_json(args.plan), _load_json(args.criteria), os.path.dirname(os.path.abspath(args.plan)))
    except (ValidationInputError, OSError, ValueError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    os.makedirs(args.out_dir, exist_ok=True)
    with open(os.path.join(args.out_dir, "evidence_pack.json"), "w", encoding="utf-8") as handle:
        json.dump(pack, handle, indent=2, default=str)
    with open(os.path.join(args.out_dir, "evidence_pack.md"), "w", encoding="utf-8") as handle:
        handle.write(to_markdown(pack))
    print(pack["overall_status"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
