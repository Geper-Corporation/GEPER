"""geper/engines/small_variant: the existing small-variant pipeline's outputs expressed in ``geper-genomic-result/1``.

This package ADAPTS; it does not analyse. ``adapter.adapt_results`` / ``adapter.adapt_files`` read what
``geper/pipeline/orchestrator.py`` already wrote (``geper_results.json``, optionally the negative-result document, the caller
manifest and the QC metrics JSON) and express it in the shared format. No ACMG criterion, classification, findings category
or negative-result outcome is recomputed: each finding's interpretation is copied from the variant's existing
``interpretation.acmg_evaluation``. See docs/engines/SMALL_VARIANT_ENGINE.md.
"""

from .adapter import (
    ADAPTER_NAME,
    ADAPTER_VERSION,
    AdapterRefusal,
    adapt_files,
    adapt_results,
    attach_supplementary_sections,
    category_for_class,
    finding_id_for,
)

__all__ = [
    "ADAPTER_NAME",
    "ADAPTER_VERSION",
    "AdapterRefusal",
    "adapt_files",
    "adapt_results",
    "attach_supplementary_sections",
    "category_for_class",
    "finding_id_for",
]
