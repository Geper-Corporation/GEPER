-- ROLLBACK of 0047_patient_detail_changes.sql. REFUSES while any change is recorded: each row is the only record of a patient's earlier details
-- and why they were corrected. To roll back deliberately: export the table, delete its rows as the table owner, then run this file.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM patient_detail_changes) THEN
        RAISE EXCEPTION 'cannot roll back 0047: patient_detail_changes holds corrections of patient details. Export and remove them deliberately first.';
    END IF;
END $$;
DROP TABLE IF EXISTS patient_detail_changes;
