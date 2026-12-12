-- clinical/migrations/0036_patient_duplicate_decisions.sql
--
-- QA-BUG-002: registering the same person twice (same name, date of birth and sex) silently made two patient rows, and a result or consent could
-- then sit on the wrong one. After this migration the application DETECTS a possible duplicate inside the caller's own organisation and requires
-- an explicit, reasoned, AUDITED decision by the registering clinician before it goes on:
--
--   * `registered_anyway`  the clinician states the person is genuinely different (twins, a re-registration after a data-entry error, ...);
--   * `used_existing`      the clinician states this IS the person already registered, and no new row is made.
--
-- Nothing is merged automatically and nothing is hard-blocked: a legitimate duplicate-looking registration is always possible with a reason.
-- `patient_duplicate_decisions` is the append-only record of each decision (who, when, why, which patients matched); the audit log carries the
-- same event. The matching key is the NORMALISED name (NFKC, case-folded, punctuation removed, whitespace collapsed -- computed by the application)
-- plus date of birth plus sex; no MRN or other identifier is introduced. The supporting index is on (org_id, dob, sex), which is how candidates are
-- found; the name comparison happens on that short list.
--
-- ROLLBACK: clinical/migrations_rollback/0036_patient_duplicate_decisions.rollback.sql (refuses while any decision exists).
--
-- MIGRATION-ASSERT: to_regclass('patient_duplicate_decisions') IS NOT NULL
-- MIGRATION-ASSERT: to_regclass('patients_org_dob_sex') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name = 'patient_duplicate_decisions' AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth') AND privilege_type IN ('UPDATE', 'DELETE', 'TRUNCATE'))
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename = 'patient_duplicate_decisions' AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 1

CREATE INDEX patients_org_dob_sex ON patients (org_id, dob, sex);

CREATE TABLE patient_duplicate_decisions (
    org_id               UUID        NOT NULL,
    decision_id          UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    decision             TEXT        NOT NULL CHECK (decision IN ('registered_anyway', 'used_existing')),
    -- the patient the registration ended up on: the NEW row for 'registered_anyway', the existing one for 'used_existing'
    patient_id           UUID        NOT NULL,
    -- the patients the match found (never empty: a decision exists only because a candidate did)
    matched_patient_ids  UUID[]      NOT NULL CHECK (cardinality(matched_patient_ids) >= 1),
    reason               TEXT        NOT NULL CHECK (btrim(reason) <> '' AND char_length(reason) <= 2000),
    decided_by           UUID        NOT NULL,
    decided_at           TIMESTAMPTZ NOT NULL,

    CONSTRAINT patient_duplicate_decisions_org_unique UNIQUE (org_id, decision_id),
    CONSTRAINT patient_duplicate_decisions_patient_fk FOREIGN KEY (org_id, patient_id) REFERENCES patients (org_id, patient_id),
    CONSTRAINT patient_duplicate_decisions_user_fk FOREIGN KEY (org_id, decided_by) REFERENCES users (org_id, user_id)
);
CREATE INDEX patient_duplicate_decisions_patient ON patient_duplicate_decisions (org_id, patient_id);

REVOKE ALL ON patient_duplicate_decisions FROM PUBLIC;
GRANT SELECT, INSERT ON patient_duplicate_decisions TO clinical_web, clinical_worker;
GRANT SELECT ON patient_duplicate_decisions TO clinical_retention;

ALTER TABLE patient_duplicate_decisions ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON patient_duplicate_decisions FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON patient_duplicate_decisions FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON patient_duplicate_decisions FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
