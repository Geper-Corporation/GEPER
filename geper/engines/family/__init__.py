"""geper/engines/family: family-based and phase-aware OBSERVATIONS for a reviewer (trio analysis).

* ``ped``       standard 6-column PED parsing and single-family validation;
* ``genotypes`` trio genotype ingestion from one multi-sample VCF or three single-sample VCFs (gVCF / all-sites aware);
* ``genes``     gene assignment from a gene-interval file or geper_results.json, for compound-heterozygosity grouping;
* ``pars``      pseudoautosomal-region table (GRC, cited);
* ``config``    caller-supplied thresholds, each with its source (no defaults);
* ``analysis``  Mendelian consistency and trio QC, de novo candidates, inherited-pattern and compound-het observations.

Nothing here applies an ACMG/AMP criterion or classifies a variant: PS2/PM6/PM3/BP2 remain "never integrated" in
geper/pipeline/acmg_rules.py. ``analyse_family`` returns a supplementary section that
``geper.engines.small_variant.attach_supplementary_sections`` attaches to a small-variant document without touching its
findings. No registry layer exists for this analysis. Method and limitations: docs/engines/FAMILY_ENGINE.md.
"""

from .analysis import ACMG_NOTE, SCHEMA, SECTION, analyse_family
from .config import ConfigRefusal
from .genotypes import FamilyRefusal
from .ped import PedRefusal, parse_ped

__all__ = [
    "ACMG_NOTE",
    "SCHEMA",
    "SECTION",
    "ConfigRefusal",
    "FamilyRefusal",
    "PedRefusal",
    "analyse_family",
    "parse_ped",
]
