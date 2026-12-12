"""
Generating the final report for an approved report whose signing clinician has no printed identity (registration number, hospital) used to
escape as an unhandled HTTP 500. It is a condition the caller can put right, so it is a coded 409 (`signing_identity_incomplete`), nothing is
rendered or stored, and generating again after an Administrator sets the identity succeeds. Real database, real sessions; the renderer is the
counting fake of test_stab_rpt01_rpt04_routes.
"""

from __future__ import annotations

import os

import psycopg

from clinical.tests.test_stab_rpt01_rpt04_routes import (  # noqa: F401
    _cookie,
    _post,
    approval_body,
    client,
    clinical_dsn,
    conn,
    dao,
    fake,
    memory_store,
    reader,
    reset_the_login_throttle,
    under_review,
    world,
)

__fixtures__ = (client, clinical_dsn, conn, dao, reader, reset_the_login_throttle, world, fake, memory_store)


def _approve_without_identity(client, world, reader, tmp_path):
    flow = under_review(client, world, reader, tmp_path)
    done = _post(
        client,
        _cookie(client, world, "approver"),
        f"/review/reports/{flow['report_id']}/approval",
        approval_body(flow["report_id"]),
    )
    assert done.status_code == 204, done.text
    return flow["report_id"]


def test_an_incomplete_signing_identity_is_a_coded_409_not_a_500_and_is_recoverable(
    client, world, reader, tmp_path, fake
):
    report = _approve_without_identity(client, world, reader, tmp_path)
    approver = _cookie(client, world, "approver")
    path = f"/review/reports/{report}/final-report"

    refused = _post(client, approver, path)
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "signing_identity_incomplete"
    assert "registration_number" in refused.json()["detail"]
    assert fake == []  # nothing was rendered

    with psycopg.connect(os.environ["CLINICAL_DSN"]) as c, c.cursor() as cur:
        cur.execute(
            "UPDATE users SET full_name = 'Dr. Identity Approver', registration_number = 'R-9', hospital = 'H' WHERE user_id = %s",
            (str(world["a"]["approver_id"]),),
        )

    fixed = _post(client, approver, path)
    assert fixed.status_code == 201, fixed.text
    assert len(fake) == 1
