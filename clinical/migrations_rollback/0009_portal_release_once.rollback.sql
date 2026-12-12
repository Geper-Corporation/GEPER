-- ROLLBACK of 0009_portal_release_once.sql. Drops the unique index only; no row is changed. A report may then have more than one live patient-portal release event again.
DROP INDEX IF EXISTS public.release_events_portal_once;
