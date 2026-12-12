-- ROLLBACK of 0028_audit_log_anchoring.sql. Restores the catalogue to the state after 0027.
--
-- WHAT IT LOSES: the anchor LEDGER (`audit_anchor_batches`, `audit_anchor_receipts`, `audit_anchor_events`) is DROPPED. The audit rows in
-- `audit_log` are untouched. The signed anchors in external storage are untouched and CANNOT be removed by this file; they remain the
-- evidence of what the ledger held. Before rolling back, export the three tables (the verifier needs the batch rows to explain a gap).
-- WHAT IT ALSO DOES: removes the append-only TRIGGERS from audit_log, so after this the table is protected by privileges alone again
-- (QA-FINDING-003 reopens). Nothing here changes any row of any other table. The two roles are left in place (cluster-wide); revoke
-- their LOGIN or DROP ROLE them per the runbook. Every statement is IF EXISTS, so a repeat is harmless.
-- Run it only as the reverse of 0028: BEFORE any rollback of 0026 or earlier, and stop the sealing service first.

DROP TRIGGER IF EXISTS trg_audit_log_no_update   ON public.audit_log;
DROP TRIGGER IF EXISTS trg_audit_log_no_delete   ON public.audit_log;
DROP TRIGGER IF EXISTS trg_audit_log_no_truncate ON public.audit_log;
DROP POLICY IF EXISTS audit_verifier_read ON public.audit_log;
REVOKE ALL ON public.audit_log FROM clinical_audit_verifier;
DROP TABLE IF EXISTS public.audit_anchor_receipts;
DROP TABLE IF EXISTS public.audit_anchor_events;
DROP TABLE IF EXISTS public.audit_anchor_batches;
DROP FUNCTION IF EXISTS public.audit_anchor_seal(INTEGER);
DROP FUNCTION IF EXISTS public.audit_anchor_pending(TEXT);
DROP FUNCTION IF EXISTS public.audit_anchor_record_receipt(BIGINT, TEXT, TEXT, TEXT, TEXT, TEXT);
DROP FUNCTION IF EXISTS public.audit_anchor_record_event(BIGINT, TEXT, JSONB);
DROP FUNCTION IF EXISTS public.audit_anchor_status();
DROP FUNCTION IF EXISTS public.audit_anchor_recent_check(INTEGER);
DROP FUNCTION IF EXISTS public.audit_anchor_batch_digest(BIGINT, BIGINT, BIGINT, BIGINT, BIGINT, TEXT, TEXT, TIMESTAMPTZ);
DROP FUNCTION IF EXISTS public.audit_log_row_canonical(public.audit_log);
DROP FUNCTION IF EXISTS public.audit_anchor_field(TEXT);
DROP FUNCTION IF EXISTS public.audit_anchor_batches_chain();
DROP FUNCTION IF EXISTS public.audit_anchor_append_only();
DROP FUNCTION IF EXISTS public.audit_log_append_only();
