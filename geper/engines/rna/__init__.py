"""RNA engine (analysis_type ``rna``): splice junctions, expression outliers and fusion transcripts from standard tool outputs.

Reads STAR ``SJ.out.tab`` and ``Log.final.out``, a gene x sample counts matrix, Arriba ``fusions.tsv`` and optionally
STAR-Fusion predictions; runs no aligner or caller itself. Emits one ``geper-genomic-result/1`` document through
``shared.analysis_registry.build_result``. Every result is an observation (category ``unclassified``); nothing here reads or
writes an ACMG/AMP criterion. See docs/engines/RNA_ENGINE.md.
"""

from .adapter import run_rna_analysis
from .annotation import Annotation, parse_gtf
from .common import ENGINE_NAME, ENGINE_VERSION, RULESET_VERSION, RnaInputError, canonical_contig
from .config import RnaConfig, Threshold
from .expression import analyse_expression, parse_counts_matrix, robust_z, size_factors
from .fusions import parse_arriba, parse_star_fusion
from .junctions import FocusVariant, analyse_junctions, classify_junction, parse_sj_out_tab
from .qc import parse_star_log_final, qc_from_log

__all__ = [
    "ENGINE_NAME",
    "ENGINE_VERSION",
    "RULESET_VERSION",
    "Annotation",
    "FocusVariant",
    "RnaConfig",
    "RnaInputError",
    "Threshold",
    "analyse_expression",
    "analyse_junctions",
    "canonical_contig",
    "classify_junction",
    "parse_arriba",
    "parse_counts_matrix",
    "parse_gtf",
    "parse_sj_out_tab",
    "parse_star_fusion",
    "parse_star_log_final",
    "qc_from_log",
    "robust_z",
    "run_rna_analysis",
    "size_factors",
]
