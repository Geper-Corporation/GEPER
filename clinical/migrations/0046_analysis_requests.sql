-- clinical/migrations/0046_analysis_requests.sql
--
-- A LAB ASKS FOR A SAMPLE TO BE ANALYSED (staff UI route 4). One table, `analysis_requests`: a Lab technician or Interpreter records that a
-- QC-passed sample's VCF is ready, and a background sender (geper/api/analysis_request_sender.py) hands it to the Bij AI interpretation
-- service (`POST /interpretations`), then follows it until the service reports the run complete or failed. Recording a request sends nothing
-- by itself; nothing is sent unless the sender is deployed and configured.
--
-- NOT FOR REAL PATIENT DATA YET: where the Bij AI service runs (in India or not, and who operates it) is an open DPDP processor / transfer
-- decision. Until it is recorded, requests are for synthetic data only.
--
-- Rows: `queued` (waiting to be sent, `next_attempt_at` says when), `dispatched` (the service accepted it, `submission_id` is its id),
-- `completed` (the service reported the interpretation, `interpretation_id`), `failed` (refused or out of attempts, `last_error_code`),
-- `cancelled` (the order was cancelled or the consent withdrawn before it was sent). At most one queued or dispatched request per sample.
-- The request and worker roles hold the SAME privileges (this repository's rule: the database separates the credential plane, the application
-- separates who may do what): read, insert, and update of the status columns only. A request's own fields (sample, order, VCF path, assembly,
-- sample name, requester, time) can never be changed, and no row can be deleted. Only the system principal changes a status (DataAccess).
--
-- ROLLBACK: clinical/migrations_rollback/0046_analysis_requests.rollback.sql (refuses while any request exists).
--
-- MIGRATION-ASSERT: to_regclass('analysis_requests') IS NOT NULL
-- MIGRATION-ASSERT: to_regclass('analysis_requests_one_active') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name = 'analysis_requests' AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth') AND privilege_type IN ('DELETE', 'TRUNCATE'))
-- MIGRATION-ASSERT: NOT has_column_privilege('clinical_web', 'analysis_requests', 'vcf_path', 'UPDATE')
-- MIGRATION-ASSERT: NOT has_column_privilege('clinical_worker', 'analysis_requests', 'vcf_path', 'UPDATE')
-- MIGRATION-ASSERT: has_column_privilege('clinical_worker', 'analysis_requests', 'status', 'UPDATE')
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename = 'analysis_requests' AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 1

CREATE TABLE analysis_requests (
    org_id            UUID        NOT NULL,
    request_id        UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    sample_id         UUID        NOT NULL,
    order_id          UUID        NOT NULL,
    -- the VCF as the lab names it; the Bij AI service checks it lies inside the organisation's approved directory before reading it
    vcf_path          TEXT        NOT NULL CHECK (vcf_path ~ '^/' AND char_length(vcf_path) <= 1024 AND position('/../' IN vcf_path || '/') = 0),
    assembly          TEXT        NOT NULL CHECK (assembly IN ('GRCh37', 'GRCh38')),
    -- the sample name in the VCF header, which the service checks against the file
    sample_ref        TEXT        NOT NULL CHECK (btrim(sample_ref) <> '' AND char_length(sample_ref) <= 256),
    status            TEXT        NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'dispatched', 'completed', 'failed', 'cancelled')),
    attempts          INTEGER     NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at   TIMESTAMPTZ,
    submission_id     TEXT        CHECK (submission_id IS NULL OR char_length(submission_id) <= 128),
    interpretation_id UUID,
    last_error_code   TEXT        CHECK (last_error_code IS NULL OR last_error_code ~ '^[a-z0-9_]{1,64}$'),
    requested_by      UUID        NOT NULL,
    requested_at      TIMESTAMPTZ NOT NULL,
    updated_at        TIMESTAMPTZ NOT NULL,

    CONSTRAINT analysis_requests_org_unique UNIQUE (org_id, request_id),
    CONSTRAINT analysis_requests_sample_fk FOREIGN KEY (org_id, sample_id) REFERENCES samples (org_id, sample_id),
    CONSTRAINT analysis_requests_order_fk FOREIGN KEY (org_id, order_id) REFERENCES orders (org_id, order_id),
    CONSTRAINT analysis_requests_user_fk FOREIGN KEY (org_id, requested_by) REFERENCES users (org_id, user_id),
    CONSTRAINT analysis_requests_dispatched_has_submission CHECK (status NOT IN ('dispatched', 'completed') OR submission_id IS NOT NULL),
    CONSTRAINT analysis_requests_completed_has_interpretation CHECK ((status = 'completed') = (interpretation_id IS NOT NULL)),
    CONSTRAINT analysis_requests_failed_has_reason CHECK (status NOT IN ('failed', 'cancelled') OR last_error_code IS NOT NULL)
);

CREATE UNIQUE INDEX analysis_requests_one_active ON analysis_requests (org_id, sample_id) WHERE status IN ('queued', 'dispatched');
CREATE INDEX analysis_requests_due ON analysis_requests (status, next_attempt_at);
CREATE INDEX analysis_requests_by_sample ON analysis_requests (org_id, sample_id, requested_at DESC);

REVOKE ALL ON analysis_requests FROM PUBLIC;
GRANT SELECT, INSERT ON analysis_requests TO clinical_web, clinical_worker;
GRANT UPDATE (status, attempts, next_attempt_at, submission_id, interpretation_id, last_error_code, updated_at) ON analysis_requests TO clinical_web, clinical_worker;
GRANT SELECT ON analysis_requests TO clinical_retention;

ALTER TABLE analysis_requests ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON analysis_requests FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON analysis_requests FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON analysis_requests FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
