-- ROLLBACK of 0052_staff_requests.sql. REFUSES while any staff request exists: the requests and their threads are the record of what staff
-- asked their Administrators and how they were answered. To roll back deliberately: export both tables, delete their rows as the table owner
-- (messages first), then run this file.
-- NOTE: the application code of the same release serves /staff/requests/* and /admin/staff-requests/*; roll the application back first.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM staff_requests) THEN
        RAISE EXCEPTION 'cannot roll back 0052: staff_requests holds requests staff sent to their Administrators. Export and remove them deliberately first.';
    END IF;
END $$;
DROP TABLE IF EXISTS staff_request_messages;
DROP TABLE IF EXISTS staff_requests;
