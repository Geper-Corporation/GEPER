-- ROLLBACK of 0011_consents_patient_scope_latest.sql. Drops the lookup index only; no row is changed. Consent look-ups are slower until it is built again (build it without blocking writers, as docs/CLINICAL_DEPLOYMENT.md describes, before re-running 0011).
DROP INDEX IF EXISTS public.consents_patient_scope_latest;
