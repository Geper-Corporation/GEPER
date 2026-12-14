"""PIPE-12 follow-up: SpliceFormer's effective reference is the immutable commit on EVERY path, and anything else is refused.

The production path (`SpliceFormerPlugin._load_impl`) passes `CONFIG.splicing.SPLICEFORMER_SOURCE_REF` to
`spliceformer.loader.download_checkpoint`; that setting used to default to the movable lightweight tag `v1.0.0`. It now defaults to
the commit the tag named (verified live 2026-11-28 with `git ls-remote https://github.com/benniatli/Spliceformer.git`), and the loader
refuses a tag, a branch, an abbreviated or upper-case sha and any other commit with `CheckpointReferenceNotApprovedError`, rather
than quietly using the pinned commit. No test touches the network.
"""

import ast
import hashlib
import os
import re
from pathlib import Path
from unittest import mock

import pytest

from config import CONFIG
from pipeline.models import checkpoint_integrity as integrity
from pipeline.models.spliceformer import loader
from utils.auto_install import PackageCheckStatus

COMMIT = "24c0d2fef64bbd5cee3bd09222c432c97a0c9827"  # independent statement of the pin
CHECKPOINT = "transformer_encoder_40k_171022_0"
GEPER_ROOT = Path(__file__).resolve().parents[1]
GOOD = b"pinned weights " * 200
BAD = b"altered weights" * 200


def _install(monkeypatch, artifacts):
    manifest = {"schema_version": 1, "artifacts": artifacts, "bundles": {}, "not_yet_pinned": {}}
    monkeypatch.setattr(integrity, "load_default_manifest", lambda: manifest)


def _pin_good():
    return {f"spliceformer.{CHECKPOINT}": {"sha256": hashlib.sha256(GOOD).hexdigest(), "size_bytes": len(GOOD)}}


class _Response:
    def __init__(self, data):
        self._data = data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        return None

    def iter_content(self, chunk_size=1):
        for start in range(0, len(self._data), chunk_size):
            yield self._data[start : start + chunk_size]


def _serve(monkeypatch, data):
    import requests

    urls = []
    monkeypatch.setattr(requests, "get", lambda url, *a, **k: urls.append(url) or _Response(data))
    return urls


def _forbid_network(monkeypatch):
    import requests

    def boom(*a, **k):
        raise AssertionError("no request may be made for an unapproved reference")

    monkeypatch.setattr(requests, "get", boom)


# ------------------------------------------------------------------------------------------------------------------- positive


def test_the_loader_constant_the_approved_set_and_the_manifest_all_name_the_same_commit():
    assert loader.DEFAULT_SOURCE_REF == COMMIT
    assert loader.APPROVED_SOURCE_REFS == frozenset({COMMIT})
    manifest = integrity.load_default_manifest()["artifacts"]
    for i in range(10):
        reference = manifest[f"spliceformer.transformer_encoder_40k_171022_{i}"]["provenance"]["pinned_reference"]
        assert reference["identifier"] == COMMIT


def test_the_config_default_is_the_commit_not_the_tag():
    """Static: the literal default in config.py (independent of whatever the test environment exports)."""
    tree = ast.parse((GEPER_ROOT / "config.py").read_text(encoding="utf-8"))
    defaults = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and len(node.args) == 2
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "GEPER_SPLICEFORMER_SOURCE_REF"
        ):
            defaults.append(node.args[1].value)
    assert defaults == [COMMIT]


def test_the_effective_runtime_reference_is_the_commit_when_nothing_overrides_it():
    if "GEPER_SPLICEFORMER_SOURCE_REF" in os.environ:
        pytest.skip(
            "GEPER_SPLICEFORMER_SOURCE_REF is exported in this environment; the static test above covers the default"
        )
    assert CONFIG.splicing.SPLICEFORMER_SOURCE_REF == COMMIT


def test_the_production_plugin_path_passes_the_commit_to_the_downloader():
    from pipeline.models import spliceformer_plugin as plugin

    if "GEPER_SPLICEFORMER_SOURCE_REF" in os.environ:
        pytest.skip("GEPER_SPLICEFORMER_SOURCE_REF is exported in this environment")
    instance = plugin.SpliceFormerPlugin.__new__(plugin.SpliceFormerPlugin)
    instance.logger = mock.Mock()
    instance.device = "cpu"
    instance._loaded = False
    instance.model = None
    instance._weight_cache = mock.Mock()
    missing = mock.Mock(is_file=mock.Mock(return_value=False))
    instance._weight_cache.ensure_dir.return_value = mock.MagicMock(__truediv__=lambda self_, name: missing)
    with (
        mock.patch.object(plugin, "check_pip_package_availability", return_value=PackageCheckStatus.PRESENT),
        mock.patch.object(plugin.spliceformer_loader, "build_model", return_value=mock.Mock()),
        mock.patch.object(plugin.spliceformer_loader, "download_checkpoint") as download,
        mock.patch.object(plugin.spliceformer_loader, "load_checkpoint_into"),
    ):
        instance._load_impl()
    assert download.call_count == 1
    assert download.call_args.kwargs["ref"] == COMMIT
    assert download.call_args.kwargs["ref"] not in ("v1.0.0", "main")


def test_the_download_url_is_built_from_the_commit_and_the_bytes_are_verified(tmp_path, monkeypatch):
    _install(monkeypatch, _pin_good())
    urls = _serve(monkeypatch, GOOD)
    dest = tmp_path / CHECKPOINT
    assert loader.download_checkpoint(dest, ref=COMMIT, checkpoint=CHECKPOINT) == dest
    assert urls == [
        f"https://raw.githubusercontent.com/benniatli/Spliceformer/{COMMIT}/Results/PyTorch_Models/{CHECKPOINT}"
    ]
    assert dest.read_bytes() == GOOD


def test_the_default_argument_of_the_downloader_and_of_the_url_builder_is_the_commit():
    assert COMMIT in loader.checkpoint_url()
    assert loader.checkpoint_url().split("/")[5] == COMMIT


# ------------------------------------------------------------------------------------------------------------------ negative

UNAPPROVED = [
    "v1.0.0",  # the movable tag this change replaces
    "main",
    "master",
    "HEAD",
    "875b6a004b13bde0718f22a887bd3a5a812a1832",  # the real current tip of upstream main: a valid commit, but not approved
    "24c0d2f",  # abbreviated
    "2c225dc23794007d7fc0db6b710b5addf2330303",  # the earlier pin (tag v1.0.0, no LICENSE file)
    COMMIT.upper(),
    COMMIT[:-1] + "g",  # not hex
    COMMIT + "0",  # 41 chars
    "",
    None,
]


@pytest.mark.parametrize("ref", UNAPPROVED)
def test_an_unapproved_ref_is_refused_before_any_request_and_is_not_replaced_by_the_pinned_commit(
    ref, tmp_path, monkeypatch
):
    _install(monkeypatch, _pin_good())
    _forbid_network(monkeypatch)
    dest = tmp_path / CHECKPOINT
    with pytest.raises(integrity.CheckpointReferenceNotApprovedError) as excinfo:
        loader.download_checkpoint(dest, ref=ref, checkpoint=CHECKPOINT)
    assert re.search(r"(?i)approved", str(excinfo.value))
    assert str(ref) in str(excinfo.value), "the error must name the refused value"
    assert not dest.exists() and not (tmp_path / (CHECKPOINT + ".part")).exists()


@pytest.mark.parametrize("ref", UNAPPROVED)
def test_the_url_builder_never_builds_a_url_from_an_unapproved_ref(ref):
    with pytest.raises(integrity.CheckpointReferenceNotApprovedError):
        loader.checkpoint_url(ref)


def test_an_env_override_to_the_tag_is_refused_on_the_production_path(tmp_path, monkeypatch):
    """GEPER_SPLICEFORMER_SOURCE_REF=v1.0.0 (what the old default was) must now fail loudly, not fall back."""
    from pipeline.models import spliceformer_plugin as plugin

    _install(monkeypatch, _pin_good())
    _forbid_network(monkeypatch)
    original = CONFIG.splicing.SPLICEFORMER_SOURCE_REF
    object.__setattr__(CONFIG.splicing, "SPLICEFORMER_SOURCE_REF", "v1.0.0")
    try:
        instance = plugin.SpliceFormerPlugin.__new__(plugin.SpliceFormerPlugin)
        instance.logger = mock.Mock()
        instance.device = "cpu"
        instance._loaded = False
        instance.model = None
        instance._weight_cache = mock.Mock()
        instance._weight_cache.ensure_dir.return_value = tmp_path
        with (
            mock.patch.object(plugin, "check_pip_package_availability", return_value=PackageCheckStatus.PRESENT),
            mock.patch.object(plugin.spliceformer_loader, "build_model", return_value=mock.Mock()),
            mock.patch.object(plugin.spliceformer_loader, "load_checkpoint_into") as load_state,
        ):
            with pytest.raises(integrity.CheckpointReferenceNotApprovedError):
                instance._load_impl()
        load_state.assert_not_called()
    finally:
        object.__setattr__(CONFIG.splicing, "SPLICEFORMER_SOURCE_REF", original)
    assert not (tmp_path / CHECKPOINT).exists()


def test_a_digest_mismatch_of_the_stream_fetched_from_the_approved_commit_is_refused_and_deleted(tmp_path, monkeypatch):
    _install(monkeypatch, _pin_good())
    urls = _serve(monkeypatch, BAD)
    dest = tmp_path / CHECKPOINT
    with pytest.raises(integrity.CheckpointDigestMismatchError):
        loader.download_checkpoint(dest, ref=COMMIT, checkpoint=CHECKPOINT)
    assert len(urls) == 1
    assert not dest.exists() and not (tmp_path / (CHECKPOINT + ".part")).exists()
