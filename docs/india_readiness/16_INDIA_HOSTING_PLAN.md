# GEPER India Hosting Plan (research draft)

Status: RESEARCH DRAFT, not legal advice. Prepared 2026-12-08.
Scope: analysis and proposals only. NOTHING in this document is to be migrated, deployed, purchased or contacted without explicit founder approval.

Labelling convention: every fact I could not confirm from a primary source I opened in this research session is marked **UNVERIFIED**. Where legal interpretation is needed it is marked **REQUIRES INDIAN COUNSEL**. "Secondary" means a law-firm, industry-body or press summary, not the government text.

Access-method note: meity.gov.in, indiacode.nic.in, abdm.gov.in and dpdpa.com returned HTTP 403 / bot-check to my fetch tool on 2026-12-08, so the DPDP Act and Rules text could NOT be read from the primary host. The CERT-In directions PDF was read in full from the primary host.

---

## 1. Data-localisation analysis

### 1.1 DPDP Act 2023, section 16 (cross-border transfer)

- Primary location: Act No. 22 of 2023, indiacode.nic.in (https://www.indiacode.nic.in/bitstream/123456789/22037/1/a2023-22.pdf) and MeitY (https://www.meity.gov.in). Fetch on 2026-12-08: 403. **UNVERIFIED against primary.**
- Operative wording as I recall it (**UNVERIFIED, quote from memory; confirm against gazette**): s.16(1) "The Central Government may, by notification, restrict the transfer of personal data by a Data Fiduciary for processing to such country or territory outside India as may be so notified." s.16(2) says nothing in the section restricts any other Indian law that provides "a higher degree of protection for or restriction on transfer of personal data".
- Secondary corroboration (opened 2026-12-08): DSCI Insight Brief on DPDP Rules (https://www.dsci.in/files/content/knowledge-centre/2025/Insight-Brief-on-DPDP-Rules.pdf) describes s.16 as: "Central Government may notify restriction on transfer of personal data by Data Fiduciary for processing to such country/territory outside India. Nothing shall restrict applicability of any law ... higher degree of protection".
- Effect: s.16 is a NEGATIVE-LIST (blacklist) model. Transfers are permitted unless the Government notifies a restricted country, and stricter sectoral law survives (s.16(2)). It is not a blanket localisation mandate. I found no notification of any restricted country (searched 2026-12-08; absence from search results is not proof - **REQUIRES INDIAN COUNSEL** to confirm none exists).

### 1.2 DPDP Rules 2025

- Notified 13 November 2025 (secondary: DSCI brief, Grant Thornton guide https://www.grantthornton.in/globalassets/1.-member-firms/india/assets/pdfs/privacy-compliance-guide-2025.pdf, both opened 2026-12-08). Primary gazette candidate https://www.meity.gov.in/writereaddata/files/259889.pdf returned 403. **UNVERIFIED against primary.**
- Rule 15 (transfer outside India), per secondary summaries: a Data Fiduciary may transfer personal data abroad only if it meets requirements the Central Government specifies by general or special order for making data available to a foreign State or entities under its control. Grant Thornton: "may transfer outside India only if data fiduciaries meet Central Government-specified requirements (pending notification)". I found NO such order. Exact Rule text: **UNVERIFIED**.
- Rule 13 (Significant Data Fiduciaries): DSCI summary says SDFs must "implement restrictions to prevent specified personal and traffic data from being transferred outside India". Grant Thornton: "data localisation ... apply only to significant data fiduciaries for certain sensitive data categories". This localisation applies only IF (a) GEPER is notified as an SDF and (b) a committee specifies the data. GEPER would plausibly be a candidate (sensitive/genetic data, volume) - **REQUIRES INDIAN COUNSEL**. Rule numbers differ between the Jan 2025 draft (Rule 12/14) and final (13/15); cite the final gazette only.
- Commencement: DSCI table lists Rule 15 and SDF provisions as effective 13 May 2027 (18 months). Another secondary source says 14 May 2027. Dates **UNVERIFIED**. Until then the SPDI Rules 2011 (IT Act s.43A) are reported to continue for sensitive personal data (Taxmann, secondary) - **REQUIRES INDIAN COUNSEL**, including whether SPDI Rule 7 (transfer only to equivalent protection + consent or contract necessity) binds GEPER today.

### 1.3 Is there a BLANKET localisation requirement for health data?

Finding: I found NO primary source establishing a blanket requirement that all health or genomic personal data be stored only in India. The DPDP Act is a negative-list regime for general personal data; Rule 13 localisation is conditional on SDF status and specification. I do not assert a blanket rule. However:
- Sector rules may add stricter limits (s.16(2)); several are unread (see below).
- Customers (hospitals, state agencies, ICMR-linked studies, tender documents) frequently contractually require India-only storage regardless of law. Treat India-only hosting as a COMMERCIAL requirement and design for it. Verify per customer.
- Conclusion for GEPER: hosting all patient-identifiable data in India is low regret, legally prudent and commercially expected, but "required by law today for all health data" is NOT established. **REQUIRES INDIAN COUNSEL.**

### 1.4 Sector and other rules

| Instrument | What I verified | Status |
|---|---|---|
| CERT-In Directions under IT Act s.70B(6), 28 Apr 2022 | Read primary PDF (https://www.cert-in.org.in/PDF/CERT-In_Directions_70B_28.04.2022.pdf, accessed 2026-12-08). Para (ii): "mandatorily report cyber incidents as mentioned in Annexure I to CERT-In within 6 hours of noticing such incidents or being brought to notice about such incidents" (incident@cert-in.org.in). Para (iv): "mandatorily enable logs of all their ICT systems and maintain them securely for a rolling period of 180 days and the same shall be maintained within the Indian jurisdiction." Para (i): sync clocks to NIC/NPL NTP. Para (iii): designate a Point of Contact. | VERIFIED text. Applicability to GEPER as a "body corporate": **REQUIRES INDIAN COUNSEL** (likely applies). Logs must stay in India even if other data does not. |
| ABDM Health Data Management Policy | Search (2026-12-08) found no explicit "within India" localisation clause in snippets; policy is a minimum-standards guidance document; PIB says federated architecture, and NHA onboarded a MeitY-empanelled cloud provider for ABDM IT solutions. Primary PDF (https://abdm.gov.in:8081/uploads/health_management_policy_bac9429a79.pdf) unreachable (connection refused). | **UNVERIFIED**; full text must be read, searching "outside India", "cross-border", "storage". Applies if GEPER integrates with ABDM as HIP/HIU or similar - **REQUIRES INDIAN COUNSEL**. |
| ICMR National Ethical Guidelines for Biomedical and Health Research Involving Human Participants (2017) | Search only (copy at https://ethics.ncdirindia.org/asset/pdf/ICMR_National_Ethical_Guidelines.pdf, not opened). ICMR press release 2019 says guidelines are mandatory for institutions/researchers (secondary snippet). Guidelines address biobanking, datasets and international collaboration. | **UNVERIFIED** on specific cross-border/genomic data clauses. Relevant if customers run research under ICMR rules. Also check ICMR/DHR and DBT biological data policy (a 2019 DBT draft exists: https://dst.gov.in/sites/default/files/Draft%201%20-%20Biological%20Data%20Policy.pdf, status unknown). **REQUIRES INDIAN COUNSEL** |
| MeitY cloud empanelment | Applies to GOVERNMENT procurement of cloud, not to private-hospital use. Page https://www.meity.gov.in/content/cloud-services returned 403. Secondary: Microsoft, Google and AWS each publish MeitY pages; E2E states it is MeitY-empanelled. | If GEPER sells to government hospitals/AIIMS/state health departments, an empanelled CSP is likely needed. **UNVERIFIED** current list; check meity.gov.in list. |
| Telemedicine, Clinical Establishments, DISHA | Not researched. DISHA (draft bill) was never enacted to my knowledge. | **UNVERIFIED** / **REQUIRES INDIAN COUNSEL** |
| Other | Genetic-testing specific rules (PCPNDT-type restrictions on prenatal use, Indian Biological Diversity Act for genomic material export) not researched. | **REQUIRES INDIAN COUNSEL** |

Questions for counsel (shortlist): (1) Is GEPER a Data Fiduciary or a Data Processor per customer? (2) SDF likelihood and localisation exposure; (3) SPDI Rule 7 position until DPDP s.16/Rule 15 commence; (4) ABDM obligations; (5) whether outbound variant queries to foreign databases are personal data transfers (section 3.5); (6) consent/notice wording for any foreign processing; (7) CERT-In applicability and who reports (GEPER vs. hospital).

---

## 2. India-region hosting options

Region existence checked on each provider's own docs page on 2026-12-08.

| Provider / region | Region exists? (source) | Multi-AZ / DR pairing in India | Managed PostgreSQL in India region | KMS / HSM with India residency | Encrypted object storage | Published attestations |
|---|---|---|---|---|---|---|
| AWS Mumbai `ap-south-1` | Yes, 3 AZs, enabled by default (https://docs.aws.amazon.com/global-infrastructure/latest/regions/aws-regions.html) | Hyderabad `ap-south-2` (3 AZs, opt-in required) gives an in-India second region | RDS/Aurora PostgreSQL: **UNVERIFIED** per-region feature check (generally available; confirm Multi-AZ, PITR, cross-region copy) | AWS KMS regional keys; CloudHSM. Region-level availability **UNVERIFIED**; multi-Region keys must be pinned to India regions only | S3 SSE-KMS: **UNVERIFIED** per region (expected) | Trust page https://aws.amazon.com/compliance/programs/ opened: lists ISO 27001, SOC 2, "MeitY" under Asia Pacific. Full empanelment blog: https://aws.amazon.com/blogs/publicsector/aws-achieves-full-empanelment-for-the-delivery-of-cloud-services-by-indias-ministry-of-electronics-and-information-technology (not opened, **UNVERIFIED** currency) |
| AWS Hyderabad `ap-south-2` | Yes, 3 AZs, opt-in (same page) | Pair with Mumbai | UNVERIFIED service parity (newer region; services may lag) | UNVERIFIED | UNVERIFIED | as above |
| Azure Central India | Yes, Pune, 3 AZs, paired with South India (https://learn.microsoft.com/en-us/azure/reliability/regions-list) | Zone-redundant in Central India; paired region South India (Chennai) has NO AZs. Also "India South Central" (Hyderabad, 3 AZs, paired with Central India) is listed; "West India" (Mumbai, no AZs, paired with South India) | Azure Database for PostgreSQL Flexible Server: **UNVERIFIED** per-region ZRS HA / geo-backup | Key Vault / Managed HSM: **UNVERIFIED** per-region | Blob with CMK: **UNVERIFIED** | Microsoft MeitY page https://learn.microsoft.com/compliance/regulatory/offering-meity-india (seen in search; says full accreditation Nov 2017; not opened in full). ISO/SOC: Service Trust Portal not opened, **UNVERIFIED** |
| Azure South India | Yes, Chennai, no AZs, paired with Central India (same page) | Single-zone only | UNVERIFIED | UNVERIFIED | UNVERIFIED | as above |
| Google Cloud Mumbai `asia-south1` | Yes, zones a, b, c (https://docs.cloud.google.com/compute/docs/regions-zones) | Delhi `asia-south2` gives in-India pair | Cloud SQL is listed by Google as available at launch in all regions (https://cloud.google.com/about/locations, "Last updated March 27, 2026"); India-specific HA/PITR features **UNVERIFIED** | Cloud KMS also listed as launched in all regions (same page); Cloud HSM India **UNVERIFIED** | Cloud Storage with CMEK: **UNVERIFIED** per region | MeitY page https://cloud.google.com/security/compliance/meity-india (seen in search, not opened). ISO/SOC: **UNVERIFIED** |
| Google Cloud Delhi `asia-south2` | Yes, zones a, b, c (same docs page) | Pair with Mumbai | Newer region; service parity **UNVERIFIED** (Google notes some products arrive within 6 months of launch) | UNVERIFIED | UNVERIFIED | as above |
| Oracle Cloud Mumbai `ap-mumbai-1` | Yes, 1 AD, 3 fault domains (https://docs.oracle.com/en-us/iaas/Content/General/Concepts/regions.htm) | Hyderabad `ap-hyderabad-1`, also 1 AD. Single AD means no zone-level isolation inside a region; DR relies on the second region | OCI Database with PostgreSQL: **UNVERIFIED** in India regions | OCI Vault: **UNVERIFIED** | Object Storage encryption: **UNVERIFIED** | Not opened. **UNVERIFIED** (MeitY, ISO, SOC) |
| Oracle Cloud Hyderabad | Yes (same page) | Pair with Mumbai | UNVERIFIED | UNVERIFIED | UNVERIFIED | UNVERIFIED |
| E2E Networks (India-HQ) | Site states "Data centres in Delhi and Chennai" (https://docs.e2enetworks.com/) | Delhi + Chennai could pair, but AZ model and cross-DC replication **UNVERIFIED** | Docs list "Managed PostgreSQL" DBaaS (docs.e2enetworks.com); HA/PITR details **UNVERIFIED** | Not listed on docs landing page; **UNVERIFIED** | "S3-compatible" Object Storage listed; SSE/CMK **UNVERIFIED** | Homepage (https://www.e2enetworks.com/) states "SOC2, ISO 27001, ISO 27017, ISO 27018, and PCI DSS compliant" and shows a "MeitY Empaneled" badge; E2E MeitY page https://www.e2enetworks.com/meity (seen in search). Certificates not opened: **UNVERIFIED** |
| Yotta (India-HQ) | Homepage lists NM1 Navi Mumbai ("Tier IV Gold Uptime Certified" claim), D1 Greater Noida (Tier III), G1 GIFT City (https://yotta.com/) | Navi Mumbai + Greater Noida physically separate; replication offering **UNVERIFIED** | Not seen. Shakti Cloud is GPU/AI-oriented; managed services sit under Yntraa Cloud. Managed PostgreSQL **UNVERIFIED** | UNVERIFIED | UNVERIFIED | Certification logos only, no text; MeitY not mentioned on page. **UNVERIFIED** |
| CtrlS (India-HQ) | Home page lists operating metros Mumbai, Chennai, Hyderabad, Noida, Bengaluru, Kolkata (https://www.ctrls.com/) | Multi-city DR is a core offering ("Disaster Recovery" listed); specifics **UNVERIFIED** | Not seen; IaaS/private cloud, managed DB **UNVERIFIED** | UNVERIFIED | UNVERIFIED | "Rated-4" claim self-reported, no rating body named; certifications page not opened; MeitY not mentioned. **UNVERIFIED** |
| Nxtra by Airtel / Tata Communications | Nxtra: 15 hyperscale DCs, 8 markets, 66 edge (figures inconsistent on page) (https://www.nxtra.in/). Tata Comm: MeitY page https://www.tatacommunications.com/cloud/compliance/meity seen in search, not opened | Multi-site DR plausible; **UNVERIFIED** | Nxtra is colocation, not managed DB. Tata managed PG **UNVERIFIED** | UNVERIFIED | UNVERIFIED | Nxtra page lists no certifications or MeitY. **UNVERIFIED** |

Cost: I did not open any provider pricing pages, so: **cost to be quoted / use each provider's pricing calculator.** No prices stated. Principal cost drivers: managed PostgreSQL instance class and storage (Multi-AZ roughly doubles compute cost), provisioned IOPS, backup storage and cross-region copy, inter-AZ and inter-region data transfer, egress, KMS key and request counts, WAF/load balancer hourly and request charges, log storage for 180+ day retention, support plan, and for Indian providers possible commitment minimums and managed-service fees.

### 2.1 Reading the table

- Hyperscalers give 3-AZ regions and a second in-India region (AWS Mumbai+Hyderabad, GCP Mumbai+Delhi, Azure Central India + India South Central (Hyderabad)). Azure's official pair for Central India is South India (no AZs). Oracle India regions have a single AD, so intra-region AZ failover is weaker.
- Indian providers may simplify procurement (rupee billing, MeitY badge for E2E) but managed Postgres, KMS and DR features must be proven in a proof of concept. Several attestation claims are marketing page text only.
- Candidate shortlist for a founder-approved PoC (proposal, not decision): AWS Mumbai (+Hyderabad DR) as the most feature-complete default; E2E Networks or a hyperscaler second option if government/MeitY positioning matters. This ranking is based on breadth of managed services I know generally, and is **UNVERIFIED** against current service-by-region lists.

---

## 3. Reference architecture for GEPER in India (proposal)

Applies to any provider above; names are generic. All values are proposals for founder and counsel review.

### 3.1 Topology
- Two India regions: Primary (Region A, 3 zones preferred) and DR (Region B). No resource, replica, backup copy, log copy or CMK may be created outside India. Enforce with provider policy guardrails (e.g. organisation-level region allow-list) - to be designed, not applied.
- Edge: DNS -> managed load balancer terminating TLS 1.2+ (TLS 1.3 preferred) with certificates from the provider certificate manager or ACME; HSTS; redirect HTTP to HTTPS. Replaces the "no TLS terminator" gap.
- WAF in front of the load balancer (managed rule set + rate limits + bot rules for login/upload endpoints). Provider CDN only if its edge/caching does not store PHI outside India - **REQUIRES INDIAN COUNSEL**; prefer no caching of authenticated responses.
- Private networking: VPC with public subnets (load balancer only), private app subnets (FastAPI containers), isolated data subnets (PostgreSQL, no internet route). Object storage reached through VPC endpoint. Egress through NAT with a destination allow-list (section 3.5). Admin access via SSO + bastion/session manager, no public SSH.
- Compute: containers (the compose services map to a managed container service or small cluster) across >=2 zones. Stateless app tier; workers for long-running genomic jobs.

### 3.2 Data layer
- PostgreSQL: managed, Multi-AZ (synchronous standby in a second zone), encryption at rest with customer-managed key, TLS enforced, automated backups with point-in-time recovery (PITR), 14-35 day retention (proposal), deletion protection, minor-version auto-patching in a maintenance window. Optional read replica in Region B (async) for DR.
- Object storage: private buckets only, SSE with CMK, versioning, object lock/immutability for backups and audit exports, lifecycle rules, bucket policy denying non-TLS and non-India-region replication. Cross-region replication only to Region B.
- Backups: encrypted DB snapshots and object versions copied to Region B on a schedule (daily snapshots plus continuous WAL/PITR where supported), keys in Region B KMS (separate CMK). Quarterly restore test with recorded evidence. Replaces the "no scheduled backups" gap.
- Pseudonymise at the application level: keep patient identifiers separate from variant data where practical (data minimisation).

### 3.3 Keys, secrets, identity
- KMS: one CMK per data class (database, object storage, backups, logs) per region, automatic rotation, key policies limiting admin vs. use, deletion waiting period. HSM-backed keys if the provider offers India-resident HSM (**UNVERIFIED** per provider). Document whether provider staff or foreign legal process could access keys (**REQUIRES INDIAN COUNSEL**).
- Secrets manager for DB credentials, API keys, signing keys; short-lived credentials where possible; no secrets in compose files or images; rotation schedule.
- IAM: least privilege, MFA for all humans, separate prod/non-prod accounts, no shared root usage, break-glass procedure.

### 3.4 Audit, logging, monitoring
- Application audit trail (who viewed/exported which case) written append-only to the DB and shipped to immutable storage.
- Platform logs: cloud control-plane audit, load balancer/WAF, VPC flow, DB, OS, container logs. Retain >=180 days rolling INSIDE India to satisfy CERT-In para (iv) (verified wording, section 1.4); a longer period (e.g. 1 year) is a proposal to align with customer contracts and counsel advice. Logs store region-pinned, KMS-encrypted, access-restricted.
- NTP: sync clocks to NIC/NPL-traceable sources (CERT-In para (i)); verify provider time service meets this.
- Monitoring/alerting: uptime checks, DB metrics (replication lag, storage, connections), error rates, WAF blocks, backup success, key-usage anomalies; on-call paging. Prefer in-India monitoring SaaS or provider-native tools; a foreign SaaS monitoring tool must receive no personal data (log scrubbing) and goes in the subprocessor register.
- Incident response: written runbook with a 6-hour CERT-In reporting clock (para (ii)), named Point of Contact registered with CERT-In (para (iii)), DPDP Board/principal breach notification process per final Rules (**REQUIRES INDIAN COUNSEL** for timing), contact tree for hospitals.

### 3.5 Cross-border data flow register (template) and known external lookups

GEPER performs outbound queries to public genomics resources. These are queries carrying variant identifiers (e.g. HGVS/genomic coordinates, rsIDs, gene symbols), not patient records. Must be assessed (and technically enforced) so that NO patient identifiers (name, MRN, DOB, phone, sample/accession IDs, free-text clinical notes, file names containing identifiers, IP/user-agent traceable to a patient, or rare-variant plus small-cohort combinations that could re-identify) leave India. Open questions for counsel: whether a variant identifier alone is "personal data" in context; risk for rare or private variants; whether batching a whole case's variants in one request creates re-identifying fingerprints. Note: the exact HTTP request contents above are not verified from GEPER's code in this task - confirm by code review before filling in.

| # | Destination (operator, country) | Purpose | Data sent (target: variant identifiers only) | Personal data? (assessment) | Mitigation | Legal basis / owner | Status |
|---|---|---|---|---|---|---|---|
| 1 | ClinVar / NCBI (NIH, USA) | Pathogenicity assertions | Variant ID / HGVS / coordinates | To assess; likely no direct identifiers | Allow-listed egress; strip headers; no case IDs in query strings; consider local mirror | TBD (counsel) | Open |
| 2 | gnomAD (Broad Institute, USA) | Population allele frequency | Coordinates/variant | To assess | As above; local gnomAD sites/VCF subset is a localisation-friendly option | TBD | Open |
| 3 | Ensembl (EMBL-EBI, UK; mirrors) | Annotation / VEP | Variant/gene IDs | To assess | As above; local VEP cache avoids outbound calls | TBD | Open |
| 4 | UniProt (EMBL-EBI/SIB/PIR) | Protein annotation | Gene/protein IDs (non-personal) | Likely no | Allow-list | TBD | Open |
| 5 | ClinGen (USA) | Gene-disease validity, dosage | Gene symbols / variant | To assess | As above | TBD | Open |
| 6 | MaveDB (USA) | Functional assay scores | Variant/gene IDs | To assess | As above | TBD | Open |
| 7+ | Any other (e-mail/SMS, error tracking, analytics, LLM APIs, CDN, fonts) | Operational | Must be NONE of patient data | Assess | Block by default | - | Open |

Controls to implement (proposal): central outbound-lookup gateway in India that is the only egress path, builds queries from an allowed schema (identifier fields only), logs every outbound request (retained in India), blocks unknown domains, applies rate limiting and jitter, and prefers caching or local mirrors (ClinVar, gnomAD, Ensembl VEP cache, UniProt) so fewer queries leave India. Run a red-team test: seed a synthetic patient with sentinel strings and confirm none appear in egress logs. Re-assess whenever a new lookup is added (change-control gate).

### 3.6 Subprocessor register (template)

| Subprocessor | Service / purpose | Data categories | Processing location(s) | Cross-border? | Contract / DPA signed | Security attestations (link, expiry) | Sub-sub-processors | Date added / reviewed | Owner |
|---|---|---|---|---|---|---|---|---|---|
| (cloud provider) | Compute, DB, storage | PHI, genomic data (encrypted) | Region A, Region B (India) | No | to do | ISO 27001 / SOC 2 / MeitY, verify | per provider list | | |
| (e-mail/SMS provider) | Notifications | Contact data, no clinical content | verify | verify | to do | | | | |
| (monitoring/error tracking) | Telemetry | Must be scrubbed | verify | verify | to do | | | | |
| (payment / support / identity) | | | | | | | | | |

### 3.7 RPO/RTO proposals (PROPOSALS, not commitments)

| Failure | Proposed RPO | Proposed RTO | Mechanism |
|---|---|---|---|
| Instance/AZ failure | ~0 (synchronous standby) | <= 15 min | Multi-AZ DB failover, multi-zone app |
| Data corruption / human error | <= 5 min (PITR) | <= 4 h | PITR restore to new instance |
| Region loss | <= 1 h (async replica / frequent WAL copy) | <= 8 h (warm standby) or 24 h (backup-restore) | Region B replica or restore from cross-region backup |
| Object storage loss | <= 15 min (replication) | <= 4 h | Versioning + replication |
Choose tier after cost quote and customer contracts; tabletop test twice a year.

---

## 4. Phased implementation plan and operational checklist

**GOVERNANCE RULE: NOTHING is to be migrated, deployed, provisioned, purchased or contacted (no cloud accounts opened, no vendor sales contact, no data moved, no DNS changes) without explicit founder approval at each phase gate. This document authorises nothing.**

### Phase 0 - Decisions and legal (no infrastructure)
- [ ] Founder approval to start Phase 0 and budget for counsel.
- [ ] Engage Indian counsel with the questions in section 1.4; obtain written view on localisation, SDF risk, SPDI Rule 7, ABDM, ICMR, CERT-In, controller/processor role.
- [ ] Read primary texts that were unreachable: DPDP Act s.16, final Rules gazette (Rules 13, 15, commencement), ABDM HDM Policy, ICMR 2017 guidelines.
- [ ] Inventory data classes and flows in the current docker-compose deployment; confirm where it runs today.
- [ ] Populate cross-border register (3.5) from a code review of every outbound call.
- [ ] Collect customer contract/tender localisation requirements.
GATE 0: founder sign-off on requirements.

### Phase 1 - Provider evaluation (still no production)
- [ ] Request written quotes ("cost to be quoted") from 3 shortlisted providers; ask for current service-by-region lists, DPA, attestations, MeitY letter, sub-processor list, India-resident KMS/HSM details, support terms.
- [ ] Verify each UNVERIFIED cell in section 2 from provider documents.
- [ ] Score on: managed PG with PITR/Multi-AZ, in-India DR pair, KMS, attestations, cost, support, exit/portability.
GATE 1: founder selects provider and approves a small PoC budget.

### Phase 2 - Landing-zone PoC (synthetic data only)
- [ ] Separate account/subscription, region allow-list guardrail, MFA, budgets and alerts.
- [ ] IaC for VPC, LB+TLS, WAF, managed PG, buckets, KMS, secrets, logging.
- [ ] Deploy GEPER with synthetic data; run outbound gateway and sentinel egress test.
- [ ] Restore drill and failover drill; measure real RPO/RTO.
GATE 2: security review, counsel review, founder approval.

### Phase 3 - Production migration (founder-approved window)
- [ ] Migration runbook, rollback plan, customer notice, freeze window.
- [ ] Encrypted transfer of data, checksum verification, parallel run, cutover, decommission and secure erasure of the old environment.
- [ ] Enable scheduled backups, monitoring, alerting, on-call.
GATE 3: founder go/no-go.

### Phase 4 - Steady state
- [ ] Quarterly restore test; semi-annual DR test; annual pen-test; key rotation review.
- [ ] Review registers (subprocessor, cross-border) quarterly and on every change.
- [ ] Track DPDP commencement (reported 13 May 2027 - verify) and any s.16 notification or Rule 15 order; track SDF notification.
- [ ] Re-verify provider attestations annually.

### Operational checklist (steady state)
- [ ] All data stores, backups, replicas and logs located only in approved India regions (automated policy check)
- [ ] TLS everywhere; certificates auto-renewing; WAF enabled
- [ ] DB Multi-AZ, PITR on, encrypted; backups copied to Region B; last restore test date recorded
- [ ] KMS keys rotating; secrets rotated; no long-lived static credentials
- [ ] Logs retained >=180 days in India (CERT-In); NTP compliant
- [ ] CERT-In Point of Contact registered; 6-hour incident runbook tested
- [ ] Outbound lookups only via gateway; no patient identifiers in egress logs
- [ ] Subprocessor register and DPAs current
- [ ] Access reviews, MFA, break-glass tested
- [ ] Counsel review dates logged

---

## 5. Sources (access date 2026-12-08)

Opened and read: CERT-In Directions PDF (cert-in.org.in); AWS Regions doc; Azure regions list (learn.microsoft.com); Google Cloud locations and regions-zones pages; Oracle regions doc; AWS compliance programs page; E2E homepage and docs; Yotta, CtrlS, Nxtra homepages; DSCI DPDP Rules brief; Grant Thornton privacy guide (secondary).
Blocked/not opened: indiacode.nic.in Act PDF, meity.gov.in (Act, Rules gazette, cloud empanelment page), abdm.gov.in, dpdpa.com, ICMR guideline PDF, provider trust/pricing portals (Azure Service Trust Portal, Google, Oracle, Tata Communications, E2E certificates).

## Addendum: what GEPER's outbound lookups send (code-verified 2026-12-08)

Read from `geper/pipeline/gnomad/provider.py` (`_post`), `geper/annotation/indigenomes.py` and a grep of every `requests.get/post` in
`geper/pipeline` and `geper/annotation`:

* gnomAD: a GraphQL query whose only variables are `variantId` (chrom-pos-ref-alt) and `datasetId`.
* IndiGenomes: a POST whose body is `{"Name": <name>}` (a gene or variant query string, see the function's callers to confirm which).
* ClinGen, MaveDB, InterPro, UniProt, AlphaFold, ERepo: gene, protein or variant identifiers in the URL or query.
* No patient, sample, case or order identifier appears in any of these request builders. A grep for `patient`, `sample_id` and `case_id`
  in the provider modules found none.

**What this does and does not establish.** It shows the code does not transmit patient identifiers to those services. It does **not**
settle whether a genomic variant coordinate sent from a hospital's network address is personal data, or whether querying a US-hosted
service is a "transfer" for DPDP purposes. A rare variant can be identifying in combination, and the destination server sees the
sender's IP address. **REQUIRES INDIAN COUNSEL.** Engineering options that avoid the question, none implemented here: host the
reference datasets (ClinVar, gnomAD subsets, ClinGen) inside the India deployment so no variant query leaves it; or route lookups
through an India-hosted proxy that strips the sender address. Each has licensing and cost implications to assess first.
