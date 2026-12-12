-- ROLLBACK of 0035_sample_qc_failure_is_final.sql. REFUSES while ANY correction request exists: the requests and decisions are the only record that a
-- sample's failed QC verdict was once corrected (the sample itself then shows 'passed'), so dropping them would silently erase clinical history.
-- To roll back deliberately: export both tables, then delete their rows as the table owner, then run this file. Roll the application back to the
-- 0036-era service first.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM sample_qc_correction_requests) OR EXISTS (SELECT 1 FROM sample_qc_correction_decisions) THEN
        RAISE EXCEPTION 'cannot roll back 0037: sample_qc_correction_requests / _decisions hold correction history (QA-BUG-010). Export and remove it deliberately first.';
    END IF;
END $$;
DROP TRIGGER IF EXISTS trg_samples_failed_qc_is_final ON samples;
DROP FUNCTION IF EXISTS public.samples_failed_qc_is_final();
DROP TABLE IF EXISTS sample_qc_correction_decisions;
DROP TABLE IF EXISTS sample_qc_correction_requests;
DROP FUNCTION IF EXISTS public.qc_decision_two_person();
