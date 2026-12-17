"""OPS-N04 / PIPE-12 closure (W4): the model-stack dependencies are installed from a hash-pinned lock, and every requirement in it has a hash.

What is proved offline (the install itself was run once in a temporary venv on 2026-11-29 and is recorded in the closure results; this file
keeps the properties that cannot silently rot):
  * every requirement in `geper/requirements-model-stack.lock` is an exact `name==version` pin carrying at least one well-formed SHA-256, and
    nothing else (no range, no URL, no VCS, no editable) is in it -- `check_lock_text` is the checker, with negative controls below;
  * every exact pin of the requirements files, the constraints file, and the Dockerfile-only extras (enformer-pytorch, borzoi-pytorch,
    mmsplice, intervaltree, transformers) is in the lock at the same version;
  * the Dockerfile installs the lock with `--require-hashes --no-deps` and has no other unhashed `pip install` of a package;
  * the lock contains no CUDA/NVIDIA package (the CPU-only property the image documents) and the two `+cpu` torch wheels are the CPU index's.
"""

import re
from pathlib import Path

import pytest

GEPER_ROOT = Path(__file__).resolve().parents[1]
REPO = GEPER_ROOT.parent
LOCK = GEPER_ROOT / "requirements-model-stack.lock"
DOCKERFILE = REPO / "Dockerfile"
_REQ_LINE = re.compile(r"^(?P<name>[A-Za-z0-9][A-Za-z0-9_.\-]*)==(?P<version>[A-Za-z0-9_.!+]+)(?P<rest>.*)$")
_HASH = re.compile(r"--hash=sha256:([0-9a-f]{64})")


def _norm(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def check_lock_text(text):
    """Returns (pins {normalised name: version}, hashes {normalised name: [sha256...]}, problems [str]) for a pip --require-hashes lock."""
    pins, hashes, problems = {}, {}, []
    logical, current = [], ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.endswith("\\"):
            current += " " + line[:-1].strip()
            continue
        logical.append((current + " " + line).strip())
        current = ""
    if current:
        logical.append(current.strip())
    for entry in logical:
        if entry.startswith("-"):
            problems.append(f"option line in the lock: {entry[:60]}")
            continue
        match = _REQ_LINE.match(entry)
        if not match:
            problems.append(f"not an exact name==version requirement: {entry[:80]}")
            continue
        name = _norm(match["name"])
        found = _HASH.findall(match["rest"])
        leftover = _HASH.sub("", match["rest"]).strip()
        if leftover and not leftover.startswith(";"):
            problems.append(f"{name}: unexpected text after the pin: {leftover[:60]}")
        if not found:
            problems.append(f"{name}: no sha256 hash")
        if name in pins:
            problems.append(f"{name}: listed twice")
        pins[name], hashes[name] = match["version"], found
    return pins, hashes, problems


@pytest.fixture(scope="module")
def parsed():
    return check_lock_text(LOCK.read_text(encoding="utf-8"))


def test_every_requirement_in_the_lock_is_an_exact_pin_with_at_least_one_well_formed_sha256(parsed):
    pins, hashes, problems = parsed
    assert problems == []
    assert len(pins) >= 110, "the model-stack lock is unexpectedly small"
    assert all(len(h) >= 1 for h in hashes.values())
    assert all(len(set(h)) == len(h) for h in hashes.values()), "a hash is listed twice for one package"


def test_the_checker_catches_a_missing_hash_a_range_a_malformed_hash_and_option_lines():
    # negative controls of the checker itself (it is what makes the test above mean something)
    assert check_lock_text("foo==1.0\n")[2] == ["foo: no sha256 hash"]
    assert check_lock_text("foo>=1.0 \\\n    --hash=sha256:" + "a" * 64 + "\n")[2]
    upper = check_lock_text("foo==1.0 \\\n    --hash=sha256:" + "A" * 64 + "\n")[2]
    assert "foo: no sha256 hash" in upper  # an upper-case digest is not a well-formed hash
    assert check_lock_text("foo==1.0 \\\n    --hash=sha256:" + "a" * 63 + "\n")[2]
    assert check_lock_text("--index-url https://example.invalid\n")[2]
    assert check_lock_text("git+https://example.invalid/x.git\n")[2]
    good = "foo==1.0 \\\n    --hash=sha256:" + "a" * 64 + " \\\n    --hash=sha256:" + "b" * 64 + "\n"
    assert check_lock_text(good) == ({"foo": "1.0"}, {"foo": ["a" * 64, "b" * 64]}, [])
    assert check_lock_text(good + good)[2] == ["foo: listed twice"]


def _exact_pins(path):
    pins = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        match = re.fullmatch(r"([A-Za-z0-9_.\-]+)==([A-Za-z0-9_.+!\-]+)", line)
        if match:
            pins[_norm(match.group(1))] = match.group(2)
    return pins


def test_every_requirement_NAME_in_the_requirements_files_is_in_the_lock(parsed):
    """A requirement added to geper/requirements.txt or kim_pipeline/requirements.txt (a range, an extra, an unpinned name) must be re-locked:
    this test failed on the first lock W4 generated, because a concurrent change added `cryptography>=42.0.0` to requirements.txt."""
    pins, _hashes, _problems = parsed
    missing = []
    for source in (GEPER_ROOT / "requirements.txt", REPO / "kim_pipeline" / "requirements.txt"):
        for raw in source.read_text(encoding="utf-8").splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line or line.startswith("-"):
                continue
            match = re.match(r"[A-Za-z0-9][A-Za-z0-9_.\-]*", line)
            assert match, line
            if _norm(match.group(0)) not in pins:
                missing.append((source.name, match.group(0)))
    assert not missing, f"re-generate geper/requirements-model-stack.lock (see its header): not in the lock: {missing}"


def test_every_exact_pin_of_the_requirements_files_and_the_constraints_is_in_the_lock_at_the_same_version(parsed):
    pins, _hashes, _problems = parsed
    for source in (
        GEPER_ROOT / "requirements.txt",
        REPO / "kim_pipeline" / "requirements.txt",
        GEPER_ROOT / "requirements.constraints.txt",
    ):
        for name, version in _exact_pins(source).items():
            assert name in pins, f"{name} (from {source.name}) is not in the lock"
            assert pins[name].split("+")[0] == version.split("+")[0], (name, version, pins[name])


def test_the_dockerfile_only_extras_are_in_the_lock_at_the_pinned_version(parsed):
    pins, hashes, _ = parsed
    for name, version in {
        "enformer-pytorch": "0.8.12",
        "borzoi-pytorch": "0.5.1",
        "mmsplice": "2.4.0",
        "transformers": "5.27.1",
        "rna-fm": "0.2.2",
        "evo2": "0.6.0",
        "torch": "2.14.1+cpu",
        "torchvision": "0.29.1+cpu",
        "tensorflow": "2.22.0",  # QA-F02: moved with the 2026-12-17 regeneration (exclude-newer date)
    }.items():
        assert pins.get(name) == version, (name, pins.get(name))
    assert pins["intervaltree"].startswith("3.1."), "borzoi-pytorch requires intervaltree~=3.1.0"
    # the two hand-appended wheels carry exactly the wheel hashes pinned elsewhere in the repository
    from pipeline.models.mmsplice import loader as mmsplice_loader

    assert hashes["mmsplice"] == [mmsplice_loader.PINNED_MMSPLICE_WHEEL_SHA256]
    assert hashes["borzoi-pytorch"] == [
        "a7ed251e013e1eed320a3998ddb6484e7aab7fdf81d52755ad880ae7da0f26fa"
    ]  # PyPI JSON, 2026-11-29; PEP 740 attested


def test_the_lock_has_no_cuda_package_and_the_torch_wheels_are_the_cpu_ones(parsed):
    pins, _hashes, _ = parsed
    assert not [name for name in pins if name.startswith("nvidia-") or name in ("triton", "cuda-toolkit")]
    assert all(pins[name].endswith("+cpu") for name in ("torch", "torchvision"))
    # QA-F02: torchaudio is not installed at all -- no release pairs with this torch and GEPER imports it nowhere
    # (geper/requirements.txt's torchaudio writeup, verify_environment.check_torchaudio).
    assert "torchaudio" not in pins


def test_the_dockerfile_installs_the_lock_with_require_hashes_and_no_deps_and_has_no_other_unhashed_package_install():
    text = re.sub(r"\\\n", " ", DOCKERFILE.read_text(encoding="utf-8"))
    installs = [line.strip() for line in text.splitlines() if line.strip().startswith("RUN ") and "pip install" in line]
    lock_installs = [i for i in installs if "-r /tmp/geper-model-stack.lock" in i]
    assert len(lock_installs) == 1
    assert "--require-hashes" in lock_installs[0] and "--no-deps" in lock_installs[0]
    for install in installs:
        if install in lock_installs:
            continue
        assert re.search(r'pip install --no-cache-dir "pip==\d+\.\d+"$', install) or "--require-hashes" in install, (
            f"an unhashed package install is back in the Dockerfile: {install[:140]}"
        )


def test_the_header_states_what_a_hash_does_and_does_not_prove_and_how_the_lock_was_made():
    header = "\n".join(line for line in LOCK.read_text(encoding="utf-8").splitlines() if line.startswith("#"))[:6000]
    assert "NOT publisher authentication" in header or "not publisher authentication" in header
    assert "uv pip compile" in header and "x86_64-manylinux_2_28" in header and "--generate-hashes" in header
    assert "requirements.constraints.txt" in header
    assert "needs_decision" in header or "VALIDATED BASELINE" in header
