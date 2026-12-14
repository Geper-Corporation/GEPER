"""
The admin version page: `GET /admin/system/update-status` (founder decision, 2026-12-12). It shows an Administrator the last offline update status
the hospital's update tool wrote (`status.json`, shared/update_package.py): the installed version, whether rollback is possible, the data age and
what is waiting to install. Read-only, Administrator only, audited; the file path comes from the deployment (`GEPER_UPDATE_STATUS_FILE`), never
from the request. The parser is tested without a database first, then the route over the REAL app and a REAL scratch PostgreSQL.

That the parser reads what the update tool actually writes is proved in shared/tests/test_update_package.py (it needs `cryptography`, which the
shared job installs and this one does not).
"""

from __future__ import annotations

import json

import pytest

from clinical import update_status as us
from clinical.tests import onb_http_support as _support

# the scratch-database and real-app fixtures, shared with the other administration route tests
app_env = _support.app_env
env = _support.env
make_client = _support.make_client
Hospital = _support.Hospital
logged_in = _support.logged_in

URL = "/admin/system/update-status"
ROLES = ("Orderer", "Lab technician", "Interpreter", "Approver", "Auditor", "Legal and Privacy")

STATUS = {
    "installed": {
        "version": "2026.12.1",
        "release_number": 3,
        "kind": "full",
        "base_version": None,
        "installed_at": "2026-12-12T10:00:00Z",
        "staff_portal_version": "v1.0.0",
    },
    "rollback_available": True,
    "data": {"released_on": "2026-12-01", "age_days": 11, "max_age_days": 45, "state": "current"},
    "waiting_to_install": [{"version": "2026.12.2", "kind": "security", "urgent": True, "notes": "fixes a library issue"}],
    "urgent_update_waiting": True,
    "checked_at": "2026-12-12T11:00:00Z",
}


def _write(tmp_path, content) -> str:
    path = tmp_path / "status.json"
    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
    return str(path)


# ---------------------------------------------------------------------------------------------------------------------------------------------------------------
# The parser, without a database


class TestTheParser:
    def test_not_set_is_not_configured(self):
        assert us.read_update_status({}) == us.empty_status("not_configured")
        assert us.read_update_status({us.STATUS_FILE_ENV: "  "})["state"] == "not_configured"

    def test_a_path_with_no_file_yet_is_not_checked_yet(self, tmp_path):
        assert us.read_update_status({us.STATUS_FILE_ENV: str(tmp_path / "status.json")}) == us.empty_status("not_checked_yet")

    def test_the_tools_status_is_copied_field_by_field(self, tmp_path):
        got = us.read_update_status({us.STATUS_FILE_ENV: _write(tmp_path, STATUS)})
        assert got == {"state": "ok", **STATUS}

    def test_nothing_installed_yet_is_ok_with_no_installed_release(self, tmp_path):
        status = {**STATUS, "installed": None, "rollback_available": False}
        status["data"] = {"released_on": None, "age_days": None, "max_age_days": 45, "state": "unknown"}
        got = us.read_update_status({us.STATUS_FILE_ENV: _write(tmp_path, status)})
        assert got["state"] == "ok" and got["installed"] is None and got["data"]["state"] == "unknown"

    def test_extra_fields_in_the_file_are_not_passed_on(self, tmp_path):
        status = json.loads(json.dumps(STATUS))
        status["secret"] = "x"
        status["installed"]["path"] = "/srv/geper-updates/releases/2026.12.1"
        status["waiting_to_install"][0]["signed_by"] = "key-1"
        got = us.read_update_status({us.STATUS_FILE_ENV: _write(tmp_path, status)})
        assert got == {"state": "ok", **STATUS}

    @pytest.mark.parametrize(
        "content",
        [
            "not json",
            "[]",
            json.dumps({**STATUS, "data": None}),
            json.dumps({**STATUS, "rollback_available": "yes"}),
            json.dumps({**STATUS, "installed": {**STATUS["installed"], "kind": "other"}}),
            json.dumps({**STATUS, "installed": {**STATUS["installed"], "release_number": True}}),
            json.dumps({**STATUS, "data": {**STATUS["data"], "state": "fine"}}),
            json.dumps({**STATUS, "waiting_to_install": "none"}),
            json.dumps({**STATUS, "waiting_to_install": [{"version": "x", "kind": "full", "urgent": 1, "notes": ""}]}),
            json.dumps({**STATUS, "checked_at": None}),
        ],
    )
    def test_a_damaged_file_is_unreadable_and_shows_nothing_of_it(self, tmp_path, content):
        assert us.read_update_status({us.STATUS_FILE_ENV: _write(tmp_path, content)}) == us.empty_status("unreadable")

    def test_a_file_far_larger_than_a_status_is_unreadable(self, tmp_path):
        assert us.read_update_status({us.STATUS_FILE_ENV: _write(tmp_path, " " * (us.MAX_STATUS_BYTES + 1))})["state"] == "unreadable"

    def test_a_directory_at_the_path_is_not_checked_yet(self, tmp_path):
        assert us.read_update_status({us.STATUS_FILE_ENV: str(tmp_path)})["state"] == "not_checked_yet"

    def test_long_notes_and_long_lists_are_cut(self, tmp_path):
        item = {"version": "v", "kind": "full", "urgent": False, "notes": "n" * (us.MAX_NOTES_CHARS + 50)}
        got = us.read_update_status({us.STATUS_FILE_ENV: _write(tmp_path, {**STATUS, "waiting_to_install": [item] * (us.MAX_WAITING + 5)})})
        assert len(got["waiting_to_install"]) == us.MAX_WAITING
        assert len(got["waiting_to_install"][0]["notes"]) == us.MAX_NOTES_CHARS


# ---------------------------------------------------------------------------------------------------------------------------------------------------------------
# The route, over the real app



@pytest.fixture()
def hospital(env):
    return Hospital(env)


@pytest.fixture()
def admin(env, hospital, make_client):
    return logged_in(env, make_client, hospital.admin_email, hospital.admin_secret)


@pytest.mark.password_policy
@pytest.mark.mandatory_mfa
class TestTheRoute:
    def test_not_set_up_answers_not_configured(self, admin, monkeypatch):
        monkeypatch.delenv(us.STATUS_FILE_ENV, raising=False)
        r = admin.get(URL)
        assert r.status_code == 200, r.text
        assert r.json() == us.empty_status("not_configured")

    def test_the_administrator_sees_the_last_status(self, admin, monkeypatch, tmp_path):
        monkeypatch.setenv(us.STATUS_FILE_ENV, _write(tmp_path, STATUS))
        r = admin.get(URL)
        assert r.status_code == 200, r.text
        assert r.json() == {"state": "ok", **STATUS}

    def test_a_damaged_file_is_a_200_unreadable_not_a_500(self, admin, monkeypatch, tmp_path):
        monkeypatch.setenv(us.STATUS_FILE_ENV, _write(tmp_path, "{"))
        r = admin.get(URL)
        assert r.status_code == 200, r.text
        assert r.json()["state"] == "unreadable"

    def test_the_read_is_audited_under_the_callers_organisation(self, env, hospital, admin):
        since = env.last_log()
        assert admin.get(URL).status_code == 200
        rows = env.audit(hospital.org, "system_update_status_read", since)
        assert len(rows) == 1 and rows[0][1] == hospital.admin and rows[0][3] == "success", rows

    def test_it_needs_a_session(self, make_client):
        assert make_client().get(URL).status_code == 401

    @pytest.mark.parametrize("role", ROLES)
    def test_every_other_role_is_refused_and_sees_nothing(self, env, hospital, make_client, monkeypatch, tmp_path, role):
        monkeypatch.setenv(us.STATUS_FILE_ENV, _write(tmp_path, STATUS))
        _u, email, secret, _s = hospital.staff(role)
        client = logged_in(env, make_client, email, secret)
        since = env.last_log()
        r = client.get(URL)
        assert r.status_code == 403
        assert "2026.12.1" not in r.text
        assert [row[3] for row in env.audit(hospital.org, "system_update_status_read", since)] == ["denied"]

    def test_it_takes_no_parameter_that_could_choose_the_file(self, admin, monkeypatch, tmp_path):
        monkeypatch.delenv(us.STATUS_FILE_ENV, raising=False)
        other = _write(tmp_path, STATUS)
        r = admin.get(URL, params={"path": other, "file": other})
        assert r.status_code == 200 and r.json()["state"] == "not_configured"
