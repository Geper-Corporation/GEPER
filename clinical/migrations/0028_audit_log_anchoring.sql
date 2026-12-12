-- clinical/migrations/0028_audit_log_anchoring.sql
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
-- AUDIT-LOG TAMPER EVIDENCE (QA-FINDING-003, tracked as QA-BUG-003): append-only triggers on `audit_log`, an ordered batch ledger the
-- database seals, and the two least-privilege roles that seal and verify it. The ledger is only HALF of the control: the signed
-- copies of each batch live OUTSIDE PostgreSQL (clinical/audit_anchor*.py; docs/AUDIT_LOG_EXTERNAL_ANCHOR_DESIGN.md), and that external
-- copy is the only part a PostgreSQL superuser cannot rewrite. GEPER prepares and tests this package; nothing here is approved or
-- assessed, and no database but scratch ones has run it.
--
-- WHAT THIS ADDS
--   1. BEFORE UPDATE / BEFORE DELETE (row) and BEFORE TRUNCATE (statement) triggers on `audit_log` that refuse for everyone. Until now the
--      protection was grants only, so the table owner could rewrite history without any trigger firing.
--   2. `audit_anchor_batches`: one immutable row per sealed, ordered, contiguous range of audit_log rows -- (after_log_id, last_log_id] --
--      with the row count, a digest over the range, the previous batch's digest (a hash chain) and the sealing time.
--      `audit_anchor_receipts`: one immutable row per (batch, external store) saying the signed anchor was written there.
--      `audit_anchor_events`: an immutable log of publish failures, lag and conflict alarms. All three are append-only (same triggers).
--      A batch with no receipt is, by definition, PENDING: nothing is ever "marked failed" or deleted, so no event can vanish.
--   3. Two NOLOGIN roles (the DBA grants LOGIN):
--        clinical_audit_anchor   -- the sealing service. EXECUTE on six `audit_anchor_*` functions and SELECT on the three ledger tables.
--                                   NO privilege of any kind on `audit_log` or on any patient or tenant table, and no row policy.
--        clinical_audit_verifier -- the auditor. SELECT on `audit_log` (every organisation: that is what an audit is) and on the ledger.
--                                   NOT used by the sealing service. It exists so the independent verifier needs no superuser.
--   4. Seven SECURITY DEFINER functions (`audit_anchor_*` and the row-canonical form). The sealing service never sees an audit row's
--      content: it receives counts, ids and digests.
--
-- WHAT IT DOES NOT AND CANNOT DO. A PostgreSQL superuser, the table owner, and anyone who can `ALTER TABLE ... DISABLE TRIGGER`, set
-- `session_replication_role = replica`, redefine these functions or rewrite the ledger tables can still change this database. Nothing
-- in PostgreSQL stops them. What changes is that the change is DETECTED: every sealed batch is signed with a key the database
-- administrator does not hold and written to storage the database administrator cannot rewrite, and the independent verifier compares
-- the live table with those copies. Rows written after the newest anchor, and rows altered BEFORE they were sealed, are not covered.
--
-- ORDERING GUARANTEE THE SEALER RELIES ON (and why it checks it). log_id is a BIGSERIAL, so ids are assigned in the order of nextval()
-- but become visible in the order of COMMIT. A batch must never be cut below an id that a still-open transaction holds. The sealing
-- function (a) reads the highest visible id it will seal to, then (b) checks `pg_locks` for any other backend holding a row-exclusive
-- lock on audit_log (every in-flight INSERT holds one from the start of its statement until commit) and seals NOTHING while one exists.
-- An id handed out after (b) is larger than the bound read at (a). The check needs the sequence to have CACHE 1 (a larger cache lets one
-- session hold ids below another's); the migration refuses otherwise.
--
-- ROLLBACK: clinical/migrations_rollback/0028_audit_log_anchoring.rollback.sql (drops the three tables, the functions, the triggers and
-- the two roles' privileges; the roles themselves are left in place -- they are cluster-wide). It loses the ledger, NOT the audit rows.
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

-- MIGRATION-ASSERT: to_regclass('public.audit_anchor_batches') IS NOT NULL AND to_regclass('public.audit_anchor_receipts') IS NOT NULL AND to_regclass('public.audit_anchor_events') IS NOT NULL
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_trigger t WHERE t.tgrelid = to_regclass('public.audit_log') AND NOT t.tgisinternal AND t.tgenabled = 'O' AND t.tgfoid = to_regprocedure('public.audit_log_append_only()')) = 3
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_trigger t WHERE t.tgrelid IN (to_regclass('public.audit_anchor_batches'), to_regclass('public.audit_anchor_receipts'), to_regclass('public.audit_anchor_events')) AND NOT t.tgisinternal AND t.tgenabled = 'O' AND t.tgfoid = to_regprocedure('public.audit_anchor_append_only()')) = 9
-- MIGRATION-ASSERT: NOT has_any_column_privilege('clinical_audit_anchor', 'public.audit_log', 'SELECT') AND NOT has_any_column_privilege('clinical_audit_anchor', 'public.audit_log', 'INSERT') AND NOT has_any_column_privilege('clinical_audit_anchor', 'public.audit_log', 'UPDATE') AND NOT has_table_privilege('clinical_audit_anchor', 'public.audit_log', 'DELETE') AND NOT has_table_privilege('clinical_audit_anchor', 'public.audit_log', 'TRUNCATE') AND NOT has_table_privilege('clinical_audit_anchor', 'public.audit_log', 'TRIGGER')
-- MIGRATION-ASSERT: NOT has_table_privilege('clinical_audit_anchor', 'public.patients', 'SELECT') AND NOT has_any_column_privilege('clinical_audit_anchor', 'public.reports', 'SELECT') AND NOT has_any_column_privilege('clinical_audit_anchor', 'public.users', 'SELECT') AND NOT has_any_column_privilege('clinical_audit_anchor', 'public.genomic_result_documents', 'SELECT')
-- MIGRATION-ASSERT: NOT has_any_column_privilege('clinical_audit_anchor', 'public.audit_anchor_batches', 'INSERT') AND NOT has_any_column_privilege('clinical_audit_anchor', 'public.audit_anchor_batches', 'UPDATE') AND NOT has_table_privilege('clinical_audit_anchor', 'public.audit_anchor_batches', 'DELETE') AND NOT has_table_privilege('clinical_audit_anchor', 'public.audit_anchor_batches', 'TRUNCATE') AND NOT has_any_column_privilege('clinical_audit_anchor', 'public.audit_anchor_receipts', 'INSERT') AND NOT has_any_column_privilege('clinical_audit_anchor', 'public.audit_anchor_events', 'INSERT')
-- MIGRATION-ASSERT: NOT has_any_column_privilege('clinical_audit_verifier', 'public.audit_log', 'INSERT') AND NOT has_any_column_privilege('clinical_audit_verifier', 'public.audit_log', 'UPDATE') AND NOT has_table_privilege('clinical_audit_verifier', 'public.audit_log', 'DELETE') AND NOT has_table_privilege('clinical_audit_verifier', 'public.audit_log', 'TRUNCATE') AND NOT has_table_privilege('clinical_audit_verifier', 'public.audit_log', 'TRIGGER') AND NOT has_table_privilege('clinical_audit_verifier', 'public.patients', 'SELECT') AND NOT has_any_column_privilege('clinical_audit_verifier', 'public.reports', 'SELECT')
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND p.proname IN ('audit_anchor_seal', 'audit_anchor_pending', 'audit_anchor_record_receipt', 'audit_anchor_record_event', 'audit_anchor_status', 'audit_anchor_recent_check') AND p.prosecdef AND p.proconfig::text LIKE '%search_path=pg_catalog, public, pg_temp%' AND has_function_privilege('clinical_audit_anchor', p.oid, 'EXECUTE') AND NOT has_function_privilege('clinical_web', p.oid, 'EXECUTE') AND NOT has_function_privilege('clinical_app', p.oid, 'EXECUTE') AND NOT has_function_privilege('clinical_retention', p.oid, 'EXECUTE') AND NOT has_function_privilege('clinical_platform', p.oid, 'EXECUTE')) = 6
-- MIGRATION-ASSERT: NOT has_table_privilege('clinical_web', 'public.audit_anchor_batches', 'SELECT') AND NOT has_table_privilege('clinical_worker', 'public.audit_anchor_receipts', 'SELECT') AND NOT has_table_privilege('clinical_app', 'public.audit_anchor_events', 'SELECT') AND NOT has_table_privilege('clinical_platform', 'public.audit_anchor_batches', 'SELECT')
-- MIGRATION-ASSERT: EXISTS (SELECT 1 FROM pg_policies WHERE schemaname = 'public' AND tablename = 'audit_log' AND policyname = 'audit_verifier_read' AND roles = '{clinical_audit_verifier}' AND cmd = 'SELECT')
-- MIGRATION-ASSERT: (SELECT seqcache FROM pg_sequence WHERE seqrelid = 'public.audit_log_log_id_seq'::regclass) = 1

-- ─── preflight: refuse, and change nothing, if what this file builds on is not there or something stands in its way ─────────────────
DO $$
DECLARE
    missing TEXT;
    r TEXT;
BEGIN
    SELECT string_agg(x, ', ') INTO missing
      FROM unnest(ARRAY['clinical_web', 'clinical_worker', 'clinical_auth', 'clinical_app', 'clinical_retention', 'clinical_platform']) AS x
     WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = x);
    IF missing IS NOT NULL THEN
        RAISE EXCEPTION 'migration 0028 refused: role(s) % do not exist (migrations 0022-0024 first); nothing was changed', missing;
    END IF;
    IF to_regclass('public.audit_log') IS NULL OR to_regclass('public.audit_log_log_id_seq') IS NULL THEN
        RAISE EXCEPTION 'migration 0028 refused: audit_log or its sequence does not exist; nothing was changed';
    END IF;
    IF (SELECT seqcache FROM pg_sequence WHERE seqrelid = 'public.audit_log_log_id_seq'::regclass) <> 1 THEN
        RAISE EXCEPTION 'migration 0028 refused: audit_log_log_id_seq has CACHE <> 1, so ids can become visible out of order across sessions and the sealing guarantee would not hold (ALTER SEQUENCE public.audit_log_log_id_seq CACHE 1, then rerun); nothing was changed';
    END IF;
    IF to_regclass('public.audit_anchor_batches') IS NOT NULL OR to_regclass('public.audit_anchor_receipts') IS NOT NULL
       OR to_regclass('public.audit_anchor_events') IS NOT NULL OR to_regprocedure('public.audit_log_append_only()') IS NOT NULL THEN
        RAISE EXCEPTION 'migration 0028 refused: an audit_anchor_* relation or audit_log_append_only() already exists outside the migration mechanism; nothing was changed';
    END IF;
    FOREACH r IN ARRAY ARRAY['clinical_audit_anchor', 'clinical_audit_verifier'] LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
            BEGIN
                EXECUTE format('CREATE ROLE %I NOLOGIN', r);
            EXCEPTION WHEN insufficient_privilege THEN
                RAISE EXCEPTION 'role % does not exist and this role cannot create it: create it (CREATE ROLE % NOLOGIN) and rerun', r, r;
            END;
        END IF;
    END LOOP;
END
$$;

-- ─── 1. audit_log is append-only for EVERY role, not just the ones without a grant ───────────────────────────────────────────────
CREATE FUNCTION public.audit_log_append_only() RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION 'audit_log is append-only: % is refused (a correction is a new row)', TG_OP USING ERRCODE = '55000';
END $$;
CREATE TRIGGER trg_audit_log_no_update   BEFORE UPDATE   ON public.audit_log FOR EACH ROW       EXECUTE FUNCTION public.audit_log_append_only();
CREATE TRIGGER trg_audit_log_no_delete   BEFORE DELETE   ON public.audit_log FOR EACH ROW       EXECUTE FUNCTION public.audit_log_append_only();
CREATE TRIGGER trg_audit_log_no_truncate BEFORE TRUNCATE ON public.audit_log FOR EACH STATEMENT EXECUTE FUNCTION public.audit_log_append_only();

CREATE FUNCTION public.audit_anchor_append_only() RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION '%: rows are append-only; % is refused', TG_TABLE_NAME, TG_OP USING ERRCODE = '55000';
END $$;

-- ─── 2. the ledger ────────────────────────────────────────────────────────────────────────────────────────────────────────────────
-- Not tenant data: ids, counts, digests and times only. No organisation, user, resource or content column, so there is nothing to isolate.
CREATE TABLE audit_anchor_batches (
    seq               BIGINT      PRIMARY KEY CHECK (seq >= 1),
    -- the batch covers every audit_log row with after_log_id < log_id <= last_log_id (ids missing from it were never committed)
    after_log_id      BIGINT      NOT NULL CHECK (after_log_id >= 0),
    first_log_id      BIGINT      NOT NULL,
    last_log_id       BIGINT      NOT NULL,
    row_count         BIGINT      NOT NULL CHECK (row_count >= 1),
    range_digest      CHAR(64)    NOT NULL CHECK (range_digest      ~ '^[0-9a-f]{64}$'),
    prev_batch_digest CHAR(64)    NOT NULL CHECK (prev_batch_digest ~ '^[0-9a-f]{64}$'),
    batch_digest      CHAR(64)    NOT NULL UNIQUE CHECK (batch_digest ~ '^[0-9a-f]{64}$'),
    sealed_at         TIMESTAMPTZ NOT NULL,
    CONSTRAINT aab_ids_ordered CHECK (after_log_id < first_log_id AND first_log_id <= last_log_id),
    CONSTRAINT aab_count_fits  CHECK (row_count <= last_log_id - after_log_id)
);
CREATE TABLE audit_anchor_receipts (
    receipt_id    BIGSERIAL   PRIMARY KEY,
    seq           BIGINT      NOT NULL REFERENCES public.audit_anchor_batches (seq),
    store_id      TEXT        NOT NULL CHECK (length(store_id) BETWEEN 1 AND 300),
    object_key    TEXT        NOT NULL CHECK (length(object_key) BETWEEN 1 AND 1000),
    version_id    TEXT        NOT NULL CHECK (length(version_id) BETWEEN 1 AND 1000),
    object_sha256 CHAR(64)    NOT NULL CHECK (object_sha256 ~ '^[0-9a-f]{64}$'),
    signing_key_id TEXT       NOT NULL CHECK (length(signing_key_id) BETWEEN 1 AND 200),
    published_at  TIMESTAMPTZ NOT NULL,
    CONSTRAINT aar_one_per_store UNIQUE (seq, store_id)
);
CREATE TABLE audit_anchor_events (
    event_id    BIGSERIAL   PRIMARY KEY,
    seq         BIGINT,
    kind        TEXT        NOT NULL CHECK (kind IN (
        'seal_busy', 'publish_failed', 'publish_conflict', 'publish_adopted', 'late_rows_detected', 'anchor_lag', 'publish_backlog',
        'table_behind_anchor', 'verification_failed', 'store_unreachable', 'configuration_problem')),
    detail      JSONB       NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(detail) = 'object' AND octet_length(detail::text) <= 8192),
    recorded_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX aae_recorded ON public.audit_anchor_events (recorded_at);

CREATE TRIGGER trg_aab_append_only_u BEFORE UPDATE   ON public.audit_anchor_batches  FOR EACH ROW       EXECUTE FUNCTION public.audit_anchor_append_only();
CREATE TRIGGER trg_aab_append_only_d BEFORE DELETE   ON public.audit_anchor_batches  FOR EACH ROW       EXECUTE FUNCTION public.audit_anchor_append_only();
CREATE TRIGGER trg_aab_append_only_t BEFORE TRUNCATE ON public.audit_anchor_batches  FOR EACH STATEMENT EXECUTE FUNCTION public.audit_anchor_append_only();
CREATE TRIGGER trg_aar_append_only_u BEFORE UPDATE   ON public.audit_anchor_receipts FOR EACH ROW       EXECUTE FUNCTION public.audit_anchor_append_only();
CREATE TRIGGER trg_aar_append_only_d BEFORE DELETE   ON public.audit_anchor_receipts FOR EACH ROW       EXECUTE FUNCTION public.audit_anchor_append_only();
CREATE TRIGGER trg_aar_append_only_t BEFORE TRUNCATE ON public.audit_anchor_receipts FOR EACH STATEMENT EXECUTE FUNCTION public.audit_anchor_append_only();
CREATE TRIGGER trg_aae_append_only_u BEFORE UPDATE   ON public.audit_anchor_events   FOR EACH ROW       EXECUTE FUNCTION public.audit_anchor_append_only();
CREATE TRIGGER trg_aae_append_only_d BEFORE DELETE   ON public.audit_anchor_events   FOR EACH ROW       EXECUTE FUNCTION public.audit_anchor_append_only();
CREATE TRIGGER trg_aae_append_only_t BEFORE TRUNCATE ON public.audit_anchor_events   FOR EACH STATEMENT EXECUTE FUNCTION public.audit_anchor_append_only();

-- the chain: each batch continues exactly where the last one stopped (the only writer is audit_anchor_seal, which holds the advisory lock)
CREATE FUNCTION public.audit_anchor_batches_chain() RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE v_prev public.audit_anchor_batches%ROWTYPE;
BEGIN
    SELECT * INTO v_prev FROM public.audit_anchor_batches ORDER BY seq DESC LIMIT 1;
    IF NOT FOUND THEN
        IF NEW.seq <> 1 OR NEW.after_log_id <> 0 OR NEW.prev_batch_digest <> repeat('0', 64) THEN
            RAISE EXCEPTION 'audit_anchor_batches: the first batch must be seq 1, after_log_id 0, with the zero previous digest' USING ERRCODE = '23514';
        END IF;
    ELSIF NEW.seq <> v_prev.seq + 1 OR NEW.after_log_id <> v_prev.last_log_id OR NEW.prev_batch_digest <> v_prev.batch_digest
          OR NEW.sealed_at < v_prev.sealed_at THEN
        RAISE EXCEPTION 'audit_anchor_batches: batch % does not continue batch % (seq, range, digest chain and time must follow on)', NEW.seq, v_prev.seq USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER trg_aab_chain BEFORE INSERT ON public.audit_anchor_batches FOR EACH ROW EXECUTE FUNCTION public.audit_anchor_batches_chain();

-- ─── 3. the canonical form of an audit row (the one both the sealer and the independent verifier hash) ───────────────────────────
-- Every field is length-prefixed in UTF-8 bytes (NULL is '-'), so no value can shift a field boundary; the timestamp is UTC to the
-- microsecond. The verifier in clinical/audit_anchor.py rebuilds this byte for byte from raw columns and hashes it in Python, so it
-- does NOT depend on this function being unmodified; a test pins the two together.
CREATE FUNCTION public.audit_anchor_field(v TEXT) RETURNS TEXT
LANGUAGE sql IMMUTABLE PARALLEL SAFE
SET search_path = pg_catalog, public, pg_temp
AS $$ SELECT CASE WHEN v IS NULL THEN '-' ELSE pg_catalog.octet_length(pg_catalog.convert_to(v, 'UTF8'))::text || ':' || v END $$;

CREATE FUNCTION public.audit_log_row_canonical(a public.audit_log) RETURNS TEXT
LANGUAGE sql STABLE
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT 'geper-audit-row/1'
        || E'\n' || public.audit_anchor_field(a.log_id::text)
        || E'\n' || public.audit_anchor_field(a.org_id::text)
        || E'\n' || public.audit_anchor_field(a.user_id::text)
        || E'\n' || public.audit_anchor_field(pg_catalog.to_char(a."timestamp" AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'))
        || E'\n' || public.audit_anchor_field(a.actor_role)
        || E'\n' || public.audit_anchor_field(a.action)
        || E'\n' || public.audit_anchor_field(a.resource_type)
        || E'\n' || public.audit_anchor_field(a.resource_id)
        || E'\n' || public.audit_anchor_field(a.outcome)
        || E'\n' || public.audit_anchor_field(a.details::text)
        || E'\n' || public.audit_anchor_field(a.ip_address::text)
$$;

-- ─── 4. the functions the sealing service may call ───────────────────────────────────────────────────────────────────────────────
-- Seal the next contiguous range, if it is safe to. status: 'sealed' | 'nothing' (no new committed rows) | 'busy' (an INSERT into audit_log
-- is in flight, retry shortly) | 'locked' (another sealer holds the advisory lock). The caller runs it in READ COMMITTED.
CREATE FUNCTION public.audit_anchor_seal(p_max_rows INTEGER DEFAULT 50000)
RETURNS TABLE (status TEXT, seq BIGINT, after_log_id BIGINT, first_log_id BIGINT, last_log_id BIGINT, row_count BIGINT,
               range_digest TEXT, prev_batch_digest TEXT, batch_digest TEXT, sealed_at TIMESTAMPTZ)
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE
    v_prev   public.audit_anchor_batches%ROWTYPE;
    v_after  BIGINT;
    v_hi     BIGINT;
    v_busy   INTEGER;
    v_count  BIGINT;
    v_first  BIGINT;
    v_last   BIGINT;
    v_range  TEXT;
    v_prevd  TEXT;
    v_now    TIMESTAMPTZ;
    v_seq    BIGINT;
    v_bd     TEXT;
BEGIN
    IF p_max_rows IS NULL OR p_max_rows < 1 OR p_max_rows > 1000000 THEN
        RAISE EXCEPTION 'audit_anchor_seal: p_max_rows must be between 1 and 1000000' USING ERRCODE = '22023';
    END IF;
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'audit_anchor_seal: run it in READ COMMITTED (it relies on each statement taking a fresh snapshot)' USING ERRCODE = '25000';
    END IF;
    IF (SELECT s.seqcache FROM pg_catalog.pg_sequence s WHERE s.seqrelid = 'public.audit_log_log_id_seq'::regclass) <> 1 THEN
        RAISE EXCEPTION 'audit_anchor_seal: audit_log_log_id_seq has CACHE <> 1; refusing to seal' USING ERRCODE = '55000';
    END IF;
    IF NOT pg_catalog.pg_try_advisory_xact_lock(7027001) THEN
        RETURN QUERY SELECT 'locked'::text, NULL::bigint, NULL::bigint, NULL::bigint, NULL::bigint, NULL::bigint, NULL::text, NULL::text, NULL::text, NULL::timestamptz;
        RETURN;
    END IF;

    SELECT * INTO v_prev FROM public.audit_anchor_batches b ORDER BY b.seq DESC LIMIT 1;
    v_after := COALESCE(v_prev.last_log_id, 0);
    v_prevd := COALESCE(v_prev.batch_digest, pg_catalog.repeat('0', 64));

    -- (a) the highest committed id we will seal to
    SELECT pg_catalog.max(s.log_id) INTO v_hi
      FROM (SELECT a.log_id FROM public.audit_log a WHERE a.log_id > v_after ORDER BY a.log_id LIMIT p_max_rows) s;
    IF v_hi IS NULL THEN
        RETURN QUERY SELECT 'nothing'::text, NULL::bigint, NULL::bigint, NULL::bigint, NULL::bigint, NULL::bigint, NULL::text, NULL::text, NULL::text, NULL::timestamptz;
        RETURN;
    END IF;
    -- (b) no other transaction may be in the middle of an INSERT into audit_log (it could still commit an id below v_hi)
    SELECT pg_catalog.count(*)::integer INTO v_busy
      FROM pg_catalog.pg_locks l
     WHERE l.locktype = 'relation' AND l.relation = 'public.audit_log'::regclass AND l.granted
       AND l.mode IN ('RowExclusiveLock', 'ShareRowExclusiveLock', 'ExclusiveLock', 'AccessExclusiveLock')
       AND l.pid IS DISTINCT FROM pg_catalog.pg_backend_pid();
    IF v_busy > 0 THEN
        RETURN QUERY SELECT 'busy'::text, NULL::bigint, NULL::bigint, NULL::bigint, NULL::bigint, NULL::bigint, NULL::text, NULL::text, NULL::text, NULL::timestamptz;
        RETURN;
    END IF;

    -- (c) read the range with a fresh snapshot, now that nothing below v_hi can still arrive
    SELECT pg_catalog.count(*), pg_catalog.min(x.log_id), pg_catalog.max(x.log_id),
           pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
               pg_catalog.string_agg(x.log_id::text || ':' || x.d, E'\n' ORDER BY x.log_id) || E'\n', 'UTF8')), 'hex')
      INTO v_count, v_first, v_last, v_range
      FROM (SELECT a.log_id, pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(public.audit_log_row_canonical(a), 'UTF8')), 'hex') AS d
              FROM public.audit_log a WHERE a.log_id > v_after AND a.log_id <= v_hi) x;
    IF v_count IS NULL OR v_count < 1 THEN
        RETURN QUERY SELECT 'nothing'::text, NULL::bigint, NULL::bigint, NULL::bigint, NULL::bigint, NULL::bigint, NULL::text, NULL::text, NULL::text, NULL::timestamptz;
        RETURN;
    END IF;

    v_now := pg_catalog.clock_timestamp();
    IF v_prev.sealed_at IS NOT NULL AND v_now < v_prev.sealed_at THEN
        v_now := v_prev.sealed_at;   -- the database clock went backwards: keep the ledger monotonic
    END IF;
    v_seq := COALESCE(v_prev.seq, 0) + 1;
    v_bd := public.audit_anchor_batch_digest(v_seq, v_after, v_first, v_last, v_count, v_range, v_prevd, v_now);
    INSERT INTO public.audit_anchor_batches (seq, after_log_id, first_log_id, last_log_id, row_count, range_digest, prev_batch_digest, batch_digest, sealed_at)
         VALUES (v_seq, v_after, v_first, v_last, v_count, v_range, v_prevd, v_bd, v_now);
    RETURN QUERY SELECT 'sealed'::text, v_seq, v_after, v_first, v_last, v_count, v_range, v_prevd, v_bd, v_now;
END $$;

-- the canonical header the signature covers; clinical/audit_anchor.py rebuilds it identically
CREATE FUNCTION public.audit_anchor_batch_digest(p_seq BIGINT, p_after BIGINT, p_first BIGINT, p_last BIGINT, p_count BIGINT,
                                                 p_range TEXT, p_prev TEXT, p_sealed TIMESTAMPTZ) RETURNS TEXT
LANGUAGE sql STABLE
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
           'geper-audit-batch/1' || E'\n' || 'seq=' || p_seq || E'\n' || 'after_log_id=' || p_after || E'\n' || 'first_log_id=' || p_first || E'\n'
        || 'last_log_id=' || p_last || E'\n' || 'row_count=' || p_count || E'\n' || 'range_digest=' || p_range || E'\n'
        || 'prev_batch_digest=' || p_prev || E'\n'
        || 'sealed_at_us=' || (extract(epoch FROM p_sealed) * 1000000)::numeric(40, 0)::text, 'UTF8')), 'hex')
$$;

-- batches with no receipt for this store, oldest first (the publisher retries these; a failure never removes one)
CREATE FUNCTION public.audit_anchor_pending(p_store_id TEXT)
RETURNS TABLE (seq BIGINT, after_log_id BIGINT, first_log_id BIGINT, last_log_id BIGINT, row_count BIGINT, range_digest TEXT,
               prev_batch_digest TEXT, batch_digest TEXT, sealed_at TIMESTAMPTZ)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT b.seq, b.after_log_id, b.first_log_id, b.last_log_id, b.row_count, b.range_digest::text, b.prev_batch_digest::text, b.batch_digest::text, b.sealed_at
      FROM public.audit_anchor_batches b
     WHERE NOT EXISTS (SELECT 1 FROM public.audit_anchor_receipts r WHERE r.seq = b.seq AND r.store_id = p_store_id)
     ORDER BY b.seq
$$;

-- idempotent: recording the SAME receipt again is a no-op, a DIFFERENT one for the same (seq, store) is refused and raised
CREATE FUNCTION public.audit_anchor_record_receipt(p_seq BIGINT, p_store_id TEXT, p_object_key TEXT, p_version_id TEXT, p_object_sha256 TEXT, p_signing_key_id TEXT)
RETURNS BOOLEAN
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
DECLARE v_existing public.audit_anchor_receipts%ROWTYPE;
BEGIN
    SELECT * INTO v_existing FROM public.audit_anchor_receipts r WHERE r.seq = p_seq AND r.store_id = p_store_id;
    IF FOUND THEN
        IF v_existing.object_key = p_object_key AND v_existing.version_id = p_version_id AND v_existing.object_sha256 = p_object_sha256 THEN
            RETURN FALSE;
        END IF;
        RAISE EXCEPTION 'audit_anchor_record_receipt: batch % already has a different receipt in %', p_seq, p_store_id USING ERRCODE = '23505';
    END IF;
    INSERT INTO public.audit_anchor_receipts (seq, store_id, object_key, version_id, object_sha256, signing_key_id, published_at)
         VALUES (p_seq, p_store_id, p_object_key, p_version_id, p_object_sha256, p_signing_key_id, pg_catalog.clock_timestamp());
    RETURN TRUE;
END $$;

CREATE FUNCTION public.audit_anchor_record_event(p_seq BIGINT, p_kind TEXT, p_detail JSONB) RETURNS BIGINT
LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    INSERT INTO public.audit_anchor_events (seq, kind, detail, recorded_at)
         VALUES (p_seq, p_kind, COALESCE(p_detail, '{}'::jsonb), pg_catalog.clock_timestamp()) RETURNING event_id
$$;

-- one row of facts for the lag and health checks. No audit row content: ids, counts and times.
CREATE FUNCTION public.audit_anchor_status()
RETURNS TABLE (last_seq BIGINT, last_sealed_log_id BIGINT, last_sealed_at TIMESTAMPTZ, max_log_id BIGINT, unanchored_rows BIGINT,
               oldest_unanchored_at TIMESTAMPTZ, unpublished_batches BIGINT, oldest_unpublished_at TIMESTAMPTZ, db_now TIMESTAMPTZ)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    WITH lb AS (SELECT b.seq, b.last_log_id, b.sealed_at FROM public.audit_anchor_batches b ORDER BY b.seq DESC LIMIT 1),
         lim  AS (SELECT COALESCE((SELECT last_log_id FROM lb), 0) AS id)
    SELECT (SELECT seq FROM lb), (SELECT id FROM lim), (SELECT sealed_at FROM lb),
           (SELECT pg_catalog.max(a.log_id) FROM public.audit_log a),
           (SELECT pg_catalog.count(*) FROM public.audit_log a WHERE a.log_id > (SELECT id FROM lim)),
           (SELECT a."timestamp" FROM public.audit_log a WHERE a.log_id > (SELECT id FROM lim) ORDER BY a.log_id LIMIT 1),
           (SELECT pg_catalog.count(*) FROM public.audit_anchor_batches b WHERE NOT EXISTS (SELECT 1 FROM public.audit_anchor_receipts r WHERE r.seq = b.seq)),
           (SELECT pg_catalog.min(b.sealed_at) FROM public.audit_anchor_batches b WHERE NOT EXISTS (SELECT 1 FROM public.audit_anchor_receipts r WHERE r.seq = b.seq)),
           pg_catalog.clock_timestamp()
$$;

-- database-side early warning (NOT the independent verification): re-count and re-digest the newest p_batches batches. A row that
-- committed late INTO an already sealed range, or any change, shows here. A superuser who also edits the ledger defeats THIS check; the
-- external signed copies are what the independent verifier compares against.
CREATE FUNCTION public.audit_anchor_recent_check(p_batches INTEGER DEFAULT 5)
RETURNS TABLE (seq BIGINT, expected_rows BIGINT, actual_rows BIGINT, digest_matches BOOLEAN)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT b.seq, b.row_count, c.n, (c.rd IS NOT DISTINCT FROM b.range_digest::text)
      FROM (SELECT * FROM public.audit_anchor_batches ORDER BY seq DESC LIMIT GREATEST(1, LEAST(COALESCE(p_batches, 5), 1000))) b
      CROSS JOIN LATERAL (
          SELECT pg_catalog.count(*) AS n,
                 pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(
                     pg_catalog.string_agg(x.log_id::text || ':' || x.d, E'\n' ORDER BY x.log_id) || E'\n', 'UTF8')), 'hex') AS rd
            FROM (SELECT a.log_id, pg_catalog.encode(pg_catalog.sha256(pg_catalog.convert_to(public.audit_log_row_canonical(a), 'UTF8')), 'hex') AS d
                    FROM public.audit_log a WHERE a.log_id > b.after_log_id AND a.log_id <= b.last_log_id) x) c
     ORDER BY b.seq
$$;

-- ─── 5. privileges ───────────────────────────────────────────────────────────────────────────────────────────────────────────────
REVOKE ALL ON public.audit_anchor_batches, public.audit_anchor_receipts, public.audit_anchor_events FROM PUBLIC;
REVOKE ALL ON SEQUENCE public.audit_anchor_receipts_receipt_id_seq, public.audit_anchor_events_event_id_seq FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO clinical_audit_anchor, clinical_audit_verifier;
GRANT SELECT ON public.audit_anchor_batches, public.audit_anchor_receipts, public.audit_anchor_events TO clinical_audit_anchor, clinical_audit_verifier;

REVOKE ALL ON FUNCTION public.audit_log_append_only(), public.audit_anchor_append_only(), public.audit_anchor_batches_chain(),
              public.audit_anchor_field(TEXT), public.audit_log_row_canonical(public.audit_log),
              public.audit_anchor_batch_digest(BIGINT, BIGINT, BIGINT, BIGINT, BIGINT, TEXT, TEXT, TIMESTAMPTZ) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.audit_anchor_seal(INTEGER), public.audit_anchor_pending(TEXT),
              public.audit_anchor_record_receipt(BIGINT, TEXT, TEXT, TEXT, TEXT, TEXT), public.audit_anchor_record_event(BIGINT, TEXT, JSONB),
              public.audit_anchor_status(), public.audit_anchor_recent_check(INTEGER) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION public.audit_anchor_seal(INTEGER), public.audit_anchor_pending(TEXT),
              public.audit_anchor_record_receipt(BIGINT, TEXT, TEXT, TEXT, TEXT, TEXT), public.audit_anchor_record_event(BIGINT, TEXT, JSONB),
              public.audit_anchor_status(), public.audit_anchor_recent_check(INTEGER) TO clinical_audit_anchor;
-- the verifier reads the table itself, so it needs the canonical-row function's inputs only through plain SELECT, and may run the checks
GRANT EXECUTE ON FUNCTION public.audit_anchor_status(), public.audit_anchor_recent_check(INTEGER) TO clinical_audit_verifier;

-- the verifier reads every organisation's audit rows (that is what an audit is); it can write nothing. Column list, as clinical_platform's.
GRANT SELECT (log_id, org_id, user_id, "timestamp", actor_role, action, resource_type, resource_id, outcome, details, ip_address)
    ON public.audit_log TO clinical_audit_verifier;
CREATE POLICY audit_verifier_read ON public.audit_log FOR SELECT TO clinical_audit_verifier USING (true);
