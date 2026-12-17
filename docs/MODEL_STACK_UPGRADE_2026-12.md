# Model stack upgrade, 2026-12-17 (QA-F02)

torch `2.7.1` → `2.14.1`, transformers `4.56.2` → `5.27.1`, torchvision
`0.22.1` → `0.29.1`, torchaudio removed.

This file records what the new pins were verified against, and — just as
importantly — what they were **not**.

**Update, 2026-12-17: the image was built from this lock.** `docker build` on the
root `Dockerfile` at `a6288d8` succeeded in 188s, 6.1GB, and the installed stack
inside it is the locked one: torch `2.14.1+cpu`, transformers `5.27.1`,
torchvision `0.29.1+cpu`, torchmetrics `1.9.0`, numpy `2.5.5`, **no torchaudio**.
`geper.pipeline.interpretation` imports there, so the ACMG path survives the
transformers 4 → 5 major jump at import time. Section 7 says what that still does
not cover — above all that no weights were loaded, so no inference ran.

## 1. Why

`pip-audit` on the old pins (run 2026-12-17 against PyPI's advisory data):

| package | old pin | advisories | first release that clears them |
|---|---|---|---|
| torch | 2.7.1 | 8 — PYSEC-2026-139, PYSEC-2025-193/194/195/203, PYSEC-2026-1856/1970/2286 | **2.13.0** (PYSEC-2025-194 is the last to be fixed) |
| transformers | 4.56.2 | 13 | **5.10.0** (PYSEC-2026-3929) |

No 4.x transformers release and no torch below 2.13 clears them, so the major
version bumps are forced, not optional. `torch==2.11.0` was checked explicitly
and still carries PYSEC-2025-194.

`torch==2.14.1` and `transformers==5.27.1` both report **no known
vulnerabilities**.

## 2. Why torchaudio is gone rather than re-pinned

GEPER imports torchaudio nowhere. It was pinned to torch's own version as a
defence: its compiled extension registers custom ops against torch's C++ API at
import time, so a build made for a different torch fails with `OSError:
undefined symbol: torch_library_impl` the moment *anything* in the process
imports it — which can surface while loading an unrelated model (ESM-2 was the
reported case, on Colab).

torchaudio's newest release is 2.11.x. **No release pairs with torch 2.14.1**,
so the pairing that fixed this can no longer be expressed. Installing none is
the safe end of the same rule: nothing registers ops against the wrong ABI.
Accordingly:

- `geper/requirements.txt` installs no torchaudio and explains why;
- `GEPER_Colab.ipynb` runs `pip uninstall -y torchaudio` (Colab ships its own);
- `verify_environment.check_torchaudio()` now **FAILS** while any torchaudio is
  importable, with `pip uninstall -y torchaudio` as the fix, and PASSES when it
  is absent;
- `geper/tests/test_torchaudio_pin_regression.py` was rewritten around the new
  rule and still covers the original Colab crash.

If torchaudio ever ships a release paired with this torch, pin that pair again
and restore the version check.

## 3. Enformer and Borzoi: both now `--no-deps`

Their published metadata still names transformers 4.x:

- `enformer-pytorch==0.8.12` → `transformers[torch]==4.56.2` (exact pin)
- `borzoi-pytorch==0.5.1` → `transformers>=4.57.6,<5.0.0`

Neither can be resolved alongside transformers 5.27.1, so **both** are installed
`--no-deps` (the Dockerfile already did this for Borzoi). enformer-pytorch
therefore left the lock's resolution and is hand-appended with its wheel hash,
like borzoi-pytorch and mmsplice; its *other* dependencies
(discrete-key-value-bottleneck-pytorch, einops, polars, pyfaidx, torchmetrics)
are now named in `requirements-model-stack.in` so they stay resolved and hashed.

Both models were then run on their **real weights** under both version sets
(section 5). Their outputs match to floating-point noise, so the declared
ceilings are stale metadata, not an observed incompatibility. `pip check` is
expected to report both conflicts; the Dockerfile's gate message says so.

## 4. Where the pins live (all updated)

`geper/requirements.txt`, `geper/requirements-model-stack.in` and its `.lock`,
`Dockerfile`, `audit/2026-12-17/Dockerfile.qa`, `.github/workflows/pytest.yml`
(both "Install CPU-only torch" steps), `geper/GEPER_Colab.ipynb`,
`geper/verify_environment.py` (`EXPECTED`), `geper/README.md` (compatibility
matrix and both troubleshooting rows), `DOCKER.md`, `docs/TEST_ENVIRONMENT.md`,
and the version assertions in `geper/tests/test_transformers_pin_matches_image.py`,
`test_ops_n04_model_stack_lock.py` and `test_torchaudio_pin_regression.py`.

Dated reports under `docs/review/`, `geper/VENV_BUILD_RECIPE.md`,
`DEPENDENCY_MIGRATION_REPORT.md` and similar are historical records of what was
true when they were written and were deliberately **left at the old numbers**;
`VENV_BUILD_RECIPE.md` gained a pointer to this file.

### Lock regeneration

Regenerated with uv 0.11.32 on Linux x86_64 exactly as the lock's header
prescribes, with `--exclude-newer` moved from `2026-11-29` to `2026-12-17`.
Moving that date re-resolved the open-ended ranges in `requirements.txt`: **27
pins changed in all.** Besides the four intended ones, the notable movers are
tensorflow 2.21.0 → 2.22.0, huggingface-hub 0.36.2 → 2.7.0, tokenizers 0.22.2 →
0.23.3, keras 3.15.1 → 3.16.0, scikit-learn 1.9.1 → 1.10.0, cryptography 50.0.2
→ 51.0.1, pandas 3.1.1 → 3.1.2 and biopython 1.88 → 1.89. transformers 5.x also
pulls in `kernels`, `typer`, `httpx2`/`httpcore2`, `truststore`, `shellingham`
and `tomlkit`.

## 5. Real-weight model comparison

Seven models were run under **both** version sets, on the same inputs, with the
real local weights (`C:\GEPER-DATA\geper_model_cache` and the HF caches), on an
RTX 4070 Laptop GPU and on CPU. Raw tensors were captured with a forward hook
and compared element-wise.

Old = torch 2.7.1 + transformers 4.56.2. New = torch 2.14.1 + transformers
5.27.1. "rel" = max relative difference.

### GPU, old vs new

| model | max rel diff | GEPER score old → new | classification |
|---|---|---|---|
| SpliceBERT | 0 (identical) | unchanged | unchanged |
| RNA-FM | 0 (identical) | — | — |
| HyenaDNA | 0 (identical) | — | — |
| SpliceFormer | 4.7e-4 | unchanged in class | unchanged |
| Enformer | 8.2e-4 | unchanged in class | unchanged |
| Borzoi | 3.6e-4 | unchanged in class | unchanged |
| ESM-2 | see below | — | — |

### CPU, old vs new (this is what production runs)

Every model differs by **≤ 1.05e-6 relative** — floating-point noise. Example:
Enformer's GEPER score 0.000535367 → 0.000535359. **No GEPER classification
changed in any run, on either device.**

### ESM-2

`last_hidden_state`, the only output GEPER uses (`esm2.py:98-105`), is
**identical** (cosine 1.0). Only `pooler_output` differs (cosine −0.05), and the
pooler is not in the checkpoint — it is randomly initialised at load, so this is
expected and inconsequential.

### Determinism and device differences

A second GPU run under the new pins was byte-identical to the first, so the GPU
is deterministic here. CPU-vs-GPU differences exist under **both** version sets
and are unchanged by the upgrade (Enformer 1e-3, Borzoi 6.8e-4). SpliceFormer
shows four small auxiliary tensors that disagree between CPU and GPU by a large
margin, but **identically under the old pins** — not caused by the upgrade; its
actual prediction agrees across devices and its class is the same.

### Timing and memory (GPU, new pins)

Enformer 1.3–1.5 s, Borzoi 5.4–14.7 s (CPU: 24–27 s and 32–33 s). Peak GPU
memory: Enformer ~6.2 GB, Borzoi ~12.5 GB — beyond the card's 8 GB, so Borzoi
spills into shared memory.

## 6. DNABERT-2: BROKEN by transformers 5

This is the one real regression found.

DNABERT-2's weights live in hub **remote code** (`bert_layers.py`), which does
`config.pad_token_id`. Under transformers 5.27.1 loading fails with:

```
'BertConfig' object has no attribute 'pad_token_id'
```

Under 4.56.2 the same checkpoint loads. Verified in a Linux container with the
pinned revision `7bce263b…`, whose weights were downloaded for this test
(468 MB).

Two things to weigh against it:

- **GEPER degrades gracefully.** The engine catches load failures and returns
  `score: None`, which is "model unavailable", not an error.
- **DNABERT-2 produces no score on this machine under *either* version, for a
  reason that has nothing to do with transformers.** Its vendored
  flash-attention Triton kernel calls `tl.dot(q, k, trans_b=True)`, and current
  Triton (3.9.0) has removed that argument, so inference fails to compile. That
  was confirmed on the GPU under the **old** pins (torch 2.7.1 + transformers
  4.56.2 + cu126 + gcc), which is as close to a working baseline as this machine
  can get:

  ```
  DNABERT-2 inference failed: at 114:14:  qk += tl.dot(q, k, trans_b=True)
  ```

  Every configuration tried: Windows (either version) — `triton` has no Windows
  wheel, so the model never loads; Linux CPU — loads under 4.56.2, inference
  fails; Linux CPU under 5.27.1 — fails at load (`pad_token_id`); Linux GPU
  under 4.56.2 without a compiler — load fails for want of `cc`; Linux GPU under
  4.56.2 with gcc — loads, then the kernel above fails to compile.

#### Followed up 2026-12-18, inside the built images — and it runs on CPU

Two corrections to the paragraph above, both from running it rather than
reasoning about it:

- **The Triton argument is not a 3.9.0 regression.** `dot()` has no `trans_b`
  in **3.8.0** either — the version `torch==2.14.1+cu126` itself declares
  (`triton~=3.8.0`). Reproduced in the CUDA image on an RTX 4070: without a
  compiler, *"Failed to find C compiler"*; with `gcc`, the same
  `dot() got an unexpected keyword argument 'trans_b'` at 114:14. Pinning a
  different Triton is therefore not a fix.
- **DNABERT-2 DOES produce output in the CPU production image.** That image
  installs no `triton` at all, so the vendored
  `from .flash_attn_triton import flash_attn_qkvpacked_func` raises
  `ImportError`, `flash_attn_qkvpacked_func` is left `None`, and MosaicBERT
  takes its own pure-PyTorch attention path — it says so itself: *"Unable to
  import Triton; defaulting MosaicBERT attention implementation to pytorch."*
  The GPU image is the one that cannot run it, because there the import
  SUCCEEDS and the broken kernel path is taken.

Getting there under transformers 5.27.1 needed two caller-side steps, and no
change to any cached file — which matters, because `kim_pipeline` verifies
every file against `model_manifest.json` on each load and refuses a snapshot
holding anything else, so patching the kernel in the cache was never an option:

1. `config.pad_token_id = tokenizer.pad_token_id` — the vendored `BertConfig`
   never sets it and transformers 5 no longer defaults it. This is the
   `pad_token_id` load failure above.
2. Construct the class directly (`get_class_from_dynamic_module` +
   `load_state_dict`) instead of `AutoModel.from_pretrained`. Transformers 5
   initialises on the `meta` device and this model's code cannot survive it:
   `low_cpu_mem_usage=False`, `device_map="cpu"` and an explicit dtype all
   still failed with *"Tensor on device meta is not on the expected device
   cpu!"*.

Result: `last_hidden_state` of `(1, 17, 768)`. The only weights not loaded are
`pooler.dense.{weight,bias}`, which are absent from the checkpoint and randomly
initialised by design — the same caveat recorded for ESM-2 above — and the
pooler plays no part in the embedding. The six unused `cls.predictions.*`
tensors are the masked-LM head, correctly dropped for a bare encoder.

So the honest status: **not an upgrade blocker, and no longer "unavailable
everywhere"** — it is unavailable wherever `triton` is installed, which is the
GPU image. `geper/` does not use DNABERT-2 (removed for licensing, see
`geper/LICENSE_AUDIT.md`); `kim_pipeline` does, so that is where the two steps
above belong if a score is wanted there.

So the upgrade moves the failure earlier (load instead of inference) on the
platforms where it got that far, but DNABERT-2 was **already producing no
score**, and the Triton incompatibility would keep it that way even on
transformers 4. **A working DNABERT-2 baseline was never obtained**, and whether
the production image can run it at all is untested here.

## 7. What was NOT verified

- ~~**No image was built**~~ **The image was built on 2026-12-17** (CPU variant),
  after this file was first written. Before that, the lock had only been installed
  in a clean venv on `python:3.12-slim-bookworm@sha256:44cf1793…` with
  `--require-hashes --no-deps`: every package resolved and installed from the
  listed hashes, and `pip check` reported only the four documented conflicts
  (mmsplice's three missing `--no-deps` dependencies, which predate this change,
  plus borzoi-pytorch's and enformer-pytorch's transformers ceilings).

  The build then confirmed the rest: freebayes compiles from source in the builder
  stage (v1.3.10), bwa, samtools 1.16.1, bcftools 1.16 and tabix 1.16 are all on
  `PATH`, and the venv holds exactly the locked set with no torchaudio.

  **Both gaps that sentence used to name are now closed (2026-12-18).**
  Inference HAS been run from the CPU image: GEPER's own `HyenaDNAModel` fetched
  its checkpoint into an empty cache and loaded on CPU in 64.7s, returning a real
  embedding; DNABERT-2 ran there too (see the follow-up under DNABERT-2 above).
  And the CUDA pins are no longer a separate unbuilt set: they live in
  `geper/requirements-model-stack-cu126.lock`, the same `Dockerfile` builds them
  through `--build-arg MODEL_STACK_LOCK=` / `TORCH_INDEX_URL=`, and that image was
  built (306s, 15.4GB) and run on an RTX 4070 — `torch.cuda.is_available()` True,
  HyenaDNA on `cuda` in 3.8s. Note the index is **cu126**: cu128, which this repo
  documented until 2026-12-18, publishes no 2.14.1 and so could never have
  installed this pin. Still NOT covered: nothing in CI builds the GPU image, and
  the Enformer/Borzoi/SpliceFormer comparisons above were run outside a container
  either way.
- **Evo2** was not run. The Colab notebook's comment that torch 2.7.1 was Arc
  Institute's documented flash-attn combination is no longer true of this pin;
  neither `evo2` nor `vtx` declares a torch ceiling, but nothing here proves
  flash-attn still builds or that Evo2 runs. The notebook now says so. Evo2 is
  auto-skipped rather than a hard failure.
- **DNABERT-2** — see section 6.
- **ESM-2 from the user's own cache.** GEPER's integrity check refuses it
  because of stray `*.hf-link-target` marker files left there by an earlier copy
  — under the **old** pins too, so this is a pre-existing local-cache issue, not
  an upgrade effect. The comparison used a clean hard-linked mirror; the
  original cache was not modified.
- Nothing was run on real patient data; every input was synthetic.

## 8. Test results

Run in a container built from `audit/2026-12-17/Dockerfile.qa` with the new pins
(`geper-qa-torch:2026-12-17`: torch 2.14.1+cpu, transformers 5.27.1, tensorflow
2.22.0), on a writable copy of the tree with the shared package installed
(`pip install -e .` — the tests that spawn the CLI as a subprocess need it).

Both columns are the SAME tree (this branch), so any difference is the installed
versions alone.

| suite | old pins (torch 2.7.1 / transformers 4.56.2) | new pins (2.14.1 / 5.27.1) |
|---|---|---|
| `kim_pipeline` | 1548 passed, 9 skipped | **1548 passed, 9 skipped** (399 subtests) |
| `geper` | 1 failed, 7609 passed, 481 skipped, 3004 subtests | **1 failed, 7609 passed, 481 skipped, 3004 subtests** |

Identical, down to the subtest count. The single failure is the same on both:
`api/tests/test_vf16_processing_container_hardening.py::test_a_permission_error_on_the_secret_names_the_uid_and_never_the_content`,
which also fails on master in this container (it depends on the uid the
container runs as), so it is pre-existing and unrelated to the pins.

Targeted checks on the new pins: `test_verify_environment_is_run.py`,
`test_transformers_pin_matches_image.py`, `test_torchaudio_pin_regression.py`
and `test_ops_n04_model_stack_lock.py` -- 28 passed.

### The tenant-isolation e2e failures, and what they really were

CI failed three tests in `geper/api/tests/test_e2e_fastq_to_report.py` on this
branch while master was green. Reproduced locally on the SAME tree: old pins 43
passed, new pins 3 failed. Bisected as single variables in the old image:

| change | result |
|---|---|
| torch 2.14.1 + torchvision 0.29.1 alone | 43 passed |
| torchaudio uninstalled alone | 43 passed |
| transformers 5.27.1 alone (old torch) | **3 failed** |
| transformers 5.27.1 with `--no-deps`, so it cannot import | 43 passed |

The cause is NOT tenant isolation. `login_cookie()` logs in through the SHARED
`TestClient`, so the login answer leaves `clinical_session` in the client's
cookie jar. Every tenant uses that one cookie name, so a later
`cookies={STAFF_COOKIE: ...}` was sent *alongside* the jar's copy -- two
`clinical_session` cookies in one request -- and which one the server honours is
left to the HTTP stack. Tenant A's requests were being read as the tenant that
logged in last: A's own report answered 404, and A's reads were audited under B
(hence six `denied` rows where the test expects three).

The ambiguity is present under BOTH version sets; the upgrade only changed which
duplicate wins. Tenant isolation itself never leaked -- B was denied in every
run, on both version sets. The test was over-denying its own tenant, not
under-denying a foreign one.

Fixed in the fixture: clear the shared jar after taking the cookie, so each
request carries exactly one session. 43 passed on new pins AND on old pins.

### One more defect this run caught

The first new-pins run failed six tests in `test_verify_environment_is_run.py`:
a comment added to `GEPER_Colab.ipynb` here named `verify_environment.py`, and
`_verify_cell_index()` counts the notebook's code cells that mention that file
and requires exactly one. The comment was reworded to describe the check without
naming the file. (`test_torchaudio_pin_regression.py`'s cross-package test fails
when that file is run ALONE in this container -- the stub torch it installs
breaks a real `import torchvision` -- but it fails that way on master too, and
passes in the full-suite run.)

### A harness artefact worth recording

The first new-pins run of `kim_pipeline` reported 2 failures
(`test_cli_offline_mode_makes_no_outbound_network_calls` and
`test_cmd_vcf_wires_clinvar_gnomad_reporting`). Both fail **identically in the
old image**, because the copied tree had no installed `shared` package, so the
subprocess the tests launch died with `No module named 'shared'`. Not an upgrade
effect; both pass once the package is installed.

## 9. huggingface_hub 2.x phones home during a LOCAL cache read

Found by CI, not by the comparison work, and the most consequential behaviour change in this upgrade
after the pins themselves.

`tests/test_pipe12_w4_esm2_evo2_pins.py::test_a_pristine_cache_verifies_and_every_digest_is_recorded_for_the_run_stamp`
failed at teardown under the repo's network guard with:

    1 non-loopback network attempt(s) during this test (blocked): ["create_connection ('huggingface.co', 443)"]

The test reads a cache that is already on disk. Nothing in it needs the network. Traced with a socket
spy, the call is:

    checkpoint_integrity.verify_hf_files
      -> hf_hub_download(..., local_files_only=True)
        -> build_hf_headers -> _http_user_agent
          -> utils._detect_agent.detect_agent -> _get_registry -> _load_registry -> _fetch_registry
            -> GET {ENDPOINT}/api/agent-harnesses

huggingface_hub 2.x names the AI harness in its user-agent, and fetches a registry of known harnesses
from the Hub (cached 24h) to do it. Because that happens while BUILDING THE HEADERS, it runs even when
the request itself never leaves the machine. Measured on 2.7.0; 0.36.2 makes no such call.
`local_files_only=True` does not suppress it and neither does `HF_HUB_DISABLE_TELEMETRY`. The only
switch is `constants.HF_HUB_OFFLINE`, read at call time.

Why this matters past CI: an on-site deployment may have no route off the hospital network, so every
checkpoint verification would block until that connection times out; and a verification of files
already on disk must not announce anything to a third party.

Fix: `checkpoint_integrity.hub_strictly_offline()`, a context manager that pins `HF_HUB_OFFLINE` for the
duration of the probe only. The fallback download outside the block is untouched and still fetches when
a file is genuinely not cached. Applied to the Evo 2 weight path too, which resolves its files the same
way, and mirrored into `kim_pipeline/pipeline/ai/model_integrity.py` (the verbatim copy).

Verified with `GEPER_BLOCK_NETWORK=1`: 17 passed on the new pins and 17 on the old pins; the new pins
errored before the fix.

### The formatter conflict the fix exposed

`kim_pipeline/tests/test_vf20_model_integrity.py` compares the KIM copy of the verifier against the
GEPER original definition by definition. The repo root formats at line-length 120 and `kim_pipeline/`
at 100, so the first commit to touch that file rewrapped pre-existing shared definitions (`verify_file`
among them) and broke the comparison on a line the change never touched. The conflict was latent from
the moment the two configs diverged. `kim_pipeline/pyproject.toml` now excludes that one path, for the
same reason the root `ruff.toml` excludes files kept verbatim against an upstream.
