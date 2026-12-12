# GEPER: India compliance engineering, acceptance record

Status of this document: an engineering record of what was built and what was run, for review. **It is not a legal opinion and does not state that GEPER complies with the DPDP Act 2023, the DPDP Rules 2025, the CERT-In Directions or any other law.** Applicability, adequacy and the wording of notices are for Indian counsel and the organisation's Legal/Privacy function. No production system was touched and nothing was deployed or merged.

Pull requests: #68 (audit coverage and breach impact) and #71 (guardian consent, request deadlines, breach ledger, security tests and the first version of this record; #70 was folded into it) are **merged into master** by the repository owner, as 2343bcb and e5afaf4. This file was last updated by the final-verification PR (section 9b). PR #67 (compliance pack) was already merged.

## 1. Completed engineering tasks

| # | Task | Result |
|---|---|---|
| 1 | Audit coverage | Every one of the 53 GET routes writes an audit row or is on an 8-entry exempt list, each with a reason. A census test fails on any silent route. 11 reads that were deliberately unaudited are now audited. |
| 2 | Breach-impact identification | `python -m scripts.compliance.breach_impact` identifies patients (confirmed and possible) and staff from audit rows, lists refused attempts, and **fails loudly** on any row it cannot map. |
| 3 | Guardian consent | Migration 0029, DAO, 8 routes, gates on consent, portal requests and portal enrolment. |
| 4 | Request deadlines | Migration 0030; per-kind periods; 90 days binds grievances only; timelines published to the patient. |
| 5 | Operational breach reporting | Migration 0031; 11 routes; prepare, separate approver, record submission and acknowledgement, affected-person notice delivery. Nothing is transmitted. |
| 6 | Production security readiness | Verified locally: anonymous-caller census over every route, cookie flags, access control and ledger privileges, encrypted backup and restore round trip. Not verifiable here: see section 8 and `docs/india_readiness/28_SECURITY_READINESS.md`. |
| 7 | Testing | Section 9. |

## 2. Files and migrations changed

Migrations (each with a rollback file, embedded in `clinical/schema.sql` with its checksum):

* `0029_guardian_consent.sql`: 4 tables, `consents.authorised_by`.
* `0030_data_principal_request_periods.sql`: 1 table; the single 90-day CHECK is replaced by a window (grievance at most 90 days, other kinds at most 365).
* `0031_breach_reporting_workflow.sql`: 6 tables.

Code: `clinical/data_access.py`, `clinic_endpoints.py`, `portal_endpoints.py`, `review_endpoints.py`, `endpoints.py`; `scripts/compliance/breach_impact.py`.
Tests: 7 new files (`test_india_audit_coverage`, `_breach_impact`, `_guardian_consent`, `_request_deadlines`, `_breach_workflow`, `_api_security`, `_backup_restore`) and updated pins in 14 existing test files plus the data11 seeder (section 9).
Docs: `docs/india_readiness/28_SECURITY_READINESS.md`, `29_ENGINEERING_IMPLEMENTATION.md`, cross-reference notes in docs 20, 22, 26 and README, the DBA runbook rows for 0029-0031.

## 3. API endpoints covered

22 new routes (route census 118 to 140):

* Guardian consent (staff): `GET`/`PUT /clinic/guardian-consent-policy`; `POST /clinic/patients/{patient_id}/guardians`; `POST`/`GET /clinic/patients/{patient_id}/guardian-authorisations`; `POST /clinic/guardian-authorisations/{id}/verification`; `POST /clinic/guardian-authorisations/{id}/withdrawal`; `GET /clinic/guardian-reconsent-due`.
* Deadlines: `GET /portal/me/request-timelines` (patient); `GET`/`PUT /review/data-principal-request-periods` (staff).
* Breach ledger (staff, `/review`): `GET`/`POST /breach-incidents`; `GET /breach-incidents/{id}`; `POST .../evidence`, `.../affected`, `.../reports`, `.../notice-deliveries`; `GET .../notice-worklist`; `POST /breach-reports/{id}/decision`, `.../submission`, `.../acknowledgement`.

Modified behaviour: `POST /clinic/patients/{id}/consents` (409 for a minor without authorisation), `POST /portal/me/requests` (403 for a minor's account), patient enrolment.

## 4. Audit coverage results

* 53 GET routes: 45 audited, 8 exempt with reasons (service banner, probes, caller's own identity, public catalogue, retention policy, renderer status).
* Success path exercised with real synthetic data, with resource ids, for staff and portal routes; cross-organisation refusals are written in the **caller's** organisation; an Auditor-only account reading a patient gets 403 and a `denied` row.
* Audit integrity: no application role (`clinical_app/web/worker/auth/retention`) holds UPDATE, DELETE or TRUNCATE on `audit_log`, `breach_*` ledger tables or the guardian event tables (tested).
* Local result: 5 tests (audit coverage) pass.

## 5. Guardian-consent implementation

Policy as data, per organisation, versioned: age of majority (default 18), mode `enforce`/`record_only`/`off`, verification required, accepted methods, separate verifier, validity days, legal basis note. Fail closed by default (no accepted method is built in, an unknown date of birth is refused under `enforce`). Guardian records hold a relationship and a **reference** to evidence, never an identity number. Authorisations are pending until verified by a different person, can be rejected or withdrawn (withdrawal cascades to the consents they backed), and every step is an append-only event. **No verification method is chosen, endorsed or claimed sufficient.** Local result: 16 tests pass.

## 6. Request-deadline verification

Grievance default and ceiling 90 days (DAO and database); other kinds default 30 days (an engineering default, not statutory), organisation-configurable 1 to 365 days with a recorded basis, as new versions; the due date is fixed when a request is recorded; published to the patient without the internal basis note. Boundary tests: due exactly now is not overdue, one second later is; a 30-day kind is overdue while a grievance of the same age is not; a closed request is never overdue; grievance 90 accepted and 91 refused in the database, 365/366 for other kinds. Local result: 38 deadline tests plus the 33 existing request tests pass. Two existing assertions that encoded the indiscriminate 90 days were changed to the new behaviour and say so.

## 7. Breach workflow test results

43 tests pass locally: clocks pinned to `scripts/compliance/breach_clock.py` and field sets to `breach_notices.py`; Rule 7 flagged not in force before 13 May 2027 and in force after; a report cannot be approved by its preparer; only an approved report can be recorded as submitted; an acknowledgement needs a reference and a prior submission; overdue and late derived from recorded times with exact-boundary tests; evidence by hash only; a foreign-organisation patient refuses the whole batch; the notice must be approved before deliveries can be recorded; audit rows never carry the free text; no UPDATE/DELETE on any ledger table; full HTTP flow with two people. **No route or job transmits anything**, and a test pins that no breach route is named send, transmit or dispatch.

## 8. Security test results

Passing locally (synthetic data, disposable PostgreSQL): all non-public routes refuse an anonymous caller with 401/403 (7 tests in `test_india_api_security.py`, including cross-cookie and cookie flags `Secure; HttpOnly; SameSite=Strict`); encrypted backup and restore reproduces every table's count and digest, RLS flags, policies and privileges (`test_india_backup_restore.py`). One real defect was found by the existing bound-role census and fixed: a locking read on an append-only table the request role cannot UPDATE.

**Not verified, because it needs the real environment** (listed in doc 28): TLS and HSTS on the deployed endpoint (the probe exists and is tested against a local stand-in), encryption at rest, the production backup schedule and a production restore drill, monitoring and alerting, host and image vulnerability scanning, and an external penetration test. The DAO tests for the new features run as the test superuser or the legacy role. **The bound-role gap is now closed for the main paths**: `test_india_bound_role_flows.py` drives the real application as `clinical_web`/`clinical_auth` (section 9b). It does not cover the patient-portal side (`/portal/me/request-timelines`), which is covered by the earlier legacy-role tests only.

## 9. Full CI status

Local targeted runs, all on a disposable PostgreSQL, with the structural, migration, data11 and isolation suites re-run after the pin updates. Pins updated, none weakened or skipped: handler census 104 to 126, route census 118 to 140, staff-route probe list 97 to 118 (944 refusal probes), table census 44 to 55, migration ledger 27 to 30, composite-key exemptions for four event tables, DBA runbook rows. The failures this paragraph used to call "environment-only" are explained and re-run in section 9b.

CI, read from the GitHub check runs (not from local runs). The pull requests changed shape while this was being finished: **#68 (audit coverage and breach-impact identification) was merged into master as 2343bcb by the repository owner; #70 was closed unmerged when its base branch was deleted; this PR (#71) was retargeted to `master`** and now carries the guardian-consent, request-period and breach-workflow work as well as this record (7 commits, 46 files). It is a draft and nothing here is merged by this work.

| Result before the final head | Head | clinical PostgreSQL | geper | kim_pipeline | shared | ruff | mypy | pip-audit | deployment files |
|---|---|---|---|---|---|---|---|---|---|
| #68 audit and breach-impact (merged) | cdc7d79 | 6986 passed, 1 skipped, 0 failed | pass | pass | pass | pass | pass | pass | pass |
| #70 guardian, periods, breach workflow (closed; contained in #71) | 0577200 | 7093 passed, 1 skipped, 0 failed | pass | pass | pass | pass | pass | pass | pass |
| #71 on 3146c8b (this record before this edit) | 3146c8b | 7093 passed, 1 skipped, 0 failed (push run) | pass | pass | pass | pass | pass | pass | pass |

The one skipped test is `test_w171_compose_and_secrets.py:755`, a documented local-only test that needs files owned by uid 0 and cannot run on the unprivileged CI runner. It is skipped by the repository's own rule, not by this work. The CI results for the head that includes this edit are on the PR's checks page; they are not recorded here because a document cannot contain the result of the run it triggers.

How the clinical job got to green, so the history is not hidden: the first full run of #68 failed two tests (`test_get_exceptions_cross_org_read_blocked`, `test_a_denials_only_wrapper_cannot_be_given_a_success_declaration`), fixed at the cause in cdc7d79. The first full run of the guardian work failed 18 tests and errored 244 setups, all caused by this work: the pre-cutover `clinical_app` role used by older test modules held no grants on the new tables, migration 0029's post-condition read a privilege-filtered catalogue view, an over-long or NUL reason on a guardian route returned 500, and several pinned censuses had not been updated. These were fixed at the cause in 0577200; no test was skipped, weakened or deleted. One pre-existing flaky test was also corrected on this PR: `test_staff_read_endpoints.py::...::test_nothing_identifying_reaches_the_audit_log` searched a dump of every audit row, random UUIDs included, for the digits `1985` and `1990`, and failed by chance when a UUID spelled them (seen once on #69's CI; a re-run passed). Row identifiers are now replaced by a fixed token before the search; every other character of every row is still searched. Two existing tests were renamed and updated for the per-type request period (`test_india_dpdp_data_principal_requests.py`), with comments saying why; their assertions were adjusted to the new rule, not removed.

**Gitleaks: resolved by correcting history on the originating branch, with the owner's approval; nothing was allow-listed and Gitleaks was never disabled.** The two findings (`6a1d81217279754fdd1deb22621cc1e2a41d4ab3:clinical/tests/test_audit_anchor_config.py:private-key:160` and `...:clinical/tests/test_audit_anchor_publish_verify.py:generic-api-key:380`) were in commit 6a1d812 on `claude/qa-bug-003-audit-log-anchoring` (PR #69), which the CI job found because it scans every ref. Classified by structure, both were synthetic (a search for the PEM header text, and a key identifier `"key-1"`); the branch generates its test keys at run time and holds no PEM body. No credential needed rotating. On the owner's approval the branch was rewritten from e71aaee to c6fcc53 (the later fix folded into the original commit), with a lease pinned to e71aaee and an identical final tree (`dd75fce415805c7c49d4d462f3057a6922d7a240`). A fresh clone with every branch and every PR reference no longer contains 6a1d812, and gitleaks v8.30.1 reports no leaks on it; the CI secret scan passes on #69 and on #71.

### 9b. Final verification, phase 1 (on master e5afaf4)

Everything below was run or read in this phase; nothing is carried over from memory.

**Master and migrations.** Master is `e5afaf4` (merge of #71). Its tree is byte-identical to the verified head `fd0c386` (`git rev-parse` of both trees). Migrations 0024 to 0031 are contiguous (`migrate.discover`), each of 0028 to 0031 has its rollback file and its checksum embedded in `clinical/schema.sql`, and the merge commits of #68, #69 and #72 are ancestors of master.

**CI on `fd0c386` (the head that became master), from the GitHub check runs:**

| Check | Result |
|---|---|
| clinical/ pytest (PostgreSQL), push run | **7225 passed, 1 skipped, 0 failed** (3476 s; httpx 0.28.1, starlette 1.8.0 from `requirements-dev.lock`) |
| clinical/ pytest (PostgreSQL), pull_request run | cancelled at 20:32:37Z by the concurrency rule when the PR was merged; it has no result |
| geper/, kim_pipeline/, shared/ pytest | passed |
| secret scan (gitleaks), ruff, mypy, pip-audit, deployment files | passed |

The one skipped test is the documented uid-0 test (section 9).

**Full local run of the clinical suite on this tree** (private PostgreSQL, a developer virtualenv that is *not* the lock file: httpx 0.29.0, starlette 1.10.0, anyio 4.16.0, no nginx): **7207 passed, 2 skipped, 8 failed, 9 errors** in 59 minutes. The 9 errors are `test_onb64_reverse_proxy_real.py`, which needs a real nginx that is not installed here. The 8 failures all pass a token with the TestClient's per-request `cookies=` argument on a client whose cookie jar already holds a same-named cookie; the request then carries two `clinical_session` cookies and which one the server honours depends on the client libraries (checked by inspecting the built request). **Re-run in a clean virtualenv built from `clinical/requirements-dev.lock`, those test files all pass (275 passed, including the new bound-role file).** I did not isolate which single package differs (anyio 4.15.1 vs 4.16.0, httpx, starlette and pytest all differ); mixing only httpx 0.28.1 or only starlette 1.8.0 into the developer environment was not enough. Verdict: a local-environment discrepancy, not a tenant-isolation defect. Evidence for that: one token sent alone always resolves to its own organisation, and `test_the_organisation_follows_the_token_whichever_way_it_is_presented` pins that property without the ambiguous argument. No existing test was changed, skipped or weakened for this.

**Bound-role verification of the new controls (new, `test_india_bound_role_flows.py`, 3 tests passing).** The real application as `clinical_web` with `clinical_auth` for login, on the final schema: a minor's consent is refused with 409 until a guardian authorisation exists and a different person has verified it; the recorder cannot verify their own authorisation; another organisation gets 403/404 with none of the content; withdrawing the authorisation withdraws the consent; no guardian name or contact in the audit log. Breach: declare, evidence, affected patients, a report prepared by one person and decided by another, submission and acknowledgement recorded; the preparer cannot approve; another organisation sees nothing; the audit log holds none of the free text; no outbound socket connection is made during the workflow; the web role is refused DELETE and UPDATE on the ledger tables.

**Defects found and fixed (focused, each with a failing-first test).** A second request that lost a race to judge or withdraw one guardian authorisation, to decide or record the same once-only event of a breach report, or to record a second delivered notice for one patient, was refused by the database unique index (so integrity held) but surfaced as a raw database error, an HTTP 500. It is now the same ordinary refusal as the sequential case (`GuardianConsentError` / `BreachWorkflowError`, HTTP 400). Four tests (two in `test_india_guardian_consent.py`, two in `test_india_breach_workflow.py`). No clinical interpretation logic was touched.

**Flaky retention test (`test_onb53_retention_policy_routes`).** It failed once in an earlier CI run and passed on re-run; I did not see its failure output. Since then it has passed in every attempt: 12 of 12 runs alone (75 tests each), 3 of 3 runs together with its neighbouring `test_onb4*`/`test_onb5*` files (187 tests each), the full local run, and both full CI runs (fd0c386 and the re-run on 4c54575 below, 75 passed each). **Not reproduced and not fixed; the cause is unknown, and no change was made to the test.** The only random element I found in the file is the fixed wrong code `000000`, whose chance of being a valid code is far too small to explain it. It stays on the list below.

**PR #58** (genomic expansion) is merged (95d6e88) and its head `cb7ca3a` is an ancestor of master; its last CI had every job green (one clinical run cancelled as superseded). Its earlier Gitleaks failure came from another branch's history and was resolved (section 9). I found no open #58 failure.

**Guard suite after the fixes** (structural, migration, data11, identity and India test files): 1270 passed, 2 skipped, 1 failed, the same cookie test as above in the developer environment. **CI for the branch that carries these fixes (PR #73, head `4c54575`).** Every job passed on the pull-request run, after one re-run of the clinical job:

| Job | Result |
|---|---|
| clinical/ pytest (PostgreSQL), attempt 2 | **7232 passed, 1 skipped, 0 failed** (3101 s). 7225 + the 7 new tests; the new bound-role file (3 tests), the two guardian race tests and the two breach race tests all PASSED; the tenant-isolation files (`test_b11_http_real_login_bound_roles`, `test_stab_auth12`, `test_stab_auth14`, `test_stab_data11_application_cutover`, including `test_two_tenants_through_one_application_never_see_each_other`) have 0 failures |
| geper/, kim_pipeline/, shared/ pytest | passed |
| secret scan (gitleaks), ruff, mypy, pip-audit, deployment files | passed |

**Why the first clinical attempt on that head showed `cancelled`, so it is not hidden:** the job has `timeout-minutes: 60` and the last green run had taken 57 min 56 s. The branch had been pushed under two names, so three workflow runs started together and competed for runners; each clinical job reached the ceiling at about 97% (7018 passed, 0 failed, no failing test in the log) and was cancelled. The redundant push left one extra run; the job was re-run once and finished in 52 min. The ceiling leaves little margin over a measured 52 to 58 minute run; raising it is a workflow change that has been left to the owner. The redundant remote branch `claude/geper-india-final-verification-phase1` points at the same commit as the PR branch; deleting it was refused from this environment and is left to the owner. The CI result for the head that contains this paragraph is on the PR's checks page and is not recorded here.

**A green result is not clinical or regulatory approval.**

## 10. Remaining code-level blockers

* The patient-portal request timelines have no bound-role end-to-end test (the guardian and breach staff flows now have one).
* A UI for the new staff and patient surfaces (the timelines are served by API; no front end was in scope).
* The CERT-In report content set is a minimal engineering set; the official form's fields must be mapped once counsel confirms them.

## Readiness verdict (engineering only)

**Engineering acceptance criteria for this programme are met, with the listed exceptions.** Built and verified by test and by CI on master `e5afaf4`: audit coverage over every route, breach-impact identification, guardian consent with separate verification and cascade on withdrawal, per-kind request deadlines published to patients, a breach ledger with approval, submission and acknowledgement recorded (nothing is transmitted), and the production-role path of the guardian and breach flows. **This is not a statement that GEPER is compliant with any law, ready for production, or clinically validated.** Open engineering items: the flaky `test_onb53_retention_policy_routes` (cause unknown), no bound-role end-to-end test of the patient-portal timelines, no front end for the new staff and patient surfaces, the CERT-In content set is a minimal engineering set pending counsel, and the nginx-dependent proxy tests were not run locally. Everything under "Separation" below, plus external clinical validation (out of scope for this phase), remains open.

## Separation: what is NOT engineering

External legal decisions (counsel): whether the Fourth Schedule exemption covers a hospital's minor patients and how far; what counts as verifiable guardian consent; the response period for access, correction, erasure, withdrawal and nomination requests; whether a given event is a reportable CERT-In incident or a personal-data breach; the wording of notices.

Production deployment (operator, with approval): TLS and HSTS at the terminator, encryption at rest, backup schedule and restore drills, monitoring and log retention (CERT-In 180 days in India), scanning, penetration testing, key custody, running the migrations after DBA review. None of this was done or is claimed.
