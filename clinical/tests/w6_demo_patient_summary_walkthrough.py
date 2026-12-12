# ruff: noqa: F811
"""DEMO WALKTHROUGH (synthetic data, emulated S3, real renderer): prints, step by step, what a patient can and cannot see of a report and its
plain-language summary. Opt-in, not named `test_*` (needs `moto`):
    pytest -s -o python_files='w6_*.py' clinical/tests/w6_demo_patient_summary_walkthrough.py
It changes no default: the deployment switch is set ONLY inside this run (monkeypatch). Nothing here is a clinical result, validation, or
evidence about real Amazon S3 (see w6_emulated_release_real_renderer.py for what the emulator does not prove).
"""

import json

import pytest

pytest.importorskip("moto")

from clinical.data_access import PATIENT_SUMMARY_ENV, DataAccess  # noqa: E402
from clinical.tests import w6_emulated_release_real_renderer as _w6  # noqa: E402
from clinical.tests.test_patient_report_summary import _get, _summary_url  # noqa: E402
from clinical.tests.test_release_to_patient_end_to_end import _prepare, _reports  # noqa: E402
from clinical.tests.test_w136_trends_retraction import _portal_login  # noqa: E402

client, clinical_dsn, conn, dao = _w6.client, _w6.clinical_dsn, _w6.conn, _w6.dao
reset_the_login_throttle, vcf, world, moto_store = _w6.reset_the_login_throttle, _w6.vcf, _w6.world, _w6.moto_store
pytestmark = _w6.pytestmark


def _show(title, response):
    body = response.json() if response.headers.get("content-type", "").startswith("application/json") else response.text
    print(f"\n--- {title}  [HTTP {response.status_code}]\n{json.dumps(body, indent=2, default=str)[:3500]}")


def test_walkthrough(client, dao, conn, world, vcf, moto_store, monkeypatch):
    from clinical.tests import test_w136_trends_retraction as w136

    monkeypatch.setattr(w136, "RUN_DOCUMENT", _w6.RUN_DOCUMENTS["one_engine_shaped_variant"])
    org = world["a"]
    ids, approver = _prepare(dao, conn, org, vcf)
    rid = ids["report_id"]
    cookie = _portal_login(client, org["org_id"], org["first_email"])
    pc = {"clinical_patient_session": cookie}

    print("\n=== 1. Switch OFF (the production default): the patient asks for the summary of an unreleased report")
    monkeypatch.delenv(PATIENT_SUMMARY_ENV, raising=False)
    _show("GET summary (nothing exists for the patient yet)", _get(client, cookie, _summary_url(ids)))

    print("\n=== 2. Staff side: finalise the signed report, preview then seal the summary (Approver who signed)")
    monkeypatch.setenv(PATIENT_SUMMARY_ENV, "1")
    dao.finalise_report(approver, rid)
    print("preview body:", json.dumps(dao.get_report_patient_summary(approver, rid), indent=2, default=str)[:3000])
    dao.seal_patient_summary(approver, rid)
    conn.commit()

    print("\n=== 3. Sealed but NOT released: the patient still sees nothing")
    print("reports list:", _reports(client, cookie))
    _show("GET summary", _get(client, cookie, _summary_url(ids)))

    print("\n=== 4. Released (gate ON, three locked artefacts in the emulated bucket)")
    dao.release_report(approver, rid)
    conn.commit()
    _show("GET /portal/me/reports", client.get("/portal/me/reports", cookies=pc))
    _show("GET summary (switch ON)", _get(client, cookie, _summary_url(ids)))

    print("\n=== 5. Same released report with the switch OFF again")
    monkeypatch.delenv(PATIENT_SUMMARY_ENV)
    _show("GET summary", _get(client, cookie, _summary_url(ids)))
    assert DataAccess  # keep the import used
