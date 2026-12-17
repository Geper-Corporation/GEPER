# QA audit 2026-12-17: how to re-run it

Everything here is test code, configuration or a helper script. No application source is changed. All data is
synthetic (planted by the tests into a disposable database) or public (GIAB HG002, a reference genome). Nothing
connects to production.

Paths below are relative to the repository root.

Two parts of the audit are cheap and deterministic, so they live under `qa/` and run in CI
(`.github/workflows/pytest.yml`): the property tests (`qa/property`, job `qa-pipeline-tests`) and the authorisation matrix
(`qa/api_fuzz/test_authz_matrix.py`, job `qa-clinical-api-tests`). Everything here under `audit/2026-12-17/` needs Docker,
a portal build, downloaded benchmark data, network access to Ensembl, or tens of minutes. It is re-runnable by hand and is
not run in CI, so it sits outside the `qa/` tree that `clinical/tests/test_ci_shard_plan.py` requires CI to cover.

| Path | What it is |
|---|---|
| `audit/2026-12-17/requirements-qa.txt` | host-side scanners (ruff, mypy, bandit, semgrep, pip-audit), installed into a separate venv |
| `audit/2026-12-17/Dockerfile.qa` | the QA runner image: the app's own requirements plus the test tools, Postgres client, Chromium |
| `audit/2026-12-17/run_in_container.sh` | runs one suite inside the runner image against a throw-away copy of the repository |
| `audit/2026-12-17/static_appendix.py` | turns raw scanner JSON into `audit/2026-12-17/STATIC_FINDINGS.md` (rule + file:line only) |
| `qa/property/` (CI) | Hypothesis property tests (chromosome naming, normalisation, HGVS, VCF parsing, privacy of logs, ACMG class boundaries) |
| `qa/api_fuzz/` (CI) | the cross-tenant / cross-patient authorisation matrix |
| `audit/2026-12-17/schemathesis/` | Schemathesis fuzzing of the clinical OpenAPI (reuses the matrix's data planting) |
| `audit/2026-12-17/e2e/` | Playwright + axe-core E2E for the patient portal, plus a hold test that keeps the site up for OWASP ZAP |
| `audit/2026-12-17/load/` | a short locust load test (child process) against a local server |
| `audit/2026-12-17/giab/` | GIAB HG002 benchmark of the pipeline's own BWA + FreeBayes stage, and a real-VEP check of the VEP stage parser (CLI or REST) |
| `audit/2026-12-17/mutation/run_mutmut.sh` | mutmut on variant normalisation, the ACMG combiner and the password policy |

A strict `xfail` marks each confirmed defect, and its reason names the QA_REPORT.md finding ID. Fixing the defect turns
that test into an XPASS failure, so the marker must be removed in the same change.

## 1. Build the images

```bash
docker build -f audit/2026-12-17/Dockerfile.qa -t geper-qa:2026-12-17 .
docker build -f audit/2026-12-17/giab/Dockerfile.giab --build-arg BASE=geper-qa:2026-12-17 -t geper-qa-giab:2026-12-17 audit/2026-12-17/giab
```

On Windows, mount an LF export of the tree rather than the CRLF worktree (CI runs on LF):
`git -c core.autocrlf=false archive HEAD | tar -x -C <dir>`, then copy `qa/property`, `qa/api_fuzz` and `audit/` over it. In Git Bash, set
`MSYS_NO_PATHCONV=1` before `docker run`.

## 2. A disposable database per run

Every clinical database test runs `DROP SCHEMA public CASCADE`, and the app refuses a non-local DSN without TLS. So each
run gets its own Postgres container and shares its network namespace:

```bash
docker run -d --rm --name qa-db -m 768m -e POSTGRES_PASSWORD=postgres_ci_password \
  -e "POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256 --auth-local=trust" \
  pgvector/pgvector:0.8.1-pg16@sha256:33198da2828a14c30348d2ccb4750833d5ed9a44c88d840a0e523d7417120337
RUN="docker run --rm --network container:qa-db -m 2g \
  -e CLINICAL_TEST_DSN=postgresql://postgres:postgres_ci_password@localhost:5432/postgres \
  -v $PWD:/src-ro:ro -v $PWD/qa-out:/out geper-qa:2026-12-17 bash /src-ro/audit/2026-12-17/audit/run_in_container.sh"
```

The stock image's `pg_hba.conf` trusts 127.0.0.1, and a runner sharing the database's network namespace connects from
127.0.0.1. Two clinical tests prove a wrong password is refused, so they fail in that setup
(`test_ops_n12_role_password_verifier`, `test_stab_auth12_...readyz::...different_configuration...`). Start the database
with `-e "POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256 --auth-local=trust"` to avoid that. In CI the database is
reached over the bridge, where scram applies. For the geper suite, also set CI's
`GEPER_REQUIRE_DEPS=1 GEPER_ALLOWED_SKIP_PATTERNS=...` (see `.github/workflows`) and run as root, as CI does.

Do not run two suites against one database at once. On a 6 GB Docker VM, four parallel shards with tmpfs Postgres
exhausted memory. One database container per concurrent run, with `-m` caps, works.

## 3. Suites

```bash
$RUN property                 # Hypothesis properties (no DB needed)
$RUN clinical 1               # ... clinical 2, 3, 4: the repository's own clinical suite, sharded like CI
$RUN geper                    # geper + bridge suites with coverage
$RUN kim                      # kim_pipeline suite with coverage
$RUN qa_clinical_api          # the repository's existing qa/clinical_api tests
$RUN authz                    # authorisation matrix (what CI runs)
$RUN schemathesis             # Schemathesis (QA_FUZZ_EXAMPLES, default 25)
$RUN load                     # locust: QA_LOAD_USERS (20), QA_LOAD_SECONDS (60)
$RUN mutmut norm              # ... mutmut acmg, mutmut password
$RUN mypy_wide                # mypy-wide.ini on Linux
$RUN pip_audit                # pip-audit of the installed runner environment
# patient portal E2E: mount the portal's built bundle (patient-geper `npm run build` -> dist/)
docker run ... -v <patient-geper>/dist:/portal-dist:ro --shm-size=512m geper-qa:2026-12-17 bash /src-ro/audit/2026-12-17/audit/run_in_container.sh e2e
```

Results go to `qa-out/<suite>[_<shard>]/` (`pytest.log`, `junit.xml`, `coverage.xml`, `exit_code`). Schemathesis
failures are in `qa-out/schemathesis/schemathesis_failures.json`. E2E screenshots, Playwright traces and axe results are in
`qa-out/e2e/e2e/`.

## 4. OWASP ZAP baseline (against the local E2E site)

```bash
docker run -d --name qa-e2e --network container:qa-db -e QA_ZAP_HOLD_SECONDS=1500 -e QA_E2E_PORT=8765 -e PYTEST_ADDOPTS="-k E9" \
  -e CLINICAL_TEST_DSN=... -v $PWD:/src-ro:ro -v <dist>:/portal-dist:ro -v $PWD/qa-out/zap:/out geper-qa:2026-12-17 \
  bash /src-ro/audit/2026-12-17/audit/run_in_container.sh e2e
# when qa-out/zap/e2e/e2e/zap_ready exists:
docker run --rm --network container:qa-e2e -v $PWD/qa-out/zap/wrk:/zap/wrk:rw ghcr.io/zaproxy/zaproxy:stable \
  zap-baseline.py -t http://127.0.0.1:8765/app/ -m 3 -J zap_baseline.json -r zap_baseline.html -I
touch qa-out/zap/e2e/e2e/zap_done
```

## 5. GIAB HG002 benchmark and VEP check

```bash
docker run --rm -u root -v $PWD/audit/2026-12-17/giab:/giab:ro -v $PWD/giab-data:/data geper-qa-giab:2026-12-17 \
  bash /giab/fetch_hg002_region.sh /data chr20:10000000-10500000
docker run --rm -u root -v $PWD:/src-ro:ro -v $PWD/audit/2026-12-17/giab:/giab:ro -v $PWD/giab-data:/data -v $PWD/giab-out:/out \
  -w /src-ro -e PYTHONPATH=/src-ro/kim_pipeline:/src-ro geper-qa-giab:2026-12-17 python -B /giab/run_giab.py /data /out
docker run --rm -u root -v $PWD/giab-out:/out geper-qa-giab:2026-12-17 bash -c \
  "bcftools sort /out/vc/filtered_variants.vcf -Oz -o /out/calls.vcf.gz && tabix -p vcf /out/calls.vcf.gz"
docker run --rm --entrypoint bash -v $PWD/giab-data:/data -v $PWD/giab-out:/out realtimegenomics/rtg-tools:latest -c \
  "rtg format -o /out/chr20.sdf /data/chr20.fa && rtg vcfeval -b /data/truth.vcf.gz -c /out/calls.vcf.gz \
   -e /data/truth.bed -t /out/chr20.sdf -o /out/vcfeval_gt --ref-overlap --vcf-score-field QUAL"
# VEP 115 in database mode (no 20 GB cache): the stage's own flags minus --cache/--offline/--fork/--af*
docker run --rm -v $PWD/giab-out:/out ensemblorg/ensembl-vep:release_115.0 vep --input_file /out/calls.vcf.gz \
  --output_file /out/vep/calls.vep.vcf --format vcf --vcf --database --assembly GRCh38 --hgvs --symbol --canonical \
  --mane --numbers --sift b --polyphen b --variant_class --biotype --no_stats --force_overwrite
# if --database mode is too slow (it was: 0 records in 25 min), use Ensembl's REST VEP instead. Only public GIAB calls go there.
python -I audit/2026-12-17/giab/vep_rest_to_vcf.py giab-out/calls.vcf.gz giab-out/vep/calls.vep.vcf
docker run --rm -v $PWD:/src-ro:ro -v $PWD/giab-out:/out -w /src-ro -e PYTHONPATH=/src-ro/kim_pipeline:/src-ro \
  geper-qa:2026-12-17 python -B audit/2026-12-17/giab/vep_check.py compare /out/vep/calls.vep.vcf /out/vep/vep_check.json
```

The EBI vcf-validator v0.11.0 binary (GitHub release, checksums in `qa-tool-versions.txt`) checks the pipeline VCFs:
`vcf_validator_linux -i <vcf> -l warning -r summary,text -o <dir>` and `vcf_assembly_checker_linux -i <vcf> -f chr20.fa`.

## 6. Static analysis (host venv)

```bash
python -m venv .qa-venv && .qa-venv/bin/pip install -r audit/2026-12-17/requirements-qa.txt
ruff check . ; mypy ; mypy --config-file mypy-wide.ini
bandit -r clinical geper kim_pipeline bridge shared scripts -f json -o bandit.json
semgrep scan --config p/python --config p/security-audit --json -o semgrep.json
pip-audit -r clinical/requirements.lock ; pip-audit -r geper/requirements.txt
docker run --rm -v $PWD:/src zricethezav/gitleaks:latest detect -s /src --redact -f json -r /src/../gitleaks.json
docker run --rm -v $PWD:/src aquasec/trivy:latest fs /src ; ... config /src ; ... image <base images>
python audit/2026-12-17/static_appendix.py <raw-output-dir> audit/2026-12-17/STATIC_FINDINGS.md
```

Keep raw scanner output out of the repository: it can contain the text a secret scanner matched.
