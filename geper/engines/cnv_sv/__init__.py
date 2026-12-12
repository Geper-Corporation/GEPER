"""geper/engines/cnv_sv: CNV interpretation (Riggs et al. 2020) and SV gene annotation, emitting ``geper-genomic-result/1``.

Modules
  reference_data  explicit reference datasets (gene intervals, ClinGen dosage, benign CNV regions, exon structures) and
                  their loaders; assembly-checked, never fetched at analysis time
  riggs2020       ACMG/ClinGen CNV point scoring for copy-number losses and gains
  annotation      gene overlap / breakpoint-in-gene annotation for CNV and SV records
  adapter         call-set document + interpretation -> shared genomic-result document

Not validated (analytically or clinically). See docs/engines/CNV_SV_ENGINE.md.
"""

from .adapter import (
    ANALYSIS_CNV,
    ANALYSIS_SV,
    ENGINE_NAME,
    ENGINE_VERSION,
    CallSetMismatch,
    analyse_call_set,
    analyse_vcf,
    evaluate_qc,
    interpret_record,
    not_tested,
)
from .annotation import annotate_record
from .reference_data import (
    AssemblyMismatch,
    BenignRegion,
    DosageRecord,
    ExonStructure,
    FunctionalElement,
    GeneInterval,
    ReferenceBundle,
    ReferenceDataError,
    load_benign_regions_tsv,
    load_clingen_dosage_tsv,
    load_exon_structures_json,
    load_gene_intervals_tsv,
    load_mane_summary,
)
from .riggs2020 import GAIN, LOSS, RULESET_STATUS, RULESET_VERSION, classify_points, score_cnv

__all__ = [
    "ANALYSIS_CNV",
    "ANALYSIS_SV",
    "ENGINE_NAME",
    "ENGINE_VERSION",
    "GAIN",
    "LOSS",
    "RULESET_STATUS",
    "RULESET_VERSION",
    "AssemblyMismatch",
    "BenignRegion",
    "CallSetMismatch",
    "DosageRecord",
    "ExonStructure",
    "FunctionalElement",
    "GeneInterval",
    "ReferenceBundle",
    "ReferenceDataError",
    "analyse_call_set",
    "analyse_vcf",
    "annotate_record",
    "classify_points",
    "evaluate_qc",
    "interpret_record",
    "load_benign_regions_tsv",
    "load_clingen_dosage_tsv",
    "load_exon_structures_json",
    "load_gene_intervals_tsv",
    "load_mane_summary",
    "not_tested",
    "score_cnv",
]
