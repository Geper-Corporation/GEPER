"""
HOSPITAL NETWORK ONLY (migration 0051, clinical/staff_network.py, docs/HOSPITAL_NETWORK.md).

Part A (no database): the pin is ON in production and nothing but the two conftests turns it off; the setup-networks setting is
validated like CLINICAL_TRUSTED_PROXIES (start-up refusal and /readyz); the pure decision.

Part B (the REAL app over a REAL scratch database, gate ON via the `staff_network_gate` marker, clients connecting from real
addresses): allowed vs outside, the pre-check before any credential, organisation isolation, the setup networks only while a list is
empty, the not-configured code, the Administrator routes (step-up, validation, anti-lockout, audit, isolation), X-Forwarded-For from an
untrusted peer, `/auth/staff-network`, and the patient portal untouched.
"""

# ruff: noqa: F811  (the repo idiom: fixtures are imported by name and requested by parameter)
from __future__ import annotations

import itertools
import pathlib
import re
import subprocess
import sys
import uuid

import pytest

from clinical import staff_network as sn

ROOT = pathlib.Path(__file__).resolve().parents[2]
ENV = sn.SETUP_NETWORKS_ENV
OUTSIDE_BODY = sn.refusal_body(sn.OUTSIDE)
NOT_CONFIGURED_BODY = sn.refusal_body(sn.NOT_CONFIGURED)


# ── A1. the pin ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_the_production_default_is_on_and_no_environment_variable_reads_it():
    source = (ROOT / "clinical" / "staff_network.py").read_text(encoding="utf-8")
    assert re.search(r"^STAFF_NETWORK_GATE_ENFORCED = True$", source, re.M)
    # the only environment variable the module reads is the setup-networks setting, never the pin
    reads = re.findall(r"environ\.get\(\s*([A-Za-z_\"']+)", source) + re.findall(r"\benv\.get\(\s*([A-Za-z_\"']+)", source)
    assert reads and set(reads) <= {"SETUP_NETWORKS_ENV"}, reads
    assert "getenv" not in source


def test_only_the_two_conftests_switch_the_pin():
    writers = set()
    pattern = re.compile(r"setattr\([^)]*STAFF_NETWORK_GATE_ENFORCED|STAFF_NETWORK_GATE_ENFORCED\s*=(?!=)")
    for path in ROOT.rglob("*.py"):
        if any(part in {".git", "node_modules", ".venv", "venv"} for part in path.parts):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        if pattern.search(code):
            writers.add(path.relative_to(ROOT).as_posix())
    writers.discard("clinical/tests/test_staff_network_gate.py")
    assert writers == {"clinical/staff_network.py", "clinical/tests/conftest.py", "geper/api/tests/conftest.py"}, writers


# ── A2. configuration ────────────────────────────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("bad", ["10.0.0.0/33", "*", "0.0.0.0/0", "::/0", "nonsense", "10.0.0.0/8, 0.0.0.0/0"])
def test_an_invalid_setup_value_is_a_named_problem(bad):
    found = sn.configuration_problems({ENV: bad})
    assert found and all(p.startswith(ENV) for p in found), found
    with pytest.raises(sn.StaffNetworkConfigError) as caught:
        sn.require_valid_configuration({ENV: bad})
    assert ENV in str(caught.value) and "Refusing to start" in str(caught.value)


@pytest.mark.parametrize("good", ["", "10.20.30.0/24", "127.0.0.1/32, 192.0.2.10", "2001:db8::/48"])
def test_a_valid_or_empty_setup_value_is_accepted(good):
    assert sn.configuration_problems({ENV: good}) == []
    sn.require_valid_configuration({ENV: good})


def _import_app(value):
    return subprocess.run(
        [sys.executable, "-I", "-c", "import sys; sys.path.insert(0, %r); import clinical.app" % str(ROOT)],
        env={"PATH": "/usr/bin:/bin", ENV: value, "PYTHONDONTWRITEBYTECODE": "1"},
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_the_service_refuses_to_start_on_an_invalid_setup_value():
    done = _import_app("0.0.0.0/0")
    assert done.returncode != 0
    assert "StaffNetworkConfigError" in done.stderr and ENV in done.stderr, done.stderr[-600:]
    assert _import_app("10.20.30.0/24").returncode == 0


def test_readyz_fails_by_name_on_an_invalid_setup_value(monkeypatch):
    from fastapi.testclient import TestClient

    from clinical.app import app

    monkeypatch.delenv("CLINICAL_TRUSTED_PROXIES", raising=False)
    monkeypatch.setenv(ENV, "10.0.0.0/33")
    response = TestClient(app).get("/readyz")
    assert response.status_code == 503
    assert response.json()["reason"] == "staff_setup_networks_invalid", response.json()


def test_the_compose_file_and_env_example_carry_the_setting():
    import yaml

    compose = yaml.safe_load((ROOT / "docker-compose.clinical.yml").read_text(encoding="utf-8"))
    for name, service in compose["services"].items():
        environment = service.get("environment") or {}
        if name == "clinical-api":
            assert environment[ENV] == "${CLINICAL_STAFF_SETUP_NETWORKS:-}"
        else:
            assert ENV not in environment, name
    example = (ROOT / ".env.clinical.example").read_text(encoding="utf-8")
    assert f"# {ENV}=" in example


# ── A3. the decision ─────────────────────────────────────────────────────────────────────────────────────────────────────────────


def test_the_organisations_own_list_is_the_whole_answer_when_it_is_not_empty(monkeypatch):
    monkeypatch.setenv(ENV, "10.99.0.0/16")
    assert sn.decide("10.20.1.5", ["10.20.0.0/16"]) is None
    assert sn.decide("10.99.0.5", ["10.20.0.0/16"]) == sn.OUTSIDE  # the setup networks no longer count
    assert sn.decide(None, ["10.20.0.0/16"]) == sn.OUTSIDE
    assert sn.decide("testclient", ["10.20.0.0/16"]) == sn.OUTSIDE  # not an address: inside no network


def test_an_empty_list_falls_back_to_the_setup_networks_and_otherwise_to_not_configured(monkeypatch):
    monkeypatch.setenv(ENV, "10.99.0.0/16")
    assert sn.decide("10.99.3.4", []) is None
    assert sn.decide("10.98.3.4", []) == sn.OUTSIDE
    monkeypatch.setenv(ENV, "")
    assert sn.decide("10.99.3.4", []) == sn.NOT_CONFIGURED


def test_the_precheck(monkeypatch):
    monkeypatch.setenv(ENV, "")
    assert sn.precheck("10.1.1.1", known=True, any_configured=True) is None
    assert sn.precheck("10.1.1.1", known=False, any_configured=True) == sn.OUTSIDE
    assert sn.precheck("10.1.1.1", known=False, any_configured=False) == sn.NOT_CONFIGURED
    monkeypatch.setenv(ENV, "10.1.0.0/16")
    assert sn.precheck("10.1.1.1", known=False, any_configured=False) is None
    assert sn.precheck("10.2.1.1", known=False, any_configured=False) == sn.OUTSIDE


def test_range_normalisation():
    assert sn.normalise_range("10.20.1.7/16") == "10.20.0.0/16"
    assert sn.normalise_range(" 192.0.2.10 ") == "192.0.2.10/32"
    for bad in ("10.0.0.0/33", "0.0.0.0/0", "*", "", "x" * 80, 42, None):
        with pytest.raises(ValueError):
            sn.normalise_range(bad)


def test_the_login_gate_is_armed_only_inside_its_block(monkeypatch):
    monkeypatch.setattr(sn, "STAFF_NETWORK_GATE_ENFORCED", True)
    assert not sn.armed()
    with sn.login_gate("10.1.1.1"):
        assert sn.armed() and sn.gated_address() == "10.1.1.1"
    assert not sn.armed() and sn.gated_address() is None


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

OUTSIDER = "203.0.113.77"
_nets = itertools.count(1)


def _fresh_net():
    """A /24 no other test in this module uses: (cidr, an address inside it)."""
    n = next(_nets)
    return f"10.70.{n}.0/24", f"10.70.{n}.20"


def _add_range(env, hospital, cidr, label="Ward"):
    env.execute(
        "INSERT INTO staff_network_ranges (org_id, cidr, label, added_by, added_at) VALUES (%s, %s, %s, %s, now())",
        (hospital.org, cidr, label, hospital.admin),
    )


def _range_id(env, hospital, cidr):
    return env.scalar(
        "SELECT range_id FROM staff_network_ranges WHERE org_id = %s AND cidr = %s::cidr AND removed_at IS NULL",
        (hospital.org, cidr),
    )


def _session_client(make_client, ip, session):
    client = make_client(ip)
    client.cookies.set(COOKIE, str(session.token or session.session_id))
    return client


@pytest.fixture()
def no_setup_networks(monkeypatch):
    monkeypatch.delenv(ENV, raising=False)


@pytest.mark.staff_network_gate
@pytest.mark.password_policy
@pytest.mark.mandatory_mfa
class TestTheGate:
    def test_inside_is_allowed_and_outside_is_refused_on_every_staff_route(self, env, make_client, no_setup_networks):
        hospital = Hospital(env)
        cidr, inside = _fresh_net()
        _add_range(env, hospital, cidr)
        client = logged_in(env, make_client, hospital.admin_email, hospital.admin_secret, ip=inside)
        assert client.get("/auth/me").status_code == 200
        assert client.get("/auth/me/roles").status_code == 200

        # the same session from outside
        outside = _session_client(make_client, OUTSIDER, hospital.session)
        for path in ("/auth/me", "/auth/me/roles", "/admin/network-ranges"):
            r = outside.get(path)
            assert r.status_code == 403 and r.json() == OUTSIDE_BODY, (path, r.text)
        assert env.audit(hospital.org, "staff_network_refused"), "a per-request refusal is audited"

        # an anonymous caller from outside still gets the one 401, not the network answer
        assert make_client(OUTSIDER).get("/auth/me").status_code == 401

    def test_the_precheck_refuses_an_unknown_address_before_any_credential(self, env, make_client, no_setup_networks):
        hospital = Hospital(env)
        cidr, _inside = _fresh_net()
        _add_range(env, hospital, cidr)
        since = env.last_log()
        wrong = login(env, make_client(OUTSIDER), hospital.admin_email, hospital.admin_secret, password="Not-the-password-123!")
        unknown = login(env, make_client(OUTSIDER), f"nobody-{uuid.uuid4().hex[:6]}@hospital.test", None)
        right = login(env, make_client(OUTSIDER), hospital.admin_email, hospital.admin_secret)
        assert {(r.status_code, r.content) for r in (wrong, unknown, right)} == {(403, wrong.content)}
        assert wrong.json() == OUTSIDE_BODY and not wrong.cookies.get(COOKIE)
        # nothing about the credentials was looked at: no failed-login row, no counter
        assert env.rows("SELECT 1 FROM audit_log WHERE action = 'login_failed' AND log_id > %s", (since,)) == []
        assert env.scalar("SELECT failed_login_attempts FROM users WHERE user_id = %s", (hospital.admin,)) in (0, None)

    def test_organisations_are_isolated(self, env, make_client, no_setup_networks):
        a, b = Hospital(env), Hospital(env)
        cidr_a, inside_a = _fresh_net()
        cidr_b, inside_b = _fresh_net()
        _add_range(env, a, cidr_a)
        _add_range(env, b, cidr_b)
        since = env.last_log()
        # B's administrator from A's network passes the pre-check (the address is known) but B's own list refuses, after the password
        client = make_client(inside_a)
        r = login(env, client, b.admin_email, b.admin_secret)
        assert r.status_code == 403 and r.json() == OUTSIDE_BODY and not client.cookies.get(COOKIE)
        failed = env.rows(
            "SELECT details->>'reason' FROM audit_log WHERE action = 'login_failed' AND org_id = %s AND log_id > %s", (b.org, since)
        )
        assert failed == [(sn.OUTSIDE,)]
        assert login(env, make_client(inside_b), b.admin_email, b.admin_secret).status_code == 204
        # and an existing B session from A's network is refused
        assert _session_client(make_client, inside_a, b.session).get("/auth/me").json() == OUTSIDE_BODY

    def test_setup_networks_apply_only_while_the_list_is_empty(self, env, make_client, monkeypatch):
        hospital = Hospital(env)
        monkeypatch.setenv(ENV, "10.99.0.0/24")
        client = logged_in(env, make_client, hospital.admin_email, hospital.admin_secret, ip="10.99.0.5")
        assert client.get("/auth/me").status_code == 200
        assert client.get("/admin/network-ranges").json()["setup_networks_in_use"] is True
        cidr, _inside = _fresh_net()
        _add_range(env, hospital, cidr)
        assert client.get("/auth/me").json() == OUTSIDE_BODY
        r = login(env, make_client("10.99.0.5"), hospital.admin_email, hospital.admin_secret)
        assert r.status_code == 403 and r.json() == OUTSIDE_BODY

    def test_not_configured(self, env, make_client, no_setup_networks):
        hospital = Hospital(env)
        env.execute("DELETE FROM staff_network_ranges")
        assert make_client("10.1.2.3").get("/auth/staff-network").json() == {"allowed": False}
        r = login(env, make_client("10.1.2.3"), hospital.admin_email, hospital.admin_secret)
        assert r.status_code == 403 and r.json() == NOT_CONFIGURED_BODY
        assert _session_client(make_client, "10.1.2.3", hospital.session).get("/auth/me").json() == NOT_CONFIGURED_BODY

    def test_staff_network_status_answers_yes_and_no(self, env, make_client, no_setup_networks):
        hospital = Hospital(env)
        cidr, inside = _fresh_net()
        _add_range(env, hospital, cidr)
        yes = make_client(inside).get("/auth/staff-network")
        no = make_client(OUTSIDER).get("/auth/staff-network")
        assert (yes.status_code, yes.json()) == (200, {"allowed": True})
        assert (no.status_code, no.json()) == (200, {"allowed": False})
        # One boolean with no secret in it: like the other public pre-sign-in answers it carries no Cache-Control (the header census pins that)
        assert "cache-control" not in yes.headers

    def test_forwarded_for_is_believed_only_from_a_trusted_proxy(self, env, make_client, monkeypatch, no_setup_networks):
        hospital = Hospital(env)
        cidr, inside = _fresh_net()
        _add_range(env, hospital, cidr)
        forged = make_client(OUTSIDER)
        forged.headers["X-Forwarded-For"] = inside
        assert forged.get("/auth/staff-network").json() == {"allowed": False}
        assert login(env, forged, hospital.admin_email, hospital.admin_secret).status_code == 403

        monkeypatch.setenv("CLINICAL_TRUSTED_PROXIES", "172.30.0.5")
        proxied = make_client("172.30.0.5")
        proxied.headers["X-Forwarded-For"] = inside
        assert login(env, proxied, hospital.admin_email, hospital.admin_secret).status_code == 204
        proxied.headers["X-Forwarded-For"] = OUTSIDER
        assert proxied.get("/auth/me").json() == OUTSIDE_BODY

    def test_the_patient_portal_is_not_gated(self, env, make_client, no_setup_networks):
        r = make_client(OUTSIDER).post(
            "/portal/login", json={"email": "nobody@mail.test", "org_id": str(uuid.uuid4()), "password": "Whatever-123456!"}
        )
        assert r.status_code != 403, r.text
        assert sn.OUTSIDE not in r.text and sn.NOT_CONFIGURED not in r.text
        assert make_client(OUTSIDER).get("/healthz").status_code == 200


@pytest.mark.staff_network_gate
@pytest.mark.password_policy
@pytest.mark.mandatory_mfa
class TestTheAdministratorRoutes:
    def _admin(self, env, make_client):
        hospital = Hospital(env)
        cidr, inside = _fresh_net()
        _add_range(env, hospital, cidr)
        client = logged_in(env, make_client, hospital.admin_email, hospital.admin_secret, ip=inside)
        return hospital, client, cidr, inside

    def _code(self, env, hospital):
        return step_up(env, hospital.admin, hospital.admin_secret)

    def test_list_add_and_remove(self, env, make_client, no_setup_networks):
        hospital, client, own, _inside = self._admin(env, make_client)
        listing = client.get("/admin/network-ranges").json()
        assert [r["cidr"] for r in listing["ranges"]] == [own]
        assert listing["your_address_allowed"] is True and listing["setup_networks_in_use"] is False

        extra, _ = _fresh_net()
        r = client.post("/admin/network-ranges", json={"cidr": extra, "label": "Radiology", "totp_code": self._code(env, hospital)})
        assert r.status_code == 201, r.text
        assert sorted(x["cidr"] for x in r.json()["ranges"]) == sorted([own, extra])
        assert env.audit(hospital.org, "staff_network_range_added")

        dup = client.post("/admin/network-ranges", json={"cidr": extra, "label": "Again", "totp_code": self._code(env, hospital)})
        assert dup.status_code == 409 and dup.json()["code"] == sn.DUPLICATE_RANGE

        range_id = _range_id(env, hospital, extra)
        r = client.post(f"/admin/network-ranges/{range_id}/remove", json={"totp_code": self._code(env, hospital)})
        assert r.status_code == 200, r.text
        assert [x["cidr"] for x in r.json()["ranges"]] == [own]
        assert env.audit(hospital.org, "staff_network_range_removed")
        assert env.scalar("SELECT removed_at IS NOT NULL FROM staff_network_ranges WHERE range_id = %s", (range_id,))

    def test_a_change_without_a_fresh_code_is_refused(self, env, make_client, no_setup_networks):
        hospital, client, _own, _ = self._admin(env, make_client)
        extra, _ = _fresh_net()
        r = client.post("/admin/network-ranges", json={"cidr": extra, "label": "Ward"})
        assert r.status_code == 403
        assert _range_id(env, hospital, extra) is None

    @pytest.mark.parametrize("cidr", ["10.0.0.0/33", "0.0.0.0/0", "*", "ward", ""])
    def test_an_invalid_range_is_refused(self, env, make_client, no_setup_networks, cidr):
        hospital, client, _own, _ = self._admin(env, make_client)
        r = client.post("/admin/network-ranges", json={"cidr": cidr, "label": "Ward", "totp_code": self._code(env, hospital)})
        assert r.status_code == 400 and r.json()["code"] == sn.INVALID_RANGE, r.text

    def test_an_invalid_label_is_refused(self, env, make_client, no_setup_networks):
        hospital, client, _own, _ = self._admin(env, make_client)
        extra, _ = _fresh_net()
        for label in ("", "   ", "x" * 201):
            r = client.post("/admin/network-ranges", json={"cidr": extra, "label": label, "totp_code": self._code(env, hospital)})
            assert r.status_code == 400 and r.json()["code"] == sn.LABEL_INVALID, r.text

    def test_anti_lockout_on_remove(self, env, make_client, no_setup_networks):
        hospital, client, own, _ = self._admin(env, make_client)
        r = client.post(f"/admin/network-ranges/{_range_id(env, hospital, own)}/remove", json={"totp_code": self._code(env, hospital)})
        assert r.status_code == 409 and r.json()["code"] == sn.LOCKOUT
        assert _range_id(env, hospital, own) is not None

    def test_anti_lockout_on_the_first_range(self, env, make_client, monkeypatch):
        hospital = Hospital(env)
        monkeypatch.setenv(ENV, "10.98.0.0/24")
        client = logged_in(env, make_client, hospital.admin_email, hospital.admin_secret, ip="10.98.0.7")
        elsewhere, _ = _fresh_net()
        r = client.post("/admin/network-ranges", json={"cidr": elsewhere, "label": "Ward", "totp_code": self._code(env, hospital)})
        assert r.status_code == 409 and r.json()["code"] == sn.LOCKOUT
        r = client.post("/admin/network-ranges", json={"cidr": "10.98.0.0/25", "label": "IT", "totp_code": self._code(env, hospital)})
        assert r.status_code == 201, r.text
        assert r.json()["setup_networks_in_use"] is False and r.json()["your_address_allowed"] is True

    def test_another_organisations_range_is_not_found(self, env, make_client, no_setup_networks):
        hospital, client, _own, _ = self._admin(env, make_client)
        other = Hospital(env)
        theirs, _ = _fresh_net()
        _add_range(env, other, theirs)
        r = client.post(
            f"/admin/network-ranges/{_range_id(env, other, theirs)}/remove", json={"totp_code": self._code(env, hospital)}
        )
        assert r.status_code == 404
        assert _range_id(env, other, theirs) is not None
        assert theirs not in [x["cidr"] for x in client.get("/admin/network-ranges").json()["ranges"]]

    def test_only_an_administrator_may_read_or_change_the_list(self, env, make_client, no_setup_networks):
        hospital, _client, own, inside = self._admin(env, make_client)
        _u, email, secret, _session = hospital.staff("Orderer")
        orderer = logged_in(env, make_client, email, secret, ip=inside)
        assert orderer.get("/admin/network-ranges").status_code == 403
        r = orderer.post(f"/admin/network-ranges/{_range_id(env, hospital, own)}/remove", json={"totp_code": "123456"})
        assert r.status_code == 403
        assert _range_id(env, hospital, own) is not None
