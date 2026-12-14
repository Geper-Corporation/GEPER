"""
UNIT TESTS of the platform plane that need NO database (WP2): the database-error translation (a fixed vocabulary, never a message), the reprs that must not leak
a secret, the Origin rule, the throttle wiring, and the pure helpers.
"""

from __future__ import annotations

import datetime as dt
import uuid

import pytest
from fastapi import HTTPException

from clinical import platform_access as pa
from clinical import platform_endpoints as pe


class FakeError(Exception):
    """A psycopg-shaped error: `sqlstate` and `diag` are all the translator reads."""

    def __init__(self, sqlstate, message="", constraint=None):
        super().__init__(message)
        self.sqlstate = sqlstate
        self.diag = type("Diag", (), {"message_primary": message, "constraint_name": constraint})()


class TestErrorTranslation:
    @pytest.mark.parametrize(
        "sqlstate, message, constraint, expected_class, expected_code",
        [
            (
                "28000",
                "platform_bind_session: no live session",
                None,
                pa.PlatformAuthenticationError,
                "authentication_failed",
            ),
            (
                "42501",
                "this transaction is not bound to a platform operator",
                None,
                pa.PlatformAuthenticationError,
                "authentication_failed",
            ),
            (
                "42501",
                "the bound platform operator is not active",
                None,
                pa.PlatformAuthenticationError,
                "authentication_failed",
            ),
            ("42501", "this act needs a support admin", None, pa.PlatformNotAllowedError, "forbidden"),
            (
                "42501",
                "two_person_rule: the approver must be another operator_admin",
                None,
                pa.PlatformNotAllowedError,
                "two_person_rule",
            ),
            (
                "42501",
                "reactivation_needs_request: a request by another operator",
                None,
                pa.PlatformNotAllowedError,
                "reactivation_needs_request",
            ),
            (
                "42501",
                "bootstrap_closed: the two bootstrap operators already exist",
                None,
                pa.PlatformNotAllowedError,
                "bootstrap_closed",
            ),
            (
                "22023",
                "invalid_name: the organisation name must be 2 to 200 characters",
                None,
                pa.PlatformInvalidError,
                "invalid_name",
            ),
            ("22023", "field_not_editable: org_code", None, pa.PlatformInvalidError, "field_not_editable"),
            ("22023", "a message that is not on the list", None, pa.PlatformInvalidError, "invalid_request"),
            (
                "23514",
                "new row violates check constraint organisations_org_code_format",
                None,
                pa.PlatformInvalidError,
                "invalid_request",
            ),
            (
                "23505",
                "duplicate key value",
                "organisations_platform_name_unique",
                pa.PlatformConflictError,
                "organisation_name_in_use",
            ),
            (
                "23505",
                "duplicate key value",
                "organisations_org_code_unique",
                pa.PlatformConflictError,
                "organisation_code_in_use",
            ),
            (
                "23505",
                "duplicate key value",
                "platform_operators_email_unique",
                pa.PlatformConflictError,
                "operator_email_in_use",
            ),
            ("23505", "invitation_already_pending", None, pa.PlatformConflictError, "invitation_already_pending"),
            ("23505", "user_email_in_use", None, pa.PlatformConflictError, "user_email_in_use"),
            ("P0002", "no such organisation", None, pa.PlatformNotFoundError, "not_found"),
            ("55000", "organisation_suspended", None, pa.PlatformConflictError, "organisation_suspended"),
            ("55000", "something unlisted", None, pa.PlatformConflictError, "conflict"),
            (
                "40001",
                "stale_organisation: the organisation changed",
                None,
                pa.PlatformConflictError,
                "stale_organisation",
            ),
            (
                "54000",
                "platform_mint_session: session minting rate limit",
                None,
                pa.PlatformThrottledError,
                "too_many_requests",
            ),
            ("XX000", "internal", None, pa.PlatformUnavailableError, "service_unavailable"),
            (None, "connection lost", None, pa.PlatformUnavailableError, "service_unavailable"),
        ],
    )
    def test_the_mapping(self, sqlstate, message, constraint, expected_class, expected_code):
        error = pa.translate_database_error(FakeError(sqlstate, message, constraint))
        assert type(error) is expected_class and error.code == expected_code

    def test_a_database_message_never_reaches_the_error(self):
        secret = "relation platform_operators column totp_secret of host db-prod-7 password=hunter2"
        for sqlstate in ("28000", "42501", "22023", "23514", "23505", "P0002", "55000", "40001", "54000", "XX000"):
            error = pa.translate_database_error(FakeError(sqlstate, secret, "some_constraint"))
            assert secret not in str(error) and "hunter2" not in str(error) and "db-prod-7" not in repr(error.__dict__)

    def test_every_error_class_has_the_status_the_contract_names(self):
        assert {
            pa.PlatformAuthenticationError: 401,
            pa.PlatformSecondFactorEnrolmentRequiredError: 403,
            pa.PlatformNotAllowedError: 403,
            pa.PlatformStepUpError: 403,
            pa.PlatformNotFoundError: 404,
            pa.PlatformConflictError: 409,
            pa.PlatformInvalidError: 422,
            pa.PlatformThrottledError: 429,
            pa.PlatformUnavailableError: 503,
        } == {
            cls: cls.status
            for cls in (
                pa.PlatformAuthenticationError,
                pa.PlatformSecondFactorEnrolmentRequiredError,
                pa.PlatformNotAllowedError,
                pa.PlatformStepUpError,
                pa.PlatformNotFoundError,
                pa.PlatformConflictError,
                pa.PlatformInvalidError,
                pa.PlatformThrottledError,
                pa.PlatformUnavailableError,
            )
        }

    def test_the_http_mapping_is_the_one_generic_401_or_a_code(self):
        generic = pe._http_error(pa.PlatformAuthenticationError())
        assert generic.status_code == 401 and generic.detail == "Authentication failed."
        # the enrolment hint is the ONE 401-family error that is a 403 with its own code (raised only after the password verified)
        hint = pe._http_error(pa.PlatformSecondFactorEnrolmentRequiredError())
        assert hint.status_code == 403 and hint.detail == "second_factor_enrolment_required"
        throttled = pe._http_error(pa.PlatformThrottledError())
        assert throttled.status_code == 429 and throttled.headers["Retry-After"]
        conflict = pe._http_error(pa.PlatformConflictError("stale_organisation"))
        assert (conflict.status_code, conflict.detail) == (409, "stale_organisation")


class TestSecretsDoNotLeakThroughReprs:
    def test_reprs_of_every_value_that_carries_a_secret(self):
        token = "T" * 43
        values = [
            pa.IssuedSession(token=token, session_id=uuid.uuid4(), operator_id=uuid.uuid4()),
            pa.OneTimeToken(token=token, expires_at=dt.datetime.now(dt.timezone.utc)),
            pa.ActivationBegin(
                secret="SECRETBASE32",
                provisioning_uri="otpauth://x?secret=SECRETBASE32",
                backup_codes=["0123456789"],
                ticket="TICKET",
            ),
            pa.PlatformSession(
                operator_id=uuid.uuid4(), role="support_agent", session_id=uuid.uuid4(), token_hash=b"\x01" * 32
            ),
        ]
        for value in values:
            text = repr(value) + str(value)
            for secret in (token, "SECRETBASE32", "0123456789", "TICKET", "\\x01\\x01", "b'\\x01"):
                assert secret not in text, (type(value).__name__, secret)


class TestOrigin:
    class Req:
        def __init__(self, method="POST", **headers):
            self.method = method
            self.headers = {k.replace("_", "-"): v for k, v in headers.items()}

    def check(self, **kw):
        method = kw.pop("method", "POST")
        try:
            pe._require_same_origin(self.Req(method, **kw))
            return None
        except HTTPException as exc:
            return exc.status_code, exc.detail

    def test_the_rule(self, monkeypatch):
        monkeypatch.delenv(pe.ALLOWED_ORIGINS_ENV, raising=False)
        assert self.check() is None  # no header at all: a non-browser client
        assert self.check(host="platform.example", origin="https://platform.example") is None
        assert self.check(host="platform.example:8443", origin="https://platform.example:8443") is None
        assert self.check(host="platform.example", origin="https://PLATFORM.example") is None
        assert self.check(host="platform.example", origin="https://evil.example") == (403, "forbidden_origin")
        assert self.check(host="platform.example", origin="https://platform.example.evil.example") == (
            403,
            "forbidden_origin",
        )
        assert self.check(host="platform.example", origin="null") == (403, "forbidden_origin")
        assert self.check(host="platform.example", origin="file:///x") == (403, "forbidden_origin")
        assert self.check(origin="https://platform.example") == (
            403,
            "forbidden_origin",
        )  # an Origin and no Host to compare it with
        assert self.check(sec_fetch_site="cross-site") == (403, "forbidden_origin")
        assert self.check(sec_fetch_site="same-site") == (403, "forbidden_origin")
        assert self.check(sec_fetch_site="same-origin", host="p", origin="https://p") is None
        assert self.check(sec_fetch_site="none") is None
        assert (
            self.check(method="GET", origin="https://evil.example", sec_fetch_site="cross-site") is None
        )  # a safe method is never refused here

    def test_the_allow_list_only_adds(self, monkeypatch):
        monkeypatch.setenv(pe.ALLOWED_ORIGINS_ENV, "https://console.example.org, https://other.example.org/")
        assert self.check(host="internal:8001", origin="https://console.example.org") is None
        assert self.check(host="internal:8001", origin="https://other.example.org") is None
        assert self.check(host="internal:8001", origin="https://evil.example") == (403, "forbidden_origin")
        assert (
            self.check(host="internal:8001", origin="https://internal:8001") is None
        )  # the same-host rule is still there
        assert self.check(sec_fetch_site="cross-site", host="internal:8001", origin="https://console.example.org") == (
            403,
            "forbidden_origin",
        )


class TestHelpers:
    def test_like_escapes_wildcards(self):
        assert pa._like("50%_off\\") == "%50\\%\\_off\\\\%"

    def test_ip_attribution_accepts_only_addresses(self):
        assert pa._ip("203.0.113.7") == "203.0.113.7" and pa._ip("2001:db8::1") == "2001:db8::1"
        assert (
            pa._ip("testclient") is None
            and pa._ip("") is None
            and pa._ip(None) is None
            and pa._ip("1.2.3.4; DROP") is None
        )

    def test_email_validation_and_keying(self):
        assert pa._email_key("  Ada@Example.ORG ") == "ada@example.org"
        assert (
            pa._valid_email("ada@example.org")
            and not pa._valid_email("ada@@example.org")
            and not pa._valid_email("ada example@x.org")
        )
        assert not pa._valid_email("a@b") and not pa._valid_email("x" * 320 + "@a.org")

    def test_the_token_helpers_never_repeat(self):
        seen = {pa.new_invitation_token()[0] for _ in range(200)}
        assert len(seen) == 200

    def test_the_dummy_hash_has_the_cost_of_the_hasher_in_use(self):
        from clinical.data_access import BcryptHasher

        cheap, dear = BcryptHasher(rounds=4), BcryptHasher(rounds=5)
        assert pa._dummy_hash_for(cheap).startswith("$2b$04$") and pa._dummy_hash_for(dear).startswith("$2b$05$")
        assert pa._dummy_hash_for(cheap) == pa._dummy_hash_for(
            BcryptHasher(rounds=4)
        )  # computed once per cost per process

    def test_the_sets_the_application_validates_match_the_databases(self):
        from clinical.data_access import IDENTITY_VERIFICATION_METHODS

        assert set(pe.IdentityVerificationRequest.model_fields["method"].annotation.__args__) == set(
            IDENTITY_VERIFICATION_METHODS
        )
        assert pa.OPERATOR_ROLES == ("support_admin", "support_lead", "support_agent", "support_viewer") and pa.ORGANISATION_STATUSES == (
            "pending",
            "active",
            "suspended",
        )
        assert set(pa.PROFILE_FIELDS) == {
            "address_line1",
            "address_line2",
            "city",
            "region",
            "postal_code",
            "country",
            "phone",
            "general_email",
            "authorised_contact_name",
            "authorised_contact_email",
            "authorised_contact_phone",
            "external_reference",
            "deployment_label",
            "deployment_notes",
        }

    def test_the_profile_flattening_of_the_nested_request_shape(self):
        body = pe.UpdateOrganisationRequest(
            expected_updated_at=dt.datetime.now(dt.timezone.utc),
            city=None,
            authorised_contact={"email": "a@h.test"},
            deployment={"notes": None},
        )
        assert body.profile() == {"city": None, "authorised_contact_email": "a@h.test", "deployment_notes": None}
        assert pe.RegisterOrganisationRequest(name="Hospital A").profile() == {}

    def test_every_request_model_rejects_unknown_and_nul(self):
        with pytest.raises(ValueError):
            pe.RegisterOrganisationRequest(name="Hospital A", operator_id=str(uuid.uuid4()))  # type: ignore[call-arg]
        with pytest.raises(ValueError):
            pe.RegisterOrganisationRequest(name="Hospital\x00A")
        with pytest.raises(ValueError):
            pe.LoginRequest(email="a@b.test", password="x\x00y", totp_code="123456")
        with pytest.raises(ValueError):
            pe.InviteRequest(email="a@b.test", totp_code="123456", expires_in_hours=10_000)
