"""OPS-N04 (CUDA): the GPU variant of the model-stack lock.

`geper/requirements-model-stack-cu126.lock` is the CPU lock with torch/torchvision swapped for their `+cu126` builds and the
CUDA-only wheels (triton, the nvidia-* runtime libraries) appended. The CPU lock MUST stay CUDA-free -- that is
`test_ops_n04_model_stack_lock.py::test_the_lock_has_no_cuda_package_and_the_torch_wheels_are_the_cpu_ones` -- so the GPU pins
live in their own file, selected at build time with `--build-arg MODEL_STACK_LOCK=...`.

These tests exist because the CUDA lock is easy to let rot: nothing in CI builds the GPU image, so only the invariants below
keep it honest. The drift test is the important one -- it fails the moment the CPU lock moves and this file does not.

Built and verified on 2026-12-18: `docker build --build-arg MODEL_STACK_LOCK=geper/requirements-model-stack-cu126.lock
--build-arg TORCH_INDEX_URL=https://download.pytorch.org/whl/cu126` -> 15.4 GB; inside it, on an RTX 4070 (sm_89) with
`--gpus all`, `torch.cuda.is_available()` was True and GEPER's HyenaDNA loaded on cuda in 3.8s.
"""

import re
from pathlib import Path

import pytest

GEPER_ROOT = Path(__file__).resolve().parents[1]
REPO = GEPER_ROOT.parent
CPU_LOCK = GEPER_ROOT / "requirements-model-stack.lock"
CUDA_LOCK = GEPER_ROOT / "requirements-model-stack-cu126.lock"
DOCKERFILE = REPO / "Dockerfile"

_REQ_LINE = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9_.\-]*)==(?P<version>[A-Za-z0-9_.!+]+)(?P<rest>.*)$")
_HASH = re.compile(r"--hash=sha256:([0-9a-f]{64})")


def _pins(path):
    """{normalised name: (version, [hashes])} for one lock file."""
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    text = re.sub(r"\\\n", " ", text)
    out = {}
    for line in text.split("\n"):
        line = line.strip()
        if not line or line.startswith(("#", "-")):
            continue
        m = _REQ_LINE.match(line)
        if m:
            out[m.group("name").lower().replace("_", "-")] = (m.group("version"), _HASH.findall(m.group("rest")))
    return out


@pytest.fixture(scope="module")
def cuda():
    assert CUDA_LOCK.is_file(), f"{CUDA_LOCK} is missing"
    return _pins(CUDA_LOCK)


@pytest.fixture(scope="module")
def cpu():
    return _pins(CPU_LOCK)


def test_every_requirement_in_the_cuda_lock_is_an_exact_pin_with_a_well_formed_sha256(cuda):
    assert cuda, "parsed no requirements at all"
    for name, (version, hashes) in cuda.items():
        assert hashes, f"{name}=={version} carries no --hash"
        assert all(len(h) == 64 for h in hashes), name


def test_the_torch_wheels_are_the_cu126_builds_and_not_cpu_or_cu128(cuda):
    # cu128 is NOT a typo-level detail: that index publishes no 2.14.1 at all (cp312/x86_64 stops at 2.9.1), so a lock
    # claiming +cu128 at this pin could never have been resolved. See geper/requirements.txt's note on the pin.
    for pkg in ("torch", "torchvision"):
        version = cuda[pkg][0]
        assert version.endswith("+cu126"), f"{pkg}=={version} is not a +cu126 build"
    assert cuda["torch"][0] == "2.14.1+cu126"
    assert cuda["torchvision"][0] == "0.29.1+cu126"


def test_the_cuda_runtime_wheels_torch_needs_are_pinned(cuda):
    # `torch==2.14.1+cu126` declares these; installing with --no-deps means the lock must carry them itself or the image
    # would import torch and fail to find libcublas at runtime.
    assert cuda["triton"][0] == "3.8.0", "torch's CUDA build declares triton~=3.8.0"
    nvidia = sorted(n for n in cuda if n.startswith("nvidia-"))
    for needed in ("nvidia-cublas-cu12", "nvidia-cudnn-cu12", "nvidia-cuda-runtime-cu12", "nvidia-nccl-cu12"):
        assert needed in nvidia, f"{needed} missing from the CUDA lock"


def test_the_cpu_lock_still_carries_none_of_the_cuda_packages(cpu):
    # The guard the CPU image relies on; duplicated here so merging the two files fails loudly from either side.
    assert not [n for n in cpu if n.startswith("nvidia-") or n == "triton"]
    assert cpu["torch"][0].endswith("+cpu")


def test_the_cuda_lock_matches_the_cpu_lock_everywhere_except_torch_and_the_cuda_extras(cpu, cuda):
    """Drift guard: regenerate the CUDA lock whenever the CPU lock moves."""
    swapped = {"torch", "torchvision"}
    cuda_only = {n for n in cuda if n.startswith(("nvidia-", "cuda-")) or n == "triton"}
    missing = sorted(set(cpu) - set(cuda) - swapped)
    assert not missing, f"in the CPU lock but not the CUDA one -- CUDA lock is stale: {missing}"
    differing = sorted(
        (n, cpu[n][0], cuda[n][0]) for n in set(cpu) & set(cuda) if n not in swapped and cpu[n][0] != cuda[n][0]
    )
    assert not differing, f"same package pinned at two versions across the locks: {differing}"
    extra = sorted(set(cuda) - set(cpu) - cuda_only)
    assert not extra, f"the CUDA lock adds non-CUDA packages the CPU lock lacks: {extra}"


def test_the_dockerfile_documents_how_to_build_the_cuda_image_with_this_lock():
    text = DOCKERFILE.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert "requirements-model-stack-cu126.lock" in text, "the Dockerfile never mentions the CUDA lock"
    assert "https://download.pytorch.org/whl/cu126" in text
    assert "--gpus all" in text, "the CUDA image needs --gpus all at run time; say so where it is built"


def test_the_cuda_lock_header_says_how_it_was_made_and_what_it_targets():
    header = "\n".join(line for line in CUDA_LOCK.read_text(encoding="utf-8").replace("\r\n", "\n").split("\n")[:40])
    assert "cu126" in header
    assert "pip download" in header or "DERIVED" in header, "the header must say how the lock was generated"
    assert "x86_64" in header, "the header must state that these wheels are linux x86_64 / cp312 only"
