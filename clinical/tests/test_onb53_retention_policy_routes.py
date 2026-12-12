"""
ONB-53 (founder decision, OPTION C): `GET` and `PUT /admin/organisation/retention-policy`, over the REAL app and a REAL scratch PostgreSQL (default, bound and
bound+MFA modes). The PUT needs a fresh second-factor ticket (`retention_policy_change`, bound to the exact values) and is held to a CLINICAL FLOOR above the DAO's
1-day sanity minimum; the floor values are an ENGINEERING DEFAULT, Clinical's range is pending (docs/onboarding/ONB53_RETENTION_POLICY_ROUTES.md).

Negative controls (done by hand, recorded in that document): deleting the floor check in `set_retention_policy_confirmed` fails `test_below_the_floor_*`; deleting the
`_require_step_up_ticket` call fails `test_without_a_code_*` and the ticket-binding tests.
"""

from __future__ import annotations

import uuid

import pytest

from clinical.data_access import (
    RETENTION_POLICY_FLOOR_DAYS,
    RETENTION_POLICY_FLOOR_DEFAULT_DAYS,
    RETENTION_POLICY_FLOOR_DEFAULT_MINOR_DAYS,
    RETENTION_POLICY_FLOOR_MINOR_DAYS,
    RETENTION_POLICY_MAX_DAYS,
    RETENTION_POLICY_MIN_DAYS,
    AuthorizationError,
    ConfigurationError,
    RetentionPolicyBoundsError,
    StepUpVerificationError,
    resolve_retention_floors,
    retention_policy_step_up_target,
)
from clinical.tests.onb_http_support import (  # noqa: F401  (fixtures)
    Hospital,
    app_env,
    env,
    logged_in,
    make_client,
    pair,
    step_up,
)

# ruff: noqa: F811  (the repo idiom: fixtures are imported by name and requested by parameter)

pytestmark = [pytest.mark.password_policy, pytest.mark.mandatory_mfa]

URL = "/admin/organisation/retention-policy"
STEP_UP_FAILED = (403, b'{"detail":"step_up_failed"}')
ROLES = ("Orderer", "Lab technician", "Interpreter", "Approver", "Auditor", "Legal and Privacy")


@pytest.fixture()
def hospital(env):
    return Hospital(env)


@pytest.fixture()
def admin(env, hospital, make_client):
    return logged_in(env, make_client, hospital.admin_email, hospital.admin_secret)


def _code(env, hospital) -> str:
    return step_up(env, hospital.admin, hospital.admin_secret)


def _put(client, env, hospital, adult, minor=None, **extra):
    body = {"retention_days": adult, "totp_code": _code(env, hospital), **extra}
    if minor is not None:
        body["retention_days_minor"] = minor
    return client.put(URL, json=body)


def _written(env, org, since):
    """`retention_policy_set` rows of a SUCCESSFUL write (a refused attempt is audited too, with outcome `denied`)."""
    return [r for r in env.audit(org, "retention_policy_set", since) if r[3] == "success"]


def _stored(env, org):
    return env.rows("SELECT retention_days, retention_days_minor FROM retention_policies WHERE org_id = %s", (org,))


# ---------------------------------------------------------------------------------------------------------------------------------------------------------------
# unit: the floor configuration (pure; no database)
# ---------------------------------------------------------------------------------------------------------------------------------------------------------------


class TestFloorConfiguration:
    def test_the_engineering_default_equals_the_products_own_default_periods(self):
        from clinical.retention import DEFAULT_ADULT_VCF_RETENTION_DAYS, DEFAULT_MINOR_VCF_RETENTION_DAYS

        assert RETENTION_POLICY_FLOOR_DEFAULT_DAYS == DEFAULT_ADULT_VCF_RETENTION_DAYS
        assert RETENTION_POLICY_FLOOR_DEFAULT_MINOR_DAYS == DEFAULT_MINOR_VCF_RETENTION_DAYS

    def test_the_floor_is_above_the_dao_minimum_and_inside_the_maximum(self):
        assert RETENTION_POLICY_MIN_DAYS < RETENTION_POLICY_FLOOR_DAYS <= RETENTION_POLICY_FLOOR_MINOR_DAYS <= RETENTION_POLICY_MAX_DAYS

    def test_unset_and_blank_give_the_default_and_a_valid_override_is_taken(self):
        assert resolve_retention_floors({}) == (RETENTION_POLICY_FLOOR_DEFAULT_DAYS, RETENTION_POLICY_FLOOR_DEFAULT_MINOR_DAYS)
        assert resolve_retention_floors({"CLINICAL_RETENTION_POLICY_FLOOR_DAYS": "  "}) == (1825, 3650)
        assert resolve_retention_floors(
            {"CLINICAL_RETENTION_POLICY_FLOOR_DAYS": "2000", "CLINICAL_RETENTION_POLICY_FLOOR_MINOR_DAYS": "4000"}
        ) == (2000, 4000)

    @pytest.mark.parametrize(
        "env_value",
        [
            {"CLINICAL_RETENTION_POLICY_FLOOR_DAYS": "0"},  # below the DAO minimum
            {"CLINICAL_RETENTION_POLICY_FLOOR_DAYS": "-5"},
            {"CLINICAL_RETENTION_POLICY_FLOOR_DAYS": "abc"},
            {"CLINICAL_RETENTION_POLICY_FLOOR_DAYS": "1.5"},
            {"CLINICAL_RETENTION_POLICY_FLOOR_DAYS": str(RETENTION_POLICY_MAX_DAYS + 1)},
            {"CLINICAL_RETENTION_POLICY_FLOOR_MINOR_DAYS": "0"},
            {"CLINICAL_RETENTION_POLICY_FLOOR_MINOR_DAYS": "x"},
            {"CLINICAL_RETENTION_POLICY_FLOOR_DAYS": "3000", "CLINICAL_RETENTION_POLICY_FLOOR_MINOR_DAYS": "2000"},  # minor below adult
        ],
    )
    def test_a_floor_below_the_dao_minimum_or_malformed_refuses_to_start(self, env_value):
        with pytest.raises(ConfigurationError):
            resolve_retention_floors(env_value)

    def test_a_raised_dao_minimum_raises_the_default_floor_and_a_lower_explicit_floor_is_refused(self, monkeypatch):
        import clinical.data_access as da

        monkeypatch.setattr(da, "RETENTION_POLICY_MIN_DAYS", 2500)
        assert da.resolve_retention_floors({}) == (2500, 3650)
        with pytest.raises(ConfigurationError):
            da.resolve_retention_floors({"CLINICAL_RETENTION_POLICY_FLOOR_DAYS": "1825"})


# ---------------------------------------------------------------------------------------------------------------------------------------------------------------
# DAO
# ---------------------------------------------------------------------------------------------------------------------------------------------------------------


class TestDataLayer:
    def _target(self, env, adult, minor=None):
        return retention_policy_step_up_target("vcf", adult, minor)

    def test_set_with_a_ticket_writes_the_policy_and_both_audit_rows(self, env, hospital):
        since = env.last_log()
        ticket = hospital.ticket("retention_policy_change", self._target(env, 2000, 4000))
        env.dao.set_retention_policy_confirmed(hospital.session, "vcf", 2000, 4000, ticket)
        assert _stored(env, hospital.org) == [(2000, 4000)]
        policy = _written(env, hospital.org, since)
        assert len(policy) == 1 and policy[0][5]["retention_days"] == 2000 and policy[0][5]["retention_days_minor"] == 4000
        verified = env.audit(hospital.org, "admin_step_up_verified", since)
        assert len(verified) == 1 and verified[0][5]["act"] == "retention_policy_change" and verified[0][5]["target_kind"] == "organisation"
        assert verified[0][5]["target_id"] == str(hospital.org)

    def test_without_a_ticket_it_is_refused_and_audited_and_nothing_is_written(self, env, hospital):
        since = env.last_log()
        with pytest.raises(StepUpVerificationError):
            env.dao.set_retention_policy_confirmed(hospital.session, "vcf", 2000, None, None)
        assert _stored(env, hospital.org) == []
        assert [r[5]["reason"] for r in env.audit(hospital.org, "admin_step_up_refused", since)] == ["ticket_missing"]

    def test_a_ticket_is_bound_to_the_exact_values(self, env, hospital):
        ticket = hospital.ticket("retention_policy_change", self._target(env, 2000))
        with pytest.raises(StepUpVerificationError):
            env.dao.set_retention_policy_confirmed(hospital.session, "vcf", 3000, None, ticket)
        assert _stored(env, hospital.org) == []

    def test_a_ticket_for_another_act_is_refused(self, env, hospital):
        ticket = hospital.ticket("contact_change", "organisation")
        with pytest.raises(StepUpVerificationError):
            env.dao.set_retention_policy_confirmed(hospital.session, "vcf", 2000, None, ticket)

    def test_a_ticket_is_single_use(self, env, hospital):
        ticket = hospital.ticket("retention_policy_change", self._target(env, 2000))
        env.dao.set_retention_policy_confirmed(hospital.session, "vcf", 2000, None, ticket)
        with pytest.raises(StepUpVerificationError):
            env.dao.set_retention_policy_confirmed(hospital.session, "vcf", 2000, None, ticket)

    @pytest.mark.parametrize("adult,minor", [(RETENTION_POLICY_FLOOR_DAYS - 1, None), (1, None), (2000, RETENTION_POLICY_FLOOR_MINOR_DAYS - 1)])
    def test_below_the_floor_is_refused_before_a_ticket_is_spent(self, env, hospital, adult, minor):
        since = env.last_log()
        ticket = hospital.ticket("retention_policy_change", self._target(env, adult, minor))
        with pytest.raises(RetentionPolicyBoundsError) as refused:
            env.dao.set_retention_policy_confirmed(hospital.session, "vcf", adult, minor, ticket)
        assert refused.value.reason == "below_clinical_floor"
        assert _stored(env, hospital.org) == []
        assert _written(env, hospital.org, since) == []
        # the ticket was not spent: no `admin_step_up_verified` row
        assert env.audit(hospital.org, "admin_step_up_verified", since) == []

    def test_the_floor_itself_is_allowed_and_one_below_is_not(self, env, hospital):
        ticket = hospital.ticket("retention_policy_change", self._target(env, RETENTION_POLICY_FLOOR_DAYS, RETENTION_POLICY_FLOOR_MINOR_DAYS))
        env.dao.set_retention_policy_confirmed(hospital.session, "vcf", RETENTION_POLICY_FLOOR_DAYS, RETENTION_POLICY_FLOOR_MINOR_DAYS, ticket)
        assert _stored(env, hospital.org) == [(RETENTION_POLICY_FLOOR_DAYS, RETENTION_POLICY_FLOOR_MINOR_DAYS)]

    @pytest.mark.parametrize("adult,minor", [(RETENTION_POLICY_MAX_DAYS + 1, None), (2000, RETENTION_POLICY_MAX_DAYS + 1)])
    def test_above_the_maximum_is_refused(self, env, hospital, adult, minor):
        ticket = hospital.ticket("retention_policy_change", self._target(env, adult, minor))
        with pytest.raises(RetentionPolicyBoundsError) as refused:
            env.dao.set_retention_policy_confirmed(hospital.session, "vcf", adult, minor, ticket)
        assert refused.value.reason == "above_maximum"
        assert _stored(env, hospital.org) == []

    def test_the_maximum_itself_is_allowed(self, env, hospital):
        ticket = hospital.ticket("retention_policy_change", self._target(env, RETENTION_POLICY_MAX_DAYS))
        env.dao.set_retention_policy_confirmed(hospital.session, "vcf", RETENTION_POLICY_MAX_DAYS, None, ticket)
        assert _stored(env, hospital.org) == [(RETENTION_POLICY_MAX_DAYS, None)]

    @pytest.mark.parametrize("bad", [True, 2000.0, "2000", None])
    def test_a_value_that_is_not_a_whole_number_is_refused(self, env, hospital, bad):
        with pytest.raises(RetentionPolicyBoundsError) as refused:
            env.dao.set_retention_policy_confirmed(hospital.session, "vcf", bad, None, None)
        assert refused.value.reason == "invalid_value"

    def test_an_unknown_class_is_refused(self, env, hospital):
        with pytest.raises(ValueError):
            env.dao.set_retention_policy_confirmed(hospital.session, "report", 2000, None, None)

    @pytest.mark.parametrize("role", ROLES)
    def test_every_other_role_is_refused_by_the_data_layer(self, env, hospital, role):
        _u, _e, _s, session = hospital.staff(role)
        with pytest.raises(AuthorizationError):
            env.dao.set_retention_policy_confirmed(session, "vcf", 2000, None, None)
        with pytest.raises(AuthorizationError):
            env.dao.read_retention_policy(session, "vcf")
        assert _stored(env, hospital.org) == []

    def test_put_replaces_the_row_and_an_omitted_minor_override_is_cleared(self, env, hospital):
        env.dao.set_retention_policy_confirmed(hospital.session, "vcf", 2000, 4000, hospital.ticket("retention_policy_change", self._target(env, 2000, 4000)))
        env.dao.set_retention_policy_confirmed(hospital.session, "vcf", 2100, None, hospital.ticket("retention_policy_change", self._target(env, 2100)))
        assert _stored(env, hospital.org) == [(2100, None)]
        view = env.dao.read_retention_policy(hospital.session, "vcf")
        assert view["retention_days"] == 2100 and view["retention_days_minor"] is None
        assert view["effective_retention_days_minor"] == RETENTION_POLICY_FLOOR_DEFAULT_MINOR_DAYS

    def test_the_unguarded_dao_setter_is_unchanged_and_the_floor_lives_only_in_the_confirmed_method(self, env, hospital):
        # `set_retention_policy` (reachable by no route) keeps the DAO sanity range: a value under the floor but over 1 day is still accepted by it.
        env.dao.set_retention_policy(hospital.session, "vcf", 30)
        assert _stored(env, hospital.org) == [(30, None)]


# ---------------------------------------------------------------------------------------------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------------------------------------------------------------------------------------------


class TestGet:
    def test_the_administrator_reads_the_unset_policy_with_its_bounds(self, admin):
        r = admin.get(URL)
        assert r.status_code == 200, r.text
        assert r.json() == {
            "artefact_class": "vcf",
            "retention_days": None,
            "retention_days_minor": None,
            "effective_retention_days": 1825,
            "effective_retention_days_minor": 3650,
            "min_days": RETENTION_POLICY_MIN_DAYS,
            "max_days": RETENTION_POLICY_MAX_DAYS,
            "floor_days": RETENTION_POLICY_FLOOR_DAYS,
            "floor_minor_days": RETENTION_POLICY_FLOOR_MINOR_DAYS,
        }

    def test_it_shows_what_was_set(self, env, hospital, admin):
        assert _put(admin, env, hospital, 2000, 4000).status_code == 200
        r = admin.get(URL)
        assert (r.json()["retention_days"], r.json()["retention_days_minor"]) == (2000, 4000)
        assert (r.json()["effective_retention_days"], r.json()["effective_retention_days_minor"]) == (2000, 4000)

    def test_it_needs_a_session(self, make_client):
        assert make_client().get(URL).status_code == 401

    @pytest.mark.parametrize("role", ROLES)
    def test_every_other_role_is_refused(self, env, hospital, make_client, role):
        _u, email, secret, _s = hospital.staff(role)
        client = logged_in(env, make_client, email, secret)
        assert client.get(URL).status_code == 403


class TestPut:
    def test_the_administrator_with_a_fresh_code_sets_the_policy(self, env, hospital, admin):
        since = env.last_log()
        r = _put(admin, env, hospital, 2000, 4000)
        assert r.status_code == 200, r.text
        assert (r.json()["retention_days"], r.json()["retention_days_minor"]) == (2000, 4000)
        assert _stored(env, hospital.org) == [(2000, 4000)]
        policy = _written(env, hospital.org, since)
        assert len(policy) == 1 and policy[0][1] == hospital.admin and policy[0][2] == "Administrator" and policy[0][3] == "success"
        verified = env.audit(hospital.org, "admin_step_up_verified", since)
        assert len(verified) == 1 and verified[0][5]["act"] == "retention_policy_change"
        # the activity view an Administrator reads shows the policy change without a secret
        activity = admin.get("/admin/activity", params={"action": ["retention_policy_set"]})
        assert activity.status_code == 200 and "retention_policy_set" in activity.text and "totp" not in activity.text

    def test_without_a_code_or_with_a_wrong_one_it_is_the_step_up_refusal_and_nothing_is_written(self, env, hospital, admin):
        since = env.last_log()
        assert pair(admin.put(URL, json={"retention_days": 2000})) == STEP_UP_FAILED
        assert pair(admin.put(URL, json={"retention_days": 2000, "totp_code": "000000"})) == STEP_UP_FAILED
        assert _stored(env, hospital.org) == []
        assert _written(env, hospital.org, since) == []
        reasons = [r[5]["reason"] for r in env.audit(hospital.org, "admin_step_up_refused", since)]
        assert sorted(reasons) == ["invalid_code", "ticket_missing"]
        assert env.audit_exposes("000000") == []

    def test_a_replayed_code_is_the_same_refusal(self, env, hospital, admin):
        code = _code(env, hospital)
        assert admin.put(URL, json={"retention_days": 2000, "totp_code": code}).status_code == 200
        assert pair(admin.put(URL, json={"retention_days": 2100, "totp_code": code})) == STEP_UP_FAILED
        assert _stored(env, hospital.org) == [(2000, None)]

    def test_somebody_elses_code_is_the_same_refusal(self, env, hospital, admin):
        _u, email, other_secret = env.user(hospital.org, roles=("Administrator",))
        other_id = env.scalar("SELECT user_id FROM users WHERE org_id = %s AND email = %s", (hospital.org, email))
        code = step_up(env, other_id, other_secret)
        assert pair(admin.put(URL, json={"retention_days": 2000, "totp_code": code})) == STEP_UP_FAILED
        assert _stored(env, hospital.org) == []

    @pytest.mark.parametrize("days", [1, 30, RETENTION_POLICY_FLOOR_DAYS - 1])
    def test_below_the_floor_is_refused_422_and_nothing_is_written(self, env, hospital, admin, days):
        since = env.last_log()
        r = _put(admin, env, hospital, days)
        assert (r.status_code, r.json()) == (422, {"detail": "below_clinical_floor"})
        assert _stored(env, hospital.org) == []
        assert _written(env, hospital.org, since) == []

    def test_a_minor_period_below_the_minor_floor_is_refused(self, env, hospital, admin):
        r = _put(admin, env, hospital, 2000, RETENTION_POLICY_FLOOR_MINOR_DAYS - 1)
        assert (r.status_code, r.json()) == (422, {"detail": "below_clinical_floor"})
        assert _stored(env, hospital.org) == []

    @pytest.mark.parametrize("which", ["adult", "minor"])
    def test_above_the_maximum_is_refused(self, env, hospital, admin, which):
        over = RETENTION_POLICY_MAX_DAYS + 1
        r = _put(admin, env, hospital, over) if which == "adult" else _put(admin, env, hospital, 2000, over)
        assert (r.status_code, r.json()) == (422, {"detail": "above_maximum"})
        assert _stored(env, hospital.org) == []

    def test_the_floor_and_the_maximum_themselves_are_accepted(self, env, hospital, admin):
        assert _put(admin, env, hospital, RETENTION_POLICY_FLOOR_DAYS, RETENTION_POLICY_FLOOR_MINOR_DAYS).status_code == 200
        assert _put(admin, env, hospital, RETENTION_POLICY_MAX_DAYS, RETENTION_POLICY_MAX_DAYS).status_code == 200
        assert _stored(env, hospital.org) == [(RETENTION_POLICY_MAX_DAYS, RETENTION_POLICY_MAX_DAYS)]

    @pytest.mark.parametrize(
        "body",
        [
            {"retention_days": "2000"},
            {"retention_days": 2000.5},
            {"retention_days": True},
            {"retention_days": None},
            {},
            {"retention_days": 2000, "retention_days_minor": "x"},
            {"retention_days": 2000, "org_id": str(uuid.uuid4())},
            {"retention_days": 2000, "artefact_class": "vcf"},
        ],
    )
    def test_a_malformed_body_is_a_422_that_does_not_echo_the_input(self, env, hospital, admin, body):
        r = admin.put(URL, json={**body, "totp_code": "123456"})
        assert r.status_code == 422
        assert "123456" not in r.text
        assert _stored(env, hospital.org) == []

    def test_put_replaces_and_clears_the_minor_override(self, env, hospital, admin):
        assert _put(admin, env, hospital, 2000, 4000).status_code == 200
        r = _put(admin, env, hospital, 2100)
        assert r.status_code == 200 and r.json()["retention_days_minor"] is None
        assert _stored(env, hospital.org) == [(2100, None)]

    @pytest.mark.parametrize("role", ROLES)
    def test_every_other_role_is_refused_even_with_a_code_of_their_own(self, env, hospital, make_client, role):
        user, email, secret, _s = hospital.staff(role)
        client = logged_in(env, make_client, email, secret)
        since = env.last_log()
        no_code = client.put(URL, json={"retention_days": 2000})
        with_code = client.put(URL, json={"retention_days": 2000, "totp_code": step_up(env, user, secret)})
        assert (no_code.status_code, with_code.status_code) == (403, 403)
        assert b"step_up_failed" not in no_code.content and b"step_up_failed" not in with_code.content
        assert _stored(env, hospital.org) == []
        assert _written(env, hospital.org, since) == []

    def test_it_needs_a_session(self, make_client):
        assert make_client().put(URL, json={"retention_days": 2000, "totp_code": "123456"}).status_code == 401


class TestOrganisationIsolation:
    def test_an_administrator_reads_and_sets_only_their_own_organisations_policy(self, env, hospital, admin, make_client):
        other = Hospital(env)
        other_client = logged_in(env, make_client, other.admin_email, other.admin_secret)
        # B sets a policy first
        assert _put(other_client, env, other, 5000, 6000).status_code == 200
        # A has none and does not see B's
        assert admin.get(URL).json()["retention_days"] is None
        # A sets theirs: B's is untouched
        assert _put(admin, env, hospital, 2000).status_code == 200
        assert _stored(env, other.org) == [(5000, 6000)]
        assert _stored(env, hospital.org) == [(2000, None)]
        assert other_client.get(URL).json()["retention_days"] == 5000
        # no request field can name another organisation
        r = admin.put(URL, json={"retention_days": 2000, "org_id": str(other.org), "totp_code": _code(env, hospital)})
        assert r.status_code == 422 and _stored(env, other.org) == [(5000, 6000)]

    def test_a_ticket_of_one_organisation_is_refused_in_another(self, env, hospital):
        other = Hospital(env)
        target = retention_policy_step_up_target("vcf", 2000, None)
        foreign = other.ticket("retention_policy_change", target)
        with pytest.raises(StepUpVerificationError):
            env.dao.set_retention_policy_confirmed(hospital.session, "vcf", 2000, None, foreign)
        assert _stored(env, hospital.org) == []
