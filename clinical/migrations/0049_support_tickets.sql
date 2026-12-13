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
-- PATIENT DATA. Tickets are not meant to hold patient data; the API shows a warning and the description is free text the database does not
-- inspect. The audit rows never carry a subject, description, reply or file name.
--
-- ROLLBACK: clinical/migrations_rollback/0049_support_tickets.rollback.sql (refuses while any ticket exists).
--
-- MIGRATION-ASSERT: to_regclass('support_tickets') IS NOT NULL AND to_regclass('support_ticket_messages') IS NOT NULL AND to_regclass('support_ticket_attachments') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name IN ('support_tickets', 'support_ticket_messages', 'support_ticket_attachments') AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth', 'clinical_platform') AND privilege_type IN ('DELETE', 'TRUNCATE'))
-- MIGRATION-ASSERT: has_table_privilege('clinical_web', 'support_tickets', 'INSERT') AND has_table_privilege('clinical_web', 'support_ticket_messages', 'INSERT') AND has_table_privilege('clinical_web', 'support_ticket_attachments', 'INSERT')
-- MIGRATION-ASSERT: has_column_privilege('clinical_web', 'support_tickets', 'status', 'UPDATE') AND NOT has_column_privilege('clinical_web', 'support_tickets', 'assigned_operator_id', 'UPDATE') AND NOT has_column_privilege('clinical_web', 'support_tickets', 'description', 'UPDATE')
-- MIGRATION-ASSERT: NOT has_any_column_privilege('clinical_platform', 'support_tickets', 'SELECT') AND NOT has_any_column_privilege('clinical_platform', 'support_ticket_messages', 'SELECT') AND NOT has_any_column_privilege('clinical_platform', 'support_ticket_attachments', 'SELECT')
-- MIGRATION-ASSERT: has_function_privilege('clinical_platform', 'platform_support_reply(uuid,text)', 'EXECUTE') AND NOT has_function_privilege('clinical_web', 'platform_support_reply(uuid,text)', 'EXECUTE')
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename IN ('support_tickets', 'support_ticket_messages', 'support_ticket_attachments') AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 3

CREATE TABLE support_tickets (
    org_id                UUID        NOT NULL,
    ticket_id             UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    subject               TEXT        NOT NULL CHECK (btrim(subject) <> '' AND char_length(subject) <= 200),
    category              TEXT        NOT NULL CHECK (category IN ('sign_in_or_access', 'reports', 'lab_or_samples', 'analysis', 'integration', 'performance', 'other')),
    priority              TEXT        NOT NULL CHECK (priority IN ('low', 'normal', 'high', 'urgent')),
    description           TEXT        NOT NULL CHECK (btrim(description) <> '' AND char_length(description) <= 10000),
    status                TEXT        NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'in_progress', 'waiting_on_hospital', 'resolved', 'closed')),
    created_by            UUID        NOT NULL,
    -- the raiser's name as it was when the ticket was raised (GEPER's console cannot read `users`)
    created_by_name       TEXT        CHECK (char_length(created_by_name) <= 200),
    created_at            TIMESTAMPTZ NOT NULL,
    updated_at            TIMESTAMPTZ NOT NULL,
    status_changed_at     TIMESTAMPTZ NOT NULL,
    -- the GEPER operator working the ticket, and their display name as it was when assigned (the hospital cannot read `platform_operators`)
    assigned_operator_id  UUID        REFERENCES platform_operators (operator_id),
    assigned_name         TEXT        CHECK (char_length(assigned_name) <= 200),
    assigned_at           TIMESTAMPTZ,

    CONSTRAINT support_tickets_org_unique UNIQUE (org_id, ticket_id),
    CONSTRAINT support_tickets_created_by_fk FOREIGN KEY (org_id, created_by) REFERENCES users (org_id, user_id),
    CONSTRAINT support_tickets_assignment_whole CHECK ((assigned_operator_id IS NULL) = (assigned_at IS NULL))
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

    CONSTRAINT support_ticket_messages_ticket_fk FOREIGN KEY (org_id, ticket_id) REFERENCES support_tickets (org_id, ticket_id),
    CONSTRAINT support_ticket_messages_author_fk FOREIGN KEY (org_id, author_user_id) REFERENCES users (org_id, user_id),
    CONSTRAINT support_ticket_messages_author_whole CHECK (
        (author_kind = 'hospital' AND author_user_id IS NOT NULL AND author_operator_id IS NULL)
        OR (author_kind = 'geper' AND author_operator_id IS NOT NULL AND author_user_id IS NULL)),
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
               'assigned_name', t.assigned_name, 'assigned_at', t.assigned_at,
               -- for the email after a GEPER reply or status change (clinical/support_mail.py), never answered to the operator: the address
               -- of the Administrator who raised the ticket, while that account is enabled
               'notify_email', (SELECT u.email FROM public.users u WHERE u.org_id = t.org_id AND u.user_id = t.created_by AND NOT u.disabled),
               'attachment', (SELECT pg_catalog.jsonb_build_object('file_name', a.file_name, 'content_type', a.content_type,
                                                                   'size_bytes', a.size_bytes, 'uploaded_at', a.uploaded_at)
                                FROM public.support_ticket_attachments a WHERE a.org_id = t.org_id AND a.ticket_id = t.ticket_id),
               'messages', COALESCE((SELECT pg_catalog.jsonb_agg(pg_catalog.jsonb_build_object(
                                         'message_id', m.message_id, 'kind', m.kind, 'body', m.body, 'from_status', m.from_status,
                                         'to_status', m.to_status, 'author_kind', m.author_kind, 'author_operator_id', m.author_operator_id,
                                         'author_name', m.author_name, 'created_at', m.created_at) ORDER BY m.created_at, (m.kind = 'status_change'), m.message_id)
                                       FROM public.support_ticket_messages m WHERE m.org_id = t.org_id AND m.ticket_id = t.ticket_id),
                                    '[]'::jsonb))
      FROM public.support_tickets t JOIN public.organisations o ON o.org_id = t.org_id
     WHERE t.ticket_id = p_ticket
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
                   'assigned_operator_id', t.assigned_operator_id, 'assigned_name', t.assigned_name,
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
    PERFORM public._platform_audit(r.org_id, a.operator_id, 'PlatformOperator', 'support_ticket_status_changed', 'support_ticket', p_ticket::text,
                                   'success', pg_catalog.jsonb_build_object('actor_kind', 'platform_operator', 'from', r.status, 'to', p_status), NULL);
    RETURN public._support_ticket_view(p_ticket);
END;
$$;

REVOKE ALL ON FUNCTION public._support_ticket_view(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public._support_lock(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_list(TEXT, UUID, UUID, BOOLEAN, INTEGER, INTEGER) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_get(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_attachment(UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_assign(UUID, UUID) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_reply(UUID, TEXT) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.platform_support_set_status(UUID, TEXT) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION public.platform_support_list(TEXT, UUID, UUID, BOOLEAN, INTEGER, INTEGER) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_get(UUID) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_attachment(UUID) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_assign(UUID, UUID) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_reply(UUID, TEXT) TO clinical_platform;
GRANT EXECUTE ON FUNCTION public.platform_support_set_status(UUID, TEXT) TO clinical_platform;
