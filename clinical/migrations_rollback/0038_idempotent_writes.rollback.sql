-- ROLLBACK of 0038_idempotent_writes.sql. Drops the remembered keys: a retry then runs again as a new request (which is how the system behaved before).
-- Nothing else refers to the table. Every statement is IF EXISTS.
DROP TABLE IF EXISTS public.idempotency_keys;
