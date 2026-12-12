"""geper/engines/genome_wide: genome-wide OBSERVATION analyses with no registry layer of their own.

* ``roh``         runs of homozygosity from one sample's genotypes, with a uniparental-isodisomy PATTERN flag;
* ``aneuploidy``  autosomal whole-chromosome dosage screen from ``samtools idxstats`` read counts (WGS only);
* ``mosaicism``   possible-mosaicism flags from the allele fractions already in ``geper_results.json``.

``shared/genomic_result.py`` has no analysis type for these and none is invented here. Each analysis returns a plain typed
result with ``to_findings()`` (findings in the shared finding shape, always observations: call_status ``uncertain``, category
``unclassified`` or ``uncertain``) and ``to_section()``, which ``geper.engines.small_variant.attach_supplementary_sections``
can attach to a small-variant document WITHOUT changing its findings or section state. Whether any of these deserves its own
registry layer is an owner decision (docs/engines/ADDITIONAL_CAPABILITIES.md). None is validated.
"""

from . import aneuploidy, common, mosaicism, roh

__all__ = ["aneuploidy", "common", "mosaicism", "roh"]
