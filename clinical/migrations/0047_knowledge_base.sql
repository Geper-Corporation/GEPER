-- clinical/migrations/0047_knowledge_base.sql
--
-- A HOSPITAL'S OWN KNOWLEDGE BASE FOR SOMA (the staff chatbot), PROTOTYPE. Two tables: `knowledge_documents` (one approved or draft
-- document, such as a sample-handling SOP) and `knowledge_chunks` (its passages, each with a full-text vector and a 1024-dimension
-- embedding from BGE-M3, made on GEPER's own servers). A staff member's search reads only their own organisation's APPROVED documents;
-- the organisation comes from the session, never from the request (RLS `tenant_bound`, as on every org-scoped table).
--
-- NOT FOR PATIENT DATA. A knowledge document is hospital procedure or reference text. Nothing here may hold a patient's name, record or
-- result; the ingestion path (soma-chatbot/scripts/ingest_knowledge.py) is for procedure documents only. Until a pilot hospital is chosen
-- and its documents are reviewed, only synthetic documents are loaded.
--
-- NEEDS THE pgvector EXTENSION. `CREATE EXTENSION vector` needs a role that may create it: pgvector is not marked trusted, so on a
-- self-managed server a DBA (superuser) runs `CREATE EXTENSION vector;` once before this migration, and on managed PostgreSQL the
-- provider's admin role does (scripts/managed_pg_preflight.py checks it is available). The statement below is IF NOT EXISTS, so once the
-- extension is present the migration role needs no extra privilege. The database image must ship pgvector (pgvector 0.5 or later, for HNSW).
--
-- Rows: a document is `draft` when uploaded (Administrator) and `approved` once an Approver has approved it; only `approved` documents are
-- searched. An Administrator REMOVES a document by retiring it (`retired`, with who and when): it leaves search at once, and the row stays
-- for the audit trail, because nothing here is ever deleted. A document's text and its chunks can never be changed, and no row can be deleted: a new version is a new document. The request
-- and worker roles hold the SAME privileges (this repository's rule): read and insert, and update of the document's status, approval and retirement columns only.
--
-- ROLLBACK: clinical/migrations_rollback/0047_knowledge_base.rollback.sql (refuses while any document exists; drops the extension).
--
-- MIGRATION-ASSERT: to_regclass('knowledge_documents') IS NOT NULL
-- MIGRATION-ASSERT: to_regclass('knowledge_chunks') IS NOT NULL
-- MIGRATION-ASSERT: to_regclass('knowledge_chunks_embedding_hnsw') IS NOT NULL
-- MIGRATION-ASSERT: to_regclass('knowledge_chunks_body_tsv') IS NOT NULL
-- MIGRATION-ASSERT: NOT EXISTS (SELECT 1 FROM information_schema.role_table_grants WHERE table_name IN ('knowledge_documents', 'knowledge_chunks') AND grantee IN ('clinical_web', 'clinical_worker', 'clinical_retention', 'clinical_auth') AND privilege_type IN ('DELETE', 'TRUNCATE'))
-- MIGRATION-ASSERT: NOT has_column_privilege('clinical_web', 'knowledge_documents', 'title', 'UPDATE')
-- MIGRATION-ASSERT: NOT has_table_privilege('clinical_web', 'knowledge_chunks', 'UPDATE')
-- MIGRATION-ASSERT: has_column_privilege('clinical_web', 'knowledge_documents', 'status', 'UPDATE')
-- MIGRATION-ASSERT: has_column_privilege('clinical_web', 'knowledge_documents', 'retired_at', 'UPDATE')
-- MIGRATION-ASSERT: (SELECT count(*) FROM pg_policies WHERE schemaname = 'public' AND tablename IN ('knowledge_documents', 'knowledge_chunks') AND policyname = 'tenant_bound' AND 'clinical_web' = ANY (roles)) = 2

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE knowledge_documents (
    org_id          UUID        NOT NULL,
    document_id     UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    title           TEXT        NOT NULL CHECK (btrim(title) <> '' AND char_length(title) <= 300),
    -- where the document comes from, as the hospital names it ("Hospital SOP", "Lab manual")
    source_label    TEXT        NOT NULL CHECK (btrim(source_label) <> '' AND char_length(source_label) <= 200),
    version_label   TEXT        NOT NULL CHECK (btrim(version_label) <> '' AND char_length(version_label) <= 100),
    language        TEXT        NOT NULL CHECK (language IN ('en', 'hi')),
    status          TEXT        NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'approved', 'retired')),
    chunk_count     INTEGER     NOT NULL CHECK (chunk_count BETWEEN 1 AND 200),
    uploaded_by     UUID        NOT NULL,
    uploaded_at     TIMESTAMPTZ NOT NULL,
    approved_by     UUID,
    approved_at     TIMESTAMPTZ,
    retired_by      UUID,
    retired_at      TIMESTAMPTZ,

    CONSTRAINT knowledge_documents_org_unique UNIQUE (org_id, document_id),
    CONSTRAINT knowledge_documents_uploader_fk FOREIGN KEY (org_id, uploaded_by) REFERENCES users (org_id, user_id),
    CONSTRAINT knowledge_documents_approver_fk FOREIGN KEY (org_id, approved_by) REFERENCES users (org_id, user_id),
    CONSTRAINT knowledge_documents_retirer_fk FOREIGN KEY (org_id, retired_by) REFERENCES users (org_id, user_id),
    -- an approval is whole or absent, and an approved document has one; a retired document may or may not have been approved first
    CONSTRAINT knowledge_documents_approval_complete CHECK ((approved_by IS NULL) = (approved_at IS NULL) AND (status <> 'approved' OR approved_by IS NOT NULL)),
    CONSTRAINT knowledge_documents_retirement_complete CHECK ((status = 'retired') = (retired_by IS NOT NULL AND retired_at IS NOT NULL))
);

CREATE INDEX knowledge_documents_by_status ON knowledge_documents (org_id, status, uploaded_at DESC);

CREATE TABLE knowledge_chunks (
    org_id          UUID        NOT NULL,
    chunk_id        UUID        PRIMARY KEY NOT NULL DEFAULT gen_random_uuid(),
    document_id     UUID        NOT NULL,
    chunk_index     INTEGER     NOT NULL CHECK (chunk_index >= 0 AND chunk_index < 200),
    heading         TEXT        CHECK (heading IS NULL OR char_length(heading) <= 500),
    body            TEXT        NOT NULL CHECK (btrim(body) <> '' AND char_length(body) <= 4000),
    -- 'simple' (no stemming) works the same for English and Hindi text; an English stemmer is a later tuning step
    body_tsv        TSVECTOR    GENERATED ALWAYS AS (to_tsvector('simple'::regconfig, coalesce(heading, '') || ' ' || body)) STORED,
    embedding       vector(1024) NOT NULL,

    CONSTRAINT knowledge_chunks_org_unique UNIQUE (org_id, chunk_id),
    CONSTRAINT knowledge_chunks_position_unique UNIQUE (document_id, chunk_index),
    CONSTRAINT knowledge_chunks_document_fk FOREIGN KEY (org_id, document_id) REFERENCES knowledge_documents (org_id, document_id)
);

CREATE INDEX knowledge_chunks_body_tsv ON knowledge_chunks USING gin (body_tsv);
CREATE INDEX knowledge_chunks_embedding_hnsw ON knowledge_chunks USING hnsw (embedding vector_cosine_ops);
CREATE INDEX knowledge_chunks_by_document ON knowledge_chunks (org_id, document_id, chunk_index);

REVOKE ALL ON knowledge_documents FROM PUBLIC;
REVOKE ALL ON knowledge_chunks FROM PUBLIC;
GRANT SELECT, INSERT ON knowledge_documents TO clinical_web, clinical_worker;
GRANT UPDATE (status, approved_by, approved_at, retired_by, retired_at) ON knowledge_documents TO clinical_web, clinical_worker;
GRANT SELECT, INSERT ON knowledge_chunks TO clinical_web, clinical_worker;
GRANT SELECT ON knowledge_documents TO clinical_retention;
GRANT SELECT ON knowledge_chunks TO clinical_retention;

ALTER TABLE knowledge_documents ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON knowledge_documents FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON knowledge_documents FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON knowledge_documents FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));

ALTER TABLE knowledge_chunks ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_bound ON knowledge_chunks FOR ALL TO clinical_web, clinical_worker USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
CREATE POLICY auth_all ON knowledge_chunks FOR ALL TO clinical_auth USING (true) WITH CHECK (true);
CREATE POLICY tenant_bound_retention ON knowledge_chunks FOR ALL TO clinical_retention USING (org_id = (SELECT public.bound_tenant())) WITH CHECK (org_id = (SELECT public.bound_tenant()));
