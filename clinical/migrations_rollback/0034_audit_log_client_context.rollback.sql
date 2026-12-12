-- clinical/migrations_rollback/0034_audit_log_client_context.rollback.sql
--
-- Reverses 0036 ONLY while no audit row carries a user_agent. A row that does was sealed with the `geper-audit-row/2` digest; dropping the
-- column would change what it hashes to, so a sealed batch would no longer verify and the evidence would be silently destroyed. In that case
-- the rollback refuses and changes nothing: the column stays (it is nullable and harmless); remove the application's writes instead.

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM public.audit_log WHERE user_agent IS NOT NULL) THEN
        RAISE EXCEPTION 'rollback of 0036 refused: audit rows carrying a user_agent exist and are part of their sealed digests; nothing was changed';
    END IF;
END $$;

CREATE OR REPLACE FUNCTION public.audit_log_row_canonical(a public.audit_log) RETURNS TEXT
LANGUAGE sql STABLE
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT 'geper-audit-row/1'
        || E'\n' || public.audit_anchor_field(a.log_id::text)
        || E'\n' || public.audit_anchor_field(a.org_id::text)
        || E'\n' || public.audit_anchor_field(a.user_id::text)
        || E'\n' || public.audit_anchor_field(pg_catalog.to_char(a."timestamp" AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'))
        || E'\n' || public.audit_anchor_field(a.actor_role)
        || E'\n' || public.audit_anchor_field(a.action)
        || E'\n' || public.audit_anchor_field(a.resource_type)
        || E'\n' || public.audit_anchor_field(a.resource_id)
        || E'\n' || public.audit_anchor_field(a.outcome)
        || E'\n' || public.audit_anchor_field(a.details::text)
        || E'\n' || public.audit_anchor_field(a.ip_address::text)
$$;

ALTER TABLE public.audit_log DROP CONSTRAINT audit_log_user_agent_bounded;
ALTER TABLE public.audit_log DROP COLUMN user_agent;
