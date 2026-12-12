# 07. Unified doctor/patient report: integration verification

**Finding: the unified report module is NOT integrated with the clinical report or the release workflow.** It must not be
described as part of the clinical product until the gaps below are closed.

## What was checked

* `build_unified_report` (the unified doctor/patient report builder) exists only on branch
  `claude/geper-genomic-expansion-qwubkr`. It is **not merged** into the branch this workstream is built on.
* A search for non-test callers on that branch found **none**. Nothing in the submission worker, the clinical platform's release
  path, or the patient portal calls it.

## Gaps (verified by reading the code on that branch)

| # | Gap | Consequence | Fix (Engineering) |
|---|---|---|---|
| U-1 | It takes the review status from the caller (`review.status`), not from the database | A caller can render the patient section for an unreleased report | Read the state from `reports` inside the clinical platform; never accept it as input |
| U-2 | Its `REVIEW_STATES` has no "retracted" state. The database keeps `reports.state='released'` after a retraction (retractions live in `report_retractions`) | A retracted report would still render patient sections | Join `report_retractions`. The portal already hides retracted reports (DATA-16); reuse that query |
| U-3 | Not tied to consent withdrawal | A report could render after the consent behind it was withdrawn | Apply the same consent predicate the release path uses |
| U-4 | Amendments are not handled | The patient could see a superseded version | Render only the current amendment |
| U-5 | Does not write `release_events` | Patient views are invisible to the DPDP recipients summary (doc 06, G-3) and to the audit | Route every release through the existing `release_report` path |
| U-6 | Not connected to the patient-portal PDF route | Two report formats with no single source of truth | One renderer, called only after release |

## What is safe today

The clinical platform's own report, approval, release, amendment and retraction workflow is tested end to end. The patient
portal serves only released, non-retracted reports. Neither depends on the unified module.

## Gate

Merge the unified module only behind the release path: it renders from a released, non-retracted, consented report fetched by
the platform itself, and every patient view writes a release event. Owner: Engineering. Clinical lead signs off the
patient-facing wording.

## Render gate (follow-up): U-1 to U-4 closed on the platform side

`DataAccess.get_report_render_gate(session, report_id)` and `GET /review/reports/{report_id}/render-gate` give every renderer ONE
answer, read from the database and never from the caller:

| Gap | Status | How |
|---|---|---|
| U-1 caller-supplied status | **IMPLEMENTED (platform side)** | `state` is `reports.state`; the gate takes nothing but the report id |
| U-2 retraction | **IMPLEMENTED (platform side)** | the portal's own withdrawal predicate (`_PORTAL_REPORT_WITHDRAWN_SQL`: retraction, tombstones, no live portal release) |
| U-3 consent withdrawal | **IMPLEMENTED (platform side)** | the Policy C consent predicate used by submission and review (`_CALLSET_CONSENT_OK_SQL`) |
| U-4 amendments | **IMPLEMENTED (platform side)** | `superseded_by`: a released, live amendment of the report |
| U-5 release events | **NOT STARTED** | a patient view must go through the portal, which already writes them; the unified module must not serve patients directly |
| U-6 one renderer | **BLOCKED** on merging the unified module (PR #58) | that module must call the gate and refuse when `clinician_view` is `blocked`, mark `draft` output, and render patient sections only when `patient_view_allowed` |

Decisions: `patient_view_allowed` only when released to the portal, not withdrawn, consent holds and not superseded;
`clinician_view` is `final` under the same conditions, `draft` for an unreleased live report (must be marked "DRAFT, NOT FOR
CLINICAL USE"), `blocked` otherwise. Tests: `clinical/tests/test_india_report_render_gate.py`.

The unified module itself is still not merged. Its builder still accepts `review.status` from its caller; when it is merged, that
parameter must be replaced by the gate's answer (U-1 is closed only for callers that use the gate).
