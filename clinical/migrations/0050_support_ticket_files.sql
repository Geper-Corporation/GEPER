-- clinical/migrations/0050_support_ticket_files.sql
-- GEPER support tickets for hospitals that run GEPER on their own servers with no live link to GEPER (follows 0049).
--
-- Such a hospital raises the ticket on its own server; its Administrator exports it as a signed file (clinical/support_exchange.py) and
-- emails it to GEPER support, and an operator imports it here. GEPER's answer goes back the same way as a signed reply file. This server
-- holds neither the hospital's users nor (on the hospital's side) GEPER's operators, so an imported ticket has no `created_by` and an
-- imported message is known by its author's name only. A ticket raised on this server is never changed by a file.
--
-- ROLLBACK: clinical/migrations_rollback/0050_support_ticket_files.rollback.sql (refuses while any imported ticket or message exists).
--
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'public.support_tickets'::regclass AND attname = 'imported_at' AND NOT attisdropped) AND EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = 'public.support_ticket_messages'::regclass AND attname = 'imported' AND NOT attisdropped)
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'support_tickets_raiser_known')
-- MIGRATION-ASSERT: has_function_privilege('clinical_platform', 'platform_support_import(jsonb,jsonb)', 'EXECUTE') AND NOT has_function_privilege('clinical_web', 'platform_support_import(jsonb,jsonb)', 'EXECUTE')

-- the hospital user who raised it; NULL only on a ticket copied in from an offline hospital's file (`imported_at`)
ALTER TABLE support_tickets ALTER COLUMN created_by DROP NOT NULL;
-- when a ticket raised on an offline hospital's own server was first imported here; NULL for a ticket raised on this server
ALTER TABLE support_tickets ADD COLUMN imported_at TIMESTAMPTZ;
ALTER TABLE support_tickets ADD CONSTRAINT support_tickets_raiser_known CHECK (created_by IS NOT NULL OR imported_at IS NOT NULL);

-- copied in from the other side's signed file: the author is known by name only
ALTER TABLE support_ticket_messages ADD COLUMN imported BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE support_ticket_messages DROP CONSTRAINT support_ticket_messages_author_whole;
ALTER TABLE support_ticket_messages ADD CONSTRAINT support_ticket_messages_author_whole CHECK (
    (author_kind = 'hospital' AND (author_user_id IS NOT NULL OR imported) AND author_operator_id IS NULL)
    OR (author_kind = 'geper' AND (author_operator_id IS NOT NULL OR imported) AND author_user_id IS NULL));

-- the ticket view and the list now say which tickets and messages came from a file (grants and ownership are kept by CREATE OR REPLACE)
CREATE OR REPLACE FUNCTION public._support_ticket_view(p_ticket UUID) RETURNS JSONB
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

CREATE OR REPLACE FUNCTION public.platform_support_list(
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

-- ── offline hospitals: a ticket copied in from the hospital's signed file ───────────────────────────────────────────────────────────
-- clinical/support_exchange.py checks the signature BEFORE this is called (the database cannot hold the key). The first import creates the
-- ticket with the hospital's own ids; a later file of the same ticket adds only the messages this server does not have yet, and takes the
-- hospital's status only when its change is newer. The hospital must be registered here under the same id.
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

REVOKE ALL ON FUNCTION public.platform_support_import(JSONB, JSONB) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.platform_support_import(JSONB, JSONB) TO clinical_platform;
