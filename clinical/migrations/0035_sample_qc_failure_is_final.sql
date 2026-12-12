-- clinical/migrations/0035_sample_qc_failure_is_final.sql
--
-- QA-BUG-010: a FAILED QC verdict used to be reversible with one ordinary call (`record_qc` simply overwrote the row), so a specimen that failed could
-- be sequenced after a quiet re-click, with the failure left in no record. After this migration:
--
--   * a sample whose `qc_status` is 'failed' is FINAL for the ordinary path. The `samples_failed_qc_is_final` trigger refuses (for every role, the
--     table owner included) any change of its `qc_status`, `qc_reason`, `qc_recorded_by` or `qc_recorded_at` -- the original verdict and its author are
--     never overwritten -- EXCEPT while applying a correction that a SECOND, DIFFERENT person approved (below);
--   * the only way back is a CORRECTION: `sample_qc_correction_requests` (who asks, why, and a frozen copy of the failed verdict being corrected) and
--     `sample_qc_correction_decisions` (a different person approves or rejects, with a reason). Both tables are append-only (no UPDATE / DELETE grant),
--     tenant-bound like every other table, and exactly one decision may exist per request;
--   * the two-person rule is enforced here too, not only in the application: the decision trigger refuses a decider who is the requester or the person
--     who recorded the failure. Which ROLE may decide ('Approver') is the application's gate (`DataAccess.decide_qc_correction`).
--
-- The original failed verdict stays in the request's `original_*` columns for ever; the audit log carries the three events separately
-- (`qc_correction_requested`, `qc_correction_decided`, and the `qc_recorded` row of the first verdict).
--
-- ROLLBACK: clinical/migrations_rollback/0035_sample_qc_failure_is_final.rollback.sql (DESTRUCTIVE for the two correction tables: export them first).
--
-- MIGRATION-ASSERT: to_regclass('sample_qc_correction_requests') IS NOT NULL AND to_regclass('sample_qc_correction_decisions') IS NOT NULL
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = 'public.samples'::regclass AND tgname = 'trg_samples_failed_qc_is_final' AND NOT tgisinternal)
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_trigger WHERE tgrelid = 'public.sample_qc_correction_decisions'::regclass AND tgname = 'trg_qc_decision_two_person' AND NOT tgisinternal)
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name IN ('sample_qc_correction_requests', 'sample_qc_correction_decisions') AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth') AND privilege_type IN ('UPDATE', 'DELETE', 'TRUNCATE'))
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename IN ('sample_qc_correction_requests', 'sample_qc_correction_decisions') AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 2

CREATE TABLE sample_qc_correction_requests (
    org_id                UUID        NOT NULL,
    request_id            UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    sample_id             UUID        NOT NULL,
    -- the failed verdict being corrected, frozen when the request is made
    original_qc_status    TEXT        NOT NULL CHECK (original_qc_status = 'failed'),
    original_qc_reason    TEXT,
    original_recorded_by  UUID,
    original_recorded_at  TIMESTAMPTZ,
    proposed_qc_status    TEXT        NOT NULL CHECK (proposed_qc_status = 'passed'),
    reason                TEXT        NOT NULL CHECK (btrim(reason) <> '' AND char_length(reason) <= 2000),
    requested_by          UUID        NOT NULL,
    requested_at          TIMESTAMPTZ NOT NULL,

    CONSTRAINT sample_qc_correction_requests_org_unique UNIQUE (org_id, request_id),
    CONSTRAINT sample_qc_correction_requests_sample_fk FOREIGN KEY (org_id, sample_id) REFERENCES samples (org_id, sample_id),
    CONSTRAINT sample_qc_correction_requests_user_fk FOREIGN KEY (org_id, requested_by) REFERENCES users (org_id, user_id)
);
CREATE INDEX sample_qc_correction_requests_by_sample ON sample_qc_correction_requests (org_id, sample_id, requested_at);

CREATE TABLE sample_qc_correction_decisions (
    org_id       UUID        NOT NULL,
    decision_id  UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    request_id   UUID        NOT NULL,
    decision     TEXT        NOT NULL CHECK (decision IN ('approved', 'rejected')),
    reason       TEXT        NOT NULL CHECK (btrim(reason) <> '' AND char_length(reason) <= 2000),
    decided_by   UUID        NOT NULL,
    decided_at   TIMESTAMPTZ NOT NULL,

    CONSTRAINT sample_qc_correction_decisions_org_unique UNIQUE (org_id, decision_id),
    CONSTRAINT sample_qc_correction_decisions_one_per_request UNIQUE (request_id),
    CONSTRAINT sample_qc_correction_decisions_request_fk FOREIGN KEY (org_id, request_id) REFERENCES sample_qc_correction_requests (org_id, request_id),
    CONSTRAINT sample_qc_correction_decisions_user_fk FOREIGN KEY (org_id, decided_by) REFERENCES users (org_id, user_id)
);

-- the second person is a different person: not the requester and not the person who recorded the failure
CREATE FUNCTION public.qc_decision_two_person() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    r public.sample_qc_correction_requests%ROWTYPE;
BEGIN
    SELECT * INTO r FROM public.sample_qc_correction_requests WHERE org_id = NEW.org_id AND request_id = NEW.request_id;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'qc correction decision: no such request' USING ERRCODE = '23503';
    END IF;
    IF NEW.decided_by = r.requested_by OR (r.original_recorded_by IS NOT NULL AND NEW.decided_by = r.original_recorded_by) THEN
        RAISE EXCEPTION 'qc correction decision: the decider must be a different person from the requester and from the person who recorded the failed result' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER trg_qc_decision_two_person BEFORE INSERT ON sample_qc_correction_decisions FOR EACH ROW EXECUTE FUNCTION public.qc_decision_two_person();

-- a failed verdict is final; the one exception is applying a correction that a second person approved (the application names the request in a
-- transaction-local setting, and the trigger checks it against the approved decision, so naming a request does nothing by itself)
CREATE FUNCTION public.samples_failed_qc_is_final() RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_request TEXT := pg_catalog.current_setting('geper.qc_correction_request', true);
BEGIN
    IF OLD.qc_status = 'failed'
       AND (NEW.qc_status IS DISTINCT FROM OLD.qc_status OR NEW.qc_reason IS DISTINCT FROM OLD.qc_reason
            OR NEW.qc_recorded_by IS DISTINCT FROM OLD.qc_recorded_by OR NEW.qc_recorded_at IS DISTINCT FROM OLD.qc_recorded_at) THEN
        IF v_request IS NULL OR v_request = '' OR NOT EXISTS (
               SELECT 1
                 FROM public.sample_qc_correction_requests q
                 JOIN public.sample_qc_correction_decisions d ON d.org_id = q.org_id AND d.request_id = q.request_id
                WHERE q.request_id::text = v_request AND q.org_id = OLD.org_id AND q.sample_id = OLD.sample_id
                  AND d.decision = 'approved' AND NEW.qc_status = q.proposed_qc_status
           ) THEN
            RAISE EXCEPTION 'a failed QC result is final: it can only be corrected through an approved correction request (sample %)', OLD.sample_id USING ERRCODE = '23514';
        END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER trg_samples_failed_qc_is_final BEFORE UPDATE ON samples FOR EACH ROW EXECUTE FUNCTION public.samples_failed_qc_is_final();

REVOKE ALL ON sample_qc_correction_requests, sample_qc_correction_decisions FROM PUBLIC;
GRANT SELECT, INSERT ON sample_qc_correction_requests, sample_qc_correction_decisions TO clinical_web, clinical_worker;
GRANT SELECT ON sample_qc_correction_requests, sample_qc_correction_decisions TO clinical_retention;

ALTER TABLE sample_qc_correction_requests  ENABLE ROW LEVEL SECURITY;
ALTER TABLE sample_qc_correction_decisions ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON sample_qc_correction_requests FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound ON sample_qc_correction_decisions FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON sample_qc_correction_requests FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY auth_all ON sample_qc_correction_decisions FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON sample_qc_correction_requests FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound_retention ON sample_qc_correction_decisions FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
