-- clinical/migrations/0034_audit_log_client_context.sql
--
-- QA-OBS-004: record the client (address + software) on audit rows. `audit_log.ip_address` already exists and is part of the tamper-evidence
-- digest; this migration adds the `user_agent` column next to it and makes it part of the digest TOO, so neither can be rewritten unnoticed.
--
--   * `user_agent TEXT`, nullable, at most 256 characters (CHECK). The application stores only sanitised, bounded text (clinical/request_context.py).
--   * `audit_log_row_canonical()` keeps producing BYTE-IDENTICAL `geper-audit-row/1` text for every row whose `user_agent` IS NULL -- which is
--     every row written before this migration -- so no already-sealed batch, signed anchor or verifier result changes. A row WITH a user_agent
--     hashes as `geper-audit-row/2` (the same fields, then the user_agent). The independent verifier (clinical/audit_anchor.py) does the same.
--   * the audit verifier role may read the new column (it hashes every field it is asked to verify); no other role gains anything, and the
--     append-only triggers already refuse UPDATE/DELETE/TRUNCATE for everyone, so the column cannot be edited after the fact.
--
-- ROLLBACK: clinical/migrations_rollback/0034_audit_log_client_context.rollback.sql (REFUSES while any row carries a user_agent: dropping the
-- column would change the digest of a sealed row and destroy evidence).
--
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = 'public.audit_log'::regclass AND a.attname = 'user_agent' AND a.atttypid = 'text'::regtype AND NOT a.attnotnull AND NOT a.attisdropped)
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = 'public.audit_log'::regclass AND conname = 'audit_log_user_agent_bounded')
-- MIGRATION-ASSERT: has_column_privilege('clinical_audit_verifier', 'public.audit_log', 'user_agent', 'SELECT')
-- MIGRATION-ASSERT: NOT has_column_privilege('clinical_audit_verifier', 'public.audit_log', 'user_agent', 'UPDATE') AND NOT has_column_privilege('clinical_audit_verifier', 'public.audit_log', 'user_agent', 'INSERT')

ALTER TABLE public.audit_log ADD COLUMN user_agent TEXT;
ALTER TABLE public.audit_log ADD CONSTRAINT audit_log_user_agent_bounded CHECK (user_agent IS NULL OR char_length(user_agent) <= 256);

CREATE OR REPLACE FUNCTION public.audit_log_row_canonical(a public.audit_log) RETURNS TEXT
LANGUAGE sql STABLE
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT CASE WHEN a.user_agent IS NULL THEN 'geper-audit-row/1' ELSE 'geper-audit-row/2' END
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
        || CASE WHEN a.user_agent IS NULL THEN '' ELSE E'\n' || public.audit_anchor_field(a.user_agent) END
$$;

GRANT SELECT (user_agent) ON public.audit_log TO clinical_audit_verifier;
