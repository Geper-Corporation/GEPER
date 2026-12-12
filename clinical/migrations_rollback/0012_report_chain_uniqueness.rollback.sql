-- ROLLBACK of 0012_report_chain_uniqueness.sql. Drops the three unique indexes only; no row is changed. A report may then carry more than one retraction, and an amendment chain may fork, again.
DROP INDEX IF EXISTS public.report_retractions_one_per_report;
DROP INDEX IF EXISTS public.amendments_one_successor;
DROP INDEX IF EXISTS public.amendments_one_first_per_original;
