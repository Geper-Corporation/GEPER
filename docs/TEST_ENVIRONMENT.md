# Reproducible, isolated test environment

Nothing here is clinical validation. It only makes the software test runs repeatable and keeps concurrent
runners from corrupting each other.

## 1. Isolation rule (read first)

The clinical database fixtures **drop schemas**. One PostgreSQL cluster must therefore never be shared by two runners
(two agents, two worktrees, a developer and a runner). Give every runner its own cluster and port:

```bash
eval "$(scripts/private_test_pg.sh start my-runner)"   # exports CLINICAL_TEST_DSN (+ DISPOSABLE/REQUIRE flags)
# ... run tests ...
scripts/private_test_pg.sh stop my-runner
```

The port is derived from the runner name (override with `GEPER_TEST_PG_PORT`); data lives under
`/tmp/geper_test_pg/<runner>` (never in the repo). Never point `CLINICAL_TEST_DSN` at a database that holds data.

Also: agent git worktrees under `.claude/worktrees/` hold full copies of the test tree. Source-scanning guard tests
(`test_ops_n07_ci_and_image_pins.py::test_every_tests_directory_in_the_repository_is_run_by_a_workflow_command`,
the clinical structural guards) count those copies and fail. **Remove or merge worktrees before a full run.**

## 2. Python environments

| Purpose | Python | Install |
|---|---|---|
| GEPER + API + bridge tests (CI-equivalent) | 3.12 (CI uses the version in `.github/workflows`) | CPU torch first, then the pinned requirements |
| Kim pipeline tests | same | `kim_pipeline/requirements*.txt` |
| Clinical tests | same | `clinical/requirements.txt` + `bcrypt` |

## Quick start (do this first, in every fresh checkout)

```bash
pip install -e .        # from the repository root: makes the `shared` package importable, including in subprocesses
```

Without it the Kim pipeline CLI (`kim_pipeline/main.py`) refuses to start and says so (exit code 2); before this check it failed deep in an
import with `No module named 'shared'` (QA-ENV-008), and the Kim tests that spawn `main.py` failed the same way.

```bash
python3.12 -m venv .venv-geper && . .venv-geper/bin/activate
pip install --index-url https://download.pytorch.org/whl/cpu torch==2.14.1 torchvision==0.29.1   # QA-F02: no torchaudio
pip install -c geper/requirements.constraints.txt -r geper/requirements.txt
pip install bcrypt pytest   # plus the CI-pinned test extras
```

`huggingface_hub` and `transformers` come in through `geper/requirements.txt`; without them the model-plugin
tests (`test_model_capability.py` plugin-integration cases, `test_negative_result_orchestrator.py`) skip or fail on a
light host. The whole model stack runs on CPU only; no GPU is needed or exercised.

## 3. Running the suites (package roots conflict, run separately)

```bash
# GEPER + API + bridge (the CI geper job; keep the pinned --deselect list from the workflow)
cd geper && GEPER_DEV_INSECURE=1 python -m pytest -c pytest.ini tests/ api/tests/ ../bridge/tests -rs

# Kim pipeline (its own root, because both trees define a top-level `pipeline` package)
cd kim_pipeline && PYTHONPATH=kim_pipeline python -m pytest tests -rs

# Clinical platform (needs the private PostgreSQL above)
python -m pytest clinical/tests -rs
```

Lint/type: `ruff check .` (CI pins ruff 0.16.1), `mypy --config-file mypy.ini`.

## 4. What the environment cannot show

No GPU, no docker image build, no live NCBI/Ensembl/gnomAD/UniProt access, no model weights (the C3 driver and
others run with weights disabled or replayed from recorded fixtures). Skips are reported, never hidden: use `-rs`.

## 5. Real tools, Docker and security checks used for the closure runs

* Kim's real aligner path needs `minimap2` and `samtools` (`apt-get install minimap2 samtools bcftools bwa`). `freebayes` has no OS package: build the pinned,
  checksum-verified release with `scripts/build_freebayes.sh <prefix>` (`docs/FREEBAYES_PIN.md`; needs `meson ninja-build libhts-dev libwfa2-dev libsimde-dev
  liblzma-dev zlib1g-dev`) and put `<prefix>/bin` on `PATH`. Without it the real-caller tests skip with a reason (`kim_pipeline/tests/test_freebayes_real.py`,
  `bridge/tests/test_e2e_real_components.py`, `geper/api/tests/test_e2e_real_engine.py`); no other caller is ever substituted.
* Docker: `dockerd` was started inside the sandbox; the slim image builds with `docker build -f clinical/Dockerfile.slim -t geper-clinical:slim .`. Where an egress
  proxy re-signs TLS, `pip` inside the build needs that proxy's CA (do this in a throwaway copy of the Dockerfile, never in the repository file). Then
  `scripts/verify_slim_image.sh geper-clinical:slim <geper_results.json>` (set `PG_DSN_BASE` for the database-startup step).
* The variant-bearing worker test (`geper/api/tests/test_e2e_real_engine.py`) loads the model weights from the local cache and is opt-in: `E2E_REAL_MODELS=1`.
* Real-engine subprocess tests: `geper/tests/test_negative_result_subprocess.py`; real-aligner integration: `bridge/tests/test_e2e_real_components.py`. Both skip with a
  reason on a host without torch (and minimap2/samtools).
* Security: `bandit -ll` on the changed sources, `pip-audit -r clinical/requirements.lock`, `pip-audit --path <venv>/site-packages` for the resolved model stack.

## 6. Lessons from the final closure round

* **Run the suites with the workflow's hygiene variables**: `GEPER_REQUIRE_REAL_HEAVY_DEPS=1 GEPER_REQUIRE_DEPS=1 GEPER_BLOCK_NETWORK=1 GEPER_ALLOWED_SKIP_PATTERNS="Windows path feature,POSIX permission,evo2 cannot run on this host: Evo2 requires a CUDA GPU and none was detected,splicebert cannot run on this host: SpliceBERT is disabled by configuration"`. A local run without them passed while GitHub CI on the same commit failed. Run `tests/ api/tests/ ../bridge/tests` in ONE session as CI does; a conftest outside the rootdir applies to every test.
* The clinical suite and any other PostgreSQL user must not share a server concurrently (the clinical fixtures drop the public schema), and a scratch database left by an image check (`scripts/verify_slim_image.sh` creates `clinical`) must be dropped before the clinical suite runs.
* Disk: about 6 GB free was enough for the slim image and not for the full image (the model-stack `pip install` failed with `No space left on device`). Clear `/tmp/pytest-of-root` (it grows to several GB) before building.
* Docker in this sandbox: `dockerd --iptables=false --bridge=none` with `HTTPS_PROXY` in its environment, builds with `--network host`, and a throwaway Dockerfile copy that trusts the proxy CA and switches apt to HTTPS (never edit the repository Dockerfile for it).
* New this round: ruff, bandit and pip-audit were installed into the test venv (`pip install ruff bandit pip-audit`); `mypy==2.3.0` and `pydantic>=2.13,<3` as CI does.

* Model-inference tests that need weights (SpliceFormer, Enformer, Borzoi, and the variant-bearing real-engine worker test) are marked `real_model` and deselected by default. Run: `GEPER_RUN_REAL_MODEL_TESTS=1 pytest -c pytest.ini -m real_model tests/test_model_capability.py`, and `E2E_REAL_MODELS=1 pytest -c pytest.ini -m real_model api/tests/test_e2e_real_engine.py` with `CLINICAL_TEST_DSN` set. Details: `docs/MODEL_CAPABILITY.md`.
* The clinical suite needs PostgreSQL that does not run as root; start a disposable server as an unprivileged user (the data directory must be readable by that user, so not under a root-only scratch path).
