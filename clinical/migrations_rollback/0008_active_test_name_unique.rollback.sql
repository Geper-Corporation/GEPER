-- ROLLBACK of 0008_active_test_name_unique.sql. Drops the unique index only; no row is changed. Two active tests may then share a name within an organisation again.
DROP INDEX IF EXISTS public.tests_org_active_name_unique;
