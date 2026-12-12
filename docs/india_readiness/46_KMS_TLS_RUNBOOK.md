# 46. Exercising KMS and database TLS for real: runbook and readiness check

**Status: prepared, NOT exercised.** Nothing in this repository has ever talked to AWS KMS or a TLS-enforcing managed database. The tests use a local test provider and an injected connector. This runbook is for an operator to follow in a **non-production** account the owner provides; I have no credentials and will not use production ones. It does not choose a region, key policy, rotation period or deletion window; those are the owner's and counsel's (doc 33, "What is deliberately NOT decided").

## 0. Preconditions the owner supplies
* A non-production AWS account (or sandbox) and a person who can create a KMS key and an IAM role there. Credentials reach the service only through the instance/task role (default credential chain). If a credential must be given to me, use the secure credential form, never chat.
* A non-production managed PostgreSQL that enforces TLS, and the CA certificate bundle its provider publishes for server verification.
* A region decision for the test key (data residency is a decision, not a default).

## 1. KMS
1. Create a **symmetric** KMS key in the test account. Give the service's role only `kms:GenerateDataKey`, `kms:Decrypt` and `kms:DescribeKey` on it; keep key administration on a separate principal (doc 33).
2. Set `CLINICAL_KMS_PROVIDER=aws-kms`, `CLINICAL_KMS_KEY_ID=<full key ARN>`, `CLINICAL_KMS_REGION=<test region>` where the check runs.
3. Run `python -m clinical.kms_tls_ready`. Expected for `kms`: `status: ok`, with the provider check, the round trip, `under_current_key`, **and both negative checks** (a tampered value and a wrong-purpose open are refused) all true. Read `warnings`: *rotation not enabled* is a warning to decide on, not a failure.
4. Deny test (shows least privilege is real): remove `kms:Decrypt` from the role and re-run; it must report a problem. Restore it.
5. Rotation test: enable automatic rotation on the test key; re-run (the ARN is unchanged, earlier values still decrypt, no re-encryption needed). Then create a second key, point `CLINICAL_KMS_KEY_ID` at it, run `python -m clinical.kms_reencrypt status` then `reencrypt` (dry run) then `--apply`, and confirm `status` shows every value under the new key before scheduling the old key for deletion (doc 33).
6. Record outcomes **by hand, as evidence the owner keeps**; the check prints only booleans and a 12-character fingerprint of the key reference, never the ARN.

## 2. Database TLS
1. Put the CA bundle on the service host and use `sslmode=verify-full&sslrootcert=<path>` in each DSN (`CLINICAL_WEB_DSN`, `CLINICAL_AUTH_DSN`, `CLINICAL_WORKER_DSN`, or `CLINICAL_DSN` in legacy mode), supplied as files (`*_FILE`, PR #89) so the password is not in the environment.
2. Run `python -m clinical.kms_tls_ready --connect`. Expected: each DSN `status: ok`, `session_encrypted: true`, and a protocol and cipher reported by the **server** (`pg_stat_ssl`), not by the client.
3. Negative tests: set `sslmode=require` (no verification) on a remote host and re-run: the check must report a problem. Point at a host name that is not on the certificate: the connection must fail and be reported without the driver message.
4. `CLINICAL_DB_TLS=off` is reported as policy OFF and is never a pass.

## 3. Reading the exit code
`0` everything configured is usable; `1` something configured is not; `2` nothing configured (nothing was exercised, so it is not a pass). In CI the check would exit 2, which is correct: CI has no key or database to exercise.

## 4. What passing proves, and what it does not
It shows that this service can wrap and unwrap under that key, refuses tampered and cross-purpose values, and that each configured database session is encrypted and the DSN meets the service's own rule. It does **not** show that the key policy, region, rotation period, backup-key custody or the TLS configuration satisfy any regulation or a hospital's requirements, and it is not a security assessment.

## 5. Not covered
Application-level encryption scope beyond MFA secrets (BE-001), HSM/BYOK, retiring the two-custodian design, and key use by other components (backups use their own key file, doc 34).
