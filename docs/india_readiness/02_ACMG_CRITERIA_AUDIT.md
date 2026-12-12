# 02. ACMG/AMP criteria audit: implemented, partial, unavailable

**Status:** this is an engineering audit of `geper/pipeline/acmg_rules.py` at the commit that adds it. It is not a clinical
validation, and **GEPER does not implement the complete ACMG/AMP 2015 framework.** No GEPER material may say it does.

**Method:** each of the 28 criteria was traced from `ACMGRuleEngine.evaluate()` to the method that decides it, and the code was
read against the 2015 criterion and the ClinGen SVI refinements named below. Line numbers drift; the method name is the anchor.
The findings flagged ✔ below were re-checked by hand at this commit (PP1/BS4 have no `"triggered"` return; BP6 does; PM2's
default strength is `moderate`; the scoring is the Tavtigian points table `_POINTS`).

## Summary

| Status | Count | Criteria |
|---|---|---|
| **Implemented** (follows the criterion and its SVI specification closely) | **0** | none |
| **Partial** (runs, but uses a proxy, a fixed default strength, a subset of the specification, or data that is often absent) | **17** | PVS1, PS1, PS3, PM1, PM2, PM4, PM5, PP3, PP4, BA1, BS1, BS3, BP1, BP3, BP4, BP6, BP7 |
| **Partial, laboratory-asserted** (evaluated only from case-level evidence a laboratory supplies and a second person reviews; otherwise not evaluated) | **9** | PS2, PM6, PM3, BP2, PP1, BS4, BS2, BP5, PS4 |
| **Unavailable** (can never trigger) | **2** | PP2 (no gene constraint resource), PP5 (withheld by ClinGen SVI policy) |

### Change in this revision: case-level evidence (`geper/pipeline/case_evidence.py`)

The nine case-level criteria were "unavailable" because no public resource knows a patient's trio, pedigree or phase. They
are now evaluated **only** from a laboratory's structured case-evidence file (`--case-evidence`, schema
`geper.case_evidence/1`):

* **Independent-review checkpoint.** An entry counts only if a person other than its author reviewed it
  (`reviewed_by` ≠ `asserted_by`, with `reviewed_at`). Otherwise the criterion is `not_evaluated` with that reason.
* **Definitions, not shortcuts.** PS2/PM6, PM3, BP2, BS4, BS2, BP5 and PS4 apply the Richards 2015 definitions; PP1
  applies Jarvik & Browning 2016 Table 1 (single family ≤ 1/32 strong, ≤ 1/16 moderate, ≤ 1/8 supporting; several
  families ≤ 1/16, ≤ 1/8, ≤ 1/4). Data short of a definition gives `not_triggered`, never a forced trigger.
* **Strength modulation** (e.g. ClinGen SVI de novo or PM3 point schemes) is the laboratory's: it must state the strength
  and its published basis, and both are printed. GEPER does not compute SVI point totals; the point tables were not
  verified against the SVI source documents in this workstream.
* **Guards kept.** Refuted/disputed ClinGen gene validity still blocks PP1/BS4; mtDNA variants do not take these nuclear
  rules (McCormick 2020 not implemented).
* Tests: `geper/tests/test_case_level_acmg_evidence.py` (positive, negative and review-gate cases for all nine).

Also fixed in this revision (audit findings 3 and 6): **BP7** no longer triggers when no splice predictor answered, and
**PM4** for an in-frame indel is `not_evaluated` when no repeat annotation is available (stop-loss is unaffected).

**Independent review checkpoint (clinical):** a clinical geneticist must review the nine decision functions in
`case_evidence.py` before any laboratory relies on them. Owner: CLIN.

`ACMG_CRITERIA_COVERAGE.md` lists nine never-evaluated criteria. **That understated the gap by two:** PP1 and BS4 run code, but it
uses no segregation data and has no path that returns `triggered` (✔). They are counted as unavailable here, and the coverage
document now says so.

## Per-criterion table

| Code | Status | Evidence source(s) | Method | Gap against the published specification | Who closes it |
|---|---|---|---|---|---|
| PVS1 | Partial (closest to implemented) | ClinGen dosage HI score, Ensembl transcript, InterPro, gnomAD | `_pvs1` → `pvs1/decision_tree.py` | Follows the Abou Tayoun 2018 tree (NMD rule, strength levels). LoF mechanism is proxied by HI score 3/30 only; "critical region" is any InterPro overlap; the exon-level LoF-frequency node is a variant-level AF gate; `pathogenic_variants_upstream_of_alt_start` and `exon_biologically_relevant` are never supplied, so initiation-codon variants cap at Supporting; splicing modelled as whole-exon skip only. | Engineering (data wiring) + clinical sign-off |
| PS1 | Partial | ClinVar codon lookup (≥2 stars, P/LP) | `_ps1` → `ps1_pm5/decision.py` | Fixed Strong; an LP anchor still gives Strong; splice check is "within 3 bp of a junction" without a splice predictor. | Engineering + clinical |
| PS2 | Unavailable | — | hard-wired | Needs confirmed de novo trio data. | Engineering (trio ingestion) + laboratory (trio workflow) |
| PS3 | Partial | ClinGen ERepo VCEP "PS3 met"; MaveDB calibration | `_ps3`, `_functional_evidence_criterion` | ERepo calls inherit VCEP adjudication; MaveDB strength is a GEPER configuration default, not OddsPath-derived (Brnich 2019). Sparse coverage. | Clinical (strength policy) |
| PS4 | Unavailable | gnomAD (context only) | `_ps4` | No case-frequency source. | Data source (a case registry) |
| PM1 | Partial | InterPro/Pfam | `_pm1` | Any domain overlap counts; no hotspot data, no "without benign variation" test, no strength modulation. | Engineering + clinical |
| PM2 | Partial | gnomAD | `_pm2` | Default strength **Moderate**; ClinGen SVI (2020) recommends PM2_Supporting. Global AF, not grpmax/FAF; no coverage check. **Population priority defect fixed in this commit (F-1).** | Clinical decision on PM2_Supporting |
| PM3 | Unavailable | — | hard-wired | Needs phase data (recessive). | Engineering + laboratory |
| PM4 | Partial | transcript frame, UniProt repeats | `_pm4` | Fixed Moderate; still triggers (Low confidence) when UniProt is unavailable. | Engineering |
| PM5 | Partial | ClinVar codon lookup | `_pm5` | Fixed Moderate; accepts LP anchors; no Grantham comparison. | Engineering + clinical |
| PM6 | Unavailable | — | hard-wired | Needs assumed de novo status. | Laboratory workflow |
| PP1 | **Unavailable** | ClinGen gene validity (as an exclusion only) | `_pp1` | No segregation data; returns only `not_evaluated` / `not_triggered` (✔). | Engineering (pedigree input) + laboratory |
| PP2 | Unavailable | — | hard-wired | Needs a gene missense-constraint metric. | Engineering (gnomAD constraint) |
| PP3 | Partial | AlphaMissense, MMSplice, Enformer/Borzoi, PhyloP/PhastCons/GERP | `_pp3_bp4` | Not Pejaver 2022: no REVEL/BayesDel calibrated thresholds; Supporting only; conservation alone can fire it. | Engineering + clinical validation |
| PP4 | Partial | user HPO terms vs gene HPO annotations | `_pp4` | Heuristic proxy for "single genetic aetiology"; not evaluated without HPO terms. | Clinical |
| PP5 | Unavailable (by policy) | — | hard-wired | Withheld per ClinGen SVI (Biesecker & Harrison 2018). Correct as is. | — |
| BA1 | Partial | gnomAD | `_ba1_bs1` | 0.05 threshold; "popmax" includes bottlenecked groups (not grpmax/FAF95); no exception list. **Population priority defect fixed in this commit (F-1).** | Engineering + clinical |
| BS1 | Partial | gnomAD | `_ba1_bs1` | Fixed 0.01 for every gene; no disease-specific maximum credible AF. | Clinical (per-gene thresholds) |
| BS2 | Unavailable | — | hard-wired | Needs case-level observations in unaffected adults. | Data source |
| BS3 | Partial | ERepo / MaveDB | `_bs3` | As PS3. | Clinical |
| BS4 | **Unavailable** | ClinGen gene validity (exclusion only) | `_bs4` | No segregation data (✔). | Engineering + laboratory |
| BP1 | Partial | ClinGen HI score (proxy) | `_bp1` | "Primarily truncating mechanism" read from the HI score. | Clinical |
| BP2 | Unavailable | — | hard-wired | Needs phase data. | Engineering + laboratory |
| BP3 | Partial | UniProt repeat regions | `_bp3` | "Without known function" not checked. | Engineering |
| BP4 | Partial | as PP3 | `_pp3_bp4` | As PP3. | Engineering + clinical validation |
| BP5 | Unavailable | — | hard-wired | Needs case-level alternate-cause data. | Laboratory |
| BP6 | Partial | ClinVar classification of this variant | `_bp6` | **Applied** (✔) although ClinGen SVI recommends against BP6 as it does against PP5; `_combine` excludes it from points. Inconsistent with PP5's treatment. | Clinical decision |
| BP7 | Partial | synonymous call + MMSplice/SpliceFormer/SpliceBERT | `_bp7` | Triggers (Low confidence) even when no splice predictor answered; no SpliceAI; no Walker 2023 conservation/intronic extension. | Engineering + clinical |

## Combination and strength

* `_combine` uses the Tavtigian 2020 points scale (Supporting 1, Moderate 2, Strong 4, Very strong 8; P ≥ 10, LP 6–9, VUS 0–5,
  LB −1 to −6, B ≤ −7), not the 2015 combining-rules table. That is a legitimate published method, but reports must name it.
* Strength modulation works mechanically, but only PVS1 and PS3/BS3 ever change from their 2015 default. PM2 at Moderate
  inflates pathogenic totals relative to SVI 2020.

## Findings fixed in this commit

**F-1: the India population priority could create pathogenic evidence and remove benign evidence.**
`GEPER_GNOMAD_POPULATION_PRIORITY=sas` (the India deployment setting, off by default) replaced the whole control population with
the priority population:

* PM2: `AF_sas = 1e-5`, `global AF = 0.2` → PM2 **triggered**. It now needs rarity in the priority population **and** globally.
* BA1/BS1: `AF_sas = 0.001`, another population at 0.2 → BA1 **not triggered**. The higher of the priority AF and the default
  (popmax or global) AF is now used, with the reason stated.

The rule is now: a population priority may narrow PM2, and may add benign frequency evidence, but never the reverse.
Tests: `geper/tests/test_gnomad_population_priority.py` (the test that pinned the unsafe PM2 behaviour now pins the safe one,
plus four new regressions). **Clinical sign-off is still required before the priority setting is used in production.**

## Findings recorded, not fixed (comment/code disagreements)

1. The ClinVar comment near the end of `evaluate()` says ClinVar never triggers a rule; BP6 does, and PS1/PM5 use ClinVar.
2. `config.py`'s POPULATION_PRIORITY comment described a fallback; the code replaced popmax (fixed by F-1).
3. `_bp7`'s docstring says "no impact" must hold against every available predictor, yet BP7 fires with zero predictors.
4. The `_pp3`/`_bp4` wrappers skip the null/splice gate; only tests call them, so those tests exercise a path production does not.
5. `_ps3` stresses "never a threshold GEPER invents", but the MaveDB strength is a GEPER default.
6. `_pm4` calls the repeat check a hard block, but PM4 fires when UniProt is unavailable.

Each needs an engine-team decision; this workstream does not change engine behaviour beyond the India-specific F-1.

## What may and may not be claimed

* May say: "GEPER evaluates 17 of the 28 ACMG/AMP criteria, each in a documented partial form, and reports the remaining 11 as
  not evaluated, with the reason, on every finding."
* May not say: "ACMG-compliant", "complete ACMG classification", "fully implements ACMG/AMP", or anything equivalent. NABL 112A
  §7.8.5(c)(i) says "the ACMG guidelines should be utilized" for germline classification; GEPER supports a laboratory doing that,
  under the laboratory's own review. It does not do it alone.
