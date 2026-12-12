-- clinical/migrations/0026_genomic_result_documents.sql
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
-- STORAGE FOR ANALYSIS-LAYER RESULT DOCUMENTS (`geper-genomic-result/1`): one immutable row per sequencing run and analysis layer
-- (small_variant, copy_number_variant, structural_variant, mitochondrial, repeat_expansion, rna, methylation). A re-analysis of the
-- same run and layer inserts a NEW row that SUPERSEDES the previous one; nothing is ever updated or deleted.
--
-- ADDITIVE. One new table, one trigger function and its two triggers, grants and row-level security. No existing table, column,
-- constraint, row, policy or grant is altered. GEPER prepares and tests this package; nothing here is approved or assessed, and no
-- database but scratch ones has run it. Design and threat notes: docs/engines/CLINICAL_GENOMIC_RESULT_STORAGE.md.
--
-- WHAT THE DATABASE ENFORCES
--   * TENANT ISOLATION exactly as every other organisation-scoped table since 0022/0024 (hand-written, as 0024 did for
--     `staff_invitations`, because 0022's loop only covered the tables that existed then): RLS enabled, `tenant_bound` for
--     clinical_web / clinical_worker, `tenant_bound_retention` for clinical_retention, `auth_all` for clinical_auth.
--   * LEAST PRIVILEGE: clinical_worker (the pipeline worker's System principal) may SELECT and INSERT (column-limited); clinical_web
--     may SELECT; nobody may UPDATE or DELETE; clinical_app, clinical_auth, clinical_retention and clinical_platform hold nothing.
--   * IMMUTABILITY: a BEFORE UPDATE / BEFORE DELETE trigger refuses every change, whatever the privilege (defence in depth beside the
--     grants; the table owner and a superuser can disable triggers and are outside every rule here, as for call_sets).
--   * THE ENVELOPE: the JSONB document is an object whose schema_version, analysis_type, sample_id, run_id, section_state,
--     validation_status.validation_state, digest_sha256 and `performed` agree with the row's columns; its text is bounded (32 MiB).
--   * ONE LIVE ROW PER (organisation, run, layer): a linear supersede chain. The first row of a (run, layer) has no predecessor and
--     is unique; every later row names the row it supersedes, of the SAME run and layer (composite foreign key), and a row can be
--     superseded at most once. The live row is the one nothing supersedes.
--
-- WHAT IT DOES NOT ENFORCE (the data layer does: clinical/data_access.py::record_genomic_result_documents): the digest itself
-- (recomputed from the canonical JSON by clinical/genomic_results.py before the insert and again on every read), the binding of the
-- document's pipeline sample identifier to the run's VCF sample, and the System-role gate.
--
-- NOT SETTLED HERE (policy, not mechanism): retention / erasure of these documents (they are not tombstoned or redacted by the
-- retention principal yet) and any patient exposure (there is none: no portal route reads this table).
--
-- ROLLBACK: clinical/migrations_rollback/0026_genomic_result_documents.rollback.sql (drops the table, its rows included).
-- ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────

-- MIGRATION-ASSERT: to_regclass('public.genomic_result_documents') IS NOT NULL
-- MIGRATION-ASSERT: (SELECT relrowsecurity FROM pg_class WHERE oid = to_regclass('public.genomic_result_documents'))
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename = 'genomic_result_documents') = 3 AND (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename = 'genomic_result_documents' AND ((policyname = 'tenant_bound' AND roles = '{clinical_web,clinical_worker}') OR (policyname = 'tenant_bound_retention' AND roles = '{clinical_retention}')) AND cmd = 'ALL' AND qual LIKE '%bound_tenant()%' AND with_check LIKE '%bound_tenant()%') = 2 AND EXISTS (SELECT 1 FROM pg_policies WHERE schemaname = 'public' AND tablename = 'genomic_result_documents' AND policyname = 'auth_all' AND roles = '{clinical_auth}')
-- MIGRATION-ASSERT: has_table_privilege('clinical_web', 'public.genomic_result_documents', 'SELECT') AND has_table_privilege('clinical_worker', 'public.genomic_result_documents', 'SELECT') AND has_column_privilege('clinical_worker', 'public.genomic_result_documents', 'document', 'INSERT')
-- MIGRATION-ASSERT: NOT has_any_column_privilege('clinical_web', 'public.genomic_result_documents', 'INSERT') AND NOT has_any_column_privilege('clinical_web', 'public.genomic_result_documents', 'UPDATE') AND NOT has_any_column_privilege('clinical_worker', 'public.genomic_result_documents', 'UPDATE') AND NOT has_table_privilege('clinical_web', 'public.genomic_result_documents', 'DELETE') AND NOT has_table_privilege('clinical_worker', 'public.genomic_result_documents', 'DELETE')
-- MIGRATION-ASSERT: NOT has_any_column_privilege('clinical_app', 'public.genomic_result_documents', 'SELECT') AND NOT has_any_column_privilege('clinical_app', 'public.genomic_result_documents', 'INSERT') AND NOT has_any_column_privilege('clinical_auth', 'public.genomic_result_documents', 'SELECT') AND NOT has_any_column_privilege('clinical_retention', 'public.genomic_result_documents', 'SELECT') AND NOT has_any_column_privilege('clinical_platform', 'public.genomic_result_documents', 'SELECT')
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_trigger t WHERE t.tgrelid = to_regclass('public.genomic_result_documents') AND NOT t.tgisinternal AND t.tgenabled = 'O' AND t.tgfoid = to_regprocedure('public.genomic_result_documents_immutable()')) = 2
-- MIGRATION-ASSERT: (SELECT p.proconfig::text LIKE '%search_path=pg_catalog, public, pg_temp%' AND NOT p.prosecdef FROM pg_proc p WHERE p.oid = to_regprocedure('public.genomic_result_documents_immutable()'))

-- ─── preflight: refuse, and change nothing, if what this file builds on is not there ─────────────────────────────────────────────────
DO $$
DECLARE
    missing TEXT;
BEGIN
    SELECT string_agg(r, ', ') INTO missing
      FROM unnest(ARRAY['clinical_web', 'clinical_worker', 'clinical_auth', 'clinical_retention']) AS r
     WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r);
    IF missing IS NOT NULL THEN
        RAISE EXCEPTION 'migration 0026 refused: role(s) % do not exist (migrations 0022/0023 first); nothing was changed', missing;
    END IF;
    IF to_regprocedure('public.bound_tenant()') IS NULL THEN
        RAISE EXCEPTION 'migration 0026 refused: public.bound_tenant() does not exist (migration 0022 first); nothing was changed';
    END IF;
    SELECT string_agg(t, ', ') INTO missing
      FROM unnest(ARRAY['public.sequencing_runs', 'public.users']) AS t
     WHERE to_regclass(t) IS NULL;
    IF missing IS NOT NULL THEN
        RAISE EXCEPTION 'migration 0026 refused: parent table(s) % do not exist; nothing was changed', missing;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_index i WHERE i.indrelid = to_regclass('public.sequencing_runs') AND i.indisunique
                    AND (SELECT array_agg(a.attname::text ORDER BY k.ord) FROM unnest(i.indkey) WITH ORDINALITY k(attnum, ord)
                           JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = k.attnum) = ARRAY['org_id', 'id']) THEN
        RAISE EXCEPTION 'migration 0026 refused: sequencing_runs has no unique (org_id, id); nothing was changed';
    END IF;
    IF to_regclass('public.genomic_result_documents') IS NOT NULL THEN
        RAISE EXCEPTION 'migration 0026 refused: a relation named genomic_result_documents already exists outside the migration mechanism; nothing was changed';
    END IF;
END
$$;

-- ─── genomic_result_documents: immutable, tenant-scoped, one live row per (organisation, run, layer) ─────────────────────────────────
CREATE TABLE public.genomic_result_documents (
    org_id              UUID        NOT NULL,
    id                  UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    sequencing_run_id   UUID        NOT NULL,
    analysis_type       TEXT        NOT NULL CHECK (analysis_type IN (
        'small_variant', 'copy_number_variant', 'structural_variant', 'mitochondrial', 'repeat_expansion', 'rna', 'methylation', 'roh', 'aneuploidy')),
    schema_version      TEXT        NOT NULL CHECK (schema_version = 'geper-genomic-result/1'),
    -- the pipeline's OPAQUE identifiers, as the document carries them (no patient identity); bound to the clinical run by the data layer
    pipeline_sample_id  TEXT        NOT NULL CHECK (pipeline_sample_id = btrim(pipeline_sample_id) AND length(pipeline_sample_id) BETWEEN 1 AND 200),
    pipeline_run_id     TEXT        NOT NULL CHECK (pipeline_run_id = btrim(pipeline_run_id) AND length(pipeline_run_id) BETWEEN 1 AND 200),
    section_state       TEXT        NOT NULL CHECK (section_state IN ('positive', 'negative', 'uncertain', 'unavailable', 'not_tested')),
    validation_state    TEXT        NOT NULL CHECK (validation_state IN (
        'not_validated', 'technically_tested', 'analytically_validated', 'clinically_validated')),
    digest_sha256       CHAR(64)    NOT NULL CHECK (digest_sha256 ~ '^[0-9a-f]{64}$'),
    document            JSONB       NOT NULL,
    supersedes_id       UUID,
    created_at          TIMESTAMPTZ NOT NULL,
    created_by          UUID        NOT NULL,

    CONSTRAINT fk_grd_run     FOREIGN KEY (org_id, sequencing_run_id) REFERENCES public.sequencing_runs (org_id, id),
    CONSTRAINT fk_grd_creator FOREIGN KEY (org_id, created_by)        REFERENCES public.users (org_id, user_id),
    CONSTRAINT uk_grd_org_id  UNIQUE (org_id, id),
    CONSTRAINT uk_grd_lineage UNIQUE (org_id, id, sequencing_run_id, analysis_type),
    -- a successor names a row of the SAME organisation, run and layer
    CONSTRAINT fk_grd_supersedes FOREIGN KEY (org_id, supersedes_id, sequencing_run_id, analysis_type)
        REFERENCES public.genomic_result_documents (org_id, id, sequencing_run_id, analysis_type),
    CONSTRAINT grd_not_self_superseding CHECK (supersedes_id IS NULL OR supersedes_id <> id),
    CONSTRAINT grd_document_envelope CHECK (
        jsonb_typeof(document) = 'object'
        AND document->>'schema_version' = schema_version
        AND document->>'analysis_type'  = analysis_type
        AND document->>'sample_id'      = pipeline_sample_id
        AND document->>'run_id'         = pipeline_run_id
        AND document->>'section_state'  = section_state
        AND document->'validation_status'->>'validation_state' = validation_state
        AND document->>'digest_sha256'  = digest_sha256::text
        AND jsonb_typeof(document->'performed') = 'boolean'
        AND (document->>'performed')::boolean = (section_state <> 'not_tested')
        AND octet_length(document::text) <= 33554432)
);
-- linear supersede chain: one first row per (organisation, run, layer), and each row superseded at most once
CREATE UNIQUE INDEX grd_one_first_per_layer ON public.genomic_result_documents (org_id, sequencing_run_id, analysis_type) WHERE supersedes_id IS NULL;
CREATE UNIQUE INDEX grd_one_successor       ON public.genomic_result_documents (org_id, supersedes_id) WHERE supersedes_id IS NOT NULL;
CREATE INDEX        grd_run                 ON public.genomic_result_documents (org_id, sequencing_run_id);

-- ─── TRIGGER: immutability. No column of any row ever changes, and no row is ever deleted. ─────────────────────────────────────────
CREATE FUNCTION public.genomic_result_documents_immutable() RETURNS TRIGGER
LANGUAGE plpgsql
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    RAISE EXCEPTION 'genomic_result_documents: rows are immutable; a re-analysis inserts a new row that supersedes this one (row %)', OLD.id
        USING ERRCODE = 'P0001';
END $$;
CREATE TRIGGER trg_grd_immutable_update BEFORE UPDATE ON public.genomic_result_documents
    FOR EACH ROW EXECUTE FUNCTION public.genomic_result_documents_immutable();
CREATE TRIGGER trg_grd_immutable_delete BEFORE DELETE ON public.genomic_result_documents
    FOR EACH ROW EXECUTE FUNCTION public.genomic_result_documents_immutable();

-- ─── GRANTS: the worker inserts (column-limited) and reads; the request role reads; nobody updates or deletes ──────────────────────
REVOKE ALL ON public.genomic_result_documents FROM PUBLIC;
GRANT SELECT ON public.genomic_result_documents TO clinical_web, clinical_worker;
GRANT INSERT (org_id, id, sequencing_run_id, analysis_type, schema_version, pipeline_sample_id, pipeline_run_id, section_state, validation_state,
              digest_sha256, document, supersedes_id, created_at, created_by)
    ON public.genomic_result_documents TO clinical_worker;

-- ─── ROW-LEVEL SECURITY: the 0022 policy set, written by hand (the 0024 pattern for a table created after 0022's loop) ─────────────
ALTER TABLE public.genomic_result_documents ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON public.genomic_result_documents FOR ALL TO clinical_web, clinical_worker
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON public.genomic_result_documents FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON public.genomic_result_documents FOR ALL TO clinical_retention
    USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
