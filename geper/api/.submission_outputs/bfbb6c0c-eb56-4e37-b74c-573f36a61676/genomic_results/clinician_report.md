# Unified genomic report (clinician)

Sample: 4e923140-3cbd-414a-b424-b3d8737f578c  
Review status: **draft**

> DRAFT: not released. Requires review and sign-off by a qualified professional.

> Sample identity, sex and contamination checks were not assessed for this run.

## Small variants (SNV/indel): UNAVAILABLE (no conclusion)

- No conclusion may be drawn from this layer (see reasons). This is not a negative result.
- Reasons: quality control was not assessed; a quality-control threshold was not configured (mean_coverage_depth); a quality-control measurement was not assessed (mean_coverage_depth); a quality-control threshold was not configured (bases_at_20x); a quality-control measurement was not assessed (bases_at_20x); a quality-control threshold was not configured (q30_score); a quality-control measurement was not assessed (q30_score); the analysis was not confirmed as complete.
- Implementation: implemented; validation: technically_tested
- Reference genome: GRCh38 (declared by the run; FASTA identity not recorded) GRCh38

### Quality control

| Metric | Value | Threshold | Source | Verdict |
|---|---|---|---|---|
| mean_coverage_depth | None | >= None | None | not_assessed |
| bases_at_20x | None | >= None | None | not_assessed |
| q30_score | None | >= None | None | not_assessed |
| existing_pathway_agreement | 1 | >= 1 | geper/engines/small_variant/adapter.py: derive_section_state must equal small_variant_section_state(findings category, negative outcome) and the recorded class counts must equal the findings; any disagreement fails closed | pass |

### Not analysed / missing evidence
- Not analysed: structural_variants (Structural variants and copy-number changes are not called by the small-variant pipeline.).
- Not analysed: repeat_expansions (Repeat expansions are not genotyped by the small-variant pipeline.).
- Not analysed: deep_intronic_and_regulatory (Deep-intronic and regulatory variants are not interpreted beyond splice prediction.).
- Not analysed: low_level_mosaicism (Low-level mosaic variants below the caller's alternate-fraction floor are not called (kim_pipeline FreeBayes --min-alternate-fraction; see docs/engines/ADDITIONAL_CAPABILITIES.md).).
- Not analysed: uncalled_regions (Regions without a variant call are not distinguished from regions without coverage; per-region callability was not assessed.).

### Limitations
- Not validated: no analytical or clinical validation study exists for this layer. Engineering tests show the code behaves as written, not that its results are correct for patients.
- Structural variants, repeat expansions, deep-intronic/regulatory variants and low-level mosaicism are not excluded.
- Mosaic variants below the FreeBayes --min-alternate-fraction (0.2) are not called.
- The run recorded no QC assessment; QC is not assessed (the adapter applies no thresholds).
- 1 call(s) without FILTER=PASS are reported as uncertain calls; their interpretation is never promoted to a positive section state.

## Copy-number variants: NOT TESTED

- This layer was not tested for this sample.
- Reasons: this test was not performed.
- Implementation: partially_implemented; validation: technically_tested

## Structural variants: NOT TESTED

- This layer was not tested for this sample.
- Reasons: this test was not performed.
- Implementation: partially_implemented; validation: technically_tested

## Mitochondrial DNA: NOT TESTED

- This layer was not tested for this sample.
- Reasons: this test was not performed.
- Implementation: partially_implemented; validation: technically_tested

## Repeat expansions: NOT TESTED

- This layer was not tested for this sample.
- Reasons: this test was not performed.
- Implementation: partially_implemented; validation: technically_tested

## RNA analysis: NOT TESTED

- This layer was not tested for this sample.
- Reasons: this test was not performed.
- Implementation: partially_implemented; validation: technically_tested

## DNA methylation: NOT TESTED

- This layer was not tested for this sample.
- Reasons: this test was not performed.
- Implementation: partially_implemented; validation: technically_tested

## Runs of homozygosity (research use only): NOT TESTED

- This layer was not tested for this sample.
- Reasons: this test was not performed.
- Implementation: partially_implemented; validation: technically_tested

## Whole-chromosome copy-number screen (research use only): NOT TESTED

- This layer was not tested for this sample.
- Reasons: this test was not performed.
- Implementation: partially_implemented; validation: technically_tested
