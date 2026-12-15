# ruff: noqa: F811
"""
Closure sprint, DATA-16 and RPT-19 (FOUNDER DECISIONS, FINAL): a withdrawn (retracted) report is removed from patient access and
replaced by a withdrawal notice; the internal history is preserved and never altered.

TWO SEPARATE REQUIREMENTS, TESTED SEPARATELY (the class names say which):

  DATA-16  ACCESS REMOVAL AND PRESERVATION. After retraction the patient can no longer list the report as a normal report, read
           it, see it in the trend, the order stage or the genome list, or reach it by a bookmarked / previously issued URL or a
           typed id -- in the SAME session, on the NEXT request. Nothing historical is altered or deleted: stored rows are
           byte-identical, the content hash is unchanged and still verifies, staff still read the original, and the audit log
           only grows. Tenant and patient isolation hold exactly as before.

  RPT-19   WHAT THE PATIENT IS SHOWN INSTEAD. One fixed notice (the report was withdrawn by the laboratory and is no longer valid;
           contact the laboratory or clinician) with only the report id, the first release date and the withdrawal date. No
           finding, classification, variant, gene, interpretation text, hash, approver, retractor, reason or replacement id.

WHAT "RETRACTED" MEANS IN THIS SCHEMA (measured, see clinical/data_access.py above `_PORTAL_REPORT_WITHDRAWN_SQL`): the retraction
machinery writes ONE row in `report_retractions` per report (retract_report, ruling E5) and touches nothing else -- the approved
`reports` row, its hash and its release events stay as they were. `tombstoned_at` is a separate column (retention); it is NOT the
retraction, but a tombstoned report, interpretation, VCF or portal release is also no longer something a patient may be given, so the
portal treats every one of those recorded signals as a withdrawal. The signal-by-signal rows are in the parametrized test below.

HOW RETRACTION IS CREATED HERE: through the real writer, `DataAccess.retract_report`, behind its own Approver gate (the fixture
staff account holds Approver). Only tombstones are stamped by SQL, because `clinical_app` is REVOKED from writing them.
"""

import ast
import datetime as dt
import json
import pathlib
import uuid

import pytest

from clinical.data_access import portal_report_is_withdrawn
from clinical.tests import test_w136_trends_retraction as w136
from clinical.tests.test_w136_trends_retraction import (  # noqa: F401  (fixtures and helpers)
    PASSWORD,
    PATIENT_COOKIE,
    STAFF_COOKIE,
    T0,
    THE_REFUSAL,
    _amend,
    _pipeline,
    _portal_login,
    _staff_login,
    _tombstone,
    client,
    clinical_dsn,
    conn,
    dao,
    reset_the_login_throttle,
    vcf,
    world,
)

# ─── distinctive values: finding something here in a patient response is a leak, never a coincidence ──────────────────────────
GENE = "BRCA1-w19-gene-must-never-reach-a-patient"
HGVS = "c.5266dupC-w19-variant-must-never-reach-a-patient"
CLASSIFICATION = "Pathogenic-w19-classification-must-never-reach-a-patient"
INTERPRETATION_TEXT = "w19-interpretation-text-must-never-reach-a-patient"
MODEL_VERSION = "w19-model-version-must-never-reach-a-patient"
REASON = "w19-retraction-reason-must-never-reach-a-patient"
RUN_DOCUMENT = {
    "variants": [
        {
            "chrom": "1",
            "pos": 1000,
            "ref": "A",
            "alt": "T",
            "gene": GENE,
            "hgvs": HGVS,
            "candidate_interpretation": {"acmg": {"classification": CLASSIFICATION, "summary": INTERPRETATION_TEXT}},
        }
    ],
    "model_version": MODEL_VERSION,
    "run_complete": True,
}
FORBIDDEN_TEXT = (GENE, HGVS, CLASSIFICATION, INTERPRETATION_TEXT, MODEL_VERSION, REASON)
FORBIDDEN_WORDS = (
    "retracted_by",
    "retracted_at",
    "retracted_from_state",
    "replacement",
    "reason",
    "approver",
    "content_hash",
)

WITHDRAWN_KEYS = {"status", "report_id", "released_at", "withdrawn_at", "notice"}
WITHDRAWAL_ACTION = "portal_withdrawn_report_read"
INVENTED_ID = uuid.UUID("5d7e1c10-93a4-4b3e-8f21-0c6a7b9d2e44")


@pytest.fixture(autouse=True)
def _distinctive_findings(monkeypatch):
    """Every report built in this file carries the distinctive findings above in its raw run document."""
    monkeypatch.setattr(w136, "RUN_DOCUMENT", RUN_DOCUMENT)


# ─── helpers ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────


def _retract(dao, conn, org, report_id, replacement=None, reason=REASON):
    """The REAL verb, then commit. Returns the retraction id."""
    retraction_id = dao.retract_report(org["staff"], report_id, reason, replacement)
    conn.commit()
    return retraction_id


def _get(client, cookie, path):
    return client.get(path, cookies={PATIENT_COOKIE: cookie} if cookie else {})


def _listed(client, cookie):
    response = _get(client, cookie, "/portal/me/reports")
    assert response.status_code == 200, response.text
    return response.json()


def _trend_ids(client, cookie):
    response = _get(client, cookie, "/portal/me/trends")
    assert response.status_code == 200, response.text
    return [p["report_id"] for p in response.json()]


def _stage(client, cookie, order_id, stage="report"):
    response = _get(client, cookie, "/portal/me/tests")
    assert response.status_code == 200, response.text
    (order,) = [o for o in response.json() if o["order_id"] == str(order_id)]
    return {s["stage"]: s["state"] for s in order["stages"]}[stage]


def _db_one(conn, sql, params=()):
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchone()


def _audit_rows(conn, org_id, action=WITHDRAWAL_ACTION):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT log_id, org_id, user_id, action, resource_type, resource_id, outcome, details FROM audit_log "
            "WHERE action = %s AND org_id = %s ORDER BY log_id",
            (action, org_id),
        )
        return cur.fetchall()


def _assert_no_clinical_content(raw, *extra):
    """The forbidden-content scan, over the FULL serialised response (bytes), as the brief requires."""
    text = raw.decode() if isinstance(raw, bytes) else raw
    for needle in FORBIDDEN_TEXT + tuple(str(e) for e in extra):
        assert needle not in text, f"{needle!r} reached a patient response: {text}"
    # `cancellation_reason` is the words the hospital chose for the patient when it cancelled an ORDER (migration 0041): not a retraction reason.
    scanned = text.lower().replace("cancellation_reason", "")
    for word in FORBIDDEN_WORDS:
        assert word not in scanned, f"{word!r} appears in a patient response: {text}"


def _clinical_ids(conn, org, report_id):
    """Every identifier / value of the withdrawn report that must NOT appear in a patient's notice."""
    row = _db_one(
        conn,
        "SELECT r.interpretation_id, r.content_hash, r.approver_id, r.created_by, u.email, i.vcf_id "
        "FROM reports r JOIN interpretations i ON i.org_id = r.org_id AND i.id = r.interpretation_id "
        "JOIN users u ON u.org_id = r.org_id AND u.user_id = r.approver_id "
        "WHERE r.org_id = %s AND r.id = %s",
        (org["org_id"], report_id),
    )
    return [str(v) for v in row if v is not None]


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# DATA-16  ACCESS REMOVAL
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestData16TheTimelineReleasedThenRetractedThenGone:
    def test_the_same_session_loses_access_on_the_next_request_on_every_portal_route(
        self, client, dao, conn, world, vcf
    ):
        org = world["a"]
        kept = _pipeline(dao, org, org["first_patient"], vcf, "released")
        gone = _pipeline(dao, org, org["first_patient"], vcf, "released")
        conn.commit()
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        link = (
            f"/portal/me/reports/{gone['report_id']}"  # the URL the patient bookmarked / was sent BEFORE the withdrawal
        )

        # ── before: both reports are ordinary reports on every route
        before = _listed(client, cookie)
        assert {r["report_id"] for r in before} == {str(kept["report_id"]), str(gone["report_id"])}
        assert all("status" not in r and r["is_retracted"] is False for r in before), before
        assert _get(client, cookie, link).status_code == 200
        assert sorted(_trend_ids(client, cookie)) == sorted([str(kept["report_id"]), str(gone["report_id"])])
        assert _stage(client, cookie, gone["order_id"]) == "completed"
        session = dao.patient_login(org["first_email"], org["org_id"], PASSWORD)
        assert sorted(rid for g in dao.list_my_genome_analyses(session) for rid in g["report_ids"]) == sorted(
            [kept["report_id"], gone["report_id"]]
        )

        # ── the laboratory retracts one report. NOBODY logs out, nothing is refreshed.
        _retract(dao, conn, org, gone["report_id"])

        # ── after, same cookie, next request
        after = {r["report_id"]: r for r in _listed(client, cookie)}
        assert set(after) == {str(kept["report_id"]), str(gone["report_id"])}, (
            "the withdrawn report must still be ACCOUNTED for"
        )
        assert "status" not in after[str(kept["report_id"])], "the report that stands changed shape"
        assert after[str(gone["report_id"])]["status"] == "withdrawn"
        assert set(after[str(gone["report_id"])]) == WITHDRAWN_KEYS, after[str(gone["report_id"])]
        detail = _get(client, cookie, link)  # the cached link answers the withdrawal, never the report
        assert detail.status_code == 410, detail.text
        assert detail.json() == after[str(gone["report_id"])]
        assert _get(client, cookie, f"/portal/me/reports/{kept['report_id']}").status_code == 200
        assert _trend_ids(client, cookie) == [str(kept["report_id"])]
        assert _stage(client, cookie, gone["order_id"]) == "not_started", (
            "the order still claims a valid report was issued"
        )
        assert _stage(client, cookie, kept["order_id"]) == "completed"
        assert [rid for g in dao.list_my_genome_analyses(session) for rid in g["report_ids"]] == [kept["report_id"]]
        # the session that was valid before is still valid for everything that stands
        assert _get(client, cookie, "/portal/me").status_code == 200

    def test_a_typed_id_gets_the_same_outcome_as_the_link(self, client, dao, conn, world, vcf):
        org = world["a"]
        run = _pipeline(dao, org, org["first_patient"], vcf, "released")
        conn.commit()
        _retract(dao, conn, org, run["report_id"])
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        for variant in (str(run["report_id"]), str(run["report_id"]).upper(), "not-a-report-id"):
            response = _get(client, cookie, f"/portal/me/reports/{variant}")
            if variant == "not-a-report-id":
                assert (response.status_code, response.content) == THE_REFUSAL  # malformed ids are the existing refusal
            else:
                assert response.status_code == 410 and response.json()["report_id"] == str(run["report_id"])

    def test_the_dao_methods_answer_the_withdrawal_and_never_the_report(self, dao, conn, world, vcf):
        org = world["a"]
        run = _pipeline(dao, org, org["first_patient"], vcf, "released")
        conn.commit()
        session = dao.patient_login(org["first_email"], org["org_id"], PASSWORD)
        assert "order_id" in dao.get_my_released_report(session, run["report_id"])
        _retract(dao, conn, org, run["report_id"])
        item = dao.get_my_released_report(session, run["report_id"])
        assert portal_report_is_withdrawn(item)
        assert set(item) == {"status", "report_id", "released_at", "withdrawn_at"}, item
        assert dao.list_my_released_reports(session) == [item]
        assert dao.list_my_report_trend(session) == [] and dao.list_my_genome_analyses(session) == []


class TestData16EveryRecordedSignalWithdraws:
    @pytest.mark.parametrize(
        "signal",
        ["retraction", "report_tombstone", "interpretation_tombstone", "vcf_tombstone", "portal_release_tombstone"],
    )
    def test_each_signal_withdraws_the_report_on_every_route_and_leaves_its_neighbour_alone(
        self, signal, client, dao, conn, world, vcf
    ):
        org = world["a"]
        neighbour = _pipeline(dao, org, org["first_patient"], vcf, "released")
        target = _pipeline(dao, org, org["first_patient"], vcf, "released")
        conn.commit()
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        assert len(_listed(client, cookie)) == 2

        if signal == "retraction":
            _retract(dao, conn, org, target["report_id"])
            expected_date = _db_one(
                conn,
                "SELECT retracted_at FROM report_retractions WHERE org_id = %s AND report_id = %s",
                (org["org_id"], target["report_id"]),
            )[0]
        else:
            with conn.cursor() as cur:
                cur.execute("SELECT user_id FROM users WHERE org_id = %s LIMIT 1", (org["org_id"],))
                actor = cur.fetchone()[0]
                statements = {
                    "report_tombstone": ("reports", "id = %s"),
                    "portal_release_tombstone": ("release_events", "report_id = %s"),
                }
                if signal in statements:
                    table, where = statements[signal]
                    cur.execute(
                        f"UPDATE {table} SET tombstoned_at = %s, tombstoned_by = %s WHERE org_id = %s AND {where}",  # noqa: S608
                        (T0, actor, org["org_id"], target["report_id"]),
                    )
                elif signal == "interpretation_tombstone":
                    cur.execute(
                        "UPDATE interpretations SET tombstoned_at = %s, tombstoned_by = %s WHERE org_id = %s AND id = %s",
                        (T0, actor, org["org_id"], target["interpretation_id"]),
                    )
                else:
                    cur.execute(
                        "UPDATE vcfs SET tombstoned_at = %s, tombstoned_by = %s WHERE org_id = %s AND id = "
                        "(SELECT vcf_id FROM interpretations WHERE org_id = %s AND id = %s)",
                        (T0, actor, org["org_id"], org["org_id"], target["interpretation_id"]),
                    )
            conn.commit()
            expected_date = T0

        listed = {r["report_id"]: r for r in _listed(client, cookie)}
        assert listed[str(target["report_id"])]["status"] == "withdrawn", signal
        assert "status" not in listed[str(neighbour["report_id"])], signal
        assert dt.datetime.fromisoformat(listed[str(target["report_id"])]["withdrawn_at"]) == expected_date, signal
        assert _get(client, cookie, f"/portal/me/reports/{target['report_id']}").status_code == 410, signal
        assert _get(client, cookie, f"/portal/me/reports/{neighbour['report_id']}").status_code == 200, signal
        assert _trend_ids(client, cookie) == [str(neighbour["report_id"])], signal
        assert _stage(client, cookie, target["order_id"]) == "not_started", signal


class TestData16NoPortalRouteCanEmitAWithdrawnReportOrAnArtefact:
    ROUTES = {
        "/portal/me/reports",
        "/portal/me/reports/{report_id}",
        "/portal/me/trends",
        "/portal/me/tests",
        "/portal/me",
        "/portal/me/account",
        "/portal/me/test-details",
        "/portal/me/consents",
        "/portal/logout",
        "/portal/me/genome/chromosomes",
        "/portal/me/genome/chromosomes/{name}",
        # INDIA-READINESS / DPDP s.11: counts and recipients only, never a report id or content. Covered by the withdrawal-adjacent
        # routes read back in `test_the_serialised_responses_carry_no_finding_classification_variant_gene_text_hash_approver_or_reason`.
        "/portal/me/data-summary",
        # INDIA-READINESS / DPDP ss.12-14: the patient's own requests and the replies; never a report id or content. Read back below.
        "/portal/me/requests",
    }

    def test_the_census_only_two_modules_serve_a_patient_session_and_every_route_is_one_this_file_covers(self):
        clinical = pathlib.Path(__file__).resolve().parent.parent
        serving = {}
        for path in sorted(clinical.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            prefix = ""
            routers = {}
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
                    func = getattr(node.value.func, "id", "")
                    if func == "APIRouter":
                        for kw in node.value.keywords:
                            if kw.arg == "prefix" and isinstance(kw.value, ast.Constant):
                                prefix = kw.value.value
                        for target in node.targets:
                            if isinstance(target, ast.Name):
                                routers[target.id] = prefix
                                prefix = ""
            for node in ast.walk(tree):
                if not isinstance(node, ast.FunctionDef):
                    continue
                source = ast.unparse(node.args)
                if "_get_patient_session" not in source:
                    continue
                for deco in node.decorator_list:
                    if (
                        isinstance(deco, ast.Call)
                        and isinstance(deco.func, ast.Attribute)
                        and isinstance(deco.func.value, ast.Name)
                        and deco.args
                        and isinstance(deco.args[0], ast.Constant)
                    ):
                        serving.setdefault(path.name, set()).add(
                            routers.get(deco.func.value.id, "") + deco.args[0].value
                        )
        # `credential_endpoints.py` serves the patient's own password change (`/portal/password`): a credential route that returns
        # no report, tested by its own file. Any OTHER module, or any other route here, fails this census and must be covered.
        assert set(serving) <= {"portal_endpoints.py", "genome_endpoints.py", "credential_endpoints.py"}, serving
        assert {"portal_endpoints.py", "genome_endpoints.py"} <= set(serving), serving
        every = set().union(*serving.values())
        # `/portal/me/request-timelines` publishes the organisation's per-type deadlines for patient requests: policy text, no report and no
        # patient record (its own file, test_india_request_deadlines.py, proves it is served only to a patient session).
        # `/portal/me/tests/{order_id}/cancellation-requests` (migration 0039) records the patient's request to cancel one of their own orders: it
        # returns the request record, never a report or an artefact (its own file, test_order_cancellation_requests.py, proves the isolation).
        assert every <= self.ROUTES | {
            "/portal/password",
            "/portal/me/request-timelines",
            "/portal/me/tests/{order_id}/cancellation-requests",
            # Migration 0040 (option B1): the sealed plain-language summary of one released report. Fixed sentences only, off by default, one
            # anonymous refusal for every miss, and a withdrawn report is refused (test_patient_report_summary.py proves each).
            "/portal/me/reports/{report_id}/summary",
            # The same sealed summary laid out as a PDF for the patient to keep (the patient's downloadable report). The same gate and audited read
            # as `/summary`; never a final signed artefact (test_patient_report_summary.py::TestTheDownloadablePdf proves each).
            "/portal/me/reports/{report_id}/document",
            # The patient's own mobile number for text-message sign-in codes: a credential route like `/portal/password`; no report, no artefact.
            "/portal/phone",
            "/portal/phone/confirm",
            # The owner's permission for that change: a code to the CURRENT number or e-mail address, and its return.
            "/portal/phone/authorise",
            "/portal/phone/authorise/confirm",
            # INDIA PRIVACY (migration 0060): the data contact, the privacy notice, the patient's erasure and their breach notices. Policy text
            # and the patient's own notices only: no report, no artefact (test_india_privacy_defaults.py).
            "/portal/me/data-contact",
            "/portal/me/consent-notice",
            "/portal/me/erasure",
            "/portal/me/breach-notices",
        }, (
            f"a patient route this file does not cover: {sorted(every - self.ROUTES)}"
        )
        # the artefact routes are staff routes: none of them is in the patient set
        assert not [p for p in every if "final-report" in p or "artifact" in p or "download" in p or "/pdf" in p], every

    @pytest.mark.parametrize("state", ["standing", "withdrawn"])
    def test_a_patient_session_cannot_download_any_final_artefact_before_or_after_withdrawal(
        self, state, client, dao, conn, world, vcf
    ):
        org = world["a"]
        run = _pipeline(dao, org, org["first_patient"], vcf, "released")
        conn.commit()
        if state == "withdrawn":
            _retract(dao, conn, org, run["report_id"])
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        for kind in ("results-json", "full-pdf", "short-pdf"):
            for jar in ({PATIENT_COOKIE: cookie}, {STAFF_COOKIE: cookie}):
                response = client.get(f"/review/reports/{run['report_id']}/final-report/{kind}", cookies=jar)
                assert response.status_code in (401, 403), (kind, state, response.status_code)
                _assert_no_clinical_content(response.content)
            record = client.get(
                f"/review/reports/{run['report_id']}/final-report-record", cookies={PATIENT_COOKIE: cookie}
            )
            assert record.status_code in (401, 403)

    def test_the_genome_routes_exclude_a_withdrawn_report_too(self, client, dao, conn, world, vcf):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        from clinical.genome_endpoints import portal_genome_router

        app = FastAPI()
        app.include_router(portal_genome_router)
        genome = TestClient(app, client=("203.0.113.30", 45678))
        org = world["a"]
        kept = _pipeline(dao, org, org["first_patient"], vcf, "released")
        gone = _pipeline(dao, org, org["first_patient"], vcf, "released")
        conn.commit()
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        before = genome.get("/portal/me/genome/chromosomes", cookies={PATIENT_COOKIE: cookie})
        assert before.status_code == 200, before.text
        assert sorted(r for a in before.json()["analyses"] for r in a["report_ids"]) == sorted(
            [str(kept["report_id"]), str(gone["report_id"])]
        )
        _retract(dao, conn, org, gone["report_id"])
        for path in ("/portal/me/genome/chromosomes", "/portal/me/genome/chromosomes/1"):
            after = genome.get(path, cookies={PATIENT_COOKIE: cookie})
            assert after.status_code == 200, after.text
            assert [r for a in after.json()["analyses"] for r in a["report_ids"]] == [str(kept["report_id"])]
            assert str(gone["report_id"]) not in after.text
            # (the genome payload carries its own fixed static prose, which says "reason"; so only the forbidden VALUES are scanned)
            for needle in FORBIDDEN_TEXT:
                assert needle not in after.text, needle
        # no cookie: the existing refusal, before and after
        unauth = genome.get("/portal/me/genome/chromosomes")
        assert (unauth.status_code, unauth.content) == THE_REFUSAL


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# DATA-16  ISOLATION: unauthorised access before and after, other patient, other organisation
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestData16IsolationAndUnauthorisedAccessBeforeAndAfter:
    @pytest.mark.parametrize("withdrawn", [False, True])
    def test_no_cookie_a_staff_cookie_another_patient_and_another_organisation_all_get_what_an_invented_id_gets(
        self, withdrawn, client, dao, conn, world, vcf
    ):
        a, b = world["a"], world["b"]
        mine = _pipeline(dao, a, a["first_patient"], vcf, "released")
        theirs_same_org = _pipeline(dao, a, a["second_patient"], vcf, "released")
        b_own = _pipeline(dao, b, b["first_patient"], vcf, "released")
        conn.commit()
        if withdrawn:
            _retract(dao, conn, a, mine["report_id"])
            _retract(dao, conn, a, theirs_same_org["report_id"])
        other_patient = _portal_login(client, a["org_id"], a["second_email"])
        other_org_same_email = _portal_login(client, b["org_id"], b["first_email"])
        staff_cookie = _staff_login(client, a["org_id"], a["staff_email"])
        link = f"/portal/me/reports/{mine['report_id']}"
        invented = f"/portal/me/reports/{INVENTED_ID}"

        # nobody else (no cookie, a staff cookie in either slot, another organisation's patient) is told anything about it
        for who, kwargs in (
            ("no cookie", {}),
            ("staff cookie as the portal cookie", {"cookies": {PATIENT_COOKIE: staff_cookie}}),
            ("staff cookie in its own slot", {"cookies": {STAFF_COOKIE: staff_cookie}}),
            (
                "another organisation's patient with the same e-mail",
                {"cookies": {PATIENT_COOKIE: other_org_same_email}},
            ),
        ):
            for path in (link, "/portal/me/reports", "/portal/me/trends"):
                response = client.get(path, **kwargs)
                if who.startswith("another organisation") and path != link:
                    assert response.status_code == 200 and str(mine["report_id"]) not in response.text, (who, path)
                    continue
                assert (response.status_code, response.content) == THE_REFUSAL, (who, path, response.text)
            assert client.get(invented, **kwargs).content == client.get(link, **kwargs).content, who

        # another patient of the SAME organisation: the withdrawn id is exactly as unknown as an invented one
        invented_answer = client.get(invented, cookies={PATIENT_COOKIE: other_patient})
        theirs_answer = client.get(link, cookies={PATIENT_COOKIE: other_patient})
        assert (invented_answer.status_code, invented_answer.content) == THE_REFUSAL
        assert (theirs_answer.status_code, theirs_answer.content) == (
            invented_answer.status_code,
            invented_answer.content,
        )
        assert (
            str(mine["report_id"]) not in client.get("/portal/me/reports", cookies={PATIENT_COOKIE: other_patient}).text
        )

        # and the other organisation's patient sees only their own report, untouched by A's withdrawal
        b_view = _get(client, other_org_same_email, "/portal/me/reports").json()
        assert [r["report_id"] for r in b_view] == [str(b_own["report_id"])] and "status" not in b_view[0]
        b_cross = client.get(link, cookies={PATIENT_COOKIE: other_org_same_email})
        assert (b_cross.status_code, b_cross.content) == (invented_answer.status_code, invented_answer.content)

    def test_a_withdrawal_in_one_organisation_never_changes_the_other_organisations_answers(
        self, client, dao, conn, world, vcf
    ):
        a, b = world["a"], world["b"]
        _pipeline(dao, a, a["first_patient"], vcf, "released")
        b_run = _pipeline(dao, b, b["first_patient"], vcf, "released")
        conn.commit()
        b_cookie = _portal_login(client, b["org_id"], b["first_email"])
        paths = (
            "/portal/me/reports",
            f"/portal/me/reports/{b_run['report_id']}",
            "/portal/me/trends",
            "/portal/me/tests",
        )
        before = {p: _get(client, b_cookie, p).content for p in paths}
        _retract(dao, conn, a, _db_one(conn, "SELECT id FROM reports WHERE org_id = %s", (a["org_id"],))[0])
        assert {p: _get(client, b_cookie, p).content for p in paths} == before

    def test_the_dao_refuses_a_staff_session_on_every_report_reader_before_and_after(self, dao, conn, world, vcf):
        from clinical.data_access import AuthorizationError

        org = world["a"]
        run = _pipeline(dao, org, org["first_patient"], vcf, "released")
        conn.commit()
        for phase in ("before", "after"):
            for call in (
                lambda: dao.list_my_released_reports(org["staff"]),
                lambda: dao.get_my_released_report(org["staff"], run["report_id"]),
                lambda: dao.list_my_report_trend(org["staff"]),
                lambda: dao.list_my_genome_analyses(org["staff"]),
                lambda: dao.list_my_test_orders(org["staff"]),
            ):
                with pytest.raises(AuthorizationError):
                    call()
            if phase == "before":
                _retract(dao, conn, org, run["report_id"])


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# DATA-16  PRESERVATION: nothing historical is altered, deleted or made unreadable to staff
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════

HISTORY_TABLES = (
    "reports",
    "interpretations",
    "vcfs",
    "release_events",
    "report_retractions",
    "retraction_notifications",
    "amendments",
    "reviewer_claims",
)


def _snapshot(conn):
    """Every stored row of the history tables, as comparable text, plus the audit log by log_id."""
    snap = {}
    with conn.cursor() as cur:
        for table in HISTORY_TABLES:
            cur.execute(f"SELECT t::text FROM {table} t ORDER BY 1")  # noqa: S608 -- constant table names
            snap[table] = [r[0] for r in cur.fetchall()]
        cur.execute("SELECT a::text FROM audit_log a ORDER BY log_id")
        snap["audit_log"] = [r[0] for r in cur.fetchall()]
    conn.rollback()
    return snap


class TestData16HistoryIsPreservedAndNeverAltered:
    def _drive_every_patient_access(self, client, org, run, other_cookie):
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        for path in (
            "/portal/me/reports",
            f"/portal/me/reports/{run['report_id']}",
            f"/portal/me/reports/{run['report_id']}",
            "/portal/me/trends",
            "/portal/me/tests",
            "/portal/me",
        ):
            _get(client, cookie, path)
        client.get(f"/portal/me/reports/{run['report_id']}")  # unauthenticated
        client.get(
            f"/portal/me/reports/{run['report_id']}", cookies={PATIENT_COOKIE: other_cookie}
        )  # another org's patient
        return cookie

    def test_stored_rows_are_byte_identical_and_the_audit_log_only_grows(self, client, dao, conn, world, vcf):
        a, b = world["a"], world["b"]
        run = _pipeline(dao, a, a["first_patient"], vcf, "released")
        _pipeline(dao, a, a["first_patient"], vcf, "released")
        _pipeline(dao, b, b["first_patient"], vcf, "released")
        conn.commit()
        _retract(dao, conn, a, run["report_id"])
        other = _portal_login(client, b["org_id"], b["first_email"])
        hash_before = _db_one(
            conn, "SELECT content_hash FROM reports WHERE org_id = %s AND id = %s", (a["org_id"], run["report_id"])
        )[0]
        before = _snapshot(conn)

        self._drive_every_patient_access(client, a, run, other)
        session = dao.patient_login(a["first_email"], a["org_id"], PASSWORD)
        dao.list_my_released_reports(session)
        dao.get_my_released_report(session, run["report_id"])
        dao.list_my_report_trend(session)
        dao.list_my_genome_analyses(session)
        conn.commit()

        after = _snapshot(conn)
        for table in HISTORY_TABLES:
            assert after[table] == before[table], f"{table} was altered by patient access to a withdrawn report"
        assert after["audit_log"][: len(before["audit_log"])] == before["audit_log"], (
            "an audit row was altered or removed"
        )
        assert len(after["audit_log"]) > len(before["audit_log"])
        assert (
            _db_one(
                conn, "SELECT content_hash FROM reports WHERE org_id = %s AND id = %s", (a["org_id"], run["report_id"])
            )[0]
            == hash_before
        )
        # the retraction itself changed nothing but ADDED its own rows: the report row is still the approved-then-released one
        row = _db_one(
            conn,
            "SELECT state, approved_at IS NOT NULL, tombstoned_at FROM reports WHERE org_id = %s AND id = %s",
            (a["org_id"], run["report_id"]),
        )
        assert row == ("released", True, None)

    def test_the_content_hash_still_verifies_and_staff_still_read_the_original_report_and_its_findings(
        self, client, dao, conn, world, vcf
    ):
        org = world["a"]
        run = _pipeline(dao, org, org["first_patient"], vcf, "released")
        conn.commit()
        staff = org["staff"]
        original = dao.get_report(staff, run["report_id"])
        assert dao.verify_report_integrity(staff, run["report_id"]) is True

        _retract(dao, conn, org, run["report_id"])
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        _get(client, cookie, f"/portal/me/reports/{run['report_id']}")

        assert dao.verify_report_integrity(staff, run["report_id"]) is True, (
            "withdrawal must not break the signed content hash"
        )
        after = dao.get_report(staff, run["report_id"])
        assert after is not None and original is not None
        assert {k: v for k, v in after.items() if k != "is_retracted"} == {
            k: v for k, v in original.items() if k != "is_retracted"
        }
        assert after["is_retracted"] is True and after["state"] == "released"
        document = dao.get_interpretation(staff, run["interpretation_id"])
        assert GENE in json.dumps(document, default=str), "the internal record lost the findings"

    def test_the_patient_read_path_issues_no_update_or_delete_and_inserts_only_audit_rows(
        self, dao, conn, world, vcf, monkeypatch
    ):
        org = world["a"]
        run = _pipeline(dao, org, org["first_patient"], vcf, "released")
        conn.commit()
        _retract(dao, conn, org, run["report_id"])
        session = dao.patient_login(org["first_email"], org["org_id"], PASSWORD)
        seen = []
        for name in ("_query", "_query_one", "_execute"):
            real = getattr(dao, name)

            def spy(sql, params=(), _real=real):
                seen.append(" ".join(str(sql).split()))
                return _real(sql, params)

            monkeypatch.setattr(dao, name, spy)
        dao.list_my_released_reports(session)
        dao.get_my_released_report(session, run["report_id"])
        dao.list_my_report_trend(session)
        dao.list_my_genome_analyses(session)
        dao.list_my_test_orders(session)
        writes = [s for s in seen if s.split(" ", 1)[0].upper() in ("UPDATE", "DELETE", "INSERT", "TRUNCATE")]
        assert writes, "the spy saw no write at all: the audit insert is expected, so the spy is broken"
        assert all(s.startswith("INSERT INTO audit_log") for s in writes), writes

    def test_the_portal_methods_contain_no_update_or_delete_statement(self):
        import clinical.data_access as module

        tree = ast.parse(pathlib.Path(module.__file__).read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "DataAccess")
        names = {
            "list_my_released_reports",
            "get_my_released_report",
            "list_my_report_trend",
            "list_my_genome_analyses",
            "_audit_portal_withdrawn_reads",
        }
        methods = [n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name in names]
        assert len(methods) == len(names)
        for method in methods:
            for node in ast.walk(method):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    assert "UPDATE " not in node.value and "DELETE FROM" not in node.value, (method.name, node.value)

    def test_the_retraction_record_and_the_notification_debts_are_untouched_by_patient_access(
        self, client, dao, conn, world, vcf
    ):
        org = world["a"]
        run = _pipeline(dao, org, org["first_patient"], vcf, "released")
        conn.commit()
        retraction_id = _retract(dao, conn, org, run["report_id"], replacement=None)
        before = _snapshot(conn)
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        for _ in range(3):
            _get(client, cookie, f"/portal/me/reports/{run['report_id']}")
        after = _snapshot(conn)
        assert after["report_retractions"] == before["report_retractions"] and len(after["report_retractions"]) == 1
        assert (
            after["retraction_notifications"] == before["retraction_notifications"]
            and after["retraction_notifications"]
        )
        assert str(retraction_id) in after["report_retractions"][0]


class TestData16WithdrawnAccessIsAudited:
    def test_a_standing_report_writes_no_withdrawal_row_and_a_withdrawn_one_writes_one_per_request(
        self, client, dao, conn, world, vcf
    ):
        org = world["a"]
        kept = _pipeline(dao, org, org["first_patient"], vcf, "released")
        gone = _pipeline(dao, org, org["first_patient"], vcf, "released")
        conn.commit()
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        _get(client, cookie, "/portal/me/reports")
        _get(client, cookie, f"/portal/me/reports/{gone['report_id']}")
        assert _audit_rows(conn, org["org_id"]) == [], "reading a report that stands must not write a withdrawal row"

        _retract(dao, conn, org, gone["report_id"])
        _get(client, cookie, f"/portal/me/reports/{kept['report_id']}")  # standing: still nothing
        assert _audit_rows(conn, org["org_id"]) == []
        _get(client, cookie, f"/portal/me/reports/{gone['report_id']}")  # detail
        _get(client, cookie, f"/portal/me/reports/{gone['report_id']}")  # detail again: every request is recorded
        _get(client, cookie, "/portal/me/reports")  # list: one row for the withdrawn report it presents
        rows = _audit_rows(conn, org["org_id"])
        assert len(rows) == 3, rows
        patient_id = str(org["first_patient"])
        for log_id, org_id, user_id, action, resource_type, resource_id, outcome, details in rows:
            assert (org_id, user_id, action, resource_type, resource_id, outcome) == (
                org["org_id"],
                None,
                WITHDRAWAL_ACTION,
                "report",
                str(gone["report_id"]),
                "denied",
            )
            assert details["patient_id"] == patient_id and set(details) == {"surface", "patient_id"}, details
        assert sorted(r[7]["surface"] for r in rows) == ["detail", "detail", "list"]
        # the staff Auditor reads exactly these rows through the real reader
        read = dao.read_audit(org["staff"], actions=[WITHDRAWAL_ACTION])
        assert len(read) == 3

    def test_the_audit_rows_carry_no_clinical_content_no_reason_and_no_hash(self, client, dao, conn, world, vcf):
        org = world["a"]
        run = _pipeline(dao, org, org["first_patient"], vcf, "released")
        conn.commit()
        _retract(dao, conn, org, run["report_id"])
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        _get(client, cookie, f"/portal/me/reports/{run['report_id']}")
        _get(client, cookie, "/portal/me/reports")
        serialised = json.dumps(_audit_rows(conn, org["org_id"]), default=str)
        for needle in FORBIDDEN_TEXT:
            assert needle not in serialised, serialised
        for needle in _clinical_ids(conn, org, run["report_id"]):
            if needle != str(run["report_id"]):
                assert needle not in serialised, (needle, serialised)

    def test_a_refused_probe_of_a_withdrawn_id_by_another_patient_or_tenant_writes_no_withdrawal_row(
        self, client, dao, conn, world, vcf
    ):
        a, b = world["a"], world["b"]
        run = _pipeline(dao, a, a["first_patient"], vcf, "released")
        conn.commit()
        _retract(dao, conn, a, run["report_id"])
        for org, email in ((a, a["second_email"]), (b, b["first_email"])):
            cookie = _portal_login(client, org["org_id"], email)
            assert (_get(client, cookie, f"/portal/me/reports/{run['report_id']}").status_code,) == (401,)
        client.get(f"/portal/me/reports/{run['report_id']}")
        assert _audit_rows(conn, a["org_id"]) == [] and _audit_rows(conn, b["org_id"]) == []

    def test_the_audit_rows_are_filed_under_the_patients_own_organisation_only(self, client, dao, conn, world, vcf):
        a, b = world["a"], world["b"]
        a_run = _pipeline(dao, a, a["first_patient"], vcf, "released")
        b_run = _pipeline(dao, b, b["first_patient"], vcf, "released")
        conn.commit()
        _retract(dao, conn, a, a_run["report_id"])
        _retract(dao, conn, b, b_run["report_id"])
        for org, run in ((a, a_run), (b, b_run)):
            cookie = _portal_login(client, org["org_id"], org["first_email"])
            _get(client, cookie, f"/portal/me/reports/{run['report_id']}")
        assert [r[5] for r in _audit_rows(conn, a["org_id"])] == [str(a_run["report_id"])]
        assert [r[5] for r in _audit_rows(conn, b["org_id"])] == [str(b_run["report_id"])]


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# DATA-16  AMENDMENT / SUPERSESSION: the valid replacement is never hidden
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestData16AValidReplacementStaysVisible:
    def test_an_amended_replacement_that_is_not_retracted_stays_fully_visible_when_the_original_is_withdrawn(
        self, client, dao, conn, world, vcf
    ):
        org = world["a"]
        original = _pipeline(dao, org, org["first_patient"], vcf, "released")
        replacement = _amend(dao, org, original)
        conn.commit()
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        assert [(p["report_id"], p["amends_report_id"]) for p in _get(client, cookie, "/portal/me/trends").json()] == [
            (str(original["report_id"]), None),
            (str(replacement), str(original["report_id"])),
        ], "positive control: the supersession edge exists before the withdrawal"

        _retract(dao, conn, org, original["report_id"], replacement=replacement)

        listed = {r["report_id"]: r for r in _listed(client, cookie)}
        assert listed[str(original["report_id"])]["status"] == "withdrawn"
        assert "status" not in listed[str(replacement)] and listed[str(replacement)]["is_retracted"] is False
        assert str(replacement) not in json.dumps(listed[str(original["report_id"])]), (
            "the notice must not name the replacement"
        )
        assert _get(client, cookie, f"/portal/me/reports/{replacement}").status_code == 200
        assert _get(client, cookie, f"/portal/me/reports/{original['report_id']}").status_code == 410
        series = _get(client, cookie, "/portal/me/trends").json()
        assert [(p["report_id"], p["amends_report_id"], p["superseded_by_report_id"]) for p in series] == [
            (str(replacement), None, None)
        ], "the valid replacement must be the one point, with no edge to the withdrawn report"
        session = dao.patient_login(org["first_email"], org["org_id"], PASSWORD)
        assert [rid for g in dao.list_my_genome_analyses(session) for rid in g["report_ids"]] == [replacement]
        assert _stage(client, cookie, original["order_id"]) == "completed", "a valid replacement exists for this order"

    def test_a_retracted_amendment_leaves_the_original_standing_and_unlinked(self, client, dao, conn, world, vcf):
        org = world["a"]
        original = _pipeline(dao, org, org["first_patient"], vcf, "released")
        amendment = _amend(dao, org, original)
        conn.commit()
        _retract(dao, conn, org, amendment)
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        series = _get(client, cookie, "/portal/me/trends").json()
        assert [(p["report_id"], p["superseded_by_report_id"]) for p in series] == [(str(original["report_id"]), None)]
        assert _get(client, cookie, f"/portal/me/reports/{original['report_id']}").status_code == 200
        assert _get(client, cookie, f"/portal/me/reports/{amendment}").status_code == 410


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# RPT-19  THE NOTICE
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestRpt19TheNoticeIsFixedClearAndContainsNothingClinical:
    def _withdrawn(self, client, dao, conn, org, vcf, reason=REASON, replacement=False):
        run = _pipeline(dao, org, org["first_patient"], vcf, "released")
        other = _amend(dao, org, run) if replacement else None
        conn.commit()
        _retract(dao, conn, org, run["report_id"], replacement=other, reason=reason)
        return run, other

    def test_the_notice_says_the_report_was_withdrawn_is_no_longer_valid_and_who_to_contact(
        self, client, dao, conn, world, vcf
    ):
        from clinical.portal_endpoints import PORTAL_REPORT_WITHDRAWN_NOTICE

        org = world["a"]
        run, _ = self._withdrawn(client, dao, conn, org, vcf)
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        (item,) = _listed(client, cookie)
        text = item["notice"].lower()
        assert item["notice"] == PORTAL_REPORT_WITHDRAWN_NOTICE
        assert "withdrawn" in text and "no longer valid" in text
        assert "laboratory" in text and "clinician" in text
        assert item["status"] == "withdrawn" and item["report_id"] == str(run["report_id"])
        released = _db_one(
            conn,
            "SELECT min(released_at) FROM release_events WHERE org_id = %s AND report_id = %s",
            (org["org_id"], run["report_id"]),
        )[0]
        retracted = _db_one(
            conn,
            "SELECT retracted_at FROM report_retractions WHERE org_id = %s AND report_id = %s",
            (org["org_id"], run["report_id"]),
        )[0]
        assert dt.datetime.fromisoformat(item["released_at"]) == released
        assert dt.datetime.fromisoformat(item["withdrawn_at"]) == retracted
        assert released <= retracted

    def test_the_serialised_responses_carry_no_finding_classification_variant_gene_text_hash_approver_or_reason(
        self, client, dao, conn, world, vcf
    ):
        org = world["a"]
        run, replacement = self._withdrawn(client, dao, conn, org, vcf, replacement=True)
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        # (the order id is NOT in this list: the valid replacement belongs to the SAME order and is listed with it, correctly;
        # the order id is asserted absent from the withdrawn item itself below)
        forbidden_values = _clinical_ids(conn, org, run["report_id"]) + [str(run["sample_id"])]
        # the positive control: the secrets really exist where staff read them
        staff_view = json.dumps(dao.get_interpretation(org["staff"], run["interpretation_id"]), default=str)
        for needle in (GENE, HGVS, CLASSIFICATION, INTERPRETATION_TEXT):
            assert needle in staff_view, f"premise: {needle} must exist in the internal record"

        responses = [
            _get(client, cookie, "/portal/me/reports"),
            _get(client, cookie, f"/portal/me/reports/{run['report_id']}"),
        ]
        for response in responses:
            body = response.content.decode()
            _assert_no_clinical_content(body, *forbidden_values)
            payload = json.loads(body)
            for item in payload if isinstance(payload, list) else [payload]:
                if item["report_id"] == str(run["report_id"]):
                    assert set(item) == WITHDRAWN_KEYS, item
                    # the notice itself names no replacement (the replacement stands as a report of its own in the list)
                    assert str(replacement) not in json.dumps(item) and str(run["order_id"]) not in json.dumps(item), (
                        item
                    )
        assert str(replacement) in responses[0].text, "positive control: the valid replacement is listed as a report"
        # the other withdrawal-adjacent routes carry nothing of it either
        for path in ("/portal/me/trends", "/portal/me/tests", "/portal/me", "/portal/me/data-summary", "/portal/me/requests"):
            _assert_no_clinical_content(_get(client, cookie, path).content, *forbidden_values[:-1])
        dao_session = dao.patient_login(org["first_email"], org["org_id"], PASSWORD)
        item = dao.get_my_released_report(dao_session, run["report_id"])
        _assert_no_clinical_content(json.dumps(item, default=str), *forbidden_values, str(replacement))

    def test_the_notice_is_the_same_for_every_withdrawn_report_whatever_the_reason(self, client, dao, conn, world, vcf):
        org = world["a"]
        first, _ = self._withdrawn(client, dao, conn, org, vcf, reason="a clinical sample swap")
        second, _ = self._withdrawn(
            client, dao, conn, org, vcf, reason="w19-a completely different and very long reason " * 5
        )
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        items = _listed(client, cookie)
        assert len(items) == 2
        assert len({i["notice"] for i in items}) == 1 and {i["status"] for i in items} == {"withdrawn"}
        assert {i["report_id"] for i in items} == {str(first["report_id"]), str(second["report_id"])}
        assert "swap" not in json.dumps(items) and "different" not in json.dumps(items)

    def test_a_report_that_stands_keeps_exactly_the_shape_it_always_had(self, client, dao, conn, world, vcf):
        org = world["a"]
        run = _pipeline(dao, org, org["first_patient"], vcf, "released")
        conn.commit()
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        (item,) = _listed(client, cookie)
        assert set(item) == {"report_id", "order_id", "released_at", "is_retracted"} and item["is_retracted"] is False
        single = _get(client, cookie, f"/portal/me/reports/{run['report_id']}")
        assert single.status_code == 200 and single.json() == item

    def test_a_patient_never_sees_another_patients_withdrawal_notice(self, client, dao, conn, world, vcf):
        org = world["a"]
        mine = _pipeline(dao, org, org["first_patient"], vcf, "released")
        theirs = _pipeline(dao, org, org["second_patient"], vcf, "released")
        conn.commit()
        _retract(dao, conn, org, theirs["report_id"])
        cookie = _portal_login(client, org["org_id"], org["first_email"])
        items = _listed(client, cookie)
        assert [i["report_id"] for i in items] == [str(mine["report_id"])] and "status" not in items[0]
        assert str(theirs["report_id"]) not in json.dumps(items) + _get(client, cookie, "/portal/me/trends").text
        neighbour = _portal_login(client, org["org_id"], org["second_email"])
        assert [i["status"] for i in _listed(client, neighbour)] == ["withdrawn"]


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# THE PRODUCTION DEFAULT: bound tenancy, real roles (clinical_web serves the portal, clinical_auth mints the session)
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════

BOUND_PASSWORD = "not-a-secret-local-test-only"


@pytest.fixture()
def bound_http(monkeypatch):
    """The three bound roles with LOGIN, the schema applied, and the real app on the production default (no shared DSN)."""
    psycopg = pytest.importorskip("psycopg", reason="psycopg not installed")
    if not w136.DSN:
        pytest.skip("CLINICAL_TEST_DSN not set")
    from fastapi.testclient import TestClient
    from psycopg.conninfo import make_conninfo

    from clinical.app import app
    from clinical.auth_endpoints import _LOGIN_THROTTLE
    from clinical.bootstrap import apply_schema, ensure_roles

    connection = psycopg.connect(w136.DSN, autocommit=False, connect_timeout=10)
    with connection.cursor() as cur:
        cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    ensure_roles(
        connection,
        app_password=w136.APP_PASSWORD,
        retention_password=w136.RETENTION_PASSWORD,
        bound_passwords={
            "clinical_web": BOUND_PASSWORD,
            "clinical_auth": BOUND_PASSWORD,
            "clinical_worker": BOUND_PASSWORD,
        },
    )
    apply_schema(connection)
    connection.commit()
    connection.close()

    monkeypatch.delenv("CLINICAL_TENANT_MODE", raising=False)
    monkeypatch.delenv("CLINICAL_DSN", raising=False)
    monkeypatch.setenv("CLINICAL_WEB_DSN", make_conninfo(w136.DSN, user="clinical_web", password=BOUND_PASSWORD))
    monkeypatch.setenv("CLINICAL_AUTH_DSN", make_conninfo(w136.DSN, user="clinical_auth", password=BOUND_PASSWORD))
    _LOGIN_THROTTLE.reset()
    client = TestClient(app, base_url="https://testserver", client=("203.0.113.40", 45678))
    yield client
    _LOGIN_THROTTLE.reset()


@pytest.fixture()
def owner_conn(bound_http):
    import psycopg

    connection = psycopg.connect(w136.DSN, autocommit=False, connect_timeout=10)
    yield connection
    connection.close()


@pytest.mark.bound_tenancy
class TestBoundTenancyHttpOnTheProductionDefault:
    """The same behaviour with the request served by `clinical_web` under a database-bound tenant (migrations 0022/0023)."""

    def _world(self, owner_conn, vcf):
        from clinical.data_access import BcryptHasher, DataAccess

        dao = DataAccess(
            owner_conn, password_hasher=BcryptHasher(rounds=4)
        )  # setup runs as the database owner, legacy mode
        orgs = {}
        for tag in ("a", "b"):
            org_id = dao.create_organisation(f"Org {tag}")
            staff = w136._staff(dao, owner_conn, org_id, f"admin@{tag}.example")
            test_id = w136._catalogue_test(owner_conn, org_id)
            first = dao.create_patient(staff, f"First {tag}", dt.date(1990, 1, 1), "F")
            dao.enrol_patient_login(staff, first, "patient@shared.example", PASSWORD)
            orgs[tag] = {
                "org_id": org_id,
                "staff": staff,
                "test_id": test_id,
                "first_patient": first,
                "first_email": "patient@shared.example",
            }
        owner_conn.commit()
        return dao, orgs

    def _login(self, client, org_id, email):
        client.cookies.clear()
        response = client.post("/portal/login", json={"email": email, "org_id": str(org_id), "password": PASSWORD})
        assert response.status_code == 204, response.text
        return client.cookies.get(PATIENT_COOKIE)

    def test_withdrawal_is_enforced_in_the_same_session_with_real_roles_and_is_audited(
        self, bound_http, owner_conn, vcf
    ):
        dao, world = self._world(owner_conn, vcf)
        a, b = world["a"], world["b"]
        kept = _pipeline(dao, a, a["first_patient"], vcf, "released")
        gone = _pipeline(dao, a, a["first_patient"], vcf, "released")
        b_run = _pipeline(dao, b, b["first_patient"], vcf, "released")
        owner_conn.commit()
        cookie = self._login(bound_http, a["org_id"], a["first_email"])
        assert len(cookie) == 43, "the production credential is a 256-bit token, not a legacy UUID"
        link = f"/portal/me/reports/{gone['report_id']}"
        assert _get(bound_http, cookie, link).status_code == 200
        assert len(_listed(bound_http, cookie)) == 2 and len(_trend_ids(bound_http, cookie)) == 2

        _retract(dao, owner_conn, a, gone["report_id"])

        assert [r["report_id"] for r in _listed(bound_http, cookie) if "status" not in r] == [str(kept["report_id"])]
        detail = _get(bound_http, cookie, link)
        assert detail.status_code == 410 and set(detail.json()) == WITHDRAWN_KEYS
        _assert_no_clinical_content(detail.content, *_clinical_ids(owner_conn, a, gone["report_id"]))
        assert _trend_ids(bound_http, cookie) == [str(kept["report_id"])]
        assert _stage(bound_http, cookie, gone["order_id"]) == "not_started"
        assert _get(bound_http, cookie, f"/portal/me/reports/{kept['report_id']}").status_code == 200
        # the audit row was written by clinical_web under the bound tenant, filed under the patient's organisation
        rows = _audit_rows(owner_conn, a["org_id"])
        assert [(r[3], r[5], r[6]) for r in rows] == [(WITHDRAWAL_ACTION, str(gone["report_id"]), "denied")] * 2, rows

        # tenant isolation on the bound roles: B's same-address patient is told nothing about A's withdrawn report
        b_cookie = self._login(bound_http, b["org_id"], b["first_email"])
        refused = _get(bound_http, b_cookie, link)
        invented = _get(bound_http, b_cookie, f"/portal/me/reports/{INVENTED_ID}")
        assert (refused.status_code, refused.content) == (invented.status_code, invented.content) == THE_REFUSAL
        assert [r["report_id"] for r in _listed(bound_http, b_cookie)] == [str(b_run["report_id"])]
        assert _audit_rows(owner_conn, b["org_id"]) == []
        # no cookie, and a garbage token
        assert (_get(bound_http, None, link).status_code, _get(bound_http, None, link).content) == THE_REFUSAL
        assert _get(bound_http, "A" * 43, link).content == THE_REFUSAL[1]

    def test_history_is_untouched_by_bound_patient_access(self, bound_http, owner_conn, vcf):
        dao, world = self._world(owner_conn, vcf)
        a = world["a"]
        run = _pipeline(dao, a, a["first_patient"], vcf, "released")
        owner_conn.commit()
        _retract(dao, owner_conn, a, run["report_id"])
        cookie = self._login(bound_http, a["org_id"], a["first_email"])
        before = _snapshot(owner_conn)
        for path in (
            "/portal/me/reports",
            f"/portal/me/reports/{run['report_id']}",
            "/portal/me/trends",
            "/portal/me/tests",
        ):
            _get(bound_http, cookie, path)
        after = _snapshot(owner_conn)
        for table in HISTORY_TABLES:
            assert after[table] == before[table], table
        assert after["audit_log"][: len(before["audit_log"])] == before["audit_log"]
        staff = a["staff"]
        assert dao.verify_report_integrity(staff, run["report_id"]) is True
