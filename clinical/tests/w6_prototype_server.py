# ruff: noqa: F811
"""PROTOTYPE SERVER (synthetic data only; NOT a deployment). Starts the real clinical service against a SCRATCH PostgreSQL, seeds one synthetic
organisation, two synthetic patients and one fully released report (finalised, patient summary sealed, released through the real gate), and serves a
small patient-portal page so a person can click through what a patient would see. The final-report store is an EMULATED bucket (moto, in this
process), so nothing here says anything about real Amazon S3; the report renderer is the real one; the result documents are synthetic.

    CLINICAL_TEST_DSN=postgresql://...scratch...  CLINICAL_TEST_DB_DISPOSABLE=1  python -m clinical.tests.w6_prototype_server --port 8780

WARNING: it DROPS and rebuilds the `public` schema of that database (as the test suite does); give it a database you do not care about.
Keep it on your own machine: no TLS to the database, test passwords, no key service. The patient-summary switch is turned on INSIDE THIS PROCESS ONLY.
The wording shown has NOT been approved by any clinician; the page says so.
"""

import argparse
import json
import os
import pathlib
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8780)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    dsn = os.getenv("CLINICAL_TEST_DSN")
    if not dsn or os.getenv("CLINICAL_TEST_DB_DISPOSABLE") != "1":
        print(
            "Set CLINICAL_TEST_DSN to a SCRATCH database and CLINICAL_TEST_DB_DISPOSABLE=1 (its public schema is dropped).",
            file=sys.stderr,
        )
        return 2
    if args.host not in ("127.0.0.1", "localhost"):
        print(
            "Refusing to listen on anything but the loopback address: this is a prototype with test credentials.",
            file=sys.stderr,
        )
        return 2

    import boto3
    import moto
    import psycopg
    import uvicorn
    from fastapi import FastAPI
    from starlette.staticfiles import StaticFiles

    from clinical import artifact_store as astore
    from clinical.bootstrap import apply_schema, ensure_roles
    from clinical.data_access import PATIENT_SUMMARY_ENV, BcryptHasher, DataAccess
    from clinical.tests import test_w134_patient_status as w134
    from clinical.tests import test_w136_trends_retraction as w136
    from clinical.tests.test_release_to_patient_end_to_end import _prepare

    # India: the guard in clinical/data_residency.py refuses a region outside India at start-up, and this
    # process goes on to import the app. The region is incidental here; the emulator client sets its own.
    os.environ.update(AWS_ACCESS_KEY_ID="testing", AWS_SECRET_ACCESS_KEY="testing", AWS_DEFAULT_REGION="ap-south-1")
    for name in ("AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3", "AWS_PROFILE", "AWS_CA_BUNDLE"):
        os.environ.pop(name, None)

    conn = psycopg.connect(dsn, autocommit=False, connect_timeout=10)
    with conn.cursor() as cur:
        cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    ensure_roles(conn, app_password=w136.APP_PASSWORD, retention_password=w136.RETENTION_PASSWORD)
    apply_schema(conn)
    conn.commit()
    os.environ["CLINICAL_DSN"] = dsn
    os.environ["CLINICAL_TENANT_MODE"] = "legacy"  # single-role local mode, as docs/india_readiness/47 does

    # an engine-shaped synthetic run document, so the real renderer has something to render
    from clinical.tests import w6_emulated_release_real_renderer as w6

    w136.RUN_DOCUMENT = w6.RUN_DOCUMENTS["one_engine_shaped_variant"]

    # PROTOTYPE ONLY: the synthetic staff accounts have no enrolled second factor, so staff MFA (mandatory in production) is switched off in
    # THIS PROCESS, exactly as the test suite pins it, so the staff page can sign in. Loopback only; the staff page says so.
    from clinical import data_access as da_module

    da_module._STAFF_MFA_MANDATORY = False
    dao = DataAccess(conn, password_hasher=BcryptHasher(rounds=4))
    org_id = dao.create_organisation("Prototype Org (synthetic)")
    staff = w134._staff(dao, conn, org_id, "staff@prototype.invalid")
    test_id = w134._catalogue_test(conn, org_id)
    first = dao.create_patient(staff, "Synthetic Patient One", w134.dt.date(1990, 1, 1), "F")
    second = dao.create_patient(staff, "Synthetic Patient Two", w134.dt.date(1985, 5, 5), "M")
    email_one, email_two = "patient.one@prototype.invalid", "patient.two@prototype.invalid"
    dao.enrol_patient_login(staff, first, email_one, w134.PASSWORD)
    dao.enrol_patient_login(staff, second, email_two, w134.PASSWORD)
    conn.commit()
    org = {"org_id": org_id, "staff": staff, "test_id": test_id, "first_patient": first, "second_patient": second}

    vcf_path = pathlib.Path(tempfile.mkdtemp(prefix="geper-proto-")) / "run.vcf"
    vcf_path.write_text(w136.VCF_TEXT, encoding="utf-8")
    import hashlib

    vcf = (str(vcf_path), hashlib.sha256(vcf_path.read_bytes()).hexdigest())

    os.environ[PATIENT_SUMMARY_ENV] = "1"  # this process only
    with moto.mock_aws():
        bucket = "prototype-final-artefacts"
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket=bucket, ObjectLockEnabledForBucket=True)
        store = astore.S3ObjectStore(bucket=bucket, lock_mode="GOVERNANCE", prefix="", region="us-east-1")
        DataAccess._artifact_settings = lambda self: (
            store,
            1,
        )  # the emulated store; same injection as the opt-in release checks

        ids, approver = _prepare(dao, conn, org, vcf)  # patient one: order -> sample -> analysis -> approved report
        rid = ids["report_id"]
        dao.finalise_report(approver, rid)
        dao.seal_patient_summary(approver, rid)
        dao.release_report(approver, rid)
        # patient two: a report that is APPROVED but not yet finalised, sealed or released: the staff page does those steps
        org_two = dict(org, first_patient=second)
        ids_two, approver_two = _prepare(dao, conn, org_two, vcf)
        # patient three: an order that has only been placed, with an open cancel request (shown in the staff inbox)
        third = dao.create_patient(staff, "Synthetic Patient Three", w134.dt.date(1978, 3, 3), "F")
        email_three = "patient.three@prototype.invalid"
        dao.enrol_patient_login(staff, third, email_three, w134.PASSWORD)
        order_three = w134._advance(dao, org, third, "placed")
        dao.submit_my_order_cancellation_request(
            dao.patient_login(email_three, org_id, w134.PASSWORD), order_three, "Prototype: I changed my mind."
        )
        conn.commit()

        static = pathlib.Path(tempfile.mkdtemp(prefix="geper-proto-static-"))
        for page in ("index.html", "staff.html"):
            (static / page).write_text((HERE / "prototype_static" / page).read_text(encoding="utf-8"), encoding="utf-8")
        (static / "config.json").write_text(
            json.dumps(
                {
                    "org_id": str(org_id),
                    "email": email_one,
                    "password": w134.PASSWORD,
                    "second_email": email_two,
                    "third_email": email_three,
                    "approver_email": f"second-approver@{org_id}.example",
                    "admin_email": "staff@prototype.invalid",
                    "report_awaiting_action": str(ids_two["report_id"]),
                }
            ),
            encoding="utf-8",
        )

        from clinical.app import app as clinical_app

        outer = FastAPI()
        outer.mount("/prototype", StaticFiles(directory=str(static), html=True))
        outer.mount("/", clinical_app)
        print(
            f"\nPROTOTYPE ready (synthetic data; wording not clinically approved).\n  Open http://{args.host}:{args.port}/prototype/\n"
            f"  Staff page:  http://{args.host}:{args.port}/prototype/staff.html\n"
            f"  Patient one:   {email_one}   (released report + summary)\n  Patient two:   {email_two}   (report approved; staff release it)\n"
            f"  Patient three: {email_three}   (placed order with a cancel request)\n  Password for all: {w134.PASSWORD}\n  Ctrl+C to stop.\n",
            flush=True,
        )
        uvicorn.run(outer, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
