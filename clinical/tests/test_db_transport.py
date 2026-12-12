"""QA audit BE-005: database DSNs must be local or `sslmode=verify-full`. Pure configuration checks: no database, no network."""

import pytest

from clinical import db_transport as t

REMOTE = "postgresql://clinical_web:s3cret-pw@db.hospital.internal:5432/clinical"


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://u:p@localhost/clinical",
        "postgresql://u:p@127.0.0.1:6432/clinical",
        "postgresql://u:p@[::1]/clinical",
        "postgresql://u:p@/clinical?host=/var/run/postgresql",
        "host=/var/run/postgresql dbname=clinical user=u",
        REMOTE + "?sslmode=verify-full",
        REMOTE + "?sslmode=VERIFY-FULL&sslrootcert=/etc/ssl/ca.pem",
    ],
)
def test_acceptable(dsn):
    assert t.dsn_problem(dsn) is None


@pytest.mark.parametrize("suffix", ["", "?sslmode=disable", "?sslmode=allow", "?sslmode=prefer", "?sslmode=require", "?sslmode=verify-ca"])
def test_a_remote_dsn_without_verify_full_is_refused(suffix):
    assert "verify-full" in t.dsn_problem(REMOTE + suffix)


def test_one_remote_host_among_several_is_enough_to_refuse():
    assert t.dsn_problem("postgresql://u:p@localhost,db.remote.example/clinical") is not None


def test_a_problem_never_contains_the_dsn_or_its_password():
    for dsn in (REMOTE, "not a dsn s3cret-pw ===", "postgresql://u:s3cret-pw@db.remote/c?sslmode=require"):
        problem = t.dsn_problem(dsn)
        assert problem and "s3cret-pw" not in problem and "db.remote" not in problem
    problems = t.configuration_problems({"CLINICAL_WEB_DSN": REMOTE})
    assert problems and all("s3cret-pw" not in p and "hospital.internal" not in p for p in problems)
    assert "CLINICAL_WEB_DSN" in problems[0]


def test_every_serving_dsn_variable_is_checked_and_unset_ones_are_skipped():
    env = {name: REMOTE for name in t.DSN_VARIABLES}
    assert len(t.configuration_problems(env)) == len(t.DSN_VARIABLES)
    # the tenant list never names the platform credential (the tenant app must not read it); the platform app passes its own variable
    assert not any("PLATFORM" in name for name in t.DSN_VARIABLES)
    assert t.configuration_problems({"CLINICAL_PLATFORM_DSN": REMOTE}) == ()
    assert t.configuration_problems({"CLINICAL_PLATFORM_DSN": REMOTE}, variables=("CLINICAL_PLATFORM_DSN",))
    assert t.configuration_problems({}) == ()
    assert t.configuration_problems({"CLINICAL_WEB_DSN": "  "}) == ()


def test_the_named_dev_flag_turns_the_check_off_and_only_that_value():
    assert t.configuration_problems({"CLINICAL_WEB_DSN": REMOTE, t.POLICY_ENV: "off"}) == ()
    for value in ("0", "false", "no", "disabled", ""):
        assert t.configuration_problems({"CLINICAL_WEB_DSN": REMOTE, t.POLICY_ENV: value})


def test_start_up_refuses_naming_the_variable_and_warns_when_off(capsys):
    with pytest.raises(SystemExit) as excinfo:
        t.require_valid_configuration({"CLINICAL_AUTH_DSN": REMOTE})
    assert "CLINICAL_AUTH_DSN" in str(excinfo.value) and "s3cret-pw" not in str(excinfo.value)
    t.require_valid_configuration({"CLINICAL_AUTH_DSN": REMOTE, t.POLICY_ENV: "off"})
    assert "NOT required to be encrypted" in capsys.readouterr().err


def test_readiness_names_the_check():
    assert t.readiness_problem({"CLINICAL_DSN": REMOTE})[0] == "database_tls_not_enforced"
    assert t.readiness_problem({"CLINICAL_DSN": REMOTE + "?sslmode=verify-full"}) is None
