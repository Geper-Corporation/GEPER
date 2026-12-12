# 52. Release to the patient, end to end (emulated store, synthetic data)

**What this is:** evidence that the release path composes, from an approved report to what the patient sees, with the production fail-closed gate ON. **What it is not:** a test against real Amazon S3, real KMS, the real analysis engine, or any approval for real patients. Everything here is synthetic.

## Why release "didn't work" in the earlier rehearsal
It was configuration, not a bug. Release needs the signed final artefacts stored in an S3 bucket with Object Lock, and the code deliberately has no defaults for the lock mode or retention and refuses to run a server against a fake S3. On my scratch server no store was configured, so finalising and releasing refused (correctly). I did not weaken that guard.

## What now exists
| Check | Where | Runs in CI |
|---|---|---|
| Approved -> finalised -> summary sealed -> released -> patient sees the report, its finished order journey and the summary; before release none of it; summary off when the switch is off; after a withdrawal the notice only; another patient sees nothing. Gate ON, in-memory store, fake renderer. | `clinical/tests/test_release_to_patient_end_to_end.py` | yes |
| The same path with the **real renderer** and an **Object-Lock bucket** (moto, in process): three real objects written with GOVERNANCE retention and a version id, two of them real PDFs, then the patient sees the report and summary. Run for a run with no variants and for one with an engine-shaped variant. | `clinical/tests/w6_emulated_release_real_renderer.py` | no (moto is not a repository dependency; run `pytest -o python_files='w6_*.py' ...` where moto is installed) |

Also checked by hand: with the store configured through the environment (`CLINICAL_ARTIFACT_STORE=s3`, bucket, `GOVERNANCE`, 1 day staging) against a local moto server, the production guard **refuses** the test-only endpoint ("this process is not a test harness") and accepts it only when the test pin is on; the recorded store identity then reads `s3-emulated:<bucket>`, so an emulated object can never be mistaken for a real one. I did **not** commit a launcher that turns that pin on: a repository test (`test_w6_s3_endpoint_selection.py`) deliberately allows that pin only in test files, and I did not loosen it.

## Findings
1. Release, finalise, the summary seal and the patient view compose correctly with the gate on. No product bug found in this path.
2. The real renderer needs an engine-shaped variant. The shared test fixture's one variant is a stub; the real renderer stopped with `KeyError: 'executive_summary'` on it (the service turns that into the coded 502 `final_report_render_failed`, nothing stored). That is a gap in the fixture, not in the engine's output, but note that the renderer assumes `executive_summary` exists whenever a variant's clinical block is non-empty. I did not change the renderer.
3. The earlier claim "the summary never appeared because release was blocked" is resolved at test level: with release done and the switch on, the patient gets the summary.

## Still not proven (needs you)
* **Real S3 Object Lock** behaviour (moto accepts a wrong checksum, honours governance bypass and evaluates no IAM or bucket policy), real KMS, a real bucket policy that denies deletes. That is Step 4: a test AWS account with an Object Lock bucket, your decision on lock mode and retention, credentials only through the secure form.
* The **real analysis engine's** documents (the engine cannot run here).
* A **live hospital deployment**: TLS to the database, KMS, migrations 0032-0040 on a real database.
* The wording of the patient summary and the answers to Q1-Q4 and Q8 of document 50.

## Repeat it
```
# CI-level (no extra tools)
pytest clinical/tests/test_release_to_patient_end_to_end.py
# emulated store + real renderer (needs moto and a scratch PostgreSQL)
pytest -o python_files='w6_*.py' clinical/tests/w6_emulated_release_real_renderer.py
```
