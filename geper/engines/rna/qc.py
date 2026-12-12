"""QC from STAR ``Log.final.out`` (summary mapping statistics, written when the mapping job completes; STAR manual 5.1).

Lines have the form ``<label> |<TAB><value>``; percentages carry a trailing ``%``. Three metrics are compared with configured
thresholds:

  Number of input reads              >= qc_min_input_reads
  Uniquely mapped reads %            >= qc_min_uniquely_mapped_pct
  Mismatch rate per base, %          <= qc_max_mismatch_rate_pct

A metric that is absent or unparsable is ``not_assessed``; no log at all makes every metric ``not_assessed``. Either way the
overall verdict is ``not_assessed`` and the document derives ``unavailable``. Nothing is defaulted.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .common import ParseIssues, iter_lines, parse_float
from .config import RnaConfig, Threshold

LABEL_INPUT_READS = "Number of input reads"
LABEL_UNIQUE_PCT = "Uniquely mapped reads %"
LABEL_MISMATCH = "Mismatch rate per base, %"


@dataclass
class StarLog:
    values: Dict[str, str] = field(default_factory=dict)
    issues: ParseIssues = field(default_factory=ParseIssues)

    def number(self, label: str) -> Optional[float]:
        raw = self.values.get(label)
        if raw is None:
            return None
        return parse_float(raw.rstrip("%").strip())


def parse_star_log_final(path: Path) -> StarLog:
    log = StarLog()
    for n, line in iter_lines(path):
        if "|" not in line:
            continue  # section headings such as "UNIQUE READS:" and blank lines
        label, _, value = line.partition("|")
        label, value = label.strip(), value.strip()
        if not label:
            log.issues.add(n, "empty label")
            continue
        log.values[label] = value
    return log


def _metric(name: str, value: Optional[float], t: Threshold, comparison: str) -> Dict[str, Any]:
    if value is None:
        verdict = "not_assessed"
    elif comparison == ">=":
        verdict = "pass" if value >= t.value else "fail"
    else:
        verdict = "pass" if value <= t.value else "fail"
    return {
        "name": name,
        "value": value,
        "threshold": t.value,
        "comparison": comparison,
        "threshold_source": t.source,
        "verdict": verdict,
    }


def qc_from_log(log: Optional[StarLog], cfg: RnaConfig) -> Tuple[Dict[str, Any], List[str]]:
    """(qc section, notes). ``log`` None = no Log.final.out supplied."""

    def get(label: str) -> Optional[float]:
        return log.number(label) if log is not None else None

    metrics = [
        _metric("star_number_of_input_reads", get(LABEL_INPUT_READS), cfg.qc_min_input_reads, ">="),
        _metric("star_uniquely_mapped_reads_pct", get(LABEL_UNIQUE_PCT), cfg.qc_min_uniquely_mapped_pct, ">="),
        _metric("star_mismatch_rate_per_base_pct", get(LABEL_MISMATCH), cfg.qc_max_mismatch_rate_pct, "<="),
    ]
    notes = [] if log is not None else ["STAR Log.final.out not supplied: mapping QC not assessed"]
    return {"verdict": overall_verdict(metrics), "metrics": metrics}, notes


def overall_verdict(metrics: List[Dict[str, Any]]) -> str:
    verdicts = {m["verdict"] for m in metrics}
    if "fail" in verdicts:
        return "fail"
    if verdicts == {"pass"}:
        return "pass"
    return "not_assessed"
