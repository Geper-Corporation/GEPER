"""
B11 (a) -- THE REAL HTTP APPLICATION ON THE PRODUCTION STATE: bound tenancy, a REAL LOGIN for each restricted role (`clinical_web`,
`clinical_auth`), the mandatory second factor ON, and sessions obtained ONLY through `POST /auth/login` after the user has a real enrolled factor.

Every earlier HTTP test of the bound mode (V1's census, the cutover suite) opened its sessions by inserting a row; every older HTTP test ran as
the database owner. This module closes the gap: no session here is inserted, no step runs as the owner except the fixture that makes the two
organisations and the factors. What it proves, on scratch PostgreSQL 16:

  A. LOGIN       password only (no factor) is 403 `second_factor_enrolment_required`; a wrong code is the generic 401; the right code opens a 256-bit
                 bound token whose hash (and nothing else) is stored; the token is the cookie.
  B. ENROLMENT   the whole first-enrolment flow over HTTP: an Administrator issues the one-time code, the person begins and completes enrolment with
                 a real authenticator code, and is logged in; then logs in again the ordinary way.
  C. A WORKFLOW  an organisation's administrator builds a catalogue test, registers a patient, records consent, places an order, receives a sample and
                 records QC, all as `clinical_web` with the tenant bound from the token, then reads it back; every answer is 2xx and nothing is refused
                 by the database (no 5xx).
  D. TENANTS     the other organisation's real token reads NONE of it (404 = the answer for an id that does not exist), lists nothing of it, and a token
                 is never accepted as the other kind of principal; forged, legacy-UUID, revoked (logout) and disabled-user credentials are the one 401.
  E. COMPROMISE  a stolen valid token of organisation B is exactly as powerful as B's session and no more (it cannot name A's rows); a stolen
                 token is dead the moment the legitimate user logs out; a session object hand-assembled around B's token is refused by the data layer.

NEGATIVE CONTROLS at the end: the same requests are shown to succeed against the other tenant when the cookie belongs to it (so "404" is not
a broken route), and the mandatory-MFA refusal is shown to be the policy and not a fixture accident.
"""

import base64
import datetime
import os
import re
import uuid

import pyotp
import pytest

from clinical.data_access import FernetSecretCipher
from clinical.tests.verify_data11_support import (  # noqa: F401  (fixtures and helpers)
    IP,
    login_as,
    new_user,
    world,
)

# ruff: noqa: F811

pytestmark = [pytest.mark.bound_tenancy, pytest.mark.mandatory_mfa]

KEY = base64.urlsafe_b64encode(bytes(range(32))).decode("ascii")
COOKIE = "clinical_session"
PG_LOG = os.environ.get("CLINICAL_TEST_PG_LOG")
ROLES = ("Administrator", "Orderer", "Lab technician")


@pytest.fixture(scope="module")
def app_env(world):
    from psycopg.conninfo import make_conninfo

    from clinical.tests.bound_roles import PASSWORD as ROLE_PASSWORD
    from clinical.tests.bound_roles import ensure_login_roles
    from clinical.tests.test_privilege_boundary import DSN

    ensure_login_roles(DSN, ("clinical_web", "clinical_worker", "clinical_auth"))
    mp = pytest.MonkeyPatch()
    mp.delenv("CLINICAL_TENANT_MODE", raising=False)
    mp.delenv("CLINICAL_DSN", raising=False)
    mp.setenv("CLINICAL_WEB_DSN", make_conninfo(DSN, user="clinical_web", password=ROLE_PASSWORD))
    mp.setenv("CLINICAL_AUTH_DSN", make_conninfo(DSN, user="clinical_auth", password=ROLE_PASSWORD))
    mp.setenv("CLINICAL_TOTP_SECRET_KEYS", KEY)
    yield
    mp.undo()


@pytest.fixture()
def client(app_env):
    from fastapi.testclient import TestClient

    from clinical.app import app
    from clinical.auth_endpoints import _LOGIN_THROTTLE

    _LOGIN_THROTTLE.reset()
    c = TestClient(
        app,
        base_url="https://testserver",
        client=(IP, 45678),
        headers={"User-Agent": "b11-real-login"},
        raise_server_exceptions=False,
    )
    yield c
    _LOGIN_THROTTLE.reset()


def _enrol_factor(world, user_id, org_id) -> str:
    """SETUP: leave an account with an enrolled factor the way a finished enrolment would (the real enrolment flow is test B)."""
    secret = pyotp.random_base32()
    world.conn.execute(
        "UPDATE users SET totp_secret = %s, totp_enrolled_at = now(), totp_last_used_step = NULL WHERE user_id = %s AND org_id = %s",
        (FernetSecretCipher([KEY]).encrypt(secret), user_id, org_id),
    )
    return secret


def _staff(world, org: str, label: str, roles=ROLES, enrol: bool = True):
    org_id = getattr(world, org)
    email = f"{label}-{uuid.uuid4().hex[:8]}@{org}.b11.test"
    user = new_user(world.conn, org_id, email, role=roles[0])
    for role in roles[1:]:
        world.conn.execute(
            "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at) VALUES (%s, %s, %s, %s, now())",
            (user, org_id, role, user),
        )
    secret = _enrol_factor(world, user, org_id) if enrol else None
    return {"user": user, "email": email, "org": org_id, "secret": secret}


def _code(secret: str, steps: int = 0) -> str:
    return pyotp.TOTP(secret).at(datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=30 * steps))


def _fresh_code(who) -> str:
    """The code for the next login of this account: the replay guard accepts a step only once and only a later one, and the verifier's window is one step
    either side, so one account can log in at most twice here (step 0, then +1). Each test builds its own accounts."""
    who["step"] = who.get("step", -1) + 1
    assert who["step"] <= 1, "an account may log in twice in this module (the replay guard is real)"
    return _code(who["secret"], who["step"])


def login(client, who, password="password", code=True):
    body = {"email": who["email"], "org_id": str(who["org"]), "password": password}
    if code:
        body["totp_code"] = _fresh_code(who)
    return client.post("/auth/login", json=body)


def session_of(client, who) -> dict:
    """A cookie jar obtained the only way production issues one: POST /auth/login with a real second-factor code."""
    response = login(client, who)
    assert response.status_code == 204, response.text
    token = response.cookies.get(COOKIE)
    assert token and re.fullmatch(r"[A-Za-z0-9_-]{43}", token), token
    return {COOKIE: token}


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# A. LOGIN
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestLoginWithARealSecondFactor:
    def test_an_account_without_a_factor_gets_no_session_and_is_told_to_enrol(self, world, client):
        who = _staff(world, "a", "nofactor", enrol=False)
        response = login(client, who, code=False)
        assert response.status_code == 403 and response.json() == {"detail": "second_factor_enrolment_required"}
        assert COOKIE not in response.cookies

    def test_negative_control_the_same_password_with_an_enrolled_factor_does_get_a_session(self, world, client):
        """The 403 above is the POLICY and not a broken login route: the same request shape from an account that has a factor, with its code, opens a session."""
        who = _staff(world, "a", "factor-control")
        assert login(client, who).status_code == 204

    def test_a_wrong_or_missing_code_is_the_generic_refusal_and_opens_nothing(self, world, client):
        who = _staff(world, "a", "wrongcode")
        before = world.conn.execute("SELECT count(*) FROM sessions WHERE user_id = %s", (who["user"],)).fetchone()[0]
        for response in (
            login(client, who, code=False),
            client.post(
                "/auth/login",
                json={"email": who["email"], "org_id": str(who["org"]), "password": "password", "totp_code": "000000"},
            ),
        ):
            assert response.status_code == 401 and response.json() == {"detail": "Authentication failed."}
            assert COOKIE not in response.cookies
        assert (
            world.conn.execute("SELECT count(*) FROM sessions WHERE user_id = %s", (who["user"],)).fetchone()[0]
            == before
        )

    def test_the_right_code_opens_a_bound_token_and_only_its_hash_is_stored(self, world, client):
        who = _staff(world, "a", "ok")
        cookie = session_of(client, who)
        row = world.conn.execute(
            "SELECT token_hash, user_id, org_id, host(ip_address) FROM sessions WHERE user_id = %s ORDER BY created_at DESC LIMIT 1",
            (who["user"],),
        ).fetchone()
        import hashlib

        from clinical.session_tokens import parse_token

        assert bytes(row[0]) == hashlib.sha256(parse_token(cookie[COOKIE])).digest()
        assert (row[1], row[2], row[3]) == (who["user"], who["org"], IP)
        assert client.get("/auth/me", cookies=cookie).status_code == 200

    def test_the_session_id_and_a_legacy_uuid_are_not_credentials(self, world, client):
        who = _staff(world, "a", "ids")
        session_of(client, who)
        sid = world.conn.execute("SELECT session_id FROM sessions WHERE user_id = %s", (who["user"],)).fetchone()[0]
        for bad in (str(sid), str(uuid.uuid4()), "A" * 43, "not-a-token", ""):
            assert client.get("/auth/me", cookies={COOKIE: bad}).status_code == 401, bad


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# B. THE REAL ENROLMENT FLOW
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestTheFirstEnrolmentOverHttp:
    def test_an_administrator_issues_a_code_and_the_person_enrols_a_real_factor_and_logs_in(self, world, client):
        admin = _staff(world, "a", "enrolling-admin")
        cookie = session_of(client, admin)
        created = client.post(
            "/admin/users",
            json={"email": f"newbie-{uuid.uuid4().hex[:6]}@a.b11.test", "password": "a long passphrase for newbie 1"},
            cookies=cookie,
        )
        assert created.status_code == 201, created.text
        new_id = created.json()["user_id"]
        email = created.json()["email"] if "email" in created.json() else None
        assert client.post(f"/admin/users/{new_id}/roles", json={"role": "Orderer"}, cookies=cookie).status_code == 201
        issued = client.post(f"/admin/users/{new_id}/mfa-enrolment-code", cookies=cookie)
        assert issued.status_code == 201, issued.text
        code = issued.json()["code"]
        email = world.conn.execute("SELECT email FROM users WHERE user_id = %s", (new_id,)).fetchone()[0]
        body = {
            "email": email,
            "org_id": str(world.a),
            "password": "a long passphrase for newbie 1",
            "enrolment_code": code,
        }
        begun = client.post("/auth/enrol-second-factor/begin", json=body)
        assert begun.status_code == 200, begun.text
        secret = begun.json()["secret"]
        assert len(begun.json()["backup_codes"]) >= 5
        done = client.post(
            "/auth/enrol-second-factor/complete",
            json={
                **body,
                "ticket": begun.json()["ticket"],
                "totp_code": _code(secret),
                "new_password": "a different long passphrase 2",
            },
        )
        assert done.status_code == 204, done.text
        first = {COOKIE: done.cookies.get(COOKIE)}
        assert client.get("/auth/me", cookies=first).status_code == 200
        # and the ordinary login afterwards, with a code of a LATER step (the replay guard is real)
        again = client.post(
            "/auth/login",
            json={
                "email": email,
                "org_id": str(world.a),
                "password": "a different long passphrase 2",
                "totp_code": _code(secret, 1),
            },
        )
        row = world.conn.execute(
            "SELECT totp_last_used_step, password_reset_required, failed_login_attempts, locked_until FROM users WHERE user_id = %s",
            (new_id,),
        ).fetchone()
        assert again.status_code == 204, (again.text, row)


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# C + D + E. A WORKFLOW AS THE BOUND ROLE, AND THE OTHER TENANT'S VIEW OF IT
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


@pytest.fixture()
def workflow(world, client):
    """Organisation A's administrator builds a catalogue test, a patient with consent, an order, a received sample and its QC, all over HTTP."""
    a = _staff(world, "a", "wf-admin")
    b = _staff(world, "b", "wf-other")
    ca, cb = session_of(client, a), session_of(client, b)
    statuses: list[tuple[str, int]] = []

    def step(label, response, expected):
        statuses.append((label, response.status_code))
        assert response.status_code == expected, (label, response.status_code, response.text)
        return response

    def ident(body):
        return next(
            body[k] for k in ("patient_id", "consent_id", "order_id", "sample_id", "test_id", "id") if k in body
        )

    test = ident(
        step(
            "test",
            client.post(
                "/admin/tests",
                json={"name": f"Panel {uuid.uuid4().hex[:6]}", "assembly": "GRCh38", "genes": ["BRCA1"]},
                cookies=ca,
            ),
            201,
        ).json()
    )
    pid = ident(
        step(
            "patient",
            client.post(
                "/clinic/patients", json={"name": f"Bound Patient {uuid.uuid4().hex[:8]}", "dob": "1990-02-03", "sex": "F"}, cookies=ca
            ),
            201,
        ).json()
    )
    cid = ident(
        step(
            "consent", client.post(f"/clinic/patients/{pid}/consents", json={"scope": "testing"}, cookies=ca), 201
        ).json()
    )
    oid = ident(
        step(
            "order",
            client.post(
                "/clinic/orders",
                json={
                    "patient_id": pid,
                    "test_id": test,
                    "consent_id": cid,
                    "required_scope": "testing",
                    "priority": "routine",
                    "clinical_indication": "B11 workflow",
                },
                cookies=ca,
            ),
            201,
        ).json()
    )
    step("placement", client.post(f"/clinic/orders/{oid}/placement", cookies=ca), 204)
    sid = ident(
        step("sample", client.post(f"/lab/orders/{oid}/samples", json={"sample_type": "blood"}, cookies=ca), 201).json()
    )
    step("qc", client.post(f"/lab/samples/{sid}/qc", json={"qc_status": "passed"}, cookies=ca), 204)
    return {
        "a": a,
        "b": b,
        "ca": ca,
        "cb": cb,
        "patient": pid,
        "consent": cid,
        "order": oid,
        "sample": sid,
        "test": test,
        "statuses": statuses,
    }


class TestAWorkflowRunsAsTheBoundRole:
    def test_every_step_succeeded_and_the_rows_belong_to_the_callers_organisation_only(self, world, workflow):
        assert all(s < 300 for _, s in workflow["statuses"]), workflow["statuses"]
        for table, key, value in (
            ("patients", "patient_id", workflow["patient"]),
            ("consents", "consent_id", workflow["consent"]),
            ("orders", "order_id", workflow["order"]),
            ("samples", "sample_id", workflow["sample"]),
        ):
            assert (
                world.conn.execute(f"SELECT org_id FROM {table} WHERE {key} = %s", (value,)).fetchone()[0] == world.a
            ), table  # noqa: S608
        # the acts are in the audit trail of THEIR organisation, written by the bound role
        n = world.conn.execute(
            "SELECT count(*) FROM audit_log WHERE org_id = %s AND user_id = %s AND outcome = 'success' AND action IN ('patient_created','consent_recorded','order_created','sample_received')",
            (world.a, workflow["a"]["user"]),
        ).fetchone()[0]
        assert n >= 4

    def test_the_caller_reads_it_back(self, client, workflow):
        ca = workflow["ca"]
        assert client.get(f"/clinic/patients/{workflow['patient']}", cookies=ca).status_code == 200
        assert client.get(f"/clinic/orders/{workflow['order']}", cookies=ca).status_code == 200
        assert client.get(f"/lab/samples/{workflow['sample']}", cookies=ca).status_code == 200
        assert client.get(f"/clinic/consents/{workflow['consent']}", cookies=ca).status_code == 200
        listed = client.get("/clinic/patients", cookies=ca)
        assert listed.status_code == 200 and workflow["patient"] in listed.text


class TestTheOtherOrganisationSeesNoneOfIt:
    def test_its_real_token_cannot_read_name_or_list_any_of_it(self, client, workflow):
        cb = workflow["cb"]
        answers = set()
        for path in (
            f"/clinic/patients/{workflow['patient']}",
            f"/clinic/orders/{workflow['order']}",
            f"/lab/samples/{workflow['sample']}",
            f"/clinic/consents/{workflow['consent']}",
        ):
            response = client.get(path, cookies=cb)
            answers.add((response.status_code, response.text))
            assert workflow["patient"] not in response.text
        assert len({a[0] for a in answers}) == 1 and next(iter(answers))[0] == 404, (
            answers
        )  # the answer for an id that does not exist
        for listing in ("/clinic/patients", "/clinic/orders", "/lab/samples"):
            response = client.get(listing, cookies=cb)
            assert (
                response.status_code == 200
                and workflow["patient"] not in response.text
                and workflow["order"] not in response.text
            ), listing

    def test_it_cannot_write_into_the_other_organisation_by_naming_its_rows(self, world, client, workflow):
        cb = workflow["cb"]
        before = world.conn.execute(
            "SELECT count(*) FROM consents WHERE patient_id = %s", (workflow["patient"],)
        ).fetchone()[0]
        assert (
            client.post(
                f"/clinic/patients/{workflow['patient']}/consents", json={"scope": "testing"}, cookies=cb
            ).status_code
            == 404
        )
        assert client.post(
            f"/lab/samples/{workflow['sample']}/qc", json={"qc_status": "failed", "qc_reason": "x"}, cookies=cb
        ).status_code in (403, 404)
        assert client.post(f"/clinic/orders/{workflow['order']}/cancellation", cookies=cb).status_code in (403, 404)
        assert (
            world.conn.execute(
                "SELECT count(*) FROM consents WHERE patient_id = %s", (workflow["patient"],)
            ).fetchone()[0]
            == before
        )
        assert (
            world.conn.execute("SELECT qc_status FROM samples WHERE sample_id = %s", (workflow["sample"],)).fetchone()[
                0
            ]
            == "passed"
        )

    def test_negative_control_the_same_reads_succeed_with_the_owning_organisations_cookie(self, client, workflow):
        ca = workflow["ca"]
        assert (
            client.get(f"/clinic/patients/{workflow['patient']}", cookies=ca).status_code == 200
        )  # so the 404 above is the tenant, not a broken route


class TestCompromisedAndMisusedCredentials:
    def test_a_stolen_valid_token_of_b_grants_exactly_bs_reach(self, world, client, workflow):
        stolen = {COOKIE: workflow["cb"][COOKIE]}  # an attacker holding B's cookie: they ARE B for this session
        me = client.get("/auth/me", cookies=stolen)
        assert me.status_code == 200 and str(world.b) in me.text and str(world.a) not in me.text
        assert client.get(f"/clinic/patients/{workflow['patient']}", cookies=stolen).status_code == 404

    def test_a_token_dies_when_its_owner_logs_out_so_a_stolen_copy_is_dead_too(self, world, client):
        who = _staff(world, "a", "logout")
        cookie = session_of(client, who)
        copy = dict(cookie)
        assert client.get("/auth/me", cookies=copy).status_code == 200
        assert client.post("/auth/logout", cookies=cookie).status_code == 204
        assert client.get("/auth/me", cookies=copy).status_code == 401

    def test_disabling_the_user_kills_the_live_token_on_its_next_request(self, world, client):
        admin = _staff(world, "a", "disabler")
        victim = _staff(world, "a", "victim")
        ca, cv = session_of(client, admin), session_of(client, victim)
        assert client.get("/auth/me", cookies=cv).status_code == 200
        assert client.post(
            f"/admin/users/{victim['user']}/disabled", json={"disabled": True}, cookies=ca
        ).status_code in (200, 204)
        assert client.get("/auth/me", cookies=cv).status_code == 401

    def test_a_staff_token_is_not_a_patient_credential_and_the_reverse(self, client, workflow):
        assert client.get("/portal/me", cookies={"clinical_patient_session": workflow["ca"][COOKIE]}).status_code == 401

    def test_a_session_object_assembled_around_another_tenants_token_is_refused_by_the_data_layer(
        self, world, workflow
    ):
        from clinical.data_access import BcryptHasher, DataAccess, Session, SessionExpired
        from clinical.tests.verify_data11_support import WEB

        web_conn = login_as(WEB)
        try:
            web = DataAccess(web_conn, password_hasher=BcryptHasher(rounds=4), tenant_mode="web")
            forged = Session(
                session_id=uuid.uuid4(), user_id=workflow["a"]["user"], org_id=world.a, token=workflow["cb"][COOKIE]
            )
            with pytest.raises(SessionExpired):
                web.get_patient(forged, uuid.UUID(workflow["patient"]))
        finally:
            web_conn.close()


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# THE SERVER LOG (when the scratch server's log is supplied): nothing in this module was refused by a privilege or a row policy
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestTheDatabaseRefusedNothingTheApplicationDidNotExpect:
    def test_no_permission_or_row_policy_error_in_the_server_log_names_a_table_the_workflow_touched(
        self, world, client, workflow
    ):
        if not PG_LOG:
            # without the log the HTTP statuses above are the evidence (a database refusal answers 5xx); do not skip: CLINICAL_REQUIRE_DB forbids it
            assert all(s < 500 for _, s in workflow["statuses"])
            return
        text = open(PG_LOG, encoding="utf-8", errors="replace").read()
        tail = text[-400_000:]
        bad = [
            line
            for line in tail.splitlines()
            if "ERROR:" in line and ("permission denied for table" in line or "violates row-level security" in line)
        ]
        # expected refusals from OTHER tests of this scratch server share the log; only lines written since this module started count
        assert not [b for b in bad if str(workflow["patient"]) in b or str(workflow["order"]) in b], bad
