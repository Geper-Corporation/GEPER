# ruff: noqa: F811  (fixtures are imported from test_w135_patient_report_access and re-used as parameters)
"""The staff report lists: GET /review/reports (a page of the organisation's reports, newest first, with filters) and
GET /clinic/orders/{order_id}/reports (every report reached from one order). Both are READS for the staff screens:
no report content, claim text, variant or hash, every joined table bound to the caller's organisation, audited.

Real database, real HTTP app, the real writers for every report state (pipeline, claim, submit, two-person approval,
release, amendment). The one direct insert is a retraction, through the repository's `_retract` arrangement helper
(its docstring explains why that is arrangement and not the bypass pattern: the subject here is a READER)."""

from __future__ import annotations

import hashlib
import uuid

import pytest

from clinical.data_access import PORTAL_RELEASE_CONSUMER, AuthorizationError
from clinical.tests.second_approver import second_approver
from clinical.tests.test_w135_patient_report_access import (  # noqa: F401  (fixtures are used by name)
    PASSWORD,
    STAFF_COOKIE,
    T0,
    _retract,
    _staff_login,
    clinical_dsn,
    client,
    conn,
    dao,
    reset_the_login_throttle,
    world,
)

_counter = iter(range(1, 100_000))


def _document():
    return {
        "assembly": "GRCh38",
        "run_complete": True,
        "geper_version": "1.0.0",
        "generated_at": "2026-09-01T00:00:00+00:00",
        "input_vcf": "/srv/report-list/sample.vcf",
        "variants": [
            {
                "variant": {"chrom": "chr17", "pos": 7674220, "ref": "A", "alt": "T", "variant_type": "SNV", "gene": "TP53"},
                "acmg": {"classification": "Uncertain significance"},
                # QA round 1: a 'disagree' claim needs a classification on the variant it names
                "candidate_interpretation": {"acmg_classification": {"classification": "Uncertain significance"}},
                "gene": "TP53",
            }
        ],
    }


def _chain(dao, org, tmp_path, upto="released", patient_id=None):
    """One order driven as far as `upto` through the real writers; returns (order_id, sample_id, report_id)."""
    staff = org["staff"]
    patient_id = patient_id or org["first_patient"]
    consent_id = dao.record_consent(staff, patient_id, "testing")
    order_id = dao.create_order(
        staff,
        patient_id=patient_id,
        test_id=org["test_id"],
        required_scope="testing",
        consent_id=consent_id,
        priority="routine",
        clinical_indication="report-list fixture",
    )
    dao.place_order(staff, order_id)
    sample_id = dao.receive_sample(staff, order_id, "blood")
    dao.record_qc(staff, sample_id, "passed")
    if upto == "order":
        return order_id, sample_id, None
    path = tmp_path / f"run{next(_counter)}.vcf"
    path.write_text(f"##fileformat=VCFv4.2\n#CHROM\tPOS\nchr1\t{next(_counter)}\n", encoding="utf-8")
    result = dao.record_pipeline_result(
        dao._create_system_session(org["org_id"]), sample_id, str(path), hashlib.sha256(path.read_bytes()).hexdigest(), _document()
    )
    report_id = result.report_id
    if upto == "draft":
        return order_id, sample_id, report_id
    dao.record_sole_signatory_claim(staff, interpretation_id=result.interpretation_id, report_id=report_id, reason="report-list fixture")
    dao.submit_for_review(staff, report_id)
    if upto == "under_review":
        return order_id, sample_id, report_id
    dao.approve_report(second_approver(dao, org), report_id)
    if upto == "approved":
        return order_id, sample_id, report_id
    dao._release_report(staff, report_id, consumer=PORTAL_RELEASE_CONSUMER, actor_id=staff.user_id)
    return order_id, sample_id, report_id


def _user(dao, conn, org, email, roles):
    user_id = dao.create_user(org["org_id"], email, PASSWORD)
    with conn.cursor() as cur:
        for role in roles:
            cur.execute(
                "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at, basis) VALUES (%s, %s, %s, %s, %s, %s)",
                (user_id, org["org_id"], role, user_id, T0, "test: report lists" if role == "Approver" else None),
            )
    conn.commit()
    return dao.login(email, org["org_id"], PASSWORD)


def _ids(page):
    return [item["report_id"] for item in page["items"]]


# ─── GET /review/reports: the data layer ───────────────────────────────────────


class TestListReports:
    def test_newest_first_with_paging_and_every_state(self, dao, world, tmp_path):
        org = world["a"]
        made = [_chain(dao, org, tmp_path, upto)[2] for upto in ("draft", "under_review", "approved", "released")]
        page = dao.list_reports(org["staff"])
        assert page["total"] == 4 and _ids(page) == list(reversed(made))
        assert [i["state"] for i in page["items"]] == ["released", "approved", "under_review", "draft"]
        first, second = dao.list_reports(org["staff"], limit="2"), dao.list_reports(org["staff"], limit="2", offset="2")
        assert _ids(first) + _ids(second) == _ids(page) and first["total"] == 4

    def test_an_item_carries_the_order_sample_and_test_and_nothing_of_the_content(self, dao, world, tmp_path):
        org = world["a"]
        order_id, sample_id, report_id = _chain(dao, org, tmp_path, "approved")
        (item,) = dao.list_reports(org["staff"])["items"]
        assert item["report_id"] == report_id and item["order_id"] == order_id and item["sample_id"] == sample_id
        assert item["test_id"] == org["test_id"] and item["priority"] == "routine"
        assert item["patient_id"] == org["first_patient"]
        assert item["approved_at"] is not None and item["is_retracted"] is False and item["has_open_disagreement"] is False
        assert set(item) == {
            "report_id", "state", "is_retracted", "created_at", "approved_at", "order_id", "sample_id", "test_id",
            "priority", "patient_id", "has_open_disagreement",
        }

    def test_filters(self, dao, conn, world, tmp_path):
        org = world["a"]
        o1, s1, draft = _chain(dao, org, tmp_path, "draft")
        _, _, released = _chain(dao, org, tmp_path, "released", patient_id=org["second_patient"])
        staff = org["staff"]
        assert _ids(dao.list_reports(staff, state="draft")) == [draft]
        assert _ids(dao.list_reports(staff, order_id=str(o1))) == [draft]
        assert _ids(dao.list_reports(staff, sample_id=str(s1))) == [draft]
        assert _ids(dao.list_reports(staff, patient_id=str(org["second_patient"]))) == [released]
        assert dao.list_reports(staff, order_id="not-a-uuid")["total"] == 0  # a malformed id names nothing
        assert dao.list_reports(staff, created_from="2000-01-01", created_to="2000-01-01")["total"] == 0
        assert dao.list_reports(staff, created_from="2000-01-01")["total"] == 2
        _retract(conn, org["org_id"], released, "report-list retraction")
        assert _ids(dao.list_reports(staff, retracted="true")) == [released]
        assert _ids(dao.list_reports(staff, retracted="false")) == [draft]
        (shown,) = [i for i in dao.list_reports(staff)["items"] if i["report_id"] == released]
        assert shown["is_retracted"] is True  # listed with the fact, not hidden (E7)

    @pytest.mark.parametrize(
        "kwargs", [{"limit": "0"}, {"limit": "201"}, {"offset": "-1"}, {"retracted": "maybe"}, {"created_from": "yesterday"}]
    )
    def test_a_malformed_parameter_is_a_value_error(self, dao, world, kwargs):
        with pytest.raises(ValueError):
            dao.list_reports(world["a"]["staff"], **kwargs)

    def test_roles(self, dao, conn, world, tmp_path):
        org = world["a"]
        _chain(dao, org, tmp_path, "approved")
        interpreter = _user(dao, conn, org, "interp@a.example", ["Interpreter"])
        auditor = _user(dao, conn, org, "audit@a.example", ["Auditor"])
        (seen,) = dao.list_reports(interpreter)["items"]
        assert seen["patient_id"] == org["first_patient"]
        (audited,) = dao.list_reports(auditor)["items"]
        assert audited["patient_id"] is None  # the key is present, the value is not shown
        # an Auditor cannot probe the hidden column through the filter
        assert dao.list_reports(auditor, patient_id=str(org["first_patient"]))["total"] == 0
        for i, role in enumerate(("Administrator", "Orderer", "Lab technician", "Legal and Privacy")):
            session = _user(dao, conn, org, f"no{i}@a.example", [role])
            with pytest.raises(AuthorizationError):
                dao.list_reports(session)
            # the role gate comes first: a malformed parameter is not reported to a caller who may not list
            with pytest.raises(AuthorizationError):
                dao.list_reports(session, limit="nonsense")

    def test_awaiting_my_approval(self, dao, conn, world, tmp_path):
        org = world["a"]
        _, _, waiting = _chain(dao, org, tmp_path, "under_review")
        _chain(dao, org, tmp_path, "draft")
        approver = second_approver(dao, org)
        assert _ids(dao.list_reports(approver, awaiting_my_approval="true")) == [waiting]
        # the preparer (who also holds Approver) is not offered their own report
        assert dao.list_reports(org["staff"], awaiting_my_approval="true")["total"] == 0
        interpreter = _user(dao, conn, org, "interp2@a.example", ["Interpreter"])
        assert dao.list_reports(interpreter, awaiting_my_approval="true")["total"] == 0  # not an Approver
        assert dao.list_reports(approver, awaiting_my_approval="false")["total"] == 2  # false means no narrowing

    def test_an_open_disagreement_is_flagged(self, dao, world, tmp_path):
        org = world["a"]
        _, _, report_id = _chain(dao, org, tmp_path, "draft")
        interp = dao.read_report_status(org["staff"], report_id)["interpretation_id"]
        dao.record_disagreement_claim(org["staff"], interp, report_id, "17:7674220:A>T", "Likely Benign", "frequency")
        (item,) = dao.list_reports(org["staff"])["items"]
        assert item["has_open_disagreement"] is True

    def test_only_the_callers_organisation(self, dao, world, tmp_path):
        a, b = world["a"], world["b"]
        _, _, in_a = _chain(dao, a, tmp_path, "approved")
        _, _, in_b = _chain(dao, b, tmp_path, "approved")
        assert _ids(dao.list_reports(a["staff"])) == [in_a]
        assert _ids(dao.list_reports(b["staff"])) == [in_b]
        assert dao.list_reports(b["staff"], order_id=str(dao.list_reports(a["staff"])["items"][0]["order_id"]))["total"] == 0

    def test_each_list_is_audited_without_details(self, dao, conn, world, tmp_path):
        org = world["a"]
        dao.list_reports(org["staff"], state="draft")
        with conn.cursor() as cur:
            cur.execute(
                "SELECT outcome, details FROM audit_log WHERE org_id = %s AND action = 'staff_report_list'", (org["org_id"],)
            )
            rows = cur.fetchall()
        assert len(rows) == 1 and rows[0][1] in (None, {}, "{}")


# ─── GET /clinic/orders/{order_id}/reports: the data layer ───────────────────────


class TestOrderReports:
    def test_an_order_with_no_report_is_an_empty_list(self, dao, world, tmp_path):
        org = world["a"]
        order_id, _, _ = _chain(dao, org, tmp_path, "order")
        assert dao.list_order_reports(org["staff"], order_id) == []

    def test_unknown_and_foreign_orders_are_none(self, dao, world, tmp_path):
        a, b = world["a"], world["b"]
        order_id, _, _ = _chain(dao, a, tmp_path, "released")
        assert dao.list_order_reports(b["staff"], order_id) is None
        assert dao.list_order_reports(a["staff"], uuid.uuid4()) is None

    def test_original_then_amendment_and_supersession(self, dao, world, tmp_path):
        org = world["a"]
        order_id, _, original = _chain(dao, org, tmp_path, "released")
        (row,) = dao.list_order_reports(org["staff"], order_id)
        assert row["report_id"] == original and row["kind"] == "original" and row["released_at"] is not None
        assert row["superseded_by"] is None
        amendment, _ = dao.create_amendment(org["staff"], original, "report-list amendment")
        rows = {r["report_id"]: r for r in dao.list_order_reports(org["staff"], order_id)}
        assert rows[amendment]["kind"] == "amendment" and rows[amendment]["state"] == "draft"
        assert rows[original]["superseded_by"] is None  # R3: a draft amendment supersedes nothing
        interp = dao.read_report_status(org["staff"], amendment)["interpretation_id"]
        dao.record_sole_signatory_claim(org["staff"], interpretation_id=interp, report_id=amendment, reason="amendment fixture")
        dao.submit_for_review(org["staff"], amendment)
        dao.approve_report(second_approver(dao, org), amendment)
        rows = {r["report_id"]: r for r in dao.list_order_reports(org["staff"], order_id)}
        assert rows[original]["superseded_by"] == amendment
        assert [r["report_id"] for r in dao.list_order_reports(org["staff"], order_id)] == [original, amendment]

    def test_roles(self, dao, conn, world, tmp_path):
        org = world["a"]
        order_id, _, report_id = _chain(dao, org, tmp_path, "approved")
        for i, role in enumerate(("Orderer", "Lab technician", "Interpreter", "Approver", "Auditor")):
            session = _user(dao, conn, org, f"yes{i}@a.example", [role])
            assert [r["report_id"] for r in dao.list_order_reports(session, order_id)] == [report_id]
        for i, role in enumerate(("Administrator", "Legal and Privacy")):
            session = _user(dao, conn, org, f"nope{i}@a.example", [role])
            with pytest.raises(AuthorizationError):
                dao.list_order_reports(session, order_id)


# ─── over HTTP ─────────────────────────────────────────────────────────────────


class TestOverHttp:
    def test_the_report_list(self, client, dao, world, tmp_path):
        org = world["a"]
        order_id, _, report_id = _chain(dao, org, tmp_path, "approved")
        cookie = _staff_login(client, org["org_id"], org["staff_email"])
        response = client.get("/review/reports", params={"state": "approved"}, cookies={STAFF_COOKIE: cookie})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["total"] == 1 and body["limit"] == 50 and body["offset"] == 0
        assert body["items"][0]["report_id"] == str(report_id) and body["items"][0]["order_id"] == str(order_id)
        bad = client.get("/review/reports", params={"limit": "0"}, cookies={STAFF_COOKIE: cookie})
        assert bad.status_code == 400
        assert client.get("/review/reports").status_code == 401

    def test_the_order_reports(self, client, dao, world, tmp_path):
        a, b = world["a"], world["b"]
        order_id, _, report_id = _chain(dao, a, tmp_path, "released")
        cookie = _staff_login(client, a["org_id"], a["staff_email"])
        response = client.get(f"/clinic/orders/{order_id}/reports", cookies={STAFF_COOKIE: cookie})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["order_id"] == str(order_id) and [r["report_id"] for r in body["reports"]] == [str(report_id)]
        assert body["reports"][0]["kind"] == "original" and body["reports"][0]["released_at"]
        cookie_b = _staff_login(client, b["org_id"], b["staff_email"])
        foreign = client.get(f"/clinic/orders/{order_id}/reports", cookies={STAFF_COOKIE: cookie_b})
        invented = client.get(f"/clinic/orders/{uuid.uuid4()}/reports", cookies={STAFF_COOKIE: cookie_b})
        malformed = client.get("/clinic/orders/not-a-uuid/reports", cookies={STAFF_COOKIE: cookie_b})
        assert foreign.status_code == invented.status_code == malformed.status_code == 404
        assert foreign.content == invented.content == malformed.content
        assert client.get(f"/clinic/orders/{order_id}/reports").status_code == 401
