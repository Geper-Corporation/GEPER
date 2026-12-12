# 09. Post-installation and half-yearly software verification (study V-7)

**Requirement (verified text):** NABL 112A §6(k) says that all LIS functions, "from accession to reporting", must be verified
after installation and reviewed half-yearly for "a minimum of 10 different types of samples / tests". The laboratory performs this
and signs it. GEPER supplies this checklist. **Status: NOT STARTED** (no installation at a laboratory yet).

Record each step for each sample type: date, operator, sample/test type, expected result, observed result, pass/fail, and the
audit-log row IDs that show it.

| # | Function | How to verify in GEPER | Evidence to keep |
|---|---|---|---|
| 1 | Accession | Register patient, record consent (scope), create order, register sample | `audit_log` rows `patient_*`, `consent_recorded`, `order_*`, `sample_*` |
| 2 | Identity binding | Upload the VCF; confirm the content hash is recorded and bound to sample and order | Stored VCF SHA-256 equals the file's own hash |
| 3 | Consent enforcement | Withdraw consent on a test order; confirm analysis, genome read and release are refused | Refusal rows (`consent_withdrawn`) |
| 4 | Analysis | Run the pipeline; confirm the run document pins tool, model and database versions | Run document hash; caller manifest |
| 5 | Interpretation draft | Confirm the report is a draft and cannot be released before approval | Release attempt refused while `state='draft'` |
| 6 | Review and approval | Approve as a qualified approver; confirm a non-qualified user is refused | `report_approved` row naming the approver and their qualification basis (NABL 112A §6(j)(i)) |
| 7 | Release | Release; confirm the patient portal shows only the released report | `report_released`, `release_events` row |
| 8 | Amendment | Amend a released report; confirm the original remains and the amendment is linked | Amendment row; both versions retrievable |
| 9 | Retraction | Retract; confirm the portal no longer serves it and staff views show the retraction | `report_retractions` row; portal returns the retracted notice |
| 10 | Data-principal access | As the patient, call `/portal/me/data-summary`; confirm counts, consents and recipients | `portal_data_summary_read` audit row |
| 11 | Retention | Confirm the retention policy for VCFs is configured and the purge principal is separate | `retention_policies` rows; purge audit rows |
| 12 | Audit trail integrity | Attempt to update or delete an `audit_log` row as the application role; confirm refusal | Database error captured |

Ten sample/test types are needed. The laboratory chooses them, for example: germline exome, germline genome, a trio, a
negative sample, a failed-QC sample, a mitochondrial variant, a CNV-bearing sample, a minor's sample, a sample with withdrawn
consent, and a re-analysis.
