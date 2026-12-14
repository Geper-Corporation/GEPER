-- ROLLBACK of 0056_pipeline_runs.sql. REFUSES while any pipeline run exists: each row is the record of which sequencer files a lab asked to
-- be run, by whom, and what came of it. To roll back deliberately: stop the pipeline starter, export the table, delete its rows as the table
-- owner, then run this file.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pipeline_runs) THEN
        RAISE EXCEPTION 'cannot roll back 0056: pipeline_runs holds lab pipeline runs. Stop the pipeline starter, export and remove them deliberately first.';
    END IF;
END $$;
DROP TABLE IF EXISTS pipeline_runs;
