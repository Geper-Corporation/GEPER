"""Repeat-expansion engine: input file + catalogue + explicit configuration -> one ``geper-genomic-result/1`` document.

Fail-closed rules applied here (on top of shared/genomic_result.py's own):
  * every QC threshold comes from ``RepeatEngineConfig`` with its ``*_source``; there are no defaults;
  * a requested catalogue locus that is absent from the input, not called, below the coverage minimum, malformed,
    duplicated, or reported with a different repeat unit is put in ``unanalysed_scope`` with a reason and produces no
    finding; the QC metric ``requested_loci_unanalysed`` (threshold 0, an engine invariant) then fails, so the section can
    never read ``negative`` while a requested locus was not analysed;
  * malformed records count as ``invalid`` (which by itself makes the section ``unavailable``);
  * the assembly must be declared (GRCh37 or GRCh38) and is recorded; a VCF header that names the other build is refused.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from shared import analysis_registry

from .catalogue import Catalogue, Locus, load_catalogue
from .interpret import RULESET_ID, SCHEME, interpret_locus
from .parsers import (
    InvalidRecord,
    LocusRecord,
    ParsedInput,
    RepeatInputError,
    parse_expansionhunter_vcf,
    parse_generic_tsv,
)

ENGINE_NAME = "geper.engines.repeat_expansion"
ENGINE_VERSION = "0.1.0"
ANALYSIS_TYPE = "repeat_expansion"
SUPPORTED_ASSEMBLIES: Tuple[str, ...] = ("GRCh37", "GRCh38")
INPUT_FORMATS: Tuple[str, ...] = ("expansionhunter_vcf", "generic_tsv")
UNANALYSED_INVARIANT_SOURCE = (
    f"engine invariant ({RULESET_ID}): a requested catalogue locus that was not analysed never permits a negative"
)

LIMITATIONS: Tuple[str, ...] = (
    "Not validated: no analytical or clinical validation study exists for this layer. Engineering tests show the code "
    "behaves as written, not that its results are correct for patients.",
    "Catalogue thresholds are UNVERIFIED transcriptions pending laboratory-director review against the cited GeneReviews "
    "chapters.",
    "Short-read repeat sizing is reliable only for alleles shorter than the read length; larger alleles are reported as "
    "lower-bound estimates and need orthogonal confirmation (repeat-primed PCR / Southern blot / long-read).",
    "Mosaicism and somatic instability are not assessed.",
    "Repeat interruptions (e.g. FMR1 AGG interruptions) and methylation status are not assessed.",
    "Reliable results require PCR-free whole-genome sequencing; PCR-amplified libraries and capture panels are not "
    "supported inputs.",
    "Only the loci in the catalogue are interpreted; every other locus in the input is listed as unanalysed.",
    "Sex is never inferred; X-linked alleles are reported as the caller gave them.",
)


class RepeatConfigError(ValueError):
    """The engine configuration is missing a required fact or holds an unsupported value."""


@dataclass(frozen=True)
class RepeatEngineConfig:
    sample_id: str
    run_id: str
    assembly: str
    reference: Mapping[str, Any]  # {name, version[, fasta_sha256]}
    read_length_bp: int
    read_length_source: str
    min_locus_coverage: float
    min_locus_coverage_source: str
    input_format: str = "expansionhunter_vcf"
    completion_attested_by: Optional[str] = None  # who attests the caller run completed; None -> not attested
    requested_loci: Optional[Sequence[str]] = None  # None = every catalogue locus

    def validate(self, catalogue: Catalogue) -> None:
        for key in ("sample_id", "run_id", "read_length_source", "min_locus_coverage_source"):
            v = getattr(self, key)
            if not isinstance(v, str) or not v.strip():
                raise RepeatConfigError(f"{key} is required")
        if self.assembly not in SUPPORTED_ASSEMBLIES:
            raise RepeatConfigError(
                f"assembly must be declared as one of {SUPPORTED_ASSEMBLIES}; got {self.assembly!r} (refused)"
            )
        ref = self.reference
        if not isinstance(ref, Mapping) or not all(
            isinstance(ref.get(k), str) and str(ref.get(k)).strip() for k in ("name", "version")
        ):
            raise RepeatConfigError("reference {name, version} is required")
        if ref.get("assembly") is not None and ref.get("assembly") != self.assembly:
            raise RepeatConfigError("reference assembly contradicts the declared assembly")
        if (
            not isinstance(self.read_length_bp, int)
            or isinstance(self.read_length_bp, bool)
            or self.read_length_bp <= 0
        ):
            raise RepeatConfigError("read_length_bp must be a positive integer supplied by the operator")
        if (
            not isinstance(self.min_locus_coverage, (int, float))
            or isinstance(self.min_locus_coverage, bool)
            or self.min_locus_coverage <= 0
        ):
            raise RepeatConfigError("min_locus_coverage must be a positive number supplied by the operator")
        if self.input_format not in INPUT_FORMATS:
            raise RepeatConfigError(f"input_format must be one of {INPUT_FORMATS}")
        if self.completion_attested_by is not None and not str(self.completion_attested_by).strip():
            raise RepeatConfigError("completion_attested_by, when given, must be non-empty")
        if self.requested_loci is not None:
            known = {loc.locus_id for loc in catalogue.loci}
            if not self.requested_loci:
                raise RepeatConfigError("requested_loci, when given, must name at least one locus")
            unknown = [x for x in self.requested_loci if x not in known]
            if unknown:
                raise RepeatConfigError(f"requested loci not in catalogue {catalogue.version}: {unknown}")


_GRCH38_TOKENS = ("grch38", "hg38")
_GRCH37_TOKENS = ("grch37", "hg19", "b37", "hs37")


def check_header_assembly(header_lines: Sequence[str], declared: str) -> str:
    """Refuse a VCF whose ##reference / ##contig header names only the other build. Returns the evidence found."""
    text = " ".join(h.lower() for h in header_lines if h.startswith(("##reference", "##contig", "##assembly")))
    has38 = any(t in text for t in _GRCH38_TOKENS)
    has37 = any(t in text for t in _GRCH37_TOKENS)
    if declared == "GRCh38" and has37 and not has38:
        raise RepeatInputError("VCF header names GRCh37/hg19 but GRCh38 was declared (refused)")
    if declared == "GRCh37" and has38 and not has37:
        raise RepeatInputError("VCF header names GRCh38/hg38 but GRCh37 was declared (refused)")
    if has38 and not has37:
        return "header_names_GRCh38"
    if has37 and not has38:
        return "header_names_GRCh37"
    return "header_names_no_build"


def _citation_evidence(locus: Locus) -> List[Dict[str, Any]]:
    seen: Dict[str, Dict[str, Any]] = {}
    for c in locus.categories:
        url = c.citation.get("url", "")
        if url not in seen:
            seen[url] = {
                "source": f"{c.citation.get('source', 'citation')}: {c.citation.get('chapter', '')}".strip(),
                "status": "unknown",
                "url": url,
                "notes": (
                    f"threshold source for {locus.locus_id}; catalogue review_status={locus.review_status}"
                    + (f"; verified_against={locus.verified_against}" if locus.verified_against else "")
                ),
            }
    return list(seen.values())


def _locus_block(locus: Locus, rec: LocusRecord, assembly: str) -> Dict[str, Any]:
    return {
        "locus_id": locus.locus_id,
        "gene": locus.gene,
        "motif": locus.motif,
        "inheritance": locus.inheritance,
        "condition": locus.condition,
        "caller_locus_id": rec.caller_locus_id,
        "caller_repid": rec.repid,
        "caller_varid": rec.varid,
        "caller_repeat_unit": rec.repeat_unit,
        "chrom": rec.chrom,
        "pos": rec.pos,
        "end": rec.end,
        "reference_repeat_units": rec.reference_units,
        "coordinates_source": "input_file",
        "assembly_declared": assembly,
    }


def analyse_bytes(
    data: bytes, input_name: str, config: RepeatEngineConfig, *, catalogue: Optional[Catalogue] = None
) -> Dict[str, Any]:
    cat = catalogue if catalogue is not None else load_catalogue()
    config.validate(cat)

    parsed: ParsedInput
    if config.input_format == "expansionhunter_vcf":
        parsed = parse_expansionhunter_vcf(data, input_name)
    else:
        parsed = parse_generic_tsv(data, input_name)
    header_evidence = check_header_assembly(parsed.header_lines, config.assembly)

    by_id = cat.by_caller_id()
    requested = list(config.requested_loci) if config.requested_loci is not None else [x.locus_id for x in cat.loci]
    records_for: Dict[str, List[LocusRecord]] = {}
    invalid_for: Dict[str, List[InvalidRecord]] = {}
    off_catalogue: List[Tuple[str, str]] = []

    for rec in parsed.records:
        loc = by_id.get(rec.caller_locus_id)
        if loc is None:
            note = (
                f"REPID {rec.repid} is catalogued but variant {rec.caller_locus_id} is not"
                if rec.repid is not None and rec.repid in by_id
                else "locus not in catalogue"
            )
            off_catalogue.append((f"{rec.caller_locus_id}@line{rec.line_no}", note))
        else:
            records_for.setdefault(loc.locus_id, []).append(rec)
    for inv in parsed.invalid:
        loc = by_id.get(inv.caller_locus_id or "")
        if loc is not None:
            invalid_for.setdefault(loc.locus_id, []).append(inv)

    findings: List[Dict[str, Any]] = []
    analysed: List[Dict[str, Any]] = []
    unanalysed: List[Dict[str, Any]] = []
    metrics: List[Dict[str, Any]] = []
    unsupported = 0
    input_sha = hashlib.sha256(data).hexdigest()
    input_evidence = {
        "source": f"input {config.input_format}: {input_name}",
        "status": "hash_only",
        "content_hash": input_sha,
        "hash_algorithm": "sha256",
    }

    for locus_id in requested:
        locus = cat.locus(locus_id)
        recs = records_for.get(locus_id, [])
        invs = invalid_for.get(locus_id, [])
        coverage: Optional[float] = recs[0].coverage if len(recs) == 1 and not invs else None
        reason: Optional[str] = None
        if invs:
            reason = "record_invalid:" + ",".join(sorted({i.reason for i in invs}))
        elif not recs:
            reason = "absent_from_input: no record for this catalogue locus (never read as normal)"
        elif len(recs) > 1:
            reason = f"duplicate_records: {len(recs)} records for one locus (lines {[r.line_no for r in recs]})"
        else:
            rec = recs[0]
            if rec.repeat_unit is not None and not locus.motif_matches(rec.repeat_unit):
                unsupported += 1
                reason = f"repeat_unit_mismatch: input {rec.repeat_unit} vs catalogue {locus.motif}"
            elif rec.no_call:
                reason = "no_call: the caller did not genotype this locus"
            elif rec.coverage is None:
                reason = "coverage_not_reported: locus coverage is required for QC"
            elif rec.coverage < config.min_locus_coverage:
                reason = f"coverage_below_minimum: {rec.coverage} < {config.min_locus_coverage}"

        if coverage is None:
            cov_verdict = "not_assessed"
        else:
            cov_verdict = "pass" if coverage >= config.min_locus_coverage else "fail"
        metrics.append(
            {
                "name": f"locus_coverage:{locus_id}",
                "value": coverage,
                "threshold": config.min_locus_coverage,
                "comparison": ">=",
                "threshold_source": config.min_locus_coverage_source,
                "verdict": cov_verdict,
            }
        )

        if reason is not None:
            unanalysed.append({"kind": "locus", "id": locus_id, "gene": locus.gene, "reason": reason})
            continue

        rec = recs[0]
        result = interpret_locus(locus, rec.alleles, config.read_length_bp)
        analysed.append(
            {
                "kind": "locus",
                "id": locus_id,
                "gene": locus.gene,
                "coverage": rec.coverage,
                "caller_locus_id": rec.caller_locus_id,
            }
        )
        findings.append(
            {
                "finding_id": f"{ANALYSIS_TYPE}:{locus_id}",
                "locus": _locus_block(locus, rec, config.assembly),
                "call_status": result["call_status"],
                "interpretation": {
                    "scheme": SCHEME,
                    "classification": result["classification"],
                    "category": result["category"],
                    "ruleset": f"{RULESET_ID}+{cat.catalogue_id}@{cat.version}",
                    "catalogue_review_status": locus.review_status,
                    "condition": locus.condition,
                },
                "genotype": rec.genotype,
                "coverage": rec.coverage,
                "read_counts": dict(rec.read_counts),
                "alleles": result["alleles"],
                "orthogonal_confirmation_required": result["orthogonal_confirmation_required"],
                "notes": result["notes"],
                "evidence": _citation_evidence(locus) + [dict(input_evidence)],
                "raw_record": rec.raw,
            }
        )

    for loc in cat.loci:
        if loc.locus_id not in requested:
            unanalysed.append(
                {"kind": "locus", "id": loc.locus_id, "gene": loc.gene, "reason": "not_requested_for_this_run"}
            )
    for oid, note in off_catalogue:
        unanalysed.append({"kind": "locus", "id": oid, "reason": f"not_interpreted: {note} ({cat.version})"})
    for inv in parsed.invalid:
        unanalysed.append(
            {
                "kind": "locus",
                "id": f"{inv.caller_locus_id or 'unidentified'}@line{inv.line_no}",
                "reason": f"invalid_record: {inv.reason}",
            }
        )

    n_unanalysed_requested = sum(1 for u in unanalysed if u["id"] in requested)
    metrics.append(
        {
            "name": "requested_loci_unanalysed",
            "value": n_unanalysed_requested,
            "threshold": 0,
            "comparison": "<=",
            "threshold_source": UNANALYSED_INVARIANT_SOURCE,
            "verdict": "pass" if n_unanalysed_requested == 0 else "fail",
        }
    )
    verdicts = [m["verdict"] for m in metrics]
    qc_verdict = "fail" if "fail" in verdicts else ("pass" if all(v == "pass" for v in verdicts) else "not_assessed")

    completion = (
        {"status": "completed", "attested_by": config.completion_attested_by}
        if config.completion_attested_by
        else {"status": "not_attested"}
    )
    reference = dict(config.reference)
    reference.setdefault("assembly", config.assembly)

    provenance = [
        {
            "source": f"GEPER repeat locus catalogue ({cat.catalogue_id})",
            "status": "version_known",
            "version": cat.version,
            "content_hash": cat.sha256,
            "hash_algorithm": "sha256",
            "notes": "thresholds pending laboratory-director review; per-locus review_status is in each finding",
        },
        {
            "source": "repeat engine configuration",
            "status": "version_known",
            "version": ENGINE_VERSION,
            "notes": (
                f"read_length_bp={config.read_length_bp} (source: {config.read_length_source}); "
                f"min_locus_coverage={config.min_locus_coverage} (source: {config.min_locus_coverage_source}); "
                f"input_format={config.input_format}; assembly_declared={config.assembly} ({header_evidence}); "
                f"requested_loci={','.join(requested)}"
            ),
        },
    ]

    counts = {
        "detected": sum(1 for f in findings if f["call_status"] == "detected"),
        "uncertain": sum(1 for f in findings if f["call_status"] == "uncertain"),
        "unsupported": unsupported,
        "invalid": len(parsed.invalid),
    }

    return analysis_registry.build_result(
        analysis_type=ANALYSIS_TYPE,
        performed=True,
        sample_id=config.sample_id,
        run_id=config.run_id,
        engine={"name": ENGINE_NAME, "version": ENGINE_VERSION, "ruleset_version": f"{RULESET_ID}+{cat.version}"},
        assembly=config.assembly,
        reference=reference,
        inputs=[
            {
                "role": "repeat_genotypes",
                "name": input_name,
                "sha256": input_sha,
                "size_bytes": len(data),
                "format": config.input_format,
            }
        ],
        completion=completion,
        qc={"verdict": qc_verdict, "metrics": metrics},
        analysed_scope=analysed,
        unanalysed_scope=unanalysed,
        record_counts=counts,
        findings=findings,
        provenance=provenance,
        limitations=LIMITATIONS,
    )


def analyse_file(
    path: "os.PathLike[str] | str", config: RepeatEngineConfig, *, catalogue: Optional[Catalogue] = None
) -> Dict[str, Any]:
    """Read ``path`` (uncompressed or gzip) and return the ``geper-genomic-result/1`` document. The input checksum is the
    sha256 of the file bytes exactly as stored."""
    p = Path(path)
    try:
        data = p.read_bytes()
    except OSError as exc:
        raise RepeatInputError(f"cannot read {p}: {exc}") from exc
    return analyse_bytes(data, p.name, config, catalogue=catalogue)
