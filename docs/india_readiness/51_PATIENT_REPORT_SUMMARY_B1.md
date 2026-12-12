# 51. Patient-readable report summary (option B1): what was built

**Status: built, switched OFF, not approved for patients.** This follows option B1 of `50_PATIENT_REPORT_AND_SUMMARY_OPTIONS.md` (chosen by you). Nothing here is a clinical or legal approval. Every sentence is **proposed wording** that your clinical lead must approve before the switch is turned on anywhere.

## What a patient sees (when it is on)
One short, fixed summary per released report, from `GET /portal/me/reports/{report_id}/summary`:

* one line per type of testing that was done, in plain words (for example "Small changes in genes"),
* one fixed sentence per line: found a change that is linked to a health condition / found a change but not enough evidence to say / nothing reportable found in what the test could examine / no conclusion can be given / not part of this testing,
* a fixed "please speak with your clinician" line and a fixed "this is not your full report, not medical advice" line.

It contains **no gene, no variant, no classification name, no counts, no free text, no clinician or approver name, no hash, no date other than release**. The whole set of possible sentences is in `clinical/patient_summary.py` (about 40 lines you can read).

## How it is made safe
1. **A person seals it.** `POST /review/reports/{id}/patient-summary` by the **Approver who signed that report**, after approval. The caller supplies nothing; the server builds the text from the states of the report's current result documents. `GET` on the same path previews exactly what sealing would store (nothing written). Both are audited (`patient_summary_read`, `patient_summary_sealed`).
2. **Bound to the approved report.** The row stores the report's approved `content_hash`; if they ever differ the patient gets nothing. The row is append-only (no UPDATE or DELETE for the application roles), one per report, never replaced.
3. **Only validated layers are shown with a result.** A layer that is not clinically validated for reporting (the same rule as `research_use_only`) always reads "no conclusion can be given", never its derived state. Unknown states are withheld, not passed through.
4. **Re-checked on every read.** The portal rebuilds nothing from the raw document: it checks the stored body is exactly what the template could have produced and that its hash matches before serving it.
5. **Same gates as the report itself.** Only the patient's own report, only after release to the portal, and a withdrawn or retracted report loses its summary at once.
6. **One refusal.** Switch off, unknown id, someone else's report, unreleased, withdrawn, never sealed, mismatch: all the same anonymous answer, so nothing can be probed.
7. **Audited.** Each patient read is `portal_report_summary_read` (ids only, no content).

## The switch
`CLINICAL_PATIENT_SUMMARY_ENABLED` (deployment setting). **Default OFF**; only `1`, `true`, `yes` or `on` turns it on. It is deployment-wide, which is stricter than the per-organisation switch the options paper mentioned; a per-organisation setting can be added later if hospitals need different choices. Sealing works with the switch off, so staff can prepare summaries before it is ever shown.

## What this does NOT do
* It does not decide **Q1-Q4, Q8** (whether a patient may see results directly, which results, when, consent, regulatory status). Those are yours and counsel's. **Do not switch it on until they are answered.**
* There is no separate "disclosed to the patient by a clinician" event: visibility follows release (Q3 is open).
* No minors rule beyond what the existing portal login and guardian rules already do (Q5 open).
* English only (Q6 open). No translation approval flow.
* No gene, class, risk, carrier or "health insights" content. Those stay unbuilt (options B2 and the insights item).
* Not exercised against the real analysis engine (it needs model weights and datasets that are not available here): tested with synthetic result documents through the real data layer and HTTP routes.

## Migration
`0040_patient_report_summaries` adds one table (`patient_report_summaries`) and changes no behaviour. Like 0032-0039 it has only been run on scratch databases here. Rollback `0040_patient_report_summaries.rollback.sql` refuses while any summary exists. Running it on a real database is an operator step, not an approval of this document.

## What I need from you
1. Your clinical lead's approval (or edits) of the wording in `clinical/patient_summary.py` (`STATE_TEXT`, `NEXT_STEPS`, `LIMITS`, `LAYER_TITLES`).
2. Answers to Q1-Q4 and Q8 of document 50, from the clinical lead and counsel.
3. Then, and only then, the decision to set `CLINICAL_PATIENT_SUMMARY_ENABLED` in a given deployment.
