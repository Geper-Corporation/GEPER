# GEPER Clinical service: deployment

This document covers the Docker image and Compose project for the GEPER Clinical
HTTP service (`clinical/`). It is **not** about the genomic pipeline image or
`docker-compose.yml`, which are unchanged and unrelated.

It states what was checked and what was not. Where something is described as
*verified*, it was run during the work that produced these files; where it is
described as *unverified*, it was not, and you should not rely on it.

**Deploying on AWS (Mumbai) for the synthetic investor demo:** follow [AWS_DEPLOYMENT.md](AWS_DEPLOYMENT.md), which uses this stack
with the engine and the one-site proxy on one host.

## Not production-ready

**This stack is not production-ready, and bringing it up does not make a
deployment production-ready.** Specifically, none of the following is provided or
settled by the files in this repository:

| Missing | Consequence |
|---|---|
| **HTTPS.** Nothing terminates TLS. The service speaks plain HTTP. | The session cookie is `Secure`, so a browser will not use it over `http://` to a non-local host: remote use is impossible without a trusted TLS-terminating reverse proxy, and putting credentials on an unencrypted network is unsafe. |
| **Automated backups.** A manual `pg_dump` procedure is documented and was tested, and `python -m clinical.backup_tool` makes an encrypted, verifiable backup and restores it into a new database (docs/india_readiness/34_BACKUP_AND_RECOVERY_OPTIONS.md); nothing schedules, ships or monitors backups, and the recovery objectives, retention and key custody are undecided. | A lost volume is lost data. |
| **Vulnerability scanning.** No image or dependency scan has been run (no scanner was available). | Known CVEs in the base image or packages are unknown. |
| **Hash-verified dependencies.** Versions are pinned, but not checked against digests. | A compromised package index could serve altered bytes for a pinned version. |
| **Retention.** The retention purge exists in code but nothing runs it. | Records are kept indefinitely. |
| **A tested multi-worker or high-load profile.** One worker; capacity is unmeasured. | See "Workers and the login throttle". |
| **Key escrow for the MFA key.** | See "Multi-factor authentication key". |

Section "Unresolved risks" collects these with what to do about them. Regulatory
and clinical-governance questions (data protection, retention periods, audit
review, who may read logs) are outside what a deployment file can answer.

## What is here

| File | Purpose |
|---|---|
| `clinical/Dockerfile.slim` | The service image: plain Python base pinned by digest, non-root, no test tools. Targets `runtime` and `test`. Carries the final-report renderer (see "The final-report renderer in the image"). |
| `docker-compose.clinical.yml` | A separate Compose project: API, bundled PostgreSQL 16 (optional), init job, provisioning job, test profile. |
| `scripts/clinical-secrets.sh` | Creates and checks the secret files. Never overwrites, never prints. |
| `.env.clinical.example` | Non-secret configuration to copy to `.env.clinical`. |
| `clinical/docker-entrypoint.sh` | Reads `*_FILE` secrets into the environment for six listed variables. |
| `clinical/log_redaction.py`, `clinical/log_config.json` | Removes every query-parameter value from uvicorn's access log; the image starts uvicorn with this config. |
| `clinical/requirements.txt`, `requirements.lock` | Runtime dependencies: direct pins, and the full pinned set the image installs. |
| `clinical/requirements-dev.txt`, `requirements-dev.lock` | The same plus `pytest` and `httpx`, for CI and the `test` target. |

`clinical/Dockerfile` (built on the pipeline image) is the legacy image and is **superseded** (OPS-N14): it runs as root,
bypasses the entrypoint (no `*_FILE` secrets), starts uvicorn without the access-log redaction and copies the tests. It now
**refuses to build** unless `--build-arg I_UNDERSTAND_THIS_IS_SUPERSEDED=1` is passed; no Compose file uses it. Retiring it
altogether is the owner's decision. The slim image is the one this document describes.

### The final-report renderer in the image (RPT-01)

After sign-off the service renders the FINAL signed results JSON and both PDFs itself and stores the exact bytes with their
SHA-256 (migration 0019). The slim image therefore carries the renderer, and only the renderer:

* **Python packages.** `reportlab==5.1.2`, `Pillow==13.0.0` and `requests==2.34.2` (the last is imported at module level by the
  gnomAD provider the report stack loads; no request is made while rendering) are declared in `requirements.txt` and locked,
  with `certifi`, `charset-normalizer` and `urllib3`, in both lock files. Every previously locked line is unchanged. As before,
  the locks are version-pinned and **not hash-verified** (`--require-hashes` is not used); that risk is unchanged and still open.
* **A small part of the geper tree**, copied by file name (55 Python files and the header logo, about 2 MB; the pipeline, the
  models and everything else in `geper/` stay out of the image). `Dockerfile.slim.dockerignore` admits exactly those files.
  `clinical/tests/test_stab_slim_image_renderer.py` fails if the renderer starts importing a file that is not on the list, if
  the Dockerfile and the allow-list disagree, if the locks drift, or if a tree built from exactly the listed files renders a
  different report from the full tree.
* **A read-only root filesystem.** The report stack's logger would create `<cwd>/logs` at import; the service now gives each
  render its own temporary log directory (`GEPER_LOG_DIR`, under `/tmp`, removed with the render), so nothing is written under
  `/app`.
* **Finding it.** The service looks for the `geper` directory beside `clinical` (`/app/geper`); `GEPER_REPORT_ROOT` overrides.
  When it is absent the service reports the renderer as unavailable and the sign-off tool refuses before approving.

**Image size (estimate, not a measurement).** No image was built (no Docker daemon was available where this was written). On
disk, the new packages add about 27 MB to the installed virtualenv (86 MB to 113 MB; Pillow's bundled libraries are 14 MB of
that) and the renderer files about 2 MB, so roughly 29 MB uncompressed over the previous slim image. Measure the real figure
with `docker image ls` before and after a build; it has not been done.

**Not yet done (needs Docker):** `docker build -f clinical/Dockerfile.slim -t geper-clinical:slim .` has not been run; the
`pip install --no-deps` / `pip check` steps were reproduced outside Docker with the same locks, on CPython 3.12.3 (the base image
is 3.12.14), where `pip check` is clean. The locks' header says so. Run the build, `docker run --rm geper-clinical:slim python -c
"import reportlab, PIL, requests"`, and the sign-off flow against the built image before relying on it.

**Recommendation: supersede the `w125-clinical-service-up` branch.** That branch is
one commit that adds the clinical service to the *shared* `docker-compose.yml` and
`.env.example`, builds it from `clinical/Dockerfile` (the multi-gigabyte pipeline
image), and takes the database passwords as ordinary environment variables. This
document's stack is a separate Compose project with a clinical-only non-root image,
file-based secrets, an init job that verifies the migrations, and tests. The
branch was not modified, deleted or tested by this work; read-only inspection only.
Retire it once someone has confirmed that nothing on it is wanted that is missing
here. That decision, and the deletion, are the owner's.

### The final-artefact store (D-07)

The approved architecture keeps the **bytes** of every final signed report (the results JSON and both PDFs) in immutable,
versioned, object-locked storage; PostgreSQL keeps only the SHA-256, size, object key and version id (migration 0019). The
service writes the object first, reads it back and checks the hash, and only then commits the database row; on release it
re-reads and re-verifies. The application has no delete permission on the store and no delete method in its interface.

* **Configuration** (all non-secret; `.env.clinical.example`, passed through by `docker-compose.clinical.yml`):
  `CLINICAL_ARTIFACT_STORE=s3`, `CLINICAL_ARTIFACT_S3_BUCKET`, optional `CLINICAL_ARTIFACT_S3_PREFIX` and
  `CLINICAL_ARTIFACT_S3_REGION`, **`CLINICAL_ARTIFACT_LOCK_MODE`** (`GOVERNANCE` or `COMPLIANCE`) and
  **`CLINICAL_ARTIFACT_STAGING_RETENTION_DAYS`**. The last two have **no default**: the choice is a founder decision awaiting
  Legal/Privacy input (`docs/review/RPT01_D07_LOCK_MODE_COMPARISON.md`, `RPT01_D07_STAGING_RETENTION_PROPOSAL.md`).
* **Credentials** come from the platform (instance or workload role), never from these files. The bucket must be created with
  Object Lock and versioning enabled, and the service's identity must be allowed to put and get objects and set retention and
  legal-hold but **not** to delete object versions or bypass governance retention.
* **Fail closed.** With no store configured, or any setting missing or invalid, a report cannot be released and the sign-off
  tool refuses before approving; the API answers 409 `final_artifact_not_ready` or 503 `final_artifact_store_unavailable`.
  Nothing is released from a draft, an unverified or a missing artefact.
* **Verified so far:** the service logic, the provider-independent contract (against an in-memory test double) and the request
  shapes the S3 and on-premises providers send (against botocore's service model). **Not verified:** any real S3 bucket, any real
  MinIO or other S3-compatible service, an on-premises deployment, and the Object Lock behaviour of a real store. No Docker image
  was built.
* **Image size.** boto3, botocore, jmespath, s3transfer, python-dateutil and six are added to both locks (about 61 MB uncompressed
  by estimate on top of the renderer figure above); not measured.
* **Reconciliation.** `GET /review/final-artifacts/reconciliation` re-reads every stored artefact and reports missing or
  corrupted objects. Legal holds are placed and released through `/review/legal-holds` by the new `Legal and Privacy` role
  (migration 0020); a held report is never tombstoned.

### On-premises store (MinIO)

For a hospital that hosts GEPER itself, the signed reports can live in an S3-compatible store the hospital runs, instead of Amazon
S3. The provider is `CLINICAL_ARTIFACT_STORE=s3-compatible` (`clinical/artifact_store.py`, `S3CompatibleObjectStore`). It sends
exactly the same object requests as the Amazon provider, so every guarantee above holds: a lock mode and retain-until date on every
write, a SHA-256 the store verifies, read-back by version id, retention that can only be extended, legal hold, and no delete.

* **The store must support versioning and Object Lock.** Create the bucket with object locking (MinIO: `mc mb --with-lock
  ALIAS/BUCKET`, which also enables versioning; it cannot be added to an existing bucket). Before its first write the service
  reads the bucket's versioning and Object Lock configuration and **stores nothing** unless both are enabled. There is no weaker
  fallback: a store without Object Lock cannot hold signed reports. A MinIO deployment in the old filesystem (gateway/"fs") mode
  has no versioning and cannot be used.
* **Configuration.** In `.env.clinical`: `CLINICAL_ARTIFACT_STORE=s3-compatible`, `CLINICAL_ARTIFACT_S3_ENDPOINT_URL`
  (`https://HOST:PORT`, no path; plain http is refused), `CLINICAL_ARTIFACT_S3_BUCKET`, optional `CLINICAL_ARTIFACT_S3_PREFIX`,
  and the same `CLINICAL_ARTIFACT_LOCK_MODE` and `CLINICAL_ARTIFACT_STAGING_RETENTION_DAYS`, which still have no default. Start
  with the overlay `docker-compose.clinical.onsite-store.yml` on top of `docker-compose.clinical.yml`.
* **Credentials** are an access key pair for a MinIO user created for GEPER, given only as two file secrets
  (`CLINICAL_ARTIFACT_S3_ACCESS_KEY_ID_FILE`, `CLINICAL_ARTIFACT_S3_SECRET_ACCESS_KEY_FILE`; the overlay mounts
  `./secrets/clinical_artifact_s3_access_key_id` and `./secrets/clinical_artifact_s3_secret_access_key`). The ambient AWS
  credential chain is never used, and `AWS_ENDPOINT_URL` is still refused. These settings are refused with `CLINICAL_ARTIFACT_STORE=s3`.
* **TLS** is always verified. If a hospital CA signs the store's certificate, mount it into the container and name it with
  `CLINICAL_ARTIFACT_S3_CA_BUNDLE` (the overlay's `CLINICAL_ARTIFACT_S3_CA_BUNDLE_IN_CONTAINER`).
* **The GEPER user's policy** (MinIO accepts S3 policy JSON) is `deployment/minio/geper-user-policy.json`. It allows only what
  the code calls, on the bucket and prefix: `s3:PutObject`, `s3:GetObjectVersion`, `s3:PutObjectRetention`,
  `s3:GetObjectRetention`, `s3:PutObjectLegalHold`, `s3:GetObjectLegalHold`, `s3:ListBucketVersions`, `s3:GetBucketVersioning`
  and `s3:GetBucketObjectLockConfiguration`. It **denies** a write without an Object Lock mode, a read without a version id
  (MinIO otherwise lets `s3:GetObjectVersion` read the latest version unpinned, as the first CI contract run showed; MinIO
  always sets `s3:versionid`, to an empty string when none is given, so the policy denies that case as well as a missing key), and
  `s3:DeleteObject`, `s3:DeleteObjectVersion`, `s3:BypassGovernanceRetention`, tagging and bucket administration.
* **Lock mode on premises.** In `GOVERNANCE` mode a MinIO administrator with bypass rights can still delete a locked version; in
  `COMPLIANCE` mode nobody can until the date passes. Whoever controls the server's disks can always destroy the data, which no
  object lock prevents, so an on-site store also needs an off-host replica (MinIO bucket replication to a second site, itself
  locked). The lock-mode choice remains the open founder/Legal decision above.
* **Supported only after its own contract run.** A given store is supported once
  `scripts/run_artifact_store_contract.py contract --s3-compatible-endpoint https://HOST:PORT --bucket TEST_BUCKET
  --confirm-disposable-bucket TEST_BUCKET --lock-mode GOVERNANCE` has passed against a disposable bucket on it, with a throw-away
  key in `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY`. This has **not** yet been run against any real MinIO.

### Patient and sample identity on the signed report (RPT-02)

The founder's decision is that the signed report carries the **platform sample ID** and an **approved privacy-preserving patient
identifier**, never the full name. Only the first is implemented, and it is **off by default**:

* `CLINICAL_REPORT_PLATFORM_SAMPLE_ID=1` adds a "Platform Sample ID" row (beside the VCF-derived "Sample ID") to both PDFs and a
  `platform_sample_id` field to the signed results JSON. Enable it only after Clinical has reviewed how it appears. With it on and
  the interpretation's sample unresolvable, finalising refuses instead of producing a report without the identifier.
* It is not part of the canonical content hash; the stored final artefact's SHA-256 (D-07) binds what was printed.
* **D-02 (already decided, now enforced).** A submitted VCF must have exactly **one** sample column and it must equal the platform sample's UUID; a multi-sample VCF or any other column name is refused at submission validation with a lab-operator exception (`vcf_multi_sample`, `vcf_sample_mismatch`) and the engine does not run. Lab pipelines that name the sample column otherwise must rename it to the platform sample UUID before upload.
* **No patient identifier is printed.** Its format needs Clinical and Legal/Privacy approval, which has not been given; nothing is
  derived or guessed. The patient block stays the de-identified default plus the physician.

## Quick start

For a local, single-machine stack with the bundled database. Requirements: Docker
with Compose v2.20 or later. Commands run from the repository root.

```bash
scripts/clinical-secrets.sh                      # creates ./secrets/* (git-ignored)
cp .env.clinical.example .env.clinical           # then edit; see "Secrets" for CLINICAL_UID
docker compose -f docker-compose.clinical.yml --env-file .env.clinical \
    --profile with-db up -d --build
```

This starts, in order: the database, the **init** job (roles, migrations,
verification), then the API on `127.0.0.1:8000`. Check it:

```bash
curl http://127.0.0.1:8000/readyz        # {"status":"ready","database":"ok","schema":"ok"}
docker compose -f docker-compose.clinical.yml --env-file .env.clinical ps
```

Then create the first administrator (next sections). To stop without losing data:
`down`. **`down -v` deletes the database volume.**

Use `-p NAME` to run a second copy under another project name; volumes and
networks are prefixed with the project name, and no container names are fixed.

## Secrets

Secrets are files, not environment variables, so they stay out of `docker
inspect`, the image and the Compose file. `scripts/clinical-secrets.sh` creates
fourteen files in `./secrets/` (DATA-11 cutover: one login role and one DSN per component, see
`docs/review/DATA11_APPLICATION_CUTOVER.md`; migration 0024 added the two platform files below, so a deployment WITHOUT the platform plane runs the script with `--no-platform` and has twelve):

| File | Used by |
|---|---|
| `postgres_password` | the bundled database |
| `clinical_app_password`, `clinical_retention_password` | the init job sets the two legacy login roles' passwords |
| `clinical_web_password`, `clinical_worker_password`, `clinical_auth_password` | the init job sets the three application roles' passwords (all three or none) |
| `clinical_bootstrap_dsn` | the init job (database administrator connection) |
| `clinical_web_dsn` | the API, every route except the two login routes (role `clinical_web`: the database binds the tenant from the session token) |
| `clinical_auth_dsn` | the API's two login routes only (role `clinical_auth`: verifies credentials and mints sessions) |
| `clinical_worker_dsn` | the two processing workers (`docker-compose.processing.yml`; role `clinical_worker`). **Their container user is 10002, not the clinical stack's 10001, and Compose ignores a secret's owner and mode: `chown 10002:10002` this one file** (VF-16; `docs/PROCESSING_DEPLOYMENT.md`, "Container user, filesystem and mounts") |
| `clinical_dsn` | the provisioning job only (`clinical_app`, now INSERT-only on four tables) |
| `clinical_platform_password` | the platform plane's one-shot `clinical-platform-init` job ONLY (profile `platform`), which gives the role `clinical_platform` its LOGIN; not read by `clinical-init`, so without the profile the role stays NOLOGIN (migration 0024; `docs/onboarding/ENVIRONMENT_VARIABLES_AND_SECRETS.md`) |
| `clinical_platform_dsn` | the platform service and the two-operator bootstrap job (`clinical_platform`; profile `platform` / `ops`) |
| `clinical_totp_key_share_a`, `clinical_totp_key_share_b` | the API (the two halves of the key that encrypts stored MFA secrets; made by the TWO CUSTODIANS with `python -m clinical.key_custody`, **not** by the script; see "Multi-factor authentication key: two custodians") |
| `clinical_first_admin_password` | the provisioning job; delete it after use |

The script's guarantees, each covered by a test:

* **It never overwrites.** An existing file is kept exactly as it is, including
  its mode. To rotate one, delete that file and run the script again.
* **It never prints a secret value.**
* **It creates the directory mode 700 and the files mode 600**, whatever the
  caller's `umask`, and refuses to create anything where git would track it.
* `scripts/clinical-secrets.sh --check` verifies the files without changing them:
  presence, non-empty, single line, modes, git status, and that each connection
  string agrees with its password file.

`.gitignore` ignores `secrets/` and `.env.clinical`. Never commit either.

**File ownership (unverified on native Linux).** Docker Compose ignores `uid`,
`gid` and `mode` on file secrets (verified on Compose 5.4.0; it prints a warning),
so a secret file is bind-mounted with the host's ownership and mode. On Docker
Desktop ownership is flattened and the default container user (10001) can read
the files. On a native Linux host a mode-600 file owned by you is **not** readable
by uid 10001: set `CLINICAL_UID` and `CLINICAL_GID` in `.env.clinical` to the
owner's ids (`id -u`, `id -g`; `--check` prints them). The image works with any
uid. This arrangement was reasoned from the Compose behaviour and has not been run
on a native Linux host.

**Using an externally managed PostgreSQL.** Omit `--profile with-db`, replace
`clinical_dsn` and `clinical_bootstrap_dsn` with the real connection strings
before the first `up`, and ignore `postgres_password`. The bootstrap step needs
`CREATEROLE`; managed services that withhold it need the two roles created by
their administrators first (unverified). The database network is `internal` in
the bundled setup; for an external database the API and init job are also on the
`app` network so they can route out.

## Database connection encryption and object-store encryption (QA audit BE-005, BE-001)

**Database TLS.** Every serving DSN (`CLINICAL_DSN`, `CLINICAL_WEB_DSN`, `CLINICAL_AUTH_DSN`, `CLINICAL_WORKER_DSN`, `CLINICAL_PLATFORM_DSN`) must either point at this
machine (a Unix socket, `localhost`, a loopback address) or carry `sslmode=verify-full`; `require` and `verify-ca` are refused. A DSN that fails refuses to start the
service and fails `/readyz` as `database_tls_not_enforced`, naming the variable (never the DSN). Put the option in the DSN secret file, for example
`postgresql://clinical_web:...@db.example:5432/clinical?sslmode=verify-full&sslrootcert=/run/secrets/db_ca.pem`; the CA file is the operator's to provide and mount.
`CLINICAL_DB_TLS=off` is the one named way out for a local development stack where the database is another container; it is logged at start-up and is never a
default. This is a **configuration** check: it does not prove the certificate chain or what the network does. `scripts/managed_pg_preflight.py` checks that a live
connection is in fact encrypted, and that remains a step of the hospital's own acceptance.

**Object store (final artefacts).** `CLINICAL_ARTIFACT_S3_SSE_KMS_KEY_ID` (optional) makes every object write ask for SSE-KMS under that key; unset, objects use whatever
default encryption the bucket has. The bucket's own default encryption is checked by the auditor tooling (`scripts/run_artifact_store_contract.py`, `docs/review/s3/auditor_doctor_policy.json`), not by the runtime role, which keeps its minimal IAM list. The bucket, the KMS
key and its policy are the operator's; nothing here creates or assumes them. Whether the source VCF bytes held in the database also need application-level encryption is
an open decision, listed in the key-management document that accompanies the KMS change.

## Database initialisation and migrations

**Role passwords and the server log (OPS-N12).** PostgreSQL has no bind parameter for a role password, so `ALTER ROLE ... PASSWORD` /
`CREATE ROLE ... PASSWORD` must carry it in the statement text, and a server that logs statements (`log_statement` = `ddl` or
`all`, which managed services often set; `log_min_error_statement` after a failed statement; an extension that records query text)
writes whatever the statement contains. `python -m clinical.bootstrap` therefore computes a **SCRAM-SHA-256 verifier on the client**
(libpq's `PQencryptPasswordConn`) and sends that: the statement and so the log hold a salted hash, not the password. Measured on
PostgreSQL 16.15 with `log_statement = ddl`: the old statement put `PASSWORD 'CLEARTEXT-...'` in the log, the new one logged only
`PASSWORD 'SCRAM-SHA-256$4096:...'`. What this does **not** remove: the verifier is exactly what the server stores in
`pg_authid`, so anyone who can read the log can mount an offline guess against it; keep the log as protected as the catalogue. A
fresh random salt is used on every run, so each `up` stores a different (equally valid) verifier for the same password. If the
verifier cannot be computed the command stops; it never falls back to the cleartext statement. A server whose `pg_hba.conf` uses
`md5` accepts a SCRAM verifier too. A managed service that rejects pre-hashed passwords needs `--roles-managed-externally`.

The **init** job runs `python -m clinical.bootstrap && python -m clinical.migrate
--migrate && python -m clinical.migrate --verify`, and the API does not start unless
it exits 0.

* On an **empty database** it creates the two login roles and applies every migration
  in order (0001 to 0013 at the time of writing). *Verified, historical*: this was
  observed when the newest migration was 0009 (it applied 1 to 9 and the verifier
  reported OK at version 9); that stack run was not repeated for 0010 or 0011, which
  are covered by the migration test suites instead. The result was catalog-identical (602 columns, constraints, indexes,
  triggers and privilege facts) to a database built directly from `clinical/schema.sql`.
* On a **current database** it is a no-op. *Verified*: running the deploy command a
  second time updated the two roles' passwords, applied nothing, verified OK, left
  the catalog, the migration history (including `applied_at`) and the table count
  unchanged, and did not recreate the API container.
* On a database that **has the schema but no migration history** it refuses and
  the API does not start. That needs a deliberate `python -m clinical.migrate
  --adopt-existing` by an operator, never automatically.
* Migrations are forward-only. There is no down-migration; rollback means restoring
  a backup. Migration 0007 and 0009 refuse, with a count, if existing data would
  violate the new constraint, and change nothing.

`/readyz` re-checks the migration state on every call, so a database that drifts
or is behind is reported not ready (503) with the reason named.

### How the migration runner takes locks, retries, and reports failure

*Verified on PostgreSQL 16.15 (real server, scratch databases) unless marked otherwise.*

* **One runner at a time, held per migration.** Each migration runs in ONE transaction that first takes a
  transaction-scoped advisory lock (`pg_advisory_xact_lock`), re-reads whether the migration is already recorded,
  then applies it and writes its history row. A second runner waits up to `--lock-timeout` (default 30 s) and then
  refuses with exit 2, having applied nothing. Six runners started together applied each migration exactly once, three
  rounds in a row. Because the lock is per migration, racing runners may SPLIT a pending set between them (one applies
  1..12, the other 13); what is guaranteed is that every migration is applied by exactly one runner, in order, none twice. The lock is released by PostgreSQL when the transaction ends: nothing can be left held.
* **Table locks are waited for briefly, then retried.** A migration's `ALTER TABLE` needs a lock that conflicts with an
  open write transaction, and while it waits every NEW writer queues behind it (measured: three writers stalled for the
  whole wait). So each attempt waits at most `--ddl-lock-timeout` (default **5 s**), a timed-out attempt rolls back
  completely, and the runner retries up to `--ddl-lock-attempts` (default 5) with a growing, jittered pause during which
  nothing is queued. A migration that PostgreSQL picks as a deadlock victim (SQLSTATE 40P01) is retried the same way
  (it also rolls back completely); the final message counts how many attempts were deadlock victims. If every attempt fails it exits 2, names the open transactions that are in the way (pid, role,
  state and age; never their SQL text) and says the database is unchanged by that migration. Raising the timeout does
  not fix this, it only lengthens the stall; the remedy is to let the long transaction finish or to pick a quieter time.
* **Look before you leap.** `python -m clinical.migrate --preflight` is READ-ONLY: it lists pending migrations,
  whether another runner is active, and open transactions older than 30 s that could stall the migration. Run it
  first on a live system. A role that is not a superuser or a member of `pg_read_all_stats` cannot see other roles'
  transactions; the report says so. It also reports PREREQUISITES of pending migrations that are not about data (a
  missing, INVALID or conflicting audit index, a name collision) as `STOP (operator)`, counted in the exit code, and
  never says "none would block" for a check it could not evaluate: such checks are printed `NOT EVALUATED`.
* **Exit codes.** `0` ok. `1` configuration missing or the database unreachable. `2` the runner refused, and nothing
  of that migration was applied: another runner held the lock, a migration's own deliberate refusal (its message is
  printed, no traceback), lock contention that outlasted every attempt, or a mismatch with history. `3` the database is
  not at the version this code expects. `5` (`--preflight` only) existing rows would make a pending migration refuse
  (see "Upgrading to migrations 0012 and 0013"). `4` any other database error (SQLSTATE and the server's one-line message; a
  privilege error adds a hint to run as the role that owns the tables). After exit 2 or 4 the command prints the
  database's state; every migration is all-or-nothing, so it is always a clean version, and repeating `--migrate` is safe.
* **Connection poolers.** The lock above is correct behind PgBouncer in transaction pooling. *Measured with PgBouncer
  1.22.0* (transaction pool of one server connection, a pool of four, and session pooling): the former session-level lock
  admitted TWO runners behind a one-connection transaction pool, the current lock refuses the second, and concurrent
  runners apply each migration once in all three modes. The migration and bootstrap commands connect with prepared
  statements disabled (`prepare_threshold=None`), because a pooler without `max_prepared_statements` fails them with
  `prepared statement ... does not exist`. Reproduce with `clinical/tests/rem_pooler_harness.py` (opt-in; it needs a
  PgBouncer, which the repository does not ship; no CI job runs it). PgCat 1.2.0 was run through the same checks with
  `scripts/pooler_checks/pgcat_harness.py` (transaction pool of one and of four, session mode: 8 of 8). Other poolers and
  PgBouncer versions: not verified.
* **Not verified:** PostgreSQL versions other than 15, 16 and 17, a managed service, and timings on a real (not synthetic)
  production-sized database under the real request mix.

### Migration 0010 revokes TEMPORARY on the database

Migration 0010 (call sets, Genome Analysis Phase 2) runs three statements against the
database it is applied to, naming that database (`current_database()`):

```sql
REVOKE TEMPORARY ON DATABASE <this database> FROM PUBLIC;
REVOKE TEMPORARY ON DATABASE <this database> FROM clinical_app;
REVOKE TEMPORARY ON DATABASE <this database> FROM clinical_retention;
```

A database built directly from `clinical/schema.sql` ends in the same state. The reason is
defence in depth beside the pinned `search_path` (it closes the `pg_temp` shadowing route);
the repository itself creates no temporary tables (checked by search when the migration was
written).

What this means in operation:

* **It is database-wide, not limited to the two application roles.** The default grant of
  `TEMPORARY` lives on `PUBLIC`, so every role in that database that held it only through
  `PUBLIC` loses it. Other databases in the same cluster are not affected.
* **Anything that creates temporary tables in this database now fails** with *permission
  denied to create temporary table*: ad-hoc sessions, reporting tools, scripts. Nothing in
  this repository does; tools outside it were not examined.
* **Who can apply it.** The database owner or a superuser. The migration checks first and
  refuses, changing nothing, if the administrative role is neither
  (`migration 0010 refused: … neither owns this database nor is a superuser, so cannot
  revoke TEMP`). On a managed database whose administrative role is neither, the migration
  will not apply until that is resolved. Check this before the upgrade (the preflight in
  "Upgrading a running stack" does); `migrate --status` alone does not.
* **Nothing in the stack undoes it, and there is no down-migration.** Restoring the
  privilege is an explicit action by the database owner or a superuser, for a specific role:
  `GRANT TEMPORARY ON DATABASE <database> TO <role>;`.
* **Do not restore it to `PUBLIC` or to the application roles.** The migration's own
  post-conditions, which `/readyz` and `python -m clinical.migrate --verify` re-evaluate,
  require that neither `clinical_app` nor `clinical_retention` has `TEMPORARY` on the database
  (including through a role they are members of) and that `PUBLIC` does not. Granting it to
  `PUBLIC`, to either application role, or to a role they inherit from makes the service
  report `schema_drift`. Granting it to a separate login that those roles are not members of
  does not.
* **A restore does not carry this revoke by itself.** A `pg_dump -Fc` / `pg_restore`
  round trip loses it, the restored database has the default `TEMPORARY` grant on `PUBLIC`
  again, and the service reports `schema_drift` (`/readyz` 503) until the owner applies the
  revoke again. *Observed* on the rehearsal stack; the fix is a step in "Backup and restore"
  below. Run `python -m clinical.migrate --verify` after every restore.

These statements come from the migration text and its tests; the `GRANT` and `--verify`
commands above were not run against this stack.

### Upgrading to migration 0011 (the consents index)

Migration 0011 adds `consents_patient_scope_latest`, the index the consent rule's
"latest consent" lookup needs. It changes **performance only**, never an answer: without
it each lookup scans the whole `consents` table (about 20 ms per lookup at 300,000
consents on a synthetic database, against about 0.02 ms with it; a later synthetic run at
5,000,000 consents is in "Rehearsal findings" below).

**A new database needs nothing.** `consents` is empty, so the migration builds the index
itself, instantly. A database built from `schema.sql` already has it.

**A database that already holds consents does not get the index built by the migration**,
because a plain build blocks writes to `consents` for its whole duration and
`CREATE INDEX CONCURRENTLY` cannot run inside the migration's transaction. **The operator
builds it first, then the migration adopts it.** If it is absent, invalid or different in
any respect, the migration refuses, records nothing and changes nothing. *Tested*: the
migration command (`python -m clinical.migrate --migrate`) exits non-zero in that case and
the database is left exactly as it was. *Rehearsed* on a disposable Compose stack: the
init job exits 1 and the API container is not started by `up -d`, **but `up -d` first
removes the API container that was serving**, so a failed `up -d` upgrade leaves no API at
all. Upgrade with the staged sequence below instead. A refused 0011 does not undo 0010,
which is a separate migration and stays applied (database at version 10, `TEMPORARY`
already revoked). The migration never repairs, rebuilds or removes an index.

The sequence (run it against the target database *before* `up` starts the init job; the
init job runs migrations automatically and nothing in this stack pauses it):

1. Back up the database and `secrets/` (above).
2. Check the context, then that no invalid index and no relation of that name exists. Run
   these read-only queries in `psql` against the target database:

   ```sql
   -- context: the database you mean, the role you are, and that `consents` resolves
   SELECT current_database(), current_user, current_schemas(false), to_regclass('consents');
   -- expected: your database name, the administrative role, {public}, consents

   -- any relation already using the agreed name (an index, table, view...)
   SELECT c.relname, c.relkind FROM pg_class c
    WHERE c.relnamespace = 'public'::regnamespace AND c.relname = 'consents_patient_scope_latest';
   -- expected: zero rows (otherwise stop; see step 6)

   -- leftover invalid indexes on consents
   SELECT indexrelid::regclass FROM pg_index
    WHERE indrelid = 'consents'::regclass AND NOT indisvalid;
   -- expected: zero rows
   ```
3. Build it with `CREATE INDEX CONCURRENTLY consents_patient_scope_latest ON consents
   (org_id, patient_id, scope, recorded_at DESC, consent_id DESC)`, in **autocommit**
   (not inside a transaction), as the table's owner (the administrative role), from a
   session that stays open for the whole build, with a `lock_timeout` set. It scans the
   table twice and waits for older transactions; watch `pg_stat_progress_create_index`.
   For the bundled database, `docker compose … exec clinical-db psql -U postgres -d clinical`
   is the analogue of the `pg_dump` command below (`clinical` is the bundled default
   database name; use yours); the runtime image carries no `psql`.
4. Verify it. Repeat the context query from step 2, then:

   ```sql
   SELECT indexdef FROM pg_indexes
    WHERE schemaname = 'public' AND tablename = 'consents' AND indexname = 'consents_patient_scope_latest';
   -- expected, exactly one row, exactly this text:
   -- CREATE INDEX consents_patient_scope_latest ON public.consents USING btree (org_id, patient_id, scope, recorded_at DESC, consent_id DESC)

   SELECT i.indisvalid, i.indisready, i.indislive, i.indisunique,
          i.indpred IS NULL AS no_where, i.indexprs IS NULL AS no_expressions,
          i.indnkeyatts, i.indnatts, c.reloptions
     FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
    WHERE c.relnamespace = 'public'::regnamespace AND c.relname = 'consents_patient_scope_latest';
   -- expected, exactly one row: t, t, t, f, t, t, 5, 5, and reloptions NULL
   ```

   The definition text pins the method, columns, order, directions, absence of `WHERE` and
   `INCLUDE`. The migration additionally checks operator classes and collations (a default
   build on these columns passes), and refuses anything else. *Verified*: the queries
   above return the stated values on a database built from `schema.sql` (PostgreSQL 16).
5. Only then run the init job and swap the API as in "Upgrading a running stack" below.
   Do not use a bare `up -d` for an upgrade.
6. If step 3 is interrupted or fails, PostgreSQL leaves an **invalid** index of that name.
   Remove it by hand and build it again; the migration will refuse it until you do.

*Verified*: the index-building and verification queries above were run on a disposable
PostgreSQL 16 cluster holding 600,000 synthetic consents; the build took about one second
with no concurrent writers, and the verification returned exactly the stated values. A
build on a production table was not rehearsed; a synthetic run with 5,000,000 consents and
live writers is in "Rehearsal findings" below. Watch `pg_stat_progress_create_index` on the
real build.

Once applied, `/readyz` checks on every call that **some** valid index with that shape
exists (not that one particular name does), so removing the index makes the service report
`schema_drift`. Replace it by adding the new index first and removing the old one in a
later migration.

### Upgrading to migrations 0012 and 0013 (report-chain uniqueness, actor integrity)

*Verified on PostgreSQL 16.15 in isolated scratch databases only; never run against a real or hospital database.*

**What they add.** **0012 (DBP-11)** adds three unique indexes: one retraction per report
(`report_retractions_one_per_report`, key `(org_id, report_id)`, the FULL key), one successor per amendment
(`amendments_one_successor`) and one first amendment per original (`amendments_one_first_per_original`). The application
already takes the report row's lock before it retracts or amends, so concurrent callers take turns; the indexes are the
database-level backstop for any writer that does not. **0013 (DBP-32)** adds `test_genes.org_id` (backfilled from the
parent test, `NOT NULL`, composite foreign key to `tests`), 11 composite `(org_id, user_id)` foreign keys on the "who did
it" columns of seven tables, and four indexes (`orders_org_created`, `fastq_sets_org_sample`, `fastq_sets_org_checksums`,
`audit_org_timestamp`). It deliberately does NOT key `patient_sessions.terminated_by` (it holds either a patient login or a
staff user), the two TEXT actor columns of the exception tables, or `audit_log`.

**Existing invalid rows are REPORTED, never repaired.** If any existing row would break a new key, the migration refuses with
counts, changes nothing, and says to report it to the authorised data owner. No command in this repository deletes,
re-attributes or rewrites such a row; deciding which row stands is a clinical-governance or data-owner decision. Find out
BEFORE the window:

```bash
python -m clinical.migrate --preflight                 # counts only; exit 5 if any pending migration would refuse
python -m clinical.migration_preflight --details 12    # identifiers and counts only, for the authorised reviewer
python -m clinical.migration_preflight --details 13
```

Both are READ ONLY (the connection is put in a READ ONLY transaction first) and select no name, date of birth or free text.
A non-zero result is a STOP: give the list to the authorised owner and do not run `--migrate` until they have decided.

**The audit index is pre-built by the operator, and only that one.** If `audit_log` holds rows, 0013 refuses until the
operator has built the index without blocking writers; the other three indexes are built inside the migration (their tables
are lab-scale). Prerequisites, in order:

1. Run `python -m clinical.migrate --preflight` (exit 5 and a `STOP (operator)` line if the index is missing, INVALID,
   not the agreed definition, or the name is taken by something else; nothing is changed by looking).
2. As the table owner, outside any transaction, build it (it does not block writers, but it scans the table twice and
   waits for older transactions, so allow time on a large table; the command is below):
3. Check `pg_index.indisvalid` / re-run `--preflight`. If a previous build was interrupted it leaves an INVALID index:
   `DROP INDEX audit_org_timestamp` and build it again. 0013 only ADOPTS a valid index of exactly the agreed definition
   (non-unique, no predicate, no expression, key `(org_id, "timestamp", log_id)`); it never repairs, rebuilds or drops one.

```sql
CREATE INDEX CONCURRENTLY audit_org_timestamp ON audit_log (org_id, "timestamp", log_id);
```

**Locks while 0013 runs, and the maintenance window it needs.** Locks are taken in one fixed order and held until the
single commit, in an order chosen to AGREE with the application's own multi-table write order (a migration that locks A
then B deadlocks with a request that writes B then A): `tests` before `test_genes`; `samples` before `orders`; `users`
before `role_assignments` before `sessions`; `audit_log` last. Invalid data is refused BEFORE any write lock is taken.

| Step | Tables locked | What waits meanwhile |
|---|---|---|
| 1 | `tests`, `test_genes` (the latter ACCESS EXCLUSIVE for ADD COLUMN) | test creation; reads of the test catalogue |
| 2 | `samples`, `orders`, `consents`, `fastq_sets`, three index builds | sample, order and consent writes (seconds at lab scale; measured 1-3 s per index at 2M rows) |
| 3 | `users`, `role_assignments` and ten foreign keys | login, user administration |
| 4 | `sessions` (requested NOWAIT and polled, see below), its one foreign key, then the audit step and commit | **every authenticated request**, but only for the length of the foreign-key scan: the migration never queues on `sessions` |

So run 0013 in a **maintenance window with the API drained or stopped**, not under live traffic. The sessions lock is the
shortest and last window (one foreign-key validation scan of `sessions`).

**Measured on a synthetic rehearsal** (PostgreSQL 16.15, one 4-core machine shared by server and load generator;
2,003,000 sessions, 1,000,000 orders, 1,200,000 samples, 10,000,000 audit rows; 200 authenticated requests/s plus writers;
`scripts/migration_rehearsal/`, results in `docs/review/FINAL_RELEASE_READINESS_REPORT.md`): the whole of 0012 and 0013 took
about 5 s warm and 5.5 s cold; `sessions` was held for about 0.1-0.2 s (100 ms sampling resolution) and `users` for about 1 s;
the slowest authenticated request that overlapped the migration took 0.20-0.24 s; order, sample and consent writes waited up
to 2.5-3 s and `create_test` up to 3.5-4.6 s during the index builds. **These numbers belong to that synthetic database and
that machine.** Your `sessions` and `users` tables decide the real figure: rehearse on a production-sized copy first.

**Why the sessions lock is polled.** A lock request that has to wait is queued, and every request arriving behind it queues
too. Measured with a transaction holding one session row open: before the change every authenticated request stalled for the
whole 5 s wait (max 5.05 s); after it, the slowest in-flight request was 0.52 s because the migration polls
(`LOCK TABLE sessions ... NOWAIT`, every 20 ms, up to 5 s) instead of queueing. If no gap appears it raises
`lock_not_available`, the runner rolls the whole migration back and retries it. **While it polls, 0013 still holds the
locks it took earlier** (`users`, `orders`, `samples`, `consents`, `tests`, `test_genes`): measured, writers to those tables
waited 5-8 s during a failed attempt. A long transaction on any of these tables therefore delays the writers, not the
authenticated requests; `--preflight` lists such transactions. Table locks are waited for 5 s per
attempt and the whole migration is rolled back and retried (including after a deadlock victim); that bounds how long the
migration queues writers, not how long the steps run once the locks are held.

**Deadlocks: status.** The lock order was verified against the six multi-table writers found by a code scan, with
deterministic two-session interleavings on PostgreSQL 16.15 (the previous order deadlocked; the current one does not). It is
**NOT VERIFIED** for paths a scan cannot see (nested or dynamic calls, other services, owner-run scripts) or under real
production traffic: that needs a production-sized copy with production-like concurrent load. A new multi-table writer must
follow the order above or the migration must change before it is applied (pinned by `test_rem_lock_order_contract.py`).

**Sequence (each environment, after backup).** `--preflight` (data and stalling transactions) to zero; build the audit index
if the table has rows; run the staged sequence below (not a bare `up -d`, which first removes the serving API container);
`--verify`. A refusal exits 2 with the reason and the database state; repeating `--migrate` after fixing the cause is safe.
Table locks are waited for 5 s per attempt and retried (see "How the migration runner takes locks"): check that no long
write transaction is open first, because each foreign-key add holds its lock until the migration commits.

**Release pairing.** `create_test` writes `test_genes.org_id` in the same release as 0013. An OLDER build against the new
schema has that insert refused (`NOT NULL`) inside `create_test`'s own transaction, so nothing is half-written; the old
build's other paths are unaffected. The report-chain row lock needs no schema and is already in the code.

**Rollback** is restoring the backup (migrations are forward-only). For a database with no later migration, and only
TOGETHER with putting back an image that does not contain these two files, the DDL can be reversed by hand as the
administrative role (take a backup first; order matters, 0013 first; the short lock timeout makes it give up and be repeated
instead of stalling writers for long):

```sql
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE test_genes DROP CONSTRAINT test_genes_added_by_user_fk;
ALTER TABLE test_genes DROP CONSTRAINT test_genes_test_org_fk;
ALTER TABLE test_genes DROP COLUMN org_id;
ALTER TABLE orders DROP CONSTRAINT orders_ordered_by_user_fk;
ALTER TABLE samples DROP CONSTRAINT samples_collected_by_user_fk;
ALTER TABLE samples DROP CONSTRAINT samples_received_by_user_fk;
ALTER TABLE samples DROP CONSTRAINT samples_qc_recorded_by_user_fk;
ALTER TABLE consents DROP CONSTRAINT consents_recorded_by_user_fk;
ALTER TABLE consents DROP CONSTRAINT consents_withdrawn_by_user_fk;
ALTER TABLE tests DROP CONSTRAINT tests_approved_by_user_fk;
ALTER TABLE role_assignments DROP CONSTRAINT role_assignments_assigned_by_user_fk;
ALTER TABLE role_assignments DROP CONSTRAINT role_assignments_revoked_by_user_fk;
ALTER TABLE sessions DROP CONSTRAINT sessions_terminated_by_user_fk;
DROP INDEX orders_org_created, fastq_sets_org_sample, fastq_sets_org_checksums;
DROP INDEX audit_org_timestamp;   -- not if another migration or feature now relies on it
DELETE FROM schema_migrations WHERE version = 13 AND name = 'actor_integrity_and_list_indexes';
DROP INDEX report_retractions_one_per_report, amendments_one_successor, amendments_one_first_per_original;
DELETE FROM schema_migrations WHERE version = 12 AND name = 'report_chain_uniqueness';
COMMIT;
```

**Not verified:** a managed PostgreSQL service (no provider was available: run
`scripts/managed_pg_compat/check_managed_pg.py` against the provider's disposable database), Kubernetes, and timings on a
real production-sized database under the real request mix. Verified on synthetic data and throwaway servers: PostgreSQL
15.20, 16.15 and 17.12 (whole clinical suite and a 16-scenario upgrade matrix), the real Compose path
(`scripts/compose_validation/validate_compose_clinical.sh`, 25 checks) and a synthetic rehearsal at 2,003,000 sessions and
10,000,000 audit rows (`scripts/migration_rehearsal/`); results and limits are in
`docs/review/FINAL_RELEASE_READINESS_REPORT.md`.

### Kubernetes: what differs from the Compose path (analysis only, **NOT VERIFIED on a cluster**)

The repository ships no Kubernetes manifests, and no cluster was available when this was written; nothing below was run on
Kubernetes. It is derived from the Compose behaviour that WAS run (`scripts/compose_validation/validate_compose_clinical.sh`,
25 checks) and from how the code behaves.

* **Run `bootstrap` + `migrate --migrate` + `--verify` as ONE Job** (`parallelism: 1`, `completions: 1`, a `backoffLimit` that
  tolerates the database not being ready yet, and an `activeDeadlineSeconds` of at least 30 minutes: five 5 s lock attempts per
  migration plus the work itself). Compose's `depends_on: service_healthy` has no equivalent; the Job's retries replace it
  (`bootstrap` exits 1 with a one-line message when the database is unreachable, measured in Compose).
* **Do not put the init step in an `initContainer` of a Deployment with more than one replica.** Every replica start would run
  `bootstrap`, which issues `ALTER ROLE ... PASSWORD`; concurrent role DDL on the same role fails with SQLSTATE `XX000`
  "tuple concurrently updated" (seen once, on PostgreSQL 15, when two sessions altered the same roles at the same time). The
  migrations themselves are safe to start concurrently (one runner at a time, measured with three and six runners), but the
  bootstrap is not designed to be.
* **0013 needs a maintenance window (above):** use `strategy: Recreate` or scale the API to zero for the window. A
  `RollingUpdate` keeps old pods writing `sessions` and running the old `create_test`, which 0013 refuses (the documented
  release pairing).
* **Probes:** `readinessProbe` on `/readyz` (it checks the schema verdict, so a pod is not Ready against a database it does
  not match), `livenessProbe` on `/healthz` (answers without the database), and a `startupProbe`. Compose's health check uses the
  same endpoints.
* **Secrets:** the service reads `*_FILE` variables; mount each Kubernetes Secret as a file (`defaultMode: 0400`), run as the
  image's UID/GID `10001` (`runAsUser`, `fsGroup`), keep `readOnlyRootFilesystem: true` with an `emptyDir` on `/tmp`, drop all
  capabilities and set `allowPrivilegeEscalation: false` (the Compose hardening).
* **Network:** replace Compose's `internal` networks with a `NetworkPolicy`: the database accepts connections only from the init
  Job and the API pods. The init Job needs the database owner/administrative DSN; the API pods must receive only the
  application DSN.
* **Poolers:** a transaction-mode PgBouncer or PgCat in front of the database is supported for the migration step (measured with
  PgBouncer 1.22.0 and PgCat 1.2.0, pools of one and several, session mode; see the validation section). Other poolers: not verified.
* **Termination:** a Job killed mid-migration loses its connection; the migration is one transaction, so it rolls back and the
  next run starts clean. The runner lock is transaction-scoped and is released by PostgreSQL.

### Upgrading a running stack: the staged sequence

**Why not `up -d`.** `docker compose up -d` does the migration and the API replacement in
one command. When the image changed, Compose removes the running `clinical-api` container
*before* the init job has finished, and starts the new one only if init succeeds. If init
fails (for example migration 0011 refusing because the index was not pre-built), the
service that was serving is already gone and nothing replaces it. *Observed* on the
rehearsal stack. Use the sequence below, which runs init as a separate step while the
existing API keeps serving and replaces only the API container at the end.

This is **not a zero-downtime deployment.** The final step stops the old API container
and starts the new one: *measured* at about 1.4 seconds without a successful `/readyz` on
a small rehearsal stack, and the container then needs its health check to pass. Requests
in that window fail. It is a short, bounded interruption at a moment of your choosing,
instead of an open-ended outage after a failed migration.

Define the two command prefixes once (the env files differ only in `CLINICAL_IMAGE`, the
image tag; keep the previous tag and image available so that the API can be put back):

```bash
OLD="docker compose -f docker-compose.clinical.yml --env-file .env.clinical.old --profile with-db"
NEW="docker compose -f docker-compose.clinical.yml --env-file .env.clinical     --profile with-db"
```

The sequence was run with the new image built beforehand with
`docker build -f clinical/Dockerfile.slim --target runtime -t <new tag> .`. Omit
`--profile with-db` if you use an external database.

1. **Back up** the database and `secrets/` ("Backup and restore" below). Do not continue
   without a dump you could restore from.
2. **Preflight.** The API is untouched:

   ```bash
   $NEW run --rm --no-deps clinical-init python -m clinical.migrate --status
   ```

   Expected on an upgrade from 0009: `pending : 10, 11` and `verdict : schema_migrations_pending`.
   Anything unexpected here (a different pending list, or a `verdict` that names drift or a
   missing history) is to be understood before going on.

   **`migrate --status` does not show that the administrative role may apply the pending
   migrations.** *Observed*: with a role that was neither the database owner nor a
   superuser, `--status` exited 0 and printed exactly the output above, and the init job
   then refused migration 0010. So also check the privilege, as the same role the init job
   uses (its `clinical_bootstrap_dsn` secret):

   ```bash
   $NEW run --rm --no-deps clinical-init python -c "
   import os, psycopg
   with psycopg.connect(os.environ['CLINICAL_BOOTSTRAP_DSN']) as c:
       print(c.execute('SELECT current_user, r.rolsuper, pg_get_userbyid(d.datdba) = current_user FROM pg_roles r, pg_database d WHERE r.rolname = current_user AND d.datname = current_database()').fetchone())
   "
   ```

   The output is `(role, is_superuser, owns_database)`. *Observed*: `('postgres', True, True)`
   for the bundled database's administrator, and `('mig_h', False, False)` for the role
   that migration 0010 refused. **At least one of the last two values must be `True`.** If
   both are `False`, stop: migration 0010 will refuse (it needs the database owner or a
   superuser to revoke `TEMPORARY`; see "Migration 0010 revokes TEMPORARY on the database"),
   and the failed run leaves the database at its old version. The same check as plain SQL
   for an external database, run with that role's own credentials:
   `SELECT current_user, rolsuper FROM pg_roles WHERE rolname = current_user;` and
   `SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = current_database();`.
   Other privileges the migrations need (creating objects in `public`) are not covered by
   this check.
3. **Pre-build the consents index if `consents` holds rows** ("Upgrading to migration 0011"
   above, steps 2 to 4, and check the verification output there). An empty `consents` table
   needs nothing.
4. **Run the init job on its own.** The existing `clinical-api` container is not touched:

   ```bash
   $NEW run --rm --no-deps clinical-init
   ```

   Expected: exit code 0 and `verdict : OK` at the newest version (11 at the time of
   writing). Init also resets the two application roles' passwords to the values in
   `secrets/`, as it does on every run.
5. **Replace only the API container**, then wait for it to be healthy:

   ```bash
   $NEW up -d --no-deps clinical-api
   $NEW ps clinical-api            # wait until it shows (healthy)
   curl -fsS http://127.0.0.1:${CLINICAL_API_PORT:-8000}/readyz
   # expected: {"status":"ready","database":"ok","schema":"ok"}
   ```

**If step 4 fails.** The init job exits non-zero and prints the reason (a refused
migration prints `migration NNNN refused: …`). *Observed*: the existing API container was
not stopped, recreated or restarted (same container id and start time), and every
`/readyz` probe made during and after the failed run returned 200. Fix the cause (for the
0011 refusal, build the index) and run step 4 again; it is safe to repeat. Be aware that
a failed run can leave the database partly upgraded: migrations are applied one at a time,
each in its own transaction, so with 0010 applied and 0011 refused the database is at
version 10, with `TEMPORARY` already revoked. The *previous* API image kept answering
`/readyz` and login against a database at 10 and at 11.

**Putting the previous image back.** If the new API is unhealthy after step 5:

```bash
$OLD up -d --no-deps clinical-api
```

*Observed*: the previous image served `/readyz` 200 against a database already at 11.
**This rolls back the image, not the database.** Migrations are forward-only, there is no
down-migration, and the database stays at the newer version. Only restoring the backup
from step 1 returns the data to the earlier schema, and it loses everything recorded
since the dump. Authenticated workflows of the previous image against a version-11 database
were exercised on synthetic data ("Rehearsal findings" below); that is a limited test, not a
guarantee.

*Tested on disposable stacks with synthetic data, Docker Compose 5.4.0 on Docker Desktop for
Windows, PostgreSQL 16*: steps 2, 4 (both a refusal and a success) and 5 (health checked with
`docker inspect` and `/readyz`), and the previous-image rollback. Step 4 was also run as a
role that was neither owner nor superuser: it exited 1 with `migration 0010 refused: … neither
owns this database nor is a superuser, so cannot revoke TEMP; nothing was changed`, the
database stayed at version 9 with `TEMPORARY` unchanged, the serving API container was not
touched (same container id and start time, 26 of 26 `/readyz` probes 200, no errors in its
log), and re-running with the proper administrative role then succeeded. Not tested: step 5 under
real traffic, a database with production volume, a native Linux host, or an external managed
database.

### Rehearsal findings: what they do and do not show

These came from disposable Docker stacks on one developer machine (Docker Desktop for
Windows, PostgreSQL 16, default PostgreSQL settings, 128 MB `shared_buffers`), with
**synthetic data only**. They are rehearsal results, **not production measurements**, and
they do not show that this deployment is ready for production use or clinically
validated. The
evidence files are kept outside the repository.

**The consents index on 5,000,000 synthetic consents.**

* *Dataset.* 5 organisations, 500,000 patients, 5,000,000 consents (about 644 MB of table
  data), three scopes, about 8% withdrawn. This is an arbitrary size: **the real consent
  count and its distribution are not known** (see the sign-offs below).
* *Procedure.* The exact "Upgrading to migration 0011" steps 2 to 4, while `pgbench` ran as
  `clinical_app` for 140 seconds: 4 reader clients doing the consent rule's "latest consent"
  lookup (40 per second offered), 2 clients inserting consents (50 per second) and 1
  withdrawing consents (10 per second). The build started 45 seconds in.
* *Result.* `CREATE INDEX CONCURRENTLY` took **6.8 seconds** under that load (6.3 seconds in a
  separate run with no load). The index is **444 MB**. The verification queries returned the
  stated values. **No writer failed** (7,019 inserts, 1,440 withdrawals; no deadlocks, no
  serialisation failures), no lock wait was seen in one-second samples of `pg_locks` and
  `pg_stat_activity`, and the 5-second window containing the start of the build showed insert
  latency of about 7 ms against about 3 ms typically (other windows without a build showed
  similar single spikes). The staged init then applied 0010
  and 0011 on this database in 2.4 seconds, adopted the index, verified OK, and 13 of 13
  `/readyz` probes of the old API during it returned 200.
* *Limitations.* One host, a table that fits in memory (so cold-cache or slow-disk builds
  will be slower), uniform synthetic data, writer rates that are assumptions, no long
  transactions (a concurrent build waits for older transactions, and this run had none), no
  replicas or standby, and a single run of the final configuration. **Do not read 6.8
  seconds as an expected production duration.** The "Production-shaped index rehearsal"
  sign-off below is still required.

**Lookups without the index, at 5,000,000 synthetic consents.** Before the build the four
reader clients completed only about 12 to 14 lookups per second against the 40 per second
offered, roughly 300 ms each, and the backlog grew to about 30 seconds; once the index was
valid each lookup took under 1 ms and the backlog drained. This is a synthetic
measurement on this machine, of a query of the same shape as the consent rule's
latest-consent lookup, and not a measurement of production. It supports building the index before the upgrade, as above.

**`/dev/shm` in the bundled database container.** The bundled PostgreSQL container has
Docker's default 64 MB `/dev/shm` (`ShmSize=67108864`; `docker-compose.clinical.yml`
sets no `shm_size`). *Observed* on the 5,000,000-row synthetic table: a
`VACUUM (ANALYZE) consents` failed with `could not resize shared memory segment … to 67145248
bytes: No space left on device`. Parallel maintenance and parallel query plans on large
tables allocate shared memory there. No query or index-build failure of this kind was seen
in the benchmark above. This document does not change the Compose file; **before running
`VACUUM`, `ANALYZE` or other maintenance on a large database, assess the memory sizing
and the maintenance strategy** (the `/dev/shm` size, or maintenance that does not use
parallel workers), and decide it deliberately. An external database has its own limits.

**The pre-Phase-2 API image against a schema-11 database.** A database migrated to version
11 was served by the previous image (`92662729`) and, as a baseline, by the current image,
with the same 33 authenticated checks over HTTP on synthetic users, two organisations, a
patient and a catalogue test: login (right and wrong password, wrong organisation, forged
cookie), role refusals, patient creation, consent, order creation and placement, sample
receipt and QC, report read, submission, approval and release, the patient portal, cross-organisation
isolation and consent withdrawal. **31 of 33 passed on both images, the status was identical
on all 33, and neither API logged an error or a 5xx.** The previous image does not have the
genome routes (404). The 2 checks that did not match were *expectations of mine*,
identical on both images, so they are not compatibility defects. A later read-only review
of the code found that both are existing, documented behaviour, and what remains open is
policy, not a defect:

* An account holding only the **Administrator** role gets 200 from `GET
  /review/reports/{id}`. That endpoint returns the report's **status and identifiers**
  (report id, interpretation id, state, retraction flag, creation time), **not report
  content and not sign-off claims**, to Interpreter, Approver, Auditor and Administrator
  (`REPORT_READ_ROLES` in `clinical/data_access.py`, a stated pilot policy choice;
  `docs/SIGNOFF_API_DESIGN.md`; tests in `test_w174_human_tool_read_api.py`). Another
  organisation's report is the same 404 as one that does not exist. Authorization was not
  changed. **Unresolved policy question:** the sibling `GET /review/reports/{id}/revision`
  is readable by the same roles and can carry a retraction's free-text reason; whether
  that reason should be visible to Administrator (and to Auditor) has not been decided.
* An order created on a **withdrawn consent** gets the generic 404, the same response as for
  a consent that does not exist or belongs to another organisation: `create_order` accepts
  only an active consent, and a distinct status would reveal that a consent exists. A
  regression test (`TestAWithdrawnConsentCannotBeOrderedOn` in
  `clinical/tests/test_w166_catalogue_and_orders.py`) pins this for creation. **Unresolved
  clinical, legal and data-protection (DPDP Act) decision:** what withdrawal does to orders
  and reports that already exist. The code states that this is not decided
  (`DataAccess.withdraw_consent`: no order state moves and no report is recalled), the
  platform specification (section 6.3) says withdrawal "stops further processing" and marks
  retained-data handling as needing counsel, and, from reading the code (not executed),
  `place_order` does not re-check consent. This document does not decide it.

Limits: a handful of users, the new code wrote the pipeline result and signatory claim
(there is no HTTP route for them) that the previous image then read, no MFA, and only the
workflows listed.

### Sign-offs and production blockers still outstanding

None of the following is done; each needs a named human or the real environment.

1. **Actual production consent count and data distribution** (rows per organisation,
   patient, scope; growth rate). Needed to choose build windows and to judge the synthetic
   figures above.
2. **Production migration-role privileges.** Confirm that the role in the production
   `clinical_bootstrap_dsn` is the database owner or a superuser (preflight check above),
   and that it can create objects in `public`.
3. **External `TEMPORARY`-consumer sign-off** from the database administrator or data owner:
   every login, tool and service that uses the database and creates temporary tables, and
   an explicit `GRANT TEMPORARY` decision for each ("Migration 0010 revokes TEMPORARY").
4. **Encrypted, scheduled backups and restore testing**, including the `TEMPORARY` step
   after a restore and the secrets directory, with a restore actually performed from a
   backup of the production database into an isolated, access-controlled environment.
5. **Production-shaped index rehearsal:** the index build and the staged upgrade on a
   copy of the production `consents` table (or one of the same size and shape), with
   realistic concurrent traffic and long transactions, recording the duration and the
   effect on reads and writes.
6. **`/dev/shm` and maintenance sizing** (above).
7. **Two policy decisions** (above): whether Administrator (and Auditor) should see a
   retraction's free-text reason through `/review/reports/{id}/revision`, and what consent
   withdrawal means for orders, reports and retained data that already exist (clinical,
   legal and DPDP Act; needs counsel).

Items 1 to 5 are summarised in one row of the "Unresolved risks" table below. They are
sign-offs rather than properties of this stack, and none of them is done.

### Release note: staff genome reads are consent-gated

Applies to the four read-only staff routes of Genome Analysis (`GET /clinic/patients/{patient_id}/genome/chromosomes`,
`.../chromosomes/{name}`, `.../map` and `.../map/{name}`). No migration, no setting and no restart procedure; it is
code only.

* **What changed.** Every analysis these routes would return is now checked against the call-set consent rule
  (Policy C): the analysis's order must carry an **active** consent for its scope, **and** the patient's **latest**
  consent for that scope must not be withdrawn. A newer consent does not revive a withdrawn order consent.
* **Fail closed, whole read.** If **any** analysis of the patient fails the check, the **entire** response is refused
  with HTTP 403 and the message *Consent for this patient's analysis is withdrawn or not active; the analysis is
  withheld.* The routes never return a shorter list or an empty one, because that would read as "no findings".
  A patient who has no analysis at all still gets an empty list (there is nothing to withhold).
* **Who sees the message.** Only Orderer, Interpreter and Approver in the patient's own organisation, after the
  role and organisation checks. Any other role gets the generic 403, and another organisation's patient gets the same
  404 as an invented id. The refusal is audited as a denied `genome_read` with no details.
* **Map routes behave differently from before.** For a patient who has a small-variant analysis and a withdrawn or
  inactive consent, the map routes now answer 403 instead of drawing the map with a "held back" count for the call
  sets. A patient with call sets but no small-variant analysis is unchanged: the map still reports call sets held back
  for consent.
* **Clinicians will notice** that one withdrawn consent can hide **all** of a patient's analyses until the per-analysis
  notice of the planned Stage 1A exists. That is deliberate.
* **Not verified:** behaviour against a deployed stack; it is covered by the data-layer and HTTP tests only.

## First administrator

A hospital is onboarded by an operator, not through the API: there is no
registration route.

```bash
docker compose -f docker-compose.clinical.yml --env-file .env.clinical \
    run --rm clinical-provision --org-name "St Example Hospital" \
    --admin-email admin@example.org \
    --operating-context "Onboarding, ticket OPS-123, run by <your name>" --yes
```

It prints the new `org_id`, which login requires, and a **one-time enrolment code**
(shown once, valid 24 hours, stored only as a hash). **A second factor is mandatory**
(see "Mandatory second factor" below): the first administrator cannot log in until they
have enrolled one with that code, so hand the code to them out of band (not in the same
message as the password). The administrator's password is the content of `secrets/clinical_first_admin_password`;
**read it once, store it in a password manager, and delete the file.** Each run
creates a new organisation; it cannot add an administrator to an existing one.

*Verified*: one organisation, one administrator whose password is stored as a bcrypt
hash, an `organisation_provisioned` audit row with no actor, and the password absent
from the job output and from the audit details. Login with the right password
returned 204 and a cookie with `HttpOnly; Secure; SameSite=strict`.

**Accountability limit.** The audit row records the *operating context* you type
plus the operating-system user and host of the process. Inside a container that is
the generic `clinical` user and a container id, so the typed `--operating-context`
is the only real record of who ran it: put your name and the reason in it.

Failed-login behaviour, *verified*: a wrong password, an unknown e-mail and an
unknown organisation all return the identical `401 {"detail":"Authentication
failed."}`. After five wrong passwords the account is locked for 30 minutes and
even the correct password returns the same 401. Separately, a source address is
limited to 10 login attempts (successful or not) per 60 seconds; the 11th is
refused with `429` before any credential is examined.

## HTTPS and reverse proxy

**The service speaks plain HTTP and must not be exposed to a public interface.**
Compose publishes the API on `127.0.0.1` only and publishes no database port.

For any use beyond one machine, a trusted TLS-terminating reverse proxy must sit in
front. `docker-compose.clinical.staff-portal.yml` provides one that also serves the hospital staff portal at `/staff/` on the
same host (docs/STAFF_PORTAL_DEPLOYMENT.md); any other proxy must do what it does. The proxy must:

* terminate TLS and redirect plain HTTP, and set HSTS and the usual security
  headers (the service sets none, and sets no CORS policy);
* restrict the accepted `Host` header (the service does not check it);
* overwrite, not append to, `X-Forwarded-For` and `X-Forwarded-Proto`;
* be the only thing that can reach the API: give the API and the proxy a dedicated
  network with a fixed subnet, and do not publish port 8000.

**Trusting forwarded headers.** The service deliberately reads only the connection's
socket address, for the login throttle and for the address recorded in sessions and
audit rows. Behind a proxy that address is the proxy's, so the throttle becomes one
global cap (any caller can exhaust it for everyone) and audit rows lose the real
client. uvicorn can rewrite the client address, but only for peers on an allow-list.
Set `CLINICAL_FORWARDED_ALLOW_IPS` to the proxy's **explicit address or subnet**,
and only then. **Never `*`**: that lets any caller forge its own address.

**The application's own trust list (VF-07 / B8).** The service has a second, independent setting: `CLINICAL_TRUSTED_PROXIES`
(comma-separated addresses or CIDR networks; the compose file passes it to `clinical-api`, empty by default = nothing trusted). It
decides whose `X-Forwarded-For` the application itself believes, for the login throttle key, `audit_log.ip_address` and the session
`ip_address`, using the rightmost hop that is not itself a trusted proxy. **An invalid value refuses to start the service and fails `/readyz`
as `trusted_proxies_invalid`; `*` and any `/0` network are refused with no override.** Read `docs/DEPLOYMENT_SECURITY_HEADERS.md` ("Client
address and the login throttle") and `docs/review/HOSPITAL_PROXY_AND_SSO_DEPLOYMENT_CHECKLIST.md`.

**GEPER support contact and emails (migration 0049).** `CLINICAL_SUPPORT_EMAIL` (default `support@geper.in`; no telephone) is the address
the Administrator's support screen shows. A value that is not one plain email address stops the API at start-up and fails /readyz as
`support_email_invalid`. That address is also emailed when a hospital raises, replies on, closes or reopens a ticket, and the
Administrator who raised a ticket is emailed when GEPER replies or sets it to waiting on the hospital, resolved or closed. The emails
carry the reference, subject, hospital, status and a link, never the ticket's text or attachment. They use the sign-in codes' SMTP
account (`CLINICAL_SMTP_HOST`, `_PORT`, `_USER`, `_PASSWORD`) and come from `CLINICAL_SUPPORT_MAIL_FROM` (default: the support address), which must reach the API for the hospital's acts and the platform
service for GEPER's; unset, nothing is sent and nothing fails. The links come from `CLINICAL_SUPPORT_CONSOLE_URL` and
`CLINICAL_STAFF_CONSOLE_URL` (optional, https:// only). Tickets and routes: `docs/onboarding/PLATFORM_OPERATOR_GUIDE.md` section 13.
`CLINICAL_SUPPORT_ACCESS_HOURS` (whole hours, 1 to 24; default 4) is how long the Administrator's grant of support access lasts when they
choose no length; the database refuses any grant longer than 24 hours. When granting, the Administrator may also allow "read and fix" (migration 0053): GEPER support may then
unlock a staff account, reset a non-Administrator's sign-in and change the hospital's postal address while the grant lives. A sign-in
reset emails the staff member a link to set their own password; it needs the SMTP settings and `CLINICAL_STAFF_SIGN_IN_RESET_URL` (the
staff portal's https:// page that finishes a reset; the token travels in the link's `#token=` fragment) on the platform service, and is
refused without them. Details: `docs/onboarding/PLATFORM_OPERATOR_GUIDE.md` section 13.0a. `CLINICAL_SUPPORT_SLA_TARGETS` (platform
service, migration 0059) sets GEPER support's own response-time targets per priority as `priority=first/resolution` minutes, for example
`urgent=60/480,high=240/1440,normal=480/4320,low=1440/7200` (the defaults); the console shows each ticket as on track, due soon, overdue or
paused while it waits on the hospital, and the metrics page counts how many met their targets. They are working targets for GEPER's team,
not a promise to a hospital. `CLINICAL_SUPPORT_TICKETS=off` turns tickets off entirely: the support address is still shown and raising a ticket is refused
(`support_tickets_off`). A hospital on its own servers normally uses `offline` or `link` instead (next section). The emails need no such switch: with no SMTP
settings, or no route to the mail server, sending is skipped or fails in the background and the request still succeeds. An invalid value
of either setting stops the API at start-up and fails /readyz as `support_settings_invalid`.

**Tickets from a hospital's own servers (`CLINICAL_SUPPORT_TICKETS=offline` or `link`; clinical/support_exchange.py).** GEPER's support
console cannot read a database it is not connected to, so the ticket travels as a SIGNED FILE:

1. The Administrator raises the ticket on the hospital's own console as usual, then uses *Export for GEPER*
   (`GET /admin/support/tickets/{id}/export`) and emails the downloaded file to support@geper.in. The file holds the ticket and the
   hospital's replies, never the attachment (email that separately if GEPER asks for it) and never anything else from the database.
2. GEPER support imports it (`POST /platform/support/import`). The signature is checked first; the ticket is created under the
   hospital's own id (the hospital must be registered on GEPER's servers with the same id), or the hospital's newer replies are added.
3. GEPER answers in the console as for any ticket, then downloads the reply file (`GET /platform/support/tickets/{id}/reply-file`) and
   emails it to the hospital. The Administrator imports it (`POST /admin/support/import-reply`).

`link` mode does steps 1 and 3 over ONE approved outbound https connection, to `CLINICAL_SUPPORT_LINK_URL` only: *Sync with GEPER*
(`POST /admin/support/sync`) sends every ticket that is not closed and fetches GEPER's latest reply files. On GEPER's platform service
the hospital must be listed in `CLINICAL_SUPPORT_LINK_ORGS`; a delivered file waits in the console's inbox (`/platform/support/inbox`,
directory `CLINICAL_SUPPORT_LINK_INBOX`, default `/var/lib/clinical/support-link`, which GEPER's deployment mounts as a writable volume)
until an operator imports it, because every write on GEPER's side is an operator's act. A refused file is set aside, never imported.

KEYS. GEPER's servers hold ONE master key in the secret store, mounted as `CLINICAL_SUPPORT_EXCHANGE_MASTER_KEY_FILE` on the platform
service only (at least 32 random characters, for example `head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n'`). Each hospital's key
is derived from it and that hospital's id: `python -m clinical.support_exchange hospital-key <org id>` on GEPER's side prints it, and the
installer writes it into the hospital's `CLINICAL_SUPPORT_EXCHANGE_KEY_FILE` (mode 0600). A key leaked at one hospital signs only for
that hospital; changing the master key changes every hospital's key, so each installation then needs its new key. A file that was edited,
signed for another hospital, or sent the wrong way is refused (`support_file_signature_invalid`, `support_file_wrong_direction`).

WHERE EACH PIECE IS WIRED (the Compose files, so nobody has to add an override by hand):

| Piece | GEPER's servers (`docker-compose.aws.yml`) | A hospital's own servers (`docker-compose.clinical.support-onsite.yml`) |
|---|---|---|
| Ticket mode | `CLINICAL_SUPPORT_TICKETS=on` in `.env.aws` | `CLINICAL_SUPPORT_TICKETS` must be `offline`, `link` or `off`; the overlay refuses to render without it |
| Signing key | secret `clinical_support_exchange_master_key` -> `CLINICAL_SUPPORT_EXCHANGE_MASTER_KEY_FILE`, platform service only | secret `clinical_support_exchange_key` -> `CLINICAL_SUPPORT_EXCHANGE_KEY_FILE`, API only, from GEPER's installer (`off` with mode `off`) |
| Inbox of delivered files | named volume `clinical-support-link` at `/var/lib/clinical/support-link` on the platform service (`CLINICAL_SUPPORT_LINK_INBOX`); the image creates that directory owned by uid 10001 so the empty volume is writable | none |
| Hospitals allowed on the link | `CLINICAL_SUPPORT_LINK_ORGS` in `.env.aws` (empty = none) | `CLINICAL_SUPPORT_LINK_URL` in `.env.clinical`, link mode only |
| Outgoing mail | `CLINICAL_SMTP_*` in `.env.aws`, password as secret `clinical_smtp_password` on the API and the platform service | none: a hospital site holds no mail login |

After a deploy on GEPER's servers, `python -m clinical.support_exchange check` inside the platform service (the `support` step of
scripts/aws_smoke_test.py) says whether the key is set up and the inbox is writable, without printing the key.

**The SMTP password (the support emails and the sign-in codes).** Mail is off unless `CLINICAL_SMTP_HOST`, `CLINICAL_SMTP_USER` and a
password are all set. The password is a secret: it is never in the repository, in `.env.clinical` or in the Compose file. Mount it as a file
from GEPER's cloud secret store (India region) and set `CLINICAL_SMTP_PASSWORD_FILE` to its path; a developer's laptop may use
`CLINICAL_SMTP_PASSWORD` in a git-ignored `.env`. Setting both is refused. A file containing just `off` also means no mail. On GEPER's AWS servers this is
Amazon SES's SMTP credentials (docs/AWS_DEPLOYMENT.md, "Email through Amazon SES"); elsewhere an app password that can only send as
support@geper.in, or the SMTP key of a sending service such as Zoho ZeptoMail. Never a person's mailbox password, and change it every few months (delete the old key at the provider after the new one works). A hospital on its own servers
holds no mail login at all. For delivery, publish an SPF record that names the sending service (for SES, on its custom MAIL FROM subdomain
`mail.geper.in`, so the SPF record on geper.in itself stays Zoho's), the DKIM key the service
gives you, and a DMARC record (start with `p=none` and a report address, move to `p=quarantine` once the reports are clean).
**Hospital network only (migration 0051).** Staff sign-in and every staff route are refused (403 `outside_hospital_network`) unless
the caller's address, resolved as above, is inside the organisation's own allow-list, which the Administrator keeps. On a fresh
install the list is empty and nobody can sign in (`hospital_network_not_configured`) until `CLINICAL_STAFF_SETUP_NETWORKS` names the
installer's network; it is validated like `CLINICAL_TRUSTED_PROXIES` (`staff_setup_networks_invalid` on /readyz) and applies only
while the organisation's own list is empty. The setup step, routes and codes are in `docs/HOSPITAL_NETWORK.md`.

**Asking an Administrator (migration 0052; clinical/staff_requests.py).** Only an Administrator raises GEPER support tickets. Every other
member of staff asks their own hospital's Administrators instead. The routes are ordinary staff routes, so the hospital network rule
above applies to them. They sit under `/help`, not `/staff`, because the staff console is served at `/staff/`.

| Method and path | Who | Body | Answer |
|---|---|---|---|
| `GET /help/administrators` | any staff | | `200 {administrators: [{name, email}], you_are_administrator, categories, patient_data_warning}`; the caller is left out |
| `GET /help/requests?status=&limit=&offset=` | any staff | | `200 {requests: [summary]}`: the caller's own requests |
| `POST /help/requests` | any staff | `{subject, category, body}` | `201` the request |
| `GET /help/requests/{request_id}` | the sender | | `200` the request and its thread |
| `POST /help/requests/{request_id}/replies` | the sender | `{body}` | `200` the request |
| `POST /help/requests/{request_id}/resolve` | the sender | | `200` the request |
| `GET /admin/staff-requests?status=&limit=&offset=` | Administrator | | `200 {requests: [summary]}`: every request in the organisation |
| `GET /admin/staff-requests/{request_id}` | Administrator | | `200` the request and its thread |
| `POST /admin/staff-requests/{request_id}/replies` | Administrator | `{body}` | `200` the request |
| `POST /admin/staff-requests/{request_id}/resolve` | Administrator | | `200` the request |
| `POST /admin/staff-requests/{request_id}/escalate` | Administrator | `{subject, category, priority, description}` | `200 {request, ticket}`: a new GEPER support ticket, linked to the request |

* `subject` is 1 to 200 characters; `body` and a reply are 1 to 5,000. `category` is `access`, `how_to`, `problem`, `change` or `other`.
  The escalation body is a support ticket's body (migration 0049).
* Statuses are `open`, `answered` and `resolved`. An Administrator's reply moves a request to `answered`, and the sender's reply moves it
  back to `open`. Either side can resolve it, and a resolved request takes no more replies. A request is passed on to GEPER at most once.
* The request answer has `request_id`, `reference` (`REQ-` and eight characters), the fields above, `status`, `created_by`,
  `created_by_name`, the times, `messages`, `can_reply`, `can_resolve`, `can_escalate`, `support_ticket` (`ticket_id`, `reference`,
  `escalated_at`, or null) and `patient_data_warning`.
* Emails use the support emails' settings above. A new request and a sender's reply go to every enabled Administrator. An
  Administrator's reply, a resolve and a hand-off go to the sender. An email carries the reference, subject and a link, never the text.
* Refusals: `400 {detail, code}` (`invalid_request_subject`, `invalid_request_category`, `invalid_request_body`,
  `invalid_request_reply`, `invalid_request_status`); `409 {detail, code}` (`request_already_resolved`, `request_already_escalated`,
  `no_administrator`); `404 {"detail": "Not found."}` for someone else's request on `/help` or another organisation's; `403` on
  `/admin/staff-requests` for any role but Administrator.
* Audit: `administrators_listed`, `staff_requests_list_mine`, `staff_requests_list`, `staff_request_created`, `staff_request_read`,
  `staff_request_read_admin`, `staff_request_replied`, `staff_request_answered`, `staff_request_resolved`,
  `staff_request_resolved_admin`, `staff_request_escalated`. No subject, body or reply is written to the audit log.

**Staff alerts (migration 0056; clinical/staff_alerts.py).** GEPER tells the right people when something needs them, on their screen and,
where outgoing mail is set up, by email. The alert is written in the same transaction as the act, under a savepoint: if it cannot be written
the act still succeeds, and a retried act never alerts twice.

| What happened | Raised by | Who is told |
|---|---|---|
| `new_order`: an order was placed | `place_order` (`POST /clinic/orders/{order_id}/place`) | every Lab technician, except the person who placed it |
| `report_ready`: a report was submitted for sign-off (a returned report submitted again counts again) | `submit_for_review` (`POST /review/reports/{report_id}/submission`) | every Approver, except the Interpreter who submitted it |
| `analysis_failed`: the Bij AI variant-interpretation component refused or failed a sample's analysis for good, or it ran out of attempts | the analysis sender (`geper/api/analysis_request_sender.py`) | every Lab technician and the person who asked for the analysis; by email only, `CLINICAL_ANALYSIS_FAILURE_EMAIL` if set |

Recipients are the organisation's enabled accounts holding a live role; nobody in another organisation is ever told.

| Method and path | Who | Answer |
|---|---|---|
| `GET /alerts?unread_only=&limit=&offset=` | any staff | `200 {alerts: [{alert_id, kind, title, subject_type, subject_id, order_id, created_at, read_at, read}], total, unread, limit, offset}`: the caller's own, newest first |
| `POST /alerts/{alert_id}/read` | the recipient | `200` the alert (marking it again changes nothing) |
| `POST /alerts/read-all` | any staff | `200 {marked}` |

* An alert holds a kind and ids only (`subject_type` is `analysis_request`, `report` or `order`); the screen that opens the subject applies
  its own role rules. `404 {"detail": "Not found."}` for someone else's alert or another organisation's.
* The email uses the support emails' settings above (never on a hospital whose tickets travel as files). It names what kind of thing needs
  the person, the hospital and the `CLINICAL_STAFF_CONSOLE_URL` link: never a patient, an order's indication, a result or an id.
* `CLINICAL_STAFF_ALERTS`: `on` (default) alerts on screen and by email; `screen` on screen only; `off` none at all. Any other value is `on`.
* `CLINICAL_ANALYSIS_FAILURE_EMAIL` (optional, empty by default): one or more addresses, comma-separated, of GEPER's own team, told by email
  when an analysis fails. It must be set where the analysis sender runs, and the sender needs the mail settings (and must be able to read
  the SMTP password file) to send any email; without them the failure is still on the staff's screens.
* Audit: `staff_alerts_listed`, `staff_alert_marked_read`, `staff_alerts_marked_read`. Writing an alert is part of the act it follows
  (`order_placed`, `report_submitted_for_review`, `analysis_request_outcome`), which is audited as before.

*Verified* through a real disposable nginx 1.27 in front of the real stack (a
throwaway Compose project on a network with a fixed subnet; the proxy had a fixed
address, and `CLINICAL_FORWARDED_ALLOW_IPS` named exactly that one address; nginx
was configured to *append* to `X-Forwarded-For`, the harder case). Recorded in
`sessions.ip_address` and `audit_log.ip_address`:

| Request | Address recorded |
|---|---|
| Straight to the API from an untrusted container, with a forged `X-Forwarded-For: 203.0.113.99` | the container's real address; the header was ignored |
| Through the proxy, no header | the real client's address |
| Through the proxy with forged entries `203.0.113.77, 198.51.100.5` | the real client's address; the forged entries were discarded |
| 12 failed logins through the proxy from one client, a different forged address each time | attempts 1-10 answered 401, 11 and 12 answered 429: rotating the header did not evade the throttle |
| A second client through the same proxy while the first was throttled | answered 401, not 429: the throttle is keyed per client address, so one client does not lock out the others |
| Proxy address **not** on the list (the default `127.0.0.1`), with a forged header | every request was recorded as the proxy's own address; the header was ignored |

That last row is the safe default and also the reason to set the variable: without
it the throttle is one global cap and audit rows name the proxy. The semantics are
also pinned by tests that need no Docker (`test_w172_log_redaction_and_proxy.py`):
a direct untrusted peer cannot forge its address, a trusted proxy's right-most
untrusted entry is used, and a neighbouring address is not trusted. No wildcard was
used anywhere, and a test fails if the Compose default contains one. Although the
service tolerates an appending proxy, still configure the proxy to **overwrite**
the header. (Incidentally, the failed logins also locked the test administrator account after
five attempts, which is existing behaviour.)

## Multi-factor authentication key: two custodians (D-09, founder decision)

The Fernet key list that encrypts each user's stored second-factor secret is the one
secret that, together with read access to the `users` table, would let somebody generate
every staff member's one-time codes. **No single person may hold it.** It exists only as
**two shares**, held by **two different custodians**, mounted as two separate files:

| File | Held by | Mounted as |
|---|---|---|
| `clinical_totp_key_share_a` | custodian 1 | `CLINICAL_TOTP_KEY_SHARE_A_FILE=/run/secrets/clinical_totp_key_share_a` |
| `clinical_totp_key_share_b` | custodian 2 | `CLINICAL_TOTP_KEY_SHARE_B_FILE=/run/secrets/clinical_totp_key_share_b` |

* **The split is a one-time pad (2-of-2, information-theoretically secure, XOR only; no
  cryptography of our own).** Share A is random bytes from the operating system; share B is
  the key list XOR share A. Either share alone is uniformly random and carries no
  information about the key (a test checks this statistically and by trying each share as
  a key): stealing one file, or one volume backup, decrypts nothing. Both are needed. Each
  file also carries a random set id and a tag (SHA-256 of the key list), so a **wrong,
  swapped, mismatched, truncated or tampered share is refused** instead of silently
  producing a different key.
* **Creating the key (the ceremony).** `python -m clinical.key_custody split --generate
  --share-a PATH_A --share-b PATH_B` makes a NEW key and writes only its two shares (mode
  600, never overwriting, never the same path twice); the key is never printed or written
  anywhere else. Split an existing key list instead with `--keys-file`. Give custodian 1 the
  A file and custodian 2 the B file, keep the two in **separate secret stores** (separate
  vaults, media or accounts), and delete the copy that is not theirs from the machine used.
  `python -m clinical.key_custody verify --share-a A [--share-b B]` lets a custodian check
  their own file is well-formed (alone) and, when both are present, that they combine; it
  prints no key material. `scripts/clinical-secrets.sh --check` checks the same for the two
  files in the secrets directory. **The script never creates or sees the key.**
* **The service accepts the key ONLY this way.** It refuses to start and `/readyz` fails by
  name (`totp_key_custody_misconfigured`) if only one share is present, the files are
  unreadable, the two do not combine to a valid key, the same file is named twice, or the old
  `CLINICAL_TOTP_SECRET_KEYS` / `CLINICAL_TOTP_SECRET_KEYS_FILE` is also set. The old
  single-key form is **not accepted at all**: the container entrypoint exits 64 on it, and
  the application raises a configuration error (it exists only behind an explicit legacy pin
  used by the older test suites). Neither a share nor the combined key is ever printed or
  logged; the combined key lives in the API process's memory only.
* **Rotation (re-split), by both custodians together.** `python -m clinical.key_custody
  rotate --share-a A --share-b B --out-a A2 --out-b B2` combines the two shares in memory
  (both custodians present, each supplying their own file), puts a NEW key **first** and
  keeps the old ones (the first key encrypts; every key decrypts), and writes a fresh pair of
  shares. Replace both mounted files and restart the API (`restart clinical-api`). The old
  shares are then retired by their custodians. `--drop-old` discards the old keys and is only
  safe once every stored secret has been re-encrypted: **there is no tool that re-encrypts
  existing secrets**, so the old key must otherwise be kept indefinitely (or until every user
  has re-enrolled). Re-splitting an unchanged key (a custodian change) is `combine` then
  `split --keys-file`, again with both present.
* **Verified end to end earlier** (single-key form; the cryptographic path is unchanged by the
  split): a second factor enrolled with a real one-time code, stored as a Fernet token and
  not as the plaintext secret; replay of a used code refused; after rotating to `NEW,OLD`
  and restarting, a login still succeeded; with the old key dropped a valid code was
  refused. The two-share configuration itself is tested in
  `clinical/tests/test_closure_d09_key_custody.py` (round trip, single share reveals
  nothing, tampered/mismatched shares refused, file modes, the service refuses one share and
  the old single key, no key material in logs or audit). It has **not** been run on a live
  compose stack with real mounted secrets.
* **A missing old key is invisible to health checks.** `/readyz` cannot know which users
  hold secrets under which key; only the affected users find out, at login. Before removing
  an old key, be sure no stored secret still depends on it.
* **Losing a share** (both copies of one custodian's file) loses the key: every enrolled
  user falls back to backup codes and then re-enrols through the two-custodian recovery
  below. There is no escrow in the software. **Each custodian should therefore keep their
  own share in two independent places.**
* **WHAT SOFTWARE CANNOT ENFORCE.** That the two files are held by two different *people*,
  that each custodian keeps theirs separate from the other and from a database backup, and
  who mounted them. The software enforces that both shares are present and combine; the
  *custody* is an operating procedure the hospital must adopt and record (names of the two
  custodians, the date of each ceremony and rotation, where each share is stored). The audit
  evidence the software produces is on the recovery side (below), not on key handling.

## Passwords (AUTH-14, founder decision)

* **Minimum 12 characters**, counted as Unicode code points after NFKC normalisation (a
  composed and a decomposed "é" count the same; bytes are not counted for the minimum;
  nothing is trimmed). **Up to 1024 bytes of UTF-8** are accepted, so a long passphrase
  is welcome. NFKC and case folding are used only to count and to compare; the bytes that
  are hashed are the password exactly as sent.
* **Long passphrases are not truncated.** bcrypt reads only 72 bytes. Up to 72 bytes the
  stored hash is plain bcrypt (every existing hash still verifies); over 72 bytes it is
  `$gs256$` + bcrypt(base64(HMAC-SHA256(password))), so two passphrases that agree in their
  first 72 bytes are different secrets. Verification reads the stored prefix and costs one
  bcrypt either way (the timing discipline is unchanged).
* **Common and compromised passwords are refused against a local list**
  (`clinical/blocked_credentials.txt`, about 99,000 entries from the public SecLists
  repository, MIT licence; source, commit, licence and SHA-256 are in the file's header).
  **No password is ever sent anywhere**: patient and staff passwords never leave the
  process. Matching ignores case and Unicode form, and also catches the password with
  spaces removed and with a trailing run of digits or punctuation removed ("Password1234!").
  A password may not be the account's e-mail address, its local part (before the "@"), or
  the organisation's name, nor one character repeated. If the list is missing or altered
  the service sets no password (fail closed).
* **No expiry.** There is no 30- or 90-day rule and nothing reads `password_changed_at` to
  age a credential out (a test pins this).
* **A password an Administrator chose must be replaced before anything else.** A staff or
  patient session whose account has `password_reset_required` set (created by an
  Administrator, or reset by one) may call only the change-own-password route
  (`POST /auth/password`, `POST /portal/password`) and logout; **every other route answers
  `403 {"detail":"password_change_required"}`**, in the legacy and the bound (web) mode,
  enforced centrally in the two session dependencies. `/auth/me` is deliberately not
  exempt: the 403 body already tells a client to show the change form. At first
  second-factor enrolment the hand-over password must be replaced as well.
* The rules apply on **every** path that sets a password: staff creation, change, reset,
  patient enrolment, change and reset, first-enrolment `new_password`, organisation
  provisioning (`python -m clinical.provision`) and `create_user`. A refused password is a
  400 with fixed text that never contains the password.

## Mandatory second factor (AUTH-15, founder decision)

A second factor (TOTP) is **mandatory for every staff member**, with no grace period and
**no setting that turns it off or narrows it**. Concretely:

* An account without an enrolled factor cannot open a session: `POST /auth/login` with the
  right password answers `403 {"detail":"second_factor_enrolment_required"}` and sets no
  cookie. A session that exists for such an account (opened before the policy) is refused
  on its next request, and every gated action refuses it. System accounts (background
  workers) are not staff members and are exempt.
* **First enrolment is secure and happens before access.** An Administrator issues a
  one-time enrolment code (`POST /admin/users/{id}/mfa-enrolment-code`; for the first
  administrator the provisioning command prints it). The person then calls
  `POST /auth/enrol-second-factor/begin` (e-mail, organisation, password, code), gets the
  secret and backup codes **once**, scans the secret into an authenticator, and calls
  `POST /auth/enrol-second-factor/complete` with the first code. Only then is the factor
  stored and a session opened. If the account was created or reset by an Administrator
  (who therefore knows the hand-over password), `new_password` is required at that step.
  Nobody but the person ever sees the secret: an Administrator cannot enrol someone
  else's factor.
* **Recovery (lost authenticator and backup codes) needs two custodians (D-09: independent
  identity verification and audit).** One Administrator
  requests (`POST /admin/users/{id}/mfa-recovery/request`); a **different** Administrator
  approves within 24 hours (`.../approve`). **Each step carries, in the request body, (1) an
  identity-verification attestation** (`method`: `in_person_id_check`, `video_id_check` or
  `hospital_hr_confirmation`; a `reference` of at most 200 characters, such as a ticket or HR
  case number; `verified_by`, at most 120 characters) **and (2) the custodian's own fresh
  authenticator code (`totp_code`)**, the login's code check with its replay guard (a code
  already used, a backup code, a wrong code or another person's code is refused, and counts
  toward the custodian's lockout; a fresh code means waiting for the next 30-second step after
  logging in). Without the attestation the step is refused (409); without a valid code, 403.
  The audit rows (`mfa_recovery_requested`, `mfa_recovery_approved`) record **both custodians'
  account ids and both attestations** and never a code or secret; the target can be neither
  custodian. **The software cannot check that the verification actually took place or that the
  two custodians are two different people** (each is one authenticated Administrator account
  with its own second factor): it records the claims, binds them to two distinct accounts, and
  the hospital must hold the evidence the `reference` points to. Approval clears the factor, ends the person's
  sessions, voids their backup codes and returns a new one-time enrolment code. An
  Administrator cannot recover their own factor or approve their own request, so an
  organisation needs at least two active Administrators; with only one, recovery is a
  break-glass operation by the database administrator under the hospital's own procedure
  (not implemented here).
* **A lost device with backup codes** needs no Administrator: a backup code logs in once.
* **Limits (stated, not hidden).** The database does not hold the TOTP secret in a form it
  can verify, so a compromised authenticator process could in principle mint a session for
  an enrolled user without a code (the same trust boundary as the password: see
  `DATA11_APPLICATION_CUTOVER.md` section 8.1); an Administrator who creates an account and
  issues its enrolment code could enrol their own authenticator first, which is why the
  hand-over password must be replaced at enrolment and the whole path is audited
  (`mfa_enrolment_code_issued`, `second_factor_enrolled`, `mfa_recovery_requested`,
  `mfa_recovery_approved`; no code or secret is ever written to a log).

## External PostgreSQL

Omit the `with-db` profile and point `clinical_dsn` (the `clinical_app` role) and
`clinical_bootstrap_dsn` (the administrative role) at the database. The design was
reviewed against the code and exercised on a disposable PostgreSQL 16 with the
privileges a managed service typically gives. **Verified:**

* **A non-superuser is enough to initialise.** A role with `LOGIN CREATEROLE
  NOSUPERUSER` that *owns the empty database* ran `bootstrap`, applied migrations
  1-9 and passed `migrate --verify`. The one extension (`pgcrypto`) installs for a
  database owner on PostgreSQL 13 and later.
* **Roles that already exist are the trap, and bootstrap now checks for it first.** If `clinical_app` and
  `clinical_retention` were created by someone else, a CREATEROLE administrator cannot alter them on PostgreSQL 16
  (it needs the `ADMIN` option on each). `clinical.bootstrap` now checks its privileges BEFORE it changes anything and,
  if they fall short, exits 2 with the exact fix and a "NOTHING was changed" line instead of dying inside a transaction
  with *permission denied to alter role*. The minimum privilege model (a superuser is never required): **A.** a role with
  CREATEROLE that either creates the roles itself or has `ADMIN OPTION` on them
  (`GRANT clinical_app, clinical_retention TO <admin role> WITH ADMIN OPTION`; on PostgreSQL 15 and earlier CREATEROLE
  alone suffices, NOT verified here); or **B.** `--roles-managed-externally`: an administrator creates both roles
  (`LOGIN`, with the passwords) and bootstrap only verifies them, needing no CREATEROLE and changing no role or
  password. Verified against PostgreSQL 16.15 for both models, including that a refused run leaves the roles untouched.
  `--apply-schema` additionally needs CREATE on schema `public`.
* **The DSN options are honoured**: `sslmode=require` made a connection to a server
  without TLS fail with *server does not support SSL*, so a DSN with `sslmode` is
  passed to the driver. That proves the option is read, not that TLS works.
* The API, built from the image, reached the database over a user-defined network and
  answered `/readyz` 200 with a `clinical_app` login.

**Design facts that matter, from the code and the Compose file (not load-tested):**

* **One new database connection per request** (no pool). Each request pays a TCP and
  possibly TLS handshake to a remote host, and concurrent requests each hold a
  connection. Since IDN-08 the handlers run in the framework's thread pool (default 40
  threads), so one worker can hold up to that many connections at once: check the
  database's connection limit against it, and the cost over a network, with the provider.
* **Network path.** The bundled database sits on an `internal` network. The API and
  init job are *also* on the `app` network, so they can route out to an external host;
  nothing was run to prove that from a restricted network. Decide egress rules
  deliberately (allow only the database host and port).
* **Three credentials**: `clinical_app` (API), `clinical_retention` (nothing runs it
  yet), and the administrative role, which only the init job reads.
* **Migrations run as the administrative role** (`CLINICAL_BOOTSTRAP_DSN`), so use the
  same role for every later migration; table ownership was not inspected here.
* The clinical suite was not run against a managed service.

**Not verified:** TLS to the database (certificate verification, a CA file mounted into
the container -- the Compose file mounts none, so `sslmode=verify-full` needs an
addition), a real managed service (RDS, Cloud SQL, Azure), connection limits and
failover, provider-specific restrictions on `ALTER ROLE` or extensions, backups
and point-in-time recovery on the provider's side, and latency over a WAN. The
`pg_dump` procedure below was tried against the bundled database only.

## Backup and restore

Back up the database **and** the secrets directory, separately and off the machine.
A database dump does not contain the login roles (cluster-level objects), the
secrets, or the MFA key.

```bash
# backup: custom format, from the running database
docker compose -f docker-compose.clinical.yml --env-file .env.clinical \
    exec -T clinical-db pg_dump -U postgres -Fc clinical > clinical-$(date +%F).dump
```

Restore into a **new, empty** database (same or a new cluster):

1. Start an empty database (`up -d clinical-db` on a fresh volume).
2. Recreate the roles with the same passwords (since migration 0024 also create the sixth role by hand first, `CREATE ROLE clinical_platform NOLOGIN;`: `clinical.bootstrap` does not create it and `pg_restore --exit-on-error` stops at the first grant to it; see `docs/review/DISASTER_RECOVERY_RUNBOOK.md`): run `python -m clinical.bootstrap`
   from the init job's image and environment, without `--apply-schema`.
3. `pg_restore -U postgres -d clinical --exit-on-error < clinical-DATE.dump`. **Any non-zero exit means the restore FAILED, including exit 139 (SIGSEGV):
   `pg_restore` can crash on a corrupted custom-format archive (reproduced on PostgreSQL 15.20, 16.15, 16.16 and 17.12). Discard the target and restore again from a good dump. A zero exit does not
   prove the archive was intact: `python -m clinical.migrate --verify` (step 7 below) and a row-count comparison with the source are mandatory.**
4. **If the dump was taken at migration 0010 or later, restore the database-level
   `TEMPORARY` restriction** (details below). Connected to the restored database as the
   administrative role:

   ```bash
   docker compose -f docker-compose.clinical.yml --env-file .env.clinical \
       exec -T clinical-db psql -U postgres -d clinical -v ON_ERROR_STOP=1 <<'SQL'
   SELECT format('REVOKE TEMPORARY ON DATABASE %I FROM PUBLIC, clinical_app, clinical_retention',
                 current_database()) \gexec
   SQL
   ```

   Expected output: `REVOKE`. It names the database it is connected to, so it is correct
   whatever the database is called, and it is safe to repeat. A dump taken before 0010
   does not need it: migration 0010 applies the same revoke in step 6.
5. **If the dump was taken before migration 0011 and `consents` holds rows**, build the
   consents index now, exactly as in "Upgrading to migration 0011" above (its steps 2 to
   4: check, `CREATE INDEX CONCURRENTLY`, verify), *before* any migration step. A dump
   taken at 0011 or later already contains the index; skip this step. Without it, applying
   0011 refuses (and `--verify` cannot say OK) because the restored table is populated.
6. Apply any pending migrations (`python -m clinical.migrate --migrate`; 0010 and 0011 for
   a pre-0011 dump).
7. **Verify, with both checks. Neither alone is enough, and both must pass:**

   ```bash
   docker compose -f docker-compose.clinical.yml --env-file .env.clinical \
       run --rm --no-deps clinical-init python -m clinical.migrate --verify
   # expected: exit 0, "verdict       : OK"
   ```

   then start the API (`up -d clinical-api`) and, once it shows `(healthy)`:

   ```bash
   curl -fsS http://127.0.0.1:${CLINICAL_API_PORT:-8000}/readyz
   # expected: {"status":"ready","database":"ok","schema":"ok"}
   ```

   Do not hand the restored service to users until both pass.

The order is: restore, then the `TEMPORARY` revoke (0010+ dumps), then index (pre-0011
populated dumps only), then migrate, then verify, then start and check `/readyz`.

**Why step 4 is needed.** A normal custom-format dump (`pg_dump -Fc`) holds the objects
*inside* the database. Privileges on the database object itself (here `TEMPORARY`) are part
of the database's own definition, which `pg_dump` emits only with `--create`. The restored
database therefore has the default `TEMPORARY` grant on `PUBLIC` again. Migration 0010 is recorded
as applied in the restored history and is not run again, so nothing restores the revoke.
*Observed*: without step 4 the restored database had `PUBLIC` and `clinical_app` holding
`TEMPORARY`; `migrate --verify` exited 3 with `schema_drift` ("migration 10 (call_sets) is
recorded as applied, but the database does not satisfy it"); `/readyz` returned 503 with
`reason: schema_drift` (the image's health check calls `/readyz`, so the container cannot
become healthy); and `clinical_app`
could create temporary tables. With step 4: `--verify` OK, `/readyz` 200, container healthy.

**Alternative: `--create`.** The database definition, including the revoke, can travel with
the dump:

```bash
# backup
docker compose -f docker-compose.clinical.yml --env-file .env.clinical \
    exec -T clinical-db pg_dump -U postgres -Fc --create clinical > clinical-$(date +%F).dump
# restore (the roles must exist first, step 2; the target database must NOT exist)
#   run bootstrap (step 2) BEFORE dropping the empty database it connects to, then:
docker compose -f docker-compose.clinical.yml --env-file .env.clinical \
    exec -T clinical-db psql -U postgres -d postgres -c 'DROP DATABASE clinical'
docker compose -f docker-compose.clinical.yml --env-file .env.clinical \
    exec -T clinical-db pg_restore -U postgres -d postgres --create --exit-on-error < clinical-DATE.dump
```

Step 4 is then not needed (the restored database showed no `TEMPORARY` for `PUBLIC`,
`clinical_app` or `clinical_retention`, `--verify` OK), but steps 5 to 7 still apply. Only
`DROP DATABASE` an *empty* database you have just created for the restore; it is
irreversible. A dump taken with `--create` also records the database name, so it restores
under that name. Only the default grants were observed in the `--create` output
(`REVOKE CONNECT,TEMPORARY … FROM PUBLIC; GRANT CONNECT … TO PUBLIC`); that explicit
grants to other roles would also be carried was not tested, so check them either way.

**Intentional `TEMPORARY` grants to external roles.** Migration 0010 revokes `TEMPORARY`
database-wide. If you deliberately gave it back to a separate role (for example a reporting
login) with `GRANT TEMPORARY ON DATABASE <database> TO <role>;`, that grant is a
database-level privilege too and is **not** in a plain dump; re-apply it after the restore,
after step 4. *Observed*: such a grant to a role that is not a member of the application roles
leaves `--verify` OK. Roles themselves are cluster-level and are not in the dump either.

*Verified, historical* (before migration 0010) with `docker exec` equivalents of these
commands, twice: restoring into a second database on the same cluster, and into a
brand-new empty cluster whose roles were created by the bootstrap step. Both restored
copies had the identical catalog, the same row counts (organisations, users, patients, tests, 45 audit rows) and the
same migration history, passed `--verify`, kept `clinical_app` unable to update or
delete the audit log, and accepted the application's own `clinical_app` login.

*Rehearsed* later on a disposable stack with 600,000 synthetic consents, restoring into
a brand-new empty cluster whose roles came from the bootstrap step: a dump at 0009 (index,
then migrate, then verify: OK); a dump at 0010 without the index (`--verify` reported
migration 11 pending, `--migrate` refused, and after the index it migrated); and a dump at
0011 (needs step 4, as above). Row counts matched, `clinical_app` could log in and could
not update or delete the audit log. Cross-version restores of a 0024 database were run later under Docker (see `docs/onboarding/COMPOSE_DEPLOYMENT_INSTRUCTIONS.md` section 10 and
`docs/review/STORAGE_BACKUP_COMPATIBILITY_VERIFICATION.md` section 8). Not tested: a restore of a
production-sized database, or restoring explicit `TEMPORARY` grants held by other roles.

## Recovery limitations

* **Backups are not automatic, encrypted, monitored or tested on a schedule.** The
  dump contains patient records: treat it as such.
* **No point-in-time recovery.** Recovery returns to the time of the last dump; anything
  recorded since is lost, including audit rows.
* **Restore into the same or a NEWER major version only.** Verified under Docker on the 0024 schema (2026-11-30): 15 to 15, 16 to 16, 17 to 17, 15 to 16, 16 to 17 and 15 to 17,
  each by the documented sequence with `migrate --verify` OK. A `pg_restore` older than the dump's major refuses the archive (`unsupported version (1.15) in file header`). Restoring into an OLDER major is not supported.
* **Secrets are not in the database.** Lose the secrets directory and the database
  passwords can be regenerated (run the script, then the init job, which resets the
  role passwords), but **the MFA key cannot** (see above).
* **Sessions are in the database.** After a restore, users logged in at the time of the
  dump have sessions that may or may not still be valid; the lockout and throttle state
  also follows the database (the throttle itself is in memory and resets on restart).
* **The `down -v` and volume-removal commands are irreversible.**

## Logs and privacy

*Verified* by driving real requests (login, catalogue, patient registration, consent,
a worklist query, unauthenticated and forbidden calls) and searching the entire logs
of the API, init and database containers for the values sent.

**What the access log is.** uvicorn's line: client address and port, the request
line (method, path, query string), and the status. Example shapes:
`POST /auth/login ... 204`, `POST /clinic/patients/<uuid>/consents ... 201`,
`GET /exceptions/worklist?owner=<redacted> ... 200`.

**Redaction (implemented).** uvicorn's default line carried the *value* of every
query parameter, for example an e-mail address in `?owner=`. The image now starts
uvicorn with `--log-config clinical/log_config.json`, which attaches a filter
(`clinical/log_redaction.py`) to the access handler:

* **every query-parameter value is replaced by `<redacted>`**, whatever the parameter
  is called (no list of names to maintain), including repeated parameters, encoded
  values, empty values and segments with no `=`;
* a parameter **name** is kept only if it is a plain token (letters, digits, `_ . - [ ]`,
  at most 64 characters); anything else is replaced too. Names are the API's
  vocabulary and are kept for diagnosis; a client that puts data in a *name* has put
  it in the URL it chose, and that is not hidden;
* method, path, HTTP version, status and the client address are **kept**;
* **fail closed**: a record with an unexpected shape, or a path containing a control
  character (log injection), is logged as `<request line redacted: unrecognised log
  record>` and never as the original text.

*Verified* by tests against a real uvicorn process started with the shipped config
(a distinctive value sent in the query, an `Authorization` header and a cookie never
appears in the output), through uvicorn's own formatter, and in the built image
(`GET /exceptions/worklist?owner=<redacted>&owner=<redacted>`). The reverse proxy's
own access log is **not** covered: configure it the same way.

**What is not in it.** No password, session id, cookie value, bearer token, MFA key,
request body (so no patient name, date of birth or e-mail typed into a form), and no
organisation id. None of those strings appeared anywhere in the container logs.

**What is in it, and why it matters:**

| Item | Observation | Concern |
|---|---|---|
| Record UUIDs in paths (`/clinic/patients/<id>/consents`, `/admin/users/<id>/roles`, `/review/reports/<id>/approval`) | Present | Pseudonymous identifiers. Not names, but linkable to a person by anyone who can read the database; whether they count as personal data is a regulatory question. |
| Query strings | Values are redacted (above). Before this change `?owner=<free text>` logged an e-mail address | Resolved for this log; the reverse proxy's log still needs the same treatment. |
| Client address | Present | Personal data in some regimes. Behind a proxy it is the proxy's address unless forwarded headers are trusted. |

**Record UUIDs in paths are still logged, deliberately.** Operators need them to
correlate a request with the `audit_log`. They identify patient records, so they
remain **sensitive identifiers** and the log must be treated as sensitive: restrict
who can read it, ship it only to somewhere with the same controls, and give it a
retention period.

**Recommendations** (the rotation cap and query redaction are implemented; the rest are not):

1. **Rotation is in place.** Each service keeps five files of 10 MB, so logs cannot fill
   the disk. That is a cap, not a retention policy.
2. **Decide who may read `docker logs`** and whether logs are shipped elsewhere; apply
   the same policy to the reverse proxy's access log, which records the same paths.
3. **Prefer not to put free text in query strings at all.** They are redacted here,
   but they also reach browser history and the proxy's log. The worklist's `owner`
   parameter is the case found; changing the route is an application change.
4. **If record UUIDs must not appear in logs**, start uvicorn with `--no-access-log`
   (state-changing actions are already recorded, with actor, action, resource and
   address, in the `audit_log` table) or extend the filter to mask UUID path
   segments. Not done: it needs a decision, because it removes the correlation key.
5. The audit trail is the database's `audit_log`, not these logs. Note that failed
   logins appear there with the action name `login_succeeded` and outcome `error`
   alongside `login_failed` rows; the naming is confusing but existing behaviour.

## Session identifiers and the audit log

**The finding.** The session cookie's value *is* `sessions.session_id`: it is the whole
of authentication. Until this change, `login_succeeded` and `patient_login_succeeded`
wrote that id into `audit_log.details` (and, after the `@auditable` opt-in default,
into `resource_id`). `audit_log` is append-only by grant, so the id could never be
removed, and anyone able to read the table (an Auditor through `/admin/audit`, a
database reader, a backup, a log export) could present it as a cookie for as long as
that session lived. By reading the code (not by exploiting a system), an Auditor could therefore have acted as an Administrator.

**What changed.** No audit field carries a session id any more. Staff login, patient
login, both logouts and an administrator ending a session record a **reference**
instead (`sref_` plus 32 hex characters, in `resource_id` and in `details` as
`session_ref` / `target_session_ref`). The reference is a SHA-256 digest of the session
id with a version prefix. The input is a server-generated random UUID (122 bits), so
the digest cannot be walked back by guessing, and no key is needed. The login row and
the logout row of one session carry the same reference, so a session can still be
followed from start to end. Both audit writers also rewrite a `session_id` key if a
future change names one, and the audit route shows a reference in place of the id in
rows written before the change. *Verified* over HTTP against the real database with the
real cookie value as the search string (`test_w173_session_ids_not_in_audit.py`).

**Session validation is not bound to a client.** *Verified*, by reading
`DataAccess.session_valid` and by a request with a different user agent and a different
`X-Forwarded-For`: `sessions` stores `ip_address` and `user_agent` at login, but the
lookup uses the session id alone, so the same cookie works from any address with any
user agent. This was not changed here (it is a separate hardening decision, with real
cost for users on mobile networks), and a test pins today's behaviour so a change is
deliberate. It is what makes a leaked session id directly usable.

**Existing deployments and historical rows.** Rows already written cannot be changed
(append-only by grant), and nothing here modified any. Do the following when this change
is deployed to a system that has real users:

1. **Treat existing `audit_log` rows, dumps and exports as holding credentials** until
   the sessions they name have ended. A session ends at logout, administrative
   termination, its idle timeout (30 minutes since last activity) or its absolute cap.
2. **After deploying, end every session that predates the deployment** so that no
   historical id is still usable. This signs everyone out once. It is an operator
   decision and was **not done or tested against any real data**; the statement is
   `UPDATE sessions SET terminated_at = now() WHERE terminated_at IS NULL` (and the same
   for `patient_sessions`), run as a database administrator.
3. Until then, the audit route no longer returns a session id in any row, old or new.
   A database reader still sees the old rows.
4. Keep backups taken before the change under the same controls as the database.

**Still open.** A random opaque cookie value that is *not* `sessions.session_id` would
remove this class of problem; so would binding sessions to a client. Neither is done.

## Workers and the login throttle

The image runs **one** uvicorn worker. Two facts from the code and a measurement bear
on raising it:

* **Corrected under IDN-08.** The route handlers used to be `async def` calling blocking database and bcrypt code
  directly, so a worker served one request at a time and a login (bcrypt) blocked it. They are now plain `def`, run in
  the framework's thread pool, so a worker serves requests concurrently and the liveness probe stays on the event loop.
  Measured on a 4-core machine, one worker, anonymous login flood, throwaway database
  (`clinical/tests/idn08_load_harness.py`): `/healthz` p99 was about 2.4 s with 16 clients before the change and
  about 19 to 33 ms after; login throughput rose from about 4 to about 12 per second. Capacity of a real deployment
  has still **not** been measured.
* The login throttle (10 attempts per source per 60 seconds, counting successes) is
  **per process and resets on restart**. N workers multiply every limit by N, and the
  limit does not hold across replicas. The 10-per-60-seconds limit was *verified*: with
  two attempts already in the window, the 9th of a burst from one source was refused
  with `429`.

Each request opens its own database connection (no pool), but since AUTH-12 the number open at once is bounded **per
process and per role**: `CLINICAL_MAX_WEB_CONNECTIONS` (default 32, the request role) and `CLINICAL_MAX_AUTH_CONNECTIONS`
(default 16, the authenticator), both below the framework's 40 request threads. A request that cannot get a slot within
`CLINICAL_CONNECTION_WAIT_SECONDS` (default 2) is answered `503` with `Retry-After`, never the generic `401`. Size the
database's `max_connections` for `workers x (web + auth bound)` plus the worker, retention and operator connections. A
value that is not a positive whole number refuses to start. The bound does not make anonymous requests free (a request that
carries a well-formed but unknown session token still opens one connection to learn that); it makes their cost finite.
No per-source throttle is applied to them: behind a hospital NAT that would lock legitimate clinicians out with the scanner.

**Request size, query time and shutdown (QA audit BE-006, BE-007, BE-016).** These are *engineering defaults*, not clinical or legal figures; an operator may set
each, and a malformed value refuses to start (naming the variable).

| Limit | Default | Variable | Notes |
|---|---|---|---|
| Request body | 4 MiB | `CLINICAL_MAX_REQUEST_BODY_BYTES` (1 to 67,108,864) | Larger is `413 {"detail":"request_too_large"}` before the body is parsed; a body with no declared length is bounded as it streams. No route of this API takes an upload. The default is above 2 MB because the input-bound tests pin that a 2,000,000-character field is answered by the field validators. Enforced by a route class (`BoundedBodyRoute`), not middleware. |
| Statement time | 30 s | `CLINICAL_STATEMENT_TIMEOUT_MS` | Per web/auth transaction (`set_config(..., true)`, so it is safe behind a transaction pooler). |
| Lock wait | 5 s | `CLINICAL_LOCK_TIMEOUT_MS` | As above. |
| Idle in a transaction | 60 s | `CLINICAL_IDLE_IN_TRANSACTION_TIMEOUT_MS` | As above. |
| Shutdown drain | 25 s (uvicorn) inside 30 s (`stop_grace_period`) | `--timeout-graceful-shutdown` | Docker's default of 10 s would cut a request in a transaction. |

The worker, provisioning, retention, migration and maintenance connections are **not** subject to the statement, lock and idle limits: they run long on purpose.
A reverse proxy should still enforce its own body limit (for example `client_max_body_size`); this is the application's own bound, not a replacement.

`/readyz` remembers its answer for `CLINICAL_READYZ_CACHE_SECONDS` (default 5, 0 turns it off) per process, success or
failure, and one probe at a time. It still names the failure (a missing setting, an exception type, a migration state)
to any caller who can reach it, as designed; set `CLINICAL_READYZ_MINIMAL=1` to answer `{"status":"not_ready"}` only and
write the reason to the server log (`clinical.readyz`), or keep the route off the public listener at the proxy.

**Login throttling across workers (QA audit BE-008).** Sign-in, activation, operator sign-in and password-change attempts are now counted in a small PostgreSQL table (migration 0032, run `python -m clinical.migrate` first) as well as in each worker, so the limit holds across workers and replicas. Settings, the failure rule (fall back to the per-worker limit and log once; or `deny`), privacy notes and the limits that remain are in `docs/india_readiness/35_LOGIN_THROTTLING.md`. Until migration 0032 has run, each worker logs one warning and keeps its own limit. These are engineering defaults, not a security assessment.

## Tools a person runs: the sign-off API

`approve`, `override`, `withdraw`, report-revision refresh and the LIMS export's status lookup are run by people. They
hold **no database credential** and have no `CLINICAL_DSN` fallback: they log in to this service over HTTPS
(`--clinical-url` / `GEPER_CLINICAL_URL`, `https://` only) and call the routes below. Design and invariants:
[SIGNOFF_API_DESIGN.md](SIGNOFF_API_DESIGN.md).

| Route | Roles | Answers |
|---|---|---|
| `GET /auth/me` | any staff session | the caller's own `user_id` and `org_id` |
| `GET /auth/me/signing-identity` | any staff session | the caller's OWN printed name, registration number, hospital (409 `incomplete_clinician_identity` if any is missing). No route takes another user's id. |
| `GET /review/reports/{id}` | Interpreter, Approver, Auditor, Administrator | state, interpretation id, `is_retracted`, creation time |
| `GET /review/reports/{id}/revision` | same | the authoritative revision block; `{}` only when the lookup succeeded and found nothing |
| `POST /review/reports/{id}/concurrence` | Interpreter | records the sole-signatory claim (201 `{claim_id}`) |
| `POST /review/reports/{id}/disagreement` | Interpreter | records a disagreement claim for one variant (201 `{claim_id}`) |
| `POST /review/reports/{id}/submission` | Interpreter | draft to under_review (204) |
| `POST /review/reports/{id}/approval` | Approver | under_review to approved (204). Body `{"document_sha256": ...}` is REQUIRED (RPT-01): the server compares it with the stored document before accepting the sign-off (400 if missing or different). An open disagreement blocks approval (RPT-06, 400) |
| `POST /review/reports/{id}/return` | Approver | under_review to returned (201 `{id}`), body `reason` + `required_corrections` (RPT-21); the Interpreter revises and resubmits through `/submission` |
| `GET /review/reports/{id}/disagreements` | Interpreter, Approver, Auditor, Administrator | the disagreements still blocking approval, no reason text (RPT-06) |
| `GET /review/reports/{id}/review-history` | same | every return, acknowledgement and resolution, oldest first (RPT-21, RPT-06) |
| `POST /review/claims/{id}/acknowledgement` | Approver (never the claim's author) | acknowledges an open disagreement (201), body `note` (RPT-06) |
| `POST /review/claims/{id}/resolution` | Approver (never the claim's author) | resolves an acknowledged disagreement (201), body `outcome` (`claim_upheld`/`claim_rejected`/`claim_withdrawn`) + `note` |
| `POST /review/reports/{id}/presented-artifacts` | the Approver who signed | records once the SHA-256 of the signed results JSON and both PDFs (201); `.../verification` compares hashes a caller holds (RPT-01) |
| `GET /review/retraction-notifications` | Approver, Auditor, Administrator | the tracked worklist (`state=open|all|owed|delivered|acknowledged|completed`, `limit`, `offset`) (RPT-11) |
| `POST /review/retraction-notifications/{id}/events` | Approver, Administrator | records `delivered`, then `acknowledged`, then `completed`, once each (201) |
| `GET /review/retraction-reviews` | Approver, Auditor, Administrator | the worklist of post-retraction clinical reviews (`state=open\|all\|pending_assignment\|assigned\|completed`, `limit`, `offset`) (RPT-04) |
| `GET /review/retractions/{id}/review-history` | same | the whole life of one review: opened, every assignment, the completion (reviewer, time, outcome, notes) |
| `POST /review/retractions/{id}/review-assignment` | Approver, Administrator | names the reviewer (an enabled Approver who is not the retractor; 201); may be repeated until completed |
| `POST /review/retractions/{id}/review-completion` | the assigned reviewer (Approver) | records `confirmed`, `confirmed_with_follow_up` or `not_confirmed` and notes, once (201) |
| `GET /review/final-report/renderer-status` | Approver | whether this service can generate the final signed report; the sign-off tool asks BEFORE approving |
| `POST /review/reports/{id}/final-report` | the Approver who signed | generates and stores, once, the final signed results JSON and both PDFs with the approval stamp (201; 200 and unchanged on repeat); 503/502 with a `code` when the renderer is missing/failed, the approval stands |
| `GET /review/reports/{id}/final-report-record` | Interpreter, Approver, Auditor, Administrator | the canonical pre-sign-off `document_sha256` and the three final-file hashes (never the bytes) |
| `GET /review/reports/{id}/final-report/{results-json\|full-pdf\|short-pdf}` | same | the stored bytes, byte for byte, with `X-Content-SHA256` (re-verified on every read; 500 `final_report_integrity_failure` and nothing served on a mismatch) |

The four POST routes pre-date the tools using them; the tools only call them now. A write whose outcome is unknown (timeout,
5xx) is never retried by the client and writes no file; the operator is told to check the report's state first.

Organisation isolation is the session's `org_id` (a report of another organisation is the same 404 as
an absent one). An unreadable revision record is a 500 carrying `code: revision_record_unreadable`;
an authorization refusal is 403; neither is ever returned as an empty revision. The client
(`geper/review/clinical_http.py`) speaks `https://` only, follows no redirects, and offers only the four sign-off writes
above (no release, amendment or retraction). **Not done:** the background workers
(`api/submission_worker.py`, `api/exception_retry_worker.py`) still hold the application's database credentials, and
the three-call approve is not atomic.

## Resource limits (OPS-N05)

Every service in `docker-compose.clinical.yml` (and in `docker-compose.yml` and `docker-compose.processing.yml`) sets
`mem_limit`, `memswap_limit` (equal to the memory limit, so an over-limit container is killed instead of pushing the host into
swap), `cpus` and `pids_limit`; the two bundled PostgreSQL containers also set `shm_size` (256 MB; Docker's default 64 MB is too
small for parallel queries and sorts). **The numbers are starting points chosen from each service's shape, not measured
capacity**: the repository holds no load test of a real deployment.

| Service | Memory | CPUs | Processes | Why |
|---|---|---|---|---|
| `clinical-db` | 2 GB (`CLINICAL_DB_MEM_LIMIT`) | 1 (`CLINICAL_DB_CPUS`) | 256 | shared buffers and the working set of the bundled database |
| `clinical-init`, `clinical-provision` | 512 MB | 1 | 128 | short jobs |
| `clinical-api` | 1 GB (`CLINICAL_API_MEM_LIMIT`) | 1 (`CLINICAL_API_CPUS`) | 256 | one uvicorn worker, a thread pool of up to 40 connections, bcrypt and the report renderer |
| `clinical-test-db` | 1 GB | 1 | 256 | its data directory is a tmpfs and counts against the limit |
| `clinical-test`, `clinical-test-guard` | 2 GB, 64 MB | 1, 0.25 | 512, 32 | the suite; the guard job |

Size them to your host in `.env.clinical`: raise the memory limit when `docker stats` shows the API or database near it, never
set it below the service's real peak (an out-of-memory kill is followed by a restart, so a limit that is too low becomes a restart
loop). Docker refuses a CPU limit above the host's CPU count. The processing stack's limits (the engine worker needs far more
memory) are in `docs/PROCESSING_DEPLOYMENT.md`.

## Running the tests

The suite resets its schema and changes database roles, so it must never touch the
real database. The `test` profile gives it a throwaway one (in memory, on an internal
network, no password), mounts the checkout read-only, and treats any skip as a failure:

```bash
docker compose -f docker-compose.clinical.yml --env-file .env.clinical \
    --profile test run --rm clinical-test
```

`run --rm` removes the test runner but **leaves the throwaway test database running**
(it is a dependency). Stop it when you are done, with the same profile:

```bash
docker compose -f docker-compose.clinical.yml --env-file .env.clinical --profile test down
```

**The mount is the whole checkout, so the secrets must be outside it (OPS-N13).** With the
default `CLINICAL_SECRETS_DIR=./secrets` the real database passwords and the MFA key sit
inside the directory the test runner can read. The runner has no route out and a read-only
root filesystem, but a test that prints a path or file could still put a secret in a log.
The `test` profile therefore starts a one-shot job, `clinical-test-guard`, before the
runner: it walks the same read-only checkout (three levels deep, skipping `.git`) and
**refuses, naming the path and never the content**, if it finds a file named like one of
this stack's secrets (`postgres_password`, `clinical_*_password`, `clinical_*dsn`,
`clinical_totp_key_share_a`, `clinical_totp_key_share_b`). The runner `depends_on` that job completing, so it does not
start. To run the tests, set `CLINICAL_SECRETS_DIR` to a directory **outside the
repository** (`scripts/clinical-secrets.sh --dir /path/outside`, and the same value in
`.env.clinical` for the real stack), or run the tests on a machine that has no production
secrets. The mount itself is deliberately NOT narrowed: a narrower mount or a nested tmpfs
over `/repo/secrets` can fail or break tests that read files across the checkout, and
neither could be validated without a Docker daemon. The guard's logic is tested
(`clinical/tests/test_ops_n05_n13_n14_deployment_files.py` runs its Python); that Compose
starts it, and orders the runner after it, has **not** been run.

Several tests read files outside `clinical/` (the repository's `geper/` tree,
`.env.example`, the workflow file), which is why the checkout is mounted rather than
copied into the image. The GEPER-side tests that exercise the clinical code
(`geper/api/tests` and three files in `geper/tests`) need the pipeline's Python
dependencies and are run on a machine that has them, against a disposable PostgreSQL
and with `CLINICAL_TEST_DSN` and `CLINICAL_TEST_DB_DISPOSABLE=1` set; they do not run
in the slim image.

Deployment-file tests (`clinical/tests/test_w170_deployment_files.py`,
`test_w171_compose_and_secrets.py`) need neither Docker nor a database.

## Verification

Run on Docker Desktop (Windows) with Docker 29.7.2 and Compose 5.4.0, PostgreSQL 16,
Python 3.12.14, in a throwaway Compose project with secrets generated outside the
repository:

* image build, contents (byte-identical to the source files), non-root, read-only
  filesystem, dropped capabilities, no tests or test tools; secrets read from files and
  absent from `docker inspect` and logs; the two refusals (both variable and file set,
  missing file);
* fresh initialisation, second initialisation, readiness, provisioning, login, lockout,
  throttle (above);
* second-factor enrolment, login with a one-time code, replay refusal, and the key
  rotation drill (above);
* access-log content before redaction, and after it in a real process and in the
  built image (above);
* client-address attribution through a real nginx, trusted and untrusted, with forged
  headers (above);
* initialisation as a non-superuser with `CREATEROLE`, and the pre-existing-role
  failure and its fix (above);
* backup and restore, same cluster and new cluster (above).

**Not verified:** a native Linux host (file ownership, `CLINICAL_UID`); any other Docker
Desktop platform; HTTPS (the proxy test was plain HTTP between disposable containers); more than one worker;
behaviour under load; TLS to, and a real managed, external PostgreSQL (only the
privilege model was exercised, on a plain PostgreSQL 16); the reverse proxy's own
access log; restoring across PostgreSQL versions; the image under a vulnerability scanner.

## Unresolved risks

| Risk | What to do |
|---|---|
| No HTTPS | Put a trusted TLS-terminating reverse proxy in front before any remote use. Do not publish port 8000. |
| No automated, encrypted, monitored backups; no point-in-time recovery | Schedule `pg_dump`, encrypt and ship the dumps, test restores, and back up `secrets/` separately. |
| No vulnerability scanning | Scan the image and the locked packages (for example with Trivy or Docker Scout) and act on the results; none was available here. |
| Dependencies pinned but not hash-verified; base images pinned by digest so OS updates are manual | Generate hashed lock files; move the Python and PostgreSQL digests deliberately and rerun the clinical suite. |
| MFA key has no escrow and no re-encryption tool | Keep the key and every older key in a separate, backed-up secret store. |
| Retention purge is not operable (`clinical_retention` has a role and a password; nothing runs it) | Define the retention policy and authorisation, then provide an explicit, audited operation. |
| Capacity unknown; throttle is per process (handlers no longer block the event loop: IDN-08) | Measure before raising workers (the opt-in `idn08_load_harness.py` gives the method). |
| A session id is the cookie and is not bound to an address or user agent | A leaked cookie is usable until the session ends. Keep sessions short, terminate sessions after any suspected exposure, and decide whether to bind them to a client. |
| Rows written before the session-reference change still hold session ids | See "Session identifiers and the audit log": end all pre-change sessions at deployment and treat old dumps as sensitive. |
| Logs contain record UUIDs and client addresses (query values are now redacted) | Treat the log as sensitive; decide who reads it, where it goes and how long it is kept. Redact the proxy's log too. |
| An external database was exercised only for privileges, not TLS or a managed service | Test the real target, including certificate verification and egress rules. |
| MFA is optional for administrators | Decide the policy. |
| Operator bootstrap needs a database-administrator connection string | It is mounted only into the init job, never the API; restrict who can read `secrets/`. |
| The first administrator has no second factor until they enrol | Enrol administrators immediately after provisioning. |
| `/readyz` reports database and schema state but the Docker health check runs it every 30 seconds with a real connection | Acceptable at this scale; revisit if probes become a load. |
| Native Linux secret-file ownership and Compose behaviour are unverified | Test on the target host: `scripts/clinical-secrets.sh --check`, then `up`. |
| The bundled database container has Docker's default 64 MB `/dev/shm`; a `VACUUM` failed on it with 5,000,000 synthetic consents | Decide the memory sizing or the maintenance strategy before maintenance on a large database ("Rehearsal findings"). |
| Migration privileges, the production consent count and distribution, external `TEMPORARY` consumers, encrypted scheduled backups with a tested restore, and a production-shaped index rehearsal are unconfirmed | The sign-offs in "Sign-offs and production blockers still outstanding". |
| Administrator and Auditor can read report status, and a retraction's free-text reason through `/revision`; whether the reason should be visible to them is undecided (report content and claims are not exposed) | A policy decision; behaviour was not changed ("Rehearsal findings"). |
| The effect of consent withdrawal on existing orders, reports and retained data is not decided in code or specification (an order on a withdrawn consent is refused at creation only) | A clinical, legal and DPDP Act decision; needs counsel ("Rehearsal findings"). |

A deployment that has addressed all of the above, and the regulatory questions this
document cannot answer, can reasonably call itself production-ready. This one has
not.

## Onboarding and platform plane

Migration 0024 adds a **platform plane**: a second service (`clinical-platform`, Compose profile `platform`, role `clinical_platform`) through which GEPER platform operators register hospitals, invite each hospital's first administrator, and suspend and reactivate hospitals, plus
hospital-side staff invitations on the tenant API. It is **backend only (no UI)**. It was run on scratch PostgreSQL clusters (15, 16, 17) and, on 2026-11-29, **once through this Compose stack under Docker** with the bundled PostgreSQL 16 and synthetic data (record: [Tenant isolation evidence](onboarding/TENANT_ISOLATION_EVIDENCE.md), "The Docker run", and [Compose deployment instructions](onboarding/COMPOSE_DEPLOYMENT_INSTRUCTIONS.md), section 0). It has **no independent assessment, no hospital DBA review and no hospital approval**. The sections above do not describe it; these documents do:

| Document | For |
|---|---|
| [Platform operator guide](onboarding/PLATFORM_OPERATOR_GUIDE.md) | GEPER operators: two-custodian bootstrap, login, registering a hospital, inviting its initial administrator, suspension, MFA recovery, audit, the break-glass CLI |
| [Platform HTTP API reference](onboarding/ORGANISATION_MANAGEMENT_API.md) | every route, fields, status codes, examples; the hand-off contract for the separate UI work |
| [Environment variables and secrets](onboarding/ENVIRONMENT_VARIABLES_AND_SECRETS.md) | every variable and secret including `CLINICAL_PLATFORM_DSN` and `CLINICAL_PLATFORM_PASSWORD` (the script creates 14 secret files, 12 with `--no-platform`) |
| [Compose deployment instructions](onboarding/COMPOSE_DEPLOYMENT_INSTRUCTIONS.md) | profiles, ports, bring-up, re-running `scripts/clinical-secrets.sh` on an existing deployment, the hospital-on-premises variant, what was and was not exercised |
| [Migration 0024: rollback and DBA notes](onboarding/MIGRATION_0024_ROLLBACK_AND_DBA_NOTES.md) | what 0024 adds, the narrowing of `clinical_web`/`clinical_worker` on `organisations`, the preflight, order of operations, the destructive rollback, hashes, recorded results, what is not verified |
| [Known limitations and external approvals](onboarding/OPERATOR_PLANE_KNOWN_LIMITATIONS_AND_EXTERNAL_APPROVALS.md) | residual risks, approvals still needed, decisions D1 to D12 and their status |
| [Hospital onboarding runbook](onboarding/HOSPITAL_ONBOARDING_RUNBOOK.md) | the end-to-end procedure with commands: image, secrets, stack, operator bootstrap, registering a hospital, its first administrator, its staff, verification, cleanup |
| [Staff administration API](onboarding/STAFF_ADMINISTRATION_API.md) | the tenant routes a hospital's administrators and invitees use: invitations, activation, login, roles, deactivation, profile, with error codes and step-up |
| [Authentication and organisation resolution flow](onboarding/AUTHENTICATION_AND_ORGANISATION_RESOLUTION_FLOW.md) | login without an organisation, 401 / 403 / 409 semantics, bcrypt budget, lock-out, MFA, password policy, invitation, reset, sessions |
| [Role and permission matrix](onboarding/ROLE_AND_PERMISSION_MATRIX.md) | roles x routes generated from the code, separation of duties, D5 step-up acts |
| [Tenant isolation evidence](onboarding/TENANT_ISOLATION_EVIDENCE.md) | what is enforced where, which tests prove it, the Docker run, known gaps |
| [Hospital administrator guide](onboarding/HOSPITAL_ADMINISTRATOR_GUIDE.md) | API-level guide for the hospital's Administrator |
| [Tenant plane known limitations](onboarding/TENANT_PLANE_KNOWN_LIMITATIONS.md) | what the tenant side does not do, D1 to D12 status, what was not run |

**An existing deployment that uses the platform profile must re-run `scripts/clinical-secrets.sh` before its next `up`** (it creates only the two missing platform files; the profile-gated `clinical-platform-init` mounts `clinical_platform_password`; a deployment without the platform profile needs neither file and runs the script with `--no-platform`). On a database that holds data, apply 0024 through the DBA runbook (`docs/review/MIGRATION_0014_0017_DBA_RUNBOOK.md`, section 7f), not by a casual `up -d`.
