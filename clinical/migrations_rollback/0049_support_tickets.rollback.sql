-- ROLLBACK of 0049_support_tickets.sql. REFUSES while any support ticket exists: the tickets and their threads are the record of what each
-- hospital reported to GEPER and how GEPER answered. To roll back deliberately: export the three tables, delete their rows as the table
-- owner (attachments and messages first), then run this file.
-- NOTE: the application code of the same release serves /admin/support/* and /platform/support/*; roll the application back first.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM support_tickets) OR EXISTS (SELECT 1 FROM support_access_grants) THEN
        RAISE EXCEPTION 'cannot roll back 0049: support_tickets holds hospital support tickets. Export and remove them deliberately first.';
    END IF;
END $$;
DROP FUNCTION IF EXISTS public.platform_support_import(JSONB, JSONB);  -- 0050's, so this file still leaves nothing of the support tickets behind
DROP FUNCTION IF EXISTS public.platform_support_access_errors(UUID, INTEGER, INTEGER);
DROP FUNCTION IF EXISTS public.platform_support_access_users(UUID);
DROP FUNCTION IF EXISTS public.platform_support_access_settings(UUID);
DROP FUNCTION IF EXISTS public.platform_support_set_status(UUID, TEXT);
DROP FUNCTION IF EXISTS public.platform_support_reply(UUID, TEXT);
DROP FUNCTION IF EXISTS public.platform_support_assign(UUID, UUID);
DROP FUNCTION IF EXISTS public.platform_support_attachment(UUID);
DROP FUNCTION IF EXISTS public.platform_support_get(UUID);
DROP FUNCTION IF EXISTS public.platform_support_list(TEXT, UUID, UUID, BOOLEAN, INTEGER, INTEGER);
DROP FUNCTION IF EXISTS public._support_lock(UUID);
DROP FUNCTION IF EXISTS public._support_ticket_view(UUID);
DROP FUNCTION IF EXISTS public._support_access_grant(UUID);
DROP TABLE IF EXISTS support_access_grants;
DROP TABLE IF EXISTS support_ticket_attachments;
DROP TABLE IF EXISTS support_ticket_messages;
DROP TABLE IF EXISTS support_tickets;
