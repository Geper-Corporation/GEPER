"""QA audit BE-018: the root cause of the intermittent `test_onb53_retention_policy_routes` failure, and the pinned logic of its corrected assertion.

The old assertion was `"000000" not in env.whole_audit_text()`. The audit text is full of random identifiers; on 2026-12-09 a random user id
(`00000011-d687-4f4b-9192-223859f3071a`) began with six zeros and the assertion failed although nothing had been written down. The assertion is now
`env.audit_exposes("000000") == []`, which still fails when the code IS written (as a value, as part of free text, as a key, as a resource id) and no longer
fails because of a random identifier. Pure functions; no database."""

import uuid

from clinical.tests.onb_dao_support import audit_rows_exposing

ID_WITH_ZEROS = "00000011-d687-4f4b-9192-223859f3071a"
HEX_WITH_ZEROS = "ab" + "000000" + "cd" * 12


def test_a_random_identifier_that_happens_to_hold_the_digits_is_not_an_exposure():
    rows = [
        ("login_succeeded", {"user_id": ID_WITH_ZEROS, "session_ref": "sref_" + HEX_WITH_ZEROS}, ID_WITH_ZEROS),
        ("x", {"step_up_ref": HEX_WITH_ZEROS}, HEX_WITH_ZEROS),
    ]
    assert audit_rows_exposing(rows, "000000") == []


def test_the_code_written_as_a_whole_value_a_key_free_text_or_a_resource_id_is_found():
    for row in (
        ("a", {"totp_code": "000000"}, None),
        ("a", {"000000": True}, None),
        ("a", {"reason": "invalid_code 000000 refused"}, None),
        ("a", {"nested": [{"deep": "000000"}]}, None),
        ("a", {}, "000000"),
        ("000000", {}, None),
    ):
        assert audit_rows_exposing([row], "000000") == [row], row


def test_a_row_that_holds_both_an_identifier_with_the_digits_and_the_code_is_still_found():
    row = ("a", {"user_id": ID_WITH_ZEROS, "code": "000000"}, None)
    assert audit_rows_exposing([row], "000000") == [row]


def test_an_ordinary_run_of_random_identifiers_never_reports_a_short_needle():
    rows = [("a", {"id": str(uuid.uuid4()), "ref": "sref_" + uuid.uuid4().hex + uuid.uuid4().hex}, str(uuid.uuid4())) for _ in range(2000)]
    assert audit_rows_exposing(rows, "00000") == []  # five zeros: far likelier than six, yet identifiers are excused whatever they contain


def test_an_empty_needle_is_refused_because_it_would_be_found_everywhere():
    import pytest

    with pytest.raises(ValueError):
        audit_rows_exposing([("a", {}, None)], "")
