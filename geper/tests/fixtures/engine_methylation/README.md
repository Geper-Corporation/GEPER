# Methylation engine fixtures: SYNTHETIC

Every file here is synthetic test data invented for `geper/tests/test_engine_methylation_*.py`. Nothing is derived
from a patient, a control cohort or a published dataset. Coordinates are arbitrary positions on chr22 and are NOT
imprinting control regions or any other clinical region. Reference ranges and QC thresholds are invented and have no
clinical meaning. The array manifest uses invented probe ids (`synth_cg0001`, ...), not an Illumina manifest. The
splitting reports only imitate the layout of the Bismark report lines the engine reads.

- `generate_synthetic_fixtures.py` regenerates every input file here.
- `expected_*.json` are golden documents produced by the engine from these inputs. The per-region values in them are
  checked independently by hand-computed assertions in `test_engine_methylation_golden.py`. Regenerate with
  `GEPER_REGENERATE_METHYLATION_GOLDEN=1 python -m pytest -q tests/test_engine_methylation_golden.py` (from `geper/`)
  and review the diff.

| Region | Synthetic reads per CpG (merged) | Fraction | Synthetic range | Expected outcome |
|---|---|---|---|---|
| SYNTH_NORMAL | 10 meth / 10 unmeth | 0.5 | 0.40-0.60 | within range |
| SYNTH_HYPO | 2 / 18 | 0.1 | 0.40-0.60 | below range (hypomethylation) |
| SYNTH_HYPER | 18 / 2 | 0.9 | 0.40-0.60 | above range (hypermethylation) |
| SYNTH_LOWCOV | 1 / 2 (depth 3) | - | 0.40-0.60 | unanalysed: insufficient coverage |
| SYNTH_NORANGE | 12 / 8 | 0.6 | none | observation, unclassified |
