# 24. Operational verification: TLS, encryption, backups, restore, monitoring (item 9)

## Honest status: **no production environment exists to verify.**
GEPER is not deployed (standing rule: no deployment) and no production endpoint, database, bucket, backup or monitor is known to this
session. Every row below is therefore `NOT VERIFIED` or `NOT TESTED`. This document does not say production is safe; it says how to
find out, what has been built to do it, and what has been shown only on a local stand-in.

## 1. What was built
`scripts/compliance/verify_production.py <https-url>` probes a live HTTPS endpoint from the outside and prints PASS / FAIL / NOT_TESTED per
check. It never marks something it cannot see as PASS: seven items are reported `NOT_TESTED` by design.

| Check | Observable from outside | Result against a real production endpoint |
|---|---|---|
| TLS handshake with a trusted certificate chain | Yes | **Not run** (no endpoint) |
| Protocol floor (TLS 1.2+; no 1.0/1.1) | Yes | Not run |
| Certificate days remaining (fail under 14) | Yes | Not run |
| HTTP redirects to HTTPS | Yes | Not run |
| HSTS present, max-age >= 15,552,000 s (180 days) | Yes | Not run |
| Session cookie `Secure`, `HttpOnly`, `SameSite` | Yes (needs a path that sets one) | Not run |
| Encryption at rest, backups, restore, monitoring, log retention, key custody, DB network exposure, India region | **No: only the operator can show these** | NOT_TESTED |

Shown on a **local stand-in only** (`test_india_verify_production_probe.py`, 5 tests): a well-configured stand-in passes; missing HSTS,
a weak cookie and a nearly expired certificate fail; an untrusted certificate fails; a path without a cookie is NOT_TESTED, never PASS.
That proves the probe logic, not any deployment.

## 2. Evidence the operator must supply (the seven the probe cannot see)

| # | Control | Evidence to attach | Owner |
|---|---|---|---|
| 1 | Encryption at rest (database, object storage, backups) | Provider console export or IaC showing cipher, key id, region | Infra |
| 2 | Key custody and rotation | KMS policy, rotation schedule, who can use the key | Infra / Security |
| 3 | Backups exist and are in India | Schedule, retention, region, last success | Infra |
| 4 | **Restore tested** | A dated restore into an empty environment, row-count and checksum comparison, time taken (RTO), data age (RPO) | Infra |
| 5 | Monitoring and alerting | Alert list, on-call owner, a fired test alert | Infra |
| 6 | Log retention: **180 days in India** (CERT-In) and **1 year** (Rule 6(1)(e), from May 2027) | Log store config and a query returning the oldest entry | Infra / Security |
| 7 | Database not publicly reachable; least-privilege app role | Security group export; `clinical_app` has no superuser | Infra |

## 3. Restore: what exists
`scripts/dr_drill.py` is an **emulated** rehearsal (local), and `docs/review/DISASTER_RECOVERY_RUNBOOK.md` the written runbook. Neither is
a production restore. Closing item 9 needs row 4 above run by a person, with a dated record kept under `evidence/`.

## 4. Founder action
Decide the hosting target (doc 16), then someone with cloud access runs the probe and attaches the seven evidences. Until then nothing
here may be quoted to a customer as "verified".
