-- ROLLBACK of 0054_staff_computers.sql. REFUSES while any computer is recorded: each row is the record of which computers an Administrator
-- allowed for the staff side, by whom and when. Rolling back also switches the computer check off for every organisation (the code needs
-- the table). To roll back deliberately: export the table, delete its rows as the table owner, then run this file.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM staff_computers) THEN
        RAISE EXCEPTION 'cannot roll back 0054: staff_computers holds the registered hospital computers. Export and remove them deliberately first.';
    END IF;
END $$;
DROP TABLE IF EXISTS staff_computers;
