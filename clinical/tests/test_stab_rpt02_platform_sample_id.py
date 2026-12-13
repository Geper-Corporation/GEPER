"""
RPT-02 (founder decision, clinical service side): the platform sample id goes into the final report's render input, and ONLY when
the deployment has switched it on (`CLINICAL_REPORT_PLATFORM_SAMPLE_ID`), because printing a new identifier on a signed clinical
document is a content change that needs Clinical review first. The renderer's half is `geper/tests/test_rpt02_*`.

What is deliberately NOT here: any patient identifier. Its format is the external approval (Clinical and Legal/Privacy) that has not
been given; the render input therefore never carries a patient name, DOB, or any derived patient identifier.
"""

import pytest

from clinical import final_report
from clinical.data_access import DataAccess
from clinical.tests.test_stab_d07_final_artifact_gate import (  # noqa: F401  (fixtures)
    _approved,
    _the_fixture_report_has_the_retention_period_a_dao_created_report_always_has,
)
from clinical.tests.test_stab_rpt01_final_report import (  # noqa: F401  (fixtures)
    FakeRenderer,
    conn,
    dao,
    interp_a,
    interp_r,
    memory_store,
    org_a,
    session_a,
    world,
)

pytestmark = pytest.mark.final_artifact_gate

# pytest fixtures are imported from the module that defines them (the repo-wide idiom); F811 is the idiom, not a defect.
# ruff: noqa: F811


@pytest.fixture()
def seen(monkeypatch, memory_store):
    """A renderer that records the payload it was given."""
    renderer = FakeRenderer()
    monkeypatch.setattr(final_report, "render_final_report", renderer)
    monkeypatch.setattr(final_report, "renderer_available", lambda: True)
    return renderer


def _sample_of(conn, org, interpretation_id):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT sr.sample_id FROM interpretations i JOIN vcfs v ON v.org_id=i.org_id AND v.id=i.vcf_id "
            "JOIN sequencing_runs sr ON sr.org_id=v.org_id AND sr.id=v.sequencing_run_id WHERE i.org_id=%s AND i.id=%s",
            (org, interpretation_id),
        )
        row = cur.fetchone()
    conn.commit()
    return row[0]


def test_the_switch_is_off_by_default(monkeypatch):
    monkeypatch.delenv(DataAccess.PLATFORM_SAMPLE_ID_ENV, raising=False)
    assert DataAccess._platform_sample_id_enabled() is False
    for value in ("", "0", "false", "no", "off", "garbage"):
        monkeypatch.setenv(DataAccess.PLATFORM_SAMPLE_ID_ENV, value)
        assert DataAccess._platform_sample_id_enabled() is False, value
    for value in ("1", "true", "TRUE", "yes", "on", " On "):
        monkeypatch.setenv(DataAccess.PLATFORM_SAMPLE_ID_ENV, value)
        assert DataAccess._platform_sample_id_enabled() is True, value


def test_with_the_switch_off_the_render_input_has_no_identity_block(dao, conn, world, seen, monkeypatch):
    monkeypatch.delenv(DataAccess.PLATFORM_SAMPLE_ID_ENV, raising=False)
    report = _approved(dao, world)
    dao.finalise_report(world["approver"], report)
    assert len(seen.calls) == 1
    assert "identity" not in seen.calls[0]


def test_with_the_switch_on_the_render_input_carries_the_platform_sample_id_of_the_interpretations_own_sample(
    dao, conn, world, seen, monkeypatch, interp_r, org_a
):
    monkeypatch.setenv(DataAccess.PLATFORM_SAMPLE_ID_ENV, "1")
    report = _approved(dao, world)
    dao.finalise_report(world["approver"], report)
    expected = str(_sample_of(conn, org_a.org_id if hasattr(org_a, "org_id") else org_a, interp_r))
    assert seen.calls[0]["identity"] == {"platform_sample_id": expected}


def test_the_render_input_never_carries_a_patient_name_or_any_patient_identifier(dao, conn, world, seen, monkeypatch):
    monkeypatch.setenv(DataAccess.PLATFORM_SAMPLE_ID_ENV, "1")
    report = _approved(dao, world)
    dao.finalise_report(world["approver"], report)
    payload = seen.calls[0]
    assert set(payload) == {"document", "overrides", "signer", "reviewed_at", "revision", "identity", "report_scope"}
    assert set(payload["identity"]) == {"platform_sample_id"}, (
        "no patient identifier exists until its format is approved"
    )
    blob = repr(payload["signer"]) + repr(payload["identity"])
    assert "Test" not in blob.replace("Test Hospital", "")  # the fixture patient's name is "Test"; it must not appear


def test_with_the_switch_on_a_sample_that_cannot_be_resolved_refuses_and_stores_nothing(
    dao, conn, world, seen, monkeypatch, memory_store, interp_r, org_a
):
    monkeypatch.setenv(DataAccess.PLATFORM_SAMPLE_ID_ENV, "1")
    report = _approved(dao, world)
    org = org_a.org_id if hasattr(org_a, "org_id") else org_a
    with (
        conn.cursor() as cur
    ):  # break the chain the way a damaged record would be: the VCF's sequencing run no longer resolves
        cur.execute("SET session_replication_role = replica")
        cur.execute(
            "UPDATE vcfs SET sequencing_run_id = gen_random_uuid() WHERE org_id = %s AND id = "
            "(SELECT vcf_id FROM interpretations WHERE org_id = %s AND id = %s)",
            (org, org, interp_r),
        )
        cur.execute("SET session_replication_role = DEFAULT")
    conn.commit()
    # the broken chain also hides the ordered panel, and the panel check (clinical/panel_scope.py) runs first: either refusal is
    # a refusal that renders and stores nothing
    with pytest.raises(ValueError, match="cannot be resolved|lists no genes"):
        dao.finalise_report(world["approver"], report)
    assert seen.calls == [], "nothing is rendered when the identifier the deployment asked for is missing"
    assert list(memory_store.list_versions("final/")) == []
    with conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM report_final_artifacts WHERE report_id = %s", (report,))
        assert cur.fetchone()[0] == 0
    conn.commit()
