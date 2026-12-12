"""BE-015: database credentials are read from mounted files by the service and are not copied into the process environment.

Proven by running the REAL entrypoint and a child process, not by reading the script.
"""

import os
import pathlib
import re
import subprocess
import sys

import pytest

from clinical import db_transport, secret_files, tenancy

CLINICAL = pathlib.Path(__file__).resolve().parents[1]
ENTRYPOINT = CLINICAL / "docker-entrypoint.sh"
PW = "Zq9-distinctive-password-7731"
DSN = f"postgresql://clinical_web:{PW}@db.internal:5432/clinical?sslmode=verify-full"


def _file(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text)
    path.chmod(0o600)
    return str(path)


class TestReader:
    def test_a_file_is_read_and_trailing_newlines_are_stripped(self, tmp_path):
        assert secret_files.read("X", {"X_FILE": _file(tmp_path, "a", "value\n\n")}) == "value"

    def test_the_plain_variable_still_works_and_nothing_set_is_none(self):
        assert secret_files.read("X", {"X": "plain"}) == "plain" and secret_files.read("X", {}) is None

    @pytest.mark.parametrize("make", ["both", "missing", "empty", "big", "binary"])
    def test_every_bad_configuration_is_refused_without_printing_the_content(self, tmp_path, make):
        good = _file(tmp_path, "g", PW)
        env = {
            "both": {"X": "a", "X_FILE": good},
            "missing": {"X_FILE": str(tmp_path / "nope")},
            "empty": {"X_FILE": _file(tmp_path, "e", "\n")},
            "big": {"X_FILE": _file(tmp_path, "b", PW * 5000)},
            "binary": {"X_FILE": _file(tmp_path, "c", "")},
        }[make]
        if make == "binary":
            pathlib.Path(env["X_FILE"]).write_bytes(b"\xff\xfe\x00" + PW.encode())
        with pytest.raises(secret_files.SecretFileError) as raised:
            secret_files.read("X", env)
        assert PW not in str(raised.value) and "X" in str(raised.value)


class TestTheServiceReadsTheFile:
    def test_dsn_for_reads_the_mounted_file(self, tmp_path, monkeypatch):
        monkeypatch.delenv("CLINICAL_WEB_DSN", raising=False)
        monkeypatch.delenv("CLINICAL_TENANT_MODE", raising=False)
        monkeypatch.setenv("CLINICAL_WEB_DSN_FILE", _file(tmp_path, "d", DSN + "\n"))
        assert tenancy.dsn_for("web") == DSN

    def test_a_dsn_that_is_only_in_a_file_is_still_checked_for_encrypted_transport(self, tmp_path):
        weak = DSN.replace("?sslmode=verify-full", "")
        env = {"CLINICAL_WEB_DSN_FILE": _file(tmp_path, "d", weak)}
        problems = db_transport.configuration_problems(env, variables=("CLINICAL_WEB_DSN",))
        assert problems and PW not in " ".join(problems)
        assert not db_transport.configuration_problems({"CLINICAL_WEB_DSN_FILE": _file(tmp_path, "ok", DSN)}, variables=("CLINICAL_WEB_DSN",))


class TestTheEntrypointDoesNotPutTheCredentialInTheEnvironment:
    def _run(self, tmp_path, extra_env, command):
        env = {"PATH": os.environ["PATH"], "PYTHONPATH": str(CLINICAL.parent), **extra_env}
        return subprocess.run(["sh", str(ENTRYPOINT), *command], env=env, capture_output=True, text=True, timeout=60, cwd=str(CLINICAL.parent))

    def test_the_child_environment_holds_the_path_but_never_the_password(self, tmp_path):
        done = self._run(tmp_path, {"CLINICAL_WEB_DSN_FILE": _file(tmp_path, "d", DSN)}, ["env"])
        assert done.returncode == 0
        assert PW not in done.stdout and "CLINICAL_WEB_DSN=" not in done.stdout and "CLINICAL_WEB_DSN_FILE=" in done.stdout

    def test_and_the_service_code_in_that_child_still_gets_the_dsn(self, tmp_path):
        code = "from clinical import tenancy; print(tenancy.dsn_for('web') == %r)" % DSN
        done = self._run(tmp_path, {"CLINICAL_WEB_DSN_FILE": _file(tmp_path, "d", DSN), "CLINICAL_TENANT_MODE": "bound"}, [sys.executable, "-c", code])
        assert done.returncode == 0 and done.stdout.strip() == "True", done.stderr[-400:]

    def test_every_service_read_dsn_is_kept_out_of_the_environment(self, tmp_path):
        names = ["CLINICAL_DSN", "CLINICAL_WEB_DSN", "CLINICAL_AUTH_DSN", "CLINICAL_WORKER_DSN", "CLINICAL_PLATFORM_DSN", "CLINICAL_FIRST_ADMIN_PASSWORD"]
        done = self._run(tmp_path, {f"{n}_FILE": _file(tmp_path, n, PW + n) for n in names}, ["env"])
        assert done.returncode == 0 and PW not in done.stdout

    def test_the_entrypoint_still_refuses_both_set_and_a_bad_file(self, tmp_path):
        assert self._run(tmp_path, {"CLINICAL_WEB_DSN": "x", "CLINICAL_WEB_DSN_FILE": _file(tmp_path, "d", DSN)}, ["true"]).returncode == 64
        assert self._run(tmp_path, {"CLINICAL_WEB_DSN_FILE": str(tmp_path / "missing")}, ["true"]).returncode == 66
        assert self._run(tmp_path, {"CLINICAL_WEB_DSN_FILE": _file(tmp_path, "e", "\n")}, ["true"]).returncode == 66

    def test_what_is_still_copied_is_only_for_one_shot_operator_commands(self, tmp_path):
        done = self._run(tmp_path, {"CLINICAL_BOOTSTRAP_DSN_FILE": _file(tmp_path, "b", "adminvalue")}, ["env"])
        assert "CLINICAL_BOOTSTRAP_DSN=adminvalue" in done.stdout  # documented as not moved


class TestNoServiceCodeReadsThoseNamesFromTheEnvironmentDirectly:
    def test_the_list_is_a_subset_of_the_files_the_entrypoint_knows(self):
        text = ENTRYPOINT.read_text()
        known = set(re.search(r'SECRET_VARIABLES="\n(.*?)"', text, re.S).group(1).split())
        service = set(re.search(r'FILE_READ_BY_SERVICE="\n(.*?)"', text, re.S).group(1).split())
        assert service and service <= known

    def test_no_runtime_module_reads_a_service_dsn_straight_from_os_environ(self):
        names = ("CLINICAL_DSN", "CLINICAL_WEB_DSN", "CLINICAL_AUTH_DSN", "CLINICAL_WORKER_DSN", "CLINICAL_PLATFORM_DSN")
        pattern = re.compile(r"os\.(environ\.get|getenv|environ\[)\(?\s*[\"'](%s)[\"']" % "|".join(names))
        offenders = [p.name for p in CLINICAL.glob("*.py") if pattern.search(p.read_text(encoding="utf-8"))]
        # audit_payload_exposure_report is an operator CLI whose --dsn default reads CLINICAL_DSN; it is not a service and is listed so the exception is visible.
        assert sorted(offenders) == ["audit_payload_exposure_report.py"], offenders
