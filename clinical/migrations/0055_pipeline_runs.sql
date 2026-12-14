-- clinical/migrations/0055_pipeline_runs.sql
--
-- FROM SEQUENCER FILES TO A DRAFT REPORT. The FASTQ scanner (clinical/ingestion.py) records each complete pair of sequencer files it
-- finds as a `fastq_sets` row; until now nothing ran the pipeline on them, and a lab had to type a VCF's path into an analysis request
-- by hand. One table, `pipeline_runs`: a Lab technician or Interpreter presses Start analysis on a QC-passed sample that has a FASTQ set,
-- and a background worker (geper/api/pipeline_run_starter.py, system principal) runs the FASTQ-to-VCF pipeline (kim_pipeline) on it,
-- follows it, and when it finishes puts the VCF in the organisation's approved VCF directory and records the analysis request
-- (`analysis_requests`, migration 0046) in the name of the person who pressed Start. From there the analysis-request sender takes over,
-- unchanged. Recording a run starts nothing by itself; nothing runs unless the worker is deployed and configured.
--
-- CONSENT (Policy C) is checked when the run is recorded, before the pipeline is started, on every poll while it runs (a withdrawal
-- stops the pipeline: the run is CANCELLED with `consent_withdrawn`), and again when the analysis request is recorded.
--
-- Rows: `queued` (waiting for the worker, `next_attempt_at` says when), `running` (the pipeline accepted it, `pipeline_run_ref` is its
-- run id; `stage` and `progress_pct` are what it last reported), `completed` (the VCF is in place, `vcf_path`, and the analysis request
-- is recorded, `analysis_request_id`), `failed` (the pipeline refused or failed, or out of attempts, `last_error_code`), `cancelled`
-- (the order was cancelled or the consent withdrawn, `last_error_code`). At most one queued or running run per sample.
-- The request and worker roles hold the SAME privileges (this repository's rule: the database separates the credential plane, the
-- application separates who may do what): read, insert, and update of the progress columns only. A run's own fields (sample, order,
-- FASTQ set, assembly, the pipeline's sample name, requester, time) can never be changed, and no row can be deleted. Only the system
-- principal changes a status (DataAccess).
--
-- ROLLBACK: clinical/migrations_rollback/0055_pipeline_runs.rollback.sql (refuses while any run exists).
--
-- MIGRATION-ASSERT: to_regclass('pipeline_runs') IS NOT NULL
-- MIGRATION-ASSERT: to_regclass('pipeline_runs_one_active') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name = 'pipeline_runs' AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth') AND privilege_type IN ('DELETE', 'TRUNCATE'))
-- MIGRATION-ASSERT: NOT has_column_privilege('clinical_web', 'pipeline_runs', 'fastq_set_id', 'UPDATE')
-- MIGRATION-ASSERT: NOT has_column_privilege('clinical_worker', 'pipeline_runs', 'requested_by', 'UPDATE')
-- MIGRATION-ASSERT: has_column_privilege('clinical_worker', 'pipeline_runs', 'status', 'UPDATE')
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename = 'pipeline_runs' AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 1

CREATE TABLE pipeline_runs (
    org_id              UUID          NOT NULL,
    run_id              UUID          PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    sample_id           UUID          NOT NULL,
    order_id            UUID          NOT NULL,
    fastq_set_id        UUID          NOT NULL,
    assembly            TEXT          NOT NULL CHECK (assembly IN ('GRCh37', 'GRCh38')),
    -- the sample name the pipeline is given, and so writes into the VCF header; one per run, so two runs never share the pipeline's
    -- working directory
    pipeline_sample_ref TEXT          NOT NULL CHECK (pipeline_sample_ref ~ '^[A-Za-z0-9_-]{1,64}$'),
    status              TEXT          NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'completed', 'failed', 'cancelled')),
    attempts            INTEGER       NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at     TIMESTAMPTZ,
    pipeline_run_ref    TEXT          CHECK (pipeline_run_ref IS NULL OR (char_length(pipeline_run_ref) BETWEEN 1 AND 128)),
    stage               TEXT          CHECK (stage IS NULL OR stage ~ '^[a-z0-9_]{1,64}$'),
    progress_pct        NUMERIC(5, 2) CHECK (progress_pct IS NULL OR (progress_pct >= 0 AND progress_pct <= 100)),
    vcf_path            TEXT          CHECK (vcf_path IS NULL OR (vcf_path ~ '^/' AND char_length(vcf_path) <= 1024 AND position('/../' IN vcf_path || '/') = 0)),
    analysis_request_id UUID,
    last_error_code     TEXT          CHECK (last_error_code IS NULL OR last_error_code ~ '^[a-z0-9_]{1,64}$'),
    requested_by        UUID          NOT NULL,
    requested_at        TIMESTAMPTZ   NOT NULL,
    updated_at          TIMESTAMPTZ   NOT NULL,
    finished_at         TIMESTAMPTZ,

    CONSTRAINT pipeline_runs_org_unique UNIQUE (org_id, run_id),
    CONSTRAINT pipeline_runs_sample_fk FOREIGN KEY (org_id, sample_id) REFERENCES samples (org_id, sample_id),
    CONSTRAINT pipeline_runs_order_fk FOREIGN KEY (org_id, order_id) REFERENCES orders (org_id, order_id),
    CONSTRAINT pipeline_runs_fastq_set_fk FOREIGN KEY (org_id, fastq_set_id) REFERENCES fastq_sets (org_id, fastq_set_id),
    CONSTRAINT pipeline_runs_user_fk FOREIGN KEY (org_id, requested_by) REFERENCES users (org_id, user_id),
    CONSTRAINT pipeline_runs_analysis_request_fk FOREIGN KEY (org_id, analysis_request_id) REFERENCES analysis_requests (org_id, request_id),
    CONSTRAINT pipeline_runs_running_has_ref CHECK (status NOT IN ('running', 'completed') OR pipeline_run_ref IS NOT NULL),
    CONSTRAINT pipeline_runs_completed_is_whole CHECK ((status = 'completed') = (vcf_path IS NOT NULL AND analysis_request_id IS NOT NULL)),
    CONSTRAINT pipeline_runs_ended_has_reason CHECK (status NOT IN ('failed', 'cancelled') OR last_error_code IS NOT NULL),
    CONSTRAINT pipeline_runs_finished_when_ended CHECK ((status IN ('completed', 'failed', 'cancelled')) = (finished_at IS NOT NULL))
);

CREATE UNIQUE INDEX pipeline_runs_one_active ON pipeline_runs (org_id, sample_id) WHERE status IN ('queued', 'running');
CREATE INDEX pipeline_runs_due ON pipeline_runs (status, next_attempt_at);
CREATE INDEX pipeline_runs_by_sample ON pipeline_runs (org_id, sample_id, requested_at DESC);

REVOKE ALL ON pipeline_runs FROM PUBLIC;
GRANT SELECT, INSERT ON pipeline_runs TO clinical_web, clinical_worker;
GRANT UPDATE (status, attempts, next_attempt_at, pipeline_run_ref, stage, progress_pct, vcf_path, analysis_request_id, last_error_code, updated_at, finished_at) ON pipeline_runs TO clinical_web, clinical_worker;
GRANT SELECT ON pipeline_runs TO clinical_retention;

ALTER TABLE pipeline_runs ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON pipeline_runs FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON pipeline_runs FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON pipeline_runs FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
