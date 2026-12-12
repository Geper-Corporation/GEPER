"""Adapter: STAR / Arriba / STAR-Fusion / count-matrix outputs -> one ``geper-genomic-result/1`` document (analysis_type rna).

This engine runs no aligner or caller. It reads the files those tools wrote, checks them against the declared assembly and
annotation, and builds the document ONLY through ``shared.analysis_registry.build_result``.

Fail-closed rules applied here (on top of the shared format's own):
  * tissue of origin, assembly, reference genome and (when junctions are supplied) the annotation are required: refused
    otherwise (RnaInputError, no document);
  * an annotation/reference assembly that contradicts the declared assembly is refused; contig naming differences
    (chr1 vs 1) are harmonised explicitly on canonical names and recorded in the limitations;
  * a sub-analysis whose input was not supplied is unanalysed scope with a reason, never negative;
  * a refused expression sub-analysis (cohort too small) leaves its gene rows ``unsupported`` and adds a failing QC metric,
    so the document derives ``unavailable``;
  * no finding writes, reads or weighs an ACMG/AMP criterion. Every interpretation is ``unclassified``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Union

from shared import analysis_registry
from shared import genomic_result as gr

from .annotation import Annotation, parse_gtf
from .common import (
    ENGINE_NAME,
    ENGINE_VERSION,
    RULESET_VERSION,
    InputFile,
    RnaInputError,
    canonical_contig,
    file_identity,
)
from .config import RnaConfig
from .expression import ExpressionAnalysis, analyse_expression, parse_counts_matrix
from .fusions import FusionParse, fusion_findings, fusion_record_counts, parse_arriba, parse_star_fusion
from .junctions import (
    ANNOTATED,
    NOT_EXPRESSED_REASON,
    FocusVariant,
    JunctionAnalysis,
    analyse_junctions,
    parse_sj_out_tab,
)
from .qc import overall_verdict, parse_star_log_final, qc_from_log

PathLike = Union[str, Path]

SUB_SPLICE = "splice_junctions"
SUB_EXPRESSION = "expression_outliers"
SUB_FUSIONS = "fusions"

FIXED_LIMITATIONS = (
    "Not validated: no analytical or clinical validation study exists for the RNA engine. Engineering tests on synthetic "
    "data show the code behaves as written, not that its results are correct for patients.",
    "Every RNA result is an OBSERVATION (interpretation category 'unclassified'). No validated RNA interpretation standard is "
    "implemented; no ClinGen SVI RNA-based PVS1/PS3 ruleset exists in GEPER, and RNA evidence never sets, changes or weighs "
    "an ACMG/AMP criterion.",
    "Tissue-specific expression: a gene not expressed in the sampled tissue cannot be assessed and is listed as unanalysed "
    "('not expressed in this tissue'), never as normal.",
    "Nonsense-mediated decay can remove aberrant transcripts before sequencing, hiding splice defects and lowering "
    "expression; no NMD inhibition status is recorded.",
    "Intron retention is not assessed (SJ.out.tab carries split reads only). Splicing outliers against a cohort (FRASER-style) "
    "are not implemented; junction usage is computed within the patient sample only.",
    "Expression outliers use a robust z-score against the supplied reference cohort; hidden confounders (batch, sex, age, RNA "
    "quality) are not modelled (no OUTRIDER autoencoder). Results depend entirely on the cohort being processed identically "
    "from the same tissue.",
    "Fusion transcripts are mainly an oncology finding; germline diagnostic interpretation of fusions is out of scope.",
)


def _require_str(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RnaInputError(f"{name} is required")
    return value.strip()


def _evidence(source: str, ident: InputFile, version: Optional[str]) -> Dict[str, Any]:
    e: Dict[str, Any] = {
        "source": source,
        "status": "version_known" if version else "hash_only",
        "content_hash": ident.sha256,
        "hash_algorithm": "sha256",
        "file_name": ident.name,
    }
    if version:
        e["version"] = version
    return e


def _unanalysed(kind: str, ident: str, reason: str, sub: str, **extra: Any) -> Dict[str, Any]:
    d: Dict[str, Any] = {"kind": kind, "id": ident, "reason": reason, "sub_analysis": sub}
    d.update(extra)
    return d


def run_rna_analysis(
    *,
    sample_id: str,
    run_id: str,
    tissue: str,
    assembly: str,
    reference: Mapping[str, Any],
    config: RnaConfig,
    annotation_gtf: Optional[PathLike] = None,
    annotation_info: Optional[Mapping[str, Any]] = None,
    star_log_final: Optional[PathLike] = None,
    sj_out_tab: Optional[PathLike] = None,
    counts_matrix: Optional[PathLike] = None,
    patient_sample: Optional[str] = None,
    arriba_fusions: Optional[PathLike] = None,
    star_fusion_predictions: Optional[PathLike] = None,
    genes_of_interest: Optional[Sequence[str]] = None,
    focus_variants: Sequence[Mapping[str, Any]] = (),
    tool_versions: Optional[Mapping[str, str]] = None,
    completion_attested_by: Optional[str] = None,
) -> Dict[str, Any]:
    tissue = _require_str("tissue of origin", tissue)
    sample_id = _require_str("sample_id", sample_id)
    run_id = _require_str("run_id", run_id)
    if assembly not in gr.ASSEMBLIES:
        raise RnaInputError(f"assembly {assembly!r} not supported (GRCh37 or GRCh38)")
    ref = dict(reference)
    _require_str("reference.name", ref.get("name"))
    _require_str("reference.version", ref.get("version"))
    if ref.get("assembly") is not None and ref["assembly"] != assembly:
        raise RnaInputError(f"reference assembly {ref['assembly']} contradicts declared assembly {assembly}")
    ref.setdefault("assembly", assembly)
    versions = dict(tool_versions or {})
    if not any((sj_out_tab, counts_matrix, arriba_fusions, star_fusion_predictions)):
        raise RnaInputError("no RNA sub-analysis input supplied (SJ.out.tab, counts matrix or fusion calls)")
    if sj_out_tab is not None and annotation_gtf is None:
        raise RnaInputError("splice-junction analysis needs the transcript annotation (GTF) used for alignment")
    variants = [FocusVariant.from_mapping(v) for v in focus_variants]
    if variants and sj_out_tab is None:
        raise RnaInputError("focus variants were given but no SJ.out.tab was supplied")

    inputs: List[InputFile] = []
    provenance: List[Dict[str, Any]] = []
    analysed: List[Dict[str, Any]] = []
    unanalysed: List[Dict[str, Any]] = []
    findings: List[Dict[str, Any]] = []
    limitations: List[str] = list(FIXED_LIMITATIONS)
    limitations.append(f"Tissue of origin: {tissue}. Results apply to this tissue only.")
    counts = {k: 0 for k in gr.RECORD_OUTCOMES}

    def add_counts(c: Mapping[str, int]) -> None:
        for k, v in c.items():
            counts[k] += v

    # ── annotation ────────────────────────────────────────────────────────────────────────────────────────────────────
    ann: Optional[Annotation] = None
    if annotation_gtf is not None:
        info = dict(annotation_info or {})
        ann_name = _require_str("annotation_info.name", info.get("name"))
        ann_version = _require_str("annotation_info.version", info.get("version"))
        if info.get("assembly") is not None and info["assembly"] != assembly:
            raise RnaInputError(f"annotation assembly {info['assembly']} contradicts declared assembly {assembly}")
        gtf_path = Path(annotation_gtf)
        gtf_id = file_identity("transcript_annotation_gtf", gtf_path)
        ann = parse_gtf(gtf_path)
        if ann.declared_build is not None and ann.declared_build != assembly:
            raise RnaInputError(
                f"annotation header declares {ann.declared_build}, contradicting declared assembly {assembly}"
            )
        if ann.issues.invalid:
            raise RnaInputError(
                f"annotation: {ann.issues.invalid} malformed exon line(s); first: {ann.issues.examples[0]}"
            )
        if not ann.transcripts:
            raise RnaInputError("annotation: no exon records")
        inputs.append(gtf_id)
        provenance.append(
            {
                "source": ann_name,
                "status": "version_known",
                "version": ann_version,
                "content_hash": gtf_id.sha256,
                "hash_algorithm": "sha256",
                "notes": f"transcript annotation (GTF exons); header build: {ann.declared_build or 'not declared'}",
            }
        )

    # ── QC ────────────────────────────────────────────────────────────────────────────────────────────────────────────
    log = None
    if star_log_final is not None:
        p = Path(star_log_final)
        inputs.append(file_identity("star_log_final_out", p))
        log = parse_star_log_final(p)
    qc, qc_notes = qc_from_log(log, config)
    limitations.extend(qc_notes)
    metrics: List[Dict[str, Any]] = list(qc["metrics"])

    # ── splice junctions ──────────────────────────────────────────────────────────────────────────────────────────────
    ja: Optional[JunctionAnalysis] = None
    if sj_out_tab is not None and ann is not None:
        p = Path(sj_out_tab)
        sj_id = file_identity("star_sj_out_tab", p)
        inputs.append(sj_id)
        sj = parse_sj_out_tab(p)
        analysed_contigs = {canonical_contig(c) for c in config.analysed_contigs}
        in_scope = {j.chrom for j in sj.junctions if j.chrom in analysed_contigs}
        if in_scope and not in_scope & ann.contigs:
            raise RnaInputError(
                "reference/annotation mismatch: no contig of SJ.out.tab is present in the annotation "
                f"(SJ contigs: {sorted(in_scope)[:5]}, annotation contigs: {sorted(ann.contigs)[:5]})"
            )
        if sj.styles.summary() != ann.contig_styles.summary() and sj.junctions:
            limitations.append(
                f"Contig naming harmonised explicitly: SJ.out.tab uses {sj.styles.summary()} names, the annotation uses "
                f"{ann.contig_styles.summary()} names; both were compared on canonical names (chr1 = 1, chrM = MT)."
            )
        ev = _evidence("STAR SJ.out.tab", sj_id, versions.get("STAR"))
        ja = analyse_junctions(
            sj, ann, config, tissue=tissue, genes_of_interest=genes_of_interest, focus_variants=variants, evidence=[ev]
        )
        add_counts(ja.record_counts)
        findings.extend(ja.findings)
        findings.extend(ja.focus_findings)
        # annotation-concordance QC: share of uniquely mapped junction reads on annotated introns
        total = sum(c.junction.unique_reads for c in ja.calls)
        on_annot = sum(c.junction.unique_reads for c in ja.calls if c.event == ANNOTATED)
        frac = on_annot / total if total else None
        t = config.junction_min_annotated_read_fraction
        metrics.append(
            {
                "name": "sj_annotated_junction_read_fraction",
                "value": None if frac is None else round(frac, 6),
                "threshold": t.value,
                "comparison": ">=",
                "threshold_source": t.source,
                "verdict": "not_assessed" if frac is None else ("pass" if frac >= t.value else "fail"),
            }
        )
        _junction_scope(ja, ann, assembly, tissue, genes_of_interest, analysed, unanalysed)
        if sj.issues.invalid:
            limitations.append(
                f"SJ.out.tab: {sj.issues.invalid} malformed line(s) counted as invalid; first: {sj.issues.examples[0]}"
            )
    else:
        unanalysed.append(_unanalysed("genome", f"{assembly}:{SUB_SPLICE}", "STAR SJ.out.tab not supplied", SUB_SPLICE))
    unanalysed.append(
        _unanalysed(
            "genome",
            f"{assembly}:intron_retention",
            "not assessed: SJ.out.tab carries split reads only; intron retention is not implemented",
            SUB_SPLICE,
        )
    )

    # ── expression outliers ───────────────────────────────────────────────────────────────────────────────────────────
    if counts_matrix is not None:
        patient = _require_str("patient_sample (counts-matrix column of the patient)", patient_sample)
        p = Path(counts_matrix)
        mx_id = file_identity("expression_counts_matrix", p)
        inputs.append(mx_id)
        mx = parse_counts_matrix(p, patient)
        ev = _evidence("gene x sample counts matrix (patient + reference cohort)", mx_id, versions.get("counts"))
        ea = analyse_expression(mx, config, tissue=tissue, genes_of_interest=genes_of_interest, evidence=[ev])
        add_counts(ea.record_counts)
        findings.extend(ea.findings)
        t = config.expression_min_cohort_size
        metrics.append(
            {
                "name": "expression_reference_cohort_size",
                "value": ea.cohort_size,
                "threshold": t.value,
                "comparison": ">=",
                "threshold_source": t.source,
                "verdict": "pass" if ea.cohort_size >= t.value else "fail",
            }
        )
        provenance.append(
            {
                "source": "expression reference cohort",
                "status": "hash_only",
                "content_hash": mx_id.sha256,
                "hash_algorithm": "sha256",
                "notes": f"{ea.cohort_size} reference samples in {mx_id.name}; tissue declared for the patient: {tissue}",
            }
        )
        _expression_scope(ea, assembly, tissue, genes_of_interest, analysed, unanalysed)
        if mx.issues.invalid:
            limitations.append(
                f"Counts matrix: {mx.issues.invalid} malformed row(s) counted as invalid; first: {mx.issues.examples[0]}"
            )
    else:
        unanalysed.append(
            _unanalysed("genome", f"{assembly}:{SUB_EXPRESSION}", "gene counts matrix not supplied", SUB_EXPRESSION)
        )

    # ── fusions ───────────────────────────────────────────────────────────────────────────────────────────────────────
    fusion_inputs = [
        ("arriba", arriba_fusions, "Arriba fusions.tsv"),
        ("star-fusion", star_fusion_predictions, "STAR-Fusion"),
    ]
    any_fusion = False
    for caller, path, label in fusion_inputs:
        if path is None:
            continue
        any_fusion = True
        p = Path(path)
        fid = file_identity(f"{caller.replace('-', '_')}_fusion_calls", p)
        inputs.append(fid)
        fp: FusionParse = parse_arriba(p) if caller == "arriba" else parse_star_fusion(p, config)
        add_counts(fusion_record_counts(fp))
        ev = _evidence(label, fid, versions.get("Arriba" if caller == "arriba" else "STAR-Fusion"))
        findings.extend(fusion_findings(fp, config, tissue=tissue, evidence=[ev]))
        analysed.append(
            {
                "kind": "genome",
                "id": f"{assembly}:{SUB_FUSIONS}:{caller}",
                "sub_analysis": SUB_FUSIONS,
                "caller": caller,
                "calls": len(fp.calls),
                "tissue": tissue,
            }
        )
        if fp.issues.invalid:
            limitations.append(
                f"{label}: {fp.issues.invalid} malformed row(s) counted as invalid; first: {fp.issues.examples[0]}"
            )
    if not any_fusion:
        unanalysed.append(
            _unanalysed("genome", f"{assembly}:{SUB_FUSIONS}", "fusion caller output not supplied", SUB_FUSIONS)
        )

    qc = {"verdict": overall_verdict(metrics), "metrics": metrics}
    finished = log is not None and bool(log.values.get("Finished on"))
    if completion_attested_by:
        completion = {"status": "completed", "attested_by": completion_attested_by}
    elif finished:
        completion = {
            "status": "completed",
            "attested_by": "STAR Log.final.out 'Finished on' (written when the mapping job completes)",
        }
    else:
        completion = {"status": "not_attested"}

    doc: Dict[str, Any] = analysis_registry.build_result(
        analysis_type=gr.RNA,
        performed=True,
        sample_id=sample_id,
        run_id=run_id,
        engine={"name": ENGINE_NAME, "version": ENGINE_VERSION, "ruleset_version": RULESET_VERSION},
        assembly=assembly,
        reference=ref,
        inputs=[i.to_record() for i in inputs],
        completion=completion,
        qc=qc,
        analysed_scope=analysed,
        unanalysed_scope=unanalysed,
        record_counts=counts,
        findings=findings,
        provenance=provenance,
        limitations=limitations,
    )
    return doc


def _gene_label(ann: Annotation, gid: str) -> str:
    g = ann.genes[gid]
    return g.gene_name if g.gene_name == gid else f"{g.gene_name} ({gid})"


def _junction_scope(
    ja: JunctionAnalysis,
    ann: Annotation,
    assembly: str,
    tissue: str,
    genes_of_interest: Optional[Sequence[str]],
    analysed: List[Dict[str, Any]],
    unanalysed: List[Dict[str, Any]],
) -> None:
    if genes_of_interest is not None:
        for gid in ja.expressed_genes:
            analysed.append(
                {
                    "kind": "gene",
                    "id": _gene_label(ann, gid),
                    "sub_analysis": SUB_SPLICE,
                    "junction_unique_reads": ja.gene_reads.get(gid, 0),
                    "tissue": tissue,
                }
            )
        for gid in ja.not_expressed_genes:
            unanalysed.append(
                _unanalysed(
                    "gene",
                    _gene_label(ann, gid),
                    NOT_EXPRESSED_REASON,
                    SUB_SPLICE,
                    junction_unique_reads=ja.gene_reads.get(gid, 0),
                )
            )
        for gid in ja.single_exon_genes:
            unanalysed.append(
                _unanalysed("gene", _gene_label(ann, gid), "single-exon gene: no introns to assess", SUB_SPLICE)
            )
        for key in genes_of_interest:
            if ann.gene_by_name_or_id(key) is None:
                unanalysed.append(_unanalysed("gene", key, "gene not in the transcript annotation", SUB_SPLICE))
    else:
        if ja.expressed_genes:
            analysed.append(
                {
                    "kind": "genome",
                    "id": f"{assembly}:{SUB_SPLICE}:expressed_genes",
                    "sub_analysis": SUB_SPLICE,
                    "gene_count": len(ja.expressed_genes),
                    "gene_ids": list(ja.expressed_genes),
                    "tissue": tissue,
                }
            )
        if ja.not_expressed_genes:
            unanalysed.append(
                _unanalysed(
                    "genome",
                    f"{assembly}:{SUB_SPLICE}:genes_not_expressed",
                    NOT_EXPRESSED_REASON,
                    SUB_SPLICE,
                    gene_count=len(ja.not_expressed_genes),
                    gene_ids=list(ja.not_expressed_genes),
                )
            )
        if ja.single_exon_genes:
            unanalysed.append(
                _unanalysed(
                    "genome",
                    f"{assembly}:{SUB_SPLICE}:single_exon_genes",
                    "single-exon genes: no introns to assess",
                    SUB_SPLICE,
                    gene_count=len(ja.single_exon_genes),
                    gene_ids=list(ja.single_exon_genes),
                )
            )
    analysed.extend(ja.focus_analysed)
    unanalysed.extend(ja.focus_unanalysed)
    for contig, n in sorted(ja.out_of_scope_rows.items()):
        unanalysed.append(
            _unanalysed("chromosome", contig, "contig outside the configured analysed contigs", SUB_SPLICE, rows=n)
        )
    for contig, n in sorted(ja.unsupported_rows.items()):
        unanalysed.append(
            _unanalysed("chromosome", contig, "contig absent from the transcript annotation", SUB_SPLICE, rows=n)
        )


def _expression_scope(
    ea: ExpressionAnalysis,
    assembly: str,
    tissue: str,
    genes_of_interest: Optional[Sequence[str]],
    analysed: List[Dict[str, Any]],
    unanalysed: List[Dict[str, Any]],
) -> None:
    if ea.refused_reason is not None:
        unanalysed.append(_unanalysed("genome", f"{assembly}:{SUB_EXPRESSION}", ea.refused_reason, SUB_EXPRESSION))
        return
    wanted = set(genes_of_interest) if genes_of_interest is not None else None

    def keep(genes: List[str]) -> List[str]:
        return genes if wanted is None else [g for g in genes if g in wanted]

    groups = (
        (keep(ea.not_expressed_genes), NOT_EXPRESSED_REASON + " (reference cohort median CPM below threshold)"),
        (keep(ea.no_variation_genes), "no variation in the reference cohort (MAD = 0): z-score undefined"),
    )
    assessed = keep(ea.assessed_genes)
    if wanted is not None:
        for g in assessed:
            analysed.append({"kind": "gene", "id": g, "sub_analysis": SUB_EXPRESSION, "tissue": tissue})
        for genes, reason in groups:
            for g in genes:
                unanalysed.append(_unanalysed("gene", g, reason, SUB_EXPRESSION))
        present = set(ea.assessed_genes) | set(ea.not_expressed_genes) | set(ea.no_variation_genes)
        for g in sorted(wanted - present):
            unanalysed.append(_unanalysed("gene", g, "gene not in the counts matrix", SUB_EXPRESSION))
        return
    if assessed:
        analysed.append(
            {
                "kind": "genome",
                "id": f"{assembly}:{SUB_EXPRESSION}:assessed_genes",
                "sub_analysis": SUB_EXPRESSION,
                "gene_count": len(assessed),
                "cohort_size": ea.cohort_size,
                "tissue": tissue,
            }
        )
    for genes, reason in groups:
        if genes:
            label = "genes_not_expressed" if genes is groups[0][0] else "genes_without_cohort_variation"
            unanalysed.append(
                _unanalysed(
                    "genome",
                    f"{assembly}:{SUB_EXPRESSION}:{label}",
                    reason,
                    SUB_EXPRESSION,
                    gene_count=len(genes),
                    gene_ids=genes,
                )
            )
