-- ROLLBACK of 0041_order_cancellation_reason.sql. Drops the recorded reasons (export first: pg_dump -t orders) and restores the
-- order transition guard as it was. The previous application release does not read the column.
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
ALTER TABLE orders DROP CONSTRAINT IF EXISTS orders_reason_only_when_cancelled;
ALTER TABLE orders DROP COLUMN IF EXISTS cancellation_reason;
