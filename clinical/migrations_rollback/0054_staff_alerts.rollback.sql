-- ROLLBACK of 0054_staff_alerts.sql. Staff alerts are reminders, not records: the analysis request, the report and the order they point to
-- keep their own history and audit rows, so the table may be dropped with its rows.
-- NOTE: the application code of the same release writes this table when an order is placed, a report is submitted for sign-off and an
-- analysis fails (it carries on without it), and serves /alerts; roll the application back first.
DROP TABLE IF EXISTS staff_alerts;
