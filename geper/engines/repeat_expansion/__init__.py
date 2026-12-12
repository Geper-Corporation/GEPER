"""Repeat-expansion (short tandem repeat) engine emitting ``geper-genomic-result/1`` documents.

Status: implemented and technically tested; NOT analytically or clinically validated. Catalogue thresholds are unverified
pending laboratory-director review. See docs/engines/REPEAT_EXPANSION_ENGINE.md.

Entry points: ``analyse_file`` / ``analyse_bytes`` with a ``RepeatEngineConfig``; ``load_catalogue`` for the catalogue.
"""

from .catalogue import Catalogue, CatalogueError, Locus, load_catalogue, parse_catalogue
from .engine import (
    ENGINE_NAME,
    ENGINE_VERSION,
    LIMITATIONS,
    RepeatConfigError,
    RepeatEngineConfig,
    analyse_bytes,
    analyse_file,
)
from .interpret import LOWER_BOUND_NOTE, RULESET_ID, interpret_allele, interpret_locus
from .parsers import RepeatInputError, parse_expansionhunter_vcf, parse_generic_tsv

__all__ = [
    "Catalogue",
    "CatalogueError",
    "ENGINE_NAME",
    "ENGINE_VERSION",
    "LIMITATIONS",
    "LOWER_BOUND_NOTE",
    "Locus",
    "RULESET_ID",
    "RepeatConfigError",
    "RepeatEngineConfig",
    "RepeatInputError",
    "analyse_bytes",
    "analyse_file",
    "interpret_allele",
    "interpret_locus",
    "load_catalogue",
    "parse_catalogue",
    "parse_expansionhunter_vcf",
    "parse_generic_tsv",
]
