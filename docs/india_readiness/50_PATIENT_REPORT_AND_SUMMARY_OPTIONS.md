# 50. Patient-readable report, patient summary, health insights, genetic timeline: options

**This is an options paper. No code, no decision made, nothing built.** It sets out what the repository does today, what has to be decided first, and the ways to build each part, so that you, your clinical lead and counsel can choose. Anything legal or clinical below that I could not verify is marked **(unverified: ask counsel / clinical lead)**.

## 1. What was asked
1. A simple report the patient can understand (not the whole clinical report).
2. A patient summary, sent after hospital staff accept the report.
3. Health insights.
4. A genetic timeline (the test's journey, and ideally results over time).

## 2. What exists today (read from the code, not run)
| Thing | Today |
|---|---|
| Patient's report | `GET /portal/me/reports[/{id}]` returns only report id, order id, release date and a retracted flag. The `reports` table has **no content column**; the data layer deliberately never reads the raw interpretation for a patient (`clinical/data_access.py`, note above `_MY_RELEASED_REPORTS_SQL`). A withdrawn report returns one fixed notice and nothing of the report. |
| Released-only | A patient sees a report only after it is released by an Approver; release additionally needs the signed final artefacts and an object store that is not configured locally (see the prototype rehearsal). |
| Trends | `GET /portal/me/trends` is the released reports as a series. It deliberately serves no classifications. |
| Genome view | `GET /portal/me/genome/chromosomes` serves reference chromosome data with findings withheld. |
| Order journey | Done (PR #97): per-order stages, one of nine fixed sentences, two milestone times. No result content. |
| Staff short report | `geper/report/summary_short.py` makes a one-page clinical PDF with a 2-4 sentence interpretation and sign-off. It is written for clinicians, is staff-only, and is not a patient document. |
| Patient explainer | `geper/report/bij_explainer.py` has `explain_for_patient`: fixed templates filled only from verified result documents, each sentence traceable to a field, with audience gates in `shared/analysis_registry.py` (`AUDIENCE_PATIENT`). It never diagnoses or recommends treatment. Per `docs/GENOMIC_EXPANSION_AUDIT.md` it is tested but **not wired to the API or PDF**. |
| Negative results | `geper/report/negative_result.py` never says a person has no genetic condition; four distinct situations are kept apart. |
| Model-written text | Blocked: `D-AI-1` (data protection) and `D-AI-2` (validation) are open. Not recommended. |

## 3. Decisions needed before anyone builds (not engineering questions)
1. **Disclosure model.** May a patient see result content in the portal at all, or only be told "your report is ready, your clinician will discuss it"? Some services require clinician-mediated disclosure **(unverified: clinical lead / counsel)**.
2. **Which results.** Which classes may a patient see: pathogenic, uncertain, carrier status, pharmacogenomic, secondary or incidental findings, negative? Is there a "right not to know" choice, and where is it recorded?
3. **When.** At release, or only after a clinician has met the patient? A separate "disclosed to patient" event is cleaner than reusing release.
4. **Consent scope.** Does the consent the patient gave cover returning results to them directly? (Today scopes are free-text such as `testing`.)
5. **Minors.** A child's results go through the guardian (migration 0029). Which view does a guardian get, and when does the child's own view start?
6. **Language and reading level.** Which Indian languages, and who approves each translation.
7. **Corrections.** A retracted or superseded report must be withdrawn from the patient's view the way it is today; what does the patient then see?
8. **Regulatory status** of software that explains results to patients **(unverified: counsel; I make no claim)**.

## 4. Options for "a simple report the patient can understand"
| Option | What the patient sees | How it is made | Risk | Effort | Needs first |
|---|---|---|---|---|---|
| **A. Notice only** | "Your report is ready. Please speak to your clinician." No result content. | Nothing new beyond today's released-report list. | Lowest | None | Nothing |
| **B1. Template, no gene or class** | What was tested, the outcome category in plain words, fixed "what happens next", limits of the test. No gene names, no classification. | `explain_for_patient` templates from the approved document, sealed and hash-bound to the approved report. | Low-medium | Medium | Q1-Q4, Q8 |
| **B2. Template with gene and class** | B1 plus gene and plain-word classification. | Same, wider whitelist. | Medium-high | Medium | Q1-Q8, clinical validation of every sentence |
| **C. Clinician-written patient letter** | A letter the Approver authors and signs; stored as a sealed artefact. | Human text; the system only stores, seals, releases and audits it. | Low (a person is accountable) | Medium; clinicians' time | Q1, Q3, Q4 |
| **D. Model-written** | Generated text. | A language model. | High | Large | `D-AI-1`, `D-AI-2`; **not recommended now** |

**How B or C would be built safely (so approval covers exactly what the patient reads):** the patient view is produced from the *approved* document, stored as its own sealed artefact with a hash tied to the approved report, signed off by the Approver as part of the same approval, released only through the existing release gate, withdrawn automatically with the report, and every read audited. The raw interpretation is never exposed to the portal.

## 5. The other three asks
* **Patient summary "after staff accept".** "Accept" needs defining: concurrence, approval, release, or clinician disclosure. Tying it to **release or disclosure** (not an earlier step) means the seal covers what the patient reads. Today's journey summary (PR #97) is available without results.
* **Health insights.** Today there are none beyond the journey. Anything genomic (carrier status, risk) is clinical content: it needs a clinical definition, validation and counsel first. I recommend **not building it** until the clinical lead specifies each insight and its source.
* **Genetic timeline.** Two meanings: (a) *the test's journey*, which is done, and could gain more timestamps only where an event is already recorded (none exist for analysis, review, release beyond what #97 returns); (b) *results over time*, which depends on the option chosen in section 4 and must show withdrawn and superseded reports correctly.

## 6. My recommendation (engineering view only)
1. **Now:** Option A (already effectively in place).
2. **After Q1-Q4 and Q8 are answered by your clinical lead and counsel:** Option **C** (clinician-written letter) first, because a named clinician is accountable for every word; or **B1** if you want it automatic. Both behind a per-organisation switch, **off by default**.
3. **Do not** build D, B2 or genomic health insights until the clinical lead specifies and validates them.
4. For each option I would build, as separate draft PRs: a migration for the sealed patient view, the release and withdrawal wiring, the portal route, audit rows, and tests that prove a patient can never reach the raw interpretation or another patient's view.

## 7. What I need from you
Please answer or forward: Q1-Q8 above, and which of A, B1, B2 or C you want first. I will not build any of them without that answer.
