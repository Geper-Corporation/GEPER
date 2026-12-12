# engine_sample_qc fixtures: SYNTHETIC

Everything in this directory is SYNTHETIC test data for `geper/engines/sample_qc` (tests:
`geper/tests/test_engine_sample_qc_*.py`). No patient data.

- `synthetic_vcf.py`: generators for SYNTHETIC VCFs (XX / XY samples with simulated reads, contamination mixtures, a
  joint-called family, idxstats text, fingerprint panels). Loaded by the tests with importlib.
- `family.ped`: SYNTHETIC pedigree matching `synthetic_vcf.family()`.
- `malformed_short_record.vcf`: SYNTHETIC VCF whose second record has too few columns (must be refused).
- `panel_grch38.tsv`: SYNTHETIC fingerprint panel layout example (format reference; tests generate their own panels).
