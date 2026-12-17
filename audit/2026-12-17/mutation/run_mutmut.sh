#!/usr/bin/env bash
# Audit STEP 2 (mutation testing, mutmut 3.x). Runs INSIDE the QA container from run_in_container.sh (suite "mutmut"),
# on the throw-away copy of the repository ($WORK), so the setup.cfg written here never reaches the repository.
# Targets (one per run): norm | acmg | password
#   norm      geper/pipeline/variant_normalization.py     tests: geper/tests/test_variant_normalization*.py
#   acmg      ACMGRuleEngine._combine (the 5-tier combiner) in geper/pipeline/acmg_rules.py
#             tests: geper/tests/test_acmg_net_points.py, test_ba1_stand_alone_handling.py, test_interpretation_outcome.py
#   password  clinical/password_policy.py                 tests: clinical/tests/test_closure_auth14_password_policy.py
set -uo pipefail
target=$1; out=$2
cd "${WORK:-$(cd "$(dirname "$0")/../../.." && pwd)}"
# geper's tests import its packages top-level (`from pipeline.variant_normalization import ...`, geper/ on sys.path), so for
# geper targets mutmut runs from inside geper/ and the mutated package is `pipeline`; mutant keys then match the imports.
case "$target" in
  norm)
    base="geper"; src="pipeline"; mutate="pipeline/variant_normalization.py"
    tests="tests/test_variant_normalization.py tests/test_variant_normalization_c1.py"; glob="" ;;
  acmg)
    base="geper"; src="pipeline"; mutate="pipeline/acmg_rules.py"
    tests="tests/test_acmg_net_points.py tests/test_ba1_stand_alone_handling.py tests/test_interpretation_outcome.py"
    glob='pipeline.acmg_rules.xǁACMGRuleEngineǁ_combine__mutmut_*' ;;
  password)
    base="."; src="clinical"; mutate="clinical/password_policy.py"
    tests="clinical/tests/test_closure_auth14_password_policy.py"; glob="" ;;
  *) echo "unknown target $target"; exit 2 ;;
esac
cd "$base"
{
  echo "[mutmut]"
  echo "source_paths=$src"
  echo "only_mutate=$mutate"
  echo "also_copy="
  # every top-level entry, dotfiles included (tests read e.g. .dockerignore), except the mutated tree, mutmut's own
  # output, this file and git metadata
  for d in * .[!.]* ; do
    [ -e "$d" ] || continue
    case "$d" in "$src"|mutants|setup.cfg|.git|.mutmut-cache) continue ;; esac
    echo "    $d"
  done
  echo "pytest_add_cli_args_test_selection="
  for t in $tests; do echo "    $t"; done
  echo "pytest_add_cli_args=-p no:cacheprovider -q -x"
} > setup.cfg
cat setup.cfg >"$out/setup.cfg"
if [ -n "$glob" ]; then timeout 3000 python -m mutmut run "$glob" >"$out/mutmut_run.log" 2>&1; else timeout 3000 python -m mutmut run >"$out/mutmut_run.log" 2>&1; fi
rc=$?
python -m mutmut results --all true >"$out/mutmut_results.txt" 2>&1 || python -m mutmut results >"$out/mutmut_results.txt" 2>&1
# the diff of every surviving mutant, for the report
grep -E ": (survived|no tests)" "$out/mutmut_results.txt" | awk -F: '{print $1}' | head -60 | while read -r m; do
  echo "=== $m"; python -m mutmut show "$m" 2>&1 | head -30
done >"$out/mutmut_survivors.txt"
exit $rc
