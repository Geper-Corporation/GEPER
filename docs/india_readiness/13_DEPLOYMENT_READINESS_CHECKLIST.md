# 13. India deployment readiness checklist

For a supervised pilot in one hospital laboratory. Each item says what exists **in this repository** and what the deployment
must still provide. The source for "exists" is the code and `docs/CLINICAL_DEPLOYMENT.md`, which states plainly that the stack is
**not production-ready**; this checklist does not change that verdict.

Status: **IMPLEMENTED** · **PARTIAL** · **BLOCKED** · **NOT STARTED**. Owner key as in doc 12.

## 1. Security

| # | Item | Exists | Remaining | Status | Owner |
|---|---|---|---|---|---|
| S-1 | Staff authentication with password policy | AUTH-14 policy, lockout, throttle | – | IMPLEMENTED | ENG |
| S-2 | Mandatory second factor for staff | AUTH-15: TOTP for every staff member, no off switch | Key escrow for the MFA key (two custodians, D-09) | PARTIAL | FOUNDER + ENG |
| S-3 | Patient portal authentication, separate cookie and session table | Portal login, `clinical_patient_session` | Patient MFA: decision | PARTIAL | FOUNDER |
| S-4 | CSRF / cross-origin protection | ONB-64 origin and `Sec-Fetch-Site` guard; `SameSite=Strict`, `__Host-` cookie | `CLINICAL_ALLOWED_ORIGINS` set for the hospital host | PARTIAL | HOSP + ENG |
| S-5 | TLS | None in the stack | TLS-terminating reverse proxy, certificate, HSTS (`docs/DEPLOYMENT_SECURITY_HEADERS.md`) | NOT STARTED | HOSP + ENG |
| S-6 | Secrets handling | `scripts/clinical-secrets.sh`, secret files, no secrets in images; gitleaks in CI | Secret store outside the host; rotation procedure | PARTIAL | ENG |
| S-7 | Dependency and image vulnerability scanning | `pip-audit` in CI | Image scan (for example Trivy); hashed lock files | PARTIAL | ENG |
| S-8 | Security review by an independent party | Internal reviews (`docs/BACKEND_SECURITY_REVIEW.md`, external package for ONB-41/51/64) | Penetration test before pilot | NOT STARTED | FOUNDER |

## 2. Infrastructure

| # | Item | Exists | Remaining | Status | Owner |
|---|---|---|---|---|---|
| I-1 | Container images and Compose files | `docker-compose.clinical.yml`, slim image build in CI | Target host sizing; Kubernetes path is analysis only, not verified | PARTIAL | ENG + HOSP |
| I-2 | Database | PostgreSQL 15–17, migration runner with checksums, `migrate --verify`, rollback scripts | Managed service or host decision; TLS to the database tested | PARTIAL | FOUNDER (F-5) |
| I-3 | Hosting region in India (DPDP s.16, hospital preference) | – | Provider and region | BLOCKED | FOUNDER (F-5) |
| I-4 | Capacity | One worker; harness exists (`idn08_load_harness.py`) | Measure at pilot volume | NOT STARTED | ENG |
| I-5 | Processing host for FASTQ/BAM | `docker-compose.processing.yml`, `docs/PROCESSING_DEPLOYMENT.md` | Raw-data retention ≥ 5 years (NABL) | PARTIAL | LAB + ENG |

## 3. Backups and recovery

| # | Item | Exists | Remaining | Status | Owner |
|---|---|---|---|---|---|
| B-1 | Backup procedure | Manual `pg_dump`/`pg_restore`, tested across PostgreSQL 15–17; an encrypted, verifiable backup/restore tool (`clinical.backup_tool`, doc 34) | Scheduled, encrypted, off-host, monitored | PARTIAL | ENG + HOSP |
| B-2 | Restore test | Documented sequence with `migrate --verify` | A timed restore drill on the pilot host; RPO/RTO agreed | NOT STARTED | ENG + HOSP |
| B-3 | Point-in-time recovery | None | WAL archiving or a managed service | NOT STARTED | ENG |
| B-4 | Secrets and MFA key backup | Documented | Separate secret store with escrow | NOT STARTED | FOUNDER + ENG |
| B-5 | Final signed report artefacts | Object store with retention lock and legal hold (D-07), reconciliation | Store chosen and versioning/lock verified on it | PARTIAL | ENG |

## 4. Access control

| # | Item | Exists | Remaining | Status | Owner |
|---|---|---|---|---|---|
| A-1 | Roles and segregation of duties | Orderer, Lab technician, Interpreter, Approver, Administrator, Auditor, Legal and Privacy; two-person approval | Named users per role (H-3) | PARTIAL | HOSP |
| A-2 | Tenant isolation in the database | DATA-11: row-level security bound to the session's organisation; least-privilege roles | – | IMPLEMENTED | ENG |
| A-3 | No application role can rewrite history | Append-only audit log, release events, legal-hold events, data-principal request events | – | IMPLEMENTED | ENG |
| A-4 | Periodic access review | – | A quarterly review procedure and its record | NOT STARTED | HOSP + LAB |

## 5. Auditability

| # | Item | Exists | Remaining | Status | Owner |
|---|---|---|---|---|---|
| U-1 | Audit of every clinical act | `@auditable` on every DAO act; denied and error rows | – | IMPLEMENTED | ENG |
| U-2 | Patient-portal reads audited | D5: one row per read | Volume review (`docs/PORTAL_READ_AUDIT_VOLUME.md`) | IMPLEMENTED | ENG |
| U-3 | Audit log retention ≥ 1 year (DPDP Rule 6(1)(e)) | Never purged | Proportionality: L-7 | PARTIAL | LEGAL |
| U-4 | Audit review procedure | – | Who reviews what, how often | NOT STARTED | LAB + HOSP |

## 6. Monitoring

| # | Item | Exists | Remaining | Status | Owner |
|---|---|---|---|---|---|
| M-1 | Liveness and readiness | `/healthz`, `/readyz` (database and schema state) | Wired to the host's monitor and alerting | PARTIAL | ENG + HOSP |
| M-2 | Metrics and error tracking | None | Choose and deploy (no patient data in telemetry) | NOT STARTED | ENG |
| M-3 | Log handling | Redacted query values; record UUIDs and client addresses remain | Where logs go, who reads them, retention | PARTIAL | FOUNDER + LEGAL |
| M-4 | Backup and certificate expiry alerts | None | Add with B-1 and S-5 | NOT STARTED | ENG |
| M-5 | Overdue Data Principal requests | `GET /review/data-principal-requests?overdue_only=true` | A scheduled check that alerts | PARTIAL | ENG |

## 7. Incident response

| # | Item | Exists | Remaining | Status | Owner |
|---|---|---|---|---|---|
| R-1 | Personal-data breach runbook | Doc 10: containment, preservation, affected-person query | Decision owner, Board notice, patient notice (L-4) | PARTIAL | FOUNDER + LEGAL |
| R-2 | Clinical incident: wrong report | Retraction, amendment, notification worklist; render gate blocks retracted and superseded reports | Lab SOP for who retracts and who calls the clinician | PARTIAL | LAB |
| R-3 | Security incident contacts and escalation | – | H-4 | BLOCKED | HOSP |
| R-4 | Drill | – | One tabletop drill before the pilot | NOT STARTED | FOUNDER + HOSP |

## 8. Hospital onboarding

| # | Item | Exists | Remaining | Status | Owner |
|---|---|---|---|---|---|
| O-1 | Organisation and first administrator provisioning | Platform plane, invitations, activation | Done on the pilot host | PARTIAL | ENG + HOSP |
| O-2 | Test catalogue (GRCh38 panels) | Catalogue in the clinical schema | The partner's validated panels | BLOCKED | LAB |
| O-3 | DPDP set-up | Data summary, request tracking, declared processors | Processor list, notices, DPO contact (H-2, L-3) | PARTIAL | HOSP + LEGAL |
| O-4 | Post-installation verification | Doc 09 checklist (12 steps) | Run and sign on the pilot host | NOT STARTED | LAB + ENG |
| O-5 | User training and SOPs | – | Training record per user | NOT STARTED | LAB |
| O-6 | Go-live sign-off | – | Laboratory director, hospital DPO and founder sign | NOT STARTED | LAB + HOSP + FOUNDER |
