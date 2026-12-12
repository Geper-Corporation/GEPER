"""QA audit BE-006: a request body larger than the ceiling is refused with 413 BEFORE it is parsed, on every route that can carry one.

The ceiling is an engineering default (4 MiB; `CLINICAL_MAX_REQUEST_BODY_BYTES`), enforced by a ROUTE CLASS (`BoundedBodyRoute`), not middleware (AUTH-11: the
application still has none). It is checked twice: the declared `Content-Length` (refused without reading anything) and the bytes actually received (so a chunked
body with no length is bounded too). The refusal is one fixed body and echoes nothing of what was sent. No database is needed: the refusal happens before any
dependency is resolved."""

import pytest
from fastapi.testclient import TestClient

from clinical.route_classes import (
    DEFAULT_REQUEST_BODY_LIMIT_BYTES,
    REQUEST_BODY_LIMIT_ENV,
    BoundedBodyRoute,
    request_body_limit_bytes,
)

BODY_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
LIMIT = 2000


def test_the_default_sits_above_the_two_million_character_field_the_input_bound_tests_pin():
    assert DEFAULT_REQUEST_BODY_LIMIT_BYTES > 2_000_000 + 1024  # test_stab_auth09_input_bounds sends a 2,000,000-character name and expects a 400, not a 413


def _routes(app):
    found = []

    def walk(routes):
        for route in routes:
            inner = getattr(route, "original_router", None)
            if inner is not None:
                walk(inner.routes)
                continue
            children = getattr(route, "routes", None)
            if children:
                walk(children)
                continue
            found.append(route)

    walk(app.routes)
    return found


@pytest.mark.parametrize("module", ["clinical.app", "clinical.platform_app"])
def test_every_route_that_can_carry_a_body_uses_the_bounded_route_class(module):
    import importlib

    app = importlib.import_module(module).app
    routes = _routes(app)
    carrying = [r for r in routes if BODY_METHODS & set(getattr(r, "methods", ()) or ())]
    assert len(carrying) > (15 if module == "clinical.platform_app" else 60), "the census would be vacuous"
    unbounded = sorted((sorted(r.methods), r.path) for r in carrying if not isinstance(r, BoundedBodyRoute))
    assert unbounded == [], f"a route that can carry a body is not bounded: {unbounded}"
    assert app.user_middleware == []  # AUTH-11 stays true: the bound is a route class, not middleware


class TestTheCeilingConfiguration:
    def test_unset_and_blank_give_the_default(self):
        assert request_body_limit_bytes({}) == DEFAULT_REQUEST_BODY_LIMIT_BYTES == 4 * 1024 * 1024
        assert request_body_limit_bytes({REQUEST_BODY_LIMIT_ENV: "  "}) == DEFAULT_REQUEST_BODY_LIMIT_BYTES

    def test_a_valid_value_is_taken(self):
        assert request_body_limit_bytes({REQUEST_BODY_LIMIT_ENV: "4096"}) == 4096

    @pytest.mark.parametrize("bad", ["abc", "1O", "0", "-5", "1.5", str(64 * 1024 * 1024 + 1)])
    def test_a_malformed_or_out_of_range_value_refuses_to_start_naming_the_variable(self, bad):
        with pytest.raises(ValueError, match=REQUEST_BODY_LIMIT_ENV):
            request_body_limit_bytes({REQUEST_BODY_LIMIT_ENV: bad})


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv(REQUEST_BODY_LIMIT_ENV, str(LIMIT))
    from clinical.app import app

    return TestClient(app, raise_server_exceptions=False)


ROUTES = ("/auth/login", "/portal/login", "/auth/activate/begin")  # three different routers (plain, plain, token routes with NoEchoRoute)


@pytest.mark.parametrize("path", ROUTES)
def test_a_declared_length_over_the_ceiling_is_refused_before_anything_is_read(client, path):
    secret = "x" * (LIMIT + 1)
    response = client.post(path, content=secret, headers={"content-type": "application/json"})
    assert response.status_code == 413
    assert response.json() == {"detail": "request_too_large"}
    assert secret[:20] not in response.text  # nothing of what was sent comes back


@pytest.mark.parametrize("path", ROUTES)
def test_a_chunked_body_with_no_length_is_bounded_too(client, path):
    def chunks():
        for _ in range(10):
            yield b"y" * 500  # 5000 bytes in total, no Content-Length

    response = client.post(path, content=chunks(), headers={"content-type": "application/json"})
    assert response.status_code == 413
    assert response.json() == {"detail": "request_too_large"}


@pytest.mark.parametrize("path", ROUTES)
def test_the_boundary_a_body_exactly_at_the_ceiling_is_not_refused_for_its_size(client, path):
    at = client.post(path, content=b"{" + b" " * (LIMIT - 2) + b"}", headers={"content-type": "application/json"})
    over = client.post(path, content=b"{" + b" " * (LIMIT - 1) + b"}", headers={"content-type": "application/json"})
    assert at.status_code != 413  # it may be refused for what it says (422/401/503 without a database), never for its size
    assert over.status_code == 413


def test_an_ordinary_small_request_is_untouched(client):
    response = client.post("/auth/login", json={"email": "a@b.test", "org_id": "x", "password": "p"})
    assert response.status_code != 413


def test_a_get_is_never_refused_for_size(client):
    assert client.get("/healthz").status_code == 200
