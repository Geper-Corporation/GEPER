# Compose deployment: the tenant stack and the platform profile

How to bring up `docker-compose.clinical.yml` including the platform plane (hospital onboarding, migration 0024), and what has and has not been exercised. This **adds to** `docs/CLINICAL_DEPLOYMENT.md`, which remains the main
document (TLS, backups, logs, resource limits, the staged upgrade); read its "Not production-ready" section first. **A stack that is up is not a production deployment**, and nothing here is approved by a hospital, a DBA or an independent assessor.

---

## 0. What was and was not exercised (read this before relying on any step)

| Part | Status | Evidence |
|---|---|---|
| Compose file renders; the services, profiles, ports and secret sets below | **Rendered by `docker compose config`** (Compose v5.7.1, no daemon needed) by the engineer who wrote this document, against a scratch secrets directory made by `scripts/clinical-secrets.sh --dir`: with `--profile with-db` the services are `clinical-db`, `clinical-init`, `clinical-api`; adding `--profile platform` adds `clinical-platform`; `--profile ops` adds `clinical-provision`, `clinical-platform-bootstrap` and `clinical-platform-recovery`. The platform port renders as host `127.0.0.1:8001` -> `8001`. | `scratchpad/wp6a_config_platform.yml` |
| Compose and secrets pins at file level (service present, loopback port, secrets, limits, 14 secret files, entrypoint names) | **Tested without Docker** | `clinical/tests/test_onb_platform_compose.py`, `test_w171_compose_and_secrets.py`, `test_w170_deployment_files.py`, `test_ops_n05_n13_n14_deployment_files.py`, `test_vf07_trusted_proxies.py` (636 passed, 1 skipped on PostgreSQL 15 and 16 in the engineering record `scratchpad/verify2/WP2.md`) |
| `scripts/clinical-secrets.sh` creating the 14 files; `--check` reporting the two missing platform files on an older secrets directory; a re-run creating only what is missing | **Run by the engineer** on a scratch directory (no Docker). Observed: `--check` printed `FAIL clinical_platform_password is missing` and `FAIL clinical_platform_dsn is missing`; the re-run printed `created clinical_platform_password`, `created clinical_platform_dsn` and `kept` for the other twelve. | this document's author |
| The tenant stack under real Docker, through migration 0023 (`clinical-init`, `clinical-api`, `/readyz`, hardening flags); an nginx in front of it | **Exercised earlier, before migration 0024 existed** and before the two-share key form | `docs/review/INFRASTRUCTURE_VERIFICATION_REPORT.md` section 4.1; `scratchpad/verify2/W3.md` |
| **The platform service (`clinical-platform`), its `clinical-platform-init` job, the two-custodian bootstrap job, migration 0024 applied by `clinical-init` from empty volumes, the image build containing the platform modules, both health checks** | **Exercised under Docker on 2026-11-29** (record below) | `scripts/compose_validation/validate_onboarding_compose.sh` and `validate_onboarding_stack.py`; output and evidence in `scratchpad/verify2/wp6b_evidence/` |
| **The break-glass recovery job `clinical-platform-recovery`** (profile `ops`; section 4.2) and the **complete stack validation on the FINAL tree** | **Exercised under Docker on 2026-11-29 (final tree, campaign worker F2):** `validate_onboarding_compose.sh` **394 PASS, 0 FAIL** (95 stack-level + 299 HTTP scenario checks, 1,262 requests, including `Z.5`, `Z.6`, `Z.7`, `Z.8`); the recovery job **57 PASS, 0 FAIL** (rendered configuration, a created container, refusals, the real run, activation with the new code, audit rows, the code in no log or dump) | `verify2/F2.md` sections 3.2 and 3.4 |
| **A TLS proxy in front of either service** | **NOT exercised.** None exists in the stack. | |
| Native Linux secret-file ownership, an external managed PostgreSQL, PgBouncer with 0024 | **Not verified** | `docs/CLINICAL_DEPLOYMENT.md` "Unresolved risks" |

### Validation record (the first Docker run of 2026-11-29; the FINAL-tree run above superseded its totals: 394 PASS = 95 + 299, where this record says 393 = 95 + 298)

| Item | Value |
|---|---|
| Host and tools | Docker 29.10.0 (server and client, API 1.57), Compose v5.7.1, kernel 6.18.44, a sandbox whose Docker daemon ran with `--bridge=none --iptables=false` (user-defined bridge networks worked; the default bridge did not exist; no IP forwarding) |
| Image | built from the working tree (uncommitted, branch `c3-ps1-assembly-identity`) with `clinical/Dockerfile.slim`, target `runtime`, through a **scratch copy** of the Dockerfile that mounts the proxy CA for `pip` (section 9; the shipped file was not edited). Image id `sha256:3f2a88bb...`, 288,285,930 bytes, Python 3.12.14. **All 61 files** `clinical/*.py`, `clinical/migrations/*.sql` and `clinical/schema.sql` in the image have the same SHA-256 as the working tree (`image_file_hashes.txt` equals `tree_file_hashes_now.txt`); the 36 modules include `platform_access.py`, `platform_app.py`, `platform_bootstrap.py`, `platform_endpoints.py`, `onboarding_endpoints.py`, `route_classes.py`; 24 migrations including `0024_platform_operators_and_onboarding.sql` (sha256 `9b72fbb9...`). The rollback SQL is not in the image (by design). |
| Database | the bundled `pgvector/pgvector:0.8.7-pg16-bookworm@sha256:484e8380...` (PostgreSQL 16 with pgvector, needed by migration 0047; before 0047 the default was `postgres:16@sha256:f1c3376c...`, PostgreSQL 16.15), empty volumes. (PostgreSQL 15.20 and 17.12 were run under Docker in a later package, 394 PASS each: section 10.) |
| Stack | project `geper-onb-wp6b`, profiles `with-db` + `platform` (+ `ops` for the bootstrap), tenant on `127.0.0.1:18100`, platform on `127.0.0.1:18101`, secrets generated by `scripts/clinical-secrets.sh` into a scratch directory, key shares by `python -m clinical.key_custody split` |
| Stack-level checks (`validate_onboarding_compose.sh`) | **95 of 95 passed**: bring-up and start order from nothing `U` 25/25 (`clinical-init` applied migrations 1 to 24 and verified `OK`; `clinical-platform-init` set LOGIN; `/healthz` and `/readyz` 200 on **both** services; docker-events order: db healthy, init, platform-init, then both services; the CLI bootstrap without `--yes` exit 2, twice exit 0, third exit 3); container security facts `F` 34/34 (user 10001:10001, read-only root filesystem, `cap_drop ALL`, effective capabilities `0`, `no-new-privileges`, not privileged, writes to `/app` refused and to `/tmp` allowed; every published port bound to `127.0.0.1`, the database publishes none; the `db` network is `internal`; the platform container holds only its own DSN and the two key shares, the API only its web and auth DSNs and the two shares; application roles are login, not superuser, no `BYPASSRLS`); restart and recovery `R` 19/19 (database stopped: both `/readyz` 503 `database_unreachable` while `/healthz` stays 200, no status oracle at the platform login, both recover **without restarting the services**; a killed API container and a killed platform container are started again by `restart: unless-stopped`; a second `clinical-init` applies nothing and verifies `OK`); the **no-platform deployment** `N` 12/12 (no platform secret files, no platform container, `clinical_platform` `NOLOGIN`, a TCP login as it refused); clean `down -v` `D` 4/4 (no container, volume or network remains) |
| HTTP scenarios (`validate_onboarding_stack.py`) | **298 of 298 passed**, 1,262 HTTP requests, 1,374 s, of which waiting for the authenticator clock 22 times and for the services' own 10-per-minute throttle: operator bootstrap and activation (A 41), the invitation (B 5), the administrator's activation (C 19), staff (D 56), invitation lifecycle (X 24), setup of the two hospitals (S 26), Interpreter / Approver separation (E 14), cross-organisation isolation (F 12 + 3 + 3; 462 and 396 cross-organisation requests), clinical context (H 12), organisation resolution and lock-out (L 39), suspension and reactivation (G 21), operator management (P 13), throttle (T 2), roles per service, headers and log leak (Z 8). Detail: `TENANT_ISOLATION_EVIDENCE.md` section 4 |
| Findings | recorded in `TENANT_ISOLATION_EVIDENCE.md` section 6 and `scratchpad/verify2/WP6b.md`; one change to this Compose file came out of the run (the platform password, section 6) |

**What did not run (at the time of this record; PostgreSQL 15 and 17, a backup and restore, and a worker drill were run later: section 10):** PostgreSQL 15 or 17 under Docker; a TLS proxy; a native Linux host or Docker Desktop; an external or managed database; PgBouncer; the processing Compose project; Kubernetes; a browser; the staged upgrade of a database that already holds data (the run was from empty volumes); backup and restore; load. **No independent assessment, DBA review or hospital approval exists.**

---

## 1. Files and profiles

| File | Role |
|---|---|
| `docker-compose.clinical.yml` | the clinical stack (its own Compose project `geper-clinical`; it shares nothing with `docker-compose.yml`, the genomic toolbox) |
| `.env.clinical.example` -> `.env.clinical` | non-secret settings (git-ignored copy) |
| `scripts/clinical-secrets.sh` | creates and checks the secret files |
| `clinical/Dockerfile.slim` | the image (`COPY clinical/*.py`: the platform modules are inside it; the image `CMD` runs the tenant API on 8000) |

| Profile | Services | When |
|---|---|---|
| *(none)* | `clinical-init` (roles, migrations, verification; runs to completion), `clinical-api` (tenant API, 8000) | always |
| `with-db` | `clinical-db` (bundled PostgreSQL 16, pinned by digest) | omit it to use an external database |
| `platform` | `clinical-platform` (platform plane, 8001) | the GEPER-hosted platform. **Omit it entirely for a hospital-on-premises deployment (decision D12)**; nothing else needs it |
| `ops` | `clinical-provision` (break-glass first administrator), `clinical-platform-bootstrap` (two-person operator bootstrap), `clinical-platform-recovery` (break-glass re-issue of a lapsed bootstrap activation code; holds ONLY the owner DSN secret) | one-shot jobs, started with `run --rm`; naming the service enables its profile |
| `test` | `clinical-test-db`, `clinical-test-guard`, `clinical-test` | the suite, on a throwaway in-memory database |

Order guaranteed by `depends_on`: `clinical-db` healthy -> `clinical-init` completed successfully -> `clinical-api` and `clinical-platform`; `clinical-platform-bootstrap` also waits for `clinical-init`.
`clinical-init` runs `python -m clinical.bootstrap && python -m clinical.migrate --migrate && python -m clinical.migrate --verify`
(`docker-compose.clinical.yml:134-137`): roles first, then **every pending migration** (0024 on a database that is at 0023), then verification. A failure stops the services from starting.

---

## 2. Network exposure

| Item | Exposure |
|---|---|
| `clinical-api` | published on **`127.0.0.1:${CLINICAL_API_PORT:-8000}` only** (`:226`) |
| `clinical-platform` | published on **`127.0.0.1:${CLINICAL_PLATFORM_PORT:-8001}` only** (`:326`); container port 8001 |
| `clinical-db` | **no published port**; the network `db` is `internal: true` (no route out) |
| networks | `clinical-api` and `clinical-platform` are on both `db` and `app`; `clinical-platform-bootstrap` on `db` only. Compose does **not** isolate the API from the platform service at the network level: the separation is by credential (each holds only its own DSN) and by code (neither mounts the other's routes), not by firewall. |
| TLS | none in the stack. Both services speak plain HTTP and must be reached over **a TLS-terminating reverse proxy**. The platform service needs **its own host name** (not the hospitals' proxy and not a shared host: cookies are per host, and the platform cookie is `__Host-platform_session`, `Secure`), reachable only over the operators' VPN or bastion. |
| Proxy settings | `CLINICAL_PLATFORM_FORWARDED_ALLOW_IPS` and `CLINICAL_PLATFORM_TRUSTED_PROXIES`: the platform proxy's **explicit** address, never `*` (a wildcard or `/0` refuses to start the service). The proxy must forward `Host` unchanged (the Origin check compares it) or the console's origin must be listed in `CLINICAL_PLATFORM_ALLOWED_ORIGINS`; the platform app itself sets `Cache-Control: no-store` on every `/platform/*` response, and the proxy should still add the full set. See `docs/DEPLOYMENT_SECURITY_HEADERS.md` and `docs/review/HOSPITAL_PROXY_AND_SSO_DEPLOYMENT_CHECKLIST.md`. |
| Containers | every clinical container: unprivileged user (`${CLINICAL_UID:-10001}`), `read_only`, `cap_drop: ALL`, `no-new-privileges`, tmpfs `/tmp`, limits (platform: 512m memory and swap, 0.5 CPU, 128 pids) |

---

## 3. Secrets and keys (first deployment)

```sh
scripts/clinical-secrets.sh                     # creates 14 files in ./secrets (mode 600, directory 700); never overwrites; never prints a value
scripts/clinical-secrets.sh --check             # verifies; changes nothing
# the two TOTP key custodians, each holding one file (the script never sees the key):
python -m clinical.key_custody split --generate --share-a secrets/clinical_totp_key_share_a --share-b secrets/clinical_totp_key_share_b
python -m clinical.key_custody verify --share-a secrets/clinical_totp_key_share_a --share-b secrets/clinical_totp_key_share_b
cp .env.clinical.example .env.clinical          # then edit: CLINICAL_UID / CLINICAL_GID on native Linux (never 0), ports, proxy lists
```

* `--dir DIR`, `--db-host HOST`, `--db-name NAME` exist; keep the secrets directory **outside the checkout** for anything real (the test guard refuses a secret inside the mounted checkout).
* For an **external PostgreSQL** replace `clinical_bootstrap_dsn` (and `clinical_dsn`) with the real connection strings before the first `up`, build `clinical_platform_dsn` with the real host (`--db-host`), and omit `--profile with-db`.
* The platform plane adds two files to the script's output: `clinical_platform_password` and `clinical_platform_dsn`. **Only `clinical-platform-init` (profile `platform`) mounts `clinical_platform_password`**, and `clinical_platform_dsn` is mounted by `clinical-platform` and `clinical-platform-bootstrap`; a deployment that never starts those needs neither file: run `scripts/clinical-secrets.sh --no-platform` (12 files) and `--check --no-platform`. (Before WP6b `clinical-init` mounted the password unconditionally.)
* Every variable and secret: [ENVIRONMENT_VARIABLES_AND_SECRETS.md](ENVIRONMENT_VARIABLES_AND_SECRETS.md).

### 3.1 Re-running the script before the next `up` on an existing deployment

An existing deployment made before the platform plane has 12 secret files. The script **creates only what is missing** and keeps everything else:

```sh
scripts/clinical-secrets.sh --check             # an older directory: FAIL clinical_platform_password is missing / FAIL clinical_platform_dsn is missing
scripts/clinical-secrets.sh                     # creates exactly those two (derived from the files that already exist); 'kept' for the rest
```

Do this **before** the next `up`, or `clinical-init` (which mounts the new password file) cannot start. Using `--dir` or `$CLINICAL_SECRETS_DIR`, pass the same directory as before. It does not create or change the two key shares.

---

## 4. Bring-up

### 4.1 Tenant stack alone (no platform plane)

```sh
docker compose -f docker-compose.clinical.yml --env-file .env.clinical --profile with-db up -d --build
curl http://127.0.0.1:8000/readyz        # {"status":"ready","database":"ok","schema":"ok"}
docker compose -f docker-compose.clinical.yml --env-file .env.clinical ps
```

### 4.2 With the platform plane

```sh
docker compose -f docker-compose.clinical.yml --env-file .env.clinical --profile with-db --profile platform up -d --build
curl http://127.0.0.1:8001/readyz        # expected {"status":"ready","database":"ok","schema":"ok"}  (observed under Docker, section 0)
```

Then the **two-person operator bootstrap**, one custodian at a time (see [PLATFORM_OPERATOR_GUIDE.md](PLATFORM_OPERATOR_GUIDE.md), section 4):

```sh
docker compose -f docker-compose.clinical.yml --env-file .env.clinical run --rm clinical-platform-bootstrap \
    --email custodian1@example.org --display-name "Custodian One" \
    --operating-context "who, why, from where" --yes
```

Run the job in the foreground; the activation code is printed once to standard error. Then each custodian activates through the platform host (`POST /platform/auth/activate/begin` and `/complete`).

**Lapsed or lost bootstrap code (break-glass, finding F-6, WP10).** The command line of the job above is **unchanged** and cannot run the recovery: the job holds only the platform
DSN, and the recovery needs the ADMINISTRATIVE / owner DSN (`CLINICAL_BOOTSTRAP_DSN`; the command refuses the platform role and every application role). Run it only after the hospital
authorisation and the independent GEPER Security verification of `PLATFORM_OPERATOR_GUIDE.md` section 4.4, from a host that has the image or the repository and the owner DSN:

```sh
CLINICAL_BOOTSTRAP_DSN="$(cat secrets/clinical_bootstrap_dsn)" python -m clinical.platform_bootstrap reissue-code --email custodian1@example.org \
    --operating-context "who runs this, from where, why, ticket" \
    --hospital-authoriser "NAME" --hospital-authorisation-reference "REF" \
    --geper-security-verifier "OTHER NAME" --geper-security-verification-reference "REF" --yes
```

**In Compose it is a SEPARATE one-shot job, `clinical-platform-recovery`** (profile `ops`, entrypoint `docker-entrypoint.sh python -m clinical.platform_bootstrap reissue-code`, default command `--help`). It is deliberately **not** the routine `clinical-platform-bootstrap` job, which must never hold an administrative credential. The recovery job holds **only** the owner DSN (the secret `clinical_bootstrap_dsn`, read as `CLINICAL_BOOTSTRAP_DSN_FILE`), is on the `db` network only, publishes no port, is read-only with `cap_drop: ALL` and `no-new-privileges`, has 256m memory, 0.5 CPU and 64 pids, and `restart: "no"`; it starts only after `clinical-init` completed. Run it with the **same two attestations** as the host form, after the hospital authorisation and the independent GEPER Security verification of `PLATFORM_OPERATOR_GUIDE.md` section 4.4, in the foreground (the new activation code is printed once to standard error and nowhere else):

```sh
docker compose -f docker-compose.clinical.yml --env-file .env.clinical --profile ops run --rm clinical-platform-recovery \
    --email custodian1@example.org \
    --operating-context "who runs this, from where, why, ticket" \
    --hospital-authoriser "NAME" --hospital-authorisation-reference "REF" \
    --geper-security-verifier "OTHER NAME" --geper-security-verification-reference "REF" --yes
```

Without `--yes` it prints what it would do and exits 2 (nothing changed, nothing audited). Exit codes: 0 re-issued; 1 database or connection error (nothing changed); 2 refused before any change or audit; 3 refused by a rule (audited); 4 invalid input (audited). **Exercised under Docker on the final tree: 57 PASS, 0 FAIL** (campaign worker F2; `verify2/F2.md` section 3.4): a created container with user 10001:10001, read-only root filesystem, `CapDrop` ALL, no port binding, on the `db` network only, with exactly one file under `/run/secrets`; refusals before any change (no `--yes` exit 2; an unreadable DSN file exit 66); audited refusals (the same name in both slots exit 4, the same reference exit 4, an unknown operator exit 3, a missing GEPER Security verification exit 4); the real run exit 0 with a 43-character code valid for about 24 hours and the original code still refused; activation through the platform API with the new code (the old and a replayed code refused); with an active `operator_admin` the recovery is refused (exit 3); exactly one `platform_bootstrap_code_reissued` and seven `platform_bootstrap_reissue_refused` audit rows, none holding the code or its hash; the new code appears in no container log and in no row of a data-only `pg_dump`. What the drill does **not** show: that the two named people are who they claim to be; that is the human procedure (software cannot verify identities), and whoever holds the owner DSN remains the root of trust of this plane. The host form above (a shell with the repository or image and `CLINICAL_BOOTSTRAP_DSN` exported) stays valid; do not add the owner secret to any other job.

### 4.3 What `clinical-init` does to the database (so you are not surprised)

1. `bootstrap` creates or updates the legacy roles and, when `CLINICAL_*_PASSWORD` values are present, the three application roles. **`clinical-init` is not given the platform password** (changed by WP6b), so it does not touch `clinical_platform`: migration 0024 creates that role `NOLOGIN`. The platform profile's separate one-shot **`clinical-platform-init`** (runs after `clinical-init`, profile `platform` only) then runs `bootstrap` with `CLINICAL_PLATFORM_PASSWORD` and gives the role LOGIN and that password (`clinical/bootstrap.py:179,191-198`); it also re-sets the two legacy roles' passwords (the same values, as `clinical-init` does on every run) and names none of the three application roles.
2. `migrate --migrate` applies every pending migration in order (all of 0001 to 0024 on an empty database; only 0024 on a database at 0023), each in its own transaction; 0024 **refuses** (SQLSTATE 23505, nothing changed) if an organisation holds two accounts whose e-mail differs only in letter case.
3. `migrate --verify` exits non-zero unless the database matches the migration set, including the 29 post-conditions of 0024.

**On a database that holds data, do not let a casual `up -d` apply migration 0024.** `docker compose up -d` also removes the running API before init has finished (see "Upgrading a running stack: the staged sequence" in `docs/CLINICAL_DEPLOYMENT.md`). For an existing or hospital database use the staged sequence and the DBA runbook
(`docs/review/MIGRATION_0014_0017_DBA_RUNBOOK.md` section 7f, and [MIGRATION_0024_ROLLBACK_AND_DBA_NOTES.md](MIGRATION_0024_ROLLBACK_AND_DBA_NOTES.md)): back up, run the read-only preflight, apply, verify, then replace the containers.

```sh
NEW="docker compose -f docker-compose.clinical.yml --env-file .env.clinical --profile with-db"      # add --profile platform when it is deployed
$NEW run --rm --no-deps clinical-init python -m clinical.migrate --status
$NEW run --rm --no-deps clinical-init python -m clinical.migrate --preflight      # read-only; exit 5 if a pending migration would refuse (0024: case-only duplicate e-mails)
$NEW run --rm --no-deps clinical-init                                             # bootstrap + migrate + verify; the serving API is not touched
$NEW up -d --no-deps clinical-api
$NEW up -d --no-deps clinical-platform                                            # only with the platform profile
```

---

## 5. Health and readiness

| Endpoint | Service | Meaning |
|---|---|---|
| `GET /healthz` | both | liveness: the process is up; touches nothing. `{"status":"alive"}` |
| `GET /readyz` | `clinical-api` (8000) | tenant DSNs answer, schema at the expected version, key custody, proxy settings |
| `GET /readyz` | `clinical-platform` (8001) | **only** the platform DSN answers, the schema is at the expected version **as the platform role sees it**, TOTP key custody is valid, proxy settings valid. It needs no tenant DSN. 503 `{"status":"not_ready","reason":...,"detail":...}` names the check: `trusted_proxies_invalid`, `totp_key_custody_misconfigured`, `dsn_not_configured`, `database_unreachable`, `schema_state_unreadable`, or the schema reason |

The platform service's Compose healthcheck runs `python -c "...urlopen('http://127.0.0.1:8001/readyz'...)"` every 30 seconds (`docker-compose.clinical.yml:297-306`); the image's own `HEALTHCHECK` probes port 8000 and is overridden for this service. The probe answer is cached 5 seconds per process
(`CLINICAL_READYZ_CACHE_SECONDS`). A readiness probe that fails for the platform service while the tenant API is ready usually means `clinical_platform` cannot log in (password file, `CLINICAL_PLATFORM_PASSWORD`), the migration is not applied, or the key shares are not mounted.

---

## 6. Hospital-on-premises variant (decision D12, CONFIRMED by the founder 2026-11-29)

A hospital that hosts its own tenant stack may **omit the `platform` profile entirely**: do not start `clinical-platform`; nothing else needs it.

* Migration 0024 is still part of the one migration chain and is applied by `clinical-init`, so the schema still contains the operator tables (empty), the invitation table and the `clinical_platform` role.
* **The role `clinical_platform` stays `NOLOGIN` and its password is never read** when the platform profile is not started (changed by WP6b: the password secret and `CLINICAL_PLATFORM_PASSWORD_FILE` moved from `clinical-init` to the profile-gated `clinical-platform-init`). Run `scripts/clinical-secrets.sh --no-platform` (and `--check --no-platform`): the two platform files are neither created nor required, and `docker compose up` does not look for them. **Verified under Docker** (a second project without the platform profile and without the two files: it came up, `rolcanlogin` of `clinical_platform` was `f`, and a TCP login as that role was refused; checks `N1`-`N12`).
* Adding the platform later is `up -d --profile platform` after creating the two files (re-run `scripts/clinical-secrets.sh` without the flag): `clinical-platform-init` then grants LOGIN. Starting the two-operator bootstrap job needs **both** profiles (`--profile platform --profile ops`).
* Onboarding an organisation without the platform plane means the **break-glass CLI** (`clinical-provision`, `PLATFORM_OPERATOR_GUIDE.md` section 11), whose audit row has no actor.
* Who operates the tenant stack, who holds the two key shares, and what the hospital's DBA accepts are the hospital's decisions; none is recorded as made.

---

## 7. Shutdown and cleanup

```sh
docker compose -f docker-compose.clinical.yml --env-file .env.clinical --profile with-db --profile platform stop clinical-platform     # one service
docker compose -f docker-compose.clinical.yml --env-file .env.clinical --profile with-db --profile platform down                       # stops and removes containers and networks; KEEPS the database volume
```

Pass the **same `--profile` flags you used for `up`**, or services of a profile you left out are not stopped. **`down -v` deletes the database volume (`clinical-pgdata`) and with it every operator and hospital row.** `run --rm` jobs remove their own container; the secrets directory and `.env.clinical` are never touched by `down`.

For a one-off trial copy use another project name: `-p NAME`.

---

## 8. Not covered here

TLS and proxy configuration, backups and restore of the database and the secrets (a restore of a database taken after 0024 needs the role `clinical_platform` created `NOLOGIN` first, `CREATE ROLE clinical_platform NOLOGIN;`, because `python -m clinical.bootstrap` does not create it and a restore does not run the migration chain: `docs/review/DISASTER_RECOVERY_RUNBOOK.md` step 2 and `MIGRATION_0024_ROLLBACK_AND_DBA_NOTES.md` section 4; verified end to end on the final schema; the restore was later also run under Docker on PostgreSQL 15, 16 and 17, section 10.3), log retention, resource sizing, and the hospital's own approvals: `docs/CLINICAL_DEPLOYMENT.md` and the `docs/review/HOSPITAL_*_CHECKLIST.md` documents. Those checklists do not yet mention migration 0024 or the platform plane (the packaging hashes, the B4 package and the assessment tables are regenerated at the final freeze).

---

## 9. Building the image behind a TLS-intercepting proxy, and on a daemon with no default bridge

Both were needed to run this stack in the environment that produced the validation record in section 0; neither is needed on an ordinary host. **Never edit `clinical/Dockerfile.slim` for this, and never disable certificate verification.**

* **Proxy CA for `pip`.** The `deps` stage runs `pip install` against PyPI; behind a proxy that re-signs TLS it fails with `CERTIFICATE_VERIFY_FAILED`. Build from a **scratch copy** of the Dockerfile in which the two `pip install` lines mount the proxy's CA bundle for that one command (a bind mount from a named build context, so the CA is **not copied into any image layer**):

  ```bash
  cp clinical/Dockerfile.slim /scratch/Dockerfile.slim && cp clinical/Dockerfile.slim.dockerignore /scratch/Dockerfile.slim.dockerignore
  sed -i 's|^RUN python -m venv /opt/venv|RUN --mount=type=bind,from=ca,target=/ca export PIP_CERT=/ca/ca-bundle.crt \&\& python -m venv /opt/venv|' /scratch/Dockerfile.slim
  docker build --network host --build-context ca=/root/.ccr -f /scratch/Dockerfile.slim --target runtime -t geper-clinical:slim .
  ```

  (`/root/.ccr` held `ca-bundle.crt` in the environment of the record; use your proxy's bundle.) The Docker daemon's `--network host` was needed there because the daemon ran with `--bridge=none --iptables=false`, which makes the default `RUN` network fail with `network bridge not found`. The BuildKit allow-list `clinical/Dockerfile.slim.dockerignore` applies to a scratch Dockerfile only when it sits **beside** a copy named `<Dockerfile>.dockerignore`, as above. The diff of the scratch copy against the shipped file is two lines (the two `pip install` RUN lines): `scratchpad/verify2/wp6b_evidence/Dockerfile_scratch_diff.txt`.
* **Compose networks on a daemon with `--bridge=none`.** User-defined bridge networks (`db`, `app`) worked, including `internal: true` and the loopback publishing through `docker-proxy`; the daemon logs `IPv4 forwarding is disabled. Networking will not work` for each container, which affects only traffic leaving the host (nothing in the validation needed any).
* **Everything in `scripts/compose_validation/validate_onboarding_compose.sh`** takes the image as an argument and builds nothing.

---

## 10. Later runs (2026-11-30, closing package): PostgreSQL 15 and 17, restore, worker drill, rollout order, and these commands as written

Same environment as section 0 (Docker 29.10.0, Compose v5.7.1, a daemon without a default bridge, the scratch Dockerfile of section 9), image built from `35b0c31`. Synthetic data only; engineering evidence, not an assessment. Detail and the compatibility statement: `MIGRATION_0024_ROLLBACK_AND_DBA_NOTES.md` section 10.

### 10.1 The bundled database image is configurable: PostgreSQL 15 and 17 pass the same validation

`CLINICAL_POSTGRES_IMAGE` replaces the database image of `clinical-db` (the scripts need no edit: export it before running `validate_onboarding_compose.sh`, which passes the environment to Compose). Run from empty volumes with the scripts unmodified:

| Image | Server | `validate_onboarding_compose.sh` |
|---|---|---|
| `postgres:15@sha256:868b5ee219026c0f34c99d696d4494ccb3705cf1a18bed1e0b9de64d9c011ccd` | 15.20 | 394 PASS, 0 FAIL (95 + 299, 1,262 requests) |
| `postgres:16@sha256:f1c3376c26f2609ab9f29f71f824103fe2fcd8ee0346485cb6122a4f93df6f94` (shipped default) | 16.15 | 394 PASS, 0 FAIL (final-tree run of section 0) |
| `postgres:17@sha256:97fb53376be3e4fb1a8a61421daa69dcc3bf2fa39bda3259f5245f9a455af1a9` | 17.12 | 394 PASS, 0 FAIL (95 + 299, 1,262 requests) |

To use another major, set `CLINICAL_POSTGRES_IMAGE` in `.env.clinical` (pin it by digest as the default is) and start from a **new** volume: a data directory of one major does not start under another (use the dump and restore of `docs/CLINICAL_DEPLOYMENT.md`, never a volume copy across majors).

### 10.2 Rollout order (the short form)

Migrate first, then the new application: `clinical-init` on its own (section 4.3), `--verify` OK, then `up -d --no-deps clinical-api` (and the platform service). The new application started against a database still at 0023 **starts but stays not ready**: `/healthz` 200, `/readyz` 503 `schema_migrations_pending` ("migration(s) 24 have not been applied"), `clinical-provision` refuses. An application older than the schema is **not** a supported steady state, and no 0023-level application image can be built from this repository to test it (the previous commit is a pre-tenant-isolation application at migration 0011; it is unusable from migration 0013 on). Rolling the application image back across 0024 is therefore **unverified**; see the notes document, section 10.3.

### 10.3 Backup and restore under Docker

A dump of a seeded 0024 stack on PostgreSQL 15, 16 and 17 restored into a fresh PostgreSQL of the same major and into a newer one (15 to 16, 16 to 17, 15 to 17) by the documented sequence (roles by `clinical.bootstrap`, `CREATE ROLE clinical_platform NOLOGIN;`, `pg_restore --create --exit-on-error`, `clinical.migrate --verify` OK): row counts, per-table checksums, 132 policies, grants and the ledger equal. An older `pg_restore` refuses a newer archive (`unsupported version (1.15|1.16) in file header`, exit 1). Any non-zero exit of `pg_restore`, including 139 (a corrupted archive can crash it), is a failed restore. Tables in `MIGRATION_0024_ROLLBACK_AND_DBA_NOTES.md` section 10.5 and `docs/review/STORAGE_BACKUP_COMPATIBILITY_VERIFICATION.md` section 8.

### 10.4 The worker path (register ONB-59)

`docker-compose.yml` (genomic toolbox) and `docker-compose.processing.yml` (API, submission worker, retry worker) render with `docker compose config -q` (the processing file needs `GEPER_VCF_HOST_DIR`, `GEPER_API_KEYS` and `GEPER_CORS_ORIGINS`; without them it refuses, by design). The 4 GB processing image was **not** built. A worker process was run from a thin image (the clinical slim image plus `psutil` 7.2.2, the repository mounted read-only) holding **only** the `clinical_worker` DSN as a file secret, against the Compose stack's database, with the test-only stand-in engine (`GEPER_ALLOW_STANDIN_ENGINE=1`; **it is not the genomic pipeline**): 26 checks passed (connected as `clinical_worker`, not superuser, no `BYPASSRLS`; an unbound transaction sees zero rows; bound to organisation A it sees only A's patient, order, sample and consent rows and not B's by primary key; binding one job key to a second organisation is refused (42501); an INSERT of a B row and an UPDATE of a B row are refused or touch 0 rows; INSERT on `organisations`, SELECT of `users.password_hash`, SELECT of `platform_operators` and DELETE on `audit_log` are refused; the real `python -m api.submission_worker` claimed a queued submission for A, ran the engine child and recorded sequencing run, VCF, interpretation and draft report for A only; a submission that named B's order and sample under A was refused (`Order ... not found in this submission's organisation`) and no row for B was written; the worker log held no DSN). **Not shown**: the real engine and models, the real processing image, the API-to-queue hand-off over HTTP, the retry worker, resource limits.

### 10.5 Commands in sections 3, 4, 7 and PLATFORM_OPERATOR_GUIDE.md run as written

Run on a scratch project (`-p geper-onb-wc-doc`, an `--env-file` outside the checkout, `--no-build --pull never` in place of `--build` because the sandbox's proxy needs section 9): `scripts/clinical-secrets.sh` (create, `--check`), `key_custody split --generate` and `verify`, `up -d` with `--profile with-db`, `/readyz` on both ports (`{"status":"ready","database":"ok","schema":"ok"}`), `ps`, `--profile platform up -d`, the two-custodian bootstrap job **without** any `--profile` flag (as section 4.2 writes it: naming the service is enough) and with `--profile platform --profile ops` (the operator guide's form), the third attempt (exit 3, "the bootstrap is closed"), the section 4.3 staged commands (`--status`, `--preflight`, bare `clinical-init`, `up -d --no-deps` of both services), the recovery job's default `--help`, without `--yes` (exit 2) and with `--yes` and both attestations (a new code, valid 24 hours), the operator guide's `activate/begin` and `activate/complete` `curl` commands (204 and the `__Host-platform_session` cookie), registering a hospital (201, `status: pending`), inviting its initial administrator (201, token returned once), the platform audit query, the break-glass `clinical-provision` command (`org_id=...`, exit 0), `stop clinical-platform` and `down` (volume kept). **Every command worked as written; no document text was wrong.** `docker compose config -q` was run for every profile combination (none, `with-db`, `platform`, `ops`, `test`, `with-db`+`platform`, `with-db`+`platform`+`ops`, all four, `--profile '*'`) and with `--env-file .env.clinical.example`: exit 0 each. One observation: a `docker compose run ... | head` (a pipe the commands do not use) left a never-started container in state `Created` behind; run the one-shot jobs without a pipe, as written.
