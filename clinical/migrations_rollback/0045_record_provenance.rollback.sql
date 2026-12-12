-- ROLLBACK of 0045_record_provenance.sql. Drops the verification and synthetic records. Export first
-- (pg_dump -t record_provenance) if any rows exist. The hospital directory (0044) keeps working: with no table, nothing is synthetic.
DROP TABLE IF EXISTS record_provenance;
