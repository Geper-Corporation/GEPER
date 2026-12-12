"""DNA methylation engine (analysis_type ``methylation``): laboratory-defined regions against laboratory reference ranges.

Inputs: Bismark coverage files and CpG reports (bisulfite / EM-seq), modkit pileup bedMethyl (native long reads), and array
beta values with a laboratory-supplied probe manifest. Output: one ``geper-genomic-result/1`` document per sample, built
through ``shared.analysis_registry.build_result``.

What it does NOT do: episignature classification (no open validated classifier exists), any built-in clinical coordinates
or reference ranges (both come from the laboratory), or any claim of validation. See docs/engines/METHYLATION_ENGINE.md.
"""

from .engine import ENGINE_LIMITATIONS, run_methylation_analysis
from .model import ENGINE_NAME, ENGINE_VERSION, RULESET_VERSION, MethylationInputError

__all__ = [
    "ENGINE_LIMITATIONS",
    "ENGINE_NAME",
    "ENGINE_VERSION",
    "RULESET_VERSION",
    "MethylationInputError",
    "run_methylation_analysis",
]
