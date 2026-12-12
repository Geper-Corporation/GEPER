# Audit-log anchoring: decision brief (provider, account separation, Object Lock, KMS, cost, retention)

For the owner, Security and Legal. **Nothing has been provisioned, nothing has been bought, no provider has been chosen, and no retention
period has been chosen.** This brief only sets out what each decision is, what engineering recommends, and what is still unknown.
It summarises `docs/AUDIT_LOG_EXTERNAL_ANCHOR_DESIGN.md` §5 and `docs/review/AUDIT_ANCHOR_INTEGRATION_PLAN.md`.

## 1. Decisions needed (in order)

| # | Decision | Who | Engineering recommendation | Blocks |
|---|---|---|---|---|
| D1 | Provider | Owner | AWS: S3 Object Lock (COMPLIANCE) + KMS asymmetric key | everything below |
| D2 | Budget approval (small, recurring; §4) | Owner / Finance | approve a rehearsal cap first, then production | any provisioning |
| D3 | A separate cloud account with different administrators | Owner / Security | yes, mandatory for acceptance criterion 4 | the rehearsal |
| D4 | Retention period | **Legal** (and the data-protection owner) | **none made here**; options and consequences in §5 | bucket creation (the lock is irreversible) |
| D5 | Region | Legal / Privacy | no recommendation; anchors hold no personal data (§5) | bucket creation |
| D6 | Seal interval and acceptable anchor lag | Owner / Security | a trade-off (§4): shorter = smaller unanchored tail | sealer settings |
| D7 | Named reviewers: DBA, Security | Owner | assign now so reviews can start in parallel | criterion 7 |

## 2. Recommended provider and why

**AWS S3 Object Lock in COMPLIANCE mode with an AWS KMS `ECC_NIST_P256` signing key, both in a separate AWS account.**

* Immutability is enforced by the provider: during the retention period no principal, including the account root, can delete a locked
  object version or shorten its retention. That is the property criterion 4 needs; our code cannot provide it by itself.
* The signing key never leaves KMS; the sealer can ask for signatures but cannot read or export the key; key administrators can be kept
  separate from the signer.
* Lowest engineering cost and risk: the repository already has `artifact_store.S3ObjectStore` (the owner-approved D-07 store) and the contract
  suite (`scripts/run_artifact_store_contract.py`); the anchor service reuses it. Azure and GCP equivalents exist but have **no provider class
  here** and would each need new code plus a contract suite.
* Not recommended for closure: GOVERNANCE mode (bypassable by anyone holding the bypass permission; the service refuses it unless explicitly
  accepted); on-premises MinIO (the DBA team may operate it, so independence is weakest).
* Optional later add-ons (not required): an RFC 3161 timestamp as an independent clock; a public transparency log (publishes digest
  metadata, a Legal call).

Known residual risk of this choice: the anchor account can be closed or suspended by the provider or the organisation (plan for it:
account ownership by two named people, billing alarms, an account-recovery path).

## 3. Required account separation (the substance of criterion 4)

* The anchor account (bucket + key) is administered by a security/records group that **does not include** the database administrators,
  application developers or the PostgreSQL hosting team. The application account's administrators have no administrative rights in it.
* The sealer identity can write anchors, read them back for idempotency, and sign with one key. It cannot delete, overwrite locked
  versions, shorten retention, change bucket or key policy, or export the key. A separate read-only identity runs the verifier.
* The pinned public-key registry lives where the DBA team cannot change it (two-person change control), and the verifier runs outside the
  database hosting environment.
* Evidence required: an adversarial pass using credentials a DBA actually holds, showing each destructive attempt is refused (plan §8 step 4).

## 4. Object Lock and KMS requirements, and expected cost

**Object Lock bucket:** versioning on; Object Lock enabled at creation; default retention COMPLIANCE; public access blocked; ACLs disabled;
deny-policy for deletes, bypass and reconfiguration except a break-glass role; access/CloudTrail logging to a second locked bucket. Details
and a policy sketch: plan §2.

**KMS key:** one customer-managed asymmetric key (`ECC_NIST_P256`, sign/verify, no automatic rotation, not multi-Region); sealer may only
sign; administrators may not sign; rotation is by new key plus registry entry (plan §3, §6).

**Cost: what is known, what is not.** Prices were read from AWS's public pages on 2026-12-09 by an automated fetch and are a **starting
point to be confirmed in the AWS Pricing Calculator for the chosen region before approval**; they are not quotations.

| Item | Figure | Confidence |
|---|---|---|
| KMS customer-managed key (asymmetric) | "$1/month (prorated hourly)", same as symmetric | Quoted verbatim from the KMS pricing page |
| KMS asymmetric `Sign` requests | the page shows **$0.15 per 10,000 requests** only inside a worked example (ECC 256 signing 100,000 files); the page states asymmetric Sign/GetPublicKey requests are **excluded from the 20,000-request free tier** | **Example figure, not a confirmed rate card** |
| S3 storage (Standard), PUT, GET, LIST prices; any separate Object Lock / versioning charge | **Not obtained**: the S3 page's price tables did not render in the fetch | **Unknown: do not budget from this document** |
| CloudTrail data events, the second (logging) bucket, verifier compute, paging | not priced | Unknown |

**Volume model (this is arithmetic on our design, not a price):** one signed object per seal; ~1 KB per object.

| Seal interval | Objects and `Sign` calls per day | per year | Storage added per year (~1 KB each) |
|---|---|---|---|
| 60 s | 1,440 | 525,600 | ≈ 0.5 GB |
| 5 min | 288 | 105,120 | ≈ 0.1 GB |
| 15 min | 96 | 35,040 | ≈ 35 MB |
| 60 min | 24 | 8,760 | ≈ 9 MB |

Idle intervals with no new audit rows seal nothing, so these are upper bounds. Re-attestation after a key revocation writes new versions of
the affected objects (a one-off multiple of the objects re-signed). **Illustration only, using the unconfirmed $0.15 per 10,000 example
rate:** signing at 60 s would be about $7.9 per year (≈ $0.5 per year at 15 min), plus $12 per year for the key; the S3 request and storage
cost is not estimated because its prices were not obtained. The order of magnitude is small relative to the control's value, but the
**actual cost must be confirmed before D2**.

The interval (D6) is a security trade-off, not a cost one: the unanchored tail (rows newer than the last anchor) is not tamper-evident, so
a shorter interval shrinks the window in which an administrator with direct database access could change recent rows undetectably.

## 5. Retention: choices and legal implications (no period is chosen here)

What is being retained: signed JSON anchors containing a deployment id, a sequence number, a range of audit row ids, a row count, SHA-256
digests, timestamps and key identifiers. **They contain no patient identifiers and no audit-row content**; digests are one-way. (Legal should
still confirm that treatment, in particular for the data-protection regime that applies to the deployment.)

| Option | What it means | Consequences to weigh |
|---|---|---|
| **A. Match the audit log's own retention period** | anchors expire when the rows they protect may be deleted | simplest to explain; but anchors must not expire **before** the audit rows they cover, or old audit rows lose their independent proof; check the audit-log retention policy (this brief does not assume one) |
| **B. Longer than the audit-log retention** | anchors outlive the rows | keeps proof that history *was* intact after rows are purged; cost is negligible but the lock is **irreversible** |
| **C. A period set by a specific legal/regulatory or contractual requirement** | Legal names the requirement | defensible and explicit; must be re-checked if the requirement changes |
| **D. A short period for rehearsal only** | throw-away account, shortest the account allows | not for production; locked objects cannot be removed early even in a throw-away account (storage continues to be billed until expiry) |

Points for Legal to answer:

1. What is the applicable retention requirement for audit trails of access to genetic and clinical data, and for how long must evidence of
   their integrity be kept?
2. Because COMPLIANCE-mode locks cannot be shortened by anyone, including us, is irreversible commitment to the chosen period acceptable?
   (A too-long period costs little storage but cannot be undone; a too-short period weakens the evidence and **can be extended** later, since
   retention can be extended but not shortened.)
3. Does any erasure or right-to-be-forgotten obligation touch these anchors? (Engineering's view: no personal data is stored; Legal decides.)
4. Which region(s) are acceptable for the anchor bucket and the key?
5. Does the position on legal holds need a separate hold mechanism (Object Lock supports legal holds independently of the retention date)?

The retention period must be supplied to the service as `CLINICAL_AUDIT_ANCHOR_RETENTION_DAYS`; there is deliberately no default.

## 6. What approval unlocks, and what it does not

Approving D1 to D4 and D7 lets engineering run the non-production rehearsal (plan §8) and capture the evidence that moves criterion 1
(anchoring in operation) and criterion 4 (administrator cannot rewrite) from *implemented* to *verified against real infrastructure*.
It does **not** by itself make QA-BUG-003 FIXED: independent DBA and security review (criterion 7) and production approval are separate
steps.
