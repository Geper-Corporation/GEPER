-- ROLLBACK of 0026_genomic_result_documents.sql. Restores the catalogue to the state after 0025 (privileges included) and touches no row of any
-- other table.
--
-- DESTRUCTIVE FOR THE NEW TABLE, BY DESIGN: it DROPS `genomic_result_documents`, so every stored analysis-layer result document is DISCARDED.
-- Export the table first if it holds any row (the documents are also on the pipeline's output disk, `<output>/genomic_results/`, for as long as
-- that is kept). The audit rows that recorded their storage and reads stay: audit_log is append-only.
-- Run it only as the reverse of 0026: roll 0026 back BEFORE any rollback of 0025 or earlier. Every statement is IF EXISTS, so a repeat is harmless.
-- Roll back the APPLICATION first (or together): the 0026-era service reads and writes this table.

-- the triggers go with the table; the function last (nothing depends on it once the table is gone)
DROP TABLE IF EXISTS public.genomic_result_documents;
DROP FUNCTION IF EXISTS public.genomic_result_documents_immutable();
