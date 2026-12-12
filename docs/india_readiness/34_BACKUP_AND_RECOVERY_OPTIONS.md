# 34. Backup, restore and recovery: what the tool does, and what is still undecided

Status: **tool added; no schedule, no off-site copy, no retention rule, no recovery objectives.** Covers QA audit BE-004 and the wording correction BE-023. Nothing here
is a compliance claim.

## What exists

`python -m clinical.backup_tool` (administrator only; PostgreSQL client tools required):

| Command | What it does |
|---|---|
| `genkey --out FILE` | Writes a random 32-byte key (mode 0600, never overwrites, never prints it). |
| `backup --database NAME --out DIR` | `pg_dump -Fc`, encrypted chunk by chunk with authenticated AES-256-GCM, plus a manifest (time, size, ciphertext SHA-256, key fingerprint, pg_dump version). The plaintext dump exists only in a private temporary directory and is removed. |
| `verify --file F` | Authenticates every chunk and has `pg_restore` list the dump. Writes nothing. A wrong key, a changed byte, a reordered or dropped chunk and a truncated file all fail. |
| `restore --file F --into NEW_DB` | Restores into a database that does not exist yet; refuses an existing one. Afterwards run `python -m clinical.migrate --verify` and `python -m clinical.maintenance verify-reports`. |
| `status --dir DIR --max-age-hours N` | Exit 1 when the newest backup is older than N hours or none exists. **N has no default.** Wire this to monitoring once the recovery-point objective is decided. |

The key comes from `GEPER_BACKUP_KEY_FILE` (a file, mode 0600 or stricter). Where the key lives, who holds it and how it is rotated are the operator's decisions. A backup
stored beside its own key protects nothing.

Tests (`clinical/tests/test_backup_tool.py`, disposable PostgreSQL, synthetic data): round trip at every chunk boundary; tamper, truncation, reorder, append, wrong key; key-file permissions;
a backup of the clinical schema restores with every table digest, row-level-security flag and policy identical; the plaintext marker is absent from the file.

## What it does not do (and nobody has decided)

| Open item | Options | Needs |
|---|---|---|
| **Recovery point objective (RPO)**: how much data may be lost | Nightly dump only; dump plus continuous WAL archiving for point-in-time recovery; managed-database snapshots | Founder decision with the hospital customer's expectations. No number is chosen here. |
| **Recovery time objective (RTO)** | Depends on database size and on whether a standby exists | Founder decision, then a timed restore drill. |
| **Schedule and monitoring** | cron or a platform scheduler plus `status`; or the managed database's own | Operator. |
| **Off-site, off-host copy** | Object storage in an Indian region, a second site, tape | Operator, with counsel's view on residency. Never the same account and key as production. |
| **Retention and deletion of backups** | Fixed generations; legal-retention-driven; erasure-aware | **Counsel.** Backups hold personal data: a retention rule and the effect of an erasure request on existing backups are legal questions. |
| **Key custody and rotation** | Operator-held file; the KMS provider from doc 33 wrapping a per-backup data key; split custody | Founder and operator. A KMS-wrapped format is a possible later change; not built. |
| **Application-level encryption scope** | See doc 33 | Founder and counsel. |
| **Restore drills** | Quarterly timed restore into a scratch database, with `verify-reports` | Operator; record the timings. `scripts/dr_drill.py` rehearses the wider procedure on emulated storage. |

A backup that has never been restored is not a backup. `verify` shows a file is intact; only a `restore` drill shows recovery works.

## Wording corrected (BE-023)

Doc 28 listed "Encrypted logical backup" as a control that exists. Until this change it existed only as a test using unauthenticated CBC and a separate hash; there was no tool. Docs 13, 28 and
`CLINICAL_DEPLOYMENT.md` now say what exists (the tool above) and what does not (schedule, off-site copy, retention, key custody, recovery objectives, restore drills).
