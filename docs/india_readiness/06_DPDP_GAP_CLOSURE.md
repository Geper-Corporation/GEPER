# 06. DPDP Act 2023 and Rules 2025: gap closure

> **Corrections from doc 18 (verified 2026-12-08):** DPDP Rules 2025 (G.S.R. 846(E), 13 Nov 2025): Rules 1, 2 and 17-21 in force since 13 Nov 2025; Rule 4 (consent managers) since 13 Nov 2026; Rules 3, 5-16, 22 and 23 from **13 May 2027** (a proposal to shorten the period was not found notified). The Fourth Schedule child-consent exemption covers only s.9(1) and (3) for clinical establishments and professionals, so it may **not** reach a software vendor. Rules 6(1)(e) (logs one year), 7 (Board within 72 hours) and 14(3) (grievance within 90 days) were confirmed.

**Status: engineering closed what code can close; the rest is listed with an owner. This is not a legal opinion and does not
show DPDP compliance.** Legal/Privacy counsel must confirm each reading marked *(reading)*.

Sources read: Digital Personal Data Protection Act, 2023 (No. 22 of 2023); DPDP Rules, 2025 (G.S.R. 846(E), 13 Nov 2025). Most
Rules obligations commence **13 May 2027** (Rule 1). The Act has no separate category for health or genetic data; it applies to
all digital personal data. ICMR's 2017 National Ethical Guidelines (§10: written consent for NGS 10.4.2, counselling 10.2.1,
incidental findings 10.15.2) add clinical-ethics duties on top.

Existing control matrix: `docs/CONSENT_ENFORCEMENT_MATRIX.md` (rows and decisions D1–D5). This document adds the DPDP view.

## 1. Lifecycle status

| ID | Obligation | Provision | Before this workstream | Now | Remaining owner |
|---|---|---|---|---|---|
| G-1 | Processing stops after consent is withdrawn | s.6(4)–(6) | A result finishing after a withdrawal was recorded as a **blocked draft** (founder decision 14, reading R-b) | Unchanged by default. **New opt-in** `CLINICAL_WITHDRAWAL_RECORDING_POLICY=refuse` (reading R-a): nothing is written, the submission is cancelled with reason `consent_withdrawn`/`order_cancelled`, and the refusal is audited. Unknown values fail closed | **Founder + Legal/Privacy**: choose R-a or R-b |
| G-2 | Withdrawal with ease comparable to giving consent | s.6(4) | Only staff (the orderer's organisation) can withdraw; `consents.withdrawn_by` references `users` | **PARTIAL.** The patient can now ASK from the portal (`POST /portal/me/requests`, kind `consent_withdrawal`); the request is tracked with a 90-day due date and the staff withdrawal follows. A direct patient-performed withdrawal is still not built | **Engineering** (a migration and a portal route), **after** Legal confirms the patient is the Data Principal who gave consent here *(reading)* |
| G-3 | Right to a summary of personal data and processing, and of recipients | s.11(1) | No patient-facing summary | **Built**: `GET /portal/me/data-summary`. Counts of what is held, consent history, recipients from `release_events`, the processors the deployment declared (`CLINICAL_DPDP_DECLARED_PROCESSORS`), and genomic retention. Takes no patient identifier; audited per request (`portal_data_summary_read`); 13 tests | Legal: confirm the content suffices; Founder: declare processors per deployment |
| G-4 | Correction and erasure | s.12, s.8(7) | Retention purges by policy; no request workflow | **PARTIAL.** Correction and erasure requests are now recorded and tracked (kinds `correction`, `erasure`, migration 0026); recording one performs nothing. Erasure itself is unchanged: it conflicts with NABL 112A record retention (5 years VCF, minors 5–10) | **Legal**: rule on retention vs erasure (s.8(7) "unless retention is necessary for compliance with any law"); Engineering then builds the erasure act itself. D4 (redaction) stays open |
| G-5 | Grievance redressal, ≤ 90 days | s.13; Rule 14(3) | None | **IMPLEMENTED (engineering part).** Tracked requests (migration 0027): kinds grievance, access, correction, erasure, consent_withdrawal, nomination, other; portal and staff channels; `due_by` = submission + 90 days, enforced by a database CHECK; acknowledge / resolve / reject by Legal and Privacy only, each once, append-only; overdue listing; the free text never enters the audit log | **Founder** (named contact, published process, response SLAs shorter than 90 days if wanted) |
| G-6 | Notice before consent, itemised, versioned | s.5; Rule 3 | Consent records scope and time; no notice text or version | Unchanged | **Legal** writes the notice; Engineering stores its version on each consent |
| G-7 | Breach notice to the Board and to each affected person, Board within 72 h | s.8(6); Rule 7 | None | **PARTIAL.** Runbook with the affected-person query: `10_BREACH_RESPONSE_RUNBOOK.md` | **Founder + Legal** (who notifies, the Board form, the patient notice text) |
| G-8 | Logs kept at least one year | Rule 6(1)(e) | Audit log is append-only and never purged (`clinical/retention.py`) | Meets the floor. Whether indefinite retention is proportionate is a Legal question | Legal |
| G-9 | Processors bound by contract | s.8(2) | No register | Declared per deployment and shown to the patient (G-3); contracts are not in code | **Legal** (contracts) |
| G-10 | Children: verifiable parental consent | s.9; Rule 10; Rule 12 and Fourth Schedule | Minor age is not ruled (retention refuses to guess) | Unchanged. The Fourth Schedule exempts clinical establishments for health services *(reading)* | **Legal**: confirm the exemption and the minor age |
| G-11 | Cross-border transfer | s.16 | Deployment-dependent | Unchanged | Founder (hosting region) + Legal |

## 2. Code changes (this workstream)

* `clinical/data_access.py`: `ConsentNoLongerValidError`; `withdrawal_recording_policy()`;
  `_refuse_recording_unless_consent_holds()` (reuses the Policy C predicate `_CALLSET_CONSENT_OK_SQL`, so one definition of
  "consent holds" serves both places); `dpdp_declared_processors()`; `get_my_data_principal_summary()`.
* `geper/api/submission_worker.py`: under `refuse`, cancels the submission and records nothing.
* `clinical/portal_endpoints.py`: `GET /portal/me/data-summary` and its response models.
* Tests: `clinical/tests/test_consent_characterization.py::TestTheWindowUnderReadingRaRefuse` (5),
  `geper/api/tests/test_worker_consent_withdrawal_during_run.py` (1 new), `clinical/tests/test_india_dpdp_data_principal_summary.py` (13).
  The R-b tests that pin founder decision 14 are unchanged and pass.

### 2a. Data Principal requests (migration 0027, this follow-up)

* `clinical/migrations/0027_data_principal_requests.sql` (+ rollback, `schema.sql` stamp): `data_principal_requests` (immutable) and
  `data_principal_request_events` (append-only); no application role holds UPDATE, DELETE or TRUNCATE; tenant policies as for 0024.
* `clinical/data_access.py`: `submit_my_data_principal_request`, `list_my_data_principal_requests` (patient session, no patient
  identifier), `record_data_principal_request`, `list_data_principal_requests`, `record_data_principal_request_event` (staff).
* Routes: `POST`/`GET /portal/me/requests`; `POST`/`GET /review/data-principal-requests`, `POST /review/data-principal-requests/{id}/events`.
* Tests: `clinical/tests/test_india_dpdp_data_principal_requests.py` (33).
* What it is not: resolving a request does not erase, correct or withdraw. Those acts keep their own controlled paths.

## 3. Not claimed

DPDP compliance, a Data Protection Impact Assessment, or Significant Data Fiduciary status. Each needs Legal/Privacy.
