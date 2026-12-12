-- clinical/migrations/0038_idempotent_writes.sql
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
-- BE-019: AN `Idempotency-Key` FOR WRITES THAT A CLIENT MAY RETRY. A client that times out and retries a POST can create the thing twice.
-- With the header, a repeat of the SAME request returns the FIRST result and does nothing more; the same key with a DIFFERENT request is
-- refused. This adds the one table that remembers it. Keys are scoped to one organisation AND one user AND one route.
--
-- WHAT IS STORED: a SHA-256 of the key (never the key), a SHA-256 of the request, the route, the state, and, once finished, the status code
-- and the JSON response of a SUCCESSFUL call. Only routes whose responses carry no clinical content use it (see docs/india_readiness/38).
-- Rows are deleted once they are older than a time to live (an application setting, 24 hours unless changed).
-- TENANT ISOLATION: row-level security as on every other organisation table; the web and worker roles see only the organisation they are bound to.
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

-- MIGRATION-ASSERT: to_regclass('idempotency_keys') IS NOT NULL
-- MIGRATION-ASSERT: (SELECT relrowsecurity FROM pg_class WHERE oid = to_regclass('idempotency_keys'))
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename = 'idempotency_keys') = 3

CREATE TABLE idempotency_keys (
    org_id         UUID        NOT NULL,
    user_id        UUID        NOT NULL,
    route          TEXT        NOT NULL CHECK (btrim(route) <> '' AND char_length(route) <= 300),
    key_hash       TEXT        NOT NULL CHECK (key_hash ~ '^[0-9a-f]{64}$'),
    request_sha256 TEXT        NOT NULL CHECK (request_sha256 ~ '^[0-9a-f]{64}$'),
    state          TEXT        NOT NULL CHECK (state IN ('in_progress', 'done')),
    status_code    INTEGER     CHECK (status_code IS NULL OR status_code BETWEEN 200 AND 299),
    response       JSONB,
    created_at     TIMESTAMPTZ NOT NULL,
    completed_at   TIMESTAMPTZ,

    PRIMARY KEY (org_id, user_id, route, key_hash),
    CONSTRAINT idempotency_keys_done_has_response CHECK ((state = 'done') = (status_code IS NOT NULL AND response IS NOT NULL AND completed_at IS NOT NULL)),
    CONSTRAINT idempotency_keys_user_fk FOREIGN KEY (org_id, user_id) REFERENCES users (org_id, user_id)
);
CREATE INDEX idempotency_keys_by_created ON idempotency_keys (org_id, created_at);

REVOKE ALL ON idempotency_keys FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE, DELETE ON idempotency_keys TO clinical_web, clinical_worker;

ALTER TABLE idempotency_keys ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON idempotency_keys FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON idempotency_keys FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON idempotency_keys FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
