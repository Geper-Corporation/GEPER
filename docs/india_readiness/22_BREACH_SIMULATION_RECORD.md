# 22. Breach-response simulation record (item 8)

**Executed 2026-12-09. Synthetic data only.** No real patient, no real account, no real hospital, no external message was sent.
This is an engineering exercise of the *technical* steps; it is not a legal exercise and does not show DPDP or CERT-In compliance.

## Scenario
A stolen staff session (a made-up account at a made-up hospital) read patient records for a window beginning 2026-06-01 09:00 UTC.
The hospital became aware at 12:00 UTC. Five made-up patients were seeded across two made-up tenants; the actor touched three of them
(`affected_by_query: 3`) and nothing was released outside the tenant (`released_to_outside: 0`).

## Method
The test (`clinical/tests/test_india_breach_simulation.py`, 4 tests) builds the data in a scratch Postgres, runs the **exact SQL in doc 10
section 4** (read from the document, not copied), and checks the result against ground truth it seeded. It then builds the notices with
`scripts/compliance/breach_notices.py` and the clocks with `scripts/compliance/breach_clock.py`.

## Results (evidence: `evidence/breach_simulation_2026-12-09.json`)

| Step | Outcome |
|---|---|
| Affected-person query returns exactly the 3 seeded affected patients | **Pass** (no missing, no extra) |
| Other tenant's patients not returned | **Pass** (row-level security) |
| CERT-In clock computed: report due 2026-06-01 18:00 UTC (awareness + 6 h) | **Pass**; flagged in force |
| DPDP Rule 7 clocks computed: principals/Board "without delay"; detailed report 2026-06-04 12:00 UTC (+72 h) | **Pass**; flagged **not in force until 2027-05-13** |
| A notice cannot be built with a Rule 7 field missing; notice names no patient | **Pass** |
| Evidence record complete, synthetic, no identifiers | **Pass** |

## What the exercise found (gaps, not successes)
1. **Unattributed access acts.** `staff_directory / list_users` appears with no patient and so cannot be traced to a person by the affected
   query. Doc 10's query finds patient-linked acts only. Gap G-1: access to non-patient personal data (staff identities) is not covered.
2. **The query depends on audit coverage.** A read path that does not write an audit row is invisible to it. The census guards pin the
   routes, but a route added without an audit act would silently escape. Gap G-2: add a test that every read route writes an act.
3. **No one is notified by the system.** The system finds the affected people and drafts the Rule 7 fields; the sending, the decision
   that a breach occurred, the 6-hour CERT-In report and the Board report are all human steps with no tooling. Gap G-3.
4. **Awareness time is a human input.** The clocks are only as right as the awareness timestamp somebody enters.
5. **180-day (CERT-In) and one-year (Rule 6) log retention** are not verified for any deployment (nothing is deployed): see doc 24.

## Not done / not claimed
No tabletop with Legal, the DPO or a hospital; no CERT-In Point of Contact is designated; no template was reviewed by counsel; nothing was
sent. A real incident would need all of these. Decision list: doc 19 section 6.


> **Update:** gaps G-1 and G-2 are closed by `scripts/compliance/breach_impact.py` (staff and all patient reads) and the audit-coverage census test (PR #68). The reporting workflow is the ledger of migration 0031 (doc 29).
