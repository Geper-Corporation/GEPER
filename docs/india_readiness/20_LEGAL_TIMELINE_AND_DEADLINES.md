# 20. Legal timeline and deadlines (items 1, 2, 3 of the compliance request)

**Verified 2026-12-09 against primary text** (DPDP Rules 2025, G.S.R. 846(E) of 13 Nov 2025, and the CERT-In Directions of 28 Apr 2022, both
read in full). **Not legal advice.** Anything marked `UNVERIFIED - COUNSEL` was not read from a primary source. "Today" for in-force tests is 2026-12-09.

## 1. DPDP commencement: what binds today and what binds from 13 May 2027

Rule 1(2) of the DPDP Rules 2025 staggers commencement. As read:

| Rules | Subject | In force from | Status on 2026-12-09 |
|---|---|---|---|
| 1, 2 | Short title, definitions | 13 Nov 2025 | **In force** |
| 17, 18, 19, 20, 21 | Data Protection Board: constitution, salary, procedure, appeal body | 13 Nov 2025 | **In force** (the Board exists; it has no fiduciary duties to enforce yet) |
| 4 | Consent Managers: registration | 13 Nov 2026 | **In force since 13 Nov 2026** (concerns Consent Managers only; GEPER is not one) |
| 3 | Notice | 13 May 2027 | **Not yet** (155 days away) |
| 5 | Processing by the State | 13 May 2027 | Not yet; not relevant to GEPER unless a government hospital customer relies on it |
| 6 | Reasonable security safeguards | 13 May 2027 | Not yet |
| 7 | Personal data breach intimation | 13 May 2027 | Not yet |
| 8 | Retention, erasure notice (Third Schedule) | 13 May 2027 | Not yet |
| 9 | Contact details of the person answering questions | 13 May 2027 | Not yet |
| 10, 11 | Verifiable consent: child; person with disability | 13 May 2027 | Not yet |
| 12 | Exemptions from the child provisions (Fourth Schedule) | 13 May 2027 | Not yet |
| 13 | Significant Data Fiduciary duties | 13 May 2027 | Not yet |
| 14 | Rights of Data Principals; grievance redressal | 13 May 2027 | Not yet |
| 15 | Transfer outside India | 13 May 2027 | Not yet |
| 16 | Research, archiving, statistics exemption (Second Schedule) | 13 May 2027 | Not yet |
| 22, 23 | Calling for information; Schedules | 13 May 2027 | Not yet |

**Consequence.** On 2026-12-09 *no DPDP Rule that places a duty on a data fiduciary or processor is in force*. The substantive Act duties and
Rules 3, 6-16 become enforceable together on 13 May 2027. Earlier docs that spoke of "DPDP obligations today" overstated; doc 06 and doc 18
carry this correction, and doc 19 now separates "current" from "future" mechanically.

**What is enforceable now** (outside DPDP): the IT Act 2000 and, `UNVERIFIED - COUNSEL`, the SPDI Rules 2011 under s.43A (reported by a
secondary source to continue until the Act's own substantive sections commence; not read from a primary source); CERT-In Directions 2022;
the Medical Devices Rules 2017 if GEPER is a device; professional confidentiality duties of clinicians and labs; contract terms.

## 2. Two separate breach clocks

They differ in **who** is told, **what** triggers them, **when** the clock starts, and **when** each is in force.

| | CERT-In Directions 28.04.2022 | DPDP Rules 2025, Rule 7 |
|---|---|---|
| In force | **Now** | From **13 May 2027** |
| Who reports | Service providers, intermediaries, data centres, body corporates and Government organisations (direction (ii)) | The Data Fiduciary |
| To whom | CERT-In (`incident@cert-in.org.in`) | (1) each affected Data Principal; (2) the Data Protection Board |
| Trigger | Noticing, or being informed of, any incident in **Annexure I** (includes data breach, data leak, unauthorised access of IT systems/data) | A "personal data breach" (Act s.2(u)) |
| Clock | **6 hours** from noticing. A partial report is allowed first and the rest follows (FAQ Q30) | Principals: "without delay". Board: initial "without delay"; **detailed report within 72 hours** of becoming aware, or longer if the Board allows on written request |
| Other duties | Keep ICT logs for **180 days** within India; sync clocks to NTP; designate a Point of Contact | Keep breach-related logs and data for **one year** (Rule 6(1)(e), Rule 8(3)) |
| Failing | Direction under IT Act s.70B(6): penalty `UNVERIFIED - COUNSEL` | Act s.33 and Schedule: up to ₹250 crore for failing reasonable security safeguards, ₹200 crore for failing to notify a breach |

Two different regimes can attach to one incident. **The six hours is the binding constraint until May 2027; the 72 hours is not a longer
version of it.** An implemented helper, `scripts/compliance/breach_clock.py`, computes both from one awareness time and flags the DPDP
items as not yet in force until 13 May 2027. Its test fails if a naive timestamp is passed or if the two periods are conflated.

Open for counsel: whether GEPER (as a SaaS provider to hospitals) is a CERT-In "service provider" in its own right or reports through the
hospital; whether a hospital must also report; and who is the "Data Fiduciary" for a given patient record (see doc 23).

> **Update (migration 0030, doc 29):** the findings below were acted on. The 90-day figure now binds grievances only (code and database); other kinds carry a configurable period (engineering default 30 days, not statutory) and the period is published to the patient at `GET /portal/me/request-timelines`. The table below describes the state **before** that change.

## 3. The 90-day grievance deadline: applied correctly?

**Rule 14(3):** the data fiduciary shall respond to grievances "within a reasonable period ... not exceeding ninety days" (and must
publish the period on its website/app per Rule 14(1)-(2) `UNVERIFIED - COUNSEL for exact wording`). Verified against the code
(`clinical/data_access.py:414`, `:18680`):

| Check | Finding |
|---|---|
| Is 90 days the cap? | Yes. 90 is a *ceiling*, not a target; the Rule says "reasonable" and "not exceeding". |
| Does the code apply it to the right things? | **Partly.** The same 90-day due date is set for *every* request kind (grievance, access, correction, erasure, consent withdrawal, nomination, other). Rule 14(3) governs grievances only. Access/correction/erasure/withdrawal are Act s.11-13 rights; the Rules set no numeric period for them. The code's comment says so. |
| Does the DB refuse a later date? | Yes (check constraint, tested). |
| Is the period published to Data Principals? | **No.** Nothing shows the 90 days (or any period) to the patient; Rule 14 requires publishing it. Missing control. |
| Is 90 days reasonable for a clinical grievance? | Not a legal conclusion. A cap used as the default is a poor choice: Legal should set a shorter published period (an engineering proposal: acknowledge in 48 h, resolve in 15-30 days; counsel decides). |
| Configurable? | No. It is a code constant. Proposal: a deployment setting bounded to 1..90, default kept at 90 until Legal chooses, failing closed on bad values (the same pattern as `resolve_retention_floors`). Not coded in this pull request; it needs a migration-free but test-pinned change and is queued as decision L-6. |

**Verdict:** the 90-day cap is applied as a *ceiling* and never exceeded, which is correct. It is **not** correct to treat it as the
operating period or as the period for non-grievance rights, and nothing publishes it. Not a compliance claim: counsel owns the answer.
