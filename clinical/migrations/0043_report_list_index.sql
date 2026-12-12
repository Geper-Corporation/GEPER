-- clinical/migrations/0043_report_list_index.sql
-- Supports the staff report list (GET /review/reports): an organisation's reports, newest first, paged. ADDITIVE: one ordinary
-- B-tree index, no data change and no grant change. Without it the list sorts every report of the organisation on each page.
-- An operator with a large reports table can build the same index first with CREATE INDEX CONCURRENTLY under this name; the
-- migration then fails on the duplicate name, so drop that prebuilt copy or record the migration by hand after checking it.
-- ROLLBACK: clinical/migrations_rollback/0043_report_list_index.rollback.sql
--
-- MIGRATION-ASSERT: to_regclass('reports_org_created') IS NOT NULL

CREATE INDEX reports_org_created ON reports (org_id, created_at DESC, id DESC);
