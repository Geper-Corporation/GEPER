-- ROLLBACK of 0006_totp_replay_guard.sql. Drops users.totp_last_used_step, the last accepted one-time-code step per user.
-- CONSEQUENCE, stated plainly: without it a one-time code can be replayed inside its validity window. Roll back only to recover from a failed upgrade, then roll forward again.
-- It holds a counter, no clinical data. IF EXISTS: safe to run twice.
ALTER TABLE users DROP COLUMN IF EXISTS totp_last_used_step;
