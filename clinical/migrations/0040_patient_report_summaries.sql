-- clinical/migrations/0040_patient_report_summaries.sql
--
-- A PLAIN-LANGUAGE SUMMARY OF A REPORT FOR THE PATIENT (option B1 of docs/india_readiness/50_PATIENT_REPORT_AND_SUMMARY_OPTIONS.md). This migration adds the one table
-- that holds it and changes no behaviour by itself:
--
--   * `patient_report_summaries` -- one SEALED row per report. An Approver seals it (the application builds the text from FIXED sentences and the report's own
--     stored result documents; no free text, no gene name, no classification, no model-written text). `report_content_hash` is the report's `content_hash`
--     AT SEALING, so a summary can only ever be served while it still describes the document that was approved; `body_sha256` is the hash of the sealed body.
--     The row is append-only (no UPDATE or DELETE grant) and there is at most one per report.
--
-- The portal serves a summary only when the deployment switch CLINICAL_PATIENT_SUMMARY_ENABLED is on (default OFF), the report is released to the portal and
-- not withdrawn, and the hashes still match. Switching it on is a clinical and legal decision (Q1-Q4, Q8 of the options paper), not an engineering one.
--
-- ROLLBACK: clinical/migrations_rollback/0040_patient_report_summaries.rollback.sql (refuses while any summary exists).
--
-- MIGRATION-ASSERT: to_regclass('patient_report_summaries') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name = 'patient_report_summaries' AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth') AND privilege_type IN ('UPDATE', 'DELETE', 'TRUNCATE'))
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename = 'patient_report_summaries' AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 1

CREATE TABLE patient_report_summaries (
    org_id               UUID        NOT NULL,
    summary_id           UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    report_id            UUID        NOT NULL,
    template_version     TEXT        NOT NULL CHECK (btrim(template_version) <> '' AND char_length(template_version) <= 64),
    -- reports.content_hash at the moment of sealing (a hex SHA-256); the summary is served only while the report still carries this hash
    report_content_hash  VARCHAR(64) NOT NULL CHECK (report_content_hash ~ '^[0-9a-f]{64}$'),
    body                 JSONB       NOT NULL CHECK (jsonb_typeof(body) = 'object'),
    body_sha256          VARCHAR(64) NOT NULL CHECK (body_sha256 ~ '^[0-9a-f]{64}$'),
    sealed_by            UUID        NOT NULL,
    sealed_at            TIMESTAMPTZ NOT NULL,

    CONSTRAINT patient_report_summaries_org_unique UNIQUE (org_id, summary_id),
    CONSTRAINT patient_report_summaries_one_per_report UNIQUE (org_id, report_id),
    CONSTRAINT patient_report_summaries_report_fk FOREIGN KEY (org_id, report_id) REFERENCES reports (org_id, id),
    CONSTRAINT patient_report_summaries_user_fk FOREIGN KEY (org_id, sealed_by) REFERENCES users (org_id, user_id)
);

REVOKE ALL ON patient_report_summaries FROM PUBLIC;
GRANT SELECT, INSERT ON patient_report_summaries TO clinical_web, clinical_worker;
GRANT SELECT ON patient_report_summaries TO clinical_retention;

ALTER TABLE patient_report_summaries ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON patient_report_summaries FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON patient_report_summaries FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON patient_report_summaries FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
