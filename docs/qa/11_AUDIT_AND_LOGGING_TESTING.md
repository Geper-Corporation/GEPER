# 11 · Audit & Logging Testing

**Method:** `qa/clinical_api/test_qa_api_probe.py` (audit + log probes), `test_qa_db.py`; existing suites `test_fc_d5_portal_read_audit`, `test_audit_outcome_refused_lookups`, `test_closure_data14_audit_details_bounds`, `test_onb41_parameter_logging_guard`, `test_onb51_platform_audit_visibility`, `docs/PORTAL_READ_AUDIT_VOLUME.md`.
**Verdict:** PASS with 2 observations.

Audit table columns: `log_id, org_id, user_id, timestamp, action, outcome, actor_role, resource_type, resource_id, ip_address, details`.

| ID | Scenario | Expected | Result |
|---|---|---|---|
| AUD-01 | Every **report read** recorded | audit row per read (portal and staff) | **PASS** via existing `test_fc_d5_portal_read_audit`; **not re-proved by a new black-box probe** because no public route creates a report |
| AUD-02 | **Failed login** audited | `login_failed` / `denied` with reason (unknown user, wrong password, lock-out, …) | **PASS** |
| AUD-03 | Successful login audited with source IP | `login_succeeded` / `success` + IP | **PASS** |
| AUD-04 | **Unauthorised access** audited | forbidden `GET /admin/staff` by an Orderer → `staff_directory_with_invitations_list` / `denied` | **PASS** |
| AUD-05 | Organisation and user identifiers on every row | `org_id`, `user_id`, `actor_role` present and correct | **PASS** |
| AUD-06 | Business actions audited (`patient_created`, `user_created`, `organisation_created`) | yes | **PASS** |
| AUD-07 | **Genetic / patient content not exposed in logs**: unique patient name, DOB, wrong password, TOTP secret absent from every server logger at DEBUG; passwords and secrets absent from audit rows | absent | **PASS** |
| AUD-08 | Audit rows immutable | app roles: yes; owner: trigger (0028) refuses; superuser can disable it, detected by external anchors | **PARTIALLY FIXED** QA-FINDING-003 |
| AUD-09 | Query-string logging of identifiers by the access log | guard exists (`parameter_logging_guard`, ONB-41) | **PASS** via existing suite; not re-tested against a real Uvicorn access log |

## Observations
* **QA-OBS-004 (Low):** data-change audit rows (e.g. `patient_created`) carry `ip_address = NULL`; only authentication events record the source IP. Decide whether ISO 15189 / DPDP traceability needs the IP on every row.
* The test-client HTTP logger prints request URLs including query strings; that is the client, not the service, and was excluded from AUD-07 on purpose.
