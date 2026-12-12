-- clinical/migrations/0045_record_provenance.sql
-- Where a record came from: VERIFIED by a person, SYNTHETIC (test data) or REVOKED. ADDITIVE: no row changes, one new table.
-- NOTHING IS VERIFIED BY DEFAULT. No application role writes here; an operator records on the administrative DSN
-- (`python -m clinical.data_provenance`). The public hospital directory (0044) reads it through `_directory_synthetic` so that an
-- organisation marked synthetic is listed only in a database marked clinical.data_environment=non_production.
-- (The old branch also stamped `patient_reports.data_provenance` here; patient-facing reports are not ported, so that column is not.)
-- ROLLBACK: clinical/migrations_rollback/0045_record_provenance.rollback.sql

-- MIGRATION-ASSERT: to_regclass('record_provenance') IS NOT NULL
-- MIGRATION-ASSERT: NOT has_table_privilege('clinical_web', 'record_provenance', 'INSERT')

CREATE TABLE record_provenance (
    org_id          UUID        NOT NULL,
    id              UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    subject_type    TEXT        NOT NULL CHECK (subject_type IN ('organisation', 'laboratory', 'clinician', 'patient')),
    subject_id      UUID        NOT NULL,
    provenance      TEXT        NOT NULL CHECK (provenance IN ('verified', 'synthetic', 'revoked')),
    facts_sha256    TEXT        CHECK (facts_sha256 ~ '^[0-9a-f]{64}$'),
    method          TEXT        NOT NULL CHECK (char_length(method) BETWEEN 1 AND 200),
    reference       TEXT        NOT NULL CHECK (char_length(reference) BETWEEN 1 AND 200),
    recorded_by     TEXT        NOT NULL CHECK (char_length(recorded_by) BETWEEN 1 AND 120),
    recorded_at     TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),

    CONSTRAINT fk_record_provenance_org FOREIGN KEY (org_id) REFERENCES organisations (org_id),
    CONSTRAINT record_provenance_verified_covers_facts CHECK ((provenance = 'verified') = (facts_sha256 IS NOT NULL)),
    CONSTRAINT uk_record_provenance_org_id UNIQUE (org_id, id)
);

CREATE INDEX record_provenance_subject ON record_provenance (org_id, subject_type, subject_id, recorded_at DESC);

-- NO application role writes here: the request and background roles only read. An operator records on the administrative DSN.
REVOKE ALL ON record_provenance FROM PUBLIC;
GRANT SELECT ON record_provenance TO clinical_web, clinical_worker;

ALTER TABLE record_provenance ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON record_provenance FOR ALL TO clinical_web, clinical_worker
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON record_provenance FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON record_provenance FOR ALL TO clinical_retention
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
