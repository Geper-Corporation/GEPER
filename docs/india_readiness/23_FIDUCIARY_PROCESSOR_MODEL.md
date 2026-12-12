# 23. Proposed data fiduciary / processor responsibility model (item 5)

**PROPOSAL for Indian counsel. Not a legal determination.** The DPDP Act s.2(i) defines a Data Fiduciary as whoever "determines the
purpose and means of processing" alone or with others, and s.2(k) a Data Processor as one who processes on a fiduciary's behalf.
The role is decided by facts and contract, not by label. Counsel must confirm, per deployment.

## 1. Proposed default allocation

| Activity | Hospital / clinic | Genetic laboratory | GEPER | Basis |
|---|---|---|---|---|
| Decides that a patient is tested and why | Fiduciary | Fiduciary for its own testing | - | Clinical decision |
| Collects consent and gives notice to the patient | **Fiduciary** | Fiduciary where it collects directly | Processor (supplies the tooling) | Act s.5-6 |
| Holds the clinical record and its retention | Fiduciary | Fiduciary (its lab records) | Processor (hosts it) | Doc 25 |
| Runs the interpretation software on the record | Fiduciary (instructs) | Fiduciary (instructs) | **Processor** | s.8(2): processor only under a valid contract |
| Pooled, de-identified research or product improvement | - | - | **Would make GEPER a fiduciary** for that purpose | Avoid unless decided (decision L-3) |
| Staff / user account data of GEPER's own customers | - | - | **Fiduciary** (GEPER decides login, audit) | Own purpose |
| Breach: intimate patients and Board (Rule 7) | **Fiduciary duty** | Fiduciary duty | Processor must tell its fiduciary promptly and help | Contract |
| Breach: CERT-In 6 h | Possibly both | Possibly both | Probably a service provider in its own right | Doc 20; counsel |
| Rights requests (access, correction, erasure) | **Fiduciary answers** | Fiduciary answers | Processor executes and logs | Act s.11-13 |
| Grievance redressal and published contact (Rule 9, 14) | Fiduciary | Fiduciary | Own contact for own data | Rule 9, 14 |
| Significant Data Fiduciary status (Rule 13) | Possible for large hospital groups | Possible | Possible once volume is known | Central Government notification |
| Cross-border transfer (Rule 15) | Fiduciary | Fiduciary | Processor must not transfer without instruction | Doc 16 |
| Security safeguards (Rule 6) | Fiduciary ultimately | Fiduciary | Processor does them by contract | Rule 6 |

## 2. Why "GEPER = processor" is not automatic
GEPER is a processor only while it follows each customer's instructions for that customer's patients. It becomes a fiduciary if it (a) keeps
data for its own product training, (b) pools across tenants, (c) uses patient data to decide new purposes, or (d) controls the means beyond
what a processor would. The current architecture pins tenant isolation by row-level security and has no cross-tenant analytics; the
reference-data builds (GI-DB, doc 01) are the one place where individual-level data would be pooled and are **gated** and not in use.

## 3. What the contract (a data processing agreement) must say: draft headings for counsel
Subject matter and duration; instructions and purposes; confidentiality; security measures (Rule 6 list); sub-processors and approval;
assistance with rights requests and breach; breach notice period to the fiduciary (proposal: 24 h, so the fiduciary can meet 6 h/72 h);
return or erasure at end (subject to doc 25); audit rights; cross-border restriction; liability and indemnity (counsel). **No template is
drafted here**: it would be legal drafting beyond engineering and would imply a position. Decision L-2.

## 4. Technical controls that follow the model
Implemented: tenant isolation (RLS), audit of access, per-tenant retention floor, data-principal request ledger, export/erasure
gates. Missing: processor-instruction record; sub-processor list; breach-assistance tooling (doc 22 gaps); controller-visible log export.
