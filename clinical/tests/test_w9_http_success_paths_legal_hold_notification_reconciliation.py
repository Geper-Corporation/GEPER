"""
W9 (B11 closure mission): the success path, over HTTP, of the five operations that no other test in the suite reached with a real route,
a real session and a real role:

    POST /review/reports/{report_id}/legal-holds                       Legal and Privacy                 place_legal_hold            (D-07)
    POST /review/legal-holds/{hold_id}/release-request                 Legal and Privacy                 request_legal_hold_release  (D-07)
    POST /review/legal-holds/{hold_id}/release-review                  Legal and Privacy, a DIFFERENT person   review_legal_hold_release (D-07)
    POST /review/retraction-notifications/{id}/events                  Approver, Administrator           record_retraction_notification_event (RPT-11)
    GET  /review/final-artifacts/reconciliation                        Administrator, Auditor            reconcile_final_artifacts   (D-07)

Until this file the DAO methods behind them were exercised (D-07 and RPT-04 tests), and the routes answered 4xx in the suite, but none
answered 2xx. B11 found that gap by counting, in the bound-role HTTP census, which operations of the app never answered 2xx as
`clinical_web`.

EVERYTHING HERE IS REAL EXCEPT THE OBJECT STORE: real routes (`clinical.app.app` behind a TestClient), real sessions from
`POST /auth/login`, the real role gates, real audit rows, real PostgreSQL. The store is `InMemoryObjectStore`, an EMULATED immutable
store (the contract double of `clinical/artifact_store.py`), injected exactly as the other D-07 HTTP tests inject it; nothing here says
anything about Amazon S3. The one test that needs "no store configured" removes the settings and sees the real 503.

The same file runs in the default mode and under the bound-role harness (`CLINICAL_TEST_BOUND_ROLES=1`: the app then connects as the
real `clinical_web` / `clinical_auth` logins, the tenant bound from the session token by the database).

What each class pins: the exact status and body of the success; the state change read back through the domain / the store; the audit
row (actor, organisation, outcome, resource); the refusals (401 no session, 403 every wrong role as one answer, 404 for another
organisation's identifier, identical to an identifier that exists nowhere, 400 / 409 / 503 where the route defines them); and that the
refused calls changed nothing.
"""

from __future__ import annotations

import json
import re
import uuid

import pytest

from clinical.admin_endpoints import ADMIN_FORBIDDEN, ADMIN_NOT_FOUND
from clinical.artifact_store import ArtifactStoreUnavailable
from clinical.data_access import GENERIC_AUTH_ERROR
from clinical.tests.test_closure_rpt13_retraction_propagation import (  # noqa: F401  (fixtures and helpers)
    _published,
    _retract,
    fake,
    memory_store,
)
from clinical.tests.test_w162_registration_and_consent import (
    MALFORMED,
    NOWHERE,
    STAFF_COOKIE,
    _account,
    _pair,
    _staff_cookie,
)
from clinical.tests.test_w168_review_workflow import (  # noqa: F401  (fixtures and helpers)
    _cookie,
    _post,
    _rows,
    client,
    clinical_dsn,
    conn,
    dao,
    reader,
    reset_the_login_throttle,
    world,
)

__fixtures__ = (client, clinical_dsn, conn, dao, reader, reset_the_login_throttle, world, fake, memory_store)

# The production fail-closed gate (D-07) ON, as in test_stab_d07_final_artifact_gate.py: a release then extends the lock date of the stored
# artefacts, which is what makes a reconciliation of a released report come back clean.
pytestmark = pytest.mark.final_artifact_gate

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _wire(detail) -> bytes:
    return json.dumps({"detail": detail}, separators=(",", ":")).encode()


UNAUTHENTICATED = (401, _wire(GENERIC_AUTH_ERROR))
FORBIDDEN = (403, _wire(ADMIN_FORBIDDEN))
NOT_FOUND = (404, _wire(ADMIN_NOT_FOUND))

LEGAL = "Legal and Privacy"
ROLE_TAGS = ("orderer", "labtech", "admin", "auditor", "interpreter", "approver", "nobody")
NOT_LEGAL = ROLE_TAGS  # none of the seven fixture principals holds Legal and Privacy


@pytest.fixture()
def legal(world, dao, conn):
    """Two Legal and Privacy people in organisation A (the second is the one who must review the first's release request) and one in B.
    Each holds exactly that role and nothing else, so a refusal is a statement about the role."""
    out = {}
    for tag, name in (("a", "legal1"), ("a", "legal2"), ("b", "legal1")):
        email = f"{name}@{tag}.example"
        user_id, session = _account(dao, conn, world[tag]["org_id"], email, (LEGAL,))
        out[f"{name}_{tag}"] = {"user_id": user_id, "email": email, "org_id": world[tag]["org_id"]}
    conn.commit()
    return out


def _as(client, person):
    return {STAFF_COOKIE: _staff_cookie(client, person["org_id"], person["email"])}


def _audit(action, resource_id=None):
    """Audit rows (owner connection: a reading aid, the assertions are about what the route wrote)."""
    sql = "SELECT user_id, org_id, actor_role, outcome, resource_type, resource_id, details FROM audit_log WHERE action = %s"
    params = [action]
    if resource_id is not None:
        sql += " AND resource_id = %s"
        params.append(str(resource_id))
    return _rows(sql + " ORDER BY log_id", tuple(params))


def _hold_events(hold_id):
    return _rows(
        "SELECT event, actor_id, report_id, reason, scope, reference FROM report_legal_hold_events WHERE hold_id = %s ORDER BY recorded_at, id",
        (str(hold_id),),
    )


def _store_flags(store, report):
    ((full_key, full_v, short_key, short_v, res_key, res_v),) = _rows(
        "SELECT full_pdf_key, full_pdf_version_id, short_pdf_key, short_pdf_version_id, results_json_key, results_json_version_id "
        "FROM report_final_artifacts WHERE report_id = %s",
        (str(report),),
    )
    return [store.head(k, v).legal_hold for k, v in ((full_key, full_v), (short_key, short_v), (res_key, res_v))]


def _place(
    client,
    who,
    report,
    reason="litigation hold requested by counsel",
    scope="the report and its final artefacts",
    **extra,
):
    return client.post(
        f"/review/reports/{report}/legal-holds", json={"reason": reason, "scope": scope, **extra}, cookies=who
    )


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# POST /review/reports/{report_id}/legal-holds
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


class TestPlaceALegalHold:
    def test_the_success_is_201_with_the_hold_id_and_the_hold_is_in_force_in_the_record_the_store_and_the_audit(
        self, client, world, legal, reader, tmp_path, fake
    ):
        report = _published(client, world, reader, tmp_path)
        lawyer = legal["legal1_a"]
        assert _store_flags(fake, report) == [False, False, False]
        response = _place(client, _as(client, lawyer), report, reference="matter 2026/114")
        assert response.status_code == 201, response.text
        body = response.json()
        assert set(body) == {"hold_id"} and UUID_RE.match(body["hold_id"])
        hold = body["hold_id"]
        # the record: one placed event, the actor is the session user, the reason / scope / reference are what was sent
        assert _hold_events(hold) == [
            (
                "placed",
                lawyer["user_id"],
                uuid.UUID(report),
                "litigation hold requested by counsel",
                "the report and its final artefacts",
                "matter 2026/114",
            )
        ]
        # the store: all three final objects carry the legal hold
        assert _store_flags(fake, report) == [True, True, True]
        # read back over HTTP by every role that may list holds
        for who in (_as(client, lawyer), _cookie(client, world, "auditor"), _cookie(client, world, "admin")):
            listed = client.get("/review/legal-holds", cookies=who, params={"report_id": report})
            assert listed.status_code == 200
            (item,) = listed.json()
            assert item["hold_id"] == hold and item["status"] == "in_force" and item["report_id"] == report
            assert [e["event"] for e in item["events"]] == ["placed"] and item["events"][0]["actor_id"] == str(
                lawyer["user_id"]
            )
        # the audit row: who, in which organisation, what, on which resource
        ((user_id, org_id, actor_role, outcome, resource_type, resource_id, details),) = _audit("legal_hold_placed")
        assert (user_id, org_id, outcome, resource_type, resource_id) == (
            lawyer["user_id"],
            world["a"]["org_id"],
            "success",
            "report",
            report,
        )
        assert actor_role == LEGAL and details == {"report_id": report, "hold_id": hold}

    def test_a_second_hold_on_the_same_report_is_a_second_hold_and_both_are_listed(
        self, client, world, legal, reader, tmp_path, fake
    ):
        report = _published(client, world, reader, tmp_path)
        first = _place(client, _as(client, legal["legal1_a"]), report).json()["hold_id"]
        second = _place(
            client, _as(client, legal["legal2_a"]), report, reason="regulator inquiry", scope="all copies"
        ).json()["hold_id"]
        assert first != second
        listed = client.get(
            "/review/legal-holds", cookies=_cookie(client, world, "auditor"), params={"report_id": report}
        ).json()
        assert sorted(h["hold_id"] for h in listed) == sorted([first, second])
        assert all(h["status"] == "in_force" for h in listed)

    def test_a_hold_on_a_report_with_no_final_artefact_yet_is_recorded_and_needs_no_store(
        self, client, world, legal, reader, tmp_path
    ):
        """The hold is a record first; the store mirror applies only when the report has final artefacts. No store is configured here
        and the route still answers 201 (nothing to mirror)."""
        from clinical.tests.test_w168_review_workflow import under_review

        flow = under_review(client, world, reader, tmp_path)
        response = _place(client, _as(client, legal["legal1_a"]), flow["report_id"])
        assert response.status_code == 201, response.text
        assert _hold_events(response.json()["hold_id"])[0][0] == "placed"

    def test_no_session_is_the_generic_401_and_nothing_is_recorded(self, client, world, legal, reader, tmp_path, fake):
        report = _published(client, world, reader, tmp_path)
        response = client.post(f"/review/reports/{report}/legal-holds", json={"reason": "r", "scope": "s"})
        assert _pair(response) == UNAUTHENTICATED
        assert _rows("SELECT count(*) FROM report_legal_hold_events") == [(0,)]
        assert _store_flags(fake, report) == [False, False, False]

    def test_every_other_role_gets_one_403_even_with_a_malformed_body_and_nothing_is_recorded(
        self, client, world, legal, reader, tmp_path, fake
    ):
        report = _published(client, world, reader, tmp_path)
        answers = set()
        for who in NOT_LEGAL:
            answers.add(_pair(_place(client, _cookie(client, world, who), report)))
            answers.add(
                _pair(_place(client, _cookie(client, world, who), report, reason="  ", scope=""))
            )  # the gate runs before the value rules
        assert answers == {FORBIDDEN}
        assert _rows("SELECT count(*) FROM report_legal_hold_events") == [(0,)]
        assert _store_flags(fake, report) == [False, False, False]
        denied = _audit("legal_hold_placed")
        assert denied and all(r[3] != "success" for r in denied)

    def test_the_positive_twin_the_same_requests_by_the_legal_person_succeed(
        self, client, world, legal, reader, tmp_path, fake
    ):
        report = _published(client, world, reader, tmp_path)
        assert _place(client, _as(client, legal["legal1_a"]), report).status_code == 201

    def test_another_organisations_report_is_a_404_identical_to_one_that_exists_nowhere_and_nothing_changes(
        self, client, world, legal, reader, tmp_path, fake
    ):
        report = _published(client, world, reader, tmp_path)  # organisation A's, with final artefacts
        foreign = _place(client, _as(client, legal["legal1_b"]), report)
        nowhere = _place(client, _as(client, legal["legal1_b"]), NOWHERE)
        malformed = _place(client, _as(client, legal["legal1_b"]), MALFORMED)
        assert {_pair(foreign), _pair(nowhere), _pair(malformed)} == {NOT_FOUND}
        assert _rows("SELECT count(*) FROM report_legal_hold_events") == [(0,)]
        assert _store_flags(fake, report) == [False, False, False]

    def test_the_value_rules_are_400_after_the_gate_and_the_body_may_name_nothing_else(
        self, client, world, legal, reader, tmp_path, fake
    ):
        report = _published(client, world, reader, tmp_path)
        lawyer = _as(client, legal["legal1_a"])
        blank_reason = _place(client, lawyer, report, reason="   ")
        blank_scope = _place(client, lawyer, report, scope="")
        assert (blank_reason.status_code, blank_reason.json()) == (400, {"detail": "A legal hold needs a reason."})
        assert (blank_scope.status_code, blank_scope.json()) == (400, {"detail": "A legal hold needs a stated scope."})
        for forged in (
            {"org_id": str(world["b"]["org_id"])},
            {"actor_id": str(legal["legal2_a"]["user_id"])},
            {"hold_id": NOWHERE},
        ):
            assert _place(client, lawyer, report, **forged).status_code == 422
        assert _rows("SELECT count(*) FROM report_legal_hold_events") == [(0,)]

    def test_a_store_that_cannot_be_reached_is_a_503_and_nothing_is_recorded_not_even_the_event(
        self, client, world, legal, reader, tmp_path, fake
    ):
        report = _published(client, world, reader, tmp_path)
        fake.fail_next = ArtifactStoreUnavailable("the store went away")
        response = _place(client, _as(client, legal["legal1_a"]), report)
        assert response.status_code == 503
        assert response.json() == {
            "detail": "the hold could not be mirrored to the artefact store (ArtifactStoreUnavailable); nothing was recorded",
            "code": "final_artifact_store_unavailable",
        }
        assert _rows("SELECT count(*) FROM report_legal_hold_events") == [(0,)], (
            "the record and the store never disagree in the unsafe direction"
        )
        assert _store_flags(fake, report) == [False, False, False]
        # and the retry, the store being back, succeeds
        assert _place(client, _as(client, legal["legal1_a"]), report).status_code == 201


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# POST /review/legal-holds/{hold_id}/release-request and /release-review
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


def _request_release(client, who, hold, reason="the matter is closed"):
    return client.post(f"/review/legal-holds/{hold}/release-request", json={"reason": reason}, cookies=who)


def _review_release(client, who, hold, authorise=True, reason="counsel confirms the matter is closed"):
    return client.post(
        f"/review/legal-holds/{hold}/release-review", json={"authorise": authorise, "reason": reason}, cookies=who
    )


def _status(client, world, report):
    (item,) = client.get(
        "/review/legal-holds", cookies=_cookie(client, world, "auditor"), params={"report_id": report}
    ).json()
    return item["status"], [e["event"] for e in item["events"]]


@pytest.fixture()
def held(client, world, legal, reader, tmp_path, fake):
    """A published report with a hold in force, placed by legal1_a."""
    report = _published(client, world, reader, tmp_path)
    hold = _place(client, _as(client, legal["legal1_a"]), report).json()["hold_id"]
    return {"report": report, "hold": hold}


class TestRequestTheReleaseOfAHold:
    def test_the_success_is_204_with_no_body_and_the_hold_waits_for_a_review_still_in_force_in_the_store(
        self, client, world, legal, held, fake
    ):
        response = _request_release(client, _as(client, legal["legal1_a"]), held["hold"])
        assert response.status_code == 204 and response.content == b""
        assert _status(client, world, held["report"]) == ("release_requested", ["placed", "release_requested"])
        assert _store_flags(fake, held["report"]) == [True, True, True], "a request releases nothing"
        events = _hold_events(held["hold"])
        assert [e[0] for e in events] == ["placed", "release_requested"]
        assert events[1][1] == legal["legal1_a"]["user_id"] and events[1][3] == "the matter is closed"
        ((user_id, org_id, actor_role, outcome, resource_type, resource_id, details),) = _audit(
            "legal_hold_release_requested"
        )
        assert (user_id, org_id, outcome, resource_type, resource_id, actor_role) == (
            legal["legal1_a"]["user_id"],
            world["a"]["org_id"],
            "success",
            "legal_hold",
            held["hold"],
            LEGAL,
        )
        assert details == {"hold_id": held["hold"]}

    def test_a_second_request_while_one_is_pending_is_a_409_with_the_state_code(self, client, world, legal, held):
        assert _request_release(client, _as(client, legal["legal1_a"]), held["hold"]).status_code == 204
        again = _request_release(client, _as(client, legal["legal2_a"]), held["hold"], reason="a second request")
        assert again.status_code == 409
        assert again.json() == {
            "detail": "A release can only be requested for a hold that is in force with no request pending (release_requested).",
            "code": "legal_hold_state",
        }
        assert _status(client, world, held["report"])[1] == ["placed", "release_requested"]

    def test_no_session_is_401_and_every_other_role_is_one_403_and_nothing_is_recorded(
        self, client, world, legal, held
    ):
        assert (
            _pair(client.post(f"/review/legal-holds/{held['hold']}/release-request", json={"reason": "r"}))
            == UNAUTHENTICATED
        )
        answers = {_pair(_request_release(client, _cookie(client, world, who), held["hold"])) for who in NOT_LEGAL}
        answers |= {
            _pair(_request_release(client, _cookie(client, world, who), held["hold"], reason=" ")) for who in NOT_LEGAL
        }
        assert answers == {FORBIDDEN}
        assert _status(client, world, held["report"]) == ("in_force", ["placed"])

    def test_another_organisations_hold_is_a_404_identical_to_one_that_exists_nowhere(self, client, world, legal, held):
        outsider = _as(client, legal["legal1_b"])
        answers = {
            _pair(_request_release(client, outsider, held["hold"])),
            _pair(_request_release(client, outsider, NOWHERE)),
            _pair(_request_release(client, outsider, MALFORMED)),
        }
        assert answers == {NOT_FOUND}
        assert _status(client, world, held["report"]) == ("in_force", ["placed"])

    def test_a_blank_reason_is_400_and_a_forged_field_is_422(self, client, world, legal, held):
        lawyer = _as(client, legal["legal1_a"])
        blank = _request_release(client, lawyer, held["hold"], reason="  ")
        assert (blank.status_code, blank.json()) == (400, {"detail": "A release request needs a reason."})
        forged = client.post(
            f"/review/legal-holds/{held['hold']}/release-request",
            json={"reason": "r", "org_id": NOWHERE},
            cookies=lawyer,
        )
        assert forged.status_code == 422
        assert _status(client, world, held["report"]) == ("in_force", ["placed"])


class TestReviewTheReleaseOfAHold:
    def test_a_different_person_authorises_and_the_hold_is_lifted_and_the_stores_flag_is_cleared(
        self, client, world, legal, held, fake
    ):
        assert _request_release(client, _as(client, legal["legal1_a"]), held["hold"]).status_code == 204
        response = _review_release(client, _as(client, legal["legal2_a"]), held["hold"], True)
        assert response.status_code == 204 and response.content == b""
        assert _status(client, world, held["report"]) == ("lifted", ["placed", "release_requested", "released"])
        assert _store_flags(fake, held["report"]) == [False, False, False]
        events = _hold_events(held["hold"])
        assert events[2][0] == "released" and events[2][1] == legal["legal2_a"]["user_id"]
        ((user_id, org_id, actor_role, outcome, resource_type, resource_id, details),) = _audit(
            "legal_hold_release_reviewed"
        )
        assert (user_id, org_id, outcome, resource_type, resource_id, actor_role) == (
            legal["legal2_a"]["user_id"],
            world["a"]["org_id"],
            "success",
            "legal_hold",
            held["hold"],
            LEGAL,
        )
        assert details == {"hold_id": held["hold"], "authorised": True}

    def test_declining_leaves_the_hold_in_force_and_the_store_flag_set_and_a_new_request_is_possible(
        self, client, world, legal, held, fake
    ):
        assert _request_release(client, _as(client, legal["legal1_a"]), held["hold"]).status_code == 204
        assert (
            _review_release(client, _as(client, legal["legal2_a"]), held["hold"], False, "not yet").status_code == 204
        )
        assert _status(client, world, held["report"]) == (
            "in_force",
            ["placed", "release_requested", "release_declined"],
        )
        assert _store_flags(fake, held["report"]) == [True, True, True]
        assert _audit("legal_hold_release_reviewed")[0][6] == {"hold_id": held["hold"], "authorised": False}
        assert (
            _request_release(client, _as(client, legal["legal1_a"]), held["hold"], reason="closed for real").status_code
            == 204
        )

    def test_the_requester_cannot_review_their_own_request_409_and_nothing_changes(
        self, client, world, legal, held, fake
    ):
        lawyer = _as(client, legal["legal1_a"])
        assert _request_release(client, lawyer, held["hold"]).status_code == 204
        refused = _review_release(client, lawyer, held["hold"], True, "self approval")
        assert refused.status_code == 409
        assert refused.json() == {
            "detail": "A release must be reviewed by a different authorised person than the one who requested it.",
            "code": "legal_hold_state",
        }
        assert _status(client, world, held["report"]) == ("release_requested", ["placed", "release_requested"])
        assert _store_flags(fake, held["report"]) == [True, True, True]

    def test_a_review_with_no_pending_request_is_a_409(self, client, world, legal, held):
        refused = _review_release(client, _as(client, legal["legal2_a"]), held["hold"], True)
        assert refused.status_code == 409
        assert refused.json() == {
            "detail": "There is no pending release request to review (in_force).",
            "code": "legal_hold_state",
        }

    def test_a_lifted_hold_cannot_be_reviewed_or_requested_again(self, client, world, legal, held):
        assert _request_release(client, _as(client, legal["legal1_a"]), held["hold"]).status_code == 204
        assert _review_release(client, _as(client, legal["legal2_a"]), held["hold"], True).status_code == 204
        assert _review_release(client, _as(client, legal["legal2_a"]), held["hold"], True).status_code == 409
        assert _request_release(client, _as(client, legal["legal1_a"]), held["hold"]).status_code == 409

    def test_the_stores_flag_stays_while_another_hold_on_the_report_is_in_force(self, client, world, legal, held, fake):
        second = _place(
            client, _as(client, legal["legal2_a"]), held["report"], reason="regulator", scope="copies"
        ).json()["hold_id"]
        assert _request_release(client, _as(client, legal["legal1_a"]), held["hold"]).status_code == 204
        assert _review_release(client, _as(client, legal["legal2_a"]), held["hold"], True).status_code == 204
        assert _store_flags(fake, held["report"]) == [True, True, True], f"hold {second} still covers the report"

    def test_no_session_is_401_and_every_other_role_is_one_403(self, client, world, legal, held):
        assert _request_release(client, _as(client, legal["legal1_a"]), held["hold"]).status_code == 204
        body = {"authorise": True, "reason": "r"}
        assert _pair(client.post(f"/review/legal-holds/{held['hold']}/release-review", json=body)) == UNAUTHENTICATED
        answers = {_pair(_review_release(client, _cookie(client, world, who), held["hold"])) for who in NOT_LEGAL}
        answers |= {
            _pair(_review_release(client, _cookie(client, world, who), held["hold"], reason="")) for who in NOT_LEGAL
        }
        assert answers == {FORBIDDEN}
        assert _status(client, world, held["report"])[0] == "release_requested"

    def test_another_organisations_hold_is_a_404_identical_to_one_that_exists_nowhere(self, client, world, legal, held):
        assert _request_release(client, _as(client, legal["legal1_a"]), held["hold"]).status_code == 204
        outsider = _as(client, legal["legal1_b"])
        answers = {
            _pair(_review_release(client, outsider, held["hold"])),
            _pair(_review_release(client, outsider, NOWHERE)),
            _pair(_review_release(client, outsider, MALFORMED)),
        }
        assert answers == {NOT_FOUND}
        assert _status(client, world, held["report"])[0] == "release_requested"

    def test_a_blank_reason_is_400_and_the_body_must_state_the_decision(self, client, world, legal, held):
        assert _request_release(client, _as(client, legal["legal1_a"]), held["hold"]).status_code == 204
        reviewer = _as(client, legal["legal2_a"])
        blank = _review_release(client, reviewer, held["hold"], True, "   ")
        assert (blank.status_code, blank.json()) == (400, {"detail": "A review needs a reason."})
        no_decision = client.post(
            f"/review/legal-holds/{held['hold']}/release-review", json={"reason": "r"}, cookies=reviewer
        )
        assert no_decision.status_code == 422
        assert _status(client, world, held["report"])[0] == "release_requested"

    def test_a_store_that_cannot_clear_the_flag_keeps_it_on_after_the_release_has_committed(
        self, client, world, legal, held, fake
    ):
        """QA round 3: the store's hold is cleared only AFTER the release commits (never before: a failed audit write or commit
        would otherwise leave the record saying "in force" over unprotected bytes). A store that cannot clear it then leaves the
        flag ON -- the safe direction -- and the release stands; reconcile_final_artifacts reports the mismatch and
        sync_legal_hold_to_store repairs it (test_qa_r3_legal_hold_release_after_commit.py)."""
        assert _request_release(client, _as(client, legal["legal1_a"]), held["hold"]).status_code == 204
        fake.fail_next = ArtifactStoreUnavailable("the store went away")
        response = _review_release(client, _as(client, legal["legal2_a"]), held["hold"], True)
        assert response.status_code == 204
        assert _status(client, world, held["report"]) == ("lifted", ["placed", "release_requested", "released"])
        assert _store_flags(fake, held["report"]) == [True, True, True]


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# POST /review/retraction-notifications/{id}/events
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════


def _event(client, who, notification, event, note=None, **extra):
    body = {"event": event, **({"note": note} if note is not None else {}), **extra}
    return client.post(f"/review/retraction-notifications/{notification}/events", json=body, cookies=who)


def _worklist(client, world, who="auditor", state="all"):
    return client.get(
        "/review/retraction-notifications", cookies=_cookie(client, world, who), params={"state": state}
    ).json()["notifications"]


@pytest.fixture()
def owed(client, world, reader, tmp_path, fake):
    """A released report retracted: one owed notification (the patient portal) in organisation A, with the report's id."""
    report = _published(client, world, reader, tmp_path)
    _retract(client, world, report)
    (row,) = [r for r in _worklist(client, world) if r["report_id"] == report]
    assert row["state"] == "owed" and row["consumer"] == "patient_portal"
    return {"report": report, "notification": row["notification_id"]}


class TestRecordARetractionNotificationEvent:
    def test_delivered_acknowledged_completed_each_201_with_the_event_id_in_order_and_the_worklist_follows(
        self, client, world, owed
    ):
        approver = _cookie(client, world, "approver")
        seen = []
        for event, note, state in (
            ("delivered", "telephoned the patient portal operator, Ms K", "delivered"),
            ("acknowledged", "Ms K confirmed by return call", "acknowledged"),
            ("completed", None, "completed"),
        ):
            response = _event(client, approver, owed["notification"], event, note)
            assert response.status_code == 201, response.text
            body = response.json()
            assert set(body) == {"id"} and UUID_RE.match(body["id"])
            seen.append(body["id"])
            (row,) = [r for r in _worklist(client, world) if r["notification_id"] == owed["notification"]]
            assert row["state"] == state and row[f"{event}_at"] is not None
        assert len(set(seen)) == 3
        rows = _rows(
            "SELECT event, note, actor_id, org_id FROM retraction_notification_events WHERE notification_id = %s ORDER BY recorded_at, id",
            (owed["notification"],),
        )
        assert [(e, n) for e, n, _a, _o in rows] == [
            ("delivered", "telephoned the patient portal operator, Ms K"),
            ("acknowledged", "Ms K confirmed by return call"),
            ("completed", None),
        ]
        assert {a for _e, _n, a, _o in rows} == {world["a"]["approver_id"]} and {o for *_x, o in rows} == {
            world["a"]["org_id"]
        }
        # a completed obligation leaves the default (open) worklist
        assert all(r["notification_id"] != owed["notification"] for r in _worklist(client, world, state="open"))
        # the audit rows: one per event, success, the approver, this organisation, the notification as the resource
        audit = _audit("retraction_notification_event", owed["notification"])
        assert [(a[3], a[6]["event"]) for a in audit] == [
            ("success", "delivered"),
            ("success", "acknowledged"),
            ("success", "completed"),
        ]
        assert {(a[0], a[1], a[4], a[5]) for a in audit} == {
            (world["a"]["approver_id"], world["a"]["org_id"], "retraction_notification", owed["notification"])
        }

    def test_the_administrator_may_record_too_and_the_auditor_who_may_list_may_not_record(self, client, world, owed):
        assert (
            _event(
                client, _cookie(client, world, "admin"), owed["notification"], "delivered", "by email, ticket 4411"
            ).status_code
            == 201
        )
        refused = _event(
            client, _cookie(client, world, "auditor"), owed["notification"], "acknowledged", "read-only role"
        )
        assert _pair(refused) == FORBIDDEN
        assert [r["state"] for r in _worklist(client, world) if r["notification_id"] == owed["notification"]] == [
            "delivered"
        ]

    def test_no_session_is_401_and_every_role_but_approver_and_administrator_is_one_403_and_nothing_is_recorded(
        self, client, world, owed
    ):
        assert (
            _pair(
                client.post(
                    f"/review/retraction-notifications/{owed['notification']}/events",
                    json={"event": "delivered", "note": "n"},
                )
            )
            == UNAUTHENTICATED
        )
        refused = ("orderer", "labtech", "auditor", "interpreter", "nobody")
        answers = {
            _pair(_event(client, _cookie(client, world, who), owed["notification"], "delivered", "n"))
            for who in refused
        }
        answers |= {
            _pair(_event(client, _cookie(client, world, who), owed["notification"], "no-such-event")) for who in refused
        }
        assert answers == {FORBIDDEN}
        assert _rows("SELECT count(*) FROM retraction_notification_events") == [(0,)]

    def test_the_other_organisations_approver_gets_a_404_identical_to_one_that_exists_nowhere_and_nothing_is_recorded(
        self, client, world, owed
    ):
        outsider = _cookie(client, world, "approver", "b")
        answers = {
            _pair(_event(client, outsider, owed["notification"], "delivered", "n")),
            _pair(_event(client, outsider, NOWHERE, "delivered", "n")),
            _pair(_event(client, outsider, MALFORMED, "delivered", "n")),
        }
        assert answers == {NOT_FOUND}
        assert _rows("SELECT count(*) FROM retraction_notification_events") == [(0,)]
        # and B's own worklist never shows A's obligation
        theirs = client.get(
            "/review/retraction-notifications", cookies=_cookie(client, world, "auditor", "b"), params={"state": "all"}
        )
        assert theirs.status_code == 200 and theirs.json() == {"notifications": []}

    def test_the_order_the_note_the_vocabulary_and_the_once_only_rule_are_400_with_the_domains_sentences(
        self, client, world, owed
    ):
        approver = _cookie(client, world, "approver")
        n = owed["notification"]

        def refused(event, note=None):
            r = _event(client, approver, n, event, note)
            assert r.status_code == 400, (event, r.status_code, r.text)
            return r.json()["detail"]

        assert refused("completed", "closed") == "A notification must be acknowledged before it can be completed."
        assert refused("acknowledged", "x") == "A notification must be delivered before it can be acknowledged."
        assert refused("sent", "x") == "event must be one of: delivered, acknowledged, completed."
        assert (
            refused("delivered")
            == "A 'delivered' record must say how and to whom the retraction was communicated (a note is required)."
        )
        assert (
            refused("delivered", "   ")
            == "A 'delivered' record must say how and to whom the retraction was communicated (a note is required)."
        )
        assert _event(client, approver, n, "delivered", "emailed by the lab manager").status_code == 201
        assert refused("delivered", "again") == "This notification is already recorded as delivered."
        assert refused("acknowledged", " ").startswith("A 'acknowledged' record must say how and to whom")
        assert (
            refused("completed", "skipping the acknowledgement")
            == "A notification must be acknowledged before it can be completed."
        )
        assert _rows("SELECT count(*) FROM retraction_notification_events") == [(1,)]

    def test_a_forged_field_or_a_missing_event_is_422_and_nothing_is_recorded(self, client, world, owed):
        approver = _cookie(client, world, "approver")
        n = owed["notification"]
        assert _event(client, approver, n, "delivered", "n", org_id=NOWHERE).status_code == 422
        assert _event(client, approver, n, "delivered", "n", actor_id=NOWHERE).status_code == 422
        assert (
            client.post(
                f"/review/retraction-notifications/{n}/events", json={"note": "n"}, cookies=approver
            ).status_code
            == 422
        )
        assert _rows("SELECT count(*) FROM retraction_notification_events") == [(0,)]


# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════
# GET /review/final-artifacts/reconciliation
# ═══════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════════

CLEAN = {"missing": [], "corrupt": [], "unavailable": [], "orphans": [], "hold_mismatch": [], "retention_short": []}


def _reconcile(client, who):
    return client.get("/review/final-artifacts/reconciliation", cookies=who)


class TestReconcileTheFinalArtifacts:
    def test_without_a_configured_store_the_answer_is_the_real_503(self, client, world, monkeypatch):
        """No `memory_store` fixture: the real settings resolver runs and finds nothing configured (the production state until D-07's
        provider settings are decided). Fail closed, not 200-with-nothing."""
        for name in (
            "CLINICAL_ARTIFACT_STORE",
            "CLINICAL_ARTIFACT_S3_BUCKET",
            "CLINICAL_ARTIFACT_LOCK_MODE",
            "CLINICAL_ARTIFACT_STAGING_RETENTION_DAYS",
        ):
            monkeypatch.delenv(name, raising=False)
        for who in ("auditor", "admin"):
            response = _reconcile(client, _cookie(client, world, who))
            assert response.status_code == 503
            assert response.json() == {
                "detail": "the artefact store could not be examined (ArtifactStoreNotConfigured)",
                "code": "final_artifact_store_unavailable",
            }

    def test_a_clean_organisation_is_200_with_the_checked_count_and_empty_findings(
        self, client, world, reader, tmp_path, fake
    ):
        for who in ("auditor", "admin"):
            response = _reconcile(client, _cookie(client, world, who))
            assert response.status_code == 200 and response.json() == {"checked": 0, **CLEAN}
        _published(client, world, reader, tmp_path)
        response = _reconcile(client, _cookie(client, world, "auditor"))
        assert response.status_code == 200 and response.json() == {"checked": 1, **CLEAN}

    def test_each_reconciliation_is_on_the_audit_record_with_the_counts_and_not_the_content(
        self, client, world, reader, tmp_path, fake
    ):
        _published(client, world, reader, tmp_path)
        assert _reconcile(client, _cookie(client, world, "auditor")).status_code == 200
        ((user_id, org_id, actor_role, outcome, resource_type, _rid, details),) = _audit("final_artifacts_reconciled")
        assert (user_id, org_id, outcome, resource_type, actor_role) == (
            world["a"]["auditor_id"],
            world["a"]["org_id"],
            "success",
            "report",
            "Auditor",
        )
        assert details == {"checked": 1, **{k: 0 for k in CLEAN}}

    def test_a_missing_a_corrupt_an_orphaned_and_a_held_mismatched_object_are_each_reported(
        self, client, world, legal, reader, tmp_path, fake
    ):
        report = _published(client, world, reader, tmp_path)
        ((full_key, full_v, short_key, short_v, res_key, res_v),) = _rows(
            "SELECT full_pdf_key, full_pdf_version_id, short_pdf_key, short_pdf_version_id, results_json_key, results_json_version_id "
            "FROM report_final_artifacts WHERE report_id = %s",
            (report,),
        )
        fake.tamper_for_test(full_key, full_v, b"tampered bytes")  # corrupt
        fake.tamper_for_test(short_key, short_v, None)  # missing
        fake.put_immutable(  # an orphan under the organisation's prefix that no row references
            f"final/{world['a']['org_id']}/stray/object",
            b"stray",
            __import__("hashlib").sha256(b"stray").hexdigest(),
            __import__("datetime").datetime.now(__import__("datetime").timezone.utc)
            + __import__("datetime").timedelta(days=30),
        )
        fake.set_legal_hold(res_key, res_v, True)  # the store says held, the database says not
        body = _reconcile(client, _cookie(client, world, "auditor")).json()
        assert body["checked"] == 1
        assert body["corrupt"] == [{"report_id": report, "kind": "full-pdf"}]
        assert body["missing"] == [{"report_id": report, "kind": "short-pdf"}]
        assert body["hold_mismatch"] == [
            {"report_id": report, "kind": "results-json", "database_hold": False, "store_hold": True}
        ]
        assert [o["key"] for o in body["orphans"]] == [f"final/{world['a']['org_id']}/stray/object"]
        assert body["unavailable"] == [] and body["retention_short"] == []

    def test_a_hold_in_the_record_and_in_the_store_reconciles_clean(self, client, world, legal, reader, tmp_path, fake):
        report = _published(client, world, reader, tmp_path)
        assert _place(client, _as(client, legal["legal1_a"]), report).status_code == 201
        assert _reconcile(client, _cookie(client, world, "auditor")).json() == {"checked": 1, **CLEAN}

    def test_no_session_is_401_and_every_other_role_is_one_403_before_the_store_is_touched(self, client, world, fake):
        assert _pair(client.get("/review/final-artifacts/reconciliation")) == UNAUTHENTICATED
        answers = {
            _pair(_reconcile(client, _cookie(client, world, who)))
            for who in ("orderer", "labtech", "interpreter", "approver", "nobody")
        }
        assert answers == {FORBIDDEN}
        assert fake.calls == []

    def test_the_other_organisation_sees_only_its_own_artefacts_and_none_of_the_first_ones_objects_are_orphans(
        self, client, world, reader, tmp_path, fake
    ):
        _published(client, world, reader, tmp_path)  # organisation A: one report with three stored objects
        a = _reconcile(client, _cookie(client, world, "auditor", "a")).json()
        b = _reconcile(client, _cookie(client, world, "auditor", "b")).json()
        assert a == {"checked": 1, **CLEAN}
        assert b == {"checked": 0, **CLEAN}, "B's reconciliation lists nothing of A's: not as checked, not as orphans"
