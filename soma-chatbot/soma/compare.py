"""Deterministic comparison and report writing. No language model is involved."""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

CONCORDANT = "CONCORDANT"
DIFFERENCES = "DIFFERENCES FOUND"
INCOMPLETE = "INCOMPLETE - NOT FULLY COMPARABLE"
NOT_COMPARABLE = "NOT COMPARABLE - DIFFERENT GENOME ASSEMBLIES"

DISCLAIMER = (
    "SOMA compares variant identity only (chromosome, position, REF, ALT). It does not "
    "classify variants or provide a diagnosis. Results require review by a qualified "
    "clinician and are not a substitute for the signed GEPER report."
)


@dataclass
class Comparison:
    analysis: object
    status: str
    matched: list = field(default_factory=list)
    only_upload: list = field(default_factory=list)
    only_backend: list = field(default_factory=list)
    not_assessed: list = field(default_factory=list)


def compare(upload, analysis):
    if upload.assembly != analysis.assembly:
        return Comparison(analysis, NOT_COMPARABLE)
    unassessed = {v for v in upload.variants if v[0] in analysis.not_assessed}
    result = Comparison(
        analysis, CONCORDANT,
        matched=sorted(upload.variants & analysis.variants, key=_order),
        only_upload=sorted(upload.variants - analysis.variants - unassessed, key=_order),
        only_backend=sorted(analysis.variants - upload.variants, key=_order),
        not_assessed=sorted(unassessed - analysis.variants, key=_order),
    )
    skipped = upload.skipped_symbolic or upload.skipped_other_contig
    if result.only_upload or result.only_backend:
        result.status = DIFFERENCES
    elif result.not_assessed or skipped or not analysis.complete or not result.matched:
        # Anything left unchecked forbids a clean verdict.
        result.status = INCOMPLETE
    return result


def _order(variant):
    chrom = variant[0]
    return (int(chrom) if chrom.isdigit() else {"X": 23, "Y": 24, "MT": 25}.get(chrom, 99), variant[1:])


def summarise(comparisons, withheld):
    lines = []
    for item in comparisons:
        lines.append(f"Analysis {item.analysis.interpretation_id}: {item.status}")
        if item.status != NOT_COMPARABLE:
            lines.append(
                f"  matched {len(item.matched)} | only in your file {len(item.only_upload)} | "
                f"only in GEPER {len(item.only_backend)} | not assessed {len(item.not_assessed)}"
            )
    for item in withheld:
        states = ", ".join(item.report_states) or "no report"
        lines.append(f"Analysis {item.interpretation_id}: WITHHELD ({states}). {item.reason}")
    if not comparisons:
        lines.append("Nothing was compared: there is no reviewed analysis available.")
    return "\n".join(lines)


def _cell(value):
    return str(value or "-").replace("|", "\\|").replace("\n", " ")


def _table(title, variants, details):
    if not variants:
        return [f"### {title}: none", ""]
    lines = [f"### {title}: {len(variants)}", "",
             "| Chrom | Position | REF | ALT | Gene | GEPER classification |",
             "|---|---|---|---|---|---|"]
    for variant in variants:
        info = details.get(variant, {})
        cells = list(variant) + [info.get("gene"), info.get("classification")]
        lines.append("| " + " | ".join(_cell(c) for c in cells) + " |")
    return lines + [""]


def build_report(patient_id, upload, comparisons, withheld):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        "# SOMA variant comparison report", "",
        f"> {DISCLAIMER}", "",
        f"- Generated: {now}",
        f"- Patient id: {patient_id}",
        f"- Uploaded file: {_cell(upload.name)}",
        f"- File SHA-256: {upload.sha256}",
        f"- Assembly: {upload.assembly}",
        f"- Variants read from file: {len(upload.variants)}",
        f"- Not read: {upload.skipped_symbolic} symbolic or unsupported alleles, "
        f"{upload.skipped_other_contig} on other contigs, {upload.skipped_no_call} not called in the sample",
        "- Indels are not left-aligned, so one indel written at different positions in a repeat "
        "shows as two differences.",
        "", "## Summary", "", "```", summarise(comparisons, withheld), "```", "",
    ]
    for item in comparisons:
        analysis = item.analysis
        lines += [
            f"## Analysis {analysis.interpretation_id}", "",
            f"- Result: **{item.status}**",
            f"- Compared against: {analysis.source}",
            f"- Report state: {', '.join(analysis.report_states)}",
            f"- GEPER assembly: {analysis.assembly}",
        ]
        lines += [f"- Warning: {_cell(w)}" for w in analysis.warnings] + [""]
        if item.status != NOT_COMPARABLE:
            lines += _table("In both", item.matched, analysis.details)
            lines += _table("Only in your file", item.only_upload, analysis.details)
            lines += _table("Only in GEPER", item.only_backend, analysis.details)
            lines += _table("Not assessed by GEPER", item.not_assessed, analysis.details)
        if analysis.limitations:
            lines += ["### GEPER's stated limitations", ""] + [f"- {x}" for x in analysis.limitations] + [""]
    return "\n".join(lines)


VERDICT_KEYS = {
    CONCORDANT: "concordant", DIFFERENCES: "differences",
    INCOMPLETE: "incomplete", NOT_COMPARABLE: "not_comparable",
}
ROW_LIMIT = 2000


def _rows(variants, details, limit):
    rows = []
    for variant in variants[:limit]:
        info = details.get(variant, {})
        rows.append({
            "chrom": variant[0], "pos": variant[1], "ref": variant[2], "alt": variant[3],
            "gene": info.get("gene"), "classification": info.get("classification"),
        })
    return {"total": len(variants), "rows": rows, "truncated": len(variants) > limit}


def file_to_dict(upload):
    return {
        "name": upload.name, "sha256": upload.sha256, "assembly": upload.assembly,
        "sample": upload.sample, "variants": len(upload.variants),
        "skipped": {
            "unsupported": upload.skipped_symbolic,
            "other_contigs": upload.skipped_other_contig,
            "not_called": upload.skipped_no_call,
        },
    }


def comparison_to_dict(item, limit=ROW_LIMIT):
    analysis = item.analysis
    result = {
        "interpretation_id": analysis.interpretation_id,
        "status": item.status,
        "verdict": VERDICT_KEYS[item.status],
        "source": analysis.source,
        "report_states": list(analysis.report_states),
        "assembly": analysis.assembly,
        "complete": analysis.complete,
        "warnings": list(analysis.warnings),
        "limitations": list(analysis.limitations),
        "counts": {
            "matched": len(item.matched), "only_upload": len(item.only_upload),
            "only_backend": len(item.only_backend), "not_assessed": len(item.not_assessed),
        },
        "variants": None,
    }
    if item.status != NOT_COMPARABLE:
        result["variants"] = {
            key: _rows(getattr(item, key), analysis.details, limit)
            for key in ("matched", "only_upload", "only_backend", "not_assessed")
        }
    return result


def withheld_to_dict(item):
    return {"interpretation_id": item.interpretation_id, "report_states": list(item.report_states), "reason": item.reason}


def save_report(text, directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for attempt in range(100):
        suffix = f"-{attempt}" if attempt else ""
        path = directory / f"soma-comparison-{stamp}{suffix}.md"
        try:
            with open(path, "x", encoding="utf-8") as handle:
                handle.write(text)
            return path
        except FileExistsError:
            continue
    raise OSError("Could not choose a free report file name.")
