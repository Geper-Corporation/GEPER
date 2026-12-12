"""geper/engines: analysis engines that emit the shared genomic result format (``geper-genomic-result/1``).

One sub-package per analysis layer, each owning its own parsers, QC, analysis, adapter to the shared format and tests
(geper/tests/test_engine_<layer>_*.py). Engines build documents ONLY through ``shared.analysis_registry.build_result``, so
every document carries the layer's registry validation status. No engine changes the existing small-variant ACMG logic, and
no pre-existing module imports an engine (shared/tests/test_analysis_registry.py enforces both boundaries).
"""
