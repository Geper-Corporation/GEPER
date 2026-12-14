-- clinical/migrations/0049_support_tickets.sql
--
-- GEPER SUPPORT TICKETS. A hospital's Administrator raises a ticket with GEPER when something is wrong (`/admin/support/*` on the tenant
-- staff API), and GEPER's own staff, the platform operators, work it from the platform plane
-- (`/platform/support/*`, clinical/platform_app.py). Three tables, all organisation-scoped like every other table:
--   * `support_tickets`             one row per ticket: subject, category, priority, description, status, who raised it, the GEPER assignee;
--   * `support_ticket_messages`     the thread: replies from either side and every status change, with who and when;
--   * `support_ticket_attachments`  at most ONE small attachment per ticket (a screenshot or a log, 2 MB at most), kept in the database so
--                                   the offline on-site install needs no object store.
--
-- THE HOSPITAL SIDE (`clinical_web`, `clinical_worker`) reads and inserts its own organisation's rows (row-level security, the three usual
-- policies) and may change only a ticket's status columns; no row is ever deleted. Which status a hospital may set (close, reopen within a
-- window) is the application's rule (clinical/support_tickets.py, DataAccess).
--
-- THE PLATFORM SIDE (`clinical_platform`) holds NO privilege on any of the three tables (asserted below) and none on any clinical table. It
-- reaches tickets only through the `platform_support_*` SECURITY DEFINER functions, each of which requires the bound, active operator
-- (`_platform_operator()`), touches the three support tables and the organisation's name only, and writes its own audit row
-- (`_platform_audit`, actor_role 'PlatformOperator') with no ticket text in it. Working a ticket gives an operator no access to any patient,
-- order, sample or report.
--
-- SUPPORT ACCESS (`support_access_grants`). GEPER support has NO standing view of any hospital. When a ticket needs it, the hospital's
-- Administrator presses "Allow support access" on THAT ticket: one grant, for a few hours (the application's setting, 1 to 24 hours), which the
-- Administrator can end at any time and which ends by itself when it expires or the ticket is closed. While a grant is live, any active operator
-- can READ three things of that one hospital through `platform_support_access_*`: its settings (the organisation's profile), its staff accounts
-- (name, email, roles, disabled, locked, MFA enrolled; never a password, TOTP secret or code) and its error log (the audit rows whose outcome
-- is not `success`: when, which action, which kind of record, the outcome and the actor's role; never the record's id, the details or the
-- address). Nothing else: no function here reads a patient, order, sample, report, consent or interpretation table, and the platform role holds
-- no privilege on any of them, grant or no grant. Every read writes an audit row in the hospital's trail naming the ticket, the grant and the
-- operator; the grant and its end are audited on the hospital side (DataAccess).
--
-- PATIENT DATA. Tickets are not meant to hold patient data; the API shows a warning and the description is free text the database does not
-- inspect. The audit rows never carry a subject, description, reply or file name.
--
-- ROLLBACK: clinical/migrations_rollback/0049_support_tickets.rollback.sql (refuses while any ticket or grant exists).
--
-- MIGRATION-ASSERT: to_regclass('support_tickets') IS NOT NULL AND to_regclass('support_ticket_messages') IS NOT NULL AND to_regclass('support_ticket_attachments') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name IN ('support_tickets', 'support_ticket_messages', 'support_ticket_attachments') AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth', 'clinical_platform') AND privilege_type IN ('DELETE', 'TRUNCATE'))
-- MIGRATION-ASSERT: has_table_privilege('clinical_web', 'support_tickets', 'INSERT') AND has_table_privilege('clinical_web', 'support_ticket_messages', 'INSERT') AND has_table_privilege('clinical_web', 'support_ticket_attachments', 'INSERT')
-- MIGRATION-ASSERT: has_column_privilege('clinical_web', 'support_tickets', 'status', 'UPDATE') AND NOT has_column_privilege('clinical_web', 'support_tickets', 'assigned_operator_id', 'UPDATE') AND NOT has_column_privilege('clinical_web', 'support_tickets', 'description', 'UPDATE')
-- MIGRATION-ASSERT: NOT has_any_column_privilege('clinical_platform', 'support_tickets', 'SELECT') AND NOT has_any_column_privilege('clinical_platform', 'support_ticket_messages', 'SELECT') AND NOT has_any_column_privilege('clinical_platform', 'support_ticket_attachments', 'SELECT')
-- MIGRATION-ASSERT: has_function_privilege('clinical_platform', 'platform_support_reply(uuid,text)', 'EXECUTE') AND NOT has_function_privilege('clinical_web', 'platform_support_reply(uuid,text)', 'EXECUTE')
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename IN ('support_tickets', 'support_ticket_messages', 'support_ticket_attachments') AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 3
-- MIGRATION-ASSERT: to_regclass('support_access_grants') IS NOT NULL AND NOT has_any_column_privilege('clinical_platform', 'support_access_grants', 'SELECT') AND has_table_privilege('clinical_web', 'support_access_grants', 'INSERT') AND NOT has_table_privilege('clinical_web', 'support_access_grants', 'DELETE') AND has_column_privilege('clinical_web', 'support_access_grants', 'ended_at', 'UPDATE') AND NOT has_column_privilege('clinical_web', 'support_access_grants', 'expires_at', 'UPDATE')
-- MIGRATION-ASSERT: NOT has_table_privilege('clinical_platform', 'patients', 'SELECT') AND NOT has_table_privilege('clinical_platform', 'reports', 'SELECT') AND NOT has_table_privilege('clinical_platform', 'samples', 'SELECT') AND NOT has_table_privilege('clinical_platform', 'users', 'SELECT') AND NOT has_table_privilege('clinical_platform', 'audit_log', 'SELECT')

CREATE TABLE support_tickets (
    org_id                UUID        NOT NULL,
    ticket_id             UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    subject               TEXT        NOT NULL CHECK (btrim(subject) <> '' AND char_length(subject) <= 200),
    category              TEXT        NOT NULL CHECK (category IN ('sign_in_or_access', 'reports', 'lab_or_samples', 'analysis', 'integration', 'performance', 'other')),
    priority              TEXT        NOT NULL CHECK (priority IN ('low', 'normal', 'high', 'urgent')),
    description           TEXT        NOT NULL CHECK (btrim(description) <> '' AND char_length(description) <= 10000),
    status                TEXT        NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'in_progress', 'waiting_on_hospital', 'resolved', 'closed')),
    -- the hospital user who raised it; NULL only on a ticket copied in from an offline hospital's file (`imported_at`), whose users this
    -- server does not hold
    created_by            UUID,
    -- the raiser's name as it was when the ticket was raised (GEPER's console cannot read `users`)
    created_by_name       TEXT        CHECK (char_length(created_by_name) <= 200),
    created_at            TIMESTAMPTZ NOT NULL,
    updated_at            TIMESTAMPTZ NOT NULL,
    status_changed_at     TIMESTAMPTZ NOT NULL,
    -- when a ticket raised on an offline hospital's own server was first imported here from its signed file (clinical/support_exchange.py);
    -- NULL for a ticket raised on this server
    imported_at           TIMESTAMPTZ,
    -- the GEPER operator working the ticket, and their display name as it was when assigned (the hospital cannot read `platform_operators`)
    assigned_operator_id  UUID        REFERENCES platform_operators (operator_id),
    assigned_name         TEXT        CHECK (char_length(assigned_name) <= 200),
    assigned_at           TIMESTAMPTZ,

    CONSTRAINT support_tickets_org_unique UNIQUE (org_id, ticket_id),
    CONSTRAINT support_tickets_created_by_fk FOREIGN KEY (org_id, created_by) REFERENCES users (org_id, user_id),
    CONSTRAINT support_tickets_assignment_whole CHECK ((assigned_operator_id IS NULL) = (assigned_at IS NULL)),
    CONSTRAINT support_tickets_raiser_known CHECK (created_by IS NOT NULL OR imported_at IS NOT NULL)
);

CREATE INDEX support_tickets_by_org ON support_tickets (org_id, updated_at DESC);
CREATE INDEX support_tickets_by_status ON support_tickets (status, updated_at DESC);

CREATE TABLE support_ticket_messages (
    org_id              UUID        NOT NULL,
    message_id          UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    ticket_id           UUID        NOT NULL,
    kind                TEXT        NOT NULL CHECK (kind IN ('reply', 'status_change')),
    body                TEXT        CHECK (btrim(body) <> '' AND char_length(body) <= 10000),
    from_status         TEXT        CHECK (from_status IN ('open', 'in_progress', 'waiting_on_hospital', 'resolved', 'closed')),
    to_status           TEXT        CHECK (to_status IN ('open', 'in_progress', 'waiting_on_hospital', 'resolved', 'closed')),
    author_kind         TEXT        NOT NULL CHECK (author_kind IN ('hospital', 'geper')),
    author_user_id      UUID,
    author_operator_id  UUID        REFERENCES platform_operators (operator_id),
    author_name         TEXT        CHECK (char_length(author_name) <= 200),
    created_at          TIMESTAMPTZ NOT NULL,
    -- copied in from the other side's signed file (an offline hospital's ticket, or GEPER's reply to it): the author is known by name only,
    -- because this server holds neither the other side's users nor its operators
    imported            BOOLEAN     NOT NULL DEFAULT false,

    CONSTRAINT support_ticket_messages_ticket_fk FOREIGN KEY (org_id, ticket_id) REFERENCES support_tickets (org_id, ticket_id),
    CONSTRAINT support_ticket_messages_author_fk FOREIGN KEY (org_id, author_user_id) REFERENCES users (org_id, user_id),
    CONSTRAINT support_ticket_messages_author_whole CHECK (
        (author_kind = 'hospital' AND (author_user_id IS NOT NULL OR imported) AND author_operator_id IS NULL)
        OR (author_kind = 'geper' AND (author_operator_id IS NOT NULL OR imported) AND author_user_id IS NULL)),
    CONSTRAINT support_ticket_messages_kind_whole CHECK (
        (kind = 'reply' AND body IS NOT NULL AND from_status IS NULL AND to_status IS NULL)
        OR (kind = 'status_change' AND body IS NULL AND from_status IS NOT NULL AND to_status IS NOT NULL AND from_status <> to_status))
);

CREATE INDEX support_ticket_messages_by_ticket ON support_ticket_messages (org_id, ticket_id, created_at);

CREATE TABLE support_ticket_attachments (
    org_id          UUID        NOT NULL,
    attachment_id   UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    ticket_id       UUID        NOT NULL,
    file_name       TEXT        NOT NULL CHECK (btrim(file_name) <> '' AND char_length(file_name) <= 200),
    content_type    TEXT        NOT NULL CHECK (content_type IN ('image/png', 'image/jpeg', 'text/plain')),
    size_bytes      INTEGER     NOT NULL CHECK (size_bytes BETWEEN 1 AND 2097152),
    content         BYTEA       NOT NULL CHECK (octet_length(content) BETWEEN 1 AND 2097152),
    uploaded_by     UUID        NOT NULL,
    uploaded_at     TIMESTAMPTZ NOT NULL,

    CONSTRAINT support_ticket_attachments_one_per_ticket UNIQUE (org_id, ticket_id),
    CONSTRAINT support_ticket_attachments_ticket_fk FOREIGN KEY (org_id, ticket_id) REFERENCES support_tickets (org_id, ticket_id),
    CONSTRAINT support_ticket_attachments_uploaded_by_fk FOREIGN KEY (org_id, uploaded_by) REFERENCES users (org_id, user_id)
);

REVOKE ALL ON support_tickets FROM PUBLIC;
REVOKE ALL ON support_ticket_messages FROM PUBLIC;
REVOKE ALL ON support_ticket_attachments FROM PUBLIC;
GRANT SELECT, INSERT ON support_tickets TO clinical_web, clinical_worker;
GRANT UPDATE (status, updated_at, status_changed_at) ON support_tickets TO clinical_web, clinical_worker;
GRANT SELECT, INSERT ON support_ticket_messages TO clinical_web, clinical_worker;
GRANT SELECT, INSERT ON support_ticket_attachments TO clinical_web, clinical_worker;
GRANT SELECT ON support_tickets TO clinical_retention;
GRANT SELECT ON support_ticket_messages TO clinical_retention;
GRANT SELECT ON support_ticket_attachments TO clinical_retention;

ALTER TABLE support_tickets ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON support_tickets FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON support_tickets FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON support_tickets FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
ALTER TABLE support_ticket_messages ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON support_ticket_messages FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON support_ticket_messages FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON support_ticket_messages FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
ALTER TABLE support_ticket_attachments ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON support_ticket_attachments FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON support_ticket_attachments FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON support_ticket_attachments FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));

-- ── support access: the hospital lets GEPER look, on one ticket, for a few hours ───────────────────────────────────────────────

CREATE TABLE support_access_grants (
    org_id           UUID        NOT NULL,
    grant_id         UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    ticket_id        UUID        NOT NULL,
    granted_by       UUID        NOT NULL,
    -- the Administrator's name as it was when they granted it (GEPER's console cannot read `users`)
    granted_by_name  TEXT        CHECK (char_length(granted_by_name) <= 200),
    granted_at       TIMESTAMPTZ NOT NULL,
    expires_at       TIMESTAMPTZ NOT NULL,
    -- NULL while the grant runs to its expiry; set when the Administrator ends it or the ticket is closed
    ended_at         TIMESTAMPTZ,
    ended_by_kind    TEXT        CHECK (ended_by_kind IN ('hospital', 'geper')),
    ended_by_user    UUID,
    end_reason       TEXT        CHECK (end_reason IN ('revoked', 'ticket_closed')),

    CONSTRAINT support_access_grants_ticket_fk FOREIGN KEY (org_id, ticket_id) REFERENCES support_tickets (org_id, ticket_id),
    CONSTRAINT support_access_grants_granted_by_fk FOREIGN KEY (org_id, granted_by) REFERENCES users (org_id, user_id),
    CONSTRAINT support_access_grants_window CHECK (expires_at > granted_at AND expires_at <= granted_at + interval '24 hours'),
    CONSTRAINT support_access_grants_end_whole CHECK ((ended_at IS NULL) = (end_reason IS NULL) AND (ended_at IS NULL) = (ended_by_kind IS NULL))
);

CREATE INDEX support_access_grants_by_ticket ON support_access_grants (ticket_id, granted_at DESC);

GRANT SELECT, INSERT ON support_access_grants TO clinical_web, clinical_worker;
GRANT UPDATE (ended_at, ended_by_kind, ended_by_user, end_reason) ON support_access_grants TO clinical_web, clinical_worker;
GRANT SELECT ON support_access_grants TO clinical_retention;

ALTER TABLE support_access_grants ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON support_access_grants FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON support_access_grants FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON support_access_grants FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));

-- ── internal helpers (no role may execute them) ──────────────────────────────────────────────────────────────────────────────

-- What an operator reads back about one ticket: its fields, the organisation's name, the attachment's description (never its bytes) and the
-- whole thread, oldest first. NULL for an unknown ticket.
CREATE FUNCTION public._support_ticket_view(p_ticket UUID) RETURNS JSONB
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT pg_catalog.jsonb_build_object(
               'ticket_id', t.ticket_id, 'org_id', t.org_id, 'organisation_name', o.name,
               'subject', t.subject, 'category', t.category, 'priority', t.priority, 'description', t.description, 'status', t.status,
               'created_by_name', t.created_by_name, 'created_at', t.created_at, 'updated_at', t.updated_at,
               'status_changed_at', t.status_changed_at, 'assigned_operator_id', t.assigned_operator_id,
               'assigned_name', t.assigned_name, 'assigned_at', t.assigned_at, 'imported_at', t.imported_at,
               -- for the email after a GEPER reply or status change (clinical/support_mail.py), never answered to the operator: the address
               -- of the Administrator who raised the ticket, while that account is enabled
               'notify_email', (SELECT u.email FROM public.users u WHERE u.org_id = t.org_id AND u.user_id = t.created_by AND NOT u.disabled),
               -- the live support-access grant on this ticket, or null (what the operator may open, and until when)
               'support_access', (SELECT pg_catalog.jsonb_build_object('grant_id', g.grant_id, 'granted_by_name', g.granted_by_name,
                                                                       'granted_at', g.granted_at, 'expires_at', g.expires_at)
                                    FROM public.support_access_grants g
                                   WHERE g.org_id = t.org_id AND g.ticket_id = t.ticket_id AND g.ended_at IS NULL
                                     AND g.expires_at > pg_catalog.clock_timestamp()
                                   ORDER BY g.granted_at DESC LIMIT 1),
               'attachment', (SELECT pg_catalog.jsonb_build_object('file_name', a.file_name, 'content_type', a.content_type,
                                                                   'size_bytes', a.size_bytes, 'uploaded_at', a.uploaded_at)
                                FROM public.support_ticket_attachments a WHERE a.org_id = t.org_id AND a.ticket_id = t.ticket_id),
               'messages', COALESCE((SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
                                         'message_id', m.message_id, 'kind', m.kind, 'body', m.body, 'from_status', m.from_status,
                                         'to_status', m.to_status, 'author_kind', m.author_kind, 'author_operator_id', m.author_operator_id,
                                         'author_name', m.author_name, 'created_at', m.created_at, 'imported', m.imported) ORDER BY m.created_at, (m.kind = 'status_change'), m.message_id)
                                       FROM public.support_ticket_messages m WHERE m.org_id = t.org_id AND m.ticket_id = t.ticket_id),
                                    '[]'::jsonb))
      FROM public.support_tickets t JOIN public.organisations o ON o.org_id = t.org_id
     WHERE t.ticket_id = p_ticket
$$;

-- The live grant on one ticket (not ended, not expired), or 42501 `support_access_not_granted`; P0002 for an unknown ticket. The ONE gate of
-- every `platform_support_access_*` read.
CREATE FUNCTION public._support_access_grant(p_ticket UUID) RETURNS public.support_access_grants
LANGUAGE plpgsql STABLE SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE g public.support_access_grants;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM public.support_tickets t WHERE t.ticket_id = p_ticket) THEN
        RAISE EXCEPTION 'no such ticket' USING ERRCODE = 'P0002';
    END IF;
    SELECT * INTO g FROM public.support_access_grants x
     WHERE x.ticket_id = p_ticket AND x.ended_at IS NULL AND x.expires_at > pg_catalog.clock_timestamp()
     ORDER BY x.granted_at DESC LIMIT 1;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'support_access_not_granted: the hospital has not allowed support access on this ticket' USING ERRCODE = '42501';
    END IF;
    RETURN g;
END;
$$;

-- lock one ticket for a change, or P0002 (an unknown ticket)
CREATE FUNCTION public._support_lock(p_ticket UUID) RETURNS public.support_tickets
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE r public.support_tickets;
BEGIN
    SELECT * INTO r FROM public.support_tickets t WHERE t.ticket_id = p_ticket FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such ticket' USING ERRCODE = 'P0002';
    END IF;
    RETURN r;
END;
$$;

-- ── the operator plane (any ACTIVE operator: GEPER's support staff are the platform operators) ───────────────────────────────────

-- Tickets of EVERY hospital, most recently changed first, filtered by status, organisation and assignee (`p_unassigned` = only tickets
-- nobody is working). A list read: no audit row (opening one ticket writes one).
CREATE FUNCTION public.platform_support_list(
    p_status TEXT, p_org UUID, p_assignee UUID, p_unassigned BOOLEAN, p_limit INTEGER, p_offset INTEGER
) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; v JSONB;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    IF p_status IS NOT NULL AND p_status NOT IN ('open', 'in_progress', 'waiting_on_hospital', 'resolved', 'closed') THEN
        RAISE EXCEPTION 'invalid_support_status: unknown status' USING ERRCODE = '22023';
    END IF;
    SELECT COALESCE(pg_catalog.jsonb_agg(s.item ORDER BY s.updated_at DESC, s.ticket_id), '[]'::jsonb) INTO v FROM (
        SELECT t.updated_at, t.ticket_id, pg_catalog.jsonb_build_object(
                   'ticket_id', t.ticket_id, 'org_id', t.org_id, 'organisation_name', o.name, 'subject', t.subject,
                   'category', t.category, 'priority', t.priority, 'status', t.status, 'created_by_name', t.created_by_name,
                   'created_at', t.created_at, 'updated_at', t.updated_at, 'status_changed_at', t.status_changed_at,
                   'assigned_operator_id', t.assigned_operator_id, 'assigned_name', t.assigned_name, 'imported_at', t.imported_at,
                   'has_attachment', EXISTS (SELECT 1 FROM public.support_ticket_attachments x WHERE x.org_id = t.org_id AND x.ticket_id = t.ticket_id),
                   'reply_count', (SELECT pg_catalog.count(*) FROM public.support_ticket_messages m
                                    WHERE m.org_id = t.org_id AND m.ticket_id = t.ticket_id AND m.kind = 'reply')) AS item
          FROM public.support_tickets t JOIN public.organisations o ON o.org_id = t.org_id
         WHERE (p_status IS NULL OR t.status = p_status)
           AND (p_org IS NULL OR t.org_id = p_org)
           AND (p_assignee IS NULL OR t.assigned_operator_id = p_assignee)
           AND (p_unassigned IS NOT TRUE OR t.assigned_operator_id IS NULL)
         ORDER BY t.updated_at DESC, t.ticket_id
         LIMIT LEAST(GREATEST(COALESCE(p_limit, 50), 1), 200) OFFSET LEAST(GREATEST(COALESCE(p_offset, 0), 0), 1000000)
    ) s;
    RETURN v;
END;
$$;

CREATE FUNCTION public.platform_support_get(p_ticket UUID) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; v JSONB;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    v := public._support_ticket_view(p_ticket);
    IF v IS NULL THEN
        RAISE EXCEPTION 'no such ticket' USING ERRCODE = 'P0002';
    END IF;
    PERFORM public._platform_audit((v ->> 'org_id')::uuid, a.operator_id, 'PlatformOperator', 'support_ticket_viewed', 'support_ticket',
                                   p_ticket::text, 'success', pg_catalog.jsonb_build_object('actor_kind', 'platform_operator'), NULL);
    RETURN v;
END;
$$;

CREATE FUNCTION public.platform_support_attachment(p_ticket UUID) RETURNS TABLE (file_name TEXT, content_type TEXT, content BYTEA)
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
#variable_conflict use_column
DECLARE a RECORD; r public.support_ticket_attachments;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    SELECT * INTO r FROM public.support_ticket_attachments x WHERE x.ticket_id = p_ticket;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'no such attachment' USING ERRCODE = 'P0002';
    END IF;
    PERFORM public._platform_audit(r.org_id, a.operator_id, 'PlatformOperator', 'support_attachment_read', 'support_ticket', p_ticket::text,
                                   'success', pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'content_type', r.content_type,
                                                                            'size_bytes', r.size_bytes), NULL);
    RETURN QUERY SELECT r.file_name, r.content_type, r.content;
END;
$$;

-- Assign the ticket to an ACTIVE operator (any operator may pick a ticket up or hand it on), or to nobody (p_assignee NULL).
CREATE FUNCTION public.platform_support_assign(p_ticket UUID, p_assignee UUID) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; r public.support_tickets; v_name TEXT;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    r := public._support_lock(p_ticket);
    IF p_assignee IS NOT NULL THEN
        SELECT o.display_name INTO v_name FROM public.platform_operators o WHERE o.operator_id = p_assignee AND o.status = 'active';
        IF NOT FOUND THEN
            RAISE EXCEPTION 'invalid_assignee: not an active operator' USING ERRCODE = '22023';
        END IF;
    END IF;
    IF r.assigned_operator_id IS NOT DISTINCT FROM p_assignee THEN
        RAISE EXCEPTION 'support_assignment_unchanged: the ticket is already assigned so' USING ERRCODE = '55000';
    END IF;
    UPDATE public.support_tickets SET assigned_operator_id = p_assignee, assigned_name = v_name,
           assigned_at = CASE WHEN p_assignee IS NULL THEN NULL ELSE pg_catalog.clock_timestamp() END,
           updated_at = pg_catalog.clock_timestamp()
     WHERE ticket_id = p_ticket;
    PERFORM public._platform_audit(r.org_id, a.operator_id, 'PlatformOperator', 'support_ticket_assigned', 'support_ticket', p_ticket::text,
                                   'success', pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'assignee', p_assignee,
                                                                            'previous_assignee', r.assigned_operator_id), NULL);
    RETURN public._support_ticket_view(p_ticket);
END;
$$;

-- A reply from GEPER, on any status but `closed` (a reply while `waiting_on_hospital` is fine and changes nothing else).
CREATE FUNCTION public.platform_support_reply(p_ticket UUID, p_body TEXT) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; r public.support_tickets; v_body TEXT := pg_catalog.btrim(p_body); v_name TEXT;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    IF v_body IS NULL OR pg_catalog.char_length(v_body) NOT BETWEEN 1 AND 10000 THEN
        RAISE EXCEPTION 'invalid_support_reply: a reply of 1 to 10000 characters is required' USING ERRCODE = '22023';
    END IF;
    r := public._support_lock(p_ticket);
    IF r.status = 'closed' THEN
        RAISE EXCEPTION 'support_ticket_closed: reopen the ticket first' USING ERRCODE = '55000';
    END IF;
    SELECT o.display_name INTO v_name FROM public.platform_operators o WHERE o.operator_id = a.operator_id;
    INSERT INTO public.support_ticket_messages (org_id, ticket_id, kind, body, author_kind, author_operator_id, author_name, created_at)
    VALUES (r.org_id, p_ticket, 'reply', v_body, 'geper', a.operator_id, v_name, pg_catalog.clock_timestamp());
    UPDATE public.support_tickets SET updated_at = pg_catalog.clock_timestamp() WHERE ticket_id = p_ticket;
    PERFORM public._platform_audit(r.org_id, a.operator_id, 'PlatformOperator', 'support_ticket_replied', 'support_ticket', p_ticket::text,
                                   'success', pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'status', r.status), NULL);
    RETURN public._support_ticket_view(p_ticket);
END;
$$;

-- GEPER may set ANY status (closing included); the change is written to the thread with who and when.
CREATE FUNCTION public.platform_support_set_status(p_ticket UUID, p_status TEXT) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; r public.support_tickets; v_name TEXT;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    IF p_status IS NULL OR p_status NOT IN ('open', 'in_progress', 'waiting_on_hospital', 'resolved', 'closed') THEN
        RAISE EXCEPTION 'invalid_support_status: unknown status' USING ERRCODE = '22023';
    END IF;
    r := public._support_lock(p_ticket);
    IF r.status = p_status THEN
        RAISE EXCEPTION 'support_status_unchanged: the ticket already has that status' USING ERRCODE = '55000';
    END IF;
    SELECT o.display_name INTO v_name FROM public.platform_operators o WHERE o.operator_id = a.operator_id;
    INSERT INTO public.support_ticket_messages (org_id, ticket_id, kind, from_status, to_status, author_kind, author_operator_id, author_name, created_at)
    VALUES (r.org_id, p_ticket, 'status_change', r.status, p_status, 'geper', a.operator_id, v_name, pg_catalog.clock_timestamp());
    UPDATE public.support_tickets SET status = p_status, status_changed_at = pg_catalog.clock_timestamp(), updated_at = pg_catalog.clock_timestamp()
     WHERE ticket_id = p_ticket;
    IF p_status = 'closed' THEN
        -- closing the ticket ends any support access the hospital gave on it
        UPDATE public.support_access_grants SET ended_at = pg_catalog.clock_timestamp(), ended_by_kind = 'geper', end_reason = 'ticket_closed'
         WHERE ticket_id = p_ticket AND ended_at IS NULL AND expires_at > pg_catalog.clock_timestamp();
    END IF;
    PERFORM public._platform_audit(r.org_id, a.operator_id, 'PlatformOperator', 'support_ticket_status_changed', 'support_ticket', p_ticket::text,
                                   'success', pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'from', r.status, 'to', p_status), NULL);
    RETURN public._support_ticket_view(p_ticket);
END;
$$;

-- ── offline hospitals: a ticket copied in from the hospital's signed file ───────────────────────────────────────────────────────────
-- A hospital that runs GEPER on its own servers with no link to GEPER raises the ticket there; its Administrator exports a signed file and
-- emails it to GEPER support, and an operator imports it here (clinical/support_exchange.py checks the signature BEFORE this is called; the
-- database cannot hold the key). The first import creates the ticket with the hospital's own ids; a later file of the same ticket adds only
-- the replies and status changes this server does not have yet, and takes the hospital's status only when its change is newer. A ticket
-- raised on this server is never touched by a file. The hospital must be registered here under the same id.
CREATE FUNCTION public.platform_support_import(p_ticket JSONB, p_messages JSONB) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    a RECORD;
    r public.support_tickets;
    m JSONB;
    v_org UUID := (p_ticket ->> 'org_id')::uuid;
    v_id UUID := (p_ticket ->> 'ticket_id')::uuid;
    v_status TEXT := p_ticket ->> 'status';
    v_changed TIMESTAMPTZ := (p_ticket ->> 'status_changed_at')::timestamptz;
    v_now TIMESTAMPTZ := pg_catalog.clock_timestamp();
    v_created BOOLEAN := false;
    v_added INTEGER := 0;
    v_count INTEGER;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    IF v_org IS NULL OR v_id IS NULL OR v_changed IS NULL OR v_status IS NULL
       OR v_status NOT IN ('open', 'in_progress', 'waiting_on_hospital', 'resolved', 'closed') THEN
        RAISE EXCEPTION 'invalid_support_file: the file is incomplete' USING ERRCODE = '22023';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM public.organisations o WHERE o.org_id = v_org) THEN
        RAISE EXCEPTION 'support_file_unknown_hospital: the hospital is not registered here' USING ERRCODE = '22023';
    END IF;
    SELECT * INTO r FROM public.support_tickets t WHERE t.ticket_id = v_id FOR UPDATE;
    IF NOT FOUND THEN
        INSERT INTO public.support_tickets (org_id, ticket_id, subject, category, priority, description, status, created_by, created_by_name,
                                           created_at, updated_at, status_changed_at, imported_at)
        VALUES (v_org, v_id, p_ticket ->> 'subject', p_ticket ->> 'category', p_ticket ->> 'priority', p_ticket ->> 'description', v_status,
                NULL, p_ticket ->> 'created_by_name', (p_ticket ->> 'created_at')::timestamptz, v_now, v_changed, v_now);
        v_created := true;
    ELSIF r.org_id <> v_org OR r.imported_at IS NULL THEN
        RAISE EXCEPTION 'support_file_conflict: the file does not belong to this ticket' USING ERRCODE = '55000';
    END IF;
    FOR m IN SELECT x FROM pg_catalog.jsonb_array_elements(COALESCE(p_messages, '[]'::jsonb)) AS x LOOP
        INSERT INTO public.support_ticket_messages (org_id, message_id, ticket_id, kind, body, from_status, to_status, author_kind,
                                                   author_name, created_at, imported)
        VALUES (v_org, (m ->> 'message_id')::uuid, v_id, m ->> 'kind', m ->> 'body', m ->> 'from_status', m ->> 'to_status', 'hospital',
                m ->> 'author_name', (m ->> 'created_at')::timestamptz, true)
        ON CONFLICT (message_id) DO NOTHING;
        GET DIAGNOSTICS v_count = ROW_COUNT;
        v_added := v_added + v_count;
    END LOOP;
    IF NOT v_created THEN
        IF v_changed > r.status_changed_at AND v_status <> r.status THEN
            UPDATE public.support_tickets SET status = v_status, status_changed_at = v_changed, updated_at = v_now WHERE ticket_id = v_id;
        ELSIF v_added > 0 THEN
            UPDATE public.support_tickets SET updated_at = v_now WHERE ticket_id = v_id;
        END IF;
    END IF;
    PERFORM public._platform_audit(v_org, a.operator_id, 'PlatformOperator', 'support_ticket_imported', 'support_ticket', v_id::text,
                                   'success', pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'created', v_created,
                                                                            'messages_added', v_added), NULL);
    RETURN public._support_ticket_view(v_id) || pg_catalog.jsonb_build_object('import_created', v_created, 'import_messages_added', v_added);
END;
$$;

-- ── support access reads (any ACTIVE operator, and ONLY while the hospital's grant on that ticket is live) ─────────────────────────
-- Each read: the bound operator, the live grant (`_support_access_grant`), the hospital of THAT ticket only, and one audit row in the
-- hospital's trail (`support_access_*_read`, with the ticket, the grant and the operator). Read only: nothing here changes the hospital.

-- The hospital's settings: the organisation's own profile (no patient, staff or report data).
CREATE FUNCTION public.platform_support_access_settings(p_ticket UUID) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; g public.support_access_grants; v JSONB;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    g := public._support_access_grant(p_ticket);
    SELECT pg_catalog.jsonb_build_object(
               'org_id', o.org_id, 'name', o.name, 'org_code', o.org_code, 'status', o.status, 'timezone', o.timezone,
               'address_line1', o.address_line1, 'address_line2', o.address_line2, 'city', o.city, 'region', o.region,
               'postal_code', o.postal_code, 'country', o.country, 'general_email', o.general_email,
               'deployment_label', o.deployment_label, 'deployment_notes', o.deployment_notes,
               'created_at', o.created_at, 'updated_at', o.updated_at)
      INTO v FROM public.organisations o WHERE o.org_id = g.org_id;
    PERFORM public._platform_audit(g.org_id, a.operator_id, 'PlatformOperator', 'support_access_settings_read', 'support_ticket', p_ticket::text,
                                   'success', pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'grant_id', g.grant_id), NULL);
    RETURN v;
END;
$$;

-- The hospital's staff accounts: who, which roles, and the state support is asked about (disabled, locked, MFA, password reset due).
-- Never a password hash, TOTP secret, backup code, registration number or session.
CREATE FUNCTION public.platform_support_access_users(p_ticket UUID) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; g public.support_access_grants; v JSONB;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    g := public._support_access_grant(p_ticket);
    SELECT COALESCE(pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
               'user_id', u.user_id, 'email', u.email, 'full_name', u.full_name, 'disabled', u.disabled,
               'is_system_account', u.is_system_account,
               'locked', (u.locked_until IS NOT NULL AND u.locked_until > pg_catalog.clock_timestamp()), 'locked_until', u.locked_until,
               'failed_login_attempts', u.failed_login_attempts, 'mfa_enrolled', (u.totp_enrolled_at IS NOT NULL),
               'password_reset_required', u.password_reset_required, 'created_at', u.created_at,
               'roles', COALESCE((SELECT pg_catalog.jsonb_agg(r.role ORDER BY r.role) FROM public.role_assignments r
                                   WHERE r.org_id = u.org_id AND r.user_id = u.user_id AND r.revoked_at IS NULL), '[]'::jsonb))
               ORDER BY u.email), '[]'::jsonb)
      INTO v FROM public.users u WHERE u.org_id = g.org_id;
    PERFORM public._platform_audit(g.org_id, a.operator_id, 'PlatformOperator', 'support_access_users_read', 'support_ticket', p_ticket::text,
                                   'success', pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'grant_id', g.grant_id), NULL);
    RETURN v;
END;
$$;

-- The hospital's error log: its audit rows whose outcome is not `success`, newest first (at most p_limit, 1 to 500, from the last p_days, 1 to
-- 30). Only when, which action, which kind of record, the outcome and the actor's role: never the record's id, the details, the user or the
-- address, which can name a patient or a sample.
CREATE FUNCTION public.platform_support_access_errors(p_ticket UUID, p_days INTEGER, p_limit INTEGER) RETURNS JSONB
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE a RECORD; g public.support_access_grants; v JSONB;
BEGIN
    SELECT * INTO a FROM public._platform_operator();
    g := public._support_access_grant(p_ticket);
    SELECT COALESCE(pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
               'timestamp', e."timestamp", 'action', e.action, 'resource_type', e.resource_type, 'outcome', e.outcome,
               'actor_role', e.actor_role) ORDER BY e."timestamp" DESC, e.log_id DESC), '[]'::jsonb)
      INTO v FROM (
        SELECT l.log_id, l."timestamp", l.action, l.resource_type, l.outcome, l.actor_role FROM public.audit_log l
         WHERE l.org_id = g.org_id AND l.outcome IS DISTINCT FROM 'success'
           AND l."timestamp" > pg_catalog.clock_timestamp() - pg_catalog.make_interval(days => LEAST(GREATEST(COALESCE(p_days, 7), 1), 30))
         ORDER BY l."timestamp" DESC, l.log_id DESC
         LIMIT LEAST(GREATEST(COALESCE(p_limit, 100), 1), 500)) e;
    PERFORM public._platform_audit(g.org_id, a.operator_id, 'PlatformOperator', 'support_access_errors_read', 'support_ticket', p_ticket::text,
                                   'success', pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'grant_id', g.grant_id), NULL);
    RETURN v;
END;
$$;

REVOKE ALL ON FUNCTION public._support_access_grant(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_access_settings(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_access_users(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_access_errors(UUID, INTEGER, INTEGER) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.platform_support_access_settings(UUID) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_access_users(UUID) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_access_errors(UUID, INTEGER, INTEGER) TO clinical_platform;

REVOKE ALL ON FUNCTION public._support_ticket_view(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public._support_lock(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_list(TEXT, UUID, UUID, BOOLEAN, INTEGER, INTEGER) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_get(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_attachment(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_assign(UUID, UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_reply(UUID, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_set_status(UUID, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_import(JSONB, JSONB) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION public.platform_support_list(TEXT, UUID, UUID, BOOLEAN, INTEGER, INTEGER) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_get(UUID) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_attachment(UUID) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_assign(UUID, UUID) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_reply(UUID, TEXT) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_set_status(UUID, TEXT) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_import(JSONB, JSONB) TO clinical_platform;
