-- ROLLBACK of 0043_report_list_index.sql. Drops the sort index only; the report list still works, more slowly.
DROP INDEX IF EXISTS reports_org_created;
