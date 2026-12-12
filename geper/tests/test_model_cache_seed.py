"""The model-cache seed checker must tell a usable seed from the two broken shapes that have actually happened.

`scripts/build_model_cache_seed.py check` is stdlib only, so these tests build small fake seeds on disk: the real layout
(relative symlinks into blobs/, refs/main as 40 bytes) and its known failures (no refs/main, a trailing newline, copied files
instead of links, absolute links). NO TORCH, NO MODELS, NO NETWORK, NO DOCKER. `fetch` needs all of those and is not run here.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "build_model_cache_seed.py"

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the seed's symlinks are POSIX symlinks")


def _load():
    spec = importlib.util.spec_from_file_location("build_model_cache_seed", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


seed_mod = _load()
REV = seed_mod.esm2_pinned_revision()


def _make_seed(root: Path, *, refs: bytes = None, copy_instead_of_link: bool = False, absolute: bool = False) -> Path:
    seed = root / "seed"
    esm2 = seed / seed_mod.ESM2_REPO_DIR
    blobs = esm2 / "blobs"
    snapshot = esm2 / "snapshots" / REV
    blobs.mkdir(parents=True)
    snapshot.mkdir(parents=True)
    for i, name in enumerate(seed_mod.ESM2_SNAPSHOT_FILES):
        blob = blobs / f"blob{i:02d}"
        blob.write_bytes(f"content of {name}".encode())
        if copy_instead_of_link:
            (snapshot / name).write_bytes(blob.read_bytes())
        elif absolute:
            os.symlink(str(blob.resolve()), snapshot / name)
        else:
            os.symlink(f"../../blobs/blob{i:02d}", snapshot / name)
    if refs is not None:
        (esm2 / "refs").mkdir()
        (esm2 / "refs" / "main").write_bytes(refs)
    hyena = seed / "hyenadna" / seed_mod.hyenadna_model_name()
    hyena.mkdir(parents=True)
    (hyena / "weights.ckpt").write_bytes(b"x")
    rna = seed / seed_mod.RNA_FM_WEIGHTS
    rna.parent.mkdir(parents=True)
    rna.write_bytes(b"x")
    return seed


def test_pins_are_read_from_the_source():
    assert len(REV) == 40 and all(c in "0123456789abcdef" for c in REV)
    assert seed_mod.hyenadna_model_name() == "hyenadna-medium-450k-seqlen"


def test_a_correct_seed_passes(tmp_path):
    seed = _make_seed(tmp_path, refs=REV.encode())
    assert seed_mod.check_seed(seed) == []
    assert seed_mod.main(["check", "--seed", str(seed)]) == 0


def test_missing_refs_main_fails(tmp_path):
    problems = seed_mod.check_seed(_make_seed(tmp_path, refs=None))
    assert any("refs/main is missing" in p for p in problems)


def test_refs_main_with_a_newline_fails(tmp_path):
    problems = seed_mod.check_seed(_make_seed(tmp_path, refs=REV.encode() + b"\n"))
    assert any("no newline" in p for p in problems)


def test_copied_files_instead_of_links_fail(tmp_path):
    problems = seed_mod.check_seed(_make_seed(tmp_path, refs=REV.encode(), copy_instead_of_link=True))
    assert sum("regular file" in p for p in problems) == len(seed_mod.ESM2_SNAPSHOT_FILES)


def test_absolute_links_fail(tmp_path):
    problems = seed_mod.check_seed(_make_seed(tmp_path, refs=REV.encode(), absolute=True))
    assert any("absolute symlink" in p for p in problems)


def test_broken_and_escaping_links_fail(tmp_path):
    seed = _make_seed(tmp_path, refs=REV.encode())
    snapshot = seed / seed_mod.ESM2_REPO_DIR / "snapshots" / REV
    (snapshot / "vocab.txt").unlink()
    os.symlink("../../blobs/missing", snapshot / "vocab.txt")
    (tmp_path / "outside").write_text("x")
    os.symlink("../../../../../outside", seed / "stray")
    problems = seed_mod.check_seed(seed)
    assert any("does not exist" in p for p in problems)
    assert any("outside the seed" in p for p in problems)


def test_missing_model_weights_fail(tmp_path):
    seed = _make_seed(tmp_path, refs=REV.encode())
    (seed / seed_mod.RNA_FM_WEIGHTS).unlink()
    (seed / "hyenadna" / seed_mod.hyenadna_model_name() / "weights.ckpt").unlink()
    problems = seed_mod.check_seed(seed)
    assert any("RNA-FM" in p for p in problems)
    assert any("hyenadna" in p for p in problems)
    assert seed_mod.main(["check", "--seed", str(seed)]) == 1


def test_write_refs_main_has_no_newline(tmp_path):
    path = seed_mod.write_refs_main(tmp_path, REV)
    assert path.read_bytes() == REV.encode() and len(path.read_bytes()) == 40


def test_pack_keeps_links_and_refs_main(tmp_path):
    seed = _make_seed(tmp_path, refs=REV.encode())
    out = tmp_path / "seed.tar.gz"
    assert seed_mod.main(["pack", "--seed", str(seed), "--out", str(out)]) == 0
    restored = tmp_path / "restored"
    restored.mkdir()
    with tarfile.open(out) as tar:
        kwargs = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
        tar.extractall(restored, **kwargs)  # noqa: S202 -- our own tarball in a temp directory
    assert seed_mod.check_seed(restored) == []


def test_pack_refuses_a_broken_seed(tmp_path):
    seed = _make_seed(tmp_path, refs=None)
    assert seed_mod.main(["pack", "--seed", str(seed), "--out", str(tmp_path / "x.tar.gz")]) == 1
    assert not (tmp_path / "x.tar.gz").exists()


def test_fetch_refuses_a_non_empty_directory(tmp_path):
    (tmp_path / "something").write_text("x")
    assert seed_mod.main(["fetch", "--dest", str(tmp_path)]) == 2


def test_inventory_lists_links(tmp_path):
    seed = _make_seed(tmp_path, refs=REV.encode())
    inv = tmp_path / "inv.json"
    assert seed_mod.main(["check", "--seed", str(seed), "--inventory", str(inv)]) == 0
    import json

    data = json.loads(inv.read_text())
    assert data["symlinks"] == len(seed_mod.ESM2_SNAPSHOT_FILES) and data["esm2_revision"] == REV
