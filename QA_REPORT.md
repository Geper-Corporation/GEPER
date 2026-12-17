# GEPER QA audit, 2026-12-17

Branch `qa/audit-2026-12-17`, cut from `origin/master` at `0652739` (2026-12-15, "Point GEPER at Geper-Corporation and
fetch the portal from a private repository (#180)"). No application source was changed: this branch adds only
tests, configuration and this report. Every test ran against disposable local Postgres containers with synthetic
people planted by the tests, or against public GIAB HG002 data. Nothing touched production, a staging system or real
patient data. The Docker containers already running on the machine (`geper-demo-*`, `geper-val-*`,
`geper-clinical-*`, `geper-processing-*`) were neither used nor stopped, because their data is unknown.

"Ran" below means the command was executed and its output read. Anything not executed is in
[What could not run](#what-could-not-run-and-why).

## Summary

**No Critical findings. Three High findings:**

1. **QA-F05: the NCBI API key, the contact e-mail and the variant being searched are written to the logs in
   plaintext** whenever a ClinVar, dbSNP or PS1/PM5 request fails. The exception text contains the full request URL.
   The code already strips that URL from the *raised* error but logs it two lines earlier.
2. **QA-F03: on minus-strand transcripts, GEPER writes every deletion and insertion as `delins`.** For example it
   writes `c.199_201delinsC` where HGVS requires `c.199_200del`. The base change is equivalent, but the string is
   non-standard on roughly half of all genes. Anything that matches evidence by HGVS string will not recognise it.
3. **QA-F01: the database image that will hold every patient record (`pgvector/pgvector:0.8.1-pg16`, pinned by
   digest) carries 20 CRITICAL and 182 HIGH OS-package CVEs.** 17 of the CRITICAL ones have a fix, including OpenSSL
   (`libssl3`, CVE-2026-31789), which the database uses for its mandatory TLS. The application base image
   (`python:3.12-slim-bookworm`) carries 5 CRITICAL CVEs.

**Isolation passed.** Hospital B never reached hospital A's data, and no patient reached another patient's data. This
was tested across all 248 parameterised operations, with real planted identifiers for every resource type and a
positive control proving the identifiers were live. The patient-portal E2E (Playwright + axe-core) passed with zero
serious or critical accessibility violations on 10 pages. A 60-second load test made 4,655 requests with 0 errors.
On GIAB HG002 (chr20:10.0–10.5 Mb), GEPER's own BWA + FreeBayes stage scores precision 0.9968, recall 0.9936 and
F1 0.9952 with rtg vcfeval.

The Medium findings are about clinical correctness rather than security:
- a VAF outside [0, 1] or not finite is reported as a found allele fraction (QA-F06);
- HGVS indels are not 3'-shifted and duplications are written as insertions (QA-F04);
- staff responses that carry patient data have no `Cache-Control` (QA-F10);
- the VEP stage reports the most severe transcript, not MANE Select: on real HG002 calls that was a different transcript
  and HGVS for 43 of 344 variants, including 2 reported as missense where the MANE Select transcript is intronic (QA-F11);
- the ACMG points-to-class boundaries are not pinned by any test: moving the Likely Pathogenic cut-off from 6 to 7
  points leaves all 1,363 ACMG tests passing (QA-F12; this branch adds the missing test);
- the ML stack (transformers 4.56.2, torch 2.7.1) has known advisories (QA-F02).

**What runs in CI from this branch:** the property tests (`qa/property`, job `qa-pipeline-tests`) and the
authorisation matrix (`qa/api_fuzz`, job `qa-clinical-api-tests`), both added to `.github/workflows/pytest.yml`. The
heavier audit tooling (E2E, ZAP, load, GIAB/VEP, mutmut, Schemathesis) lives in `audit/2026-12-17/` and is re-run by
hand; see [STEP 2](#step-2-tests-coverage-mutation).

## Repository map (STEP 0)

| Component | What it is | Python files (tests) | Lines |
|---|---|---|---|
| `clinical/` | FastAPI clinical API (`clinical/app.py`): hospital staff routes (`/clinic`, `/lab`, `/review`, `/admin`, `/exceptions`), patient portal (`/portal`), auth/MFA/sessions, tenancy, audit. Postgres via `clinical/schema.sql` | 501 (371) | 226k |
| `geper/` | Genomic interpretation engine: VCF parsing, normalisation, HGVS, ACMG/AMP rules (`pipeline/acmg_rules.py`), evidence clients (ClinVar, dbSNP, gnomAD, Ensembl), ML models, report builder; FastAPI engine API (`geper/api/main.py`) | 737 (416) | 222k |
| `kim_pipeline/` | FASTQ→VCF bioinformatics pipeline: QC, BWA/minimap2 alignment, FreeBayes calling + bcftools filter, VEP stage, ACMG classifier; its own API | 181 (96) | 49k |
| `bridge/` | glue between the pipeline and the engine (`combined_pipeline.py`) | 14 (7) | 4k |
| `shared/` | process control, the per-test timeout plugin, cross-package helpers | 20 (11) | 6k |
| `soma-chatbot/` | patient-facing assistant service and voice services | 59 (16) | 13k |
| `scripts/`, `deployment/`, `docker-compose.*.yml` | CI sharding, migration rehearsal, AWS/onsite deployment, staff-portal nginx | | |
| Hospital (staff) portal | NOT in this repository: fetched from a private release (`deployment/staff-portal/PORTAL_RELEASE`) | | |
| Patient portal | separate repository (`patient-geper`, React/Vite), served under `/app` from the API's origin | | |

Data flow: FASTQ → `kim_pipeline` (QC → BWA → FreeBayes → bcftools norm/filter → VEP) → VCF → `geper` engine
(parse → normalise → evidence → ACMG → report) → `clinical` (orders, samples, review/sign-off, release) → patient portal.

## Findings

Ranked by patient-safety and privacy impact first, then by likelihood. The code defects found by the property and API
tests (QA-F03, F04, F05, F06, F07, F09, F10) each have a test on this branch marked `xfail(strict=True)` that names
the finding, so a fix shows up as an XPASS that has to be acknowledged. The genomic-benchmark findings (QA-F11, F14,
F21) are reproduced by the `audit/2026-12-17/giab` scripts.

| ID | Sev. | Area | Location | How to reproduce | Suggested fix |
|---|---|---|---|---|---|
| QA-F05 | **High** | Privacy / secrets in logs | `geper/database/clinvar_client.py:768`, `:774-777`; `geper/database/dbsnp_client.py:590`, `:596`; `geper/pipeline/ps1_pm5/lookup.py:350`, `:353` | `pytest qa/property/test_prop_privacy.py -rxX` (P2 is xfail). A transport returning HTTP 500 makes the retry loop log `ClinVar request attempt 1 failed: 500 Server Error ... for url: https://eutils.ncbi.nlm.nih.gov/...esearch.fcgi?db=clinvar&term=<variant>&email=<contact>&api_key=<key>`. The final "failed after 3 attempts" warning repeats it with `exc_info` (traceback). | Never format the exception into the log: log `type(exc).__name__` and the status code only, and drop `exc_info` (or pass a sanitised exception). Add a `logging.Filter` on the `geper` logger that redacts `api_key=`, `email=` and `term=` query values. Rotate the NCBI key if logs were shipped anywhere. |
| QA-F03 | **High** | Clinical correctness / report nomenclature | `geper/pipeline/hgvs_utils.py:236-246` (`to_hgvs_c` reverse-complements REF/ALT, so the VCF anchor base moves to the 3' end), `:174-192` (`_format_variant_description` only recognises prefix-anchored del/ins) | `pytest qa/property/test_prop_hgvs.py -k H5 -rxX`. On a minus-strand transcript, VCF `GAT>G` gives `NM_000000.1:c.199_201delinsC` (correct: `c.199_200del`), and `G>GAC` gives `c.201delinsGTC` (correct: `c.200_201insGT`). The plus strand is correct (`c.101_102del`). H5's sequence-equivalence property passes, so the bases are right and the notation is wrong. | On the minus strand, trim the shared anchor base (now a suffix) before formatting, or format in genomic orientation and then map the span. Then apply the 3' rule on the transcript (see QA-F04). Re-check every consumer that matches by HGVS string. |
| QA-F01 | **High** | Infrastructure / supply chain | `docker-compose.clinical.yml` database image `pgvector/pgvector:0.8.1-pg16@sha256:33198da2…` (CI uses the same digest); app base `python:3.12-slim-bookworm@sha256:782412e8…` | `trivy image <image>`. Database image: CRITICAL 20 (17 fixable), HIGH 182 (97 fixable), including `libssl3` CVE-2026-31789 (fix 3.0.19-1~deb12u2), `perl` CVE-2026-13221 and Go `stdlib` CVE-2025-68121. App image: CRITICAL 5 (3 fixable). Full list: `audit/2026-12-17/STATIC_FINDINGS.md`. Reachability was not tested. | Rebuild on a current patch release of both images, pin the new digest, and add an image scan with a CRITICAL-with-fix gate to CI. |
| QA-F06 | Medium | Clinical correctness / VCF ingestion | `geper/pipeline/vcf_parser.py:285-305` (AD), `:321-329` (FORMAT/AF) | `pytest qa/property/test_prop_vcf_parser.py -k V4 -rxX`. `AD=10,-5` gives VAF −1.0, `AD=-5,10` gives 2.0, and `AF=1.7`, `nan` or `inf` is accepted. Each is reported with status FOUND and goes to the report's VAF and low-VAF verification wording. | Reject negative AD entries. Require `0 ≤ value ≤ 1` and `math.isfinite`, else return an ERROR state as the code already does for malformed AD. |
| QA-F10 | Medium | Privacy / caching | staff routers use `BoundedBodyRoute` (`clinical/clinic_endpoints.py:262`, `clinical/review_endpoints.py:120`, `clinical/workflow_endpoints.py:254`); only the portal uses `PrivateRoute` with `Cache-Control: no-store` (`clinical/route_classes.py:69-72`, `clinical/portal_endpoints.py:132`); nginx `location /` adds no Cache-Control (`deployment/staff-portal/templates/staff-portal.conf.template:71-73`) | `pytest qa/api_fuzz/test_authz_matrix.py -k M4 -rxX`. These return 200 with no Cache-Control header at all: `GET /clinic/patients/{id}`, `/clinic/orders/{id}`, `/lab/samples/{id}`, `/review/reports/{id}`, `/review/reports/{id}/document` and `/clinic/patients/{id}/genome/results`. | Send `Cache-Control: no-store` on every authenticated response (middleware, or `PrivateRoute` for the staff routers too). Add `add_header Cache-Control "no-store" always;` to the API location in nginx as a second layer. |
| QA-F04 | Medium | Clinical correctness / HGVS | `geper/pipeline/hgvs_utils.py:174-192` | `pytest qa/property/test_prop_hgvs.py -k H3 -rxX`. Deleting one CA from `GCACACAT` (VCF `GCA>G` at 1) gives `g.2_3del`; HGVS requires `g.6_7del`. Inserting CA into `GCACAT` gives `g.1_2insCA`; HGVS requires `g.4_5dup`. biocommons/hgvs parses both forms (H2 passes), so this is the 3' rule and dup-over-ins, not validity. | Right-shift indels to their 3'-most position on the reference (genomic for g., transcript orientation for c.) and emit `dup` when the inserted sequence equals the adjacent 5' sequence. biocommons/hgvs `Normalizer(shuffle_direction=3)` is a reference implementation. |
| QA-F12 | Medium | Clinical correctness / test gap (ACMG classification) | `geper/pipeline/acmg_rules.py:4249-4258` (the class thresholds of `ACMGRuleEngine._combine`) | The thresholds are correct today (Tavtigian et al. 2020: P ≥ 10, LP 6–9, VUS 0–5, LB −1 to −6, B ≤ −7), but no test pins them. mutmut, with the combiner's 3 direct test files as the killer set, left `net >= 6` → `>= 7`, `net <= -7` → `< -7`, `net <= -1` → `<= -2` and `classification = "Likely Pathogenic"` → `None` alive. Applying each boundary mutant by hand and running **all 53 ACMG-related test files (1,363 tests)** gives 1,363 passed every time. A one-point drift that turns Likely Pathogenic into VUS for every variant at exactly 6 points would ship green. `qa/property/test_prop_acmg_boundaries.py` (this branch) passes on the real code and fails on each of the three mutants. | Adopt that test, or an equivalent table test for every net score from −12 to +14, into `geper/tests`. |
| QA-F11 | Medium | Clinical correctness / annotation | `kim_pipeline/pipeline/vep/stage.py:366-412` (`_parse_csq` keeps the single most severe CSQ entry across all transcripts; MANE Select and canonical are never consulted) | Real Ensembl VEP (release 115, REST, GRCh38) for the 1,038 HG002 PASS calls, read by GEPER's own `_parse_vep_vcf` (`audit/2026-12-17/giab/vep_rest_to_vcf.py`, then `audit/2026-12-17/giab/vep_check.py compare`). 344 variants have a MANE Select annotation with an HGVSc. For **43 (12.5%)** GEPER reports another transcript, and its HGVS c. differs in all 43. The consequence differs in 15: 2 × `missense_variant` where MANE says `intron_variant`, 6 × `3_prime_UTR_variant` vs intron, 5 × `non_coding_transcript_exon_variant` vs intron, 2 × intron vs upstream. HGVS p. differs in 3. Example: chr20:10043652 CT>C is reported as `ENST00001113427.1:c.*523del` (3' UTR) while MANE Select `ENST00000378392.6` gives `c.546+354del` (intron). The ACMG gates use kim's own consequence, not this one (`kim_pipeline/pipeline/annotation/stage.py:670-680`), so the impact is on the reported HGVS, gene and transcript. | Prefer the MANE Select (then canonical) transcript for the reported HGVS and consequence. Keep the most-severe term as a separate field. |
| QA-F02 | Medium | Dependencies | `geper/requirements.txt` (transformers 4.56.2, torch 2.7.1) | `pip-audit -r geper/requirements.txt`: transformers 4.56.2 has 13 advisories (e.g. CVE-2026-4372, CVE-2026-5241, CVE-2026-9856, CVE-2026-80047; the model-loading deserialisation class). torch 2.7.1 has CVE-2026-24747 (fix 2.10.0) and four Medium/Low CVEs. The clinical lock files are clean. | Upgrade within what the pinned model weights allow. Load weights only from pinned local paths with `weights_only=True` / safetensors. |
| QA-F09 | Low | Correctness / contig names | `geper/pipeline/hgvs_utils.py:120-122`, `geper/pipeline/ensembl/provider.py:56`, `geper/pipeline/sequence_context.py:361`, `geper/pipeline/offline_bundle.py:88`, `geper/pipeline/conservation/utils.py:39`, `geper/models/alphamissense.py:179` | `pytest qa/property/test_prop_chrom_naming.py -rxX`. Lower-case `chrx`, `x`, `chrm` and `m` are not mapped: hgvs_utils finds no RefSeq accession for them, and the AlphaMissense catalogue key becomes `chrm`, so the lookup silently returns nothing. Upper-case and `chr`-prefixed names are fine everywhere. | One shared contig normaliser (case-insensitive, `M`/`MT` → `MT`), used by all six places. |
| QA-F07 | Low | HGVS | `geper/pipeline/hgvs_utils.py:204-209` | `to_hgvs_g('MT', 8993, 'T', 'G')` gives `NC_012920.1:g.8993T>G`; HGVS uses `NC_012920.1:m.8993T>G`. Note that the validator in the same file already knows the `m` kind (`:331`). | Use `m.` when `is_mitochondrial_chrom(chrom)`. |
| QA-F08 | Low | API contract | 58 operations, see `schemathesis_failures.json` (re-run `$RUN schemathesis`) | Schemathesis, 25 examples/op over 213 operations: 43 undocumented 400s (e.g. `GET /exceptions/orders/{order_id}` answers `400 Invalid order_id: 0`), 12 of them with a body that violates the 400 schema; 8 undocumented 404s (`/clinic/patients/{id}/genome/*`); 5 × 422 whose `detail` is a list where the schema says string (`PATCH /admin/organisation`, `PATCH /admin/users/{user_id}`, `POST /admin/invitations`, …); 2 × 403, 1 × 409, 1 × 429 (`DELETE /portal/phone`), 1 × 503 (`GET /review/final-artifacts/reconciliation`, "ArtifactStoreNotConfigured", expected in a test environment). The 4 × 401 on `/portal/me/reports/{id}` are deliberate (QA-F20). No unhandled 500 anywhere. | Declare the real responses (`responses=` on the routes, or a shared error model), and make `NoEchoRoute`'s 422 body match the declared schema. This lets clients and the OpenAPI contract be trusted. |
| QA-F13 | Low | HTTP security headers | API responses (`/`, `/healthz`, JSON routes) carry none of `X-Content-Type-Options`, `X-Frame-Options`, `Permissions-Policy` or COOP/COEP/CORP; `deployment/staff-portal/templates/security-headers.inc.template` adds them only behind the staff-portal nginx | OWASP ZAP 2.17.1 baseline against the local site (bundle + real API): 0 FAIL, 7 WARN: anti-clickjacking (Medium), CSP without fallback directive (Medium), X-Content-Type-Options, Permissions-Policy, COEP/COOP/CORP (Low). The bundle was served by the audit's own helper, so its headers say nothing about the patient portal's production proxy. | Set the headers in the app (a small middleware) so they hold whichever proxy is in front. In the patient portal's proxy, send `frame-ancestors 'none'` in a CSP header (a `<meta>` CSP cannot carry it). |
| QA-F14 | Low | Pipeline output validity | `kim_pipeline/pipeline/variant_calling/stage.py` writes FreeBayes' header unchanged | EBI vcf-validator 0.11.0 on the HG002 run: `variants.vcf` and `filtered_variants.vcf` are "not valid" (error `FORMAT GQ metadata Type is not Integer`: FreeBayes declares GQ as Float), plus 20 warnings "Reference and alternate alleles do not share the first nucleotide" in the filtered output. REF matches the reference 1038/1038 (vcf_assembly_checker and `bcftools norm -c w`). | Rewrite the GQ header line to `Type=Integer` and round the values, or document the deviation. Strict downstream consumers (LIMS, submission) will reject the file. |
| QA-F19 | Low | Annotation (latent) | `kim_pipeline/pipeline/vep/stage.py:348-349` | `_parse_vep_vcf` keeps only the first ALT of a multi-allelic record but picks the most severe CSQ entry across all alleles, so the annotation of ALT2 can be reported under ALT1. The calling stage splits multi-allelics first (`variant_calling/stage.py:229-233`), but when `bcftools norm` fails or is missing it continues with the raw VCF (`:264-271`). | Match CSQ entries to the record's ALT via the `Allele` field, or refuse multi-allelic input to the VEP stage. |
| QA-F21 | Low | Annotation | `kim_pipeline/pipeline/vep/stage.py:92-131` (`_SEVERITY_ORDER`) | VEP 115 emits `splice_polypyrimidine_tract_variant` (18 CSQ entries on the HG002 region); `_SEVERITY_RANK` lacks it, so it ranks below every known term, even `intergenic_variant`. Also absent, and emitted by current VEP: `splice_donor_5th_base_variant`, `splice_donor_region_variant`. | Add the current Sequence Ontology terms in Ensembl's own severity order, and test that every term VEP can emit is ranked. |
| QA-F22 | Low | Test infrastructure (flaky) | `clinical/tests/migration_db.py:112` | Two migration tests (`test_rem_0012_0013_upgrade_and_recovery`, `test_stab_data11_database_authenticated_isolation`) each hung for more than 300 s in `DROP DATABASE ... WITH (FORCE)` during scratch-database teardown when run as part of a full shard, and passed in under 2 s alone. | Set `lock_timeout`/`statement_timeout` on the admin connection, and on timeout log `pg_stat_activity` and `pg_locks` for the database, so the blocker is named instead of a silent 300 s hang. |
| QA-F15 | Low | Test strength (mutation testing) | see [mutation testing](#step-2-tests-coverage-mutation) | mutmut 3.10: `variant_normalization.py` has 80/424 mutants surviving (score 81%), including the suffix-trim loop condition (`len(alt) > 1` → `> 2`), the truncated-reference-window check (`or` → `and`), and off-by-one changes to the window start and the `max_shift_bp` boundary. `ACMGRuleEngine._combine`: 40/140 survive (71%). Most are trace-text mutants, but the boundary mutants are QA-F12. `clinical/password_policy.py`: 0 survived; every mutant in the runtime check was killed or timed out (120), and the 96 with no covering test are all in the offline blocklist-rebuild CLI (`main`, `derive_entries`, `render_blocklist`). | Add example tests for each surviving mutant listed in the run's `mutmut_survivors.txt` (no oracle work needed: each is a one-line behaviour). |
| QA-F16 | Low | Parsing hardening | `clinical/patient_summary_pdf.py:49`, `geper/report/pdf_escape.py:45`, `geper/utils/ncbi_eutils.py:16`, `geper/pipeline/uniprot/bootstrap.py:59`, `geper/pipeline/orphanet/utils.py:13`, `scripts/ci_shard.py:114` | semgrep `use-defused-xml` (ERROR) and bandit B314/B405. `xml.etree` on remote XML (NCBI E-utilities, UniProt, Orphanet). Modern expat is not vulnerable to XXE by default, but entity-expansion DoS remains. | `defusedxml.ElementTree` for anything fetched over the network. |
| QA-F17 | Low | Container hardening | `Dockerfile`, `Dockerfile.bridge-ready`, `clinical/Dockerfile`, `deployment/hyena-dna/Dockerfile` (DS-0002 root user); `clinical/Dockerfile:48`, `Dockerfile.bridge-ready:42` (`:latest`) | `trivy config .`. The production compose sets a non-root user; the image defaults do not. | Set a `USER` in the Dockerfiles and pin tags or digests. |
| QA-F18 | Info | API behaviour | `GET /lab/samples/{sample_id}/qc-corrections` | Hospital B gets `200 []` for hospital A's real sample id, and the same for a non-existent id. Nothing leaks (the DAO filters by the session's organisation), but the route answers 200 where its siblings answer 404. | Return 404 when the sample is not visible, as the other `/lab/samples/{id}/*` routes do. |
| QA-F20 | Info | API contract (patient portal) | `clinical/portal_endpoints.py:736-749` (route declaration), rationale at `:765-785` | Schemathesis: with a valid patient session, id `0` gets `401 Authentication failed.`, which is not among the documented responses. `pytest qa/api_fuzz/test_authz_matrix.py -k M5`: the id `0`, a malformed id, an unknown UUID and another patient's real report id all get a response byte-identical to an anonymous request's, and the session stays valid. This is the deliberate design: "my own report exists but is not released" must not leak. | Only add the 401 to the route's `responses=` so the contract matches. Keep the behaviour. |

The 332 bandit results, 33 semgrep results, 18 trivy misconfigurations, 10 trivy dependency CVEs and 34 gitleaks
default-rule hits are each listed with file:line in [`audit/2026-12-17/STATIC_FINDINGS.md`](audit/2026-12-17/STATIC_FINDINGS.md).
The triage of those not promoted to a finding is under [STEP 1](#step-1-static-analysis-and-scans).

## Fix status

Fixed on two branches after this report was written. The High findings are on `fix/qa-high-findings`, and everything else is on
`fix/qa-smaller-findings`, which is stacked on it. The finding rows above are left as found. Where a fix changed behaviour, the
audit test that recorded the defect (a strict xfail) now passes and has lost its marker.

| ID | Status | What changed |
|---|---|---|
| QA-F01 | Fixed | Database image `pgvector/pgvector:0.8.7-pg16-bookworm@sha256:484e8380…` and Python base `python:3.12-slim-bookworm@sha256:44cf1793…` in compose, Dockerfiles and CI (trivy: pgvector CRITICAL 20 → 4, none of them in PostgreSQL; CVE-2026-31789 gone). Existing databases may need `ALTER EXTENSION vector UPDATE;`. |
| QA-F05 | Fixed | The ClinVar, dbSNP and PS1/PM5 retry logs name only the exception type and HTTP status (`utils/ncbi_eutils.describe_request_error`), with no `exc_info`, so the URL carrying `api_key=`, `email=` and `term=` is never logged. Rotating the NCBI key, if logs were shipped anywhere, is an operator step. |
| QA-F03 | Fixed | Minus-strand `c.` deletions and insertions are described as `del` / `ins` (H5 passes). |
| QA-F06 | Fixed | A negative AD count, and a FORMAT/AF that is not finite or not within 0–1, give an ERROR VAF state. |
| QA-F10 | Fixed | `StaffPrivateRoute` sends `Cache-Control: no-store` on every `/clinic`, `/lab` and `/review` answer, refusals included. The portal genome routes now use `PrivateRoute` (they were missed). The staff-portal nginx adds `no-store` to any API answer that has no Cache-Control. |
| QA-F04 | Fixed | With the reference available (the normalisation stage), `to_hgvs_g` describes an indel at its HGVS 3' position and a repeat insertion as `dup`. Without a reference it keeps the VCF-position form. |
| QA-F12 | Fixed | `geper/tests/test_acmg_class_boundaries.py` pins every class threshold (all net scores −12..14, each side of each boundary, mixed strengths). |
| QA-F11 | Fixed | The VEP stage and the annotation stage report the MANE Select transcript, else the canonical one, else the most severe (`kim_pipeline/pipeline/vep/csq.py`). The most severe consequence is kept in its own field. |
| QA-F02 | Partly fixed | Every `torch.load` now passes `weights_only=True` explicitly (the torch 2.7.1 default, now independent of the version). The torch and transformers upgrade is not done: it changes the pinned model stack (`requirements-model-stack.lock`), and checking it needs the model weights and a run of the model-backed tests, neither of which was available here. |
| QA-F09 | Fixed | One normaliser, `geper/pipeline/contig_names.py`, used by all six sites. Lower-case names map correctly. |
| QA-F07 | Fixed | Mitochondrial variants are written `NC_012920.1:m.` |
| QA-F08 | Fixed | All 65 failures of the 2026-12-17 run are addressed by declarations, and no route answers differently. The 422s that answer both a string and a list declare `UnprocessableResponse`. FastAPI's body-parse 400 now carries `code: invalid_json` (so it matches the coded 400 models), and every route with a body declares it. The per-route 400/401/403/404/409/429/503 answers are listed in `clinical/openapi_contract.py`, where a test checks each entry against a mounted route. The inbox route's 400 is declared with the model it really sends. A full Schemathesis re-run is in the test notes of the fix PR. |
| QA-F13 | Not changed (by design) | Founder decision AUTH-11 (`docs/DEPLOYMENT_SECURITY_HEADERS.md`): security headers are the reverse proxy's job, and the app sets only `Cache-Control`. The staff-portal proxy already sends them. The patient portal's production proxy must send `X-Content-Type-Options`, `Permissions-Policy` and a CSP header with `frame-ancestors 'none'`, which is a deployment check rather than a code change. |
| QA-F14 | Fixed | The variant-calling stage retypes FreeBayes' FORMAT/GQ to `Integer` and rounds the values, before any derived file is written. |
| QA-F19 | Fixed | CSQ entries are matched to their ALT through VEP's `Allele` field. A multi-ALT record whose CSQ has no `Allele` field gets no annotation rather than another allele's. |
| QA-F21 | Fixed | The severity table follows Ensembl's current order and includes `splice_polypyrimidine_tract_variant`, `splice_donor_5th_base_variant`, `splice_donor_region_variant`, `coding_transcript_variant` and `sequence_variant`. |
| QA-F22 | Fixed (diagnostics) | The scratch-database drop has a 60 s lock and statement timeout. When the timeout is hit, the failure lists the sessions and locks on that database. The underlying blocker is not yet identified. |
| QA-F15 | Fixed for `variant_normalization.py` | `geper/tests/test_qa_f15_normalization_mutants.py` covers the named surviving mutants: the trim loops, the window length check, the backward-walk window start and the `max_shift_bp` boundary. The `_combine` boundary mutants are covered by QA-F12. A fresh mutmut run was not repeated. |
| QA-F16 | Fixed | NCBI E-utilities, UniProt and Orphanet XML go through `geper/utils/safe_xml.py`, which refuses entity declarations (defusedxml's main protection, with no new dependency). The two other flagged sites are not parsing: `xml.sax.saxutils.escape` is output escaping, and `scripts/ci_shard.py` reads the CI's own JUnit files. |
| QA-F17 | Not changed (by design) | The production clinical image (`clinical/Dockerfile.slim`) already runs as UID 10001. The main image stays root by default so the documented `docker run` modes keep working, and `docker-compose.processing.yml` selects UID 10002 (see the Dockerfile's VF-16 note). `clinical/Dockerfile` is superseded and CI checks that it refuses to build. `:latest` there is `ARG BASE_IMAGE=geper:latest`, the image built locally in the previous step, which has no registry digest to pin. `deployment/hyena-dna/Dockerfile` is vendored upstream code. |
| QA-F18 | Fixed | Another organisation's sample, or one that does not exist, gets the same 404 as `GET /lab/samples/{id}`. |
| QA-F20 | Fixed | The deliberate anonymous-looking 401 is in the route's documented responses. The behaviour is unchanged, and M5 now checks the declaration. |

## What passed

### STEP 1: static analysis and scans

- **ruff**: `All checks passed!`
- **mypy (strict, `mypy.ini`)**: `Success: no issues found in 14 source files`. The strict scope is 14 files.
- **mypy-wide**: on Windows, 6 errors, all `signal.SIGALRM`/`setitimer` in `shared/pytest_per_test_timeout.py:108-119`
  (POSIX-only API). On Linux (the runner image): `Success: no issues found in 257 source files`.
- **pip-audit**: the clinical lock files have no known vulnerabilities. `geper/requirements.txt` has transformers
  (QA-F02). The installed runner environment adds only `pip`/`setuptools` advisories (base-image tooling).
- **gitleaks** with the repository's own `.gitleaks.toml`: 0 leaks in the tree and in history. With default rules:
  13 hits in the tree and 21 in history. All are hashes, test fixtures or schema stamps, and the one
  `aws-access-token` is a deliberately split fake key in `geper/tests/test_gitleaks_schema_stamp_allowlist.py:45`. Not
  a finding.
- **bandit** (332): 90 × B608 (SQL string construction) were sampled. They build identifiers from fixed allow-lists,
  with values passed as parameters, and none takes request text into SQL. Asserts, `subprocess` without shell, and
  `try/except/pass` make up most of the rest. B314/B405 are QA-F16.
- **semgrep** (33): 8 × defused-xml (QA-F16); 2 `dangerous-subprocess-use-tainted-env-args` in the existing
  `qa/clinical_api/test_qa_db.py` (test code); 1 `shell=True` in `scripts/migration_rehearsal/rehearsal.py:458`
  (operator script, fixed command); MD5/SHA1 for content hashing, not security; 2 wildcard CORS in local dev
  services.
- **trivy**: QA-F01, QA-F02, QA-F17.

### STEP 2: tests, coverage, mutation

The repository's own suites ran in the Linux runner image, sharded as in CI:

| Suite | Result | Line coverage |
|---|---|---|
| clinical, shard 1/4 | 1959 passed, 1 failed: `test_ops_n12_role_password_verifier` (wrong password accepted; harness, see below) | 95.3% for all four shards combined (100,720 / 105,713 lines, the repository's own `clinical` coverage scope) |
| clinical, shard 2/4 | 2633 passed, 1 failed: `test_rem_0012_0013_upgrade_and_recovery::...test_from_11_with_data_to_13...` (300 s timeout; flaky, see below) | |
| clinical, shard 3/4 | 2003 passed, 1 failed: `test_stab_auth12_...::test_a_different_configuration_is_never_answered_from_another_ones_result` (wrong password accepted; harness) | |
| clinical, shard 4/4 | 2369 passed, 1 skipped, 2 failed, 9 errors: 9 × `test_onb64_reverse_proxy_real` (nginx not in the runner image, and `CLINICAL_REQUIRE_DB` turns the skip into an error); `test_stab_data11_...::test_each_rollback_restores...` (300 s timeout; flaky); `test_ci_shard_plan::test_every_qa_test_file_is_run_by_some_workflow_job` (caused by this branch, see below) | |
| geper + bridge | 8129 passed, 25 skipped, 3 failed, 3 errors. All 6 are environment-only: CI's `GEPER_ALLOWED_SKIP_PATTERNS` was not set in the audit runner (5 skips turned into failures by `GEPER_REQUIRE_DEPS=1`), and the vf16 secret-permission test needs root as in CI. Rerun the CI way (allow-list, root, a world-readable checkout): 11/11 and 62/62 passed, 5 allowed skips. | 91.3% (90,470 / 99,119 lines) |
| kim_pipeline | 1537 passed, 9 skipped (freebayes, blastn, minimap2 absent; `build` package) | 92.5% |
| kim real-caller tests with freebayes v1.3.6 installed | 29 passed, 0 skipped | |
| `qa/clinical_api` (existing) | 149 passed | |
| `qa/pipeline` (existing) | 93 passed | |

How each clinical failure was resolved:

- **Wrong password accepted (2 tests).** Not an app defect. The stock database image trusts `127.0.0.1` in
  `pg_hba.conf`, and the audit runner shares the database's network namespace, so every connection arrives from
  127.0.0.1. Rerun against a database initialised with `--auth-host=scram-sha-256`: both files, 42 passed.
- **nginx proxy tests (9).** Rerun with nginx 1.22.1 installed in a throwaway container: 9 passed.
- **Two 300 s timeouts: flaky (QA-F22).** Both hung at the same line, the scratch-database teardown
  `DROP DATABASE IF EXISTS "<name>" WITH (FORCE)` in `clinical/tests/migration_db.py:112`. Run alone, they pass in
  1.8 s and 0.9 s. The hang therefore depends on test order or on load (four shards shared a 6 GB VM). The blocker was
  not identified: `pg_locks` was not captured at the time.
- **The CI guard (1).** `clinical/tests/test_ci_shard_plan.py:188` requires every `qa/**/test_*.py` to be run by some
  CI workflow job; it failed on the first audit commit, whose suites were all under `qa/`. It now passes (68 passed in
  `test_ci_shard_plan.py` and `test_w170_deployment_files.py`): the two suites that run on CI's own services are wired
  into `.github/workflows/pytest.yml`, and the suites that need Docker, a portal build, Ensembl or GIAB data moved to
  `audit/2026-12-17/`, outside the guarded tree. Schemathesis moved too, because it fails today on QA-F08; bring it into
  CI once the OpenAPI responses are declared.

Coverage gaps:

- **kim_pipeline**: 92.5%. The only module under 40% is `pipeline/variant_calling/freebayes_runner.py` (32% of 60
  lines), because its real-caller tests skip without freebayes. With freebayes installed they pass (29/29), but CI's
  coverage never includes them.
- **geper**: 91.3%. Of the 20 modules at 0%, 18 are one-off `verify_*`/`benchmark_*` scripts. The two that matter:
  - `api/pipeline_run_starter.py` (352 lines, 0%) and `api/analysis_request_sender.py` (305 lines, 20%) are the
    FASTQ→VCF→analysis hand-off workers.
  - Their tests live in `clinical/tests/test_pipeline_run_starter.py` and `test_analysis_request_sender.py`, which pass.
  - The clinical run measures only `clinical/`, so **no CI coverage report measures these two modules**.
- **geper, other modules under 40%**: `pipeline/hpo/lookup.py` 21%, `pipeline/hpo/cache.py` 30%,
  `models/base_model.py` 29%.
- **clinical**, lowest non-test modules:
  - `audit_payload_exposure_report.py` 49%
  - `key_custody.py` 58% (of 264 lines; key custody is security-relevant)
  - `kms_reencrypt.py` 66%
  - `staff_alerts.py` 66%
  - `data_provenance.py` 67%
- **No other flaky tests seen.** Every other failure reproduced deterministically and was explained above.

**Mutation testing** (mutmut 3.10, one run per critical module, its own unit tests as the killer set):

| Module | Mutants | Killed | Survived | Other |
|---|---|---|---|---|
| `geper/pipeline/variant_normalization.py` | 424 | 342 | 80 | 2 segfault |
| `geper/pipeline/acmg_rules.py` `ACMGRuleEngine._combine` | 140 | 100 | 40 | — |
| `clinical/password_policy.py` | 216 | 79 (+41 timeout) | 0 | 96 no covering test, all in the offline blocklist-rebuild CLI |

### STEP 3: property tests (Hypothesis)

`qa/property/` in the Linux runner gives **396 passed, 28 xfailed, 0 failed** (Hypothesis profile `audit`; this
includes the 36 ACMG boundary tests of QA-F12). Each
xfail is strict and names a finding. Properties that hold:

- **chromosome naming**: `chr1`/`1`, `X`/`Y`, and `M`/`MT`/`chrM` agree across every normaliser (except
  lower-case, QA-F09).
- **coordinates**: a substitution at VCF POS p is `g.p`, and a deletion starts after the anchor.
- **normalisation**: idempotent, trims shared prefix and suffix, left-aligns within repeats, multi-allelic
  records split by original ALT index (AD indexed correctly past a skipped symbolic ALT), and symbolic alleles
  passed through untouched.
- **VCF parsing**: empty, truncated, corrupt-gzip and malformed records raise `VCFParsingError`, never another
  exception or a partial silent parse.
- **HGVS**: every g. string means the same haplotype as the VCF record (applied independently) and parses with
  biocommons/hgvs 1.5.7.
- **mtDNA and unknown contigs**: refused or flagged, never mapped to a nuclear accession.
- **output stability**: identical input gives byte-identical output.
- **privacy**: no API key, e-mail or search term reaches a *raised* error, and `clinical.log_redaction` redacts
  queries and targets.

Failures are the xfails QA-F03, QA-F04, QA-F05, QA-F06, QA-F07 and QA-F09.

### STEP 4: API fuzzing and authorisation

- **Schemathesis 4.36.2** on the clinical app's OpenAPI. It has 240 operations, no `securitySchemes` and no links,
  so there is no stateful phase. 213 operations were fuzzed with 25 examples each, under real staff and patient
  sessions, half the time with real planted identifiers. The 27 session-ending operations were excluded (logout,
  password, MFA, revoke, erasure, OAuth).
  - No 5xx except the expected 503.
  - No accepted invalid input that changed state (`negative_data_rejection` found nothing).
  - Contract mismatches: QA-F08.
- **Authorisation matrix** (`qa/api_fuzz/test_authz_matrix.py`), all passed:
  - Two hospitals with identical planted chains: patient, consent, order, test, passed and failed samples, QC
    correction request, sequencing run, VCF, interpretation, report, and a patient portal login.
  - **M1**: hospital B, under an all-roles session and an admin session, called every one of the 248 parameterised
    non-portal operations with A's real ids. No answer differed from the answer for a non-existent id, except where
    the masked bodies were identical (QA-F18). The positive control: A's own staff got 200 on 22 GET routes with
    the same ids.
  - **M2**: patient Bob (same hospital) and B's patient never read Alice's reports, tests or documents, and Bob's own
    listings never name her ids.
  - **M3**: a patient cookie never opens a staff route, and a staff cookie (under either cookie name) never opens a
    portal route.
  - **M4** is QA-F10.
  - **M5**: on the report route, a malformed id, an unknown id and another patient's real report id all get a refusal
    byte-identical to an anonymous request's, and the session survives (QA-F20).

### STEP 5: portal E2E, accessibility, ZAP

The patient portal (patient-geper `dist/`, built 2026-12-08, commit `0b2425b`) was served from the same origin as the
real clinical API, on a disposable database, in Chromium (Playwright 1.66). There are 6 tests, all passed, each with a
screenshot and a Playwright trace:

- **E1**: login page renders; axe: 0 violations.
- **E2**: wrong password and unknown e-mail give the identical generic refusal (no account enumeration).
- **E3**: after sign-in, all 9 portal pages render without bouncing to login, with 0 axe violations of any impact.
  Sign-out ends the session server-side (`/portal/me` → 401), and protected pages then redirect to login.
- **E4**: protected pages redirect without a session.
- **E5**: Bob gets 401/403/404 on Alice's report, document and summary, and on staff routes. He stays signed in
  afterwards, and Alice's name and e-mail never appear on his page.
- **E6**: when the reports API answers 503, the page shows "The service is having a problem. Please try again
  shortly." with a retry button, not a blank page.

OWASP ZAP baseline: 0 FAIL, 7 WARN (QA-F13).

### STEP 6: genomic benchmark

- **GIAB HG002, GRCh38 chr20:10,000,000-10,500,000.** NIST v4.2.1 benchmark VCF + the no-inconsistent BED: 487,814
  confident bp, 938 truth variants. The reads were 210,042 from the NHGRI 60x novoalign BAM, re-aligned from FASTQ.
  The pipeline's own `bwa_runner.run_bwa_mem` → `VariantCallingStage.run` (FreeBayes 1.3.6 + the stage's bcftools
  norm and PASS filter, QUAL≥20, DP≥10) produced 1056 calls, of which 1038 PASS.
- **rtg vcfeval 3.13** (genotype-aware, `--ref-overlap`): TP 932, FP 3, FN 6, **precision 0.9968, recall 0.9936,
  F1 0.9952**. Allele-only (`--squash-ploidy`): precision 0.9817, recall 0.9957.
- **Per type, after atomising both sides** (`bcftools norm -m -any -a`, exact allele match): SNVs precision 0.9876,
  recall 0.9937, genotype concordance 0.9924; indels precision 0.9583, recall 0.9139. The atomising is cruder than
  vcfeval: most "indel FN/FP" pairs are complex alleles FreeBayes emitted as one haplotype (e.g. 10108332, 10126399),
  which vcfeval matches.
- **vcf-validator and spot checks**: QA-F14. REF bases matched the reference for all 1038 PASS records.
- **VEP 115.** Database mode (`--database` against Ensembl's public MySQL) wrote 0 records in 25 minutes at 0.3% CPU,
  so it was stopped. The same 1,038 public calls were annotated through Ensembl's REST VEP (release 115, `hgvs`,
  `canonical`, `mane`, `numbers`, `shift_hgvs`) and written back as a CSQ VCF. GEPER's own parser read all 1,038.
  The transcript choice is QA-F11. The one consequence term missing from GEPER's severity table is
  `splice_polypyrimidine_tract_variant` (18 CSQ entries), so it ranks below every known term (QA-F21).

### STEP 7: load (locust 2.48)

20 users (staff 3 : patient 2 : anonymous 1), 60 s, GET only, against one uvicorn process and the 768 MB test
database:
- 4,655 requests, 0 failures, 77.6 req/s;
- p50 30 ms, p95 160 ms, p99 280 ms;
- slowest route `GET /portal/me/reports` (p95 200 ms, max 819 ms).

Unauthenticated `GET /portal/me` answered 401 every time. This is a smoke test for errors and pathological latency,
not capacity planning.

## What could not run and why

| Step | Item | Why | What was done instead |
|---|---|---|---|
| 1 | CodeQL | No CodeQL workflow or database is configured in the repository. The CodeQL CLI licence covers open-source code, or private code only with GitHub Advanced Security, which this audit could not confirm. | semgrep (`p/python`, `p/security-audit`) and bandit for the same classes |
| 5 | Hospital (staff) portal E2E | The UI is not in this repository. It is fetched from a private release (`deployment/staff-portal/PORTAL_RELEASE`) with `GEPER_STAFF_PORTAL_TOKEN`, which was not available. | Every staff API route was covered by Schemathesis and the authorisation matrix. The staff portal's nginx security headers were reviewed by reading `deployment/staff-portal/templates/` |
| 5 | ZAP active scan | Only the passive baseline was requested and run. An active scan of an app with real write routes would mutate the test database unpredictably. | baseline |
| 6 | hap.py | Not run, because rtg vcfeval (the engine hap.py uses for matching, `--engine vcfeval`) was run directly. | rtg vcfeval |
| 6 | VEP with the stage's exact flags (offline cache) | `--cache --offline` needs the ~20 GB Ensembl cache, which is not available here. `--database` mode was tried and wrote 0 records in 25 min (network-bound). | Ensembl REST VEP release 115 (`audit/2026-12-17/giab/vep_rest_to_vcf.py`) on the same public calls, converted to a CSQ VCF and fed to the stage's own parser. Only public GIAB positions were sent. gnomAD AF and SIFT/PolyPhen score columns were not compared |
| 6 | Whole-genome / exome benchmark | Time and disk: one 500 kb region was benchmarked. | — |
| 2 | mutmut on the whole of `acmg_rules.py` | 4,266 lines (thousands of mutants). | the combiner, `ACMGRuleEngine._combine`, which decides the 5-tier class |
| 3 | Real-patient-like VCFs | Excluded by the rules. | synthetic records generated by Hypothesis, and public GIAB data |
| — | Staging environment | None was named for this audit. | local disposable instances only |

## Re-run commands

The full instructions (image builds, one database container per run, every suite, ZAP, GIAB, VEP and the static
scanners) are in [`audit/2026-12-17/README.md`](audit/2026-12-17/README.md). The tool versions are in
[`audit/2026-12-17/qa-tool-versions.txt`](audit/2026-12-17/qa-tool-versions.txt). In short:

```bash
docker build -f audit/2026-12-17/Dockerfile.qa -t geper-qa:2026-12-17 .
docker run -d --rm --name qa-db -e POSTGRES_PASSWORD=postgres_ci_password -e "POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256 --auth-local=trust" pgvector/pgvector:0.8.1-pg16@sha256:33198da2828a14c30348d2ccb4750833d5ed9a44c88d840a0e523d7417120337
RUN="docker run --rm --network container:qa-db -e CLINICAL_TEST_DSN=postgresql://postgres:postgres_ci_password@localhost:5432/postgres -v $PWD:/src-ro:ro -v $PWD/qa-out:/out geper-qa:2026-12-17 bash /src-ro/audit/2026-12-17/audit/run_in_container.sh"
$RUN property ; $RUN authz ; $RUN schemathesis ; $RUN load ; $RUN clinical 1   # ...2..4, geper, kim, mutmut norm|acmg|password
```
