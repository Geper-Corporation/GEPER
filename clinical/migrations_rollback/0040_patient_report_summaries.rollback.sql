-- ROLLBACK of 0040_patient_report_summaries.sql. REFUSES while any sealed summary exists: each row is the record of exactly what a patient could be shown
-- and who sealed it. To roll back deliberately: export the table, delete its rows as the table owner, then run this file. Roll the application back to
-- the 0039-era service first.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM patient_report_summaries) THEN
        RAISE EXCEPTION 'cannot roll back 0040: patient_report_summaries holds sealed patient summaries. Export and remove them deliberately first.';
    END IF;
END $$;
DROP TABLE IF EXISTS patient_report_summaries;
