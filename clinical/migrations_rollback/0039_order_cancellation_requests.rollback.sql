-- ROLLBACK of 0039_order_cancellation_requests.sql. Removes the order link and puts the earlier kind lists back. The earlier lists are restored
-- NOT VALID so that any `order_cancellation` rows that exist do not block the rollback; they stay readable but no new one can be written. The
-- link to the order is dropped with the column. Every statement is IF EXISTS.
ALTER TABLE public.data_principal_requests DROP CONSTRAINT IF EXISTS data_principal_requests_order_matches_kind;
ALTER TABLE public.data_principal_requests DROP CONSTRAINT IF EXISTS data_principal_requests_order_fk;
DROP INDEX IF EXISTS public.data_principal_requests_by_order;
ALTER TABLE public.data_principal_requests DROP COLUMN IF EXISTS order_id;
ALTER TABLE public.data_principal_requests DROP CONSTRAINT IF EXISTS data_principal_requests_kind_check;
ALTER TABLE public.data_principal_requests ADD CONSTRAINT data_principal_requests_kind_check
    CHECK (kind IN ('grievance', 'access', 'correction', 'erasure', 'consent_withdrawal', 'nomination', 'other')) NOT VALID;
ALTER TABLE public.data_principal_request_period_versions DROP CONSTRAINT IF EXISTS data_principal_request_period_versions_kind_check;
ALTER TABLE public.data_principal_request_period_versions ADD CONSTRAINT data_principal_request_period_versions_kind_check
    CHECK (kind IN ('grievance', 'access', 'correction', 'erasure', 'consent_withdrawal', 'nomination', 'other')) NOT VALID;
