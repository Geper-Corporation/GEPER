"""
geper/tests/test_ops_n07_ci_and_image_pins.py
─────────────────────────────────────────────
OPS-N04 (the processing/engine image had a floating base tag, no lock and open-ended ranges) and OPS-N07 (CI never built an image,
validated Compose, scanned dependencies or secrets, or ran several test directories).

STATIC: these read files. They prove the files say what they should and that the pieces agree with each other (one digest, one set of
versions). They do NOT prove that GitHub Actions runs the new jobs, that the slim image builds, or that the processing image builds
with the constraints file: those need a CI run and a Docker daemon (see the closure report).
"""

from __future__ import annotations

import pathlib
import re

import pytest
import yaml

REPO = pathlib.Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ".github" / "workflows" / "pytest.yml"
DOCKERFILE = REPO / "Dockerfile"
SLIM = REPO / "clinical" / "Dockerfile.slim"
CONSTRAINTS = REPO / "geper" / "requirements.constraints.txt"
DIGEST = r"sha256:[0-9a-f]{64}"


@pytest.fixture(scope="module")
def workflow():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _all_steps(workflow):
    for name, job in workflow["jobs"].items():
        for step in job.get("steps", []):
            yield name, step


# ── OPS-N07: pins in the workflow ────────────────────────────────────────────────────────────────────────────────────────


def test_every_action_is_pinned_to_a_commit_sha_not_a_movable_tag(workflow):
    seen = 0
    for job, step in _all_steps(workflow):
        uses = step.get("uses")
        if uses:
            seen += 1
            assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", uses), f"{job}: {uses}"
    assert seen >= 10


def test_the_sha_comments_name_the_release_so_a_reader_can_tell_what_was_pinned():
    for line in WORKFLOW.read_text(encoding="utf-8").splitlines():
        if "uses: actions/" in line:
            assert re.search(r"@[0-9a-f]{40} # v\d+\.\d+\.\d+$", line), line


def test_the_job_containers_and_postgres_services_are_pinned_by_digest_to_the_files_they_must_equal(workflow):
    dockerfile_digest = re.search(
        rf"^ARG PYTHON_IMAGE=python:3\.12-slim-bookworm@({DIGEST})$", DOCKERFILE.read_text(), re.M
    )
    slim_digest = re.search(rf"^ARG PYTHON_IMAGE=python:3\.12-slim-bookworm@({DIGEST})$", SLIM.read_text(), re.M)
    assert dockerfile_digest and slim_digest and dockerfile_digest.group(1) == slim_digest.group(1)
    compose = yaml.safe_load((REPO / "docker-compose.clinical.yml").read_text(encoding="utf-8"))
    # Migration 0047 (Soma's knowledge base) needs pgvector, so the database image is the pgvector project's PostgreSQL 16 image, pinned by digest.
    compose_pg = re.search(
        rf"pgvector/pgvector:0\.8\.7-pg16-bookworm@({DIGEST})", compose["services"]["clinical-db"]["image"]
    ).group(1)
    containers = [job["container"] for job in workflow["jobs"].values() if "container" in job]
    services = [svc["image"] for job in workflow["jobs"].values() for svc in job.get("services", {}).values()]
    # three postgres services: the geper job, the (sharded) clinical job, and the QA clinical-API job. Every one is still pinned to the digest
    # below; the count only moves when a job that needs its own database is added.
    assert len(containers) == 2 and len(services) == 3
    for image in containers:
        assert image == f"python:3.12-slim-bookworm@{dockerfile_digest.group(1)}", image
    for image in services:
        assert image == f"pgvector/pgvector:0.8.7-pg16-bookworm@{compose_pg}", image


# ── OPS-N07: the new jobs ───────────────────────────────────────────────────────────────────────────────────────────────


def _job_script(workflow, job):
    return "\n".join(step.get("run", "") for step in workflow["jobs"][job]["steps"])


def test_the_new_jobs_exist_with_a_bounded_timeout_and_no_widened_token(workflow):
    for job in ("deployment-files", "dependency-audit", "secret-scan"):
        assert job in workflow["jobs"], job
        assert isinstance(workflow["jobs"][job]["timeout-minutes"], int)
        assert "permissions" not in workflow["jobs"][job]


def test_compose_validation_covers_all_three_files_and_every_profile(workflow):
    script = _job_script(workflow, "deployment-files")
    for name in ("docker-compose.yml", "docker-compose.processing.yml", "docker-compose.clinical.yml"):
        assert f"-f {name}" in script and (REPO / name).is_file(), name
    assert "--profile with-db --profile ops --profile test config" in script
    # the processing file's ${VAR:?} guards need values; only placeholders
    step = next(
        s for s in workflow["jobs"]["deployment-files"]["steps"] if s.get("name", "").startswith("Compose files")
    )
    assert {"GEPER_VCF_HOST_DIR", "GEPER_API_KEYS", "GEPER_CORS_ORIGINS"} <= set(step["env"])
    assert "CLINICAL_WORKER_DSN" not in step["env"] and "password" not in str(step["env"]).lower()


def test_ci_checks_resource_limits_and_the_absence_of_a_by_value_dsn(workflow):
    script = _job_script(workflow, "deployment-files")
    for key in ("mem_limit", "memswap_limit", "cpus", "pids_limit"):
        assert key in script
    assert "CLINICAL_(WORKER_)?DSN" in script


def test_ci_builds_the_slim_image_runs_it_unprivileged_and_proves_the_legacy_image_refuses(workflow):
    script = _job_script(workflow, "deployment-files")
    assert "docker build -f clinical/Dockerfile.slim --target runtime" in script
    assert '"10001"' in script and "import fastapi" in script
    assert "-f clinical/Dockerfile " in script and "SUPERSEDED" in script
    assert "bash bin/guard-tests.sh" in script and (REPO / "bin" / "guard-tests.sh").is_file()
    assert "node --test frontend/chromosome-explorer/tests/explorer.test.mjs" in script
    assert (REPO / "frontend" / "chromosome-explorer" / "tests" / "explorer.test.mjs").is_file()


def test_the_audit_job_covers_both_clinical_locks_and_the_constraints_file(workflow):
    script = _job_script(workflow, "dependency-audit")
    for path in ("clinical/requirements.lock", "clinical/requirements-dev.lock", "geper/requirements.constraints.txt"):
        assert path in script and (REPO / path).is_file(), path
    assert re.search(r'pip install "pip-audit==\d+\.\d+\.\d+"', script)
    assert "--no-deps --disable-pip" in script


def test_the_secret_scan_uses_the_version_the_pre_commit_hook_uses_over_the_full_history(workflow):
    pre_commit = (REPO / ".pre-commit-config.yaml").read_text(encoding="utf-8")
    rev = re.search(r"gitleaks/gitleaks\n\s+rev: (v[\d.]+)", pre_commit).group(1)
    job = workflow["jobs"]["secret-scan"]
    assert f"gitleaks:{rev}" in _job_script(workflow, "secret-scan")
    assert job["steps"][0]["with"]["fetch-depth"] == 0


def test_every_repo_path_the_workflow_commands_name_exists(workflow):
    pattern = re.compile(
        r"(?<![\w./-])((?:clinical|geper|bin|shared|frontend|kim_pipeline|bridge)/[\w./-]+\.(?:yml|sh|lock|txt|mjs|py|ini|toml))"
    )
    missing = []
    for job, step in _all_steps(workflow):
        for path in pattern.findall(step.get("run", "")):
            if not (REPO / path).exists():
                missing.append((job, path))
    assert not missing, missing


def _pytest_targets(workflow):
    """Directories (relative to the repository root) that a workflow command hands to pytest or node --test."""
    covered = set()
    for name, job in workflow["jobs"].items():
        base = pathlib.PurePosixPath((job.get("defaults", {}).get("run", {}) or {}).get("working-directory", "."))
        for step in job.get("steps", []):
            working = pathlib.PurePosixPath(step.get("working-directory", base))
            for line in step.get("run", "").splitlines():
                if "pytest" in line and "-m pytest" in line:
                    for token in line.split("pytest", 1)[1].split():
                        if token.startswith("-") or "/" not in token:
                            continue
                        path = (REPO / pathlib.Path(*working.parts) / token).resolve()
                        covered.add(path)
                # a SHARDED run (scripts/ci_shard.py) names its directory in `--dir`, not as a pytest argument. Completeness of the
                # shards is enforced separately and strictly: the `clinical-shard-plan` job fails unless the shards partition the collection.
                if "scripts/ci_shard.py files" in line and "--dir " in line:
                    covered.add((REPO / line.split("--dir ", 1)[1].split()[0]).resolve())
                if "node --test" in line:
                    covered.add((REPO / line.split("node --test", 1)[1].strip().split()[0]).resolve().parent)
    return covered


def _test_directories():
    found = set()
    for pattern in ("test_*.py", "*.test.mjs"):
        for path in REPO.rglob(pattern):
            parts = path.relative_to(REPO).parts
            if any(p in (".git", "node_modules", "site-packages", "git", "build", "__pycache__") for p in parts):
                continue
            if "tests" in parts:
                found.add(REPO.joinpath(*parts[: parts.index("tests") + 1]).resolve())
    return found


def test_every_tests_directory_in_the_repository_is_run_by_a_workflow_command(workflow):
    directories = _test_directories()
    assert len(directories) >= 6, (
        directories
    )  # non-vacuous: shared, clinical, geper, geper/api, kim_pipeline, bridge, frontend
    covered = _pytest_targets(workflow)
    uncovered = sorted(str(d.relative_to(REPO)) for d in directories if d not in covered)
    assert not uncovered, f"no workflow command runs: {uncovered}"


# ── OPS-N04: the processing image ───────────────────────────────────────────────────────────────────────────────────────


def _instructions(path):
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    text = re.sub(r"\\\n", " ", text)
    return [line.strip() for line in text.split("\n") if line.strip() and not line.strip().startswith("#")]


def test_both_stages_of_the_root_image_start_from_the_digest_pinned_argument():
    lines = _instructions(DOCKERFILE)
    assert lines.index(next(line for line in lines if line.startswith("ARG PYTHON_IMAGE="))) < lines.index(
        next(line for line in lines if line.startswith("FROM "))
    ), "a global ARG must precede the first FROM"
    froms = [line for line in lines if line.startswith("FROM ")]
    assert froms == ["FROM ${PYTHON_IMAGE} AS builder", "FROM ${PYTHON_IMAGE} AS runtime"]
    assert not any(re.match(r"FROM python:", line) for line in lines)


def test_pip_is_pinned_and_the_model_stack_is_installed_from_the_hashed_lock():
    # OPS-N04 / PIPE-12 closure (W4) re-authored this test: it used to assert that the two requirements files were installed with
    # `-c geper-constraints.txt`. The image now installs ONE hash-pinned lock instead (generated with that constraints file honoured, see
    # the lock's header and test_ops_n04_model_stack_lock.py), so the constraints no longer need to reach the image and the install is
    # stricter: `--require-hashes --no-deps` refuses any unlisted file or package.
    lines = _instructions(DOCKERFILE)
    assert 'RUN pip install --no-cache-dir "pip==' in " ".join(lines) and "--upgrade pip" not in " ".join(lines)
    # The lock path and the torch index are build args so that ONE Dockerfile builds both the CPU and the CUDA image
    # (2026-12-18). The DEFAULTS are what this test guards -- an ordinary `docker build` must still be the CPU image,
    # installed from the CPU index and the CPU lock -- so assert the defaults AND that the COPY/RUN actually use them.
    assert "ARG MODEL_STACK_LOCK=geper/requirements-model-stack.lock" in lines
    assert "ARG TORCH_INDEX_URL=https://download.pytorch.org/whl/cpu" in lines
    assert "COPY ${MODEL_STACK_LOCK} /tmp/geper-model-stack.lock" in lines
    run = next(line for line in lines if "-r /tmp/geper-model-stack.lock" in line)
    assert run.startswith("RUN pip install ")
    for flag in (
        "--require-hashes",
        "--no-deps",
        "--index-url ${TORCH_INDEX_URL}",
        "--extra-index-url https://pypi.org/simple",
    ):
        assert flag in run, flag
    assert "-r /tmp/geper-requirements.txt" not in " ".join(
        lines
    )  # no unhashed requirements install is left in the image build


def _pins(path):
    pins = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            match = re.fullmatch(r"([A-Za-z0-9_.\-]+)==([A-Za-z0-9_.\-+!]+)", line)
            assert match, f"not an exact, extras-free pin: {line!r}"
            pins[re.sub(r"[-_.]+", "-", match.group(1)).lower()] = match.group(2)
    return pins


def test_the_constraints_are_exact_pins_that_equal_the_clinical_lock_they_come_from():
    constraints = _pins(CONSTRAINTS)
    lock = _pins(REPO / "clinical" / "requirements.lock")
    assert constraints, "empty constraints"
    for name, version in constraints.items():
        assert lock.get(name) == version, f"{name}: constraints {version}, clinical lock {lock.get(name)}"


def test_the_constraints_cover_the_libraries_the_requirements_files_leave_open():
    constraints = _pins(CONSTRAINTS)
    for name in (
        "fastapi",
        "uvicorn",
        "requests",
        "pillow",
        "reportlab",
        "pyyaml",
        "psycopg",
        "psycopg-binary",
        "pydantic",
    ):
        assert name in constraints, name


def test_the_constraints_never_pin_the_validated_ml_stack_a_second_time():
    """torch, transformers, ... are already exact in geper/requirements.txt; a second declaration is a second source of truth."""
    constraints = _pins(CONSTRAINTS)
    for name in ("torch", "torchvision", "torchaudio", "transformers", "einops", "rna-fm", "evo2", "omegaconf"):
        assert name not in constraints, name


def test_ci_installs_the_geper_and_kim_requirements_with_the_same_constraints_file(workflow):
    scripts = [
        (job, step.get("run", "")) for job, step in _all_steps(workflow) if "-r requirements.txt" in step.get("run", "")
    ]
    by_job = dict(scripts)
    assert "-c requirements.constraints.txt -r requirements.txt" in by_job["geper-tests"]
    assert "-c ../geper/requirements.constraints.txt -r requirements.txt" in by_job["kim_pipeline-tests"]


def test_the_constraints_file_says_what_it_does_not_cover():
    text = CONSTRAINTS.read_text(encoding="utf-8")
    assert "STILL FLOAT" in text.upper() or "still float" in text
