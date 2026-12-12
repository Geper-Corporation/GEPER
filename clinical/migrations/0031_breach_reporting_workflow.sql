-- clinical/migrations/0031_breach_reporting_workflow.sql
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
-- INDIA READINESS, breach operations: record an incident, prepare and approve the reports, and RECORD (never send) their submission and
-- acknowledgement (docs/india_readiness/10_BREACH_RESPONSE_RUNBOOK.md; scripts/compliance/breach_clock.py, breach_notices.py).
--
-- WHAT THIS IS. A ledger. A person declares an incident (with the moment the organisation became aware, which starts the clocks), attaches
-- evidence by hash, records which patients are affected (the output of `python -m scripts.compliance.breach_impact`), prepares a report
-- (CERT-In, DPDP Board initial, DPDP Board detailed, or the notice to affected people), a DIFFERENT person approves it, and a person records
-- that it was submitted outside the system, and later that it was acknowledged. Every step carries who and when. Nothing is transmitted by
-- this system, and nothing here decides that an event is a reportable incident.
--
-- ROLLBACK: clinical/migrations_rollback/0031_breach_reporting_workflow.rollback.sql.
--
-- MIGRATION-ASSERT: to_regclass('breach_incidents') IS NOT NULL AND to_regclass('breach_evidence') IS NOT NULL AND to_regclass('breach_reports') IS NOT NULL
-- MIGRATION-ASSERT: to_regclass('breach_report_events') IS NOT NULL AND to_regclass('breach_affected_persons') IS NOT NULL AND to_regclass('breach_notice_deliveries') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name IN ('breach_incidents', 'breach_evidence', 'breach_reports', 'breach_report_events', 'breach_affected_persons', 'breach_notice_deliveries') AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth', 'clinical_platform') AND privilege_type IN ('UPDATE', 'DELETE', 'TRUNCATE'))
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename LIKE 'breach\_%' AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 6

CREATE TABLE breach_incidents (
    org_id         UUID        NOT NULL,
    incident_id    UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    title          TEXT        NOT NULL CHECK (btrim(title) <> '' AND char_length(title) <= 200),
    summary        TEXT        NOT NULL CHECK (btrim(summary) <> '' AND char_length(summary) <= 4000),
    incident_type  TEXT        NOT NULL CHECK (btrim(incident_type) <> '' AND char_length(incident_type) <= 200),
    occurred_at    TIMESTAMPTZ,
    aware_at       TIMESTAMPTZ NOT NULL,
    declared_by    UUID        NOT NULL,
    declared_at    TIMESTAMPTZ NOT NULL,

    CONSTRAINT breach_incidents_org_unique UNIQUE (org_id, incident_id),
    CONSTRAINT breach_incidents_user_fk FOREIGN KEY (org_id, declared_by) REFERENCES users (org_id, user_id)
);
CREATE INDEX breach_incidents_by_aware ON breach_incidents (org_id, aware_at DESC);

CREATE TABLE breach_evidence (
    org_id       UUID        NOT NULL,
    evidence_id  UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    incident_id  UUID        NOT NULL,
    description  TEXT        NOT NULL CHECK (btrim(description) <> '' AND char_length(description) <= 1000),
    sha256       TEXT        NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    location_ref TEXT        NOT NULL CHECK (btrim(location_ref) <> '' AND char_length(location_ref) <= 500),
    recorded_by  UUID        NOT NULL,
    recorded_at  TIMESTAMPTZ NOT NULL,

    CONSTRAINT breach_evidence_incident_fk FOREIGN KEY (org_id, incident_id) REFERENCES breach_incidents (org_id, incident_id),
    CONSTRAINT breach_evidence_user_fk FOREIGN KEY (org_id, recorded_by) REFERENCES users (org_id, user_id)
);
CREATE INDEX breach_evidence_by_incident ON breach_evidence (org_id, incident_id, recorded_at);

-- A prepared report. The content is frozen with its hash: what was approved is what was recorded as submitted.
CREATE TABLE breach_reports (
    org_id         UUID        NOT NULL,
    report_id      UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    incident_id    UUID        NOT NULL,
    regime         TEXT        NOT NULL CHECK (regime IN ('cert_in', 'dpdp_board_initial', 'dpdp_board_detailed', 'dpdp_principal_notice')),
    content        JSONB       NOT NULL,
    content_sha256 TEXT        NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    due_at         TIMESTAMPTZ,
    due_basis      TEXT        NOT NULL CHECK (btrim(due_basis) <> '' AND char_length(due_basis) <= 500),
    in_force       BOOLEAN     NOT NULL,
    prepared_by    UUID        NOT NULL,
    prepared_at    TIMESTAMPTZ NOT NULL,

    CONSTRAINT breach_reports_org_unique UNIQUE (org_id, report_id),
    CONSTRAINT breach_reports_incident_fk FOREIGN KEY (org_id, incident_id) REFERENCES breach_incidents (org_id, incident_id),
    CONSTRAINT breach_reports_user_fk FOREIGN KEY (org_id, prepared_by) REFERENCES users (org_id, user_id)
);
CREATE INDEX breach_reports_by_incident ON breach_reports (org_id, incident_id, prepared_at);

-- approved / submitted / acknowledged / rejected, each recorded by a person. `reference` is whatever the receiving body gave (a CERT-In
-- ticket number, a Board acknowledgement number); it is a record of what a human typed, not something the system received.
CREATE TABLE breach_report_events (
    org_id       UUID        NOT NULL,
    event_id     UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    report_id    UUID        NOT NULL,
    event        TEXT        NOT NULL CHECK (event IN ('approved', 'rejected', 'submitted', 'acknowledged')),
    actor_id     UUID        NOT NULL,
    recorded_at  TIMESTAMPTZ NOT NULL,
    happened_at  TIMESTAMPTZ NOT NULL,
    reference    TEXT        CHECK (reference IS NULL OR (btrim(reference) <> '' AND char_length(reference) <= 200)),
    note         TEXT        NOT NULL CHECK (btrim(note) <> '' AND char_length(note) <= 2000),

    CONSTRAINT breach_report_events_report_fk FOREIGN KEY (org_id, report_id) REFERENCES breach_reports (org_id, report_id),
    CONSTRAINT breach_report_events_actor_fk FOREIGN KEY (org_id, actor_id) REFERENCES users (org_id, user_id),
    -- an acknowledgement is meaningless without the receiving body's reference
    CONSTRAINT breach_report_events_ack_has_reference CHECK (event <> 'acknowledged' OR reference IS NOT NULL)
);
-- each step happens at most once per report (a rejected draft is superseded by preparing a new report)
CREATE UNIQUE INDEX breach_report_events_once ON breach_report_events (org_id, report_id, event) WHERE event IN ('approved', 'rejected', 'submitted', 'acknowledged');
CREATE INDEX breach_report_events_by_report ON breach_report_events (org_id, report_id, recorded_at);

CREATE TABLE breach_affected_persons (
    org_id       UUID        NOT NULL,
    incident_id  UUID        NOT NULL,
    patient_id   UUID        NOT NULL,
    basis        TEXT        NOT NULL CHECK (basis IN ('confirmed', 'possible')),
    recorded_by  UUID        NOT NULL,
    recorded_at  TIMESTAMPTZ NOT NULL,

    PRIMARY KEY (org_id, incident_id, patient_id),
    CONSTRAINT breach_affected_persons_incident_fk FOREIGN KEY (org_id, incident_id) REFERENCES breach_incidents (org_id, incident_id),
    CONSTRAINT breach_affected_persons_patient_fk FOREIGN KEY (patient_id, org_id) REFERENCES patients (patient_id, org_id),
    CONSTRAINT breach_affected_persons_user_fk FOREIGN KEY (org_id, recorded_by) REFERENCES users (org_id, user_id)
);

-- A person records that the (approved) notice reached, or could not reach, one affected patient. Attempts accumulate; one 'delivered' per patient.
CREATE TABLE breach_notice_deliveries (
    org_id       UUID        NOT NULL,
    delivery_id  UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    incident_id  UUID        NOT NULL,
    patient_id   UUID        NOT NULL,
    report_id    UUID        NOT NULL,
    outcome      TEXT        NOT NULL CHECK (outcome IN ('delivered', 'could_not_deliver')),
    channel      TEXT        NOT NULL CHECK (btrim(channel) <> '' AND char_length(channel) <= 100),
    recorded_by  UUID        NOT NULL,
    recorded_at  TIMESTAMPTZ NOT NULL,
    note         TEXT        CHECK (note IS NULL OR char_length(note) <= 1000),

    CONSTRAINT breach_notice_deliveries_affected_fk FOREIGN KEY (org_id, incident_id, patient_id) REFERENCES breach_affected_persons (org_id, incident_id, patient_id),
    CONSTRAINT breach_notice_deliveries_report_fk FOREIGN KEY (org_id, report_id) REFERENCES breach_reports (org_id, report_id),
    CONSTRAINT breach_notice_deliveries_user_fk FOREIGN KEY (org_id, recorded_by) REFERENCES users (org_id, user_id)
);
CREATE UNIQUE INDEX breach_notice_delivered_once ON breach_notice_deliveries (org_id, incident_id, patient_id) WHERE outcome = 'delivered';

REVOKE ALL ON breach_incidents, breach_evidence, breach_reports, breach_report_events, breach_affected_persons, breach_notice_deliveries FROM PUBLIC;
GRANT SELECT, INSERT ON breach_incidents, breach_evidence, breach_reports, breach_report_events, breach_affected_persons, breach_notice_deliveries TO clinical_web, clinical_worker;
GRANT SELECT ON breach_incidents, breach_evidence, breach_reports, breach_report_events, breach_affected_persons, breach_notice_deliveries TO clinical_retention;

ALTER TABLE breach_incidents          ENABLE ROW LEVEL SECURITY;
ALTER TABLE breach_evidence           ENABLE ROW LEVEL SECURITY;
ALTER TABLE breach_reports            ENABLE ROW LEVEL SECURITY;
ALTER TABLE breach_report_events      ENABLE ROW LEVEL SECURITY;
ALTER TABLE breach_affected_persons   ENABLE ROW LEVEL SECURITY;
ALTER TABLE breach_notice_deliveries  ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON breach_incidents FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound ON breach_evidence FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound ON breach_reports FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound ON breach_report_events FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound ON breach_affected_persons FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound ON breach_notice_deliveries FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON breach_incidents FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY auth_all ON breach_evidence FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY auth_all ON breach_reports FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY auth_all ON breach_report_events FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY auth_all ON breach_affected_persons FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY auth_all ON breach_notice_deliveries FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON breach_incidents FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound_retention ON breach_evidence FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound_retention ON breach_reports FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound_retention ON breach_report_events FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound_retention ON breach_affected_persons FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound_retention ON breach_notice_deliveries FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
