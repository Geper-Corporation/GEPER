# Environment variables and secrets of the clinical stack (including the platform plane)

Derived by reading the code and `docker-compose.clinical.yml` on the branch `c3-ps1-assembly-identity` (uncommitted tree) at the time of writing; `file:line` is where the value is read or declared and will drift as the files change (re-find by the quoted
symbol). **Nothing here is a setting that has been approved by a hospital or assessed independently**; "default" means the default in the code or the Compose file, not a recommendation.

Scope: the clinical Python package (`clinical/`), its three Compose files' clinical services (`docker-compose.clinical.yml`), `scripts/clinical-secrets.sh`, `.env.clinical.example` and `clinical/docker-entrypoint.sh`. The genomic pipeline toolbox (`docker-compose.yml`) and the processing stack
(`docker-compose.processing.yml`: `GEPER_*` variables, `BIJ_AI_CLI_PATH`, `EXCEPTION_RETRY_POLL_INTERVAL`) have their own variables and are out of scope except where they use a clinical secret.

**How secrets reach the code.** Secrets are files (Compose `secrets:`, mounted under `/run/secrets/`). The clinical code reads **environment variables**; `clinical/docker-entrypoint.sh` turns `NAME_FILE=<path>` into `NAME=<contents>` for exactly the names in its list
(`clinical/docker-entrypoint.sh:29-43`), refuses `NAME` and `NAME_FILE` both set (exit 64) and an unreadable or empty file (exit 66), never prints a value, and `exec`s the command. The two TOTP key shares are **not** turned into variables: the variables hold their **paths** and the service reads the files itself.

---

## 1. Secret files (`./secrets/`, or `$CLINICAL_SECRETS_DIR`)

`scripts/clinical-secrets.sh` creates 14 of them (mode 600, directory 700, never overwrites, never prints, refuses a directory git would track: `scripts/clinical-secrets.sh:60-100,269-298`). `--check` verifies all 14 and the two key shares. The two key shares are made by two custodians, not by the script.

| File | Content | Created by | Mounted into | Becomes (entrypoint) | Notes |
|---|---|---|---|---|---|
| `postgres_password` | 48 hex characters | script | `clinical-db` | `POSTGRES_PASSWORD_FILE` read by the postgres image | bundled database superuser; unused with an external database |
| `clinical_bootstrap_dsn` | `postgresql://postgres:<pw>@clinical-db:5432/clinical` | script (derived from `postgres_password`) | `clinical-init`, and `clinical-platform-recovery` (the break-glass one-shot job, profile `ops`) | `CLINICAL_BOOTSTRAP_DSN` | administrative DSN: roles, migrations; for the recovery job it is the ONLY secret it holds. For an external database replace it before the first `up`. Never mounted into an API, the platform service or the routine `clinical-platform-bootstrap` job |
| `clinical_app_password` / `clinical_retention_password` | 48 hex | script | `clinical-init` | `CLINICAL_APP_PASSWORD` / `CLINICAL_RETENTION_PASSWORD` (required by `bootstrap.py:333-334`) | legacy roles' passwords |
| `clinical_web_password`, `clinical_worker_password`, `clinical_auth_password` | 48 hex each | script | `clinical-init` | `CLINICAL_WEB_PASSWORD`, `CLINICAL_WORKER_PASSWORD`, `CLINICAL_AUTH_PASSWORD` | all three or none (`bootstrap.py:99-103,336-345`) |
| **`clinical_platform_password`** | 48 hex | script (`--no-platform` skips it) | **`clinical-platform-init` only** (profile `platform`; `docker-compose.clinical.yml`). `clinical-init` no longer receives it | **`CLINICAL_PLATFORM_PASSWORD`** (optional in the code: `bootstrap.py:338`) | gives the role `clinical_platform` LOGIN and this password (`bootstrap.py:179`) **when the platform profile is started**. Without that profile no container reads this file and the role stays NOLOGIN (changed by WP6b; verified in the Docker run, checks `N8`, `N11`). |
| `clinical_dsn` | `postgresql://clinical_app:<pw>@...` | script | `clinical-provision` | `CLINICAL_DSN` | break-glass provisioning only (INSERT-only role) |
| `clinical_web_dsn` / `clinical_auth_dsn` | `postgresql://clinical_web:` / `clinical_auth:` | script | `clinical-api` | `CLINICAL_WEB_DSN` / `CLINICAL_AUTH_DSN` | the API holds no shared DSN |
| `clinical_worker_dsn` | `postgresql://clinical_worker:` | script | **no service of `docker-compose.clinical.yml`**; the two workers of `docker-compose.processing.yml` | `CLINICAL_WORKER_DSN` | declared in the Compose secrets list but not mounted by any clinical service |
| **`clinical_platform_dsn`** | `postgresql://clinical_platform:<pw>@clinical-db:5432/clinical` | script (derived from `clinical_platform_password`) | `clinical-platform`, `clinical-platform-bootstrap` | **`CLINICAL_PLATFORM_DSN`** | the only credential of the platform service. For an external database replace the host/name (`--db-host`, `--db-name`) |
| `clinical_first_admin_password` | 48 hex | script | `clinical-provision` | `CLINICAL_FIRST_ADMIN_PASSWORD` | the break-glass first administrator's password; **delete after use** |
| `clinical_totp_key_share_a` / `_b` | `GEPER-KEY-SHARE v1` files | **two custodians**: `python -m clinical.key_custody split --generate --share-a A --share-b B` | `clinical-api` **and `clinical-platform`** | the variables `CLINICAL_TOTP_KEY_SHARE_A_FILE` / `..._B_FILE` hold the **paths** | operators' authenticator secrets are encrypted under the same key as staff's (D-09). Neither share nor key is ever printed |

**Rotation.**

* The script **never overwrites**: to rotate, delete the file(s) and run it again. A DSN is derived from its password file at creation: **delete the password file and its DSN file together**, otherwise a kept DSN still carries the old password. (`--check` reports a DSN that does not contain its password as a *note*, not a failure, because that is expected with an external database.)
* A role password: after re-creating the files, the next `up` re-runs `clinical-init`, whose `bootstrap` step issues `ALTER ROLE ... PASSWORD` for an existing role (`bootstrap.py:191-198`). Services read their DSN from the environment at start: recreate `clinical-api` / `clinical-platform`.
* `clinical_platform_password` / `clinical_platform_dsn` are rotated exactly so; the platform service reads `CLINICAL_PLATFORM_DSN` per request from its process environment (`clinical/tenancy.py:67`), so it needs a restart to see a new value.
* The key shares: both custodians together, `python -m clinical.key_custody rotate --share-a A --share-b B --out-a A2 --out-b B2` (new key first, old keys kept); replace the mounted files in both services and restart both (`docs/CLINICAL_DEPLOYMENT.md`, "Multi-factor authentication key: two custodians"). **There is no tool that re-encrypts stored secrets** (staff's and operators'): keep the old keys until every user and operator has re-enrolled. The service re-reads the files when they change (`clinical/key_custody.py:207-233`), but the documented procedure restarts.
* **Platform operator passwords and authenticator secrets are not environment secrets**: they live in the database (bcrypt hash; Fernet-encrypted secret). The activation codes, invitation tokens and session cookies are runtime values shown once.

**Back-up.** Back these files up somewhere other than the machine (`docs/CLINICAL_DEPLOYMENT.md`). Losing both copies of either key share locks every enrolled user and operator out of their second factor.

---

## 2. Platform-plane variables (service `clinical-platform`, profile `platform`; job `clinical-platform-bootstrap`, profile `ops`)

| Variable | Read at | Default | Secret? | Set by | Meaning / notes |
|---|---|---|---|---|---|
| `CLINICAL_PLATFORM_DSN` | `clinical/tenancy.py:41` (map), `:67` (`dsn_for('platform')`); consumers `platform_endpoints.py:438`, `platform_app.py` (`readyz`), `platform_bootstrap.py` | none; the app answers the generic 401 and `/readyz` says `dsn_not_configured` | **yes** (a DSN with a password) | file secret `clinical_platform_dsn` via `CLINICAL_PLATFORM_DSN_FILE` (`docker-compose.clinical.yml:313,354`) | the role `clinical_platform`. **Never falls back** to `CLINICAL_DSN`, whatever `CLINICAL_TENANT_MODE` says (`tenancy.py:56-61`). The tenant processes never read it |
| `CLINICAL_PLATFORM_PASSWORD` | `clinical/bootstrap.py:98` (name), `:338` (read) | unset = the role stays NOLOGIN | **yes** | file secret via `CLINICAL_PLATFORM_PASSWORD_FILE` on **`clinical-platform-init`** (profile `platform` only; no longer on `clinical-init`) | LOGIN password for `clinical_platform`; not part of the all-or-none set of three bound roles |
| `CLINICAL_PLATFORM_PORT` | `docker-compose.clinical.yml:326` | `8001` | no | `.env.clinical` | **host** port, bound to `127.0.0.1` only; the container listens on 8001 |
| `CLINICAL_PLATFORM_MEM_LIMIT` | `docker-compose.clinical.yml:307-308` | `512m` | no | `.env.clinical` | memory and swap, equal |
| `CLINICAL_PLATFORM_CPUS` | `docker-compose.clinical.yml:309` | `0.5` | no | `.env.clinical` | Docker refuses a value above the host's CPU count |
| `CLINICAL_PLATFORM_FORWARDED_ALLOW_IPS` | `docker-compose.clinical.yml:316` -> `FORWARDED_ALLOW_IPS` | `127.0.0.1` | no | `.env.clinical` | uvicorn's own list of addresses whose `X-Forwarded-*` it believes. The platform proxy's **explicit** address; never `*` |
| `CLINICAL_PLATFORM_TRUSTED_PROXIES` | `docker-compose.clinical.yml:317` -> `CLINICAL_TRUSTED_PROXIES`; read by `trusted_proxies.py:76` and `auth_endpoints.py:319` | empty (nothing trusted) | no | `.env.clinical` | the application's own trust list for `X-Forwarded-For`; a malformed entry, `*` or a `/0` network **refuses to start** the service and fails `/readyz` as `trusted_proxies_invalid` (`platform_app.py:47`) |
| `CLINICAL_ALLOWED_ORIGINS` | `clinical/origin_guard.py` | empty | no | `.env.clinical` | ONB-64: extra exact origins the tenant API's Origin check accepts (needed only behind a Host-rewriting proxy); can only **add**; never `*` |
| `CLINICAL_PLATFORM_ALLOWED_ORIGINS` | `clinical/platform_endpoints.py:64,359` | empty | no | `.env.clinical` (`docker-compose.clinical.yml:320`) | extra exact origins accepted by the Origin check; can only **add** |
| `CLINICAL_PLATFORM_MAX_CONNECTIONS` | `clinical/platform_endpoints.py:65,410` | `16` | no | not wired in Compose; set in the service environment | concurrent database connections per process; a non-positive or non-integer value refuses to start (naming the variable) |
| `CLINICAL_PLATFORM_LOGIN_MAX_ATTEMPTS_PER_WINDOW` / `_WINDOW_SECONDS` / `_MAX_TRACKED_SOURCES` | `clinical/platform_endpoints.py:385-387` | `10` / `60` / `4096` | no | not wired in Compose | per-source throttle of login and the two activate routes, per process; invalid value refuses to start |
| `CLINICAL_TOTP_KEY_SHARE_A_FILE` / `_B_FILE` | `clinical/key_custody.py:52-53,203`; entrypoint `docker-compose.clinical.yml:314-315` | none: the service refuses to start with one share and fails `/readyz` (`totp_key_custody_misconfigured`) without both | paths, not secrets | compose, fixed to `/run/secrets/clinical_totp_key_share_a` and `..._b` | same two files as the API |
| `CLINICAL_ENABLE_DOCS` | `clinical/platform_app.py:39-40` | off | no | not wired in Compose | `1`/`true`/`yes` serves `/docs`, `/redoc`, `/openapi.json`; read once at import |
| `CLINICAL_READYZ_CACHE_SECONDS` | `clinical/platform_app.py:41,84` | `5` (0 to 300; 0 = no cache) | no | not wired | readiness answer remembered per process; invalid value raises |
| `CLINICAL_READYZ_MINIMAL` | `clinical/platform_app.py:43,130` | off | no | not wired | `1`/`true`/`yes`: a 503 body is only `{"status":"not_ready"}` |

**Constants that are deliberately NOT variables** (no switch weakens them): operator session absolute lifetime 8 hours and idle 15 minutes (`clinical/platform_access.py:86-87`), activation code lifetime 24 hours (`:89`), invitation default 72 hours and maximum 14 days (`:91-92`), 5 failed attempts then a 30-minute lock
(`clinical/data_access.py:67-68`), 8 backup codes (`:71`), the 15-minute activation ticket (`:569`), and the mandatory second factor. There is no environment variable that turns the operator second factor off.

---

## 3. Variables shared with the tenant API (read by both apps where marked)

| Variable | Read at | Default | Secret? | Set by | Meaning |
|---|---|---|---|---|---|
| `CLINICAL_WEB_DSN` | `tenancy.py:38,67` | none (the app refuses; `/readyz` names it) | yes | file secret `clinical_web_dsn` (`docker-compose.clinical.yml:195`) | request role `clinical_web` |
| `CLINICAL_AUTH_DSN` | `tenancy.py:40,67`; `app.py:465` | none | yes | file secret `clinical_auth_dsn` (`:196`) | login routes only: `clinical_auth` |
| `CLINICAL_WORKER_DSN` | `tenancy.py:39,67` | none | yes | file secret, `docker-compose.processing.yml` only | background workers |
| `CLINICAL_DSN` | `tenancy.py:31,66` (only when `CLINICAL_TENANT_MODE=legacy`); `provision.py:54,174`; `app.py:87`; `endpoints.py:131` | none | yes | file secret `clinical_dsn` on `clinical-provision` only | break-glass provisioning (`clinical_app`). **Not set on the API.** |
| `CLINICAL_TENANT_MODE` | `tenancy.py:30,53` | `bound` | no | **never set it** | `legacy` is for the test suite; after migration 0023 it fails by itself |
| `CLINICAL_BOOTSTRAP_DSN` | `bootstrap.py:97,327`; `migrate.py:1498,1709`; `maintenance.py:51,249`; `migration_preflight.py:361`; **`platform_bootstrap.py` (`ADMIN_DSN_ENV`, read only by the break-glass `reissue-code`, WP10)** | none (refuses) | **yes** | file secret `clinical_bootstrap_dsn` on `clinical-init` and on the Compose job `clinical-platform-recovery` (exercised under Docker, 57 PASS, 0 FAIL); a DBA exports it for `migrate --preflight` / `--migrate`, `maintenance`, and for the break-glass recovery of a lapsed bootstrap code (`PLATFORM_OPERATOR_GUIDE.md` section 4.4). **The `clinical-platform-bootstrap` job does NOT hold it** (pinned by `test_onb_platform_compose.py` and `test_onb_platform_bootstrap_recovery.py`); the recovery runs in the separate job `clinical-platform-recovery` or on a host that does | administrative DSN. No new variable was added by WP10 |
| `CLINICAL_TOTP_KEY_SHARE_A_FILE` / `_B_FILE` | `key_custody.py:52-53` | none | paths | compose (API, platform) | see section 2 |
| `CLINICAL_TOTP_SECRET_KEYS`, `CLINICAL_TOTP_SECRET_KEYS_FILE` | `data_access.py:1346,1446`; `key_custody.py:251` | **refused**: the entrypoint exits 64; the service fails | (was secret) | never set | the old single-key form is no longer accepted |
| `CLINICAL_TRUSTED_PROXIES` | `trusted_proxies.py:31,76`; `auth_endpoints.py:294,319` | empty | no | compose from `CLINICAL_TRUSTED_PROXIES` (API, `docker-compose.clinical.yml:207`) or `CLINICAL_PLATFORM_TRUSTED_PROXIES` (platform, `:317`) | see section 2 |
| `FORWARDED_ALLOW_IPS` | uvicorn; validated by `trusted_proxies.py:32` | `127.0.0.1` | no | compose from `CLINICAL_FORWARDED_ALLOW_IPS` (API, `:203`) / `CLINICAL_PLATFORM_FORWARDED_ALLOW_IPS` (platform, `:316`) | `*` or a `/0` network is refused at start-up |
| `CLINICAL_ENABLE_DOCS` | `app.py:169-170` | off | no | not wired | the tenant app's equivalent of the platform's switch |
| `CLINICAL_READYZ_CACHE_SECONDS`, `CLINICAL_READYZ_MINIMAL` | `app.py:105,109,113,126` | `5`, off | no | not wired | the tenant app's equivalents |
| `CLINICAL_LOGIN_MAX_ATTEMPTS_PER_WINDOW`, `_WINDOW_SECONDS`, `_MAX_TRACKED_SOURCES` | `auth_endpoints.py:288-290`, `:746-748` | `10`, `60`, `4096` | no | not wired | tenant login throttle, per process |
| `CLINICAL_PASSWORD_MAX_ATTEMPTS_PER_WINDOW`, `_WINDOW_SECONDS`, `CLINICAL_PASSWORD_MAX_TRACKED_ACCOUNTS` | `credential_endpoints.py:82-84` | `10`, `60`, `4096` | no | not wired | password-change throttle |
| `CLINICAL_MAX_WEB_CONNECTIONS`, `CLINICAL_MAX_AUTH_CONNECTIONS`, `CLINICAL_CONNECTION_WAIT_SECONDS` | `endpoints.py:178-180,228-243` | `32`, `16`, `2.0` s (0 to 30) | no | not wired | per-process connection gates of the tenant app |
| `CLINICAL_FIRST_ADMIN_PASSWORD` | `provision.py:55,97` | none; interactive prompt if a terminal | **yes** | file secret `clinical_first_admin_password` | break-glass provisioning |
| `CLINICAL_RETENTION_POLICY_MIN_DAYS`, `_MAX_DAYS` | `data_access.py:175-176` | `1`, `36500` | no | not wired | bounds for an organisation's retention policy; an invalid value falls back to the default |
| `CLINICAL_RETENTION_POLICY_FLOOR_DAYS`, `_FLOOR_MINOR_DAYS` | `data_access.py` (`resolve_retention_floors`) | `1825`, `3650` | no | not wired | ONB-53: the clinical floor of `PUT /admin/organisation/retention-policy` (adult, minor). ENGINEERING DEFAULT pending Clinical's range (`ONB53_RETENTION_POLICY_ROUTES.md`). Unlike the bounds above, an invalid value (not a whole number, below the DAO minimum, above the maximum, minor below adult) REFUSES TO START the service |
| `CLINICAL_CALLSET_MAX_BYTES`, `CLINICAL_CALLSET_MAX_RECORDS`, `CLINICAL_CALLSET_CACHE_RECORDS` | `data_access.py:7973,7976,8100` | code defaults | no | not wired | call-set limits; a non-number warns and uses the default |
| `GEPER_UPDATE_STATUS_FILE` | `update_status.py` (`read_update_status`) | unset | no | not wired | ONB-91: the path of the offline update tool's `status.json` that `GET /admin/system/update-status` shows (mount the update folder read-only); unset means `not_configured` |
| `CLINICAL_ENABLE_PATIENT_GENOME` | `genome_endpoints.py:87,98` | off | no | not wired | `1`/`true`/`yes` mounts the patient genome routes |
| `CLINICAL_REPORT_PLATFORM_SAMPLE_ID` | `data_access.py:16538,16542`; `docker-compose.clinical.yml:219` | empty (OFF) | no | `.env.clinical`; leave OFF without the approval named in `docs/review/APPROVAL_TRACKER.md` | prints the platform sample id on the signed report |
| `CLINICAL_ARTIFACT_STORE`, `_S3_BUCKET`, `_S3_PREFIX`, `_S3_REGION`, `_LOCK_MODE`, `_STAGING_RETENTION_DAYS` | `artifact_store.py:363-368`; `docker-compose.clinical.yml:212-217` | empty; releases fail closed until set | no | `.env.clinical` | final-artefact store; the lock mode and the staging retention have **no default** (founder / Legal-Privacy decisions). Credentials are never put here |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | `artifact_store.py:396-397` | `testing` (test client only) | yes | the platform's role mechanism, not this stack | `AWS_ENDPOINT_URL`, `AWS_ENDPOINT_URL_S3` and `CLINICAL_ARTIFACT_S3_TEST_ENDPOINT_URL` are **refused** in production (`artifact_store.py:372-373`) |
| `GEPER_REPORT_ROOT` | `final_report.py:26,49` | the `geper` tree next to `clinical/` | no | image / deployment | location of the report renderer |

---

## 4. Compose and image variables (interpolation in `docker-compose.clinical.yml`; set in `.env.clinical`)

| Variable | Line | Default | Meaning |
|---|---|---|---|
| `CLINICAL_UID`, `CLINICAL_GID` | `:56` | `10001` / `10001` | the user every clinical container runs as. On a native Linux host set them to the owner of `./secrets` (`id -u`, `id -g`). **Never `0`.** |
| `CLINICAL_SECRETS_DIR` | `:488-521` | `./secrets` | where the secret files live; keep it outside the checkout for anything real. The test guard refuses a secret-named file inside the checkout it mounts |
| `CLINICAL_API_PORT` | `:226` | `8000` | host port of the tenant API, `127.0.0.1` only |
| `CLINICAL_PLATFORM_PORT` | `:326` | `8001` | host port of the platform service, `127.0.0.1` only |
| `CLINICAL_IMAGE`, `CLINICAL_TEST_IMAGE`, `CLINICAL_POSTGRES_IMAGE` | `:44,98,379,407,439` | `geper-clinical:slim`, `geper-clinical:slim-test`, `pgvector/pgvector:0.8.1-pg16@sha256:33198da2...` | images; the database image is pinned by digest (PostgreSQL 16 with pgvector, migration 0047) |
| `CLINICAL_DB_NAME` | `:100` | `clinical` | bundled database name (`POSTGRES_DB`) |
| `CLINICAL_DB_MEM_LIMIT`, `CLINICAL_DB_CPUS` | `:104-106` | `2g`, `1.0` | unmeasured starting points |
| `CLINICAL_API_MEM_LIMIT`, `CLINICAL_API_CPUS` | `:188-190` | `1g`, `1.0` | unmeasured starting points |
| `CLINICAL_PLATFORM_MEM_LIMIT`, `CLINICAL_PLATFORM_CPUS` | `:307-309` | `512m`, `0.5` | unmeasured starting points |
| `CLINICAL_FORWARDED_ALLOW_IPS`, `CLINICAL_TRUSTED_PROXIES` | `:203,207` | `127.0.0.1`, empty | the API's proxy settings (the platform has its own, section 2) |
| `CLINICAL_ARTIFACT_*`, `CLINICAL_REPORT_PLATFORM_SAMPLE_ID` | `:212-219` | empty | section 3 |
| `POSTGRES_PASSWORD_FILE`, `POSTGRES_DB` | `:100-101` | | postgres image; the file is the `postgres_password` secret |
| `POSTGRES_HOST_AUTH_METHOD=trust` | `:381` | | **test database only** (`clinical-test-db`, an in-memory throwaway on an internal network). Never for a real database |

---

## 5. Test-only variables (never set in a deployment)

| Variable | Read at | Meaning |
|---|---|---|
| `CLINICAL_TEST_DSN` | `clinical/tests/conftest.py:78` | a DSN of a **disposable** database the suite may drop and rebuild |
| `CLINICAL_TEST_DB_DISPOSABLE` | `docker-compose.clinical.yml:457`; tests | must be `1` for the suite to touch a database |
| `CLINICAL_REQUIRE_DB` | `clinical/tests/conftest.py:77` | any skip becomes a failure |
| `CLINICAL_TEST_BOUND_ROLES`, `CLINICAL_TEST_BOUND_ROLES_MFA` | `clinical/tests/bound_roles.py` and the harness docs | run the suite through the real bound roles |

---

## 6. Ports and profiles at a glance

| Item | Value |
|---|---|
| Tenant API | container 8000, published `127.0.0.1:${CLINICAL_API_PORT:-8000}` |
| Platform service | container 8001, published `127.0.0.1:${CLINICAL_PLATFORM_PORT:-8001}` (profile `platform`) |
| Database | no published port; network `db` is `internal: true` |
| Profiles | `with-db` (`clinical-db`), `ops` (`clinical-provision`, `clinical-platform-bootstrap`), `platform` (`clinical-platform`), `test` (`clinical-test-db`, `clinical-test-guard`, `clinical-test`); `clinical-init` and `clinical-api` have no profile |

See [COMPOSE_DEPLOYMENT_INSTRUCTIONS.md](COMPOSE_DEPLOYMENT_INSTRUCTIONS.md) for the commands.
