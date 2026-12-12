-- clinical/migrations/0039_order_cancellation_requests.sql
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
-- A PATIENT CAN ASK FOR A TEST ORDER TO BE CANCELLED, AND STAFF DECIDE. The request is one more kind of Data Principal request (migration
-- 0027): the same record, the same acknowledged / resolved / rejected history, the same published response period. It adds one kind,
-- `order_cancellation`, and one nullable column, `order_id`, that names the order the patient is asking about. Submitting a request cancels
-- nothing: a member of staff reviews it and, if they agree, cancels the order through the existing staff route and then resolves the request.
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('data_principal_requests') AND attname = 'order_id' AND NOT attisdropped)
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'data_principal_requests_order_matches_kind')

ALTER TABLE data_principal_requests ADD COLUMN order_id UUID;

ALTER TABLE data_principal_requests DROP CONSTRAINT data_principal_requests_kind_check;
ALTER TABLE data_principal_requests ADD CONSTRAINT data_principal_requests_kind_check
    CHECK (kind IN ('grievance', 'access', 'correction', 'erasure', 'consent_withdrawal', 'nomination', 'other', 'order_cancellation'));

-- an order cancellation names its order; no other kind does
ALTER TABLE data_principal_requests ADD CONSTRAINT data_principal_requests_order_matches_kind
    CHECK ((kind = 'order_cancellation') = (order_id IS NOT NULL));
ALTER TABLE data_principal_requests ADD CONSTRAINT data_principal_requests_order_fk
    FOREIGN KEY (org_id, order_id) REFERENCES orders (org_id, order_id);
CREATE INDEX data_principal_requests_by_order ON data_principal_requests (org_id, order_id) WHERE order_id IS NOT NULL;

ALTER TABLE data_principal_request_period_versions DROP CONSTRAINT data_principal_request_period_versions_kind_check;
ALTER TABLE data_principal_request_period_versions ADD CONSTRAINT data_principal_request_period_versions_kind_check
    CHECK (kind IN ('grievance', 'access', 'correction', 'erasure', 'consent_withdrawal', 'nomination', 'other', 'order_cancellation'));
