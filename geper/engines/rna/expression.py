"""Expression outliers: one patient against a reference cohort processed the same way (same tissue, protocol, pipeline).

Input: a gene x sample TSV of raw read counts. First column = gene identifier; one column per sample; the header names the
samples. One column is the patient (named by the caller); every other column is the reference cohort.

Method (a robust z-score, NOT OUTRIDER):
  1. size factors by the median-of-ratios method (Anders & Huber 2010) over genes with a non-zero count in every sample;
  2. normalised counts = counts / size factor; x = log2(normalised + 1);
  3. per gene, over the COHORT only (the patient is excluded): median m and robust sd s = 1.4826 x MAD;
  4. z = (x_patient - m) / s and log2 fold change = x_patient - m;
  5. outlier when |z| >= expression_min_abs_z AND |log2FC| >= expression_min_abs_log2fc.
Genes whose cohort median CPM is below expression_min_cohort_median_cpm are "not expressed in this tissue"; genes with s == 0
cannot be scored. Both go to unanalysed scope with that reason, never to a negative.

Refusal: a cohort smaller than expression_min_cohort_size (default 50; Brechtmann et al. 2018 OUTRIDER found 50-60 samples
recalled most known pathogenic outliers) refuses the whole sub-analysis: no z-scores are computed and every gene row is
counted as ``unsupported``, so the document cannot derive a negative.

Without the OUTRIDER autoencoder, hidden confounders (batch, sex, age, RNA quality) are NOT controlled. This is stated in the
document limitations. Outliers are observations (category ``unclassified``), never diagnoses.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

import numpy as np
import numpy.typing as npt

from .common import OBSERVATION_SCHEME, RULESET_VERSION, ParseIssues, RnaInputError, iter_lines, parse_float
from .config import RnaConfig

MAD_SCALE = 1.4826


@dataclass
class CountsMatrix:
    gene_ids: List[str]
    sample_ids: List[str]
    patient_index: int
    counts: npt.NDArray[np.float64]  # genes x samples
    issues: ParseIssues
    data_lines: int


def parse_counts_matrix(path: Path, patient_sample: str) -> CountsMatrix:
    issues = ParseIssues()
    header: Optional[List[str]] = None
    genes: List[str] = []
    rows: List[List[float]] = []
    seen = set()
    data_lines = 0
    for n, line in iter_lines(path):
        if not line.strip() or line.startswith("#"):
            continue
        cols = line.split("\t")
        if header is None:
            header = cols
            samples = header[1:]
            if len(samples) != len(set(samples)):
                raise RnaInputError("expression matrix: duplicate sample names in header")
            if patient_sample not in samples:
                raise RnaInputError(f"expression matrix: patient sample {patient_sample!r} not in header")
            continue
        data_lines += 1
        if len(cols) != len(header):
            issues.add(n, f"expected {len(header)} columns, found {len(cols)}")
            continue
        gid = cols[0].strip()
        if not gid:
            issues.add(n, "empty gene identifier")
            continue
        vals = [parse_float(c) for c in cols[1:]]
        if any(v is None or v < 0 for v in vals):
            issues.add(n, "count not a non-negative number")
            continue
        if gid in seen:
            issues.add(n, f"duplicate gene {gid}")
            continue
        seen.add(gid)
        genes.append(gid)
        rows.append([float(v) for v in vals if v is not None])
    if header is None:
        raise RnaInputError("expression matrix: no header line")
    samples = header[1:]
    arr = np.asarray(rows, dtype=np.float64).reshape(len(rows), len(samples))
    return CountsMatrix(genes, samples, samples.index(patient_sample), arr, issues, data_lines)


def size_factors(counts: npt.NDArray[np.float64]) -> npt.NDArray[np.float64]:
    """Median-of-ratios size factors over genes with a non-zero count in every sample. Raises when no such gene exists."""
    positive = np.all(counts > 0, axis=1)
    if not np.any(positive):
        raise RnaInputError("expression matrix: no gene has a non-zero count in every sample; size factors undefined")
    logs = np.log(counts[positive])
    log_geo = logs.mean(axis=1, keepdims=True)
    sf: npt.NDArray[np.float64] = np.exp(np.median(logs - log_geo, axis=0))
    return sf


def robust_z(
    patient: npt.NDArray[np.float64], cohort: npt.NDArray[np.float64]
) -> tuple[npt.NDArray[np.float64], npt.NDArray[np.float64], npt.NDArray[np.float64]]:
    """(z, cohort median, robust sd) per gene; ``cohort`` is genes x cohort samples. z is NaN where robust sd is 0."""
    med = np.median(cohort, axis=1)
    mad = np.median(np.abs(cohort - med[:, None]), axis=1)
    sd = MAD_SCALE * mad
    with np.errstate(divide="ignore", invalid="ignore"):
        z = np.where(sd > 0, (patient - med) / np.where(sd > 0, sd, 1.0), np.nan)
    return z, med, sd


@dataclass
class ExpressionAnalysis:
    refused_reason: Optional[str]
    cohort_size: int
    record_counts: Dict[str, int]
    assessed_genes: List[str] = field(default_factory=list)
    not_expressed_genes: List[str] = field(default_factory=list)
    no_variation_genes: List[str] = field(default_factory=list)
    findings: List[Dict[str, Any]] = field(default_factory=list)
    size_factors: Dict[str, float] = field(default_factory=dict)


def analyse_expression(
    m: CountsMatrix,
    cfg: RnaConfig,
    *,
    tissue: str,
    genes_of_interest: Optional[Sequence[str]] = None,
    evidence: Sequence[Mapping[str, Any]] = (),
) -> ExpressionAnalysis:
    n_genes = len(m.gene_ids)
    cohort_size = len(m.sample_ids) - 1
    min_cohort = int(cfg.expression_min_cohort_size.value)
    invalid = m.issues.invalid
    if cohort_size < min_cohort:
        return ExpressionAnalysis(
            refused_reason=(
                f"reference cohort of {cohort_size} samples is below the configured minimum of {min_cohort} "
                f"({cfg.expression_min_cohort_size.source})"
            ),
            cohort_size=cohort_size,
            record_counts={"detected": 0, "uncertain": 0, "unsupported": n_genes, "invalid": invalid},
        )
    if n_genes == 0:
        raise RnaInputError("expression matrix: no valid gene rows")
    counts = m.counts
    sf = size_factors(counts)
    norm = counts / sf[None, :]
    logn = np.log2(norm + 1.0)
    lib = counts.sum(axis=0)
    cpm = counts / np.where(lib > 0, lib, 1.0)[None, :] * 1e6
    cohort_idx = [i for i in range(len(m.sample_ids)) if i != m.patient_index]
    cohort_cpm_median = np.median(cpm[:, cohort_idx], axis=1)
    z, med, sd = robust_z(logn[:, m.patient_index], logn[:, cohort_idx])
    lfc = logn[:, m.patient_index] - med

    zmin = cfg.expression_min_abs_z.value
    lfcmin = cfg.expression_min_abs_log2fc.value
    cpm_min = cfg.expression_min_cohort_median_cpm.value
    wanted = set(genes_of_interest) if genes_of_interest is not None else None
    res = ExpressionAnalysis(
        refused_reason=None,
        cohort_size=cohort_size,
        record_counts={"detected": 0, "uncertain": 0, "unsupported": 0, "invalid": invalid},
        size_factors={s: round(float(f), 6) for s, f in zip(m.sample_ids, sf)},
    )
    for i, gid in enumerate(m.gene_ids):
        if cohort_cpm_median[i] < cpm_min:
            res.not_expressed_genes.append(gid)
            res.record_counts["uncertain"] += 1
            continue
        if not np.isfinite(z[i]):
            res.no_variation_genes.append(gid)
            res.record_counts["uncertain"] += 1
            continue
        res.assessed_genes.append(gid)
        res.record_counts["detected"] += 1
        if abs(z[i]) >= zmin and abs(lfc[i]) >= lfcmin and (wanted is None or gid in wanted):
            direction = "under-expression" if z[i] < 0 else "over-expression"
            res.findings.append(
                {
                    "finding_id": f"rna:expression:{gid}",
                    "locus": {"gene": gid},
                    "call_status": "detected",
                    "interpretation": {
                        "scheme": OBSERVATION_SCHEME,
                        "classification": f"expression outlier observation: {direction}",
                        "category": "unclassified",
                        "ruleset": RULESET_VERSION,
                    },
                    "evidence": [dict(e) for e in evidence],
                    "raw_record": {
                        "sub_analysis": "expression_outliers",
                        "gene": gid,
                        "patient_count": float(counts[i, m.patient_index]),
                        "patient_log2_normalised": round(float(logn[i, m.patient_index]), 6),
                        "cohort_median_log2_normalised": round(float(med[i]), 6),
                        "cohort_robust_sd": round(float(sd[i]), 6),
                        "z_score": round(float(z[i]), 6),
                        "log2_fold_change": round(float(lfc[i]), 6),
                        "cohort_size": cohort_size,
                        "cohort_median_cpm": round(float(cohort_cpm_median[i]), 6),
                        "method": "median-of-ratios size factors; log2(x+1); robust z (median, 1.4826*MAD) vs cohort",
                        "tissue": tissue,
                        "thresholds": {
                            "expression_min_abs_z": cfg.expression_min_abs_z.to_dict(),
                            "expression_min_abs_log2fc": cfg.expression_min_abs_log2fc.to_dict(),
                        },
                    },
                }
            )
    return res
