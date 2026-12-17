"""
QA_REPORT.md QA-F10: staff reads of patient data carried no `Cache-Control`, so a browser or an intermediary could keep a patient's
identity, results or report document. Two layers now say `no-store`:

  * the application: every route that answers with patient data is a `PrivateRoute` (patient portal) or a `StaffPrivateRoute`
    (the staff `/clinic`, `/lab` and `/review` routers), which set the header on every answer and every refusal;
  * the staff-portal nginx: its catch-all to the API adds `no-store` wherever the API set no Cache-Control of its own.

The HTTP behaviour is exercised end to end by qa/api_fuzz/test_authz_matrix.py::test_M4 and by the header census in
test_verify_data11_http_surface.py; this file pins the structure so a new router cannot quietly opt out.
"""

from __future__ import annotations

import pathlib

from clinical.route_classes import PrivateRoute, StaffPrivateRoute

REPO = pathlib.Path(__file__).resolve().parents[2]
PATIENT_DATA_PREFIXES = ("/clinic/", "/lab/", "/review/", "/portal/")
# Answers 204 or a refusal and never a patient's data; it shares the credentials router with the staff `/auth/password`.
NO_PATIENT_DATA = {("POST", "/portal/password")}


def _routes():
    from clinical import openapi_contract
    from clinical.app import app

    return list(openapi_contract.api_routes(app))


def test_every_route_that_answers_with_patient_data_sets_no_store():
    routes = [r for r in _routes() if r.path.startswith(PATIENT_DATA_PREFIXES)]
    assert routes, "no patient-data routes found: the census no longer reaches the app"
    cacheable = sorted(
        (sorted(r.methods), r.path)
        for r in routes
        if not isinstance(r, (PrivateRoute, StaffPrivateRoute))
        and not {(m, r.path) for m in r.methods} <= NO_PATIENT_DATA
    )
    assert cacheable == [], f"patient-data routes without a no-store route class: {cacheable}"


def test_the_portal_genome_routes_are_private_like_the_rest_of_the_portal():
    # read from the router itself: the app mounts it only when CLINICAL_ENABLE_PATIENT_GENOME is set
    from clinical.genome_endpoints import portal_genome_router

    genome = list(portal_genome_router.routes)
    assert genome and all(isinstance(r, PrivateRoute) for r in genome), [type(r).__name__ for r in genome]


def test_the_staff_portal_proxy_adds_no_store_to_api_answers_without_their_own_cache_header():
    text = (REPO / "deployment" / "staff-portal" / "templates" / "staff-portal.conf.template").read_text(
        encoding="utf-8"
    )
    assert "map $upstream_http_cache_control $geper_api_cache_control" in text
    map_block = text[
        text.index("map $upstream_http_cache_control") : text.index("}", text.index("map $upstream_http_cache_control"))
    ]
    assert '""      "no-store";' in map_block and 'default "";' in map_block
    api_location = text[text.rindex("location / {") :]
    api_location = api_location[: api_location.index("}")]
    assert "add_header Cache-Control $geper_api_cache_control always;" in api_location
