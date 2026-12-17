"""
QA-F08 (the parts fixed here): an answer the API gives must match the OpenAPI contract.

  * A route that answers 422 both for its own refusal (a string `detail`) and for a malformed request (a list of problems) declares a
    model that allows both, `route_classes.UnprocessableResponse`. Declaring `detail: str` made every malformed-request 422 contradict
    the contract (Schemathesis: PATCH /admin/organisation, PATCH /admin/users/{user_id}, POST /admin/invitations, ...).
  * Every `/clinic/patients/{id}/genome/*` route declares the 404 it answers.
"""

from __future__ import annotations

import pytest
from pydantic import TypeAdapter

from clinical.route_classes import UnprocessableResponse


def _operations():
    from clinical.app import app

    for path, ops in app.openapi()["paths"].items():
        for method, op in ops.items():
            yield path, method, op


def test_the_422_model_accepts_both_shapes_a_route_answers():
    adapter = TypeAdapter(UnprocessableResponse)
    adapter.validate_python({"detail": "invalid_email"})
    adapter.validate_python({"detail": [{"loc": ["body", "items", 0], "msg": "Field required", "type": "missing"}]})
    adapter.validate_python(  # FastAPI's default shape (BoundedBodyRoute routers) carries extra keys
        {"detail": [{"loc": ["body", "x"], "msg": "m", "type": "t", "input": {}, "ctx": {}}]}
    )


@pytest.mark.parametrize(
    "path,method",
    [
        ("/admin/organisation", "patch"),
        ("/admin/invitations", "post"),
    ],
)
def test_the_flagged_routes_declare_the_two_shape_422(path, method):
    ops = {(p, m): op for p, m, op in _operations()}
    schema = ops[(path, method)]["responses"]["422"]["content"]["application/json"]["schema"]
    assert schema.get("$ref", "").endswith("/UnprocessableResponse"), schema


def test_no_422_is_declared_with_a_string_only_detail():
    from clinical.app import app

    components = app.openapi()["components"]["schemas"]
    offenders = []
    for path, method, op in _operations():
        ref = (
            op.get("responses", {})
            .get("422", {})
            .get("content", {})
            .get("application/json", {})
            .get("schema", {})
            .get("$ref")
        )
        if ref:
            detail = components[ref.rsplit("/", 1)[1]].get("properties", {}).get("detail", {})
            if detail.get("type") == "string":
                offenders.append(f"{method.upper()} {path}")
    assert not offenders, offenders


def test_every_clinic_genome_route_declares_its_404():
    missing = [
        f"{m.upper()} {p}"
        for p, m, op in _operations()
        if p.startswith("/clinic/patients/{patient_id}/genome") and "404" not in op.get("responses", {})
    ]
    genome = [p for p, _, _ in _operations() if p.startswith("/clinic/patients/{patient_id}/genome")]
    assert genome and not missing, missing


def test_every_undeclared_answers_entry_names_a_mounted_route_and_is_declared():
    from clinical import openapi_contract
    from clinical.app import app

    mounted = openapi_contract.mounted_operations(app)
    stale = [k for k in openapi_contract.UNDECLARED_ANSWERS if k not in mounted]
    assert not stale, f"entries for routes that are not mounted: {stale}"
    paths = app.openapi()["paths"]
    for (method, path), answers in openapi_contract.UNDECLARED_ANSWERS.items():
        declared = paths[path][method.lower()]["responses"]
        assert all(str(code) in declared for code in answers), (method, path, sorted(declared))


def test_every_route_with_a_body_declares_a_400():
    from clinical import openapi_contract
    from clinical.app import app

    paths = app.openapi()["paths"]
    routes = list(openapi_contract.api_routes(app))
    assert len(routes) > 100, "the walk no longer reaches the app's routes"
    missing = [
        f"{m} {r.path}"
        for r in routes
        if r.body_field is not None and r.include_in_schema
        for m in r.methods
        if "400" not in paths[r.path][m.lower()]["responses"]
    ]
    assert not missing, missing


def test_the_body_parse_400_carries_a_code_and_other_refusals_are_unchanged():
    from fastapi import FastAPI, HTTPException
    from fastapi.testclient import TestClient
    from pydantic import BaseModel

    from clinical import openapi_contract

    class Body(BaseModel):
        x: int

    probe = FastAPI()

    @probe.post("/p")
    def p(body: Body):
        raise HTTPException(status_code=400, detail="own refusal", headers={"Cache-Control": "no-store"})

    openapi_contract.apply(probe)
    client = TestClient(probe)
    # not UTF-8: FastAPI's 400 (a JSON syntax error is a 422 in this FastAPI)
    bad = client.post("/p", content=b'{"x": "\xff"}', headers={"content-type": "application/json"})
    assert bad.status_code == 400 and bad.json() == {
        "detail": openapi_contract.BODY_PARSE_DETAIL,
        "code": "invalid_json",
    }
    own = client.post("/p", json={"x": 1})
    assert (
        own.status_code == 400
        and own.json() == {"detail": "own refusal"}
        and own.headers["cache-control"] == "no-store"
    )
