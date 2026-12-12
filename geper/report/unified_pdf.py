"""Genomic analysis layers as PDF flowables, for the clinician's full report.

Input is the ``geper-unified-report/1`` dictionary (``report.unified_report.build_unified_report``); this module only lays it
out. It classifies nothing and adds no wording of its own beyond headings: every sentence comes from the BIJ explainer text that
is already in the report. Layers that are not clinically validated carry the RESEARCH USE ONLY banner the explainer produced;
layers with no result are one line (not tested / unavailable), never a negative finding.

The patient report is deliberately NOT rendered here: it exists only for a released report and has its own gate.
"""

from __future__ import annotations

from typing import Any, List, Mapping

from reportlab.lib.units import mm
from reportlab.platypus import KeepTogether, Paragraph, Spacer

from report.pdf_escape import esc

_STATE_LABEL = {
    "positive": "POSITIVE",
    "uncertain": "UNCERTAIN",
    "negative": "NEGATIVE (within analysed scope)",
    "unavailable": "UNAVAILABLE (no conclusion)",
    "not_tested": "NOT TESTED",
}


def clinician_flowables(report: Mapping[str, Any], styles: Mapping[str, Any]) -> List[Any]:
    out: List[Any] = [
        Spacer(1, 6 * mm),
        Paragraph(esc("Genomic analysis layers"), styles["SectionHeading"]),
        Paragraph(
            esc(f"Sample {report['sample_id']}. One section per analysis layer, built from the stored layer documents."),
            styles["Footnote"],
        ),
    ]
    qc = report.get("sample_qc") or {}
    if qc.get("verdict") == "fail":
        out.append(
            Paragraph(
                esc("SAMPLE QC FAILED: " + ("; ".join(qc.get("blocking_reasons") or []) or "no reason recorded")
                    + ". Every result of this sample is withheld."),
                styles["PositioningBanner"],
            )
        )
    elif qc.get("verdict") in ("not_assessed", "not_supplied"):
        out.append(Paragraph(esc("Sample identity, sex and contamination checks were not assessed for this run."), styles["Footnote"]))
    for section in report["clinician_report"]["sections"]:
        block: List[Any] = [
            Spacer(1, 3 * mm),
            Paragraph(esc(f"{section['title']}: {_STATE_LABEL.get(section['presented_state'], section['presented_state'])}"), styles["SectionHeading"]),
        ]
        for item in section["summary"]:
            block.append(Paragraph(esc(item["text"]), styles["PositioningBanner" if section.get("research_use_only") and "RESEARCH USE ONLY" in item["text"] else "BodyText"]))
        for title, key in (("Findings", "findings"), ("Not analysed / missing evidence", "missing_evidence"), ("Limitations", "limitations")):
            if section.get(key):
                block.append(Paragraph(esc(title), styles["BodyText"]))
                block.extend(Paragraph(esc("• " + b["text"]), styles["Footnote"]) for b in section[key])
        if section.get("references"):
            block.append(Paragraph(esc("References"), styles["BodyText"]))
            block.extend(Paragraph(esc("• " + r["citation"]), styles["Footnote"]) for r in section["references"])
        out.append(KeepTogether(block[:3]))
        out.extend(block[3:])
    digests = ", ".join(f"{s['analysis_type']}:{str(s.get('digest_sha256'))[:12]}" for s in report.get("source_documents") or [])
    out.append(Spacer(1, 3 * mm))
    out.append(Paragraph(esc("Source documents (SHA-256 prefix): " + (digests or "none supplied")), styles["Footnote"]))
    return out
