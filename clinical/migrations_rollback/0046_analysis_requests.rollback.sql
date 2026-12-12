-- ROLLBACK of 0046_analysis_requests.sql. REFUSES while any analysis request exists: each row is the record of what a lab asked to be analysed, by
-- whom, and what was sent. To roll back deliberately: stop the sender, export the table, delete its rows as the table owner, then run this file.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM analysis_requests) THEN
        RAISE EXCEPTION 'cannot roll back 0046: analysis_requests holds lab analysis requests. Stop the sender, export and remove them deliberately first.';
    END IF;
END $$;
DROP TABLE IF EXISTS analysis_requests;
