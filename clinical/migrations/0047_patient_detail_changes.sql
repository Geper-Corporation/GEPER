-- clinical/migrations/0047_patient_detail_changes.sql
--
-- STAFF CORRECT A PATIENT'S DETAILS (name, date of birth, sex). One table, `patient_detail_changes`: each correction an Orderer makes is
-- recorded with the details before and after, the reason given, who made it and when. The audit log names the patient and the fields that
-- changed but never the values (founder decision AUTH-07), so this table is where the earlier values are kept.
--
-- INSERT-ONLY: the request and background roles may read and insert, and no role may update or delete a row. The `patients` row itself is
-- updated in place by `DataAccess.update_patient_details` (clinical_app already holds UPDATE on `patients`).
--
-- ROLLBACK: clinical/migrations_rollback/0047_patient_detail_changes.rollback.sql (refuses while any change is recorded).
--
-- MIGRATION-ASSERT: to_regclass('patient_detail_changes') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name = 'patient_detail_changes' AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth') AND privilege_type IN ('UPDATE', 'DELETE', 'TRUNCATE'))
-- MIGRATION-ASSERT: has_table_privilege('clinical_web', 'patient_detail_changes', 'INSERT')
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename = 'patient_detail_changes' AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 1

CREATE TABLE patient_detail_changes (
    org_id          UUID        NOT NULL,
    change_id       UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    patient_id      UUID        NOT NULL,
    previous_name   TEXT        NOT NULL,
    previous_dob    DATE        NOT NULL,
    previous_sex    TEXT        NOT NULL,
    new_name        TEXT        NOT NULL,
    new_dob         DATE        NOT NULL,
    new_sex         TEXT        NOT NULL,
    reason          TEXT        NOT NULL CHECK (btrim(reason) <> '' AND char_length(reason) <= 1000),
    changed_by      UUID        NOT NULL,
    changed_at      TIMESTAMPTZ NOT NULL,

    CONSTRAINT patient_detail_changes_org_unique UNIQUE (org_id, change_id),
    CONSTRAINT patient_detail_changes_patient_fk FOREIGN KEY (patient_id, org_id) REFERENCES patients (patient_id, org_id),
    CONSTRAINT patient_detail_changes_user_fk FOREIGN KEY (org_id, changed_by) REFERENCES users (org_id, user_id),
    CONSTRAINT patient_detail_changes_something_changed CHECK (
        previous_name IS DISTINCT FROM new_name OR previous_dob IS DISTINCT FROM new_dob OR previous_sex IS DISTINCT FROM new_sex
    )
);

CREATE INDEX patient_detail_changes_by_patient ON patient_detail_changes (org_id, patient_id, changed_at DESC);

REVOKE ALL ON patient_detail_changes FROM PUBLIC;
GRANT SELECT, INSERT ON patient_detail_changes TO clinical_web, clinical_worker;
GRANT SELECT ON patient_detail_changes TO clinical_retention;

ALTER TABLE patient_detail_changes ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON patient_detail_changes FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON patient_detail_changes FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON patient_detail_changes FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
