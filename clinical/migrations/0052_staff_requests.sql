-- clinical/migrations/0052_staff_requests.sql
--
-- ASK AN ADMINISTRATOR. Only a hospital's Administrator can raise a support ticket with GEPER (migration 0049). Every other member of staff
-- (an interpreter, a lab technician, an orderer, an approver, an auditor, legal) had no way, inside the product, to reach the Administrator
-- of their own hospital. Two tables give them one, organisation-scoped like every other table:
--   * `staff_requests`          one row per request a member of staff sends to their hospital's Administrators: subject, category, the
--                               text, its status, who sent it and, when an Administrator handed it on to GEPER, the support ticket it became;
--   * `staff_request_messages`  the thread: replies from either side and every status change, with who and when.
--
-- WHO SEES WHAT is the application's rule (DataAccess): a member of staff reads only the requests they sent; an Administrator reads every
-- request of their organisation. The database holds both sides to the organisation (row-level security, the three usual policies); no row is
-- ever deleted, and a request's text is never changed after it was sent (only its status columns and the link to a support ticket).
--
-- THE PLATFORM SIDE (`clinical_platform`) holds NO privilege on either table: GEPER never reads a hospital's internal requests. When an
-- Administrator hands a request on, GEPER sees only the support ticket the Administrator wrote (0049), never the request.
--
-- PATIENT DATA. Requests are not meant to hold patient data; the API shows the same warning as a support ticket. The audit rows never carry a
-- subject, body or reply.
--
-- ROLLBACK: clinical/migrations_rollback/0052_staff_requests.rollback.sql (refuses while any request exists).
--
-- MIGRATION-ASSERT: to_regclass('staff_requests') IS NOT NULL AND to_regclass('staff_request_messages') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name IN ('staff_requests', 'staff_request_messages') AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth', 'clinical_platform') AND privilege_type IN ('DELETE', 'TRUNCATE'))
-- MIGRATION-ASSERT: has_table_privilege('clinical_web', 'staff_requests', 'INSERT') AND has_table_privilege('clinical_web', 'staff_request_messages', 'INSERT')
-- MIGRATION-ASSERT: has_column_privilege('clinical_web', 'staff_requests', 'status', 'UPDATE') AND has_column_privilege('clinical_web', 'staff_requests', 'support_ticket_id', 'UPDATE') AND NOT has_column_privilege('clinical_web', 'staff_requests', 'body', 'UPDATE') AND NOT has_column_privilege('clinical_web', 'staff_requests', 'created_by', 'UPDATE')
-- MIGRATION-ASSERT: NOT has_any_column_privilege('clinical_platform', 'staff_requests', 'SELECT') AND NOT has_any_column_privilege('clinical_platform', 'staff_request_messages', 'SELECT')
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename IN ('staff_requests', 'staff_request_messages') AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 2

CREATE TABLE staff_requests (
    org_id             UUID        NOT NULL,
    request_id         UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    subject            TEXT        NOT NULL CHECK (btrim(subject) <> '' AND char_length(subject) <= 200),
    category           TEXT        NOT NULL CHECK (category IN ('access', 'how_to', 'problem', 'change', 'other')),
    body               TEXT        NOT NULL CHECK (btrim(body) <> '' AND char_length(body) <= 5000),
    -- open: waiting on an Administrator; answered: an Administrator replied and waits on the sender; resolved: done (either side may reopen
    -- it with a reply)
    status             TEXT        NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'answered', 'resolved')),
    created_by         UUID        NOT NULL,
    -- the sender's name as it was when they sent it
    created_by_name    TEXT        CHECK (char_length(created_by_name) <= 200),
    created_at         TIMESTAMPTZ NOT NULL,
    updated_at         TIMESTAMPTZ NOT NULL,
    status_changed_at  TIMESTAMPTZ NOT NULL,
    -- the GEPER support ticket an Administrator raised from this request, and when (once, never undone)
    support_ticket_id  UUID,
    escalated_at       TIMESTAMPTZ,

    CONSTRAINT staff_requests_org_unique UNIQUE (org_id, request_id),
    CONSTRAINT staff_requests_created_by_fk FOREIGN KEY (org_id, created_by) REFERENCES users (org_id, user_id),
    CONSTRAINT staff_requests_ticket_fk FOREIGN KEY (org_id, support_ticket_id) REFERENCES support_tickets (org_id, ticket_id),
    CONSTRAINT staff_requests_escalation_whole CHECK ((support_ticket_id IS NULL) = (escalated_at IS NULL))
);

CREATE INDEX staff_requests_by_org ON staff_requests (org_id, updated_at DESC);
CREATE INDEX staff_requests_by_sender ON staff_requests (org_id, created_by, updated_at DESC);

CREATE TABLE staff_request_messages (
    org_id           UUID        NOT NULL,
    message_id       UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    request_id       UUID        NOT NULL,
    kind             TEXT        NOT NULL CHECK (kind IN ('reply', 'status_change')),
    body             TEXT        CHECK (btrim(body) <> '' AND char_length(body) <= 5000),
    from_status      TEXT        CHECK (from_status IN ('open', 'answered', 'resolved')),
    to_status        TEXT        CHECK (to_status IN ('open', 'answered', 'resolved')),
    -- 'administrator' when an Administrator wrote it on the organisation's behalf, 'sender' when the member of staff who sent the request did
    author_side      TEXT        NOT NULL CHECK (author_side IN ('sender', 'administrator')),
    author_user_id   UUID        NOT NULL,
    author_name      TEXT        CHECK (char_length(author_name) <= 200),
    created_at       TIMESTAMPTZ NOT NULL,

    CONSTRAINT staff_request_messages_request_fk FOREIGN KEY (org_id, request_id) REFERENCES staff_requests (org_id, request_id),
    CONSTRAINT staff_request_messages_author_fk FOREIGN KEY (org_id, author_user_id) REFERENCES users (org_id, user_id),
    CONSTRAINT staff_request_messages_kind_whole CHECK (
        (kind = 'reply' AND body IS NOT NULL AND from_status IS NULL AND to_status IS NULL)
        OR (kind = 'status_change' AND body IS NULL AND from_status IS NOT NULL AND to_status IS NOT NULL AND from_status <> to_status))
);

CREATE INDEX staff_request_messages_by_request ON staff_request_messages (org_id, request_id, created_at);

REVOKE ALL ON staff_requests FROM PUBLIC;
REVOKE ALL ON staff_request_messages FROM PUBLIC;
GRANT SELECT, INSERT ON staff_requests TO clinical_web, clinical_worker;
GRANT UPDATE (status, updated_at, status_changed_at, support_ticket_id, escalated_at) ON staff_requests TO clinical_web, clinical_worker;
GRANT SELECT, INSERT ON staff_request_messages TO clinical_web, clinical_worker;
GRANT SELECT ON staff_requests TO clinical_retention;
GRANT SELECT ON staff_request_messages TO clinical_retention;

ALTER TABLE staff_requests ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON staff_requests FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON staff_requests FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON staff_requests FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
ALTER TABLE staff_request_messages ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON staff_request_messages FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON staff_request_messages FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON staff_request_messages FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
