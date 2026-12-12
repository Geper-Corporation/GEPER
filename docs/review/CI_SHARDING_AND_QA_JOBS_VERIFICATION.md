# CI: clinical sharding and the QA jobs — what was verified locally, and what only a GitHub Actions run can show

Scope: `.github/workflows/pytest.yml` (clinical sharded 4 ways, an aggregate job, a shard-plan job, two QA jobs),
`scripts/ci_shard.py`, `scripts/ci_shard_weights.json`, and the tests that pin them.
**None of the workflow changes has run on GitHub.** This page separates what was exercised here from what was not.

## What changed in CI

| Job (check name) | Purpose |
|---|---|
| `clinical/ pytest (PostgreSQL, shard N/4)` ×4 | The clinical suite split by whole files. Each shard has its own postgres service, so shards cannot collide on `DROP SCHEMA`. `fail-fast: false`. |
| `clinical/ shard plan is a complete partition` | `scripts/ci_shard.py check`: `pytest --collect-only` over everything versus the union of the four shards. Fails if any test is missing or duplicated. No database needed. |
| `clinical/ pytest (PostgreSQL)` | The ORIGINAL check name, kept by an aggregate job (`if: always()`, needs both jobs above). Green only if every need is `success`; skipped and cancelled count as failure. A branch-protection rule on this name keeps working. |
| `qa/ pytest (clinical API, PostgreSQL)` | `qa/clinical_api` (143 + 1 xfail), own postgres service. |
| `qa/ pytest (GEPER interpretation, report, recovery)` | The 93 GEPER-side QA probes in a JOB OF ITS OWN (plain runner, 3.12, CPU torch, no container, no database). It is not a step of `geper-tests`, because `test_c3_ci_exclusion_guard.py` pins that job to one pytest command; that guard is unchanged. |
| (existing) `kim_pipeline/ pytest` | gains one step: `../qa/pipeline/test_qa_fastq.py` (19). |

Guard edits outside the workflow, both small and both keep every existing assertion: `test_ops_n07_ci_and_image_pins.py` (three postgres
services instead of two, every one still pinned to the same digest; a sharded run's `--dir` counts as running that directory).

## Verified locally (commands are reproducible)

| Check | How | Result |
|---|---|---|
| Workflow syntax, expressions, shell, job graph | `actionlint 1.7.12` over the whole file | no findings (the unmodified baseline file also has none) |
| Every existing workflow guard | `geper/tests/test_ops_n07_ci_and_image_pins.py`, `test_ops10_workflow_hardening.py`, `test_c3_ci_exclusion_guard.py` (unchanged), `test_ci_command_keeps_optin_tests_out.py`, `test_tst07_tst12_hygiene.py`, `clinical/tests/test_w170_deployment_files.py` | all pass |
| Shard plan is a partition | `scripts/ci_shard.py check --dir clinical/tests --shards 4 --pytest-dir clinical` | 7,193 tests collected, union of shards identical, every test in exactly one shard |
| The shard step's own shell | `clinical/tests/test_ci_shard_plan.py` extracts the workflow's `run:` block and executes its file-list part under `bash -e` for shards 1–4 | non-empty lists of real files; union = every test file once |
| The aggregate job's own script | same test extracts the embedded Python and runs it with `success/failure/cancelled/skipped` inputs | exit 0 only when all succeeded |
| No selection flag can hide a test | the same test inspects the pytest commands of the clinical and QA jobs | no `-k`, `--deselect`, `--ignore`, `-m`, `--lf`, `--maxfail`, `PYTEST_ADDOPTS` |
| Every QA test file is run by some job | same file | pass |
| Four shards for real | 4 parallel runs, each against its own PostgreSQL 16 cluster (what separate services give CI) | wall time of the slowest shard 11 minutes 18 seconds on 4 cores with the four shards running at once (an unsharded run took 55 minutes here, 38 in CI) |
| `qa/clinical_api` exactly as the job runs it, with a CI-shaped password DSN (`postgres:postgres_ci_password@localhost`, scram-sha-256) | `python -m pytest qa/clinical_api -v -rs` | 143 passed, 1 xfailed |
| `qa-pipeline-tests` exactly as the job runs it, with its env | `GEPER_REQUIRE_REAL_HEAVY_DEPS=1 GEPER_BLOCK_NETWORK=1`, CPU torch 2.7.1, Python 3.12 | 93 passed. (This caught a stale QA pin — `("garbage", 0)` — that the QA-OBS-009 fix had made wrong; corrected.) |
| One test run per database | `clinical/tests/test_db_claim_one_run_per_database.py`; second run on a held database exits 4 | pass |

## Baseline comparison: the pre-existing failures predate these changes

(Regenerated from the FINAL tree: four shard runs of 11 minutes each, junit files compared per test id.)

The same four shard file lists were run on a pristine `origin/master` (`a27c81c`) worktree, same machine, same four PostgreSQL clusters,
same `CLINICAL_REQUIRE_DB=1`. Compared per test id (UUIDs normalised):

| | tests | passed | failed | errors | skipped |
|---|---|---|---|---|---|
| master `a27c81c` (7,119 tests that exist there) | 7,119 | 7,071 | 37 | 9 | 2 |
| this change, final tree (7,193 tests; +74 new) | 7,193 | 7,145 | 37 | 9 | 2 |

Failing set in the change but not on master: **none**. Failing on master but not in the change: **none**. The same 46 test ids fail in both.
Causes, all on master: no PostgreSQL unix socket at `/var/run/postgresql` (`test_vf23_verify_reports_cli`, `test_w6_managed_pg_preflight`,
`test_stab_auth12_connection_bound_and_readyz`; a TCP-only DSN is also refused by the relay test); `nginx` not installed
(`test_onb64_reverse_proxy_real`, 9 setup errors); `trust` auth on the throw-away cluster (`test_ops_n12_role_password_verifier`).
These are environment gaps of this sandbox, shown by the baseline rather than assumed. They are expected to run in CI, which has the
socket, nginx and password auth, but that is part of the list below.
GEPER's `test_a_permission_error_on_the_secret_names_the_uid_and_never_the_content` also fails on pristine master in this sandbox
(checkout under private `/tmp/claude-0`) and passes from a world-readable copy.

## NOT verifiable without a real GitHub Actions run (do these on the first run, and treat red as a finding)

1. **Runner and services.** `postgres:16@sha256:…` service start and health check in a matrix job; `localhost:5432` reachable; the
   `actions/checkout`, `setup-python`, pip cache keys (`clinical/requirements-dev.lock`, `geper/requirements.txt`) on a hosted runner.
   There is no Docker daemon here, and `act` is not installed, so no job was executed in a container.
2. **Timing.** Shard durations on the hosted 2-core runner. The weights in `scripts/ci_shard_weights.json` were measured on 4 cores with
   four shards running concurrently, so relative file costs are right but absolute seconds are not. Expect each shard to take roughly a
   quarter of the 38-minute baseline plus install time; `timeout-minutes: 60` per shard is deliberately left loose until a run is measured.
   Refresh the weights from the Actions junit/durations after the first runs (`ci_shard.py weights --junit …`).
3. **`clinical/ pytest (PostgreSQL)` as a required check.** Whether branch protection currently requires that name, and whether it
   should also require the `shard N/4` names, is a repository setting. The aggregate job keeps the old name only so an existing rule does
   not silently stop gating.
4. **`qa/ pytest (clinical API)`: `pg_dump` / `pg_restore`.** `test_backup_and_restore_round_trip` calls the runner's PostgreSQL client
   (`PATH`, then `/usr/lib/postgresql/16/bin`). It passed here with the same version-16 client; the hosted image's client version and path
   were not checked.
5. **`qa/ pytest (GEPER …)`: the CPU-torch install on a plain runner** (the production job installs it inside the pinned python container;
   this job deliberately does not, to stay out of the container-count pin). Install time, wheel availability and that the 93 probes also
   pass without `samtools`/`bcftools` (they did here, where those are absent) need a real run.
6. **Interaction of the four required-skip behaviours.** In CI `CLINICAL_REQUIRE_DB=1` turns a skipped test into a failure. The clinical
   tests that skip locally for missing nginx / unix socket / `trust` auth are expected to run (not skip) on the hosted runner; that is
   how CI behaved before sharding, but it was not re-observed after.
7. **The first sharded run is also the first run of `clinical-shard-plan` on a hosted runner**, which collects ~7,200 tests without a
   database. It did so here in about 25 seconds.

## Open product issue (not fixed here)

QA-BUG-001's strict UTC "not in the future" rule wrongly refuses an Indian birth registered in the first 5.5 hours of the local day.
UNRESOLVED; needs a product decision: `docs/review/OPEN_PRODUCT_ISSUE_DOB_TIMEZONE_INDIA.md`.

## Known property worth knowing

Three clinical tests parametrize on random UUIDs, so their node ids change on every collection (`test_onb_dao_invitations.py`,
`test_stab_data11_application_cutover.py`, `test_stab_rpt02_d02_vcf_sample.py`). `ci_shard.py` blanks UUIDs before comparing; anything
that selects tests by node id (`--deselect`, `--lf`, a timing-based splitter) would not be stable for those three. Not changed here.
