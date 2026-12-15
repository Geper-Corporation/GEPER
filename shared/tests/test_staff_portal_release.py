"""
Tests for shared/staff_portal_release.py: the one hospital staff portal release GEPER serves at /staff/
(docs/STAFF_PORTAL_DEPLOYMENT.md). Nothing here touches the network: downloads are replaced by `--from-file` archives
and by checks on the address that would be used.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile

import pytest

from shared import staff_portal_release as spr
from shared import update_package as up

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
TOOL = os.path.join(REPO_ROOT, "shared", "staff_portal_release.py")


def _build(folder, version="v0.3.0", files=None):
    """A built portal folder with its portal-release.json, as the portal repository's release workflow makes it."""
    files = files or {"index.html": b"<!doctype html><title>Staff</title>", "assets/app.js": b"console.log('staff')"}
    for rel, content in files.items():
        path = folder / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    digest = spr.tree_digest(str(folder))
    (folder / spr.RELEASE_INFO_NAME).write_text(json.dumps({"format": spr.RELEASE_INFO_FORMAT, "version": version, "tree_sha256": digest}))
    return digest


def _archive(folder, out):
    with tarfile.open(out, "w:gz") as tar:
        tar.add(str(folder), arcname=".")
    return out


def _pin_text(version, digest, repository="Geper-Corporation/geper-hospital-portal"):
    return f"# comment\nrepository = {repository}\nrelease = {version} sha256:{digest}  # pinned\n"


@pytest.fixture
def release(tmp_path):
    build = tmp_path / "build"
    digest = _build(build)
    archive = _archive(build, tmp_path / spr.asset_name("v0.3.0"))
    pin_file = tmp_path / "PORTAL_RELEASE"
    pin_file.write_text(_pin_text("v0.3.0", digest))
    return build, archive, pin_file, digest


# ───────────────────────────────────────────────────────────── the digest


class TestTheDigest:
    def test_it_is_exactly_the_documented_definition(self, tmp_path):
        (tmp_path / "b").mkdir()
        (tmp_path / "b" / "z.js").write_bytes(b"z")
        (tmp_path / "a.html").write_bytes(b"a")
        (tmp_path / spr.RELEASE_INFO_NAME).write_text("{}")  # never part of the digest
        lines = b"".join(
            hashlib.sha256(content).hexdigest().encode() + b"  " + rel + b"\n" for rel, content in ((b"a.html", b"a"), (b"b/z.js", b"z"))
        )
        assert spr.tree_digest(str(tmp_path)) == hashlib.sha256(lines).hexdigest()

    def test_the_update_package_tool_computes_the_same_digest(self, tmp_path):
        _build(tmp_path, files={"index.html": b"i", "assets/a.js": b"a", "assets/deep/b.css": b"b", "Z.txt": b"z"})
        assert up.staff_portal_digest(str(tmp_path)) == spr.tree_digest(str(tmp_path))

    def test_a_link_is_refused(self, tmp_path):
        (tmp_path / "index.html").write_bytes(b"i")
        os.symlink("/etc/passwd", tmp_path / "passwd")
        with pytest.raises(spr.PortalReleaseError, match="is a link"):
            spr.tree_digest(str(tmp_path))

    def test_an_empty_folder_is_refused(self, tmp_path):
        with pytest.raises(spr.PortalReleaseError, match="holds no files"):
            spr.tree_digest(str(tmp_path))


# ───────────────────────────────────────────────────────────── the pin


class TestThePin:
    def test_a_pin_parses(self):
        pin = spr.parse_pin(_pin_text("v1.2.3", "a" * 64))
        assert pin == spr.Pin("Geper-Corporation/geper-hospital-portal", "v1.2.3", "a" * 64)
        assert pin.asset_name == "geper-hospital-portal-v1.2.3.tar.gz"

    @pytest.mark.parametrize(
        "release",
        ["v1.2.3", "1.2.3 sha256:" + "a" * 64, "v1.2.3 sha256:" + "A" * 64, "v1.2.3 sha256:abc", "v1.2.3 md5:" + "a" * 64, "latest"],
    )
    def test_a_malformed_release_is_refused(self, release):
        with pytest.raises(spr.PortalReleaseError):
            spr.parse_pin(f"repository = a/b\nrelease = {release}\n")

    def test_unpinned_is_refused_with_what_to_do(self):
        with pytest.raises(spr.PortalReleaseError, match="no staff portal release is pinned yet"):
            spr.parse_pin("repository = a/b\nrelease = unpinned\n")

    def test_an_unknown_or_repeated_key_is_refused(self):
        with pytest.raises(spr.PortalReleaseError):
            spr.parse_pin("repository = a/b\nrelease = unpinned\nmirror = x\n")
        with pytest.raises(spr.PortalReleaseError):
            spr.parse_pin(_pin_text("v1.0.0", "a" * 64) + "release = v2.0.0 sha256:" + "b" * 64 + "\n")

    def test_the_repositorys_own_pin_file_names_the_portal_repository(self):
        with open(spr.DEFAULT_PIN_PATH, encoding="utf-8") as handle:
            text = handle.read()
        assert "repository = Geper-Corporation/geper-hospital-portal" in text
        release_lines = [line for line in text.splitlines() if line.startswith("release")]
        assert len(release_lines) == 1  # moving to a new portal version is a change to this ONE line
        value = release_lines[0].split("=", 1)[1].strip()
        if value != spr.UNPINNED:
            spr.parse_pin(text)  # once pinned, it must be a valid pin

    def test_the_download_address_is_the_github_release_asset(self):
        pin = spr.parse_pin(_pin_text("v0.3.0", "a" * 64))
        assert spr.download_url(pin, {}) == (
            "https://github.com/Geper-Corporation/geper-hospital-portal/releases/download/v0.3.0/geper-hospital-portal-v0.3.0.tar.gz"
        )
        assert spr.download_url(pin, {spr.SOURCE_URL_ENV: "https://mirror.example.in/portal/"}) == (
            "https://mirror.example.in/portal/v0.3.0/geper-hospital-portal-v0.3.0.tar.gz"
        )
        with pytest.raises(spr.PortalReleaseError, match="https"):
            spr.download_url(pin, {spr.SOURCE_URL_ENV: "http://mirror.example.in"})


# ───────────────────────────────────────────────────────────── a private portal repository


class _Answer(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def geturl(self):
        return "https://objects.example.invalid/signed"


class TestPrivateRepository:
    """GEPER_STAFF_PORTAL_TOKEN: the release file comes through GitHub's API, and the token never follows the redirect."""

    def _fake(self, monkeypatch, archive_bytes, assets=None, status=None):
        seen = []

        def fake_urlopen(request, timeout=None):
            seen.append(request)
            if status is not None:
                raise spr.urllib.error.HTTPError(request.full_url, status, "refused", {}, None)
            if "/releases/tags/" in request.full_url:
                names = assets if assets is not None else [{"name": spr.asset_name("v0.3.0"), "id": 42}]
                return _Answer(json.dumps({"assets": names}).encode())
            return _Answer(archive_bytes)

        monkeypatch.setattr(spr, "_urlopen", fake_urlopen)
        return seen

    def test_the_release_comes_through_the_api_with_the_token_kept_off_redirects(self, tmp_path, release, monkeypatch):
        _, archive, pin_file, _ = release
        seen = self._fake(monkeypatch, archive.read_bytes())
        info = spr.fetch(spr.load_pin(str(pin_file)), str(tmp_path / "site"), environ={spr.TOKEN_ENV: "tok123"})
        assert info["version"] == "v0.3.0"
        assert [r.full_url for r in seen] == [
            "https://api.github.com/repos/Geper-Corporation/geper-hospital-portal/releases/tags/v0.3.0",
            "https://api.github.com/repos/Geper-Corporation/geper-hospital-portal/releases/assets/42",
        ]
        for request in seen:
            assert request.unredirected_hdrs["Authorization"] == "Bearer tok123"
            assert "Authorization" not in request.headers  # urllib copies these to the redirect; the token must not go there
        assert seen[1].get_header("Accept") == "application/octet-stream"

    def test_a_mirror_wins_over_the_token(self, tmp_path, release, monkeypatch):
        _, archive, pin_file, _ = release
        seen = self._fake(monkeypatch, archive.read_bytes())
        env = {spr.TOKEN_ENV: "tok123", spr.SOURCE_URL_ENV: "https://mirror.example.in/portal"}
        spr.fetch(spr.load_pin(str(pin_file)), str(tmp_path / "site"), environ=env)
        assert [r.full_url for r in seen] == ["https://mirror.example.in/portal/v0.3.0/" + spr.asset_name("v0.3.0")]
        assert "Authorization" not in seen[0].unredirected_hdrs

    def test_a_release_without_the_file_is_refused(self, tmp_path, release, monkeypatch):
        _, archive, pin_file, _ = release
        self._fake(monkeypatch, archive.read_bytes(), assets=[{"name": "other.tar.gz", "id": 7}])
        with pytest.raises(spr.PortalReleaseError, match="no file named"):
            spr.fetch(spr.load_pin(str(pin_file)), str(tmp_path / "site"), environ={spr.TOKEN_ENV: "tok123"})
        assert not (tmp_path / "site").exists()

    def test_a_refused_token_names_the_setting_but_never_the_token(self, tmp_path, release, monkeypatch):
        _, archive, pin_file, _ = release
        self._fake(monkeypatch, archive.read_bytes(), status=404)
        with pytest.raises(spr.PortalReleaseError) as caught:
            spr.fetch(spr.load_pin(str(pin_file)), str(tmp_path / "site"), environ={spr.TOKEN_ENV: "tok123"})
        assert "HTTP 404" in str(caught.value) and spr.TOKEN_ENV in str(caught.value) and "tok123" not in str(caught.value)

    def test_a_token_with_a_line_break_is_refused(self, tmp_path, release, monkeypatch):
        _, archive, pin_file, _ = release
        self._fake(monkeypatch, archive.read_bytes())
        with pytest.raises(spr.PortalReleaseError, match="no spaces"):
            spr.private_asset_url(spr.load_pin(str(pin_file)), "tok\n123")


# ───────────────────────────────────────────────────────────── fetch and verify


class TestFetchAndVerify:
    def test_the_pinned_release_is_unpacked_and_verifies(self, tmp_path, release):
        _, archive, pin_file, _ = release
        out = tmp_path / "site"
        info = spr.fetch(spr.load_pin(str(pin_file)), str(out), from_file=str(archive))
        assert info["version"] == "v0.3.0"
        assert (out / "index.html").read_bytes().startswith(b"<!doctype html>")
        assert spr.check_tree(str(out), spr.load_pin(str(pin_file)))["version"] == "v0.3.0"
        assert oct(os.stat(out).st_mode & 0o777) == "0o755" and oct(os.stat(out / "index.html").st_mode & 0o777) == "0o644"

    def test_an_existing_folder_is_kept_unless_replace_is_given(self, tmp_path, release):
        _, archive, pin_file, _ = release
        out = tmp_path / "site"
        out.mkdir()
        (out / "old.html").write_text("old")
        with pytest.raises(spr.PortalReleaseError, match="already exists"):
            spr.fetch(spr.load_pin(str(pin_file)), str(out), from_file=str(archive))
        spr.fetch(spr.load_pin(str(pin_file)), str(out), from_file=str(archive), replace=True)
        assert not (out / "old.html").exists() and (out / "index.html").exists()
        assert [n for n in os.listdir(tmp_path) if n.startswith(".staff-portal-")] == []  # no work folder left behind

    def test_a_release_whose_files_differ_from_the_pin_is_refused_and_nothing_is_written(self, tmp_path, release):
        build, _, pin_file, _ = release
        (build / "assets" / "app.js").write_bytes(b"console.log('changed')")
        digest = spr.tree_digest(str(build))
        (build / spr.RELEASE_INFO_NAME).write_text(json.dumps({"format": spr.RELEASE_INFO_FORMAT, "version": "v0.3.0", "tree_sha256": digest}))
        archive = _archive(build, tmp_path / "other.tar.gz")
        out = tmp_path / "site"
        with pytest.raises(spr.PortalReleaseError, match="does not match the checksum GEPER pins"):
            spr.fetch(spr.load_pin(str(pin_file)), str(out), from_file=str(archive))
        assert not out.exists()

    def test_another_version_is_refused(self, tmp_path, release):
        _, _, pin_file, _ = release
        build = tmp_path / "b2"
        _build(build, version="v0.4.0")
        archive = _archive(build, tmp_path / "v4.tar.gz")
        with pytest.raises(spr.PortalReleaseError, match="GEPER pins v0.3.0"):
            spr.fetch(spr.load_pin(str(pin_file)), str(tmp_path / "site"), from_file=str(archive))

    def test_a_file_changed_after_unpacking_fails_verify(self, tmp_path, release):
        _, archive, pin_file, _ = release
        out = tmp_path / "site"
        spr.fetch(spr.load_pin(str(pin_file)), str(out), from_file=str(archive))
        (out / "assets" / "extra.js").write_bytes(b"slipped in")
        with pytest.raises(spr.PortalReleaseError, match="do not match its own"):
            spr.check_tree(str(out), spr.load_pin(str(pin_file)))

    def test_a_folder_without_index_html_is_refused(self, tmp_path):
        _build(tmp_path, files={"app.js": b"a"})
        with pytest.raises(spr.PortalReleaseError, match="index.html"):
            spr.check_tree(str(tmp_path), None)

    def test_a_folder_without_its_release_file_is_refused(self, tmp_path):
        (tmp_path / "index.html").write_bytes(b"i")
        with pytest.raises(spr.PortalReleaseError, match="portal-release.json is missing"):
            spr.check_tree(str(tmp_path), None)


class TestHostileArchives:
    def _tar(self, path, entries):
        with tarfile.open(path, "w:gz") as tar:
            for info, data in entries:
                tar.addfile(info, io.BytesIO(data) if data is not None else None)
        return str(path)

    def _file(self, name, data=b"x"):
        info = tarfile.TarInfo(name)
        info.size = len(data)
        return info, data

    @pytest.mark.parametrize("name", ["../escape.html", "/etc/cron.d/x", "assets/../../escape", "a\\b"])
    def test_a_path_outside_the_folder_is_refused(self, tmp_path, name):
        archive = self._tar(tmp_path / "bad.tar.gz", [self._file("index.html"), self._file(name)])
        (tmp_path / "dest").mkdir()
        with pytest.raises(spr.PortalReleaseError, match="outside the portal folder"):
            spr.safe_extract(archive, str(tmp_path / "dest"))
        assert not (tmp_path / "escape.html").exists()

    @pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE, tarfile.FIFOTYPE])
    def test_links_and_special_files_are_refused(self, tmp_path, kind):
        info = tarfile.TarInfo("evil")
        info.type = kind
        info.linkname = "/etc/passwd"
        archive = self._tar(tmp_path / "bad.tar.gz", [self._file("index.html"), (info, None)])
        (tmp_path / "dest").mkdir()
        with pytest.raises(spr.PortalReleaseError, match="not a plain file or folder"):
            spr.safe_extract(archive, str(tmp_path / "dest"))

    def test_a_file_that_is_not_an_archive_is_refused(self, tmp_path):
        (tmp_path / "x.tar.gz").write_bytes(b"not a tar")
        (tmp_path / "dest").mkdir()
        with pytest.raises(spr.PortalReleaseError, match="not a readable"):
            spr.safe_extract(str(tmp_path / "x.tar.gz"), str(tmp_path / "dest"))


# ───────────────────────────────────────────────────────────── command line


class TestCommandLine:
    def _run(self, *args):
        return subprocess.run([sys.executable, "-I", TOOL, *args], capture_output=True, text=True)

    def test_fetch_then_verify(self, tmp_path, release):
        _, archive, pin_file, digest = release
        out = tmp_path / "site"
        done = self._run("--pin", str(pin_file), "fetch", "--out", str(out), "--from-file", str(archive))
        assert done.returncode == 0, done.stderr
        assert self._run("--pin", str(pin_file), "verify", str(out)).returncode == 0
        assert self._run("digest", str(out)).stdout.strip() == digest

    def test_a_refusal_is_one_line_and_exit_1(self, tmp_path, release):
        _, _, pin_file, _ = release
        done = self._run("--pin", str(pin_file), "verify", str(tmp_path / "missing"))
        assert done.returncode == 1 and "Traceback" not in done.stderr and done.stderr.startswith("staff portal:")

    def test_unpinned_refuses(self, tmp_path):
        pin_file = tmp_path / "pin"
        pin_file.write_text("repository = a/b\nrelease = unpinned\n")
        done = self._run("--pin", str(pin_file), "show")
        assert done.returncode == 1 and "no staff portal release is pinned yet" in done.stderr
