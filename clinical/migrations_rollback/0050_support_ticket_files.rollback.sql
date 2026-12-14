-- ROLLBACK of 0050_support_ticket_files.sql. REFUSES while any ticket or message imported from a hospital's file exists: they are the
-- record of what an offline hospital reported and how GEPER answered. Export and remove them deliberately first.
-- NOTE: the application code of the same release imports and exports ticket files; roll the application back first.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM support_tickets WHERE imported_at IS NOT NULL) OR EXISTS (SELECT 1 FROM support_ticket_messages WHERE imported) THEN
        RAISE EXCEPTION 'cannot roll back 0050: imported support tickets exist. Export and remove them deliberately first.';
    END IF;
END $$;
DROP FUNCTION IF EXISTS public.platform_support_import(JSONB, JSONB);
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

CREATE OR REPLACE FUNCTION public._support_ticket_view(p_ticket UUID) RETURNS JSONB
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
                                         'author_name', m.author_name, 'created_at', m.created_at) ORDER BY m.created_at, (m.kind = 'status_change'), m.message_id)
                                       FROM public.support_ticket_messages m WHERE m.org_id = t.org_id AND m.ticket_id = t.ticket_id),
                                    '[]'::jsonb))
      FROM public.support_tickets t JOIN public.organisations o ON o.org_id = t.org_id
     WHERE t.ticket_id = p_ticket
$$;

ALTER TABLE support_ticket_messages DROP CONSTRAINT support_ticket_messages_author_whole;
ALTER TABLE support_ticket_messages ADD CONSTRAINT support_ticket_messages_author_whole CHECK (
    (author_kind = 'hospital' AND author_user_id IS NOT NULL AND author_operator_id IS NULL)
    OR (author_kind = 'geper' AND author_operator_id IS NOT NULL AND author_user_id IS NULL));
ALTER TABLE support_ticket_messages DROP COLUMN IF EXISTS imported;
ALTER TABLE support_tickets DROP CONSTRAINT IF EXISTS support_tickets_raiser_known;
ALTER TABLE support_tickets DROP COLUMN IF EXISTS imported_at;
ALTER TABLE support_tickets ALTER COLUMN created_by SET NOT NULL;
