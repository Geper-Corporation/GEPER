# BE-015 — Database credentials no longer sit in the process environment

## Finding
`clinical/docker-entrypoint.sh` read each `NAME_FILE`, `export`ed the content as `NAME`, and exec'd the service. A database DSN (which contains the password) was therefore in `/proc/<pid>/environ`, inherited by every child process and present in any environment dump.

## Change (contained)
* New `clinical/secret_files.py`: `read(NAME)` returns the plain variable, else the content of `NAME_FILE`; both set, or a missing / unreadable / empty / over-64-KiB / non-UTF-8 file is an error that names the variable and never the content.
* The service reads its DSNs through it (`tenancy.dsn_for`, `db_transport.configuration_problems`, `provision`), so a DSN that is only in a file is still checked for encrypted transport (sslmode=verify-full off-loopback).
* The entrypoint still validates (both set → exit 64; missing or empty → exit 66) but **does not export** `CLINICAL_DSN`, `CLINICAL_WEB_DSN`, `CLINICAL_AUTH_DSN`, `CLINICAL_WORKER_DSN`, `CLINICAL_PLATFORM_DSN`, `CLINICAL_FIRST_ADMIN_PASSWORD`; it leaves `NAME_FILE` (a path) in place.

## Evidence
`clinical/tests/test_be015_secret_files.py` (16): real entrypoint + child process: the child's environment has the path and never the password; service code in that child still gets the DSN; refusals preserved; no runtime module reads a service DSN straight from `os.environ`. Negative control (export restored) fails 2. Neighbouring suites (transport, provision, compose/secrets, tenancy census) 197 passed.

## Not done (said plainly)
* One-shot operator commands (bootstrap, migrate, maintenance, kms_reencrypt, platform_bootstrap, preflight) still receive `CLINICAL_BOOTSTRAP_DSN` and the role passwords from the environment, as before; they run and exit. Moving them is the same change, left for review.
* The DSN is still a Python string inside the running process; this removes the environment copy, not the in-memory one.
* Deployment manifests: no change here; they already supply `*_FILE` paths.
