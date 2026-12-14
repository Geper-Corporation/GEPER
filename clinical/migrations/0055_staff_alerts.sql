-- clinical/migrations/0055_staff_alerts.sql
--
-- STAFF ALERTS. Three moments in a hospital's work needed somebody to keep checking a screen: a sample's analysis by the Bij AI service
-- FAILED, a report is READY for sign-off, and a NEW ORDER was placed for the laboratory. One table tells the right people instead:
--   * `staff_alerts`  one row per alert per person: which of the three it is, what it is about (the analysis request, the report or the
--                     order, by id only), when it was raised and when that person marked it read.
--
-- WHO GETS WHICH (the application's rule, clinical/staff_alerts.py): a failed analysis goes to the organisation's Lab technicians and to
-- whoever asked for the analysis; a report ready for sign-off goes to its Approvers (never to the Interpreter who submitted it); a new order
-- goes to its Lab technicians. Each person reads and marks only their own alerts; the database holds every row to the organisation
-- (row-level security, the three usual policies).
--
-- ONE ALERT PER EVENT. `occurrence` counts how many times the same thing happened to the same subject (a report returned to its
-- Interpreter and submitted again is ready a second time); the unique key turns a retried act into no second alert.
--
-- NO PATIENT DATA. An alert holds a kind, a subject id and times: never a patient's name, an order's clinical indication or a result. The
-- screen that opens the subject applies its own role rules. The platform side (`clinical_platform`) holds NO privilege on the table.
--
-- No row is ever deleted by the application; only `read_at` changes (the request and background roles hold the same rights, as on
-- every other table; only the request role's routes mark an alert read).
--
-- ROLLBACK: clinical/migrations_rollback/0055_staff_alerts.rollback.sql.
--
-- MIGRATION-ASSERT: to_regclass('staff_alerts') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name = 'staff_alerts' AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth', 'clinical_platform') AND privilege_type IN ('DELETE', 'TRUNCATE'))
-- MIGRATION-ASSERT: has_table_privilege('clinical_web', 'staff_alerts', 'INSERT') AND has_table_privilege('clinical_worker', 'staff_alerts', 'INSERT')
-- MIGRATION-ASSERT: has_column_privilege('clinical_web', 'staff_alerts', 'read_at', 'UPDATE') AND NOT has_column_privilege('clinical_web', 'staff_alerts', 'recipient_user_id', 'UPDATE') AND NOT has_column_privilege('clinical_web', 'staff_alerts', 'kind', 'UPDATE')
-- MIGRATION-ASSERT: NOT has_any_column_privilege('clinical_platform', 'staff_alerts', 'SELECT')
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename = 'staff_alerts' AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 1

CREATE TABLE staff_alerts (
    org_id             UUID        NOT NULL,
    alert_id           UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    recipient_user_id  UUID        NOT NULL,
    kind               TEXT        NOT NULL CHECK (kind IN ('analysis_failed', 'report_ready', 'new_order')),
    -- what the alert is about, by id only: an analysis request (0046), a report or an order
    subject_type       TEXT        NOT NULL CHECK (subject_type IN ('analysis_request', 'report', 'order')),
    subject_id         UUID        NOT NULL,
    -- the order the subject belongs to, when there is one, so the screen can open it
    order_id           UUID,
    occurrence         INTEGER     NOT NULL DEFAULT 1 CHECK (occurrence BETWEEN 1 AND 1000),
    created_at         TIMESTAMPTZ NOT NULL,
    read_at            TIMESTAMPTZ,

    CONSTRAINT staff_alerts_org_unique UNIQUE (org_id, alert_id),
    CONSTRAINT staff_alerts_once UNIQUE (org_id, recipient_user_id, kind, subject_id, occurrence),
    CONSTRAINT staff_alerts_recipient_fk FOREIGN KEY (org_id, recipient_user_id) REFERENCES users (org_id, user_id),
    CONSTRAINT staff_alerts_kind_subject CHECK (
        (kind = 'analysis_failed' AND subject_type = 'analysis_request')
        OR (kind = 'report_ready' AND subject_type = 'report')
        OR (kind = 'new_order' AND subject_type = 'order'))
);

CREATE INDEX staff_alerts_by_recipient ON staff_alerts (org_id, recipient_user_id, created_at DESC);

REVOKE ALL ON staff_alerts FROM PUBLIC;
GRANT SELECT, INSERT ON staff_alerts TO clinical_web, clinical_worker;
GRANT UPDATE (read_at) ON staff_alerts TO clinical_web, clinical_worker;
GRANT SELECT ON staff_alerts TO clinical_retention;

ALTER TABLE staff_alerts ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON staff_alerts FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON staff_alerts FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON staff_alerts FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
