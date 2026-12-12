-- Read-only catalogue queries for the DBA / security review of migration 0028. Run as a superuser on a database built from clinical/schema.sql
-- (or on a staging database after the migration). They change nothing. The outputs captured in docs/review/AUDIT_ANCHOR_REVIEW_EVIDENCE.md
-- came from a scratch PostgreSQL 16 database built from schema.sql.
\echo '== Q1 migration ledger row'
SELECT version, name, left(checksum, 16) AS checksum_prefix FROM schema_migrations WHERE version = 28;
\echo '== Q2 triggers on audit_log and on the ledger'
SELECT c.relname AS "table", t.tgname AS trigger, CASE t.tgenabled WHEN 'O' THEN 'enabled' WHEN 'D' THEN 'DISABLED' ELSE t.tgenabled::text END AS state,
       (t.tgtype & 1) = 1 AS per_row, pg_get_triggerdef(t.oid) ~ 'TRUNCATE' AS truncate_guard
  FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
 WHERE NOT t.tgisinternal AND c.relname IN ('audit_log', 'audit_anchor_batches', 'audit_anchor_receipts', 'audit_anchor_events') ORDER BY 1, 2;
\echo '== Q3 table privileges (role x table); a blank means NO privilege'
SELECT r.rolname AS role,
       string_agg(c.relname || ':' || (SELECT string_agg(p, '+') FROM unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE']) p
                  WHERE has_table_privilege(r.rolname, c.oid, p)), '  ' ORDER BY c.relname) AS privileges
  FROM pg_roles r, pg_class c
 WHERE r.rolname IN ('clinical_audit_anchor','clinical_audit_verifier','clinical_app','clinical_web','clinical_worker','clinical_auth','clinical_retention','clinical_platform')
   AND c.relnamespace = 'public'::regnamespace AND c.relname IN ('audit_log','audit_anchor_batches','audit_anchor_receipts','audit_anchor_events')
   AND EXISTS (SELECT 1 FROM unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE']) p WHERE has_table_privilege(r.rolname, c.oid, p))
 GROUP BY r.rolname ORDER BY 1;
\echo '== Q3b column-level SELECT on audit_log (the verifier reads the audited columns only; has_table_privilege above does not see column grants)'
SELECT r.rolname AS role, string_agg(a.attname, ', ' ORDER BY a.attnum) AS selectable_columns
  FROM pg_roles r JOIN pg_attribute a ON a.attrelid = 'public.audit_log'::regclass AND a.attnum > 0 AND NOT a.attisdropped
 WHERE r.rolname IN ('clinical_audit_anchor','clinical_audit_verifier') AND has_column_privilege(r.rolname, 'public.audit_log', a.attname, 'SELECT')
 GROUP BY r.rolname ORDER BY 1;
\echo '== Q3c what the verifier / anchor roles can NOT do on audit_log'
SELECT r.rolname AS role, p AS privilege, has_table_privilege(r.rolname, 'public.audit_log', p) AS held
  FROM pg_roles r, unnest(ARRAY['INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER']) p
 WHERE r.rolname IN ('clinical_audit_anchor','clinical_audit_verifier') ORDER BY 1, 2;
\echo '== Q4 the six definer functions: owner, security definer, pinned search_path, who may EXECUTE'
SELECT p.proname, pg_get_userbyid(p.proowner) AS owner, p.prosecdef AS definer, p.proconfig AS config,
       (SELECT string_agg(r.rolname, ',' ORDER BY r.rolname) FROM pg_roles r WHERE has_function_privilege(r.rolname, p.oid, 'EXECUTE')
          AND r.rolname LIKE 'clinical\_%') AS executable_by_clinical_roles,
       has_function_privilege('public', p.oid, 'EXECUTE') AS public_can_execute
  FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND p.proname LIKE 'audit\_anchor\_%' ORDER BY 1;
\echo '== Q5 row-level security on audit_log: policies and the new verifier policy'
SELECT policyname, cmd, roles FROM pg_policies WHERE schemaname = 'public' AND tablename = 'audit_log' ORDER BY policyname;
\echo '== Q6 the two new roles: no login, no superuser, no inherited membership'
SELECT rolname, rolcanlogin AS can_login, rolsuper AS superuser, rolcreaterole, rolcreatedb, rolbypassrls,
       (SELECT count(*) FROM pg_auth_members m WHERE m.member = r.oid) AS member_of
  FROM pg_roles r WHERE rolname IN ('clinical_audit_anchor','clinical_audit_verifier') ORDER BY 1;
\echo '== Q7 audit_log sequence cache (must be 1 for the sealing guarantee)'
SELECT seqcache FROM pg_sequence WHERE seqrelid = 'public.audit_log_log_id_seq'::regclass;
\echo '== Q8 what a SUPERUSER can still do (the honest limit): disabling a trigger is allowed to the table owner / superuser'
SELECT 'owner of audit_log = ' || pg_get_userbyid(relowner) AS note FROM pg_class WHERE oid = 'public.audit_log'::regclass;
