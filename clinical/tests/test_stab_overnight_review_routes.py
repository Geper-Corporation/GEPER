"""
Overnight sprint: the HTTP surface of the founder-approved report workflow, over a real database, with real session cookies.

  RPT-01  POST /review/reports/{id}/approval carries `document_sha256`; the server verifies it BEFORE accepting the sign-off
          (missing: 400, wrong: 400, right: 204); POST .../presented-artifacts records what was presented
  RPT-06  GET .../disagreements, POST /review/claims/{id}/acknowledgement and /resolution; an open disagreement blocks approval
  RPT-21  POST .../return (reason and required corrections) and resubmission; GET .../review-history
  RPT-11  GET /review/retraction-notifications and POST .../{id}/events

The refusal order is the surface's standing rule: authentication, then the role gate, then everything else; a report in
another organisation is the same 404 as one that does not exist.
"""

from __future__ import annotations

import pytest

from clinical.admin_endpoints import ADMIN_FORBIDDEN, ADMIN_NOT_FOUND
from clinical.tests.test_w162_registration_and_consent import NOWHERE
from clinical.tests.test_w168_review_workflow import (
    _cookie,
    _disagree,
    _post,
    _rows,
    approval_body,
    client,
    clinical_dsn,
    concur,
    conn,
    dao,
    draft_report,
    reader,
    reset_the_login_throttle,
    under_review,
    world,
)

__fixtures__ = (client, clinical_dsn, conn, dao, reader, reset_the_login_throttle, world)  # noqa: F401


def _state(report_id):
    return _rows("SELECT state FROM reports WHERE id = %s", (report_id,))[0][0]


def _approval(client, world, flow, body, who="approver"):
    return _post(client, _cookie(client, world, who), f"/review/reports/{flow['report_id']}/approval", body)


# ── RPT-01 ──


def test_an_approval_without_the_document_hash_is_refused_and_changes_nothing(client, world, reader, tmp_path):
    flow = under_review(client, world, reader, tmp_path)
    for body in (None, {}):
        response = _approval(client, world, flow, body)
        assert response.status_code == 400 and "document_sha256" in response.json()["detail"], response.text
    assert _state(flow["report_id"]) == "under_review"


def test_an_approval_presenting_a_different_document_is_refused_and_changes_nothing(client, world, reader, tmp_path):
    flow = under_review(client, world, reader, tmp_path)
    response = _approval(client, world, flow, {"document_sha256": "0" * 64})
    assert response.status_code == 400 and "not the document the server stores" in response.json()["detail"]
    assert _state(flow["report_id"]) == "under_review"
    assert _rows("SELECT approver_id, content_hash FROM reports WHERE id = %s", (flow["report_id"],))[0] == (None, None)


def test_an_approval_presenting_the_stored_document_is_accepted(client, world, reader, tmp_path):
    flow = under_review(client, world, reader, tmp_path)
    assert _approval(client, world, flow, approval_body(flow["report_id"])).status_code == 204
    assert _state(flow["report_id"]) == "approved"


def test_the_role_gate_still_comes_before_the_hash_check(client, world, reader, tmp_path):
    flow = under_review(client, world, reader, tmp_path)
    for who in ("interpreter", "orderer", "auditor"):
        response = _approval(client, world, flow, None, who=who)
        assert response.status_code == 403 and response.json()["detail"] == ADMIN_FORBIDDEN, (who, response.text)


def test_an_unknown_report_is_the_uniform_404_for_the_approver_even_without_a_hash(client, world):
    response = _post(client, _cookie(client, world, "approver"), f"/review/reports/{NOWHERE}/approval")
    assert response.status_code == 404 and response.json()["detail"] == ADMIN_NOT_FOUND


def test_presented_artifacts_are_recorded_once_by_the_approver_who_signed_and_can_be_verified(
    client, world, reader, tmp_path
):
    flow = under_review(client, world, reader, tmp_path)
    body = approval_body(flow["report_id"])
    assert _approval(client, world, flow, body).status_code == 204
    artifacts = {
        "document_sha256": body["document_sha256"],
        "results_json_sha256": "1" * 64,
        "full_pdf_sha256": "2" * 64,
        "short_pdf_sha256": "3" * 64,
    }
    path = f"/review/reports/{flow['report_id']}/presented-artifacts"
    assert _post(client, _cookie(client, world, "interpreter"), path, artifacts).status_code == 403
    assert _post(client, _cookie(client, world, "approver"), path, artifacts).status_code == 201
    again = _post(client, _cookie(client, world, "approver"), path, artifacts)
    assert again.status_code == 400  # once only
    good = _post(client, _cookie(client, world, "auditor"), path + "/verification", {"full_pdf_sha256": "2" * 64})
    assert good.status_code == 200 and good.json()["all_match"] is True, good.text
    bad = _post(client, _cookie(client, world, "auditor"), path + "/verification", {"full_pdf_sha256": "9" * 64})
    assert bad.status_code == 200 and bad.json()["all_match"] is False, bad.text


def test_presented_artifacts_cannot_be_recorded_for_a_report_that_is_not_signed(client, world, reader, tmp_path):
    flow = under_review(client, world, reader, tmp_path)
    artifacts = {k: "a" * 64 for k in ("document_sha256", "results_json_sha256", "full_pdf_sha256", "short_pdf_sha256")}
    response = _post(
        client,
        _cookie(client, world, "approver"),
        f"/review/reports/{flow['report_id']}/presented-artifacts",
        artifacts,
    )
    assert response.status_code in (400, 403), response.text
    assert _rows("SELECT count(*) FROM report_presented_artifacts")[0][0] == 0


# ── RPT-06 ──


def _open_disagreement(client, world, reader, tmp_path):
    flow = draft_report(client, world, reader, tmp_path)
    assert concur(client, world, flow).status_code == 201
    disagreement = _disagree(client, _cookie(client, world, "interpreter"), flow)
    assert disagreement.status_code == 201
    done = _post(client, _cookie(client, world, "interpreter"), f"/review/reports/{flow['report_id']}/submission")
    assert done.status_code == 204
    return flow, disagreement.json()["claim_id"]


def test_an_open_disagreement_blocks_approval_over_http_until_acknowledged_and_resolved(
    client, world, reader, tmp_path
):
    flow, claim = _open_disagreement(client, world, reader, tmp_path)
    approver = _cookie(client, world, "approver")
    listed = client.get(f"/review/reports/{flow['report_id']}/disagreements", cookies=approver)
    assert listed.status_code == 200 and [d["claim_id"] for d in listed.json()["open_disagreements"]] == [claim]
    blocked = _approval(client, world, flow, approval_body(flow["report_id"]))
    assert blocked.status_code == 400 and "disagreement" in blocked.json()["detail"].lower()
    assert _state(flow["report_id"]) == "under_review"
    # acknowledged alone is not enough
    assert _post(client, approver, f"/review/claims/{claim}/acknowledgement", {"note": "read"}).status_code == 201
    assert _approval(client, world, flow, approval_body(flow["report_id"])).status_code == 400
    assert (
        _post(
            client, approver, f"/review/claims/{claim}/resolution", {"outcome": "claim_rejected", "note": "why"}
        ).status_code
        == 201
    )
    assert (
        client.get(f"/review/reports/{flow['report_id']}/disagreements", cookies=approver).json()["open_disagreements"]
        == []
    )
    assert _approval(client, world, flow, approval_body(flow["report_id"])).status_code == 204


def test_only_an_approver_acknowledges_or_resolves_and_never_the_author(client, world, reader, tmp_path):
    flow, claim = _open_disagreement(client, world, reader, tmp_path)
    for who in ("interpreter", "orderer", "auditor", "admin"):
        response = _post(client, _cookie(client, world, who), f"/review/claims/{claim}/acknowledgement", {"note": "n"})
        assert response.status_code == 403 and response.json()["detail"] == ADMIN_FORBIDDEN, (who, response.text)
    assert _rows("SELECT count(*) FROM claim_resolutions")[0][0] == 0


def test_a_resolution_needs_a_known_outcome_and_a_prior_acknowledgement(client, world, reader, tmp_path):
    flow, claim = _open_disagreement(client, world, reader, tmp_path)
    approver = _cookie(client, world, "approver")
    early = _post(client, approver, f"/review/claims/{claim}/resolution", {"outcome": "claim_upheld", "note": "n"})
    assert early.status_code == 400
    assert _post(client, approver, f"/review/claims/{claim}/acknowledgement", {"note": "n"}).status_code == 201
    unknown = _post(client, approver, f"/review/claims/{claim}/resolution", {"outcome": "ignored", "note": "n"})
    assert unknown.status_code == 400
    blank = _post(client, approver, f"/review/claims/{claim}/resolution", {"outcome": "claim_upheld", "note": "  "})
    assert blank.status_code == 400
    assert _rows("SELECT count(*) FROM claim_resolutions WHERE action = 'resolved'")[0][0] == 0


def test_a_claim_in_another_organisation_reads_exactly_like_one_that_does_not_exist(client, world, reader, tmp_path):
    flow, claim = _open_disagreement(client, world, reader, tmp_path)
    other_org_approver = _cookie(client, world, "approver", tag="b")
    foreign = _post(client, other_org_approver, f"/review/claims/{claim}/acknowledgement", {"note": "n"})
    nothing = _post(client, other_org_approver, f"/review/claims/{NOWHERE}/acknowledgement", {"note": "n"})
    assert (
        (foreign.status_code, foreign.json())
        == (nothing.status_code, nothing.json())
        == (404, {"detail": ADMIN_NOT_FOUND})
    )


# ── RPT-21 ──


def test_an_approver_can_return_a_report_with_reasons_and_the_interpreter_revises_and_resubmits_it(
    client, world, reader, tmp_path
):
    flow = under_review(client, world, reader, tmp_path)
    approver, interpreter = _cookie(client, world, "approver"), _cookie(client, world, "interpreter")
    path = f"/review/reports/{flow['report_id']}"
    assert _post(client, approver, f"{path}/return", {"reason": "", "required_corrections": "fix"}).status_code == 400
    assert _post(client, approver, f"{path}/return", {"reason": "why", "required_corrections": ""}).status_code == 400
    assert _state(flow["report_id"]) == "under_review"
    returned = _post(
        client, approver, f"{path}/return", {"reason": "classification unclear", "required_corrections": "re-check"}
    )
    assert returned.status_code == 201 and _state(flow["report_id"]) == "returned"
    # not revised yet: refused; after a new claim: accepted; reviewed again
    assert _post(client, interpreter, f"{path}/submission").status_code == 400
    assert concur(client, world, flow, reason="Revised as required").status_code == 201
    assert _post(client, interpreter, f"{path}/submission").status_code == 204
    assert _state(flow["report_id"]) == "under_review"
    history = client.get(f"{path}/review-history", cookies=_cookie(client, world, "auditor")).json()
    assert [r["reason"] for r in history["returns"]] == ["classification unclear"]
    assert _approval(client, world, flow, approval_body(flow["report_id"])).status_code == 204


def test_only_the_approver_returns_a_report(client, world, reader, tmp_path):
    flow = under_review(client, world, reader, tmp_path)
    for who in ("interpreter", "orderer", "auditor", "admin", "nobody"):
        response = _post(
            client,
            _cookie(client, world, who),
            f"/review/reports/{flow['report_id']}/return",
            {"reason": "r", "required_corrections": "c"},
        )
        assert response.status_code == 403, (who, response.text)
    assert _state(flow["report_id"]) == "under_review"


def test_a_draft_cannot_be_returned(client, world, reader, tmp_path):
    flow = draft_report(client, world, reader, tmp_path)
    response = _post(
        client,
        _cookie(client, world, "approver"),
        f"/review/reports/{flow['report_id']}/return",
        {"reason": "r", "required_corrections": "c"},
    )
    assert response.status_code == 400 and _state(flow["report_id"]) == "draft"


# ── RPT-11 ──


def test_the_worklist_route_is_role_gated_and_rejects_a_malformed_state_and_paging(client, world):
    assert (
        client.get("/review/retraction-notifications", cookies=_cookie(client, world, "interpreter")).status_code == 403
    )
    approver = _cookie(client, world, "approver")
    assert client.get("/review/retraction-notifications", cookies=approver).json() == {"notifications": []}
    assert client.get("/review/retraction-notifications?state=bogus", cookies=approver).status_code == 400
    assert client.get("/review/retraction-notifications?limit=abc", cookies=approver).status_code == 400
    assert client.get("/review/retraction-notifications?offset=-1", cookies=approver).status_code == 400
    assert (
        _post(
            client, approver, f"/review/retraction-notifications/{NOWHERE}/events", {"event": "delivered"}
        ).status_code
        == 404
    )
    bad = _post(client, approver, f"/review/retraction-notifications/{NOWHERE}/events", {"event": "invented"})
    assert bad.status_code == 400


@pytest.mark.parametrize("field", ["org_id", "actor_id", "state", "approver_id"])
def test_no_new_request_body_accepts_an_organisation_actor_or_state(client, world, field):
    approver = _cookie(client, world, "approver")
    for path, body in (
        (f"/review/reports/{NOWHERE}/return", {"reason": "r", "required_corrections": "c"}),
        (f"/review/claims/{NOWHERE}/acknowledgement", {"note": "n"}),
        (f"/review/claims/{NOWHERE}/resolution", {"outcome": "claim_upheld", "note": "n"}),
        (f"/review/reports/{NOWHERE}/approval", {"document_sha256": "0" * 64}),
    ):
        response = _post(client, approver, path, {**body, field: "x"})
        assert response.status_code == 422, (path, response.status_code)


# pytest fixtures are imported from the module that defines them (the repo-wide idiom); F811 is the idiom, not a defect.
# ruff: noqa: F811
