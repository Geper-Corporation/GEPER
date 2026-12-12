"""
THE HOSPITAL DIRECTORY (migration 0044): the operator routes that write a listing (`clinical.platform_app`) and the public read service
(`clinical.directory_app`), against a real scratch PostgreSQL with the real roles `clinical_platform` and `clinical_directory`.

The claims: nothing is public until published; a draft, a withdrawn listing, a suspended hospital and an unknown id are one answer; only the
listed fields leave; the public role can do nothing but call the four directory functions; synthetic data needs a non-production database AND
the synthetic switch.
"""

from __future__ import annotations

import base64
import datetime as dt
import uuid

import pytest
from fastapi.testclient import TestClient

from clinical.tests.onb_db_support import fresh_org
from clinical.tests.platform_support import PlatformStack, audit_for, last_log_id
from clinical.tests.test_privilege_boundary import _LOCAL_TEST_PASSWORD
from clinical.tests.verify_data11_support import DSN, login_as, psycopg

pytestmark = pytest.mark.filterwarnings("ignore::DeprecationWarning")

ROLE = "clinical_directory"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
CARD = {"listing_id", "name", "city", "region", "country", "services", "has_logo", "synthetic"}
DETAIL = CARD | {"address_line1", "address_line2", "postal_code", "phone", "email", "website", "confirmed_on"}


@pytest.fixture(scope="module")
def stack():
    s = PlatformStack()
    yield s
    s.close()


@pytest.fixture(scope="module")
def operator(stack):
    return stack.admin("directory-admin")


@pytest.fixture()
def public(stack, monkeypatch):
    """The public app on a real `clinical_directory` login, with a fresh request limit."""
    from psycopg.conninfo import make_conninfo

    from clinical import directory_endpoints
    from clinical.auth_endpoints import _InProcessLoginThrottle
    from clinical.directory_app import app

    stack.su.execute(f"ALTER ROLE {ROLE} LOGIN PASSWORD '{_LOCAL_TEST_PASSWORD}'")  # noqa: S608
    monkeypatch.setenv("CLINICAL_DIRECTORY_DSN", make_conninfo(DSN, user=ROLE, password=_LOCAL_TEST_PASSWORD))
    monkeypatch.delenv("CLINICAL_PATIENT_REPORT_ALLOW_SYNTHETIC_DATA", raising=False)
    monkeypatch.setattr(directory_endpoints, "_THROTTLE", _InProcessLoginThrottle(100_000, 60, 64))
    with TestClient(app, base_url="https://testserver", raise_server_exceptions=False) as client:
        yield client


def organisation(stack) -> uuid.UUID:
    org, _, _ = fresh_org(stack.su, f"Hospital {uuid.uuid4().hex[:8]}", admin=False)
    return org


def fields(**over):
    return {
        "display_name": "Example Hospital",
        "address_line1": "1 Example Street",
        "city": "Exampleton",
        "region": "North",
        "country": "IN",
        "phone": "+00 000 000 200",
        "email": "records@example.test",
        "website": "https://example.test/genetics",
        "services": ["Genetic counselling"],
        **over,
    }


def url(org, tail=""):
    return f"/platform/organisations/{org}/listing{tail}"


def save(operator, org, expected=None, **over):
    r = operator.client.put(url(org), json=fields(expected_updated_at=expected, **over))
    assert r.status_code == 200, r.text
    return r.json()


def publish(operator, org, listing):
    return operator.client.post(
        url(org, "/publication"),
        json={"consent_reference": "agreement 1", "expected_updated_at": listing["updated_at"]},
    )


def listed(stack, operator, **over):
    org = organisation(stack)
    r = publish(operator, org, save(operator, org, **over))
    assert r.status_code == 200, r.text
    return org, r.json()


def names(public, **params):
    r = public.get("/directory/hospitals", params={"limit": 24, **params})
    assert r.status_code == 200, r.text
    return [item["name"] for item in r.json()["items"]]


class TestNothingIsPublicUntilPublished:
    def test_draft_then_published_then_edited_then_withdrawn(self, stack, operator, public):
        org = organisation(stack)
        name = f"Lifecycle {uuid.uuid4().hex[:8]}"
        draft = save(operator, org, display_name=name)
        assert draft["published_at"] is None and names(public, q=name) == []
        detail = f"/directory/hospitals/{draft['listing_id']}"
        unknown = public.get(f"/directory/hospitals/{uuid.uuid4()}")
        assert unknown.status_code == 404
        assert (public.get(detail).status_code, public.get(detail).content) == (404, unknown.content)

        since = last_log_id(stack.su)
        done = publish(operator, org, draft)
        assert done.status_code == 200, done.text
        assert done.json()["confirmed_by"] == str(operator.operator_id)
        assert [a[4] for a in audit_for(stack.su, since=since)] == ["directory_listing_published"]
        assert names(public, q=name) == [name]
        shown = public.get(detail)
        assert shown.status_code == 200 and set(shown.json()) == DETAIL
        assert shown.json()["confirmed_on"] == dt.datetime.now(dt.timezone.utc).date().isoformat()
        assert shown.headers["cache-control"] == "public, max-age=60" and "set-cookie" not in shown.headers
        assert set(public.get("/directory/hospitals", params={"q": name}).json()["items"][0]) == CARD
        assert "agreement 1" not in shown.text and str(org) not in shown.text

        edited = save(operator, org, expected=done.json()["updated_at"], display_name=name, phone="+00 000 000 201")
        assert edited["published_at"] is None and public.get(detail).status_code == 404

        again = publish(operator, org, edited)
        assert again.status_code == 200 and public.get(detail).status_code == 200
        gone = operator.client.post(url(org, "/withdrawal"), json={"reason": "asked to be removed"})
        assert gone.status_code == 200 and gone.json()["withdrawn_at"]
        assert public.get(detail).content == unknown.content and names(public, q=name) == []

    def test_a_suspended_hospital_leaves_the_directory_at_once(self, stack, operator, public):
        org, listing = listed(stack, operator, display_name=f"Suspended {uuid.uuid4().hex[:8]}")
        detail = f"/directory/hospitals/{listing['listing_id']}"
        assert public.get(detail).status_code == 200
        r = operator.client.post(f"/platform/organisations/{org}/suspension", json=operator.step(reason="test"))
        assert r.status_code == 200, r.text
        assert public.get(detail).status_code == 404
        refused = publish(operator, org, listing)
        assert (refused.status_code, refused.json()["detail"]) == (409, "organisation_not_active")

    def test_editing_the_internal_profile_changes_nothing_public(self, stack, operator, public):
        org, listing = listed(stack, operator, display_name=f"Copy {uuid.uuid4().hex[:8]}")
        stack.su.execute("UPDATE organisations SET phone = '+00 999', city = 'Elsewhere' WHERE org_id = %s", (org,))
        body = public.get(f"/directory/hospitals/{listing['listing_id']}").json()
        assert (body["phone"], body["city"]) == ("+00 000 000 200", "Exampleton")


class TestTheOperatorRoutes:
    def test_anonymous_and_stale_and_incomplete_are_refused(self, stack, operator):
        org = organisation(stack)
        assert stack.new_client().put(url(org), json=fields()).status_code == 401
        assert stack.new_client().get(url(org)).status_code == 401
        assert operator.client.get(url(org)).status_code == 404
        assert operator.client.put(url(uuid.uuid4()), json=fields()).status_code == 404
        draft = save(operator, org, city=None)
        r = publish(operator, org, draft)
        assert (r.status_code, r.json()["detail"]) == (422, "listing_incomplete")
        stale = operator.client.put(url(org), json=fields(expected_updated_at=None))
        assert (stale.status_code, stale.json()["detail"]) == (409, "stale_listing")

    @pytest.mark.parametrize(
        "bad",
        [
            {"website": "http://example.test"},
            {"website": "https://user@example.test"},
            {"website": "javascript:alert(1)"},
            {"email": "a@b.test?subject=x"},
            {"country": "India"},
            {"display_name": "x"},
            {"services": ["s"] * 13},
            {"services": [""]},
            {"org_id": str(uuid.uuid4())},
        ],
    )
    def test_bad_input_is_a_422_and_writes_nothing(self, stack, operator, bad):
        org = organisation(stack)
        assert operator.client.put(url(org), json=fields(**bad)).status_code == 422
        assert operator.client.get(url(org)).status_code == 404

    def test_the_logo_is_a_small_png_and_changing_it_unpublishes(self, stack, operator, public):
        org, listing = listed(stack, operator, display_name=f"Logo {uuid.uuid4().hex[:8]}")
        logo = f"/directory/hospitals/{listing['listing_id']}/logo"
        assert public.get(logo).status_code == 404
        for bad in (b"<svg/>", PNG + b"\x00" * 262_144):
            r = operator.client.put(
                url(org, "/logo"),
                json={"png_base64": base64.b64encode(bad).decode(), "expected_updated_at": listing["updated_at"]},
            )
            assert r.status_code == 422, r.status_code
        r = operator.client.put(
            url(org, "/logo"),
            json={"png_base64": base64.b64encode(PNG).decode(), "expected_updated_at": listing["updated_at"]},
        )
        assert r.status_code == 200 and r.json()["has_logo"] and r.json()["published_at"] is None, r.text
        assert public.get(logo).status_code == 404  # a draft again
        assert publish(operator, org, r.json()).status_code == 200
        shown = public.get(logo)
        assert shown.content == PNG and shown.headers["content-type"] == "image/png"
        assert shown.headers["x-content-type-options"] == "nosniff"


class TestSearching:
    def test_name_city_location_paging_and_wildcards(self, stack, operator, public):
        mark = uuid.uuid4().hex[:8]
        listed(stack, operator, display_name=f"A {mark}", city=f"Alpha{mark}", region=f"R{mark}")
        listed(stack, operator, display_name=f"B {mark}", city=f"Beta{mark}", region=f"R{mark}")
        assert names(public, q=mark.upper()) == [f"A {mark}", f"B {mark}"]
        assert names(public, q=f"beta{mark}") == [f"B {mark}"]
        assert names(public, region=f"R{mark}", city=f"Alpha{mark}", country="IN") == [f"A {mark}"]
        assert names(public, region=f"R{mark}", country="GB") == []
        assert names(public, q="%") == [] and names(public, q="_") == []
        first = public.get("/directory/hospitals", params={"q": mark, "limit": 1}).json()
        second = public.get("/directory/hospitals", params={"q": mark, "limit": 1, "offset": 1}).json()
        assert (first["has_more"], second["has_more"]) == (True, False)
        places = public.get("/directory/locations").json()
        assert {"country": "IN", "region": f"R{mark}", "city": f"Alpha{mark}"} in places

    @pytest.mark.parametrize(
        "params", [{"q": "x" * 101}, {"q": "a\x00b"}, {"limit": 25}, {"offset": 1001}, {"country": "in"}]
    )
    def test_out_of_bounds_is_a_422(self, public, params):
        assert public.get("/directory/hospitals", params=params).status_code == 422

    def test_the_request_limit_answers_429(self, public, monkeypatch):
        from clinical import directory_endpoints
        from clinical.auth_endpoints import _InProcessLoginThrottle

        monkeypatch.setattr(directory_endpoints, "_THROTTLE", _InProcessLoginThrottle(2, 60, 8))
        codes = [public.get("/directory/locations").status_code for _ in range(3)]
        assert codes == [200, 200, 429]

    def test_no_database_is_one_503_and_not_ready(self, public, monkeypatch):
        assert public.get("/readyz").status_code == 200
        monkeypatch.delenv("CLINICAL_DIRECTORY_DSN")
        assert public.get("/directory/locations").json() == {"detail": "service_unavailable"}
        assert public.get("/readyz").status_code == 503 and public.get("/healthz").status_code == 200

    def test_nothing_else_is_mounted_and_nothing_can_be_written(self, public):
        from clinical.directory_app import app

        paths = {(r.path, m) for r in app.routes for m in getattr(r, "methods", ())}
        assert {m for _, m in paths} <= {"GET", "HEAD"}
        assert all(p.startswith("/directory/") or p in ("/healthz", "/readyz") for p, _ in paths)


class TestSyntheticData:
    def test_it_needs_a_non_production_database_and_the_switch(self, stack, operator, public, monkeypatch):
        org = organisation(stack)
        name = f"Synthetic {uuid.uuid4().hex[:8]}"
        # marked synthetic exactly as an operator does it (clinical/data_provenance.py, migration 0045)
        from clinical import data_provenance

        data_provenance.record(
            stack.su, org_id=org, subject_type="organisation", subject_id=org, provenance="synthetic",
            method="test", reference="test", recorded_by="test",
        )
        draft = save(operator, org, display_name=name)
        refused = publish(operator, org, draft)
        assert (refused.status_code, refused.json()["detail"]) == (409, "synthetic_organisation")

        database = stack.su.execute("SELECT current_database()").fetchone()[0]
        stack.su.execute(f"ALTER DATABASE {database} SET clinical.data_environment = 'non_production'")  # noqa: S608
        try:
            done = publish(operator, org, draft)
            assert done.status_code == 200 and done.json()["synthetic"], done.text
            assert names(public, q=name) == []  # no switch
            monkeypatch.setenv("CLINICAL_DEPLOYMENT_ENVIRONMENT", "test")
            monkeypatch.setenv("CLINICAL_PATIENT_REPORT_ALLOW_SYNTHETIC_DATA", "1")
            assert names(public, q=name) == [name]
            assert public.get("/directory/hospitals", params={"q": name}).json()["items"][0]["synthetic"] is True
        finally:
            stack.su.execute(f"ALTER DATABASE {database} RESET clinical.data_environment")  # noqa: S608
        assert names(public, q=name) == []  # the switch alone is not enough


class TestPrivileges:
    def test_the_public_role_reaches_only_the_four_functions(self, stack, public):
        executable = {
            row[0]
            for row in stack.su.execute(
                "SELECT p.proname FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND p.prosecdef "
                "AND has_function_privilege(%s, p.oid, 'EXECUTE')",
                (ROLE,),
            )
        }
        assert executable == {"directory_search", "directory_detail", "directory_logo", "directory_locations"}
        readable = [
            row[0]
            for row in stack.su.execute(
                "SELECT c.relname FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r' "
                "AND has_any_column_privilege(%s, c.oid, 'SELECT, INSERT, UPDATE')",
                (ROLE,),
            )
        ]
        assert readable == ["schema_migrations"]

    @pytest.mark.parametrize("role", ["clinical_web", "clinical_auth", "clinical_platform"])
    def test_no_other_role_touches_the_table(self, stack, role):
        with login_as(role) as connection, pytest.raises(psycopg().errors.InsufficientPrivilege):
            connection.execute("SELECT * FROM directory_listings")

    def test_an_unbound_operator_connection_writes_nothing(self, stack):
        org = organisation(stack)
        with login_as("clinical_platform") as connection, pytest.raises(psycopg().errors.InsufficientPrivilege):
            connection.execute("SELECT platform_directory_withdraw(%s, 'x')", (org,))
