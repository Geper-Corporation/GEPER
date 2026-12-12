# 29. India compliance engineering: what the code now does

Engineering record for migrations 0029-0031. It states what the software does, which parts are configuration that Legal must set, and what it does **not** decide. Nothing here is a legal conclusion; passing tests do not show compliance with the DPDP Act 2023, the DPDP Rules 2025 or the CERT-In Directions.

## 1. Guardian consent (migration 0029)

| Piece | Behaviour |
|---|---|
| Age | A patient is a minor when `completed years(date_of_birth) < age_of_majority`. The age is policy data (default 18, range 1-25), never hard-coded in a check. A patient with **no** recorded date of birth is treated as an unknown age and, under an enforcing policy, is **refused** (fail closed). |
| Policy | Versioned, append-only, per organisation: `mode` (`enforce`, `record_only`, `off`), `verification_required`, `accepted_methods`, `require_separate_verifier`, `authorisation_valid_days`, `legal_basis_note`. The built-in default is `enforce` with **no accepted method**, so a minor's consent cannot be recorded until the organisation (with its counsel) has named a verification method. |
| Guardian | Name, relationship (mother, father, legal guardian, court-appointed guardian, other lawful guardian), contact, and a **reference** to the identity evidence the organisation holds. No identity number or document is stored. |
| Authorisation | Pending until verified. Verification is by a different person from the recorder (when the policy says so), needs a reference to the evidence, and can expire. Method names are free codes the organisation defines; **the system does not validate or recommend any method and does not claim any method is legally sufficient.** |
| Withdrawal and history | A verified authorisation can be withdrawn; that withdraws every consent it backed. Every step is an append-only event; `GET /clinic/guardian-reconsent-due` lists consents that need a new authorisation (for example at the age of majority). |
| Gates | `record_consent`, `submit_my_data_principal_request` (the portal) and `enrol_patient_login` refuse a minor without a valid, current, verified authorisation. The portal tells a minor's account that a parent or guardian acts through the hospital. |
| Open legal question | DPDP Rules Fourth Schedule Part A item 1 appears to exempt clinical establishments from the child-consent provisions to the extent needed for health services. Whether and how far it applies is for counsel. The policy `mode` exists so that the answer can be configured: `record_only` records guardians and authorisations without blocking. |

## 2. Request deadlines (migration 0030)

Rule 14(3) gives one numeric limit: a grievance is answered within a reasonable period **not exceeding ninety days**. No period was found for access, correction, erasure, withdrawal or nomination requests, so the earlier 90-day figure for every kind was wrong.

* A grievance defaults to 90 days and can never exceed 90 (DAO check **and** database CHECK).
* Every other kind defaults to **30 days, an engineering default and not a statutory period**; an organisation sets its own (1-365 days, with a recorded basis). A new value is a new version; requests already recorded keep their due date.
* `GET /portal/me/request-timelines` publishes the period for each kind to the patient, and the legal maximum for a grievance. The internal basis note is never shown.
* Two existing assertions encoded the old behaviour (`correction` due in 90 days; the constraint name `due_within_90_days`). They were changed to the new behaviour, and that is stated in the test.

## 3. Breach reporting ledger (migration 0031)

A ledger of what people did. **The system transmits nothing**: there is no route, job or integration that sends a report to CERT-In, the Board or a patient.

1. Legal and Privacy or an Administrator declares an incident with the moment of awareness (timezone-aware, not in the future). That starts the clocks: CERT-In 6 hours; DPDP Board detailed report 72 hours; DPDP intimations "without delay". Rule 7 is flagged **not in force until 13 May 2027**. Constants are pinned by test to `scripts/compliance/breach_clock.py`.
2. Evidence is attached **by SHA-256 and location**; the file is never stored.
3. Affected patients are recorded as confirmed or possible (the output of `python -m scripts.compliance.breach_impact`).
4. A report is prepared (CERT-In, Board initial, Board detailed, or the notice to affected people) with every required field; the content is frozen with its hash.
5. A **different** person approves or rejects it, once.
6. A person records that it was submitted elsewhere (time, reference), and later the receiving body's acknowledgement (its reference is required). Lateness and overdue are derived from the recorded times.
7. Delivery of the notice to each affected patient is recorded as delivered or could not deliver.

The CERT-In content set is a minimal engineering set; the official CERT-In form governs. Whether an event is a reportable incident or a personal-data breach is a human decision the ledger does not make.

## 4. Audit coverage and breach impact (PR #68)

Every GET route writes an audit row or is on a reasoned exempt list (a census test fails on a silent route). `scripts/compliance/breach_impact.py` identifies affected patients and staff from those rows and fails loudly on any row it cannot map.
