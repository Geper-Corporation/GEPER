# BE-003 / BE-013 — Retention runner (contained) and what was NOT built

## What exists now
`python -m clinical.retention_run` (`CLINICAL_RETENTION_DSN` = the `clinical_retention` role's DSN, taken from the environment like the other one-shot operator commands).
* **Default is a dry run**: it executes the real purge and rolls back, printing counts only. `--apply` commits once per (organisation, class). `--org <uuid>` narrows it.
* **Does nothing until an owner sets a rule.** It acts only on organisations that have a configured retention policy row (`retention_policy_schedule()`); with none anywhere it says "no retention policy is configured". (The library purge would apply the product floor if called directly; the runner does not.)
* It calls the **existing** purge: **tombstone only**, never delete (human rulings D0(c), D4), clock from first release (D3), a legal hold suspends it (D-07), a live descendant blocks it (D6), one `retention_purge` audit row per artefact. Order: reports → run documents → VCFs → call sets.
* Counts only; no identifier is printed; failures report the exception type only.

## What was deliberately NOT built, and why
My earlier plan said "deletion on request / after retention". Reading the code and the recorded rulings changed that:
1. **Hard deletion contradicts a standing human ruling** (the application cannot delete; tombstone, not delete — D0(c)/D4). Overriding it is not mine to decide.
2. **What an erasure request or the end of a period should do beyond a tombstone** (redact content, remove bytes, delete object-store versions) is the open legal ruling **L-1** (erasure vs NABL retention, DPDP s.8(7)) and **L-2** (minor age), plus the undecided object-lock mode (`CLINICAL_ARTIFACT_LOCK_MODE`). Writing a deletion that "does nothing until configured" would still be me choosing the shape of an erasure under a rule nobody has made.
3. **Object store**: tombstoning does not remove or unlock any object version; that stays under the lock and legal hold already modelled in `artifact_store.py`.
4. **No scheduler.** Nothing runs this command automatically; scheduling it is a deployment decision.

## Evidence
`tests/test_be003_retention_runner.py` (9, real DB): nothing configured → nothing touched even for a very old report; dry run reports and writes nothing; apply tombstones + audits and removes no row; a legal hold suspends it; an organisation without a policy is untouched while a configured one is purged; the source contains no DELETE/DROP/TRUNCATE/UPDATE; output has no record ids. Negative control (dry run committing) fails. Existing retention suite still passes.
