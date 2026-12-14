-- ROLLBACK of 0053_support_access_actions.sql. REFUSES while any action GEPER support took exists, or any grant that allowed fixes: they are
-- the hospital's record of what GEPER support changed and on whose permission. Export and remove them deliberately first.
-- NOTE: the application code of the same release serves /platform/support/tickets/{id}/actions/*; roll the application back first.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM support_access_actions) OR EXISTS (SELECT 1 FROM support_access_grants WHERE allows_actions) THEN
        RAISE EXCEPTION 'cannot roll back 0053: support actions or fix-allowing grants exist. Export and remove them deliberately first.';
    END IF;
END $$;
DROP FUNCTION IF EXISTS public.platform_support_action_unlock(UUID, UUID);
DROP FUNCTION IF EXISTS public.platform_support_action_reset_sign_in(UUID, UUID, BYTEA);
DROP FUNCTION IF EXISTS public.platform_support_action_set_setting(UUID, TEXT, TEXT);
DROP FUNCTION IF EXISTS public._support_action_grant(UUID);
-- 0050's ticket view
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
DROP TABLE IF EXISTS support_access_actions;
ALTER TABLE support_access_grants DROP COLUMN IF EXISTS allows_actions;
