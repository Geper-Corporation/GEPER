-- ROLLBACK of 0059_support_desk.sql. Internal notes are GEPER's own working record of a ticket and exist nowhere else, so the rollback
-- REFUSES while any note exists (export them first). Search, response-time targets and metrics hold no data of their own.
-- NOTE: the application code of the same release calls these functions (/platform/support/tickets search and response-time state,
-- /platform/support/metrics, /platform/support/tickets/{id}/notes); roll the application back first.
DO $$
BEGIN
    IF to_regclass('public.support_ticket_notes') IS NOT NULL AND EXISTS (SELECT 1 FROM public.support_ticket_notes) THEN
        RAISE EXCEPTION 'support_ticket_notes holds internal notes; refusing to drop them';
    END IF;
END;
$$;
DROP FUNCTION IF EXISTS public.platform_support_metrics(INTEGER, JSONB);
DROP FUNCTION IF EXISTS public.platform_support_note_add(UUID, TEXT);
DROP FUNCTION IF EXISTS public.platform_support_notes(UUID);
DROP FUNCTION IF EXISTS public.platform_support_search(TEXT, UUID, UUID, BOOLEAN, TEXT, TEXT, JSONB, INTEGER, INTEGER);
DROP FUNCTION IF EXISTS public._support_sla(public.support_tickets, JSONB, TIMESTAMPTZ);
DROP TABLE IF EXISTS support_ticket_notes;
