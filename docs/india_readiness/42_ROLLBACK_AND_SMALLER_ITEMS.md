# Smaller backend items: rollback policy, log-retention check, bundle-signing interface

## 1. Rollback for the older migrations
Migrations 0014 onward already carried rollback scripts. Below that:

| migration | rollback | why |
|---|---|---|
| 0006 | yes — drops `users.totp_last_used_step` | holds only a counter. **Consequence: one-time codes become replayable until it is restored.** For recovering from a failed upgrade only |
| 0008, 0009, 0011, 0012 | yes — each drops only the index it created | no row changes; the guarantee the index gave is gone until re-applied |
| 0001, 0002, 0003, 0004, 0005, 0007, 0010, 0013 | **none — roll-forward only** | baseline / history table; or undoing deletes clinical records (0003 retractions, 0010 call sets); or later objects depend on the constraint (0004, 0007, 0013); or the earlier vocabulary would reject rows since written (0005) |

For the roll-forward-only set, **the rollback is the restore of the pre-migration backup.** Take and verify that backup before any migration (`python -m clinical.backup_tool`, doc 34; restore into a new database first). Whether a migration is run at all is the operator's decision; none was run by this change.
`clinical/tests/test_be016_smaller_items.py` pins this: every migration below 0014 either has a rollback or is in a named roll-forward-only list with a reason, never both; each script contains only `DROP … IF EXISTS`; on a scratch database each removes what it says and a repeat is harmless (negative control: a missing drop fails the test).

## 2. Log-retention check — `python -m clinical.log_retention_check`
Reports facts; **chooses no number.** `CLINICAL_LOG_RETENTION_DAYS` unset → `not_configured` (exit 2). When set it reports the age of the oldest `audit_log` entry, whether the database holds a full period (true / unproven when the system is younger), and which database roles hold DELETE or TRUNCATE on `audit_log` (should be none; verified on a migrated scratch database). Exit 1 if a role can delete. Out of scope: application and proxy log files, backups, and whether any period satisfies a law. The period itself is a decision for the owner and counsel.

## 3. Bundle signing interface — `clinical/bundle_signing.py`
Only the shape a signer must have (`key_id`, `algorithm`, `sign(digest)`) and `apply()`. **No key, no default signer, nothing read from environment or file.** The route passes no signer, so the breach evidence bundle stays `signed: false` with an `unsigned_reason`. A failing or empty signer leaves it unsigned, never half-signed. Which key, custody and rotation: the owner's decision.
