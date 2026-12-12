# Migration 0028 (audit-log anchoring): DBA runbook and review package

**Status: PREPARED, NOT REVIEWED, NOT APPLIED to any database but scratch ones.** The DBA review and the security review are two of the seven
closure criteria for QA-FINDING-003 (`docs/AUDIT_LOG_INTEGRITY.md` §7). They are not done. Do not touch a production database from this file
without both.

## 1. What the migration does (and the one risk to look at first)

Adds three triggers to `audit_log` (`BEFORE UPDATE/DELETE` row, `BEFORE TRUNCATE` statement) that raise for everyone; three append-only
tables; two NOLOGIN roles; seven `SECURITY DEFINER` functions; one `SELECT` row policy for the verifier role. It alters no column, no
existing policy, no existing grant, no row.

**The risk:** the triggers make `UPDATE`/`DELETE`/`TRUNCATE` on `audit_log` fail even for the owner. Anything of yours that maintains
`audit_log` that way (archiving by `DELETE`, partition-style `TRUNCATE`, a data-fix script) will start failing. The repository contains
none; **check your operational scripts**. The legitimate way to prune is an archival design reviewed separately (the anchors cover only
rows still present), not disabling the trigger.

## 2. Preconditions (the migration refuses, changing nothing, if any is false)

* migrations 0022–0026 applied; roles `clinical_web/_worker/_auth/_app/_retention/_platform` exist;
* `audit_log_log_id_seq` has `CACHE 1` (`SELECT seqcache FROM pg_sequence WHERE seqrelid='public.audit_log_log_id_seq'::regclass;`);
* no relation named `audit_anchor_*` or function `audit_log_append_only()` exists;
* PostgreSQL 14 or later (`extract(epoch …)` returns `numeric`; the batch digest depends on exact microseconds). Tested on 16.
* the applying role can `CREATE ROLE` (or you create `clinical_audit_anchor` and `clinical_audit_verifier` NOLOGIN first).

## 3. Apply

1. Back up. 2. Stop nothing: the migration takes short `ShareRowExclusive`-class locks only to add triggers; run it in a quiet minute because
`CREATE TRIGGER` needs a lock `audit_log` writers also hold. 3. `python -m clinical.bootstrap` / `clinical/migrate.py` as for every migration;
the checksum in `schema.sql` is the SHA-256 of the committed file (`sha256sum clinical/migrations/0028_audit_log_anchoring.sql`; it must equal the `schema_migrations` ledger row) (the runner verifies it). 4. Confirm: the nine `MIGRATION-ASSERT`
lines pass; `SELECT * FROM schema_migrations WHERE version=28;`.
5. **Do not** grant LOGIN yet. Provision the external store and key first (design doc §6); then
   `ALTER ROLE clinical_audit_anchor LOGIN PASSWORD …;` (secret manager, not this file) and `clinical_audit_verifier` for the auditor's host only.
   Network-restrict both in `pg_hba.conf` to the sealing host / auditor host.

## 4. Verify after applying (read-only)

```sql
SELECT tgname, tgenabled FROM pg_trigger WHERE tgrelid='public.audit_log'::regclass AND NOT tgisinternal;       -- 3 rows, 'O'
SELECT has_any_column_privilege('clinical_audit_anchor','public.audit_log','SELECT');                             -- false
SELECT has_table_privilege('clinical_audit_anchor','public.audit_log','TRIGGER');                                 -- false
SELECT p.proname, p.prosecdef, p.proconfig FROM pg_proc p WHERE p.proname LIKE 'audit_anchor_%';                  -- search_path pinned
SELECT * FROM public.audit_anchor_status();                                                                       -- as the anchor role
```

## 5. Rollback

`clinical/migrations_rollback/0028_audit_log_anchoring.rollback.sql`, after stopping the sealing service. It drops the ledger (export it first:
`\copy audit_anchor_batches TO …`), the functions and the triggers (QA-FINDING-003 reopens). Audit rows are untouched; signed anchors in the
external store are untouched (and cannot be removed by it). The roles stay (cluster-wide).

## 6. Things a reviewer should try to break

1. As the anchor role: read `audit_log`, any tenant table, `pg_authid`; `SET ROLE`; create a function that shadows `now()`/`sha256` in `public`
   to subvert a definer function (search_path is `pg_catalog, public, pg_temp`; verify no role has `CREATE` on `public`, and that PUBLIC does not
   on PostgreSQL ≤ 14 clusters — `REVOKE CREATE ON SCHEMA public FROM PUBLIC`).
2. Hold an INSERT open and call `audit_anchor_seal` (must say `busy`); roll back; call again.
3. Insert with an explicit `log_id` below the last sealed id as the owner with triggers disabled; confirm `audit_anchor_recent_check` and the
   external verifier both flag it.
4. Confirm `pg_locks` is readable by `clinical_audit_anchor`'s definer owner (it runs as the function owner, so this is about the owner's rights).
5. Read `audit_anchor_seal`'s `pg_locks` condition: it counts `RowExclusiveLock`+ on `audit_log` held by other backends. A long-running
   transaction that inserted an audit row early and then does other work **delays sealing** until it commits — measure with your longest
   request transaction; if it is minutes, the lag alarm will say so. (Idle-in-transaction sessions: set `idle_in_transaction_session_timeout`.)
6. Cross-check `docs/AUDIT_LOG_EXTERNAL_ANCHOR_DESIGN.md` §3 key policy against your IAM/KMS tooling.

## 7. Security-review checklist (all unchecked)

- [ ] external bucket/account provisioned; COMPLIANCE lock proven by a refused delete and a refused retention shortening
- [ ] KMS key policy: Sign for the sealing role only; no DB-admin identity; key deletion window set
- [ ] sealing host separate from the DB host; role LOGINs network-restricted; secrets in a secret manager
- [ ] trust registry pinned in two places outside the database; rotation drill done
- [ ] scheduled external `verify` job with paging; first full verification run recorded
- [ ] retention period approved (Legal); `CLINICAL_AUDIT_ANCHOR_RETENTION_DAYS` set explicitly
- [ ] DBA review of §1–§6 signed; security review signed
