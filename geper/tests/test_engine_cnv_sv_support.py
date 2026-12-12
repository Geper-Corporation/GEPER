"""Shared helpers for the CNV/SV engine tests (geper/engines/cnv_sv), plus checks that every fixture is labelled synthetic.

All fixtures under tests/fixtures/engine_cnv_sv/ are SYNTHETIC: invented genes, scores and regions on GRCh38 coordinates.
They are not real genomic data, contain no patient data, and are not a validation truth set.
"""

from __future__ import annotations

import pathlib
from typing import Any, Dict, List, Mapping, Optional, Sequence

from engines.cnv_sv import reference_data as rd

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "engine_cnv_sv"
REPO = pathlib.Path(__file__).resolve().parents[2]
CLINICAL_GOLDEN = REPO / "clinical" / "tests" / "golden" / "structural_vcf_v1"
GRCH38 = "GRCh38"
REFERENCE_GENOME = {"name": "GRCh38", "version": "GRCh38.p14 (synthetic test declaration)", "assembly": "GRCh38"}


def read(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def full_bundle(**overrides: Any) -> rd.ReferenceBundle:
    """Every dataset supplied (HI-predictor counts supplied and empty). ``overrides`` replace fields, e.g. dosage=None."""
    genes, p1 = rd.load_gene_intervals_tsv(read("genes_grch38.tsv"), GRCH38, source="synthetic genes")
    d1, p2, _ = rd.load_clingen_dosage_tsv(read("clingen_gene_curation_synthetic_GRCh38.tsv"), GRCH38)
    d2, p3, _ = rd.load_clingen_dosage_tsv(read("clingen_region_curation_synthetic_GRCh38.tsv"), GRCH38)
    benign, p4 = rd.load_benign_regions_tsv(read("benign_regions_grch38.tsv"), GRCH38, source="synthetic benign")
    exons, p5 = rd.load_exon_structures_json(read("exon_structures_grch38.json"), GRCH38, source="synthetic exons")
    fields: Dict[str, Any] = dict(
        genes=genes,
        dosage=d1 + d2,
        benign_regions=benign,
        exon_structures=exons,
        hi_predictor_counts={},
        provenance=[p1, p2, p3, p4, p5],
    )
    fields.update(overrides)
    return rd.ReferenceBundle(GRCH38, **fields)


def gene(symbol: str, chrom: str, start: int, end: int, biotype: str = "protein_coding", strand: Optional[str] = "+"):
    return rd.GeneInterval(symbol, chrom, start, end, biotype, strand)


def bundle(
    genes: Optional[Sequence[rd.GeneInterval]] = (),
    dosage: Optional[Sequence[rd.DosageRecord]] = (),
    benign: Optional[Sequence[rd.BenignRegion]] = (),
    exons: Optional[Mapping[str, rd.ExonStructure]] = None,
    predictors: Optional[Mapping[str, int]] = None,
    elements: Optional[Sequence[rd.FunctionalElement]] = None,
    assembly: str = GRCH38,
) -> rd.ReferenceBundle:
    return rd.ReferenceBundle(
        assembly,
        genes=None if genes is None else list(genes),
        dosage=None if dosage is None else list(dosage),
        benign_regions=None if benign is None else list(benign),
        exon_structures=exons,
        hi_predictor_counts=predictors,
        functional_elements=elements,
    )


def passing_qc() -> List[Dict[str, Any]]:
    return [
        {
            "name": "caller_reported_mapq_mean",
            "value": 58.0,
            "threshold": 40.0,
            "comparison": ">=",
            "threshold_source": "synthetic lab SOP (test)",
        },
        {
            "name": "caller_reported_noise_mad",
            "value": 0.12,
            "threshold": 0.25,
            "comparison": "<=",
            "threshold_source": "synthetic lab SOP (test)",
        },
    ]


SCOPE = [{"kind": "genome", "id": "GRCh38 primary chromosomes (synthetic test scope)"}]


def met_codes(interp: Mapping[str, Any]) -> List[str]:
    return [c["code"] for c in interp["criteria"] if c["status"] == "met"]


def criterion(interp: Mapping[str, Any], code: str) -> Dict[str, Any]:
    return next(c for c in interp["criteria"] if c["code"] == code)


def test_every_fixture_is_labelled_synthetic() -> None:
    for path in FIXTURES.iterdir():
        assert "SYNTHETIC" in path.read_text(encoding="utf-8"), path.name
