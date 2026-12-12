-- clinical/migrations/0041_order_cancellation_reason.sql
-- Why an order was cancelled, in the words the hospital chose to record. ADDITIVE: no row changes (every existing cancellation has
-- no reason, and the patient portal says so instead of guessing). The reason is shown to the patient it concerns, so it is
-- written for them, and it can be set only by the cancellation itself and never changed afterwards.
-- ROLLBACK: clinical/migrations_rollback/0041_order_cancellation_reason.rollback.sql
--
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('orders') AND attname = 'cancellation_reason' AND NOT attisdropped)
-- MIGRATION-ASSERT: has_column_privilege('clinical_web', 'orders', 'cancellation_reason', 'UPDATE')
-- MIGRATION-ASSERT: NOT has_column_privilege('clinical_web', 'orders', 'order_id', 'UPDATE')

ALTER TABLE orders ADD COLUMN cancellation_reason TEXT
    CONSTRAINT orders_cancellation_reason_length CHECK (cancellation_reason IS NULL OR char_length(btrim(cancellation_reason)) BETWEEN 1 AND 300);
ALTER TABLE orders ADD CONSTRAINT orders_reason_only_when_cancelled CHECK (cancellation_reason IS NULL OR state = 'cancelled');
GRANT UPDATE (cancellation_reason) ON orders TO clinical_web, clinical_worker;

-- The reason is part of the record of the cancellation: once an order is cancelled it is not rewritten.
CREATE OR REPLACE FUNCTION enforce_order_transitions() RETURNS TRIGGER AS $$
DECLARE
    old_rank INTEGER;
    new_rank INTEGER;
BEGIN
    IF NEW.order_id IS DISTINCT FROM OLD.order_id
       OR NEW.org_id IS DISTINCT FROM OLD.org_id
       OR NEW.patient_id IS DISTINCT FROM OLD.patient_id
       OR NEW.test_id IS DISTINCT FROM OLD.test_id
       OR NEW.required_scope IS DISTINCT FROM OLD.required_scope
       OR NEW.consent_id IS DISTINCT FROM OLD.consent_id
       OR NEW.ordered_by IS DISTINCT FROM OLD.ordered_by
       OR NEW.created_at IS DISTINCT FROM OLD.created_at
    THEN
        RAISE EXCEPTION 'orders: identity and provenance columns are immutable (order %)', OLD.order_id;
    END IF;
    IF OLD.state = 'cancelled' AND NEW.cancellation_reason IS DISTINCT FROM OLD.cancellation_reason THEN
        RAISE EXCEPTION 'orders: the reason a cancelled order was cancelled cannot change (order %)', OLD.order_id;
    END IF;
    IF NEW.state IS DISTINCT FROM OLD.state THEN
        IF OLD.state IN ('reported', 'closed', 'cancelled') THEN
            RAISE EXCEPTION 'orders: a % order cannot change state (order %)', OLD.state, OLD.order_id;
        END IF;
        IF NEW.state <> 'cancelled' THEN
            old_rank := CASE OLD.state WHEN 'draft' THEN 0 WHEN 'placed' THEN 1 WHEN 'sample_awaited' THEN 2 WHEN 'in_progress' THEN 3 ELSE 4 END;
            new_rank := CASE NEW.state WHEN 'draft' THEN 0 WHEN 'placed' THEN 1 WHEN 'sample_awaited' THEN 2 WHEN 'in_progress' THEN 3 ELSE 4 END;
            IF new_rank < old_rank THEN
                RAISE EXCEPTION 'orders: state cannot move backwards, % -> % (order %)', OLD.state, NEW.state, OLD.order_id;
            END IF;
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
