-- ROLLBACK of 0047_knowledge_base.sql. REFUSES while any knowledge document exists: each row is a hospital document that staff searched and an
-- Approver signed off. To roll back deliberately: export the documents, delete their chunks and then the documents as the table owner, then run
-- this file. The pgvector extension is dropped too (nothing else in GEPER uses it); a DBA may need to run that DROP if the migration role cannot.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM knowledge_documents) THEN
        RAISE EXCEPTION 'cannot roll back 0047: knowledge_documents holds hospital knowledge documents. Export and remove them deliberately first.';
    END IF;
END $$;
DROP TABLE IF EXISTS knowledge_chunks;
DROP TABLE IF EXISTS knowledge_documents;
DROP EXTENSION IF EXISTS vector;
