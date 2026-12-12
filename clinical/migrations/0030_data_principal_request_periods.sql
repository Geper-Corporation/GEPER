-- clinical/migrations/0030_data_principal_request_periods.sql
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
-- INDIA READINESS, DPDP gap closure: a response period PER KIND of Data-Principal request, set by the organisation and published to the
-- patient (docs/india_readiness/20_LEGAL_TIMELINE_AND_DEADLINES.md section 3; DPDP Rules 2025, Rule 14).
--
-- WHY. Migration 0027 applied the Rule 14(3) outer limit for GRIEVANCES (a "reasonable period not exceeding ninety days") to every kind of
-- request. The Rules give a numeric limit for grievances only; no period was found for access, correction, erasure, consent withdrawal or
-- nomination. So: the 90-day ceiling stays, for grievances only, as a database CHECK; the period actually promised, per kind, is now DATA
-- (append-only versions) that the organisation sets, with a recorded basis, and that the portal shows the patient.
--
-- WHAT IT DOES NOT DO. It does not say what the right period for any kind is. The engineering defaults (code, not this table) are NOT
-- statutory periods and are not presented as such; the organisation sets its own with Legal. A flat outer limit of 365 days applies to the
-- kinds with no statutory ceiling, as a sanity bound that the organisation is not prevented from tightening, only from exceeding by accident.
--
-- ROLLBACK: clinical/migrations_rollback/0030_data_principal_request_periods.rollback.sql.
--
-- MIGRATION-ASSERT: to_regclass('data_principal_request_period_versions') IS NOT NULL
-- MIGRATION-ASSERT: NOT has_table_privilege('clinical_web', 'data_principal_request_period_versions', 'UPDATE') AND NOT has_table_privilege('clinical_web', 'data_principal_request_period_versions', 'DELETE')
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'data_principal_requests_due_window') AND NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'data_principal_requests_due_within_90_days')

CREATE TABLE data_principal_request_period_versions (
    org_id      UUID        NOT NULL,
    period_id   UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    kind        TEXT        NOT NULL CHECK (kind IN ('grievance', 'access', 'correction', 'erasure', 'consent_withdrawal', 'nomination', 'other')),
    due_days    INTEGER     NOT NULL CHECK (due_days BETWEEN 1 AND 365),
    basis_note  TEXT        NOT NULL CHECK (btrim(basis_note) <> '' AND char_length(basis_note) <= 2000),
    set_by      UUID        NOT NULL,
    set_at      TIMESTAMPTZ NOT NULL,

    -- DPDP Rules 2025, Rule 14(3): a grievance is answered within a reasonable period NOT EXCEEDING NINETY DAYS
    CONSTRAINT data_principal_request_period_versions_grievance_cap CHECK (kind <> 'grievance' OR due_days <= 90),
    CONSTRAINT data_principal_request_period_versions_org_unique UNIQUE (org_id, period_id),
    CONSTRAINT data_principal_request_period_versions_user_fk FOREIGN KEY (org_id, set_by) REFERENCES users (org_id, user_id)
);
CREATE INDEX data_principal_request_period_versions_current ON data_principal_request_period_versions (org_id, kind, set_at DESC);

-- the 90-day ceiling now binds GRIEVANCES; the other kinds are held to the sanity bound only
ALTER TABLE data_principal_requests DROP CONSTRAINT data_principal_requests_due_within_90_days;
ALTER TABLE data_principal_requests ADD CONSTRAINT data_principal_requests_due_window CHECK (
    due_by > submitted_at AND due_by <= submitted_at + (CASE WHEN kind = 'grievance' THEN INTERVAL '90 days' ELSE INTERVAL '365 days' END)
);

REVOKE ALL ON data_principal_request_period_versions FROM PUBLIC;
GRANT SELECT, INSERT ON data_principal_request_period_versions TO clinical_web, clinical_worker;
GRANT SELECT ON data_principal_request_period_versions TO clinical_retention;

ALTER TABLE data_principal_request_period_versions ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON data_principal_request_period_versions FOR ALL TO clinical_web, clinical_worker
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON data_principal_request_period_versions FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON data_principal_request_period_versions FOR ALL TO clinical_retention
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
