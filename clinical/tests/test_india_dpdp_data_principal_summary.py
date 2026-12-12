# ruff: noqa: F811
"""INDIA-READINESS / DPDP Act 2023 s.11: the patient's own data summary (docs/india_readiness/06_DPDP_GAP_CLOSURE.md, gap G-3).

Pinned here: the summary counts what this database holds for THIS patient and nobody else (same organisation or another); it lists
the patient's consents with their status and every recipient a report of theirs was released to; the deployment's processors are
reported as DECLARED, and an undeclared or malformed declaration reads `declared: false`, never as "nobody"; every request is an
audit event naming the acting patient; and the route takes no patient identifier.

Nothing here decides that s.11 is satisfied for a hospital. That is a Legal/Privacy determination (see the gap register).
"""

import json

import pytest

from clinical.data_access import dpdp_declared_processors
from clinical.tests.test_w135_patient_report_access import (  # noqa: F401  (fixtures and helpers)
    PASSWORD,
    _pipeline,
    clinical_dsn,
    conn,
    dao,
    reset_the_login_throttle,
    vcf,
    world,
)


def _session(dao, org, which="first_email"):
    return dao.patient_login(org[which], org["org_id"], PASSWORD)


def _summary_audit_rows(conn, org_id):
    conn.rollback()
    with conn.cursor() as cur:
        cur.execute(
            "SELECT outcome, details FROM audit_log WHERE action = 'portal_data_summary_read' AND org_id = %s ORDER BY log_id",
            (org_id,),
        )
        return cur.fetchall()


def test_a_patient_with_a_released_report_sees_its_records_consent_and_recipient(dao, conn, world, vcf):
    org = world["a"]
    _pipeline(dao, org, org["first_patient"], vcf, "released")
    conn.commit()

    summary = dao.get_my_data_principal_summary(_session(dao, org))

    assert str(summary["patient_id"]) == str(org["first_patient"])
    held = summary["held"]
    assert held["identity_record"] == 1
    assert held["test_orders"] == 1 and held["samples"] == 1
    assert held["variant_files"] == 1 and held["interpretations"] == 1 and held["reports"] == 1
    assert summary["genomic_file_retention_days"], "the resolved VCF retention period is part of the summary"
    assert [c["status"] for c in summary["consents"]] == ["active"]
    assert len(summary["released_to"]) == 1 and summary["released_to"][0]["release_count"] == 1


def test_the_summary_never_counts_another_patients_records(dao, conn, world, vcf):
    org = world["a"]
    # Records for the SECOND patient of the same organisation, and for a patient of ANOTHER organisation.
    _pipeline(dao, org, org["second_patient"], vcf, "released")
    _pipeline(dao, world["b"], world["b"]["first_patient"], vcf, "released")
    conn.commit()

    summary = dao.get_my_data_principal_summary(_session(dao, org))

    assert summary["held"]["test_orders"] == 0
    assert summary["held"]["reports"] == 0
    assert summary["released_to"] == []


def test_every_request_is_audited_naming_the_acting_patient(dao, conn, world, vcf):
    org = world["a"]
    session = _session(dao, org)
    dao.get_my_data_principal_summary(session, correlation_id="corr-1")
    dao.get_my_data_principal_summary(session, correlation_id="corr-2")

    rows = _summary_audit_rows(conn, org["org_id"])
    assert [r[0] for r in rows] == ["success", "success"]
    details = [r[1] if isinstance(r[1], dict) else json.loads(r[1]) for r in rows]
    assert {d["correlation_id"] for d in details} == {"corr-1", "corr-2"}
    assert all(d["patient_id"] == str(org["first_patient"]) and d["surface"] == "data_summary" for d in details)


def test_a_staff_session_is_refused(dao, world):
    with pytest.raises(Exception):  # noqa: B017 -- the refusal class is the portal's own; only refusal is pinned
        dao.get_my_data_principal_summary(world["a"]["staff"])


@pytest.mark.parametrize(
    "raw",
    [None, "", "not json", "{}", "[]", '[{"name": "x"}]', '[{"name": "", "role": "host", "data_shared": "all"}]'],
)
def test_an_undeclared_or_malformed_processor_list_reads_as_not_declared(raw):
    env = {} if raw is None else {"CLINICAL_DPDP_DECLARED_PROCESSORS": raw}
    assert dpdp_declared_processors(env) == {"declared": False, "declared_by_deployment": True, "entries": []}


def test_a_declared_processor_list_is_returned_as_declared():
    raw = json.dumps([{"name": "Example Cloud Pvt Ltd", "role": "hosting", "data_shared": "encrypted VCF and reports"}])
    out = dpdp_declared_processors({"CLINICAL_DPDP_DECLARED_PROCESSORS": raw})
    assert out["declared"] is True
    assert out["entries"] == [{"name": "Example Cloud Pvt Ltd", "role": "hosting", "data_shared": "encrypted VCF and reports"}]


def test_the_route_takes_no_patient_identifier():
    from clinical.portal_endpoints import router

    route = next(r for r in router.routes if getattr(r, "path", "").endswith("/me/data-summary"))
    assert route.methods == {"GET"}
    assert "{" not in route.path
    names = {p.name for p in route.dependant.query_params} | {p.name for p in route.dependant.path_params}
    assert names == set()
