# Synthetic fixtures for the mitochondrial engine

SYNTHETIC, LABELLED ENGINEERING DATA. No patient or sample data. Not truth material and not a validation set.

Each `*.spec.json` declares a whole-chrM pileup: rCRS reference bases from `test_data/rcrs_raw.fasta` (NCBI NC_012920.1),
a uniform background depth, and declared variant sites. `geper/engines/mitochondrial/synthetic.py` renders it into
`samtools mpileup` text at test time (so multi-megabyte pileups are not committed). `*.expected.json` is the expected
projection of the resulting `geper-genomic-result/1` document (section state, QC, scope and findings).

| Case | What it represents | Expected section state |
|---|---|---|
| `negative` | reference-only reads at 1000x, QC thresholds configured | negative |
| `positive` | m.3243A>G at 30 % heteroplasmy at 1000x, no population snapshot | uncertain (a detected call, unclassified) |
| `golden` | homoplasmic, heteroplasmic and low-level SNVs, a one-strand call, a sub-threshold allele, an insertion, the rCRS 3107 placeholder, a low-depth run and an absent run, with the gnomAD-mt excerpt snapshot | uncertain |
| `qc_fail` | 50x everywhere | unavailable |

`mpileup_tokens.pileup` is a small hand-written pileup that uses every token type the parser handles; its expected counts are
asserted in `test_engine_mitochondrial_pileup.py`.

To regenerate an expected file after an intended change, run the document test with `GEPER_MT_REGENERATE_EXPECTED=1`
and review the diff. Never regenerate to make a failing test pass without understanding why it failed.
