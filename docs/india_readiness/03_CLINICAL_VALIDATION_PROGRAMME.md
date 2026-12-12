# 03. Clinical validation programme (India)

**Status: a programme plan. Nothing in it has been run, signed or approved. GEPER is not clinically validated.**

It reuses what exists and adds the India-specific pieces. It does not repeat them:

* `docs/review/CLINICAL_VALIDATION_PROTOCOL.md`: dataset requirements, run procedure, acceptance-criteria structure and sign-off
  table (all blank).
* `VALIDATION_STUDY_DESIGN.md`: S1 (ACMG classification concordance), S2 (variant calling against GIAB), S3 (EQA/proficiency
  testing), and the circularity analysis (ClinVar-derived truth sets against an engine that reads ClinVar).
* `VALIDATION_READINESS_RUBRIC.md`: evidence tiers and the scoring domains.

## 1. The requirement this programme answers (verified text)

NABL 112A (Issue 01, 18-Dec-2024), §7.8.5(d), read from the NABL-published PDF (SHA-256 `f3b8b530…2312992`): "for validation and
verification of the NGS and other molecular assays, the laboratory shall include a **minimum of twenty specimens** (mix of positive
negative and reference standard), addressing the accuracy, precision, sensitivity, specificity and limit of detection of the assay."
§7.8.5(b) requires the laboratory to document its bioinformatics pipeline, and §7.8.5(c)(iii) requires the person interpreting NGS
data to have documented competence.

**Validation is performed and owned by the accredited laboratory, for its own assay.** GEPER can supply the software evidence pack;
it cannot validate a laboratory's examination. Twenty specimens is NABL's floor, not this programme's target.

## 2. Studies

| ID | Question | Truth source | Minimum size (proposed, for the clinical lead to set) | Acceptance metric | Owner |
|---|---|---|---|---|---|
| V-1 | Variant-calling accuracy (S2) | GIAB benchmark samples, HG001–HG007 (NIST reference materials), with GIAB high-confidence regions | All 7, at the lab's own coverage | SNV/indel precision, recall and F1 within the confident regions, stratified by GIAB difficult-region stratifications | **Laboratory partner** runs; Engineering supplies the pipeline and evidence |
| V-2 | Reproducibility (precision) | Replicate runs: one GIAB sample plus two clinical samples | 3 × intra-run, 3 × inter-run, 2 operators | Genotype concordance; identical classification output on identical input | Laboratory partner |
| V-3 | ACMG classification concordance (S1) | ClinGen VCEP / expert-panel classifications (3–4 star), excluding variants whose classification GEPER can read back (the circularity rule in VALIDATION_STUDY_DESIGN §1) | Proposed ≥ 200 variants across P/LP/VUS/LB/B, including Indian-relevant genes (see §3) | Five-tier concordance and three-tier (P/LP vs VUS vs B/LB) concordance; **zero** P/LP↔B/LB discordances unexplained | Clinical lead (independent geneticist) |
| V-4 | Indian population effect | Partner-lab retrospective cohort of signed-out Indian cases with orthogonal confirmation (Sanger or second platform) | Proposed ≥ 100 cases | Concordance with the lab's signed-out classification; per-criterion review of PM2/BA1/BS1 with and without the India population source (01) | Laboratory partner + clinical lead |
| V-5 | External quality assessment (S3) | An EQA/proficiency scheme for germline NGS interpretation chosen by the laboratory (international schemes exist; which one the lab uses is its decision) | One full scheme round | Scheme's own scoring | Laboratory partner |
| V-6 | Negative and limit cases | Known-negative samples; low-coverage and failed-QC samples; mtDNA heteroplasmy series | ≥ 20 | Correct "no reportable variant within the analysed scope", correct QC refusal, stated LoD | Laboratory partner |
| V-7 | Software verification after installation | NABL 112A §6(k) (verified text): "all functions from accession to reporting shall be verified after installation", repeated half-yearly "for a minimum of 10 different types of samples / tests" | 10 sample types, half-yearly | Each verified end to end, record signed | Laboratory partner; Engineering supplies the scripted checklist |

**GIAB limitation, stated plainly:** the GIAB samples are of European, Ashkenazi Jewish and Han Chinese ancestry. None is South Asian.
V-1 therefore cannot show calling accuracy on Indian genomes; V-4 is what covers that, and it depends on a laboratory partner's data.

## 3. India-specific content (for the clinical lead to confirm)

* Gene and variant selection for V-3/V-4 should include conditions with known founder or high-frequency variants in Indian
  populations, chosen by the clinical lead from peer-reviewed literature. This document names none, deliberately: a list written by
  engineering would be unreviewed clinical content.
* Consanguinity and long runs of homozygosity are common in some Indian communities. V-4 must include homozygous and compound
  heterozygous cases, and must record that PM3/BP2 (phase) are not evaluated (02).

## 4. Independence

* **Independent laboratory review:** V-1, V-2, V-4, V-5 and V-6 run in an accredited laboratory that is not GEPER's developer.
  Its director signs the validation report.
* **Independent classification review:** V-3 truth labels and discordance adjudication are done by a clinical geneticist who has
  no role in GEPER's development, and who is blinded to GEPER's output until their own labels are locked.
* **Engineering's role** is limited to: pinning versions (`geper/REPRODUCIBILITY_PROTOCOL.md`), producing the run records, and
  answering discordance questions. Engineering does not adjudicate.

## 5. Evidence pack GEPER supplies (engineering, available now or buildable)

| Item | State |
|---|---|
| Pinned tool, model, database and reference versions per run (run document, caller manifest) | Exists |
| Content hashes binding the signed report to the analysed VCF and run document | Exists (RPT-01, D-07) |
| ACMG per-criterion accounting on every finding, incl. the 11 never-evaluated criteria | Exists; audit 02 |
| Scripted end-to-end verification checklist for V-7 | **To build** (Engineering) |
| Concordance tooling for V-3 (blinded label import, two-tier and five-tier tables) | **To build** (Engineering) |

## 6. Gate

No GEPER output may be described as clinically validated, and no hospital may use it for a patient result without its own
laboratory review, until V-1 to V-7 are complete and signed by the laboratory director, and the clinical lead signs V-3/V-4.

## 7. Executable evidence framework (built)

`scripts/validation/clinical_validation.py` runs the studies above on the data a laboratory supplies and writes an evidence pack
(`evidence_pack.json` and `evidence_pack.md`). It reuses `scripts/validation/vcf_concordance.py` from the genomic-expansion
work (PR #58), brought over unchanged.

| Study | What the framework computes | Status |
|---|---|---|
| V-1 | SNV/INDEL recall (sensitivity), precision (PPV), F1, genotype concordance, Wilson 95% intervals | **IMPLEMENTED** (tooling); **BLOCKED** on laboratory GIAB runs |
| V-2 | Pairwise replicate genotype concordance (worst pair); identical classification on identical input | **IMPLEMENTED** (tooling); **BLOCKED** on laboratory replicates |
| V-3 | Five- and three-tier agreement, Cohen's kappa, confusion matrix, every P/LP↔B/LB discordance | **IMPLEMENTED** (tooling); **BLOCKED** on blinded expert truth set (CLIN) |
| V-4 | As V-3 on an Indian cohort | **IMPLEMENTED** (tooling); **BLOCKED** on laboratory partner cohort |
| V-5 | Records the EQA scheme's own result | **IMPLEMENTED** (recording only); **BLOCKED** on EQA enrolment |
| V-6 | Sample-level specificity on known negatives (no P/LP call) | **IMPLEMENTED** (tooling); **BLOCKED** on negative samples |
| V-7 | Records the signed checklist (doc 09) | **IMPLEMENTED** (checklist); **BLOCKED** on installation |

Rules the framework enforces:

* **No invented thresholds.** Acceptance criteria come only from a file the laboratory director approves
  (`scripts/validation/acceptance_criteria.template.json` ships with every threshold null). With no approved criteria, a
  study is `CRITERIA_NOT_SET`, never `PASS`.
* **Synthetic data is labelled.** A study run on synthetic data is `DEMONSTRATION_ONLY`, and the pack states that nothing
  in it is clinical evidence.
* **No self-validation.** The best overall result is `ALL_CRITERIA_MET_PENDING_SIGN_OFF`. The sign-off fields for the
  laboratory director and the clinical lead are left empty for them to complete.
* **Stated limitations.** The concordance tool does no left-alignment and no haplotype matching, so for the study of record
  use hap.py or vcfeval after `bcftools norm`. GIAB samples have no South Asian ancestry, so V-4 is the only India-specific
  evidence.

Everything in the right-hand column as **BLOCKED** needs real laboratory data. None exists yet.
