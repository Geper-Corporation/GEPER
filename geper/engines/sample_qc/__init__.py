"""Sample-level QC gate: ``geper-sample-qc/1`` documents (pure stdlib; plain or gzip VCF, streamed once).

Modules
  vcf            streaming VCF reader (reuses geper/engines/genome_wide/common.py for header, naming and assembly checks).
  config         ``SampleQcConfig.from_mapping``: per-metric thresholds, their source and a required flag; no defaults.
  metrics        metric record shape; Ti/Tv, het/hom-alt ratio, SNV and indel counts.
  sex            genetic sex CHECK (chrX non-PAR heterozygosity, chrX/chrY idxstats depth ratios; cited PAR table).
  contamination  CHARR contamination estimate (Lu et al. 2023) from hom-alt allele balance.
  fingerprint    SNP-panel identity fingerprint: ``make_fingerprint``, comparison with an expected fingerprint.
  ped            minimal PED parser and pedigree kinship coefficients.
  relatedness    KING-robust kinship (Manichaikul et al. 2010) and comparison with the PED.
  engine         ``run_sample_qc`` and ``validate_sample_qc``.

A QC gate, not an analysis layer: it creates no findings and never produces a negative result. NOT validated (synthetic
engineering tests only). See docs/engines/SAMPLE_QC_ENGINE.md.
"""

from .config import ConfigError, MetricConfig, SampleQcConfig
from .engine import ENGINE_NAME, ENGINE_VERSION, SCHEMA_VERSION, run_sample_qc, validate_sample_qc
from .fingerprint import make_fingerprint
from .ped import parse_ped
from .vcf import SampleQcRefusal

__all__ = [
    "ENGINE_NAME",
    "ENGINE_VERSION",
    "SCHEMA_VERSION",
    "ConfigError",
    "MetricConfig",
    "SampleQcConfig",
    "SampleQcRefusal",
    "make_fingerprint",
    "parse_ped",
    "run_sample_qc",
    "validate_sample_qc",
]
