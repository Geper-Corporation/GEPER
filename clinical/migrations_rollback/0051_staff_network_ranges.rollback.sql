-- ROLLBACK of 0051_staff_network_ranges.sql. REFUSES while any range is recorded: the rows are the record of which networks each hospital's
-- Administrator allowed, and when. To roll back deliberately: export the table, delete its rows as the table owner, then run this file.
-- NOTE: the application code of the same release reads this table on every staff request; roll the application back first.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM staff_network_ranges) THEN
        RAISE EXCEPTION 'cannot roll back 0051: staff_network_ranges holds hospital network ranges. Export and remove them deliberately first.';
    END IF;
END $$;
DROP TABLE IF EXISTS staff_network_ranges;
