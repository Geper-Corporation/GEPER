# 10. Personal data breach: technical runbook (DPDP s.8(6), Rule 7)

**Status: PARTIAL.** This is the engineering half of gap G-7 (`06_DPDP_GAP_CLOSURE.md`). It says how to find out WHO was affected
and WHAT was touched, from records the system already keeps. It does not decide whether an event is a "personal data breach",
who notifies the Data Protection Board, or what the patient is told. Those belong to the Founder and Legal/Privacy, and are
listed in §5.

Nothing here is a claim of compliance with the Act or the Rules.

## 1. What the Rules require (as read; Legal to confirm)

DPDP Rules 2025, Rule 7:

* Notify each affected Data Principal **without delay**: the description, nature, extent, timing and location of the breach, the likely
  consequences, the measures taken, what the person can do, and a contact.
* Notify the Board **without delay**, and with full details **within 72 hours** of becoming aware (or a longer period the Board allows).

## 1a. Two clocks, kept apart (added 2026-12-09)

* **CERT-In (in force now):** report an Annexure I incident (includes data breach, data leak, unauthorised access) to
  `incident@cert-in.org.in` within **6 hours** of noticing or being told. A **partial report may go first**; complete it afterwards.
  Keep ICT logs 180 days in India, sync clocks to NTP, have a Point of Contact. Source: CERT-In Directions 28.04.2022 (read).
* **DPDP Rule 7 (from 13 May 2027):** Principals without delay; Board without delay, detailed report within 72 hours.
* The 72 hours is **not** a longer form of the 6 hours; both can apply to the same incident. `scripts/compliance/breach_clock.py`
  computes both from one awareness time; the simulation is in doc 22; the legal timeline in doc 20.

## 2. Sources of evidence in this system

| Source | What it holds | Who can read it |
|---|---|---|
| `audit_log` | Every audited act: actor (`user_id`, `actor_role`), `action`, `resource_type`, `resource_id`, `outcome`, `details`, `ip_address`, time. Append-only; never purged | Not `clinical_web` (no SELECT). Read it as the database owner or a dedicated read-only investigation role on a **copy** |
| `release_events` | Every report release with recipient (`consumer`) and time | Owner / investigation role |
| `sessions`, `patient_sessions` | Who was logged in, from where, when | Owner only (credential tables) |
| Object store access logs | Reads of final report artefacts | Cloud provider console; outside this repository |
| Reverse proxy and host logs | Requests, IPs | Hosting; outside this repository |

## 3. Procedure

1. **Contain first.** Disable the compromised account(s) (`users.disabled`), terminate their sessions, rotate the affected credentials
   (database role passwords, `CLINICAL_*` secrets, object-store keys). Record each step with time and actor in the incident record.
2. **Preserve.** Take a snapshot of the database and copy the proxy and object-store logs before any clean-up. Work on the copy.
3. **Fix the window and the actors.** From the alert or the logs: the earliest and latest time, the user id(s) or IP address(es).
4. **Run the affected-person query (§4)** on the copy, as the owner or an investigation role.
5. **Add what the database cannot see**: object-store reads, host-level access, backups taken off the host.
6. **Hand the list and the evidence to Legal/Privacy** for the Board notice and the patient notices. Engineering does not send them.
7. **Close the incident** with a post-incident review. Feed corrective actions into the CAPA register (NABL 112A, `05_NABL_ISO15189_EVIDENCE_MAP.md`).

## 4. Affected-person query

> **Superseded in part (2026-12-09):** the SQL below remains the manual fallback. The maintained tool is
> `python -m scripts.compliance.breach_impact` (`scripts/compliance/breach_impact.py`), tested over the real application
> (`clinical/tests/test_india_breach_impact.py`). It resolves reads of orders, samples, consents, reports, runs and the like to their
> patient, marks every patient `possible` after a bulk read, covers staff accounts, never drops an act (`unmapped` must be empty), and
> writes identifier lists only to a 0600 file. Its output is a SCOPE for a person to review, not a decision that a breach is notifiable.


Parameters: `:org` (organisation), `:t0`, `:t1` (window, `timestamptz`), `:actors` (array of user ids; `'{}'` for "anyone"),
`:ips` (array of `inet`; `'{}'` for "any address").

It lists every patient whose record, report or request was touched by a successful audited act in the window by the given actors or
addresses, with the acts that touched them. Patients are resolved from the `resource_type` of each act. It covers the resource types
below. An act on any other resource type appears in the second query, so nothing is silently dropped.

```sql
WITH acts AS (
    SELECT a.log_id, a."timestamp", a.user_id, a.ip_address, a.action, a.resource_type, a.resource_id
    FROM audit_log a
    WHERE a.org_id = :org
      AND a."timestamp" BETWEEN :t0 AND :t1
      AND a.outcome = 'success'
      AND (cardinality(:actors::uuid[]) = 0 OR a.user_id = ANY (:actors::uuid[]))
      AND (cardinality(:ips::inet[]) = 0 OR a.ip_address = ANY (:ips::inet[]))
),
touched AS (
    -- a patient record itself
    SELECT acts.*, p.patient_id FROM acts
    JOIN patients p ON p.org_id = :org AND p.patient_id::text = acts.resource_id
    WHERE acts.resource_type = 'patient'
  UNION ALL
    -- an order
    SELECT acts.*, o.patient_id FROM acts
    JOIN orders o ON o.org_id = :org AND o.order_id::text = acts.resource_id
    WHERE acts.resource_type = 'order'
  UNION ALL
    -- a report, through its interpretation, VCF, run, sample and order
    SELECT acts.*, o.patient_id FROM acts
    JOIN reports rp ON rp.org_id = :org AND rp.id::text = acts.resource_id
    JOIN interpretations i ON i.org_id = rp.org_id AND i.id = rp.interpretation_id
    JOIN vcfs v ON v.org_id = i.org_id AND v.id = i.vcf_id
    JOIN sequencing_runs r ON r.org_id = v.org_id AND r.id = v.sequencing_run_id
    JOIN samples s ON s.org_id = r.org_id AND s.sample_id = r.sample_id
    JOIN orders o ON o.org_id = s.org_id AND o.order_id = s.order_id
    WHERE acts.resource_type = 'report'
  UNION ALL
    -- a data principal request (migration 0027)
    SELECT acts.*, q.patient_id FROM acts
    JOIN data_principal_requests q ON q.org_id = :org AND q.request_id::text = acts.resource_id
    WHERE acts.resource_type = 'data_principal_request'
)
SELECT patient_id, count(*) AS acts, min("timestamp") AS first_act, max("timestamp") AS last_act,
       array_agg(DISTINCT action ORDER BY action) AS actions
FROM touched
GROUP BY patient_id
ORDER BY patient_id;
```

Acts the first query could not attribute to a patient (review each by hand):

```sql
SELECT a.resource_type, a.action, count(*) AS acts, min(a."timestamp"), max(a."timestamp")
FROM audit_log a
WHERE a.org_id = :org AND a."timestamp" BETWEEN :t0 AND :t1 AND a.outcome = 'success'
  AND (cardinality(:actors::uuid[]) = 0 OR a.user_id = ANY (:actors::uuid[]))
  AND (cardinality(:ips::inet[]) = 0 OR a.ip_address = ANY (:ips::inet[]))
  AND coalesce(a.resource_type, '') NOT IN ('patient', 'order', 'report', 'data_principal_request')
GROUP BY 1, 2 ORDER BY 3 DESC;
```

Reports released to outside recipients in the window, which may need the recipient told as well:

```sql
SELECT re.consumer, re.report_id, re.released_at FROM release_events re
WHERE re.org_id = :org AND re.released_at BETWEEN :t0 AND :t1 ORDER BY re.released_at;
```

**Limits.** List-reads (for example a staff member listing many patients) are not all audited per patient. A breach of the
database host or a backup is not in the audit log at all: in that case treat **every** patient of the affected organisations as
affected until shown otherwise. Reads that were not audited by design are listed in `clinical/data_access.py` (`auditable=False`
with a `reason`).

**Verification.** All three queries were run through `EXPLAIN` (parameters substituted) on a private PostgreSQL built from
`clinical/schema.sql` including migration 0026: they parse and plan. That checks syntax and column names only, not results. They have not been exercised against a real incident. Rehearse them in a drill before a pilot.

## 5. Not engineering: needs a decision

| Item | Owner |
|---|---|
| Who decides an event is a breach, and who signs the Board notice | Founder + Legal/Privacy |
| The patient notice template (Rule 7(1) content) in English and the regional language(s) | Legal/Privacy + hospital |
| Contract terms with the hosting provider and processors for breach notice to the hospital | Legal |
| Drill frequency and the first drill before pilot | Founder + hospital IT |
| Whether a dedicated read-only investigation database role should exist (recommended) | Founder; Engineering builds it |
