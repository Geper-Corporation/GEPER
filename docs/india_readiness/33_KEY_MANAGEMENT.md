# 33. Key management: provider interface, AWS KMS first, and what is still undecided

Status: **engineering capability added; no production use; scope decision pending.** This document covers QA audit finding BE-002 (key management was a two-share Fernet
design with no managed key service, key identifiers or re-encryption path). It does not decide which data is encrypted at the application level (that is BE-001
and is listed as an open decision below), and it does not claim that any deployment is compliant with anything.

## What exists now

| Piece | Where | Notes |
|---|---|---|
| Provider-independent interface | `clinical/kms.py` (`KeyManagementProvider`) | `generate_data_key`, `decrypt_data_key`, `current_key_ref`, `check`. A new provider is one class and one `register_provider` call; no other file changes. A test implements a third provider by hand to prove it. |
| Envelope cipher | `EnvelopeSecretCipher` | One AES-256-GCM data key per value; the data key is wrapped by the provider; the purpose is authenticated (a value for one purpose cannot be opened as another). Self-describing text: `kms1.<provider>.<key reference>.<wrapped key>.<nonce>.<ciphertext>`. |
| First provider | `AwsKmsProvider` (`CLINICAL_KMS_PROVIDER=aws-kms`) | Uses boto3 and the **default AWS credential chain** (instance/task role). The repository holds no credentials and the tests use botocore's `Stubber`: nothing here contacts AWS. |
| Existing data | `legacy` fallback | Values written by the current Fernet design still decrypt after KMS is switched on; new values are envelopes. |
| Start-up and `/readyz` | `app.py`, `platform_app.py` | A malformed provider configuration refuses to start. With a provider configured, `/readyz` requires the provider to be usable (key enabled, symmetric, encrypt/decrypt). With none configured, the existing two-custodian requirement is unchanged. |
| Re-encryption | `python -m clinical.kms_reencrypt` | `status` (read-only, counts), `reencrypt` (dry run), `reencrypt --apply`. Counts only, never a value. Row-level compare-and-swap, verifies by decrypting what it wrote, safe to re-run. |

The application's one secret cipher also seals short-lived enrolment and step-up tickets (never stored). With a provider configured each of those calls `GenerateDataKey` once, so expect a few KMS requests per enrolment or step-up; decrypts reuse the in-memory key cache. Budget KMS request quota accordingly.

The feature is **off by default**. Nothing changes for a deployment that sets no `CLINICAL_KMS_*` variable.

## Configuration

| Variable | Meaning |
|---|---|
| `CLINICAL_KMS_PROVIDER` | `aws-kms` (the only real provider today). Unset: feature off. |
| `CLINICAL_KMS_KEY_ID` | The key ID or ARN. Prefer the full ARN: unwrapping is pinned to it, so a wrapped key cannot be redirected to another key. |
| `CLINICAL_KMS_REGION` | Region of the key. For India data residency this is a region decision for the operator and counsel, not a default chosen here. |
| `CLINICAL_KMS_DATA_KEY_CACHE_SECONDS` | How long an unwrapped data key stays in memory (default 300, 0 disables, max 3600). A trade-off between KMS call volume and exposure time; the value is an engineering default, not a policy. |
| `CLINICAL_KMS_ALLOW_LOCAL_TEST` | Tests only. The local test provider refuses to exist without it and must never hold real data. |

## What the operator must provide (not done here, not assumed)

* The KMS key, its **key policy**, and the IAM role the service runs as. The role needs only `kms:GenerateDataKey` and `kms:Decrypt` on that key (and `kms:DescribeKey` for the readiness check); the key policy should name separate administrators and users. The repository does not create or grant any of this.
* **Rotation.** AWS automatic rotation keeps the key ARN and keeps earlier versions for decryption, so it needs **no** re-encryption. Moving to a different key (a new ARN) does: set the new `CLINICAL_KMS_KEY_ID`, run `python -m clinical.kms_reencrypt reencrypt --apply`, confirm `status` reports 0, and only then schedule the old key for deletion. The rotation period, if automatic rotation is used, is the operator's choice; `check()` only warns when it is off.
* The administrative database DSN for the tool (`CLINICAL_BOOTSTRAP_DSN`, as for `clinical.maintenance`).
* A written key-custody procedure. The existing two-custodian ceremony (doc in `CLINICAL_DEPLOYMENT.md`) remains for the legacy Fernet values until `status` shows none left; whether and when to retire it is a governance decision.

## What is deliberately NOT decided here

These are left pending, with options, for the founder and counsel (see the counsel briefing pack, doc 32):

1. **Application-level encryption scope (BE-001).** Today only MFA secrets are encrypted by the application. Options: (A) leave everything else to storage/volume/database encryption and document that; (B) also envelope-encrypt the stored source VCF/call-set bytes; (C) additionally encrypt selected personal-data columns (name, contact, identifiers). B and C change query and search behaviour and need a migration plan. The interface above supports any of them; none is chosen.
2. **Which region and which account** hold the key.
3. **Key-rotation period and key-deletion window.**
4. **Whether an HSM-backed or customer-held-key (BYOK/HYOK) arrangement is required** by a hospital customer or by counsel's reading of the rules.
5. **Retiring the two-custodian Fernet design** once everything is under a managed key.

None of this document, the tests, or green CI is evidence of regulatory compliance or of a security assessment. It is engineering groundwork.
