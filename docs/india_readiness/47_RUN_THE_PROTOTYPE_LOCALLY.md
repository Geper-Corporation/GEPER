# 47. Running the prototype locally (synthetic data only)

**This is for a demo or internal trial on one machine. It is not a deployment, not production, and not evidence of readiness for real patients.** Use made-up data only. The database here has no encryption in transit (`CLINICAL_DB_TLS=off`), the MFA key shares are test files, and no real key service is involved.

## What I ran, and what I did not
* **Verified by me (the "no Docker" route below):** a fresh database migrated 1 → 38 (no pending, no drift, a repeat applies nothing), the service started against it, `/readyz` answered `{"status":"ready","database":"ok","schema":"ok"}`, `/healthz` 200, and `python -m clinical.provision` created an organisation and a first administrator and printed a one-time enrolment code.
* **Not verified by me:** the administrator's first login and MFA enrolment through the API, any clinical workflow end to end by hand, and the Docker Compose route (no Docker daemon was available to me). The Compose quick start is documented in `docs/CLINICAL_DEPLOYMENT.md` ("Quick start"); follow that document if you prefer it.

## Route A: no Docker (what I ran)
Needs Python with the project's dependencies and a local PostgreSQL 16 that you can create databases in. Commands run from the repository root. Everything below is throwaway.

1. **Database and roles.** Create an empty database (say `proto`) and two roles it expects: `CREATE ROLE clinical_app; CREATE ROLE clinical_retention;`.
2. **Migrate.** With an owner connection, run the migration runner to the latest version (currently 0038): from Python, `from clinical import migrate; migrate.migrate(conn)`; or follow the operator procedure in `docs/CLINICAL_DEPLOYMENT.md`. Confirm: no pending migration, no drift.
3. **MFA key shares (test only).** `python -m clinical.key_custody split --generate --share-a shares/a --share-b shares/b` (files are mode 0600; nothing prints key material). In a real deployment two different people hold these; here one person holds both because it is a demo.
4. **Start the service.**
   ```bash
   export CLINICAL_TENANT_MODE=legacy                       # single-role local mode
   export CLINICAL_DSN='postgresql://<owner>:<pw>@127.0.0.1:<port>/proto'
   export CLINICAL_DB_TLS=off                               # local only; reported as OFF, never a pass
   export CLINICAL_TOTP_KEY_SHARE_A_FILE=shares/a CLINICAL_TOTP_KEY_SHARE_B_FILE=shares/b
   python -m uvicorn clinical.app:app --port 8766
   ```
   Allow a few seconds to start, then `curl http://127.0.0.1:8766/readyz` should say `ready`. If it says not ready it names the reason (for example the key shares).
5. **First administrator.**
   ```bash
   CLINICAL_FIRST_ADMIN_PASSWORD='<a made-up password, 12+ characters>' \
   python -m clinical.provision --org-name "Prototype Org (synthetic)" \
       --admin-email admin@prototype.invalid --operating-context "local prototype" --yes
   ```
   It prints the organisation id and a one-time **enrolment code** (valid 24 hours). Use the code to enrol MFA for that administrator; that step is the one I did not run.
6. **Stop.** Stop the uvicorn process you started; drop the database when done.

## Rules for the prototype
* **Synthetic data only.** No real patient, no real genome, no real hospital data.
* **Nothing reported from it is a clinical result.** It is unvalidated.
* **Keep it on your machine.** Do not expose it to the internet or a hospital network: TLS to the database is off and KMS was never exercised for real.
* **Do not describe it** to a hospital, lab or regulator as compliant, validated or India ready.

## Useful checks while it runs
* `python scripts/loadtest/clinical_load.py --base-url http://127.0.0.1:8766 --duration 10 --concurrency 8 --max-p95-ms 500` (loopback only; numbers describe your machine, not a deployment).
* `python -m clinical.kms_tls_ready` reports `not_configured` here, correctly, because no key service or TLS database is set up.
* `python -m clinical.retention_run` (dry run) reports "no retention policy is configured" until you set one.
