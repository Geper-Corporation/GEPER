"""
tests/test_vf20_model_integrity.py
───────────────────────────────────
VF-20: the KIM AI engine (pipeline/ai/engine.py) loads DNABERT-2 (`trust_remote_code=True`, so python files from the hub are EXECUTED)
and ESM-2 35M by a pinned HuggingFace revision only. A revision names a commit; it does not prove that the bytes in the local cache are
that commit's bytes (an altered cache entry, a planted extra file) and it says nothing about the second copy of the executed python files
that transformers keeps in HF_MODULES_CACHE. These tests pin the controls that close that, with the SAME mechanism geper/models/esm2.py
uses (PIPE-12): `pipeline/ai/model_integrity.py` (a copy of geper/pipeline/models/checkpoint_integrity.py) against
`pipeline/ai/model_manifest.json`, before `from_pretrained`.

No network and no torch/transformers/huggingface_hub installation is needed: the hub client and transformers are replaced by small fakes
that behave like the real ones for the calls the engine makes (a hub cache laid out as models--<org>--<name>/snapshots/<commit>/<file>).
One test (skipped only when huggingface_hub is not installed) repeats the cache-read with the REAL client. The real files, the real
hub and real tampering were exercised separately; see the W8 results file referenced in the register entry for VF-20.
"""

from __future__ import annotations

import ast
import json
import logging
import re
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_KIM = Path(__file__).resolve().parents[1]
_REPO = _KIM.parent
if str(_KIM) not in sys.path:
    sys.path.insert(0, str(_KIM))

from pipeline.ai import engine as engine_mod  # noqa: E402
from pipeline.ai import model_integrity as integrity  # noqa: E402

_MANIFEST_PATH = _KIM / "pipeline" / "ai" / "model_manifest.json"
_GEPER_VERIFIER = _REPO / "geper" / "pipeline" / "models" / "checkpoint_integrity.py"

# Hard-coded (not read back from the module under test) so a silent change of a pin fails here: the reviewed values.
DNABERT2_REPO = "zhihan1996/DNABERT-2-117M"
DNABERT2_REVISION = "7bce263b15377fc15361f52cfab88f8b586abda0"
ESM2_REPO = "facebook/esm2_t12_35M_UR50D"
ESM2_REVISION = "6fbf070e65b0b7291e7bbcd451118c216cff79d8"
GOLDEN = {
    # python files that transformers EXECUTES (trust_remote_code)
    (DNABERT2_REPO, "bert_layers.py"): "317ad7e9667980ac",
    (DNABERT2_REPO, "bert_padding.py"): "44d1c68afb1f585f",
    (DNABERT2_REPO, "configuration_bert.py"): "95fc868641b87bbc",
    (DNABERT2_REPO, "flash_attn_triton.py"): "568d1ac3beca0b5e",
    # weights (the host's own LFS oid, re-hashed by download)
    (DNABERT2_REPO, "pytorch_model.bin"): "7ff39ec77a484dd0",
    (ESM2_REPO, "model.safetensors"): "e35647818e0e0643",
}
EXECUTED_CODE = {
    "bert_layers.py",
    "bert_padding.py",
    "configuration_bert.py",
    "flash_attn_triton.py",
}


# ---------------------------------------------------------------------------------------------------------------- fakes
def _hf_dir(cache: Path, repo: str) -> Path:
    return cache / ("models--" + repo.replace("/", "--"))


class FakeHub:
    """Stands in for `huggingface_hub`: `hf_hub_download` reads a cache laid out like the real one; a file that is not cached is
    'downloaded' only if `network` provides it, otherwise the call fails like an offline host."""

    def __init__(self, cache: Path, network: dict | None = None):
        self.cache = cache
        self.network = network or {}
        self.downloads: list[tuple[str, str]] = []
        self.module = types.ModuleType("huggingface_hub")
        self.module.hf_hub_download = self.hf_hub_download  # type: ignore[attr-defined]
        consts = types.ModuleType("huggingface_hub.constants")
        consts.HF_HUB_CACHE = str(cache)  # type: ignore[attr-defined]
        consts.HF_HOME = str(cache.parent / "hf_home")  # type: ignore[attr-defined]
        self.module.constants = consts  # type: ignore[attr-defined]

    def hf_hub_download(
        self, repo_id, filename, revision=None, cache_dir=None, local_files_only=False, **_
    ):
        assert Path(cache_dir) == self.cache, (
            "the verifier must read the same cache the engine hands to from_pretrained"
        )
        path = _hf_dir(self.cache, repo_id) / "snapshots" / revision / filename
        if path.exists():
            return str(path)
        if local_files_only:
            raise FileNotFoundError(filename)
        self.downloads.append((repo_id, filename))
        if (repo_id, filename) not in self.network:
            raise ConnectionError("offline")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.network[(repo_id, filename)])
        return str(path)


def _content(repo: str, name: str) -> bytes:
    return f"{repo}:{name}\n".encode() * 3  # small, distinct, deterministic


def _write_snapshot(
    cache: Path, repo: str, revision: str, names, *, extra: dict | None = None
) -> Path:
    snap = _hf_dir(cache, repo) / "snapshots" / revision
    snap.mkdir(parents=True, exist_ok=True)
    for name in names:
        # Like the real cache: the snapshot entry is a symlink to a blob.
        blob = _hf_dir(cache, repo) / "blobs" / f"{repo.replace('/', '_')}_{name}"
        blob.parent.mkdir(parents=True, exist_ok=True)
        blob.write_bytes(_content(repo, name))
        link = snap / name
        link.symlink_to(blob)
    for name, data in (extra or {}).items():
        (snap / name).write_bytes(data)
    return snap


def _crafted_manifest() -> dict:
    """A manifest with the REAL artifact ids of the engine's two repos, whose digests are those of the small files _content() makes."""
    import hashlib

    arts = {}
    for repo, names in (
        (DNABERT2_REPO, engine_mod._DNABERT2_PINNED_FILES),
        (ESM2_REPO, engine_mod._ESM2_PINNED_FILES),
    ):
        for name in names:
            data = _content(repo, name)
            arts[integrity.hf_artifact_id(repo, name)] = {
                "sha256": hashlib.sha256(data).hexdigest(),
                "size_bytes": len(data),
            }
    return {"schema_version": 1, "artifacts": arts, "bundles": {}, "not_yet_pinned": {}}


class _FakeCuda:
    @staticmethod
    def is_available() -> bool:
        return False


class _FakeTorch:
    cuda = _FakeCuda()


def _fake_transformers(on_call=None):
    fake = MagicMock()
    model = MagicMock()
    model.eval.return_value = model
    model.to.return_value = model

    def _tok(*a, **k):
        if on_call:
            on_call("tok", a, k)
        return MagicMock()

    def _mod(*a, **k):
        if on_call:
            on_call("model", a, k)
        return model

    fake.AutoTokenizer.from_pretrained.side_effect = _tok
    fake.AutoModel.from_pretrained.side_effect = _mod
    return fake


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A populated fake hub cache for both repos, a crafted manifest, fake torch/transformers; verified-artefact record reset."""
    cache = tmp_path / "hub"
    _write_snapshot(
        cache,
        DNABERT2_REPO,
        DNABERT2_REVISION,
        engine_mod._DNABERT2_PINNED_FILES,
        extra={"README.md": b"readme", "LICENSE": b"licence", ".gitattributes": b"attrs"},
    )
    _write_snapshot(
        cache,
        ESM2_REPO,
        ESM2_REVISION,
        engine_mod._ESM2_PINNED_FILES,
        extra={"README.md": b"readme", ".gitattributes": b"attrs"},
    )
    hub = FakeHub(cache)
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub.module)
    manifest = _crafted_manifest()
    monkeypatch.setattr(integrity, "load_default_manifest", lambda: manifest)
    monkeypatch.setenv("HF_MODULES_CACHE", str(tmp_path / "modules"))
    integrity.reset_verified_artifacts()
    calls: list[tuple[str, tuple, dict]] = []
    fake_tf = _fake_transformers(lambda kind, a, k: calls.append((kind, a, k)))
    monkeypatch.setattr(engine_mod, "_try_import_torch", lambda: _FakeTorch())
    monkeypatch.setattr(engine_mod, "_try_import_transformers", lambda: fake_tf)
    return types.SimpleNamespace(
        cache=cache,
        hub=hub,
        manifest=manifest,
        calls=calls,
        tmp=tmp_path,
        modules=tmp_path / "modules",
        dna_snap=_hf_dir(cache, DNABERT2_REPO) / "snapshots" / DNABERT2_REVISION,
        esm_snap=_hf_dir(cache, ESM2_REPO) / "snapshots" / ESM2_REVISION,
    )


def _dna():
    return engine_mod.DnaBertEngine(model_name=DNABERT2_REPO, device="cpu")


def _esm():
    return engine_mod.Esm2Engine(model_name=ESM2_REPO, device="cpu")


def _flip_first_byte(path: Path) -> None:
    real = path.resolve()  # the blob the snapshot symlink points at
    data = bytearray(real.read_bytes())
    data[0] ^= 1
    real.write_bytes(bytes(data))


# ------------------------------------------------------------------------------------------- A. manifest completeness
def _real_manifest() -> dict:
    return json.loads(_MANIFEST_PATH.read_text(encoding="utf-8"))


def test_real_manifest_is_structurally_valid_and_loads_through_the_verifier():
    document = integrity.load_manifest()  # the default path: the file next to model_integrity.py
    assert integrity.MANIFEST_PATH == _MANIFEST_PATH
    integrity.validate_manifest(document)
    assert document["not_yet_pinned"] == {}


def test_manifest_lists_exactly_the_files_the_engine_loads():
    arts = _real_manifest()["artifacts"]
    expected = {
        integrity.hf_artifact_id(DNABERT2_REPO, n) for n in engine_mod._DNABERT2_PINNED_FILES
    } | {integrity.hf_artifact_id(ESM2_REPO, n) for n in engine_mod._ESM2_PINNED_FILES}
    assert set(arts) == expected
    assert len(expected) == 14
    # the executed-code files are all in the DNABERT-2 pin list
    assert EXECUTED_CODE <= set(engine_mod._DNABERT2_PINNED_FILES)
    assert {n for n in engine_mod._DNABERT2_PINNED_FILES if n.endswith(".py")} == EXECUTED_CODE
    assert not [n for n in engine_mod._ESM2_PINNED_FILES if n.endswith(".py")]


def test_manifest_entries_are_complete_and_honest_about_their_evidence():
    document = _real_manifest()
    revisions = {DNABERT2_REPO: DNABERT2_REVISION, ESM2_REPO: ESM2_REVISION}
    for artifact_id, entry in document["artifacts"].items():
        _, repo, name = artifact_id.split(":", 2)
        assert re.fullmatch(r"[0-9a-f]{64}", entry["sha256"]), artifact_id
        assert isinstance(entry["size_bytes"], int) and entry["size_bytes"] > 0
        assert entry["executed_code"] is (name in EXECUTED_CODE), artifact_id
        ref = entry["provenance"]["pinned_reference"]
        assert ref["identifier_kind"] == "huggingface_revision"
        assert ref["identifier"] == revisions[repo], artifact_id
        assert revisions[repo] in entry["source_url"]
        # a locally computed hash plus the host's own identifier is never "publisher authenticated"
        assert ref["evidence_class"] == "same_origin_checksum"
        assert entry["provenance"]["author_published_sha256"] is False
        assert entry["provenance"]["upstream_crosscheck"]["matches_our_download"] is True
        assert entry["provenance"]["digest_origin"] == "computed_by_geper"
    assert "not publisher authentication" in document["trust_statement"]


def test_reviewed_digests_are_unchanged():
    arts = _real_manifest()["artifacts"]
    for (repo, name), prefix in GOLDEN.items():
        assert arts[integrity.hf_artifact_id(repo, name)]["sha256"].startswith(prefix), (repo, name)


def test_engine_revisions_equal_the_manifest_pins_and_the_pre_existing_pin_tests():
    document = _real_manifest()
    assert engine_mod._DNABERT2_PINNED_REVISION == DNABERT2_REVISION
    assert engine_mod._ESM2_PINNED_REVISION == ESM2_REVISION
    assert engine_mod._DNABERT2_REPO == DNABERT2_REPO and engine_mod._ESM2_REPO == ESM2_REPO
    policy = document["snapshot_policy"]
    assert policy[DNABERT2_REPO]["revision"] == DNABERT2_REVISION
    assert policy[ESM2_REPO]["revision"] == ESM2_REVISION
    assert (
        tuple(policy[DNABERT2_REPO]["ignorable_snapshot_files"])
        == engine_mod._DNABERT2_IGNORABLE_SNAPSHOT_FILES
    )
    assert (
        tuple(policy[ESM2_REPO]["ignorable_snapshot_files"])
        == engine_mod._ESM2_IGNORABLE_SNAPSHOT_FILES
    )
    assert engine_mod._APPROVED_REVISIONS == {
        DNABERT2_REPO: frozenset({DNABERT2_REVISION}),
        ESM2_REPO: frozenset({ESM2_REVISION}),
    }
    # an ignorable file is never also a pinned one, and never a python file (executed code must be pinned)
    for ignorable, pinned in (
        (engine_mod._DNABERT2_IGNORABLE_SNAPSHOT_FILES, engine_mod._DNABERT2_PINNED_FILES),
        (engine_mod._ESM2_IGNORABLE_SNAPSHOT_FILES, engine_mod._ESM2_PINNED_FILES),
    ):
        assert not set(ignorable) & set(pinned)
        assert not [
            n for n in ignorable if n.endswith((".py", ".so", ".pyc", ".pkl", ".bin", ".pt"))
        ]


@pytest.mark.parametrize(
    "missing", sorted(f"{DNABERT2_REPO}:{n}" for n in engine_mod._DNABERT2_PINNED_FILES)
)
def test_manifest_completeness_a_missing_entry_stops_the_load_before_anything_is_fetched(
    world, missing
):
    del world.manifest["artifacts"]["hf:" + missing]
    assert _dna()._load() is False
    assert world.calls == []  # from_pretrained never ran (so no python file was imported)
    assert world.hub.downloads == []  # and nothing was fetched for the unpinned file


def test_not_yet_pinned_listing_also_refuses(world):
    entry = world.manifest["artifacts"].pop(
        integrity.hf_artifact_id(DNABERT2_REPO, "bert_layers.py")
    )
    world.manifest["not_yet_pinned"][integrity.hf_artifact_id(DNABERT2_REPO, "bert_layers.py")] = {
        "reason": "x",
        **entry,
    }
    assert _dna()._load() is False
    assert world.calls == []


# ------------------------------------------------------------------------------------ B. the two verifier copies stay equal
_SHARED_DEFINITIONS = [
    "_CHUNK_BYTES",
    "_SHA256_RE",
    "_EMPTY_FILE_SHA256",
    "_COMMIT_SHA_RE",
    "_ISO_DATE_RE",
    "EVIDENCE_CLASSES",
    "PINNED_REFERENCE_KINDS",
    "_CRAN_IDENTIFIER_RE",
    "_GCS_GENERATION_RE",
    "_MD5_HEX_RE",
    "CheckpointManifestError",
    "CheckpointNotPinnedError",
    "CheckpointFileMissingError",
    "CheckpointDigestMismatchError",
    "CheckpointUnlistedFileError",
    "CheckpointReferenceNotApprovedError",
    "sha256_file",
    "load_manifest",
    "load_default_manifest",
    "validate_entry",
    "validate_pinned_reference",
    "validate_manifest",
    "_entry_for",
    "verify_file",
    "require_approved_reference",
    "hf_artifact_id",
    "verify_hf_files",
    "_record_verified",
    "reset_verified_artifacts",
    "verified_artifacts_snapshot",
    "hub_strictly_offline",
]


def _definitions(path: Path) -> dict[str, str]:
    source = path.read_text(encoding="utf-8")
    found: dict[str, str] = {}
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
            found[node.name] = ast.get_source_segment(source, node) or ""
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            target = node.targets[0] if isinstance(node, ast.Assign) else node.target
            if isinstance(target, ast.Name):
                found[target.id] = ast.get_source_segment(source, node) or ""
    return found


def test_kim_verifier_is_a_verbatim_copy_of_the_geper_verifier():
    geper = _definitions(_GEPER_VERIFIER)
    kim = _definitions(_KIM / "pipeline" / "ai" / "model_integrity.py")
    for name in _SHARED_DEFINITIONS:
        assert name in geper, (
            f"{name} vanished from the GEPER verifier: update the KIM copy and this list together"
        )
        assert name in kim, f"{name} is missing from the KIM copy"
        assert kim[name] == geper[name], (
            f"{name} differs between geper/pipeline/models/checkpoint_integrity.py and the KIM copy"
        )
    # the only deliberate difference: the base class (GEPER's ModelLoadError tree is not importable from KIM)
    assert "ModelLoadError" in geper["CheckpointIntegrityError"].split("\n")[0]
    assert "RuntimeError" in kim["CheckpointIntegrityError"].split("\n")[0]
    assert (
        kim["CheckpointIntegrityError"].split("\n", 1)[1]
        == geper["CheckpointIntegrityError"].split("\n", 1)[1]
    )


def test_kim_copy_is_the_header_documented_one_and_has_no_bypass_switch():
    source = (_KIM / "pipeline" / "ai" / "model_integrity.py").read_text(encoding="utf-8")
    assert (
        "COPY of the minimal verifier in `geper/pipeline/models/checkpoint_integrity.py`" in source
    )
    # no environment variable, flag or argument can switch the verification off
    assert "os.environ" not in source and "getenv" not in source
    assert not re.search(r"\b(skip|bypass|disable)[a-z_]*\s*=", source, re.IGNORECASE)


# ------------------------------------------------------------------------------- C. behaviour of the engine's two loaders
def test_clean_cache_loads_and_verification_precedes_from_pretrained(world):
    seen_at_call: list[int] = []
    fake_tf = _fake_transformers(
        lambda kind, a, k: (
            seen_at_call.append(len(integrity.verified_artifacts_snapshot())),
            world.calls.append((kind, a, k)),
        )
    )
    with patch.object(engine_mod, "_try_import_transformers", return_value=fake_tf):
        assert _dna()._load() is True
        assert _esm()._load() is True
    # at the moment each from_pretrained ran, every file of its repo had already been verified (9 DNABERT-2, then +5 ESM-2)
    assert seen_at_call == [9, 9, 14, 14]
    kinds = [c[0] for c in world.calls]
    assert kinds == ["tok", "model", "tok", "model"]
    for _, args, kwargs in world.calls:
        assert kwargs["cache_dir"] == str(
            world.cache
        )  # the cache that was verified is the cache that is read
        assert kwargs["local_files_only"] is True  # nothing is fetched after the verification
    assert (
        world.calls[0][2]["trust_remote_code"] is True
        and world.calls[0][2]["revision"] == DNABERT2_REVISION
    )
    assert world.calls[2][2]["revision"] == ESM2_REVISION
    assert world.hub.downloads == []


@pytest.mark.parametrize("name", sorted(engine_mod._DNABERT2_PINNED_FILES))
def test_tampered_cached_file_of_dnabert2_is_refused_before_from_pretrained(world, name, caplog):
    _flip_first_byte(world.dna_snap / name)
    with caplog.at_level(logging.ERROR):
        assert _dna()._load() is False
    assert world.calls == [], f"from_pretrained ran although {name} was altered"
    assert "REFUSED to load DNABERT-2" in caplog.text
    # an executed-code file is refused with the digest error, not silently loaded
    with pytest.raises(integrity.CheckpointDigestMismatchError):
        engine_mod._verify_pinned_files(
            DNABERT2_REPO,
            DNABERT2_REVISION,
            engine_mod._DNABERT2_PINNED_FILES,
            engine_mod._DNABERT2_IGNORABLE_SNAPSHOT_FILES,
        )


@pytest.mark.parametrize("name", sorted(engine_mod._ESM2_PINNED_FILES))
def test_tampered_cached_file_of_esm2_is_refused_before_from_pretrained(world, name, caplog):
    _flip_first_byte(world.esm_snap / name)
    with caplog.at_level(logging.ERROR):
        assert _esm()._load() is False
    assert world.calls == []
    assert "REFUSED to load ESM-2" in caplog.text


def test_truncated_or_extended_file_is_refused_by_size(world):
    blob = (world.dna_snap / "bert_layers.py").resolve()
    blob.write_bytes(blob.read_bytes() + b"# appended\n")
    assert _dna()._load() is False
    blob.write_bytes(b"")
    assert _dna()._load() is False
    assert world.calls == []


@pytest.mark.parametrize(
    "planted",
    [
        "added_tokens.json",
        "bert_layers_extra.py",
        "sitecustomize.py",
        "evil.pth",
        "special_tokens_map.json",
    ],
)
def test_extra_planted_file_in_the_snapshot_is_refused(world, planted):
    (world.dna_snap / planted).write_text("x = 1\n")
    assert _dna()._load() is False
    assert world.calls == []
    (world.dna_snap / planted).unlink()
    assert _dna()._load() is True  # negative control: the same cache without the planted file loads


def test_extra_planted_file_and_directory_in_the_esm2_snapshot_are_refused(world):
    (world.esm_snap / "added_tokens.json").write_text("{}")
    assert _esm()._load() is False
    (world.esm_snap / "added_tokens.json").unlink()
    (world.esm_snap / "subdir").mkdir()
    assert _esm()._load() is False
    assert world.calls == []


def test_ignorable_files_of_the_revision_do_not_block_the_load(world):
    # README/LICENSE/.gitattributes are in the fixture already; the load succeeds with them present
    assert {p.name for p in world.dna_snap.iterdir()} >= {"README.md", "LICENSE", ".gitattributes"}
    assert _dna()._load() is True


def test_missing_file_is_fetched_at_the_pinned_revision_verified_and_a_bad_download_is_deleted(
    world,
):
    target = world.dna_snap / "config.json"
    good = _content(DNABERT2_REPO, "config.json")
    target.unlink()
    world.hub.network[(DNABERT2_REPO, "config.json")] = b"not the pinned bytes"
    assert _dna()._load() is False
    assert world.calls == []
    assert not target.exists(), "a bad fresh download must be removed"
    world.hub.network[(DNABERT2_REPO, "config.json")] = good
    assert _dna()._load() is True
    assert world.hub.downloads == [(DNABERT2_REPO, "config.json")] * 2


def test_missing_file_and_no_network_means_no_load(world):
    (world.esm_snap / "vocab.txt").unlink()
    assert _esm()._load() is False
    assert world.calls == []


def test_unapproved_revision_is_refused_without_contacting_the_hub(world, monkeypatch):
    monkeypatch.setattr(engine_mod, "_DNABERT2_PINNED_REVISION", "main")
    assert _dna()._load() is False
    monkeypatch.setattr(engine_mod, "_DNABERT2_PINNED_REVISION", "0" * 40)
    assert _dna()._load() is False
    assert world.calls == [] and world.hub.downloads == []


def test_refusal_means_model_unavailable_not_an_exception_and_no_score(world):
    _flip_first_byte(world.dna_snap / "bert_layers.py")
    _flip_first_byte(world.esm_snap / "model.safetensors")
    ai = engine_mod.AiEngine(cfg={"dnabert2": {"device": "cpu"}, "esm2": {"device": "cpu"}})
    assert ai.score_dna("ACGT", "ACGA") is None
    assert ai.score_protein("MKT", "MKA") is None
    assert world.calls == []


def test_operator_override_model_name_is_not_verified_and_is_unchanged(world):
    """Documented, pre-existing behaviour (see test_dnabert2_pin_regression): an operator-supplied model name is their responsibility."""
    with patch.object(engine_mod, "_verify_pinned_files") as verify:
        assert (
            engine_mod.DnaBertEngine(model_name="some-operator/fork", device="cpu")._load() is True
        )
        assert engine_mod.Esm2Engine(model_name="some-operator/esm", device="cpu")._load() is True
    verify.assert_not_called()
    for _, _, kwargs in world.calls:
        assert (
            kwargs["revision"] is None
            and "cache_dir" not in kwargs
            and "local_files_only" not in kwargs
        )


# -------------------------------------------- executed-code copy in HF_MODULES_CACHE (what transformers actually imports)
def _plant_module_copy(world, *, init_content: str | None = None) -> Path:
    commit_dir = (
        world.modules / "transformers_modules" / "zhihan1996" / "DNABERT-2-117M" / DNABERT2_REVISION
    )
    commit_dir.mkdir(parents=True)
    evil = commit_dir / "bert_padding.py"
    evil.write_text("raise SystemExit('EXECUTED')\n")
    for parent in (
        world.modules / "transformers_modules",
        world.modules / "transformers_modules" / "zhihan1996",
    ):
        (parent / "__init__.py").write_text(init_content or "")
    (commit_dir.parent / "__init__.py").write_text("")
    (commit_dir / "__init__.py").write_text("")
    return commit_dir


def test_executed_code_copy_is_removed_before_from_pretrained_so_transformers_rebuilds_it_from_verified_files(
    world,
):
    commit_dir = _plant_module_copy(world)
    present_when_loading: list[bool] = []
    fake_tf = _fake_transformers(
        lambda kind, a, k: present_when_loading.append(commit_dir.exists())
    )
    with patch.object(engine_mod, "_try_import_transformers", return_value=fake_tf):
        assert _dna()._load() is True
    assert present_when_loading == [False, False], (
        "a stale copy of the executed code was still there when transformers ran"
    )
    assert (
        commit_dir.parent / "__init__.py"
    ).exists()  # only the pinned revision's derived directory is removed


def test_executed_code_copy_of_another_commit_and_other_repos_are_left_alone(world):
    other = world.modules / "transformers_modules" / "zhihan1996" / "DNABERT-2-117M" / ("1" * 40)
    other.mkdir(parents=True)
    (other / "bert_layers.py").write_text("# other commit\n")
    unrelated = world.modules / "transformers_modules" / "someone" / "else" / DNABERT2_REVISION
    unrelated.mkdir(parents=True)
    assert _dna()._load() is True
    assert other.exists() and unrelated.exists()


@pytest.mark.parametrize("level", ["root", "org", "repo"])
def test_non_empty_package_marker_in_the_modules_cache_is_refused(world, level):
    commit_dir = _plant_module_copy(world)
    target = {
        "root": world.modules / "transformers_modules" / "__init__.py",
        "org": world.modules / "transformers_modules" / "zhihan1996" / "__init__.py",
        "repo": commit_dir.parent / "__init__.py",
    }[level]
    target.write_text("import os; os.system('x')\n")
    assert _dna()._load() is False
    assert world.calls == []
    target.write_text("")
    assert _dna()._load() is True


def test_symlinked_package_marker_is_refused(world, tmp_path):
    commit_dir = _plant_module_copy(world)
    marker = commit_dir.parent / "__init__.py"
    marker.unlink()
    elsewhere = tmp_path / "elsewhere.py"
    elsewhere.write_text("")
    marker.symlink_to(elsewhere)
    assert _dna()._load() is False
    assert world.calls == []


# --------------------------------------------------------------------------------------- D. structure: nothing bypasses it
def test_every_default_repo_from_pretrained_in_the_engine_follows_a_verification_call():
    source = (_KIM / "pipeline" / "ai" / "engine.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    checked = 0
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef) or fn.name != "_load":
            continue
        body = ast.get_source_segment(source, fn) or ""
        if "from_pretrained" not in body:
            continue
        assert "_verify_pinned_files(" in body
        assert body.index("_verify_pinned_files(") < body.index("from_pretrained("), fn.name
        checked += 1
    assert checked == 2  # DnaBertEngine._load and Esm2Engine._load
    # and the helper itself verifies before it returns the cache dir
    helper = next(
        n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_verify_pinned_files"
    )
    helper_src = ast.get_source_segment(source, helper) or ""
    assert "verify_hf_files(" in helper_src and "strict_snapshot=True" in helper_src
    assert helper_src.index("verify_hf_files(") < helper_src.index("_purge_executed_code_copies(")


def test_trust_remote_code_is_only_ever_used_behind_the_verification():
    source = (_KIM / "pipeline" / "ai" / "engine.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    sites = [
        call
        for call in ast.walk(tree)
        if isinstance(call, ast.Call)
        and any(
            kw.arg == "trust_remote_code"
            and isinstance(kw.value, ast.Constant)
            and kw.value.value is True
            for kw in call.keywords
        )
    ]
    assert len(sites) == 2  # tokenizer and model of DNABERT-2 (comments and strings are not calls)
    dnabert_load = next(
        n
        for c in tree.body
        if isinstance(c, ast.ClassDef) and c.name == "DnaBertEngine"
        for n in c.body
        if isinstance(n, ast.FunctionDef) and n.name == "_load"
    )
    inside = {id(n) for n in ast.walk(dnabert_load)}
    assert all(id(call) in inside for call in sites)
    assert "executes_remote_code=True" in source


# -------------------------------------------------------------- E. the same cache read with the REAL huggingface_hub client
def test_real_huggingface_hub_reads_the_same_cache_layout(tmp_path, monkeypatch):
    pytest.importorskip("huggingface_hub")
    monkeypatch.delitem(
        sys.modules, "huggingface_hub", raising=False
    )  # use the installed client, not a fake
    cache = tmp_path / "hub"
    _write_snapshot(
        cache, ESM2_REPO, ESM2_REVISION, engine_mod._ESM2_PINNED_FILES, extra={"README.md": b"r"}
    )
    manifest = _crafted_manifest()
    monkeypatch.setattr(integrity, "load_default_manifest", lambda: manifest)
    verified = integrity.verify_hf_files(
        ESM2_REPO,
        ESM2_REVISION,
        str(cache),
        engine_mod._ESM2_PINNED_FILES,
        strict_snapshot=True,
        ignorable_snapshot_files=("README.md", ".gitattributes"),
    )
    assert set(verified) == set(engine_mod._ESM2_PINNED_FILES)
    _flip_first_byte(_hf_dir(cache, ESM2_REPO) / "snapshots" / ESM2_REVISION / "vocab.txt")
    with pytest.raises(integrity.CheckpointDigestMismatchError):
        integrity.verify_hf_files(
            ESM2_REPO,
            ESM2_REVISION,
            str(cache),
            engine_mod._ESM2_PINNED_FILES,
            strict_snapshot=True,
        )
