-- ROLLBACK of 0036_patient_duplicate_decisions.sql. REFUSES while any duplicate decision exists: each row is the record of a clinician's reasoned
-- statement that two registrations are (or are not) the same person. To roll back deliberately: export the table, delete its rows as the table
-- owner, then run this file. Roll the application back to the 0037-era service first.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM patient_duplicate_decisions) THEN
        RAISE EXCEPTION 'cannot roll back 0036: patient_duplicate_decisions holds clinician decisions (QA-BUG-002). Export and remove them deliberately first.';
    END IF;
END $$;
DROP TABLE IF EXISTS patient_duplicate_decisions;
DROP INDEX IF EXISTS patients_org_dob_sex;
