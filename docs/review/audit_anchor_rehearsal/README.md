# Non-production rehearsal: S3 Object Lock + AWS KMS for audit-log anchoring

**Nothing here has been run against AWS. Nothing has been provisioned. No cost has been incurred.** This directory is the package a human
needs to run the rehearsal once the owner approves provider, budget and a throw-away account. It does not choose a production retention
period, and a successful rehearsal does not make the control production-ready.

Files: `rehearsal-account.cfn.yaml` (review-only CloudFormation, lints clean with cfn-lint, never applied), `review_queries.sql` (read-only
catalogue queries), and `scripts/audit_anchor_rehearsal.py` (the runner; its logic has been exercised against moto only).

## 0. What is billed (no prices are asserted here; confirm in the AWS Pricing Calculator)
* KMS customer-managed key(s): billed per key per month, prorated hourly; a second key if you rehearse rotation. KMS Sign requests are billed per request.
* S3: storage for the anchor objects, PUT/LIST/GET requests. **Objects written to a COMPLIANCE-mode bucket cannot be deleted before their
  retention expires, so choose the shortest REHEARSAL retention the account permits; its storage keeps being billed until then.** Even
  `DeletionPolicy: Retain` on the bucket is deliberate: a non-empty locked bucket cannot be deleted either.
* Nothing else is created (no CloudTrail trail, no VPC, no compute). Run the sealer from a laptop or a small existing host.

## 1. Preconditions (human approvals)
1. Owner approves provider and a small budget cap; set a billing alarm at that cap before anything is created.
2. A throw-away AWS account that is **not** the production account and is not shared with the DBA team's real credentials.
3. A scratch PostgreSQL database **named `rehearsal...`** built from `clinical/schema.sql` (migration 0028 included), with three DSNs: a superuser
   DSN (the rehearsal plays the tampering DBA), one that runs as `clinical_audit_anchor`, one as `clinical_audit_verifier`
   (`options=-c role=...` works for each). **Never a production database.**
4. A REHEARSAL retention in days, given explicitly. It is not the production period and nothing here recommends one.

## 2. Create the resources (a human, after reviewing the template)
```bash
aws cloudformation deploy --template-file docs/review/audit_anchor_rehearsal/rehearsal-account.cfn.yaml \
  --stack-name audit-anchor-rehearsal --capabilities CAPABILITY_NAMED_IAM \
  --parameter-overrides BucketName=<name-containing-rehearsal> RehearsalRetentionDays=<N> \
      AssumerPrincipalArn=<operator-arn> CreateSecondKey=true
```
Review first: the key policy deliberately has **no** root-delegation statement (so an identity policy alone cannot use the key), which
also means the stack's own administrators cannot sign; `KeyAdminRole` manages the key but cannot Sign. Note that a key administrator can
still rewrite the key policy; in production that is closed with an SCP and break-glass (integration plan §1).

## 3. Three profiles that assume the sealer, DBA (worst-case) and verifier roles; an owner profile for IAM simulation (read-only)
Use `aws configure sso`/role-assumption profiles; never put access keys in the repository, the database or ordinary environment files.

## 4. Look before you run
```bash
python scripts/audit_anchor_rehearsal.py plan     # no network call
```

## 5. Run
```bash
python scripts/audit_anchor_rehearsal.py run \
  --confirm-account-id <12-digit> --bucket <name-containing-rehearsal> --region <region> \
  --kms-key-id <key1-arn> --kms-key-id-2 <key2-arn> --rehearsal-retention-days <N> --acknowledge-locked-until-expiry \
  --profile-sealer <p1> --profile-dba <p2> --profile-verifier <p3> --profile-owner <p4> --dba-principal-arn <DbaRole ARN> \
  --admin-dsn "<superuser dsn to rehearsal_*>" --sealer-dsn "<as clinical_audit_anchor>" --verifier-dsn "<as clinical_audit_verifier>" \
  --evidence-out evidence-$(date +%Y%m%d).json
```
The runner refuses unless the account id matches, the bucket and every database name contain `rehearsal`, and the retention and the
lock acknowledgement are given. It writes anchors; it never creates or changes AWS resources, never changes IAM and never prints credentials.

## 6. How to read the result
| Step | Passes when | Maps to criterion |
|---|---|---|
| 1 bucket | versioning on, Object Lock on, default retention COMPLIANCE | 4 |
| 2 kms | ECC_NIST_P256, SIGN_VERIFY, customer-managed, single-Region, enabled | 5 |
| 3 sign/verify | a real KMS signature verifies offline with the exported public key | 2 |
| 4 anchor | three batches reach the real bucket under the real key | 1 |
| 5 verify | the independent verifier (read-only DB role + read-only store identity + pinned registry) accepts them | 2, 3 |
| 6 DBA | delete / bypass / retention shortening / overwrite / signing by the DBA identity are refused; IAM simulation shows no allow | 4 |
| 7 tamper | edit, delete, consistent ledger rewrite are detected; restoring clears them | 3 |
| 8 tail | the tail is reported; a tail edit is NOT detected (documented limit) | 3 (limit) |
| 9 rotate | two key eras verify; revocation detected; re-attestation restores | 5, 3 |
| 10 outage | fault-injected outage: pending, no loss, drains, verifier clean | 6 |

`all_ok` is true only when `real_infrastructure` is true and no step failed. A step that was skipped (`ok` is null: for example step 9 without
a second key, or step 6's IAM checks when no owner profile is given) is listed separately and must be explained before the evidence is used. Keep the JSON, the raw CLI
output and, from the console, the CloudTrail excerpts for the DBA-profile attempts.

## 7. Teardown (owner's instruction; irreversible parts called out)
`aws cloudformation delete-stack` removes the roles and schedules the KMS key deletion (minimum waiting period 7 days). The bucket is retained by
design and cannot be emptied until the retention expires. Record what could not be deleted. Delete the scratch database.

## 8. What a green run still does not prove
Production separation of accounts (SCPs, root custody), the CloudTrail/second-bucket logging, the production retention decision, Legal's review,
the DBA and security reviews, or paging. Those are listed in `AUDIT_ANCHOR_ACCEPTANCE_MATRIX.md`.
