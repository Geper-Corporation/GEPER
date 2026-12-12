# 45. Questions for counsel: erasure, minors, CERT-In incident handling

**Status: a question list. It states no legal conclusion.** For each question: why it is asked, what the code does **today** (read from the repository, with the file), the options I can see, and what each answer would change in code. Where the code already encodes a number or date, that is **what the code asserts, not something confirmed by counsel**; those are listed in section 4 so counsel can confirm or correct them. The answers are counsel's; I will not build to a guess.

## 1. Erasure versus retention (open items L-1 and L-2 in the dependency tracker)

**Q1.1 Does a Data Principal's erasure request override clinical retention for genomic files and reports, in whole, in part, or not at all?**
* Why: DPDP s.8(7) is read in `docs/india_readiness/06_DPDP_GAP_CLOSURE.md` as allowing retention where "necessary for compliance with any law", set against NABL 112A record retention. Which prevails here is the open question.
* Today: erasure requests are *recorded and tracked* (migration 0027); recording performs nothing. The retention purge **tombstones** (human rulings D0(c), D4) and never deletes or redacts (`clinical/retention.py`, `clinical/retention_run.py`).
* Options: (a) retention always prevails during the period, then purge; (b) erasure prevails for some artefact classes (e.g. raw call sets) and not for signed reports; (c) erasure prevails on request except where a legal hold applies; (d) something per-purpose.
* Code consequence: (a) needs only the existing tombstone after the period; (b)/(c) need a per-class rule table, an authorised-reviewer step, and a defined *form* of erasure (Q1.2); (d) needs purpose tagging that does not exist.

**Q1.2 When something must be erased, what is the permitted form: tombstone only, redaction of content, deletion of database rows, deletion of object-store versions?**
* Today: tombstone only; the application role cannot delete (D0(c)). The call-set purge removes bytes and parsed content for call sets (`retention.py`, `_purge_call_sets`); no other class is redacted. Object-store final artefacts sit under lock and legal hold (`clinical/artifact_store.py`).
* Options and consequences: redaction needs a per-table definition of which columns are personal data; deletion needs a role that may delete, a plan for foreign keys and the append-only audit log, and a decision on the object-lock mode (`CLINICAL_ARTIFACT_LOCK_MODE`, governance vs compliance), because compliance-mode locks cannot be removed by anyone before expiry.

**Q1.3 Backups.** Does erasure have to reach backups, and within what time? Today backups are encrypted and restorable (`clinical/backup_tool.py`); there is no per-record removal from a backup.
* Options: expire backups on a schedule shorter than the erasure deadline; or document that backups age out. Code consequence: a backup retention setting and its enforcement; no per-record backup editing is planned.

**Q1.4 Deadlines and who decides.** Is there a statutory time to act on an erasure request, who in the hospital or lab may approve it, and must the Data Principal be told the outcome? Today requests carry a 90-day due date enforced by the database (`0027`, `0030` per-type periods) and are resolved only by Legal and Privacy.

**Q1.5 Roles.** For each deployment, is the lab or hospital the data fiduciary and GEPER a processor, or is GEPER also a fiduciary? This decides who receives and decides erasure requests. (The shortlist doc says "legal to determine".)

## 2. Minors

**Q2.1 What age is "minor" for each of: retention length, consent, and portal access?**
* Today the code uses 18 in two places: `MINOR_AGE_THRESHOLD_YEARS = 18` in `retention.py` (citing the Majority Act) and `age_of_majority: 18` in the guardian-consent policy default (citing DPDP s.2(f)). They are *assumed*, and the dependency tracker still lists the ruling as open (L-2).
* Ask: is 18 correct for all three purposes, and can an organisation configure a different age for any of them?

**Q2.2 Retention for minors.** The code defaults to 5 years adult / 10 years minor *from collection date, resolved once at VCF creation* (`DEFAULT_ADULT_VCF_RETENTION_DAYS`, `DEFAULT_MINOR_VCF_RETENTION_DAYS`). These are described in the code as a floor the product chose within NABL 112A's stated range, **not a legal finding**.
* Ask: the correct minimum periods; whether a minor's period should run from collection, from release, or from reaching majority; and whether the patient reaching 18 later changes anything.

**Q2.3 Date edge case.** A patient born on 29 February: which day is the 18th birthday? Today the code refuses to decide and sends the case to manual review (`ManualReviewRequiredError`).

**Q2.4 Does the DPDP Fourth Schedule exemption for clinical establishments cover this service's processing of children's data**, and does it cover GEPER if GEPER is a processor or a separate fiduciary? (The gap-closure doc reads it as exempting clinical establishments but marks it *a reading*, unconfirmed.)

## 3. CERT-In incident handling

**Q3.1 The incident category list.** The code ships ten placeholder labels (`BREACH_INCIDENT_CATEGORIES_UNCONFIRMED` in `data_access.py`: unauthorised access, credential compromise, data exfiltration, malware or ransomware, denial of service, web application compromise, insider misuse, lost or stolen device, third-party or supplier incident, other). They are **not the CERT-In list** and are marked as such in every bundle.
* Ask: the authoritative category list, its current version, and whether an organisation may use its own labels internally alongside the official ones. Code consequence: replace the tuple with the confirmed list and pin it with a test.

**Q3.2 What must be reported, to whom, in what form?** Which incident types are reportable to CERT-In, which separately to the Data Protection Board, which to the sectoral regulator or the hospital's own authority, and what content each report must carry. Today GEPER *prepares* reports for four regimes (`cert_in`, `dpdp_board_initial`, `dpdp_board_detailed`, `dpdp_principal_notice`), a person approves, and **nothing is sent automatically**.

**Q3.3 Time limits (confirm or correct what the code asserts).** See section 4.

**Q3.4 Who is the reporting entity?** If the incident is in a hospital's deployment, does the hospital report, or GEPER, or both? This decides whose clock starts when.

**Q3.5 Log retention.** The code reports a log-retention period only if the owner configures one (`CLINICAL_LOG_RETENTION_DAYS`) and chooses none itself (`clinical/log_retention_check.py`). Ask: the required period for which logs, where those logs must be held (including whether application and proxy logs outside the database are in scope), and whether keeping the audit log indefinitely is proportionate (open item L-7).

**Q3.6 Evidence handling.** The evidence bundle is unsigned (`clinical/bundle_signing.py` has an interface and no key). Ask whether regulators or counsel require a signed bundle, and by whom.

## 4. Numbers and dates the code currently asserts (counsel to confirm or correct)
| What the code says | Where |
|---|---|
| CERT-In report due 6 hours from noticing an incident | `BREACH_CERT_IN_REPORT_HOURS = 6`, `data_access.py` |
| DPDP Board detailed report 72 hours (longer if the Board allows on written request) | `BREACH_BOARD_DETAILED_HOURS = 72` |
| DPDP Rule 7 not in force until 13 May 2027 (before that, those regimes are shown as not in force) | `BREACH_DPDP_RULE_7_IN_FORCE_FROM` |
| Initial Board intimation and principal notice "without delay" (no number) | `_breach_due` |
| Adult retention 5 years, minor 10 years | `retention.py` |
| Age of majority 18 | `retention.py`, guardian-consent default |
| Data Principal request due date 90 days | migration `0027` / `0030` |
| Breach-evidence and affected-person records: hashed IPv4 treated as acceptable client context | `0034` client-context work; wording flagged for counsel earlier |

I have not verified any of these against the primary sources; several official pages were unreachable when the readiness docs were written, and those items are marked UNVERIFIED there.

## 5. What I will do with the answers
Each answer becomes a separate, draft PR with tests: replacing the placeholder category list; setting or making configurable the minor age and periods; and, only after Q1.1–Q1.3 are answered, an erasure path whose form, approval step, audit and exceptions follow the ruling exactly. Until then none of those are built.
