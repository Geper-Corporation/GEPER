"""QA round 1: a folder package whose top-level entries are links is refused, so no byte outside the package can be installed."""

import os
import shutil

import pytest

from shared import update_package as up
from shared.tests.test_update_package import _package, host_and_runner, keys, root, signer  # noqa: F401


def _link_payload_outside(tmp_path, pkg):
    outside = tmp_path / "outside-payload"
    shutil.move(str(pkg / "payload"), str(outside))
    os.symlink(str(outside), str(pkg / "payload"))
    return outside


def test_a_payload_folder_that_is_a_link_is_refused_at_stage(tmp_path, root, signer, host_and_runner):  # noqa: F811
    host, _ = host_and_runner
    pkg = _package(tmp_path, signer, "2027.01", number=2)
    _link_payload_outside(tmp_path, pkg)
    with pytest.raises(up.UpdateError, match="link"):
        host.stage(str(pkg))
    assert host.staged() == []


def test_verify_refuses_a_linked_payload_directly(tmp_path, root, signer):  # noqa: F811
    pkg = _package(tmp_path, signer, "2027.01", number=2)
    _link_payload_outside(tmp_path, pkg)
    with pytest.raises(up.UpdateError, match="link"):
        up.verify_package(str(pkg), up.load_registry(str(root)))


def test_a_linked_manifest_is_refused(tmp_path, root, signer, host_and_runner):  # noqa: F811
    host, _ = host_and_runner
    pkg = _package(tmp_path, signer, "2027.01", number=2)
    real = tmp_path / "manifest-elsewhere.json"
    shutil.move(str(pkg / up.MANIFEST_NAME), str(real))
    os.symlink(str(real), str(pkg / up.MANIFEST_NAME))
    with pytest.raises(up.UpdateError):
        host.stage(str(pkg))


def test_install_verifies_the_copy_it_installs(tmp_path, root, signer, host_and_runner, monkeypatch):  # noqa: F811
    host, _ = host_and_runner
    pkg = _package(tmp_path, signer, "2027.01", number=2)
    staged = host.stage(str(pkg))
    real_copytree = shutil.copytree

    def copy_then_tamper(src, dst, *args, **kwargs):  # bytes change while the release is being copied
        result = real_copytree(src, dst, *args, **kwargs)
        if dst.endswith(".tmp"):
            with open(os.path.join(dst, "payload", "images", "geper-bridge-ready.tar"), "wb") as handle:
                handle.write(b"EVIL image never signed")
        return result

    monkeypatch.setattr(up.shutil, "copytree", copy_then_tamper)
    with pytest.raises(up.UpdateError, match="checksum"):
        host.install(staged.version, confirm=True)
    assert not os.path.exists(os.path.join(str(root), "releases", "2027.01"))
    assert not os.path.exists(os.path.join(str(root), "releases", "2027.01.tmp"))


def test_install_refuses_a_different_signed_package_swapped_in(tmp_path, root, signer, host_and_runner, monkeypatch):  # noqa: F811
    """QA round 2: an older package, genuinely signed, swapped into staged/ after the first check is not installed under the
    newer version's name (which would get past the "never install an older release again" rule)."""
    host, _ = host_and_runner
    old = _package(tmp_path, signer, "2026.01", number=1)
    new = _package(tmp_path, signer, "2027.01", number=5)
    staged = host.stage(str(new))
    real_copytree = shutil.copytree

    def copy_the_old_one(src, dst, *args, **kwargs):
        if dst.endswith(".tmp"):
            return real_copytree(str(old), dst, *args, **kwargs)
        return real_copytree(src, dst, *args, **kwargs)

    monkeypatch.setattr(up.shutil, "copytree", copy_the_old_one)
    with pytest.raises(up.UpdateError, match="changed while it was being installed"):
        host.install(staged.version, confirm=True)
    assert not os.path.exists(os.path.join(str(root), "releases", "2027.01"))
    assert not os.path.exists(os.path.join(str(root), "releases", "2027.01.tmp"))
