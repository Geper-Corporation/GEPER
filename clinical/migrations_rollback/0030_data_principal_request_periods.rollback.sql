-- ROLLBACK of 0030_data_principal_request_periods.sql. Drops the period versions (the periods an organisation had set are lost: export them first)
-- and restores the single 90-day ceiling on every request. FAILS, by design and loudly, if a non-grievance request was recorded with a period
-- over 90 days: resolve or re-date those requests first. Roll the application back to the 0029-era service first.
ALTER TABLE data_principal_requests DROP CONSTRAINT IF EXISTS data_principal_requests_due_window;
ALTER TABLE data_principal_requests ADD CONSTRAINT data_principal_requests_due_within_90_days
    CHECK (due_by > submitted_at AND due_by <= submitted_at + INTERVAL '90 days');
DROP TABLE IF EXISTS data_principal_request_period_versions;
