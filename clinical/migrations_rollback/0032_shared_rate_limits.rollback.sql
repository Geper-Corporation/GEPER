-- ROLLBACK of 0032_shared_rate_limits.sql. Drops the shared attempt counters (they hold only hashed keys and counts; nothing else refers to them).
-- The application then uses its in-process counters again (clinical/shared_throttle.py falls back by itself). Every statement is IF EXISTS.
DROP FUNCTION IF EXISTS public.rate_limit_hit(TEXT, TEXT, INTEGER, INTEGER);
DROP TABLE IF EXISTS public.rate_limit_windows;
