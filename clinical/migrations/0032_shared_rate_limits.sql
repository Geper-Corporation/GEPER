-- clinical/migrations/0032_shared_rate_limits.sql
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
-- BE-008: LOGIN THROTTLING THAT HOLDS ACROSS WORKERS AND INSTANCES. Until now every attempt counter lived in one process, so N uvicorn
-- workers (or N replicas) multiplied every limit by N and a restart cleared them. This adds ONE shared counter table and ONE function.
--
-- WHAT THIS ADDS
--   1. `rate_limit_windows`: one row per (scope, hashed key, fixed window) holding the number of attempts that window admitted.
--      The key is a SHA-256 of the throttled identity (source address, or account), computed by the application: no address is stored
--      in clear. (A hash of an IPv4 address is still guessable by enumeration: this is pseudonymised, not anonymous. Rows live for at
--      most two windows, then are deleted.) The table holds no organisation, no patient and no credential.
--   2. `rate_limit_hit(scope, key_hash, window_seconds, max_attempts)`: an atomic admit (insert-if-absent, then one conditional UPDATE). It takes the window from the DATABASE clock
--      (so workers with different clocks agree), admits the attempt only while the window's count is below the limit, and returns
--      0 (admitted) or the seconds until the window ends (refused). A refused attempt is NOT counted, so hammering a refused key does
--      not extend its lock-out. Exactly `max_attempts` of any number of concurrent callers are admitted: the row lock decides.
--      It also deletes a bounded handful of expired rows, so the table needs no cleanup job.
--
-- WHO MAY CALL IT. EXECUTE only to `clinical_auth` (the tenant process's credential-checking role) and `clinical_platform` (the operator
-- service). No role is given the table: the function is SECURITY DEFINER with a pinned search_path and can only count. It reads and
-- writes nothing else.
--
-- WHAT IT IS NOT. A fixed window admits up to twice the limit across a window boundary; the per-account lockout is unchanged and
-- sits behind it. It limits attempts; it is not a CAPTCHA or an anomaly detector.
--
-- ROLLBACK: clinical/migrations_rollback/0032_shared_rate_limits.rollback.sql (drops the function and the table; the application then
-- falls back to its in-process counters).
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

-- MIGRATION-ASSERT: to_regclass('public.rate_limit_windows') IS NOT NULL AND to_regprocedure('public.rate_limit_hit(text, text, integer, integer)') IS NOT NULL
-- MIGRATION-ASSERT: has_function_privilege('clinical_auth', 'public.rate_limit_hit(text, text, integer, integer)', 'EXECUTE') AND has_function_privilege('clinical_platform', 'public.rate_limit_hit(text, text, integer, integer)', 'EXECUTE')
-- MIGRATION-ASSERT: NOT has_function_privilege('clinical_web', 'public.rate_limit_hit(text, text, integer, integer)', 'EXECUTE') AND NOT has_function_privilege('clinical_worker', 'public.rate_limit_hit(text, text, integer, integer)', 'EXECUTE')
-- MIGRATION-ASSERT: NOT has_any_column_privilege('clinical_auth', 'public.rate_limit_windows', 'SELECT') AND NOT has_any_column_privilege('clinical_auth', 'public.rate_limit_windows', 'INSERT') AND NOT has_any_column_privilege('clinical_platform', 'public.rate_limit_windows', 'UPDATE') AND NOT has_table_privilege('clinical_web', 'public.rate_limit_windows', 'SELECT')

CREATE TABLE rate_limit_windows (
    scope        TEXT        NOT NULL CHECK (scope ~ '^[a-z_]{1,40}$'),
    key_hash     TEXT        NOT NULL CHECK (key_hash ~ '^[0-9a-f]{64}$'),
    window_start TIMESTAMPTZ NOT NULL,
    attempts     INTEGER     NOT NULL CHECK (attempts >= 0),
    PRIMARY KEY (scope, key_hash, window_start)
);
CREATE INDEX rate_limit_windows_by_start ON public.rate_limit_windows (scope, window_start);

CREATE FUNCTION public.rate_limit_hit(p_scope TEXT, p_key_hash TEXT, p_window_seconds INTEGER, p_max_attempts INTEGER)
RETURNS INTEGER
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_now     TIMESTAMPTZ := clock_timestamp();
    v_start   TIMESTAMPTZ;
    v_admitted INTEGER;
BEGIN
    IF p_window_seconds IS NULL OR p_window_seconds < 1 OR p_window_seconds > 86400 THEN
        RAISE EXCEPTION 'rate_limit_hit: window_seconds out of range' USING ERRCODE = '22023';
    END IF;
    IF p_max_attempts IS NULL OR p_max_attempts < 1 OR p_max_attempts > 1000000 THEN
        RAISE EXCEPTION 'rate_limit_hit: max_attempts out of range' USING ERRCODE = '22023';
    END IF;
    v_start := to_timestamp(floor(date_part('epoch', v_now) / p_window_seconds) * p_window_seconds);

    -- Atomic admit. The row for this (scope, key, window) is made to exist, then ONE UPDATE adds the attempt only while the count is below the limit: the
    -- UPDATE locks the row and re-reads its latest committed value, so concurrent callers cannot all take the last slot, and no row comes back once the window
    -- is full. (A row created at 0 and never admitted is possible only for a limit of 0, which the range check above refuses.)
    INSERT INTO public.rate_limit_windows (scope, key_hash, window_start, attempts)
    VALUES (p_scope, p_key_hash, v_start, 0)
    ON CONFLICT (scope, key_hash, window_start) DO NOTHING;

    UPDATE public.rate_limit_windows AS w
       SET attempts = w.attempts + 1
     WHERE w.scope = p_scope AND w.key_hash = p_key_hash AND w.window_start = v_start AND w.attempts < p_max_attempts
    RETURNING w.attempts INTO v_admitted;

    IF v_admitted IS NOT NULL THEN
        -- Housekeeping, bounded: about one admitted attempt in fifty removes up to 200 rows older than two windows of this scope.
        IF random() < 0.02 THEN
            DELETE FROM public.rate_limit_windows
             WHERE ctid IN (SELECT ctid FROM public.rate_limit_windows
                             WHERE scope = p_scope AND window_start < v_start - make_interval(secs => 2 * p_window_seconds)
                             LIMIT 200);
        END IF;
        RETURN 0;
    END IF;
    RETURN greatest(1, ceil(extract(epoch FROM (v_start + make_interval(secs => p_window_seconds) - v_now)))::INTEGER);
END;
$$;

REVOKE ALL ON public.rate_limit_windows FROM PUBLIC;
REVOKE ALL ON FUNCTION public.rate_limit_hit(TEXT, TEXT, INTEGER, INTEGER) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.rate_limit_hit(TEXT, TEXT, INTEGER, INTEGER) TO clinical_auth, clinical_platform;
