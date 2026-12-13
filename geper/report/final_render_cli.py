"""
geper/report/final_render_cli.py
────────────────────────────────
RPT-01 (founder decision): the FINAL signed report is generated SERVER-SIDE, after sign-off, from the canonical content the
server already holds. This is the renderer the clinical service runs for that: a separate PROCESS (so the clinical service never
imports the report stack, and a rendering fault can never take the service down), invoked as

    python -m report.final_render_cli <input.json> <output_dir>      (cwd = the geper root, PYTHONPATH = the geper root)

`input.json` carries ONLY what the server holds, never anything typed on a workstation:

    {"document":      the interpretation's stored run_document (canonical, pre-sign-off),
     "overrides":     [{"variant_key", "new_classification", "reason", "clinician", "timestamp"}, ...],  # UPHELD disagreements
     "signer":        {"full_name", "registration_number", "hospital"},      # the approving user's own record
     "reviewed_at":   the server's approval timestamp (ISO 8601),
     "genomic_layers": OPTIONAL: the live analysis-layer documents (geper-genomic-result/1) of the run at approval time,
                       printed as the "Genomic analysis layers" section of the full PDF,
     "revision":      the report's revision block as the server states it NOW (re-analysis, amendment; `{}` when none),
     "identity":      OPTIONAL (RPT-02, only when the service's switch is on): {"platform_sample_id": the platform's sample id},
     "report_scope":  OPTIONAL: the ordered-panel scope the server limited `document` to (clinical/panel_scope.py), written into
                      the signed JSON as `report_scope` and printed by both PDFs,
     "recompute_findings_classification": OPTIONAL true when the server left variants outside the panel out of `document` and
                      dropped the engine's findings classification with them; it is recomputed here over the reported variants}

and the output directory receives `signed_results.json`, `full.pdf`, `short.pdf` and `render_meta.json`. The signing step is the
one `review.signoff` has always performed (review fields set, content-hash version recorded, then `compute_content_hash`), and
the patient block is the de-identified default plus the physician: the server holds no approved patient identifier format yet
(RPT-02), so none is invented. When `identity.platform_sample_id` is supplied (RPT-02, the founder-approved platform sample id) it
is written into the signed document as `platform_sample_id` and printed as its own "Platform Sample ID" row in both PDFs; it is
not part of the content hash (`compute_content_hash` reads only the clinical content), and the stored artefact's own SHA-256
binds it. A full patient name is never in this input and never printed.
"""

from __future__ import annotations

import copy
import json
import os
import sys
from typing import Any, Dict

from report.clinical_report_builder import apply_report_revision, candidate_interpretation_of
from report.findings_classification import classify_findings
from report.models import CONTENT_HASH_VERSION, compute_content_hash
from report.patient_binding import patient_meta_sha256
from report.summary import generate_pdf
from report.summary_short import generate_short_pdf
from review.signoff import ClinicianIdentity, find_variant, parse_variant_key, variant_id

FULL_PDF_COMPANION = "geper_report_full.pdf"


def _parse_stored_variant_key(key: str):
    """A stored disagreement names its variant either as `chrom:pos:ref>alt` (review API) or in the engine's
    `chrom-pos-ref-alt` form (the sign-off tool converts to it before recording). Accept both."""
    text = str(key)
    dashed = text.split("-")
    if ":" not in text and len(dashed) == 4:
        chrom, pos_text, ref, alt = dashed
        try:
            return chrom, int(pos_text), ref, alt
        except ValueError:
            pass
    return parse_variant_key(text)


def apply_upheld_overrides(document: Dict[str, Any], overrides: list) -> None:
    """Layer each UPHELD disagreement on its variant exactly as `review.signoff.override` records it (oldest first)."""
    for item in overrides:
        chrom, pos, ref, alt = _parse_stored_variant_key(item["variant_key"])
        variant_result = find_variant(document, chrom, pos, ref, alt)
        if variant_result is None:
            raise ValueError(
                f"an upheld disagreement names a variant that is not in the document: {item['variant_key']}"
            )
        clinical_report = candidate_interpretation_of(variant_result)
        if not clinical_report:
            raise ValueError(f"variant {item['variant_key']} has no clinical report to override")
        acmg = clinical_report.setdefault("acmg_classification", {})
        record = {
            "variant_id": variant_id(variant_result.get("variant") or {}),
            "original_classification": acmg.get("classification") or "Not classified",
            "new_classification": item["new_classification"],
            "reason": item["reason"],
            "clinician_id": item["clinician"],
            "timestamp": item["timestamp"],
        }
        variant_result.setdefault("overrides", []).append(record)
        acmg["clinician_override"] = record
        # exactly as `override()` does: re-point BOTH alias keys at the same mutated object
        variant_result["candidate_interpretation"] = clinical_report
        variant_result["clinical_report"] = clinical_report


def _genomic_layer_flowables(payload: Dict[str, Any], physician: str) -> list:
    """The analysis-layer section of the full PDF, from the layer documents the server holds (empty list when there are none).
    A document the shared validator rejects is shown as unavailable by the unified report, never dropped."""
    layers = payload.get("genomic_layers") or []
    if not layers:
        return []
    from report.summary import _build_stylesheet
    from report.unified_pdf import clinician_flowables
    from report.unified_report import build_unified_report

    sample_id = str(layers[0].get("sample_id"))
    review = {"status": "approved", "reviewer": physician, "signed_at": payload.get("reviewed_at")}
    report = build_unified_report(layers, sample_id=sample_id, review=review, sample_qc=payload.get("genomic_sample_qc"))
    return clinician_flowables(report, _build_stylesheet())


def render(payload: Dict[str, Any], output_dir: str) -> Dict[str, Any]:
    document = copy.deepcopy(payload["document"])
    apply_upheld_overrides(document, payload.get("overrides") or [])
    scope = payload.get("report_scope")
    if scope:
        # OWNER RULE: the server limited the document to the ordered panel (clinical/panel_scope.py) and sends the statement of
        # that scope; it goes into the signed JSON and is printed by both PDFs (`report_scope_lines`).
        document["report_scope"] = copy.deepcopy(scope)
    if payload.get("recompute_findings_classification"):
        # Variants outside the panel were left out, so the engine's findings classification (computed over every variant) was
        # dropped by the server: recompute it over the variants this report contains, with the run's own QC and run status.
        # A negative-result run (kept by the server: its facts are run-level) carries its QC and outcome in its own block.
        negative = document.get("negative_result") if isinstance(document.get("negative_result"), dict) else {}
        document["findings_classification"] = classify_findings(
            document.get("variants") or [],
            qc_assessment=document.get("qc_assessment") or negative.get("qc"),
            run_status=document.get("run_status"),
            negative_outcome=negative.get("outcome"),
            # The engine passes the calls the sequencer could not make; without them a panel-limited run with no-calls would
            # read as negative-eligible (RULE: a no-call is never read as a negative).
            calls_not_assessed=document.get("vcf_calls_not_assessed"),
        )
    signer = payload["signer"]
    identity = ClinicianIdentity(
        full_name=signer["full_name"],
        registration_number=signer["registration_number"],
        hospital=signer["hospital"],
        user_id=signer.get("user_id"),
    )
    physician = identity.physician_string()
    identity = payload.get("identity") or {}
    if identity.get("platform_sample_id"):
        document["platform_sample_id"] = str(identity["platform_sample_id"])
    document["patient_meta_sha256"] = patient_meta_sha256({"physician": physician})  # RPT-20: the patient block it prints
    document["review_status"] = "reviewed"
    document["reviewed_by"] = physician
    document["reviewed_at"] = payload["reviewed_at"]
    document["content_hash_version"] = CONTENT_HASH_VERSION
    document["content_hash"] = compute_content_hash(document)

    os.makedirs(output_dir, exist_ok=True)
    results_path = os.path.join(output_dir, "signed_results.json")
    with open(results_path, "w", encoding="utf-8") as fh:
        json.dump(document, fh, indent=2)
    patient_meta: Dict[str, Any] = {"physician": physician}
    # The report's clinical status NOW (a re-analysis or amendment that exists already) is stated in the PDFs and NOT in the signed
    # JSON, exactly as `review.signoff` has always done (`_with_revision`): the signed document never carries current status.
    rendered = apply_report_revision(copy.copy(document), payload["revision"]) if "revision" in payload else document
    extra = _genomic_layer_flowables(payload, physician)
    generate_pdf(rendered, os.path.join(output_dir, "full.pdf"), patient_meta=patient_meta, extra_flowables=extra)
    generate_short_pdf(
        rendered,
        os.path.join(output_dir, "short.pdf"),
        patient_meta=patient_meta,
        companion_filename=FULL_PDF_COMPANION,
    )
    meta = {"content_hash": document["content_hash"], "content_hash_version": CONTENT_HASH_VERSION}
    with open(os.path.join(output_dir, "render_meta.json"), "w", encoding="utf-8") as fh:
        json.dump(meta, fh)
    return meta


def main(argv: list) -> int:
    if len(argv) != 3:
        sys.stderr.write("usage: python -m report.final_render_cli <input.json> <output_dir>\n")
        return 2
    with open(argv[1], "r", encoding="utf-8") as fh:
        payload = json.load(fh)
    render(payload, argv[2])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
