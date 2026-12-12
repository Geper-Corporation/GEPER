"""
Regression tests for scripts/ci_shard.py, the deterministic file sharding behind the clinical CI matrix.

The property that matters is COMPLETENESS: a shard plan that drops one test file would turn CI green over untested code, which is why the
clinical job was sharded rather than trimmed. These tests pin the partition, the determinism, the balance, and that the workflow's
matrix and the planner agree on the shard count.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml


REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("ci_shard", REPO / "scripts" / "ci_shard.py")
ci_shard = importlib.util.module_from_spec(_spec)
sys.modules["ci_shard"] = ci_shard
_spec.loader.exec_module(ci_shard)

CLINICAL_DIR = REPO / "clinical" / "tests"
WORKFLOW = (REPO / ".github" / "workflows" / "pytest.yml").read_text(encoding="utf-8")


def test_every_clinical_test_file_is_in_exactly_one_shard_for_any_shard_count():
    files = ci_shard.test_files(CLINICAL_DIR)
    assert len(files) > 200
    for n in (1, 2, 3, 4, 5, 8):
        bins = ci_shard.assign(files, n, ci_shard.load_weights())
        flat = [f for b in bins for f in b]
        assert sorted(flat) == sorted(files), f"{n} shards"
        assert len(flat) == len(set(flat)), f"{n} shards: a file appears twice"


def test_the_plan_is_deterministic():
    files = ci_shard.test_files(CLINICAL_DIR)
    weights = ci_shard.load_weights()
    assert ci_shard.assign(files, 4, weights) == ci_shard.assign(list(reversed(files)), 4, weights)


def test_the_shards_are_balanced():
    files = ci_shard.test_files(CLINICAL_DIR)
    weights = ci_shard.load_weights()
    loads = [sum(ci_shard.cost(f, weights) for f in b) for b in ci_shard.assign(files, 4, weights)]
    assert max(loads) <= 1.15 * (sum(loads) / 4), loads


def test_a_new_file_with_no_measured_weight_is_still_planned(tmp_path, monkeypatch):
    files = ["clinical/tests/test_brand_new_file.py"]
    assert ci_shard.assign(files, 3, {})[0] == files or any(files[0] in b for b in ci_shard.assign(files, 3, {}))
    assert ci_shard.cost(files[0], {}) >= 1.0  # a missing file costs the floor, never zero or an error


def test_helpers_and_fixtures_are_not_treated_as_test_files():
    files = ci_shard.test_files(CLINICAL_DIR)
    assert not {Path(f).name for f in files} & {"conftest.py", "db_guard.py", "audit_anchor_support.py", "__init__.py"}
    assert "clinical/tests/test_ci_shard_plan.py" in files


def test_a_lost_or_duplicated_file_would_be_caught_by_the_completeness_comparison():
    import collections

    full = collections.Counter(["a::t1", "a::t2", "b::t1"])
    lost = collections.Counter(["a::t1", "b::t1"])
    twice = collections.Counter(["a::t1", "a::t2", "b::t1", "b::t1"])
    assert full - lost and not (lost - full)
    assert twice - full and not (full - twice)


def test_uuid_parameter_ids_are_blanked_so_a_random_id_is_not_a_false_alarm():
    one = ci_shard._normalise("t.py::T::test_x[491db40b-4c5b-4f2e-9222-f5818c3bd626]")
    two = ci_shard._normalise("t.py::T::test_x[30b3b91a-865c-46e2-afb3-4e539e2a4ce6]")
    assert one == two == "t.py::T::test_x[<uuid>]"


def test_the_workflow_matrix_and_the_planner_agree_on_the_shard_count():
    matrix = re.search(r"shard:\s*\[([0-9,\s]+)\]", WORKFLOW)
    assert matrix, "the clinical job must declare a `shard: [1, 2, ...]` matrix"
    declared = [int(x) for x in matrix.group(1).split(",")]
    assert declared == list(range(1, len(declared) + 1))
    counts = set(re.findall(r"ci_shard\.py (?:files|check)[^\n]*--shards (\d+)", WORKFLOW))
    assert counts == {str(len(declared))}, (counts, declared)


def test_no_selection_flag_can_hide_a_test_in_the_clinical_shard_command():
    doc = yaml.safe_load(WORKFLOW)
    for job in ("clinical-tests", "qa-clinical-api-tests", "qa-pipeline-tests"):
        for step in doc["jobs"][job]["steps"]:
            run = " ".join(step.get("run", "").split())
            if "pytest" not in run:
                continue
            for banned in (" -k ", "--deselect", "--ignore", "pytest -m ", " -m \"", "--lf", "--ff", "--maxfail", " -x "):
                assert banned not in run + " ", (job, banned)
        assert "PYTEST_ADDOPTS" not in str(doc["jobs"][job]), job


# ── the workflow's own scripts, executed (what can be proven without a GitHub runner) ─────────────────────────────────────────────


DOC = yaml.safe_load(WORKFLOW)


def _step(job: str, name_prefix: str) -> dict:
    return next(s for s in DOC["jobs"][job]["steps"] if s.get("name", "").startswith(name_prefix))


def test_the_workflow_job_graph_is_wired():
    jobs = DOC["jobs"]
    assert jobs["clinical-tests"]["strategy"] == {"fail-fast": False, "matrix": {"shard": [1, 2, 3, 4]}}
    assert set(jobs["clinical-tests-complete"]["needs"]) == {"clinical-tests", "clinical-shard-plan"}
    assert str(jobs["clinical-tests-complete"]["if"]).replace(" ", "") == "${{always()}}"
    assert jobs["clinical-tests-complete"]["name"] == "clinical/ pytest (PostgreSQL)", "the pre-sharding check name is kept"
    assert "needs" not in jobs["clinical-tests"] and "needs" not in jobs["clinical-shard-plan"]
    names = [j["name"] for j in jobs.values()]
    assert len(names) == len(set(names)), "two jobs share a check name"


def test_each_shard_has_its_own_database_and_the_qa_job_has_another():
    for job in ("clinical-tests", "qa-clinical-api-tests"):
        assert "postgres" in DOC["jobs"][job]["services"], job
        assert DOC["jobs"][job]["env"]["CLINICAL_TEST_DB_DISPOSABLE"] == "1"
    assert DOC["jobs"]["clinical-shard-plan"].get("services") is None, "collection needs no database"


@pytest.mark.parametrize("shard", [1, 2, 3, 4])
def test_the_shard_step_resolves_a_non_empty_file_list_under_bash_e(shard):
    """Runs the workflow's own shell up to (not including) the pytest line, from the job's working directory."""
    script = _step("clinical-tests", "Run pytest")["run"].replace("${{ matrix.shard }}", str(shard))
    head = script[: script.index("python -m pytest")]
    shim = f'python() {{ "{sys.executable}" "$@"; }}\n'
    done = subprocess.run(
        ["bash", "-e", "-c", shim + head + 'printf "%s\\n" "${FILES[@]}" > "$OUT"'],
        cwd=REPO / "clinical",
        env={**os.environ, "OUT": str(REPO / "clinical" / f".shard{shard}.tmp")},
        capture_output=True,
        text=True,
    )
    out = REPO / "clinical" / f".shard{shard}.tmp"
    try:
        assert done.returncode == 0, done.stderr
        files = out.read_text().split()
    finally:
        out.unlink(missing_ok=True)
    assert files and all(f.startswith("tests/") and (REPO / "clinical" / f).is_file() for f in files), files
    assert f"shard {shard}/4: {len(files)} test files" in done.stdout


def test_the_four_shard_steps_together_cover_every_clinical_test_file_once():
    seen = []
    for shard in (1, 2, 3, 4):
        planned = subprocess.run(
            [sys.executable, str(REPO / "scripts" / "ci_shard.py"), "files", "--dir", "clinical/tests", "--shards", "4", "--index", str(shard)],
            capture_output=True, text=True, check=True,
        ).stdout.split()
        seen += planned
    assert sorted(seen) == ci_shard.test_files(CLINICAL_DIR)


AGGREGATE = next(s for s in DOC["jobs"]["clinical-tests-complete"]["steps"] if "Every shard" in s.get("name", ""))["run"]
AGGREGATE_PY = textwrap.dedent(AGGREGATE.split("python3 - <<'PY'\n", 1)[1].split("\nPY", 1)[0])


@pytest.mark.parametrize(
    "results, expected",
    [
        ({"clinical-tests": "success", "clinical-shard-plan": "success"}, 0),
        ({"clinical-tests": "failure", "clinical-shard-plan": "success"}, 1),
        ({"clinical-tests": "success", "clinical-shard-plan": "failure"}, 1),
        ({"clinical-tests": "cancelled", "clinical-shard-plan": "success"}, 1),
        ({"clinical-tests": "skipped", "clinical-shard-plan": "success"}, 1),
    ],
)
def test_the_aggregate_job_is_green_only_when_every_need_succeeded(results, expected):
    needs = {k: {"result": v, "outputs": {}} for k, v in results.items()}
    done = subprocess.run([sys.executable, "-c", AGGREGATE_PY], env={**os.environ, "RESULTS": json.dumps(needs)}, capture_output=True, text=True)
    assert done.returncode == expected, done.stdout + done.stderr


def test_every_qa_test_file_is_run_by_some_workflow_job():
    """A QA file added later must not sit unrun, which is how the whole pack went unrun before."""
    qa_files = sorted(p.relative_to(REPO).as_posix() for p in (REPO / "qa").rglob("test_*.py"))
    assert len(qa_files) >= 8
    for f in qa_files:
        directory = f.rsplit("/", 1)[0]
        assert f in WORKFLOW or f"{directory} " in WORKFLOW or f"{directory}\n" in WORKFLOW or f"../{f}" in WORKFLOW, f"no CI job runs {f}"
    # the three that are not run as a directory are named explicitly
    for f in ("test_qa_interpretation.py", "test_qa_report.py", "test_qa_recovery.py", "test_qa_fastq.py"):
        assert f in WORKFLOW
