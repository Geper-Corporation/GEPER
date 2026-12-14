"""
HOSPITAL COMPUTERS ONLY (migration 0054, clinical/staff_computers.py, docs/HOSPITAL_NETWORK.md).

Part A (no database): the pin is ON in production and only the conftests and the journey demo server turn it off; the pure decision; the
registration code and key helpers; the sign-in arming.

Part B (the REAL app over a REAL scratch database, gate ON via the `staff_computer_gate` marker): set-up (only an Administrator until a
computer is registered), registering the Administrator's own computer, a one-time code for another computer (single use, expiry), sign-in
and every request refused from an unregistered browser (a session cookie copied to a phone), withdrawal and anti-lockout, organisation
isolation, the Administrator routes' step-up and validation, and `/auth/computer`.
"""

# ruff: noqa: F811  (the repo idiom: fixtures are imported by name and requested by parameter)
from __future__ import annotations

import pathlib
import re

import pytest

from clinical import staff_computers as sc

ROOT = pathlib.Path(__file__).resolve().parents[2]
NOT_REGISTERED_BODY = sc.refusal_body(sc.NOT_REGISTERED)
NOT_SET_UP_BODY = sc.refusal_body(sc.NOT_SET_UP)


# ── A. no database ───────────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_the_production_default_is_on_and_no_environment_variable_reads_it():
    source = (ROOT / "clinical" / "staff_computers.py").read_text(encoding="utf-8")
    assert re.search(r"^STAFF_COMPUTER_GATE_ENFORCED = True$", source, re.M)
    assert "import os" not in source and "os.environ" not in source and "getenv" not in source


def test_only_the_conftests_and_the_demo_server_switch_the_pin():
    writers = set()
    pattern = re.compile(r"setattr\([^)]*STAFF_COMPUTER_GATE_ENFORCED|STAFF_COMPUTER_GATE_ENFORCED\s*=(?!=)")
    for path in ROOT.rglob("*.py"):
        if any(part in {".git", "node_modules", ".venv", "venv"} for part in path.parts):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        if pattern.search(code):
            writers.add(path.relative_to(ROOT).as_posix())
    writers.discard("clinical/tests/test_staff_computer_gate.py")
    assert writers == {
        "clinical/staff_computers.py",
        "clinical/tests/conftest.py",
        "geper/api/tests/conftest.py",
        "clinical/tests/demo_patient_journey_server.py",
    }, writers


def test_the_decision():
    assert sc.decide(key_matches=True, any_registered=True, is_administrator=False) is None
    assert sc.decide(key_matches=False, any_registered=True, is_administrator=True) == sc.NOT_REGISTERED
    assert sc.decide(key_matches=False, any_registered=False, is_administrator=True) is None
    assert sc.decide(key_matches=False, any_registered=False, is_administrator=False) == sc.NOT_SET_UP


def test_codes_and_keys():
    code = sc.new_code()
    assert re.fullmatch(r"[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}", code)
    assert sc.normalise_code(code.lower().replace("-", " ")) == code
    for bad in ("", "ABCD", "ABCD-EFGH-IJK0", "x" * 100, None, 42):  # 0 is not in the alphabet
        assert sc.normalise_code(bad) is None
    key = sc.new_key()
    assert len(sc.key_hash(key)) == 32 and sc.key_hash(key) != sc.key_hash(sc.new_key())
    assert sc.key_hash(None) is None and sc.key_hash("") is None and sc.key_hash("k" * 300) is None
    assert sc.clean_name("  Lab bench 2 ") == "Lab bench 2"
    assert sc.clean_name("") is None and sc.clean_name("x" * 201) is None and sc.clean_name(7) is None


def test_the_login_gate_is_armed_only_inside_its_block(monkeypatch):
    monkeypatch.setattr(sc, "STAFF_COMPUTER_GATE_ENFORCED", True)
    assert not sc.armed()
    with sc.login_gate("k1"):
        assert sc.armed() and sc.gated_key() == "k1"
    with sc.login_gate(None):
        assert sc.armed() and sc.gated_key() is None
    assert not sc.armed()


# ── B. the real app ──────────────────────────────────────────────────────────────────────────────────────────────────────────────

from clinical.tests.onb_http_support import (  # noqa: E402,F401  (fixtures)
    COOKIE,
    Hospital,
    app_env,
    env,
    login,
    logged_in,
    make_client,
    step_up,
)


def _code(env, hospital):
    return step_up(env, hospital.admin, hospital.admin_secret)


def _register_this(env, client, hospital, name="Administrator desk"):
    r = client.post("/admin/computers/this", json={"name": name, "totp_code": _code(env, hospital)})
    assert r.status_code == 201, r.text
    assert client.cookies.get(sc.COOKIE)
    return r.json()


def _issue(env, client, hospital, name="Lab bench 2"):
    r = client.post("/admin/computers", json={"name": name, "totp_code": _code(env, hospital)})
    assert r.status_code == 201, r.text
    return r.json()


def _with_key(make_client, client):
    """A new browser holding the same computer key as `client` (and no session)."""
    other = make_client()
    other.cookies.set(sc.COOKIE, client.cookies.get(sc.COOKIE))
    return other


def _set_up(env, make_client):
    """An organisation whose Administrator has registered their own computer: (hospital, admin client)."""
    hospital = Hospital(env)
    admin = logged_in(env, make_client, hospital.admin_email, hospital.admin_secret)
    _register_this(env, admin, hospital)
    return hospital, admin


@pytest.mark.staff_computer_gate
@pytest.mark.password_policy
@pytest.mark.mandatory_mfa
class TestTheGate:
    def test_set_up_lets_only_an_administrator_in(self, env, make_client):
        hospital = Hospital(env)
        admin = logged_in(env, make_client, hospital.admin_email, hospital.admin_secret)
        assert admin.get("/auth/me").status_code == 200
        listing = admin.get("/admin/computers").json()
        assert listing == {"computers": [], "set_up": False, "this_computer_id": None}
        _u, email, secret, _s = hospital.staff("Orderer")
        orderer = make_client()
        assert login(env, orderer, email, secret).status_code == 204  # sign-in reads no roles
        r = orderer.get("/auth/me")
        assert r.status_code == 403 and r.json() == NOT_SET_UP_BODY
        assert env.audit(hospital.org, "staff_computer_refused")

    def test_registering_the_administrators_computer_turns_the_rule_on(self, env, make_client):
        hospital, admin = _set_up(env, make_client)
        listing = admin.get("/admin/computers").json()
        assert listing["set_up"] is True and listing["computers"][0]["state"] == "registered"
        assert listing["this_computer_id"] == listing["computers"][0]["computer_id"]
        assert env.audit(hospital.org, "staff_computer_registered")
        assert admin.get("/auth/me").status_code == 200
        # the key is stored only as its hash
        key = admin.cookies.get(sc.COOKIE)
        assert env.scalar("SELECT key_hash FROM staff_computers WHERE org_id = %s", (hospital.org,)) == sc.key_hash(key)
        # a second registration of the same browser is refused
        again = admin.post("/admin/computers/this", json={"name": "Twice", "totp_code": _code(env, hospital)})
        assert again.status_code == 409 and again.json()["code"] == sc.ALREADY_REGISTERED

    def test_an_unregistered_browser_cannot_sign_in(self, env, make_client):
        hospital, _admin = _set_up(env, make_client)
        _u, email, secret, _s = hospital.staff("Orderer")
        since = env.last_log()
        phone = make_client()
        r = login(env, phone, email, secret)
        assert r.status_code == 403 and r.json() == NOT_REGISTERED_BODY
        assert not phone.cookies.get(COOKIE)
        failed = env.rows(
            "SELECT details->>'reason' FROM audit_log WHERE action = 'login_failed' AND org_id = %s AND log_id > %s", (hospital.org, since)
        )
        assert failed == [(sc.NOT_REGISTERED,)]
        # the Administrator too, from another browser
        assert login(env, make_client(), hospital.admin_email, hospital.admin_secret).json() == NOT_REGISTERED_BODY

    def test_a_session_copied_to_a_phone_is_refused(self, env, make_client):
        hospital, admin = _set_up(env, make_client)
        phone = make_client()
        phone.cookies.set(COOKIE, admin.cookies.get(COOKIE))
        r = phone.get("/auth/me")
        assert r.status_code == 403 and r.json() == NOT_REGISTERED_BODY
        assert admin.get("/auth/me").status_code == 200
        assert env.audit(hospital.org, "staff_computer_refused")

    def test_a_code_registers_another_computer_once(self, env, make_client):
        hospital, admin = _set_up(env, make_client)
        issued = _issue(env, admin, hospital)
        assert re.fullmatch(r"[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}", issued["code"])
        waiting = [c for c in issued["computers"] if c["computer_id"] == issued["computer_id"]][0]
        assert waiting["state"] == "waiting" and waiting["code_expires_at"]
        assert env.audit(hospital.org, "staff_computer_added")

        bench = make_client()
        assert bench.get("/auth/computer").json() == {"required": True, "registered": False}
        r = bench.post("/auth/computer/register", json={"code": issued["code"].lower()})
        assert r.status_code == 200 and r.json() == {"name": "Lab bench 2"}
        assert bench.cookies.get(sc.COOKIE)
        assert bench.get("/auth/computer").json() == {"required": True, "registered": True}

        _u, email, secret, _s = hospital.staff("Lab technician")
        assert login(env, bench, email, secret).status_code == 204
        assert bench.get("/auth/me").status_code == 200

        reused = make_client().post("/auth/computer/register", json={"code": issued["code"]})
        assert reused.status_code == 400 and reused.json()["code"] == sc.INVALID_CODE
        assert not env.scalar("SELECT code_hash IS NOT NULL FROM staff_computers WHERE computer_id = %s", (issued["computer_id"],))

    def test_an_expired_or_wrong_code_is_refused(self, env, make_client):
        hospital, admin = _set_up(env, make_client)
        issued = _issue(env, admin, hospital)
        env.execute("UPDATE staff_computers SET code_expires_at = now() - interval '1 minute' WHERE computer_id = %s", (issued["computer_id"],))
        for code in (issued["code"], "AAAA-BBBB-CCCC", "nonsense"):
            r = make_client().post("/auth/computer/register", json={"code": code})
            assert r.status_code == 400 and r.json() == sc.refusal_body(sc.INVALID_CODE), code
        states = {c["computer_id"]: c["state"] for c in admin.get("/admin/computers").json()["computers"]}
        assert states[issued["computer_id"]] == "code_expired"

    def test_withdrawing_a_computer_stops_it_at_once_and_not_your_own(self, env, make_client):
        hospital, admin = _set_up(env, make_client)
        issued = _issue(env, admin, hospital)
        bench = make_client()
        bench.post("/auth/computer/register", json={"code": issued["code"]})
        _u, email, secret, _s = hospital.staff("Orderer")
        assert login(env, bench, email, secret).status_code == 204

        own = admin.get("/admin/computers").json()["this_computer_id"]
        r = admin.post(f"/admin/computers/{own}/remove", json={"totp_code": _code(env, hospital)})
        assert r.status_code == 409 and r.json()["code"] == sc.LOCKOUT

        r = admin.post(f"/admin/computers/{issued['computer_id']}/remove", json={"totp_code": _code(env, hospital)})
        assert r.status_code == 200, r.text
        assert [c["computer_id"] for c in r.json()["computers"]] == [own]
        assert env.audit(hospital.org, "staff_computer_removed")
        assert bench.get("/auth/me").json() == NOT_REGISTERED_BODY
        assert env.scalar("SELECT removed_at IS NOT NULL FROM staff_computers WHERE computer_id = %s", (issued["computer_id"],))

    def test_organisations_are_isolated(self, env, make_client):
        a, admin_a = _set_up(env, make_client)
        b, admin_b = _set_up(env, make_client)
        # A's computer is not B's
        borrowed = _with_key(make_client, admin_a)
        assert login(env, borrowed, b.admin_email, b.admin_secret).json() == NOT_REGISTERED_BODY
        listing_b = admin_b.get("/admin/computers").json()
        assert len(listing_b["computers"]) == 1
        a_id = admin_a.get("/admin/computers").json()["this_computer_id"]
        r = admin_b.post(f"/admin/computers/{a_id}/remove", json={"totp_code": _code(env, b)})
        assert r.status_code == 404
        # and A's own key works for A from another browser
        assert login(env, _with_key(make_client, admin_a), a.admin_email, a.admin_secret).status_code == 204

    def test_changes_need_a_fresh_code_a_name_and_an_administrator(self, env, make_client):
        hospital, admin = _set_up(env, make_client)
        assert admin.post("/admin/computers", json={"name": "Ward 3"}).status_code == 403
        for name in ("", "   ", "x" * 201):
            r = admin.post("/admin/computers", json={"name": name, "totp_code": _code(env, hospital)})
            assert r.status_code == 400 and r.json()["code"] == sc.INVALID_NAME, name
        assert env.scalar("SELECT count(*) FROM staff_computers WHERE org_id = %s", (hospital.org,)) == 1

        issued = _issue(env, admin, hospital)
        bench = make_client()
        bench.post("/auth/computer/register", json={"code": issued["code"]})
        _u, email, secret, _s = hospital.staff("Orderer")
        assert login(env, bench, email, secret).status_code == 204
        assert bench.get("/admin/computers").status_code == 403
        assert bench.post("/admin/computers", json={"name": "Mine", "totp_code": "123456"}).status_code == 403


def test_without_the_gate_the_sign_in_page_is_told_it_is_not_required(make_client):
    assert make_client().get("/auth/computer").json() == {"required": False, "registered": True}
