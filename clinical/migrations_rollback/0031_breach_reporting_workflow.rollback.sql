-- ROLLBACK of 0031_breach_reporting_workflow.sql. Drops the breach-reporting ledger. DESTRUCTIVE: incident records, evidence hashes, prepared
-- reports and the recorded submissions and acknowledgements are LOST. Export them first (the CERT-In and DPDP record-keeping duties do not
-- end because the tables do). Roll the application back to the 0030-era service first.
DROP TABLE IF EXISTS breach_notice_deliveries;
DROP TABLE IF EXISTS breach_affected_persons;
DROP TABLE IF EXISTS breach_report_events;
DROP TABLE IF EXISTS breach_reports;
DROP TABLE IF EXISTS breach_evidence;
DROP TABLE IF EXISTS breach_incidents;
