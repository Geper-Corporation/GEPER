# BE-017 — A repeatable load test

`scripts/loadtest/clinical_load.py` (standard library only) sends synthetic requests to a running clinical API and reports latency, status codes and errors, then checks the targets **you** set. It carries no patient data and creates nothing.

## What it is, and what it is not

It is a repeatable measuring tool. It is **not** a capacity claim. The numbers below come from one scratch machine with a scratch database and say nothing about hospital-scale load. Capacity needs a production-like environment and an agreed target, both the owner's to provide.

## Scenarios

| name | request | note |
|---|---|---|
| `health` | `GET /healthz` | no database |
| `ready` | `GET /readyz` | one database round trip |
| `failed_login` | `POST /auth/login`, made-up e-mail, wrong password | 401 and 429 are the expected answers; 429 is the login throttle working |
| `reads` | `GET` each `--read-path` | needs `--cookie-file` (a session cookie you minted for a test account; it is sent, never printed). Off by default |

## Targets and exit codes

`--max-p95-ms` (per scenario), `--max-5xx` (default 0), `--max-error-rate` (default 0.0). An answer outside a scenario's expected set, or no answer, is an error; any 5xx or no-answer counts as a server error. Exit 0 targets met, 1 a target missed, 2 usage error or the target unreachable (a dead target is never a pass).

## Safety

Non-loopback base URLs are refused unless `--allow-remote` is passed, which is for a system that is yours to load. It is not a stress tool for anyone else's system.

## Running it locally

1. Create a scratch database, load `clinical/schema.sql`, create the roles the test helper `clinical.tests.migration_db` creates.
2. Generate TOTP key shares with `clinical.key_custody.split` into two files (chmod 600) and set `CLINICAL_TOTP_KEY_SHARE_A_FILE` / `_B_FILE`. Without them `/readyz` answers 503 `totp_key_custody_misconfigured`, and the tool reports that as server errors.
3. `CLINICAL_TENANT_MODE=legacy CLINICAL_DSN=... python -m uvicorn clinical.app:app --port 8765`
4. `python scripts/loadtest/clinical_load.py --base-url http://127.0.0.1:8765 --duration 15 --concurrency 16 --max-p95-ms 500`

## One recorded local run (scratch machine, 15 s, concurrency 16, target p95 ≤ 500 ms)

| scenario | requests | p95 | statuses |
|---|---|---|---|
| health | 3,976 (264.9/s) | 16.3 ms | 200 |
| ready | 3,968 | 37.4 ms | 200 |
| failed_login | 3,891 | 26.6 ms | 401 ×10, 429 ×3,881 |

All targets met. `failed_login` shows the throttle absorbing nearly all wrong-password attempts; the 2.5 s maximum was one outlier. An earlier run against a server missing the TOTP shares was correctly flagged as failing.

## Not done

Authenticated read load against real clinical data volumes, write load, a production-like environment, an agreed target. Owner decisions.

## Tests

`clinical/tests/test_be017_load_tool.py` (12): report arithmetic, target evaluation and exit codes, remote refusal, dead target = usage error, cookie never printed.
