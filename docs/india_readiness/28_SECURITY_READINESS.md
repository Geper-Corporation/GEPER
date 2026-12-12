# 28. Production security readiness: what was verified locally, and what was not

**Scope.** Everything here was run against a local disposable PostgreSQL and an in-process app with synthetic data. No production or staging system was touched. A local pass is not a deployment verification.

| Area | Verified locally (test) | Not verifiable here: the operator must show it |
|---|---|---|
| TLS 1.2/1.3 | `scripts/compliance/verify_production.py` judged against a local TLS stand-in (`test_india_verify_production_probe.py`); legacy TLS refusal is attempted | Run the probe against the real endpoint; certificate chain and renewal |
| HSTS | The app deliberately sets none (a structural guard forbids middleware; `test_india_api_security.py` pins that); the probe FAILS an endpoint without it | Set it at the TLS terminator and re-run the probe |
| Secure cookies | Staff and patient session cookies are `Secure; HttpOnly; SameSite=Strict`, on login and on logout | The cookie as seen through the real proxy |
| Access control | Every route other than a short reasoned public list refuses an anonymous caller with 401/403 (all 140 routes); a staff cookie does not open portal routes and the reverse; application roles hold no UPDATE/DELETE/TRUNCATE on the audit and breach ledgers; row-level security on every organisation table | Penetration test; the identity provider and password policy in production |
| Backups | A backup tool exists (`python -m clinical.backup_tool`: authenticated AES-256-GCM, manifest, verify, restore into a new database) and is tested on a synthetic database. It is **not scheduled, not copied off the host, not monitored, and has no retention or key-custody arrangement** | The real backup schedule, off-site copy, key custody, retention, recovery objectives (doc 34 lists the options; none are decided) |
| Restore | Decrypt then `pg_restore` into a fresh database: every table's row count and digest, RLS flags and policies are identical; a wrong key, a flipped byte, a dropped or reordered chunk or a truncated file fails authentication | A restore drill on the production backup, with timings (`scripts/dr_drill.py` rehearses the wider procedure on emulated storage) |
| Encryption at rest | Not testable here | Volume/database encryption evidence from the host or cloud console |
| Security monitoring | The audit log records reads, writes and refusals, with an organisation-isolation check | Alerting, log shipping and retention (CERT-In 180 days, in India) |
| Vulnerability scanning | CI runs pip-audit and Gitleaks | Image scanning and external scans of the deployed host |

A PASS in any row is a point-in-time observation, not a certification.
