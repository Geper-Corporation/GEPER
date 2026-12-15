"""
Recovery for "registered hospital computers only" (migration 0058): `python -m clinical.maintenance reset-computers --org UUID --administrator EMAIL [--yes]`.

When every registered computer has lost its key cookie, nobody can reach sign-in, an Administrator included, and the in-app withdrawal needs a signed-in
Administrator. The operator's command withdraws every registered computer and waiting code of ONE organisation in the name of one of its active
Administrators, writes one audit row, and leaves the organisation in set-up, where only an Administrator can sign in. These tests run it against the
real app and a real scratch PostgreSQL: a dry run writes nothing, a mistyped organisation or a non-Administrator is refused, another organisation is
untouched, and after the reset the Administrator signs in from a new browser while other staff still cannot.
"""

from __future__ import annotations

import uuid

import pytest

from clinical import maintenance
from clinical import staff_computers as sc
from clinical.tests.onb_http_support import DSN, Hospital, env, login, logged_in, make_client, app_env  # noqa: F401  (fixtures)
from clinical.tests.test_staff_computer_gate import NOT_REGISTERED_BODY, NOT_SET_UP_BODY, _issue, _set_up

# ruff: noqa: F811


@pytest.fixture()
def owner_dsn(monkeypatch):
    monkeypatch.setenv(maintenance.DSN_ENV, DSN)
    return DSN


def _run(capsys, *argv):
    code = maintenance.main(["reset-computers", *argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _active(env, org):
    return env.scalar("SELECT count(*) FROM staff_computers WHERE org_id = %s AND removed_at IS NULL", (org,))


@pytest.mark.staff_computer_gate
@pytest.mark.password_policy
@pytest.mark.mandatory_mfa
class TestResetComputers:
    def test_reset_lets_the_administrator_back_in_from_a_new_browser(self, env, make_client, owner_dsn, capsys):
        hospital, admin = _set_up(env, make_client)
        _issue(env, admin, hospital)  # a waiting code too
        assert _active(env, hospital.org) == 2
        # every registered computer lost its cookie: the Administrator is refused from a new browser
        assert login(env, make_client(), hospital.admin_email, hospital.admin_secret).json() == NOT_REGISTERED_BODY

        code, out, err = _run(capsys, "--org", str(hospital.org), "--administrator", hospital.admin_email.upper(), "--yes")
        assert code == 0, err
        assert "withdrew 1 registered computer(s) and 1 waiting code(s)" in out
        assert _active(env, hospital.org) == 0
        assert env.scalar("SELECT count(*) FROM staff_computers WHERE org_id = %s AND removed_by = %s", (hospital.org, hospital.admin)) == 2
        rows = env.rows(
            "SELECT user_id, actor_role, resource_id, details FROM audit_log WHERE org_id = %s AND action = %s", (hospital.org, maintenance.RESET_ACTION)
        )
        assert len(rows) == 1
        user_id, actor_role, resource_id, details = rows[0]
        assert user_id == hospital.admin and actor_role == "Operator" and resource_id == str(hospital.org)
        assert details == {"registered_withdrawn": 1, "waiting_withdrawn": 1, "via": maintenance.RESET_VIA}

        fresh = logged_in(env, make_client, hospital.admin_email, hospital.admin_secret)
        assert fresh.get("/auth/me").status_code == 200
        assert fresh.get("/admin/computers").json()["set_up"] is False
        # other staff still cannot work until a computer is registered again
        _u, email, secret, _s = hospital.staff("Orderer")
        orderer = make_client()
        assert login(env, orderer, email, secret).status_code == 204
        assert orderer.get("/auth/me").json() == NOT_SET_UP_BODY
        # the old key is withdrawn too (the Administrator's old session still works, as set-up lets an Administrator in)
        assert env.scalar(
            "SELECT count(*) FROM staff_computers WHERE org_id = %s AND key_hash = %s AND removed_at IS NULL", (hospital.org, sc.key_hash(admin.cookies.get(sc.COOKIE)))
        ) == 0

    def test_dry_run_writes_nothing(self, env, make_client, owner_dsn, capsys):
        hospital, _admin = _set_up(env, make_client)
        code, out, _err = _run(capsys, "--org", str(hospital.org), "--administrator", hospital.admin_email)
        assert code == 0 and "DRY RUN" in out and "1 registered computer(s)" in out
        assert _active(env, hospital.org) == 1
        assert not env.audit(hospital.org, maintenance.RESET_ACTION)

    def test_refusals_change_nothing(self, env, make_client, owner_dsn, capsys):
        hospital, _admin = _set_up(env, make_client)
        other, _other_admin = _set_up(env, make_client)
        _u, orderer_email, _secret, _s = hospital.staff("Orderer")
        for argv in (
            ("--org", str(uuid.uuid4()), "--administrator", hospital.admin_email, "--yes"),  # no such organisation
            ("--org", str(hospital.org), "--administrator", orderer_email, "--yes"),  # not an Administrator
            ("--org", str(hospital.org), "--administrator", other.admin_email, "--yes"),  # another organisation's Administrator
            ("--org", str(hospital.org), "--yes"),  # nobody named
        ):
            code, out, err = _run(capsys, *argv)
            assert code == 2 and ("REFUSED" in err or "needs --org" in err), (argv, out, err)
        assert _active(env, hospital.org) == 1 and _active(env, other.org) == 1
        assert not env.audit(hospital.org, maintenance.RESET_ACTION)

    def test_only_the_named_organisation_is_reset(self, env, make_client, owner_dsn, capsys):
        hospital, _admin = _set_up(env, make_client)
        other, other_admin = _set_up(env, make_client)
        assert _run(capsys, "--org", str(hospital.org), "--administrator", hospital.admin_email, "--yes")[0] == 0
        assert _active(env, hospital.org) == 0 and _active(env, other.org) == 1
        assert other_admin.get("/auth/me").status_code == 200
        assert login(env, make_client(), other.admin_email, other.admin_secret).json() == NOT_REGISTERED_BODY


def test_without_a_dsn_it_refuses(monkeypatch, capsys):
    monkeypatch.delenv(maintenance.DSN_ENV, raising=False)
    assert maintenance.main(["reset-computers", "--org", str(uuid.uuid4()), "--administrator", "a@example.org"]) == 2
    assert sc.COOKIE  # the module under test is importable alongside the gate
