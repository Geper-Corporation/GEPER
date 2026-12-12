# 35. Login throttling shared across workers (BE-008)

**Status: engineering only.** This limits how fast one source can try to sign in. It is not an assessment against any rule or standard, it has not been run against a production database, and the values below are defaults a hospital's security owner should review.

## What was wrong

Every attempt limit lived in one process. Two uvicorn workers were two counters, N replicas multiplied each limit by N, and a restart cleared them. A test for the operator plane also failed in large runs because the counters leaked from one test to the next.

## What it does now

Two layers, in order:

1. **In-process counter** (unchanged, same limit). It refuses a flood from one source without a database call, so an unauthenticated caller cannot turn the throttle into database load.
2. **Shared counter in PostgreSQL** (migration 0032: table `rate_limit_windows`, function `rate_limit_hit`). One atomic statement. The database clock picks the window, the row lock decides who gets the last slot, and a refused attempt is not counted, so hammering a refused source does not extend its wait. The refusal's `Retry-After` is the real time to the end of the window.

Scopes: tenant `login`, `activation`, operator `platform_login` (all keyed by source address as before, including the trusted-proxy rules), and `password` (keyed by account). Each has its own window.

The per-account lockout (5 failures, 30 minutes) is unchanged and sits behind this.

## Settings (all optional)

| Variable | Default | Meaning |
|---|---|---|
| `CLINICAL_LOGIN_MAX_ATTEMPTS_PER_WINDOW`, `CLINICAL_LOGIN_WINDOW_SECONDS` | 10, 60 | Existing limits for login and activation |
| `CLINICAL_PLATFORM_LOGIN_*`, `CLINICAL_PASSWORD_*` | 10, 60 | Existing limits for the operator service and password routes |
| `CLINICAL_THROTTLE_BACKEND` | `auto` | `auto`: the database in the bound production mode, in-process under `CLINICAL_TENANT_MODE=legacy` (test suite only). `database`, `memory` (the old per-worker behaviour) |
| `CLINICAL_THROTTLE_ON_STORE_FAILURE` | `local` | `local`: fall back to the in-process limit. `deny`: answer 429 until the store is back |
| `CLINICAL_THROTTLE_RETRY_SECONDS` | 5 | How long a worker leaves a failed store alone before trying again |

An unreadable value refuses to start the service, naming the variable.

## Failure behaviour (a decision, open to change)

If the shared store cannot be reached, is missing the migration, or the role lacks the grant, the worker keeps the in-process limit, logs one warning per outage (class of error only, never a connection string or a key) and tries again after the retry interval. It does **not** fail closed by default: login needs the same database, so what this mostly covers is a degraded database, and refusing every sign-in because an auxiliary counter failed would let that counter take the clinicians' access down. An operator who prefers the opposite sets `deny`. This default is a choice for the owner to confirm.

## Privacy

Only a SHA-256 of `scope|key` is stored, with a count and a window time; rows live at most two windows and the function deletes expired rows. A hashed IPv4 address can be recovered by enumeration, so treat this as pseudonymised, not anonymous. Whether that needs mention in the privacy notice is for counsel.

## Limits that remain

- A fixed window admits up to twice the limit across a boundary.
- Behind a reverse proxy without `CLINICAL_TRUSTED_PROXIES`, the key is the proxy's address (a global cap), as before.
- IPv6 is keyed per address, not per prefix.
- It limits attempts. It does not detect distributed guessing across many addresses, and it is not a CAPTCHA.
- The service must be migrated to 0032 before the shared layer works; until then each worker logs the fallback and keeps its own limit.

## Evidence

`clinical/tests/test_be008_shared_throttle.py`: concurrent callers admit exactly the limit; four real worker processes admit the limit in total (and 4x on the in-process backend as a negative control); role privileges; failure, cool-down, recovery and `deny`; and the real login route in bound mode answering 429 from the shared counter while this worker's own counter is empty. The suite now clears every throttle before and after each test, which removes the order dependency in `test_onb_platform_separation`.
