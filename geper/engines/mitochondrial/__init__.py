"""Mitochondrial (chrM) heteroplasmy engine: samtools mpileup / counts TSV -> ``geper-genomic-result/1`` (mitochondrial).

Modules
  reference       GRCh38 chrM / rCRS only (16,569 bp); anything else is refused.
  pileup          mpileup and counts-TSV parsing into per-position, per-strand allele counts.
  caller          explicitly configured calling rule, Wilson 95 % CI, strand check, detection limit per position.
  interpretation  gnomAD-mt evidence via pipeline.mtdna.population and the existing McCormick 2020 criteria in
                  pipeline.acmg_rules; benign only on BA1; never positive.
  engine          the adapter to the shared format (shared.analysis_registry.build_result).

Status: implemented and technically tested with synthetic data only. NOT analytically or clinically validated. See
docs/engines/MITOCHONDRIAL_ENGINE.md.

Import note: like the rest of geper/, this package expects geper/ (for ``pipeline``) and the repository root (for ``shared``)
on sys.path.
"""

from .caller import CallerConfig, ConfigError, detection_limit, wilson_interval
from .engine import ENGINE_NAME, ENGINE_VERSION, RULESET_VERSION, QcConfig, run
from .pileup import PileupParseError, PositionCounts, iter_counts_tsv, iter_mpileup, parse_bases
from .reference import MtReference, ReferenceError_, grch38_chrm, reference_from_fasta

__all__ = [
    "ENGINE_NAME",
    "ENGINE_VERSION",
    "RULESET_VERSION",
    "CallerConfig",
    "ConfigError",
    "MtReference",
    "PileupParseError",
    "PositionCounts",
    "QcConfig",
    "ReferenceError_",
    "detection_limit",
    "grch38_chrm",
    "iter_counts_tsv",
    "iter_mpileup",
    "parse_bases",
    "reference_from_fasta",
    "run",
    "wilson_interval",
]
