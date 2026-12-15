"""
Tests for shared/update_package.py: signed offline update packages (docs/OFFLINE_UPDATES.md).

Every key here is a throw-away rehearsal key made in pytest's temporary folder, outside any git work tree. Docker,
the activation and the health check are replaced by a recording runner, so nothing on the test machine changes.
"""

from __future__ import annotations

import base64
import datetime as dt
import io
import json
import os
import subprocess
import sys
import tarfile

import pytest

if os.environ.get("GITHUB_ACTIONS") == "true":
    import cryptography  # noqa: F401 -- in CI a missing dependency is a failure, never a silent skip
else:
    pytest.importorskip("cryptography")

from shared import update_package as up  # noqa: E402

TODAY = dt.date(2026, 12, 12)


# ─────────────────────────────────────────────────────────────────── fixtures


class Runner:
    """Stands in for subprocess.run. `fail` names commands (their first word) that exit 1."""

    def __init__(self):
        self.calls = []
        self.fail = set()

    def __call__(self, argv, check=False, env=None, **kwargs):
        release = (env or {}).get("GEPER_RELEASE_DIR")
        self.calls.append((list(argv), os.path.basename(release) if release else None))
        return subprocess.CompletedProcess(argv, 1 if argv[0] in self.fail else 0)

    def named(self, first):
        return [(argv, release) for argv, release in self.calls if argv[0] == first]


@pytest.fixture
def keys(tmp_path):
    key_dir = tmp_path / "keys"
    entry = up.generate_rehearsal_key(str(key_dir), "geper-rehearsal-1")
    return key_dir, entry


@pytest.fixture
def root(tmp_path, keys):
    _, entry = keys
    folder = tmp_path / "host"
    folder.mkdir()
    registry = folder / up.REGISTRY_NAME
    registry.write_text(json.dumps({"keys": [entry]}))
    registry.chmod(0o644)
    return folder


@pytest.fixture
def signer(keys):
    key_dir, entry = keys
    return up.FileKeySigner(str(key_dir / "geper-rehearsal-1.private.pem"), entry["key_id"])


def _portal(folder, version="v1.0.0", script=b"console.log('portal')"):
    """A built staff portal release, as the portal repository's release workflow makes it (shared/staff_portal_release.py)."""
    (folder / "assets").mkdir(parents=True)
    (folder / "index.html").write_bytes(b"<!doctype html><title>Staff</title>")
    (folder / "assets" / "app.js").write_bytes(script)
    digest = up.staff_portal_digest(str(folder))
    (folder / up.STAFF_PORTAL_INFO).write_text(
        json.dumps({"format": "geper-staff-portal/v1", "version": version, "tree_sha256": digest})
    )
    return digest


def _pin(path, version, digest):
    path.write_text(f"repository = Geper-Corporation/geper-hospital-portal\nrelease = {version} sha256:{digest}\n")
    return path


def _pin_for(payload, tmp_path):
    """The pin file a full payload's staff portal matches (what deployment/staff-portal/PORTAL_RELEASE holds at Geper)."""
    info = json.loads((payload / "staff-portal" / up.STAFF_PORTAL_INFO).read_text())
    return str(_pin(tmp_path / "pin", info["version"], info["tree_sha256"]))


def _payload(base, *, data_date="2026-12-01", full=True, image=b"image-v1", portal=None):
    """`portal` is the staff portal's version; a full payload always has one (v1.0.0 unless named)."""
    if full or portal:
        _portal(base / "staff-portal", portal or "v1.0.0")
    if full:
        bundle = base / "bundle"
        bundle.mkdir(parents=True)
        (bundle / "clinvar.tsv.gz").write_bytes(b"clinvar rows")
        sources = {
            "clinvar": {"release_date": data_date},
            "dbsnp": {"release_date": "2026-12-05"},
            "reference": {"release_date": "2013-12-24"},  # static: never counts toward the data's age
        }
        (bundle / "manifest.json").write_text(json.dumps({"format": "geper-offline-bundle/v1", "sources": sources}))
        models = base / "models" / "hub"
        models.mkdir(parents=True)
        (models / "weights.bin").write_bytes(b"weights")
    (base / "images").mkdir(parents=True)
    (base / "images" / "geper-bridge-ready.tar").write_bytes(image)
    return base


def _package(tmp_path, signer, name, *, number, kind=up.KIND_FULL, base_version=None, urgent=False, **payload):
    payload_dir = _payload(tmp_path / f"{name}-payload", full=(kind == up.KIND_FULL), **payload)
    out = tmp_path / name
    pin = None
    portal_dir = payload_dir / "staff-portal"
    if portal_dir.is_dir():
        info = json.loads((portal_dir / up.STAFF_PORTAL_INFO).read_text())
        pin = str(_pin(tmp_path / f"{name}-pin", info["version"], info["tree_sha256"]))
    up.build_package(
        str(payload_dir),
        str(out),
        version=name,
        release_number=number,
        kind=kind,
        base_version=base_version,
        urgent=urgent,
        staff_portal_pin=pin,
    )
    up.sign_package(str(out), signer)
    return out


@pytest.fixture
def host_and_runner(root):
    runner = Runner()
    env = {
        up.IDLE_CHECK_ENV: "idle-check",
        up.ACTIVATE_ENV: "activate",
        up.HEALTH_CHECK_ENV: "health",
        up.DOCKER_ENV: "docker",
    }
    return up.Host(str(root), run=runner, today=lambda: TODAY, environ=env), runner


# ─────────────────────────────────────────────────────────────────── verification


class TestASignedPackageVerifies:
    def test_a_built_and_signed_package_verifies(self, tmp_path, root, signer):
        package = up.verify_package(str(_package(tmp_path, signer, "2026.12", number=1)), up.load_registry(str(root)))
        assert package.version == "2026.12" and package.kind == "full"
        assert package.manifest["data_released_on"] == "2026-12-01"  # the oldest DATED source; the reference is static

    def test_the_signature_covers_the_manifest(self, tmp_path, root, signer):
        out = _package(tmp_path, signer, "2026.12", number=1)
        manifest = json.loads((out / up.MANIFEST_NAME).read_text())
        manifest["release_number"] = 99  # replaying an old package under a higher number
        (out / up.MANIFEST_NAME).write_text(json.dumps(manifest))
        with pytest.raises(up.UpdateError, match="does not verify"):
            up.verify_package(str(out), up.load_registry(str(root)))

    def test_a_changed_file_is_refused(self, tmp_path, root, signer):
        out = _package(tmp_path, signer, "2026.12", number=1)
        (out / "payload" / "images" / "geper-bridge-ready.tar").write_bytes(b"image-v2")
        with pytest.raises(up.UpdateError, match="does not match its signed checksum"):
            up.verify_package(str(out), up.load_registry(str(root)))

    def test_an_added_file_is_refused(self, tmp_path, root, signer):
        out = _package(tmp_path, signer, "2026.12", number=1)
        (out / "payload" / "images" / "extra.tar").write_bytes(b"slipped in")
        with pytest.raises(up.UpdateError, match="not in its signed manifest"):
            up.verify_package(str(out), up.load_registry(str(root)))

    def test_a_missing_file_is_refused(self, tmp_path, root, signer):
        out = _package(tmp_path, signer, "2026.12", number=1)
        (out / "payload" / "models" / "hub" / "weights.bin").unlink()
        with pytest.raises(up.UpdateError, match="missing"):
            up.verify_package(str(out), up.load_registry(str(root)))

    def test_a_link_in_the_payload_is_refused(self, tmp_path, root, signer):
        out = _package(tmp_path, signer, "2026.12", number=1)
        os.symlink("/etc/passwd", out / "payload" / "bundle" / "link")
        with pytest.raises(up.UpdateError, match="link"):
            up.verify_package(str(out), up.load_registry(str(root)))

    def test_an_unsigned_package_is_refused(self, tmp_path, root, signer):
        out = _package(tmp_path, signer, "2026.12", number=1)
        (out / up.SIGNATURE_NAME).unlink()
        with pytest.raises(up.UpdateError, match="not a signed package"):
            up.verify_package(str(out), up.load_registry(str(root)))

    def test_a_package_signed_by_another_key_is_refused(self, tmp_path, root):
        other_dir = tmp_path / "other-keys"
        other = up.generate_rehearsal_key(str(other_dir), "geper-rehearsal-1")  # same id, different key
        impostor = up.FileKeySigner(str(other_dir / "geper-rehearsal-1.private.pem"), other["key_id"])
        out = _package(tmp_path, impostor, "2026.12", number=1)
        with pytest.raises(up.UpdateError, match="does not verify"):
            up.verify_package(str(out), up.load_registry(str(root)))

    def test_an_unknown_key_id_is_refused(self, tmp_path, root):
        other_dir = tmp_path / "other-keys"
        other = up.generate_rehearsal_key(str(other_dir), "someone-else")
        out = _package(tmp_path, up.FileKeySigner(str(other_dir / "someone-else.private.pem"), other["key_id"]), "x", number=1)
        with pytest.raises(up.UpdateError, match="does not trust"):
            up.verify_package(str(out), up.load_registry(str(root)))


class TestRevokedKeys:
    def _revoke(self, root, **fields):
        path = root / up.REGISTRY_NAME
        document = json.loads(path.read_text())
        document["keys"][0].update(status="revoked", **fields)
        path.write_text(json.dumps(document))

    def test_a_package_signed_after_revocation_is_refused(self, tmp_path, root, signer):
        out = _package(tmp_path, signer, "2026.12", number=1)
        self._revoke(root, revoked_at="2026-01-01T00:00:00Z")
        with pytest.raises(up.UpdateError, match="revoked"):
            up.verify_package(str(out), up.load_registry(str(root)))

    def test_a_package_signed_before_a_plain_revocation_still_verifies(self, tmp_path, root, signer):
        out = _package(tmp_path, signer, "2026.12", number=1)
        self._revoke(root, revoked_at="2999-01-01T00:00:00Z")
        up.verify_package(str(out), up.load_registry(str(root)))

    def test_nothing_a_compromised_key_signed_is_trusted(self, tmp_path, root, signer):
        out = _package(tmp_path, signer, "2026.12", number=1)
        self._revoke(root, revoked_at="2999-01-01T00:00:00Z", compromised=True)
        with pytest.raises(up.UpdateError, match="compromised"):
            up.verify_package(str(out), up.load_registry(str(root)))

    def test_a_trusted_keys_file_others_can_write_is_refused(self, root):
        (root / up.REGISTRY_NAME).chmod(0o666)
        with pytest.raises(up.UpdateError, match="writable"):
            up.load_registry(str(root))


class TestWhatAPackageMayCarry:
    def test_a_full_package_needs_data_models_and_an_image(self, tmp_path):
        payload = tmp_path / "payload"
        (payload / "images").mkdir(parents=True)
        (payload / "images" / "a.tar").write_bytes(b"x")
        with pytest.raises(up.UpdateError, match="data bundle, the models, the staff portal"):
            up.build_package(str(payload), str(tmp_path / "out"), version="v1", release_number=1, kind=up.KIND_FULL)

    def test_a_security_package_carries_no_data_or_models(self, tmp_path):
        payload = _payload(tmp_path / "payload")
        with pytest.raises(up.UpdateError, match="security package carries only"):
            up.build_package(
                str(payload),
                str(tmp_path / "out"),
                version="s1",
                release_number=2,
                kind=up.KIND_SECURITY,
                base_version="v1",
                staff_portal_pin=_pin_for(payload, tmp_path),
            )

    def test_a_security_package_names_its_base_release(self, tmp_path):
        payload = _payload(tmp_path / "payload", full=False)
        with pytest.raises(up.UpdateError, match="base_version"):
            up.build_package(str(payload), str(tmp_path / "out"), version="s1", release_number=2, kind=up.KIND_SECURITY)

    def test_a_file_outside_the_component_folders_is_refused(self, tmp_path):
        payload = _payload(tmp_path / "payload")
        (payload / "run-me.sh").write_text("echo hi")
        with pytest.raises(up.UpdateError, match="outside the package's component folders"):
            up.build_package(str(payload), str(tmp_path / "out"), version="v1", release_number=1, kind=up.KIND_FULL, staff_portal_pin=_pin_for(payload, tmp_path))


class TestSigningKeysStayOutOfRepositories:
    def test_a_key_file_inside_a_git_work_tree_is_refused(self, tmp_path, keys):
        key_dir, _ = keys
        (tmp_path / ".git").mkdir()
        with pytest.raises(up.UpdateError, match="git work tree"):
            up.FileKeySigner(str(key_dir / "geper-rehearsal-1.private.pem"), "geper-rehearsal-1")

    def test_keygen_refuses_a_git_work_tree(self, tmp_path):
        (tmp_path / "repo" / ".git").mkdir(parents=True)
        with pytest.raises(up.UpdateError, match="git work tree"):
            up.generate_rehearsal_key(str(tmp_path / "repo" / "keys"), "k1")

    def test_a_key_file_others_can_read_is_refused(self, keys):
        key_dir, _ = keys
        path = key_dir / "geper-rehearsal-1.private.pem"
        path.chmod(0o644)
        with pytest.raises(up.UpdateError, match="chmod 600"):
            up.FileKeySigner(str(path), "geper-rehearsal-1")

    def test_a_signer_command_signs_without_the_key_reaching_this_tool(self, tmp_path, root, keys):
        """The production path: an outside command (here a stand-in for a hardware key) prints the raw signature."""
        key_dir, entry = keys
        script = tmp_path / "hsm_stand_in.py"
        script.write_text(
            "import sys\n"
            "from cryptography.hazmat.primitives import serialization\n"
            f"key = serialization.load_pem_private_key(open({str(key_dir / 'geper-rehearsal-1.private.pem')!r}, 'rb').read(), None)\n"
            "sys.stdout.buffer.write(key.sign(sys.stdin.buffer.read()))\n"
        )
        signer = up.CommandSigner(f"{sys.executable} -I {script}", entry["key_id"])
        out = _package(tmp_path, signer, "2026.12", number=1)
        up.verify_package(str(out), up.load_registry(str(root)))

    def test_a_signer_command_that_prints_no_signature_is_refused(self, tmp_path):
        payload = _payload(tmp_path / "payload")
        out = tmp_path / "out"
        up.build_package(str(payload), str(out), version="v1", release_number=1, kind=up.KIND_FULL, staff_portal_pin=_pin_for(payload, tmp_path))
        with pytest.raises(up.UpdateError, match="64"):
            up.sign_package(str(out), up.CommandSigner(f"{sys.executable} -c pass", "k1"))
        assert not (out / up.SIGNATURE_NAME).exists()


# ─────────────────────────────────────────────────────────────────── the drive or download


class TestTheTarOnTheDrive:
    def test_a_packed_package_stages(self, tmp_path, root, signer, host_and_runner):
        host, runner = host_and_runner
        out = _package(tmp_path, signer, "2026.12", number=1)
        tar = tmp_path / "geper-2026.12.tar"
        up.pack_package(str(out), str(tar))
        package = host.stage(str(tar))
        assert package.version == "2026.12"
        assert [p.version for p in host.staged()] == ["2026.12"]
        assert runner.calls == []  # staging installs nothing

    def test_a_tar_with_a_link_is_refused_and_leaves_nothing_staged(self, tmp_path, root, host_and_runner):
        host, _ = host_and_runner
        tar = tmp_path / "evil.tar"
        with tarfile.open(tar, "w") as archive:
            info = tarfile.TarInfo("payload/bundle/x")
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/shadow"
            archive.addfile(info)
        with pytest.raises(up.UpdateError, match="not a plain file"):
            host.stage(str(tar))
        assert host.staged() == [] and os.listdir(root / "staged") == []

    def test_a_tar_path_that_climbs_out_is_refused(self, tmp_path, root, host_and_runner):
        host, _ = host_and_runner
        tar = tmp_path / "evil.tar"
        with tarfile.open(tar, "w") as archive:
            data = b"x"
            info = tarfile.TarInfo("../escaped")
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        with pytest.raises(up.UpdateError, match="not a safe path"):
            host.stage(str(tar))
        assert not (tmp_path / "host" / "escaped").exists() and not (root / "staged" / "escaped").exists()


class TestFetchFromTheOneApprovedAddress:
    def test_only_https_is_used(self, root):
        host = up.Host(str(root), environ={up.SOURCE_URL_ENV: "http://updates.example/geper"})
        with pytest.raises(up.UpdateError, match="https"):
            host.fetch("geper-2026.12.tar")

    def test_a_name_that_could_change_the_address_is_refused(self, root):
        host = up.Host(str(root), environ={up.SOURCE_URL_ENV: "https://updates.example/geper"})
        for name in ("../other.tar", "x.tar?y=1", "https:%2F%2Fevil.tar", "a/b.tar"):
            with pytest.raises(up.UpdateError, match="not a package file name"):
                host.fetch(name)

    def test_a_download_is_staged_and_not_installed(self, tmp_path, root, signer):
        out = _package(tmp_path, signer, "2026.12", number=1)
        tar = tmp_path / "geper-2026.12.tar"
        up.pack_package(str(out), str(tar))
        opened = []

        def opener(url, timeout):
            opened.append(url)
            return open(tar, "rb")

        runner = Runner()
        host = up.Host(str(root), run=runner, environ={up.SOURCE_URL_ENV: "https://updates.example/geper/"})
        package = host.fetch("geper-2026.12.tar", opener=opener)
        assert opened == ["https://updates.example/geper/geper-2026.12.tar"]
        assert package.version == "2026.12" and runner.calls == [] and host.current() is None

    def test_a_redirect_is_refused(self):
        with pytest.raises(up.UpdateError, match="redirected"):
            up._NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://elsewhere.example/x.tar")


# ─────────────────────────────────────────────────────────────────── installing


class TestInstall:
    def test_install_loads_the_images_activates_and_switches_current(self, tmp_path, signer, host_and_runner):
        host, runner = host_and_runner
        host.stage(str(_package(tmp_path, signer, "2026.12", number=1)))
        host.install("2026.12", confirm=True)
        assert host.current()["version"] == "2026.12"
        loads = runner.named("docker")
        assert loads and loads[0][0][:2] == ["docker", "load"] and loads[0][1] == "2026.12"
        assert [argv[0] for argv, _ in runner.calls] == ["idle-check", "docker", "activate", "health"]
        assert host.staged() == []  # moved into releases/

    def test_nothing_installs_without_confirm(self, tmp_path, signer, host_and_runner):
        host, runner = host_and_runner
        host.stage(str(_package(tmp_path, signer, "2026.12", number=1)))
        with pytest.raises(up.UpdateError, match="--confirm"):
            host.install("2026.12", confirm=False)
        assert runner.calls == [] and host.current() is None

    def test_nothing_installs_while_an_analysis_runs(self, tmp_path, signer, host_and_runner):
        host, runner = host_and_runner
        host.stage(str(_package(tmp_path, signer, "2026.12", number=1)))
        runner.fail.add("idle-check")
        with pytest.raises(up.UpdateError, match="analysis is running"):
            host.install("2026.12", confirm=True)
        assert host.current() is None and runner.named("docker") == []

    def test_without_an_idle_check_install_refuses_unless_told_it_was_checked_by_hand(self, tmp_path, root, signer):
        runner = Runner()
        host = up.Host(str(root), run=runner, environ={})
        host.stage(str(_package(tmp_path, signer, "2026.12", number=1)))
        with pytest.raises(up.UpdateError, match="no idle check is set"):
            host.install("2026.12", confirm=True)
        host.install("2026.12", confirm=True, skip_idle_check=True)
        assert host.current()["version"] == "2026.12"

    def test_a_package_changed_after_staging_is_refused_at_install(self, tmp_path, signer, host_and_runner):
        host, runner = host_and_runner
        staged = host.stage(str(_package(tmp_path, signer, "2026.12", number=1)))
        with open(os.path.join(staged.payload, "images", "geper-bridge-ready.tar"), "wb") as handle:
            handle.write(b"tampered on the host")
        with pytest.raises(up.UpdateError, match="signed checksum"):
            host.install("2026.12", confirm=True)
        assert runner.calls == []

    def test_an_older_or_equal_release_is_never_installed(self, tmp_path, signer, host_and_runner):
        host, _ = host_and_runner
        host.stage(str(_package(tmp_path, signer, "2026.12", number=5)))
        host.install("2026.12", confirm=True)
        host.stage(str(_package(tmp_path, signer, "2026.11", number=4)))
        with pytest.raises(up.UpdateError, match="never installed again"):
            host.install("2026.11", confirm=True)
        assert host.current()["version"] == "2026.12"

    def test_a_failed_health_check_puts_the_old_release_back(self, tmp_path, signer, host_and_runner):
        host, runner = host_and_runner
        host.stage(str(_package(tmp_path, signer, "2026.11", number=1)))
        host.install("2026.11", confirm=True)
        host.stage(str(_package(tmp_path, signer, "2026.12", number=2, image=b"image-v2")))
        runner.calls.clear()
        runner.fail.add("health")
        with pytest.raises(up.UpdateError, match="rolled back"):
            host.install("2026.12", confirm=True)
        assert host.current()["version"] == "2026.11"
        activations = [release for argv, release in runner.calls if argv[0] == "activate"]
        assert activations == ["2026.12", "2026.11"]  # the new one tried, then the old one started again
        assert host.state()["history"][-1]["event"] == "install_failed"

    def test_two_installs_cannot_run_at_once(self, tmp_path, signer, host_and_runner):
        import fcntl

        host, _ = host_and_runner
        host.stage(str(_package(tmp_path, signer, "2026.12", number=1)))
        with open(os.path.join(host.root, "lock"), "w") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with pytest.raises(up.UpdateError, match="another update"):
                host.install("2026.12", confirm=True)


class TestSecurityPackages:
    def test_a_security_package_reuses_the_installed_data_and_models(self, tmp_path, signer, host_and_runner):
        host, _ = host_and_runner
        host.stage(str(_package(tmp_path, signer, "2026.12", number=1)))
        host.install("2026.12", confirm=True)
        host.stage(
            str(_package(tmp_path, signer, "2026.12-sec1", number=2, kind=up.KIND_SECURITY, base_version="2026.12", urgent=True))
        )
        assert host.status()["urgent_update_waiting"] is True
        host.install("2026.12-sec1", confirm=True)
        current = os.path.join(host.root, "current", "payload")
        assert open(os.path.join(current, "images", "geper-bridge-ready.tar"), "rb").read() == b"image-v1"
        assert open(os.path.join(current, "bundle", "clinvar.tsv.gz"), "rb").read() == b"clinvar rows"
        status = host.status()
        assert status["installed"]["kind"] == "security" and status["data"]["released_on"] == "2026-12-01"
        assert status["urgent_update_waiting"] is False

    def test_a_security_package_for_another_release_is_refused(self, tmp_path, signer, host_and_runner):
        host, _ = host_and_runner
        host.stage(str(_package(tmp_path, signer, "2026.12", number=1)))
        host.install("2026.12", confirm=True)
        host.stage(str(_package(tmp_path, signer, "2026.11-sec1", number=2, kind=up.KIND_SECURITY, base_version="2026.11")))
        with pytest.raises(up.UpdateError, match="not the installed release"):
            host.install("2026.11-sec1", confirm=True)


class TestRollback:
    def test_rollback_returns_to_the_release_before_and_only_one_step(self, tmp_path, signer, host_and_runner):
        host, runner = host_and_runner
        for number, version in ((1, "2026.11"), (2, "2026.12")):
            host.stage(str(_package(tmp_path, signer, version, number=number)))
            host.install(version, confirm=True)
        runner.calls.clear()
        assert host.rollback(confirm=True)["version"] == "2026.11"
        assert host.current()["version"] == "2026.11"
        assert [release for argv, release in runner.calls if argv[0] == "activate"] == ["2026.11"]
        with pytest.raises(up.UpdateError, match="no earlier release"):
            host.rollback(confirm=True)

    def test_after_a_rollback_the_rolled_away_release_is_not_reinstalled(self, tmp_path, signer, host_and_runner):
        host, _ = host_and_runner
        for number, version in ((1, "2026.11"), (2, "2026.12")):
            host.stage(str(_package(tmp_path, signer, version, number=number)))
            host.install(version, confirm=True)
        host.rollback(confirm=True)
        host.stage(str(_package(tmp_path, signer, "2026.12-again", number=2)))
        with pytest.raises(up.UpdateError, match="never installed again"):
            host.install("2026.12-again", confirm=True)

    def test_rollback_needs_confirm_and_a_quiet_time(self, tmp_path, signer, host_and_runner):
        host, runner = host_and_runner
        for number, version in ((1, "2026.11"), (2, "2026.12")):
            host.stage(str(_package(tmp_path, signer, version, number=number)))
            host.install(version, confirm=True)
        with pytest.raises(up.UpdateError, match="--confirm"):
            host.rollback(confirm=False)
        runner.fail.add("idle-check")
        with pytest.raises(up.UpdateError, match="analysis is running"):
            host.rollback(confirm=True)
        assert host.current()["version"] == "2026.12"


# ─────────────────────────────────────────────────────────────────── what the admin sees


class TestStatus:
    @pytest.mark.parametrize(
        ("data_date", "state"),
        [("2026-12-01", "current"), ("2026-11-10", "ageing"), ("2026-10-28", "too_old")],
    )
    def test_the_data_age_is_reported_against_the_offline_limit(self, tmp_path, signer, host_and_runner, data_date, state):
        host, _ = host_and_runner
        host.stage(str(_package(tmp_path, signer, "v1", number=1, data_date=data_date)))
        host.install("v1", confirm=True)
        report = host.status()
        assert report["data"]["state"] == state and report["data"]["max_age_days"] == 45
        assert json.loads(open(os.path.join(host.root, up.STATUS_NAME)).read())["data"]["state"] == state

    def test_the_limit_follows_the_offline_setting(self, tmp_path, root, signer):
        host = up.Host(str(root), run=Runner(), today=lambda: TODAY, environ={up.MAX_AGE_ENV: "20", up.IDLE_CHECK_ENV: "idle"})
        host.stage(str(_package(tmp_path, signer, "v1", number=1, data_date="2026-11-20")))
        host.install("v1", confirm=True)
        assert host.status()["data"]["state"] == "too_old"

    def test_the_admin_version_page_reads_exactly_what_status_writes(self, tmp_path, signer, host_and_runner):
        # `GET /admin/system/update-status` (clinical/update_status.py) parses the status.json this tool writes. Both shapes are checked here,
        # with real installs, so a change to either side that the other does not follow fails this test instead of showing "unreadable".
        from clinical import update_status as page

        host, _ = host_and_runner
        status_file = os.path.join(host.root, up.STATUS_NAME)
        assert page.read_update_status({page.STATUS_FILE_ENV: status_file})["state"] == "not_checked_yet"
        host.status()
        empty = page.read_update_status({page.STATUS_FILE_ENV: status_file})
        assert empty["state"] == "ok" and empty["installed"] is None
        host.stage(str(_package(tmp_path, signer, "2026.12", number=1)))
        host.install("2026.12", confirm=True)
        host.stage(str(_package(tmp_path, signer, "2026.12-sec1", number=2, kind=up.KIND_SECURITY, base_version="2026.12", urgent=True)))
        written = host.status()
        shown = page.read_update_status({page.STATUS_FILE_ENV: status_file})
        assert shown == {"state": "ok", **written}
        assert shown["installed"]["version"] == "2026.12" and shown["urgent_update_waiting"] is True

    def test_status_with_nothing_installed(self, root):
        report = up.Host(str(root), today=lambda: TODAY, environ={}).status()
        assert report["installed"] is None and report["data"]["state"] == "unknown"
        assert "Installed: nothing yet" in up.format_status(report)

    def test_the_command_line_status(self, tmp_path, root, signer, capsys):
        host = up.Host(str(root), run=Runner(), environ={})
        host.stage(str(_package(tmp_path, signer, "2026.12", number=1, urgent=True)))
        assert up.main(["status", "--root", str(root)]) == 0
        assert "Waiting to install: URGENT 2026.12 (full)" in capsys.readouterr().out

    def test_the_command_line_reports_a_refusal_without_a_traceback(self, tmp_path, root, signer, capsys):
        out = _package(tmp_path, signer, "2026.12", number=1)
        (out / "payload" / "images" / "geper-bridge-ready.tar").write_bytes(b"changed")
        assert up.main(["verify", "--root", str(root), str(out)]) == 2
        assert "refused:" in capsys.readouterr().err


def test_the_signature_is_over_a_domain_separated_message(tmp_path, signer, root):
    """A signature over the bare manifest (as another GEPER signer might make) is not accepted as an update signature."""
    out = _package(tmp_path, signer, "2026.12", number=1)
    manifest = json.loads((out / up.MANIFEST_NAME).read_text())
    bare = signer.sign(up._canonical(manifest))
    (out / up.SIGNATURE_NAME).write_text(
        json.dumps({"key_id": signer.key_id, "algorithm": "Ed25519", "signature": base64.b64encode(bare).decode()})
    )
    with pytest.raises(up.UpdateError, match="does not verify"):
        up.verify_package(str(out), up.load_registry(str(root)))


# ─────────────────────────────────────────────────────────────────── the staff portal travels with the backend


class TestTheStaffPortalTravelsWithTheBackend:
    def test_a_full_package_without_a_staff_portal_is_refused(self, tmp_path):
        payload = _payload(tmp_path / "payload")
        import shutil

        shutil.rmtree(payload / "staff-portal")
        with pytest.raises(up.UpdateError, match="the staff portal"):
            up.build_package(str(payload), str(tmp_path / "out"), version="v1", release_number=1, kind=up.KIND_FULL)

    def test_a_staff_portal_needs_a_pin_to_build(self, tmp_path):
        payload = _payload(tmp_path / "payload")
        with pytest.raises(up.UpdateError, match="--staff-portal-pin"):
            up.build_package(str(payload), str(tmp_path / "out"), version="v1", release_number=1, kind=up.KIND_FULL)

    def test_a_portal_that_is_not_the_pinned_one_is_refused(self, tmp_path):
        payload = _payload(tmp_path / "payload")
        other = tmp_path / "other-portal"
        digest = _portal(other, "v1.0.0", script=b"something else")
        pin = _pin(tmp_path / "pin", "v1.0.0", digest)
        with pytest.raises(up.UpdateError, match="does not match the checksum GEPER pins"):
            up.build_package(str(payload), str(tmp_path / "out"), version="v1", release_number=1, kind=up.KIND_FULL, staff_portal_pin=str(pin))
        pin = _pin(tmp_path / "pin2", "v2.0.0", digest)
        with pytest.raises(up.UpdateError, match="GEPER pins v2.0.0"):
            up.build_package(str(payload), str(tmp_path / "out"), version="v1", release_number=1, kind=up.KIND_FULL, staff_portal_pin=str(pin))

    def test_the_signed_manifest_names_the_portal(self, tmp_path, root, signer):
        package = up.verify_package(str(_package(tmp_path, signer, "2026.12", number=1)), up.load_registry(str(root)))
        portal = package.manifest["staff_portal"]
        assert portal["version"] == "v1.0.0"
        assert portal["tree_sha256"] == up.staff_portal_digest(os.path.join(package.path, "payload", "staff-portal"))

    def test_a_manifest_that_names_another_portal_than_it_carries_is_refused(self, tmp_path, root, signer):
        out = _package(tmp_path, signer, "2026.12", number=1)
        manifest = json.loads((out / up.MANIFEST_NAME).read_text())
        manifest["staff_portal"]["tree_sha256"] = "0" * 64
        (out / up.MANIFEST_NAME).write_text(json.dumps(manifest))
        up.sign_package(str(out), signer)  # even with a valid signature over the edited manifest
        with pytest.raises(up.UpdateError, match="do not match the portal version the package names"):
            up.verify_package(str(out), up.load_registry(str(root)))

    def test_a_changed_portal_file_is_refused(self, tmp_path, root, signer):
        out = _package(tmp_path, signer, "2026.12", number=1)
        (out / "payload" / "staff-portal" / "assets" / "app.js").write_bytes(b"console.log('tampered')")
        with pytest.raises(up.UpdateError, match="does not match its signed checksum"):
            up.verify_package(str(out), up.load_registry(str(root)))

    def test_a_security_package_keeps_the_full_releases_portal(self, tmp_path, signer, host_and_runner):
        host, _ = host_and_runner
        host.stage(str(_package(tmp_path, signer, "2026.12", number=1)))
        host.install("2026.12", confirm=True)
        host.stage(str(_package(tmp_path, signer, "2026.12-sec1", number=2, kind=up.KIND_SECURITY, base_version="2026.12")))
        host.install("2026.12-sec1", confirm=True)
        portal = os.path.join(host.root, "current", "payload", "staff-portal")
        assert open(os.path.join(portal, "assets", "app.js"), "rb").read() == b"console.log('portal')"
        status = host.status()
        assert status["installed"]["staff_portal_version"] == "v1.0.0"
        assert "Staff portal: v1.0.0" in up.format_status(status)

    def test_a_security_package_may_carry_a_portal_fix(self, tmp_path, signer, host_and_runner):
        host, _ = host_and_runner
        host.stage(str(_package(tmp_path, signer, "2026.12", number=1)))
        host.install("2026.12", confirm=True)
        host.stage(
            str(_package(tmp_path, signer, "2026.12-sec1", number=2, kind=up.KIND_SECURITY, base_version="2026.12", portal="v1.0.1"))
        )
        host.install("2026.12-sec1", confirm=True)
        portal = os.path.join(host.root, "current", "payload", "staff-portal")
        assert not os.path.islink(portal)
        assert json.loads(open(os.path.join(portal, up.STAFF_PORTAL_INFO)).read())["version"] == "v1.0.1"
        assert host.status()["installed"]["staff_portal_version"] == "v1.0.1"
        # the data and models still come from the full release
        assert os.path.islink(os.path.join(host.root, "current", "payload", "bundle"))

    def test_the_command_line_build_checks_the_pin(self, tmp_path):
        payload = _payload(tmp_path / "payload")
        tool = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(up.__file__))), "shared", "update_package.py")
        base = [sys.executable, "-I", tool, "build", "--payload", str(payload), "--version", "v1", "--release-number", "1", "--kind", "full"]
        done = subprocess.run([*base, "--out", str(tmp_path / "a"), "--staff-portal-pin", _pin_for(payload, tmp_path)], capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        wrong = _pin(tmp_path / "wrong", "v1.0.0", "f" * 64)
        done = subprocess.run([*base, "--out", str(tmp_path / "b"), "--staff-portal-pin", str(wrong)], capture_output=True, text=True)
        assert done.returncode != 0 and "does not match the checksum GEPER pins" in done.stderr
        assert not (tmp_path / "b").exists()
