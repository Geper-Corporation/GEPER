-- ROLLBACK of 0027_data_principal_requests.sql. Drops the two tables and with them every request and its history.
-- IMPORTANT: export both tables first (they are records of Data Principal requests under the DPDP Act) and roll back the application to the
-- 0026-era service first: the 0027-era service reads and writes these tables.
DROP TABLE IF EXISTS data_principal_request_events;
DROP TABLE IF EXISTS data_principal_requests;
