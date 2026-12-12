# 19. Revised compliance matrix (privacy, security and device regulation)

**Date 2026-12-09.** Replaces the single-table view in docs 06 and 18 with six separate lists. **This matrix is not a statement of legal
compliance.** Every row is either a fact about the code, an obligation as read from a primary text, a question for counsel, or a thing only
an outside body can grant. No row says "compliant". "Implemented" means *code and tests exist*, not that the law is satisfied, and green CI
is not approval. Sources: docs 18 and 20 (primary text read); CDSCO items are secondary (doc 27).

## 1. Currently applicable obligations (in force on 2026-12-09)
| # | Obligation | Source | Who | Status |
|---|---|---|---|---|
| C1 | Report a cyber incident (Annexure I, incl. data breach/leak, unauthorised access) to CERT-In within **6 hours** of noticing; partial first | CERT-In Directions 28.04.2022 | GEPER if a "service provider"; customers as body corporates | No tooling beyond the clock helper; no PoC; counsel to confirm scope |
| C2 | Keep ICT logs 180 days within India; sync to NTP; designate a Point of Contact | same | same | **Not verified**: nothing deployed; PoC not designated |
| C3 | Reasonable security practices for sensitive personal data (SPDI Rules 2011, IT Act s.43A) | `UNVERIFIED - COUNSEL` (secondary) | Body corporates | Controls exist (below) but the standard (e.g. IS/ISO 27001) is not met or audited |
| C4 | Medical Devices Rules 2017, if the product is a device | MDR (read) + notification `UNVERIFIED` | Manufacturer | Not met: no licence, no QMS (doc 27) |
| C5 | Professional confidentiality of clinicians; clinical record keeping | Medical Council rules `UNVERIFIED - COUNSEL` | Hospital / lab | Hospital's duty; GEPER only supports (doc 25) |
| C6 | DPDP Rules 1, 2, 17-21 (definitions, Board) and Rule 4 (Consent Managers) | DPDP Rules (read) | - | No duty on GEPER; GEPER is not a Consent Manager |
| C7 | Contract terms with customers and any NABL/ISO 15189 accreditation conditions a lab holds | Doc 05 | Lab | Customer-specific |

## 2. Future DPDP obligations (from 13 May 2027: 155 days)
| # | Obligation | Rule / Act | Status | Where analysed |
|---|---|---|---|---|
| F1 | Notice, standalone, itemised, with rights and Board route | Rule 3, s.5 | Drafts only | Doc 21 |
| F2 | Consent, specific, withdrawable as easily | s.6 | Consent records exist; per-purpose tick-box model partial | Doc 21 |
| F3 | Reasonable security safeguards incl. log retention one year | s.8(5), Rule 6 | Many controls exist; no assurance | Table 3 |
| F4 | Breach intimation: Principals without delay; Board without delay + 72 h detailed | s.8(6), Rule 7 | Query, clocks, templates built and simulated | Docs 10, 20, 22 |
| F5 | Retention, erasure on withdrawal; notice before erasure | s.8(7), s.12, Rule 8 | Floors only; no erasure | Doc 25 |
| F6 | Publish contact of person answering questions | Rule 9 | **Missing** | Doc 21 |
| F7 | Verifiable consent: child; person with disability | s.9, Rules 10-12 | **Missing** | Doc 26 |
| F8 | Rights: access, correction, erasure, grievance, nomination; published period, cap 90 days | s.11-14, Rule 14 | Ledger exists; period not published; same 90 days for all kinds | Doc 20 s.3 |
| F9 | Significant Data Fiduciary duties (audit, DPIA, DPO in India) | s.10, Rule 13 | Only if notified | Doc 23 |
| F10 | Cross-border transfer limits | s.16, Rule 15 | Outbound lookups reviewed; nothing migrated | Doc 16 |
| F11 | Research / archiving exemption | Rule 16, Second Schedule | Counsel to decide if GI-DB qualifies | Doc 01 |
| F12 | Processor under a contract; fiduciary remains liable | s.8(2) | Contract absent | Doc 23 |

## 3. Implemented technical controls (code + tests exist; not an assurance)
Tenant isolation by row-level security with a tested census; audit rows for reads and writes; per-organisation retention floors that fail
closed; Data-Principal request ledger with a database-enforced 90-day ceiling; patient export and portal; role-based staff access;
secret scanning (Gitleaks) with a guarded allow-list; CI with ruff and the clinical suite; an affected-person breach query (doc 10) shown to
find exactly the right patients on made-up data (doc 22); a two-regime breach clock and Rule 7 notice builder; a TLS/HSTS/cookie probe
shown only against a local stand-in (doc 24); an emulated DR drill.

## 4. Missing technical controls (known gaps)
| # | Gap | Obligation | Doc |
|---|---|---|---|
| M1 | Guardian/minor consent: age gate, consenting-person record, guardian login, verification, re-consent at 18 | F7 | 26 |
| M2 | Erasure / restricted state; per-record-type retention; refusal record | F5 | 25 |
| M3 | Published request period; configurable shorter SLA (bounded 1..90) | F8 | 20 |
| M4 | Access to non-patient personal data (staff) is outside the affected-person query | F4 | 22 (G-1) |
| M5 | Test that every read route writes an audit act | F4, F3 | 22 (G-2) |
| M6 | Production TLS, encryption at rest, backups, **restore test**, monitoring, 180-day / 1-year log retention in India: **unverified, nothing deployed** | C2, F3 | 24 |
| M7 | Breach tooling beyond the query: sender, recipient list, evidence package, CERT-In form | C1, F4 | 22 (G-3) |
| M8 | Sub-processor and processor-instruction record | F12 | 23 |
| M9 | Contact (Rule 9) and published-grievance page in the product | F6, F8 | 21 |
| M10 | SBOM artefact, threat model, risk file, IEC 62304 plan | C4 | 27 |
| M11 | Model validation (no model is validated; Evo2 never run) | C4 | 17, 03 |

## 5. Legal decisions (for Indian counsel and the founder)
| ID | Decision | Default I recommend (not binding) |
|---|---|---|
| L-1 | Fiduciary or processor, per deployment, and the allocation in doc 23 | Hospital/lab fiduciary; GEPER processor |
| L-2 | Data processing agreement text | Counsel drafts; breach notice to fiduciary within 24 h |
| L-3 | Any pooled or de-identified use of patient data (includes GI-DB) | No, until decided |
| L-4 | What counts as verifiable guardian consent; Fourth Schedule scope for a genomics platform | Counsel opinion before any minor is enrolled |
| L-5 | Clinical retention periods and who may refuse erasure | Option A with B as target (doc 25) |
| L-6 | Published request periods per right (cap 90 for grievances) | 48 h acknowledge, resolve within 15-30 d |
| L-7 | Is GEPER a CERT-In "service provider"; who reports | Treat as yes until counsel says otherwise |
| L-8 | Do the SPDI Rules 2011 still apply until commencement | Treat as yes |
| L-9 | Notice languages and wording; sign-off of templates A-E | Counsel |
| L-10 | Whether any "consent" to a data transfer outside India is wanted | No transfer |

## 6. External approvals (cannot be granted by engineering)
| ID | Approval | From |
|---|---|---|
| X-1 | Device classification and licence (test, manufacturing/import) | CDSCO |
| X-2 | Counsel sign-off of templates, DPA, retention and minor workflow | Indian counsel |
| X-3 | Accreditation and validation by a partner lab; NABL scope | Lab / NABL |
| X-4 | Hospital ethics-committee approval for any study use | Hospital IEC, ICMR rules |
| X-5 | Genomic reference data permissions (GI-DB) | Data owners and the gating authority |
| X-6 | Any security audit or certification claimed (ISO 27001, VAPT) | Third party |
| X-7 | CERT-In Point of Contact registration | CERT-In (administrative) |
| X-8 | A Significant Data Fiduciary notification, if it ever applies | Central Government |

## 7. Founder decision list (the exact ones remaining)
1. **D-1** Intended-use wording (W1/W2/W3 in doc 27). Recommended W2.
2. **D-2** Legal manufacturer: an Indian entity or an importer route; which entity holds the product.
3. **H-1** Hosting target and region (doc 16), because nothing in doc 24 can be verified before it exists.
4. **P-1** Name the person answering data questions (Rule 9) and the CERT-In Point of Contact.
5. Engage Indian counsel for **L-1 to L-10**, and approve or reject doc 21 and doc 23 as starting drafts.
6. Decide whether GEPER pursues a pilot with minors (blocks on M1 and L-4) or excludes minors in the first pilot.
7. Decide the **shorter request SLA** (L-6) so M3 can be coded.
8. Name who runs the production verification and the first real restore (doc 24 table 2).
9. Approve engineering of M1 (a migration touching every pinned count) now or after counsel's L-4 answer.
10. Confirm Kim's GitHub account for reviewer assignment (still pending; not guessed).
