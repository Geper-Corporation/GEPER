#!/usr/bin/env bash
# Runs one audit suite inside the geper-qa image (audit/2026-12-17/Dockerfile.qa), mirroring .github/workflows/pytest.yml.
#
# The source is mounted READ-ONLY at /src-ro and copied to ~/work, so nothing a test writes (caches, logs, coverage
# data, throwaway databases) can land in the checkout. Results go to /out (a separate mount).
# On Windows, mount an LF export (`git -c core.autocrlf=false archive HEAD | tar -x`) plus the audit files, not the
# CRLF working tree: CI runs on LF files and several tests hash or byte-compare sources.
#
#   usage: run_in_container.sh <suite> [shard-index]
#   suites: property | geper | kim | clinical (needs shard 1-4) | qa_clinical_api | authz | schemathesis | e2e (mount the portal bundle at /portal-dist) | load | mutmut (shard = norm|acmg|password) | qa_pipeline | mypy_wide | pip_audit
#
# Database-backed suites need CLINICAL_TEST_DSN pointing at a DISPOSABLE pgvector server (see audit/2026-12-17/README.md);
# CLINICAL_TEST_DB_DISPOSABLE=1 is set here because the audit only ever points it at a container created for the run.
set -uo pipefail
suite="${1:?suite}"; shard="${2:-}"
out="/out/${suite}${shard:+_$shard}"
mkdir -p "$out"
WORK="$HOME/work"; rm -rf "$WORK" && cp -a /src-ro "$WORK"
cd "$WORK"
# CI runs on a git checkout and some tests call git (ls-files); a one-commit snapshot of the copy stands in for it.
if [ ! -d .git ]; then
  { git init -q && git add -A && git -c user.name=qa -c user.email=qa@example.invalid commit -qm "audit snapshot"; } >/dev/null 2>&1
fi
export PYTHONPATH="$WORK" PYTHONDONTWRITEBYTECODE=1 GEPER_LOG_DIR="$out/logs" COVERAGE_FILE="$out/.coverage"
pip install --user --no-deps --no-build-isolation -q -e . >"$out/pip_install_e.log" 2>&1 || echo "pip -e . failed (see log)"
export PATH="$HOME/.local/bin:$PATH"
pip freeze >"$out/pip_freeze.txt" 2>/dev/null

common_env() {
  export GEPER_DEV_INSECURE=1 CLINICAL_TEST_DB_DISPOSABLE=1
}

rc=0
case "$suite" in
  property)
    python -m pytest qa/property -p no:cacheprovider -q -rfEXxs --junitxml="$out/junit.xml" >"$out/pytest.log" 2>&1; rc=$? ;;
  geper)
    common_env
    export CLINICAL_REQUIRE_DB=1 GEPER_BLOCK_NETWORK=1 GEPER_REQUIRE_DEPS=1
    cd geper
    python -m pytest -c pytest.ini tests/ api/tests/ ../bridge/tests -rs -p no:cacheprovider \
      --cov=$WORK/geper --cov=$WORK/bridge --cov-report=xml:"$out/coverage.xml" --cov-report=term \
      --junitxml="$out/junit.xml" >"$out/pytest.log" 2>&1; rc=$? ;;
  kim)
    common_env
    cd kim_pipeline
    python -m pytest tests/ -rs -p no:cacheprovider --cov=$WORK/kim_pipeline --cov-report=xml:"$out/coverage.xml" \
      --cov-report=term --junitxml="$out/junit.xml" >"$out/pytest.log" 2>&1; rc=$?
    python -m pytest ../qa/pipeline/test_qa_fastq.py -rs -p no:cacheprovider --junitxml="$out/junit_qa_fastq.xml" \
      >"$out/pytest_qa_fastq.log" 2>&1 || rc=$? ;;
  clinical)
    common_env
    export CLINICAL_REQUIRE_DB=1
    mapfile -t FILES < <(python scripts/ci_shard.py files --dir clinical/tests --shards 4 --index "$shard" | sed 's#^clinical/##')
    echo "shard $shard/4: ${#FILES[@]} files" >"$out/shard.txt"
    cd clinical
    python -m pytest "${FILES[@]}" -rs -p no:cacheprovider --cov=$WORK/clinical --cov-report=xml:"$out/coverage.xml" \
      --cov-report=term --junitxml="$out/junit.xml" >"$out/pytest.log" 2>&1; rc=$? ;;
  qa_clinical_api)
    common_env; export CLINICAL_REQUIRE_DB=1
    python -m pytest qa/clinical_api -rs -p no:cacheprovider --junitxml="$out/junit.xml" >"$out/pytest.log" 2>&1; rc=$? ;;
  authz)
    # what CI runs (qa-clinical-api-tests job): the cross-tenant / cross-patient authorisation matrix
    common_env; export CLINICAL_REQUIRE_DB=1
    python -m pytest qa/api_fuzz -rA -s -p no:cacheprovider --junitxml="$out/junit.xml" >"$out/pytest.log" 2>&1; rc=$? ;;
  schemathesis)
    common_env; export CLINICAL_REQUIRE_DB=1 QA_OUT="$out"
    PYTHONPATH="$WORK:$WORK/qa/api_fuzz" python -m pytest audit/2026-12-17/schemathesis -rA -s -p no:cacheprovider \
      --junitxml="$out/junit.xml" >"$out/pytest.log" 2>&1; rc=$? ;;
  e2e)
    common_env; export CLINICAL_REQUIRE_DB=1 QA_OUT="$out" QA_PORTAL_DIST="${QA_PORTAL_DIST:-/portal-dist}"
    PYTHONPATH="$WORK:$WORK/qa/api_fuzz" python -m pytest audit/2026-12-17/e2e -rA -p no:cacheprovider --junitxml="$out/junit.xml" \
      >"$out/pytest.log" 2>&1; rc=$? ;;
  load)
    common_env; export CLINICAL_REQUIRE_DB=1 QA_OUT="$out"
    PYTHONPATH="$WORK:$WORK/qa/api_fuzz" python -m pytest audit/2026-12-17/load -rA -s -p no:cacheprovider -p no:locust --junitxml="$out/junit.xml" \
      >"$out/pytest.log" 2>&1; rc=$? ;;
  mutmut)
    common_env; export CLINICAL_REQUIRE_DB=1 GEPER_BLOCK_NETWORK=1
    bash "$WORK/audit/2026-12-17/mutation/run_mutmut.sh" "$shard" "$out"; rc=$? ;;
  qa_pipeline)
    common_env
    python -m pytest qa/pipeline -rs -p no:cacheprovider --ignore=qa/pipeline/test_qa_fastq.py --junitxml="$out/junit.xml" \
      >"$out/pytest.log" 2>&1; rc=$? ;;
  mypy_wide)
    python -m mypy --config-file=mypy-wide.ini >"$out/mypy_wide.log" 2>&1; rc=$? ;;
  pip_audit)
    pip install --user -q pip-audit >/dev/null 2>&1
    python -m pip_audit --local --progress-spinner off -f json -o "$out/pip_audit_installed.json" >"$out/pip_audit.log" 2>&1; rc=$? ;;
  *) echo "unknown suite $suite"; exit 2 ;;
esac
echo "$rc" >"$out/exit_code"
echo "suite=$suite shard=$shard exit=$rc"
exit "$rc"
