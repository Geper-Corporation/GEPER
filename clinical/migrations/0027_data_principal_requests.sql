-- clinical/migrations/0027_data_principal_requests.sql
-- ─────────────────────────────────────────────────────────────────────
-- INDIA READINESS, DPDP gap closure (docs/india_readiness/06_DPDP_GAP_CLOSURE.md, gaps G-2, G-4, G-5).
--
-- WHAT. A tracked record of every request a Data Principal (the patient) makes about their personal data: a grievance (DPDP Act s.13),
-- a request for correction or erasure (s.12), a request to withdraw consent (s.6(4)), a nomination (s.14), access (s.11) or other.
-- Each request is due within 90 days of submission (DPDP Rules 2025, Rule 14(3), the outer limit the Rules give for grievances;
-- applied to every request kind here until Legal sets shorter ones).
--
-- WHAT IT DOES NOT DO. It does not erase, correct or withdraw anything by itself. Those acts stay with the existing, separately
-- controlled paths (withdraw_consent, the retention purge, amendments), because erasure conflicts with NABL 112A record retention and
-- needs a Legal ruling (gap G-4). This table makes the request, its clock and its outcome auditable.
--
-- SHAPE. `data_principal_requests` is the immutable submission; `data_principal_request_events` is an append-only history of status
-- changes (acknowledged, resolved, rejected). Neither table can be updated or deleted by an application role, so the history is the
-- record. The current status is derived from the latest event.
--
-- ROLES. Post-cutover request role `clinical_web` and background role `clinical_worker` read and insert both tables, bound to their
-- organisation by the tenant policy (the two hold identical table privileges, as on every other table); `clinical_retention` reads;
-- `clinical_auth` holds no grant but carries the `auth_all` policy every organisation-scoped table carries. No role may UPDATE or DELETE.
--
-- ROLLBACK: clinical/migrations_rollback/0027_data_principal_requests.rollback.sql.
--
-- MIGRATION-ASSERT: to_regclass('data_principal_requests') IS NOT NULL
-- MIGRATION-ASSERT: to_regclass('data_principal_request_events') IS NOT NULL
-- MIGRATION-ASSERT: NOT has_table_privilege('clinical_web', 'data_principal_requests', 'UPDATE') AND NOT has_table_privilege('clinical_web', 'data_principal_requests', 'DELETE')
-- MIGRATION-ASSERT: NOT has_table_privilege('clinical_web', 'data_principal_request_events', 'UPDATE') AND NOT has_table_privilege('clinical_web', 'data_principal_request_events', 'DELETE')
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename IN ('data_principal_requests', 'data_principal_request_events') AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 2
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename IN ('data_principal_requests', 'data_principal_request_events') AND policyname = 'auth_all' AND 'clinical_auth' = ANY (roles)) = 2

CREATE TABLE data_principal_requests (
    org_id             UUID        NOT NULL,
    request_id         UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    patient_id         UUID        NOT NULL,
    kind               TEXT        NOT NULL CHECK (kind IN ('grievance', 'access', 'correction', 'erasure', 'consent_withdrawal', 'nomination', 'other')),
    channel            TEXT        NOT NULL CHECK (channel IN ('portal', 'staff')),
    details            TEXT        NOT NULL CHECK (btrim(details) <> '' AND char_length(details) <= 4000),
    submitted_at       TIMESTAMPTZ NOT NULL,
    submitted_by_user  UUID,
    due_by             TIMESTAMPTZ NOT NULL,

    CONSTRAINT data_principal_requests_channel_actor CHECK ((channel = 'staff') = (submitted_by_user IS NOT NULL)),
    CONSTRAINT data_principal_requests_due_within_90_days CHECK (due_by > submitted_at AND due_by <= submitted_at + INTERVAL '90 days'),
    CONSTRAINT data_principal_requests_patient_fk FOREIGN KEY (patient_id, org_id) REFERENCES patients (patient_id, org_id),
    CONSTRAINT data_principal_requests_staff_fk FOREIGN KEY (org_id, submitted_by_user) REFERENCES users (org_id, user_id),
    CONSTRAINT data_principal_requests_org_unique UNIQUE (org_id, request_id)
);
CREATE INDEX data_principal_requests_by_patient ON data_principal_requests (org_id, patient_id, submitted_at);
CREATE INDEX data_principal_requests_by_due ON data_principal_requests (org_id, due_by);

CREATE TABLE data_principal_request_events (
    org_id       UUID        NOT NULL,
    event_id     UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    request_id   UUID        NOT NULL,
    event        TEXT        NOT NULL CHECK (event IN ('acknowledged', 'resolved', 'rejected')),
    actor_id     UUID        NOT NULL,
    recorded_at  TIMESTAMPTZ NOT NULL,
    note         TEXT        NOT NULL CHECK (btrim(note) <> '' AND char_length(note) <= 4000),

    CONSTRAINT data_principal_request_events_request_fk FOREIGN KEY (org_id, request_id) REFERENCES data_principal_requests (org_id, request_id),
    CONSTRAINT data_principal_request_events_actor_fk FOREIGN KEY (org_id, actor_id) REFERENCES users (org_id, user_id)
);
-- a request is closed at most once
CREATE UNIQUE INDEX data_principal_request_closed_once ON data_principal_request_events (org_id, request_id) WHERE event IN ('resolved', 'rejected');
CREATE INDEX data_principal_request_events_by_request ON data_principal_request_events (org_id, request_id, recorded_at);

REVOKE ALL ON data_principal_requests, data_principal_request_events FROM PUBLIC;
GRANT SELECT, INSERT ON data_principal_requests, data_principal_request_events TO clinical_web, clinical_worker;
GRANT SELECT ON data_principal_requests, data_principal_request_events TO clinical_retention;

ALTER TABLE data_principal_requests       ENABLE ROW LEVEL SECURITY;
ALTER TABLE data_principal_request_events ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON data_principal_requests FOR ALL TO clinical_web, clinical_worker
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound ON data_principal_request_events FOR ALL TO clinical_web, clinical_worker
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON data_principal_requests FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY auth_all ON data_principal_request_events FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON data_principal_requests FOR ALL TO clinical_retention
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY tenant_bound_retention ON data_principal_request_events FOR ALL TO clinical_retention
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
