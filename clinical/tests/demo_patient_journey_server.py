"""
PATIENT JOURNEY DEMO SERVER (synthetic data only; NOT a deployment, NOT clinical use).

Starts the real clinical service against a SCRATCH PostgreSQL, seeds one synthetic hospital with one member of staff per role and eight
synthetic patients, each paused at a different step of the journey from test order to released report, and serves the staff console (from the separate geper-hospital-portal repository) at
/staff/ from the same origin. Everything goes through the real DataAccess writers, as the test suite and w6_prototype_server.py do.

    CLINICAL_TEST_DSN=postgresql://postgres@localhost:55432/demo CLINICAL_TEST_DB_DISPOSABLE=1 \
    python -m clinical.tests.demo_patient_journey_server --console ../geper-hospital-portal/staff-console --port 8800

WARNING: it DROPS and rebuilds the `public` schema of that database. Loopback only.

Demo-only switches, in THIS PROCESS only (never in a deployment):
  * staff second factor off (the synthetic accounts have no authenticator), as the test suite pins it;
  * the final-report store is an emulated Object-Lock bucket (moto) in memory; the report renderer is the real one;
  * POST /demo/samples/{sample_id}/sequencing-result stands in for the sequencing pipeline, which has no HTTP route: it records a
    synthetic result through the real `record_pipeline_result`, so the presenter can take one patient through every step live.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import pathlib
import sys
import tempfile
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

HOSPITAL = "Sunrise Genomics Hospital (demo)"
DOMAIN = "sunrise-demo.invalid"
PASSWORD = "Demo-Sunrise-2026!"
PANEL_TEST = "Hereditary Breast and Ovarian Cancer panel"
PANEL_GENES = ("BRCA1", "BRCA2")

STAFF = [
    # key, display name, roles, registration number (signing staff only)
    ("admin", "Dr Asha Menon", ("Administrator",), None),
    ("orderer", "Dr Rohan Mehta", ("Orderer",), None),
    ("lab", "Kiran Patel", ("Lab technician",), None),
    ("interpreter", "Dr Neha Gupta", ("Interpreter",), "MCI-DEMO-2041"),
    ("approver", "Dr Sanjay Rao", ("Approver",), "MCI-DEMO-1187"),
    ("auditor", "Farah Khan", ("Auditor",), None),
    ("legal", "Vivek Iyer", ("Legal and Privacy",), None),
]

# (name, date of birth, sex, MRN, where the journey stops, result)
PATIENTS = [
    ("Sana Kapoor", dt.date(1988, 4, 12), "F", "SGH-100231", "consented", None),
    ("Priya Nair", dt.date(1979, 9, 3), "F", "SGH-100198", "placed", None),
    ("Rahul Verma", dt.date(1984, 1, 27), "M", "SGH-100176", "sample", None),
    ("Ananya Iyer", dt.date(1992, 6, 18), "F", "SGH-100154", "qc_passed", None),
    ("Vikram Singh", dt.date(1975, 11, 30), "M", "SGH-100132", "draft", "pathogenic"),
    ("Meera Joshi", dt.date(1981, 2, 14), "F", "SGH-100117", "under_review", "pathogenic"),
    ("Arjun Rao", dt.date(1969, 7, 22), "M", "SGH-100103", "approved", "negative"),
    ("Kavya Menon", dt.date(1990, 12, 5), "F", "SGH-100089", "released", "negative"),
]

VCF_TEXT = (
    "##fileformat=VCFv4.2\n"
    "##assembly=GRCh38\n"
    "#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\tSAMPLE01\n"
    "chr17\t43106534\t.\tC\tA\t60\tPASS\t.\tGT\t0/1\n"
)


def run_document(kind: str) -> dict:
    """A synthetic result in the shape the engine writes (the suite's own engine-shaped documents; not engine output)."""
    import copy

    from clinical.tests import w6_emulated_release_real_renderer as w6
    from clinical.tests.panel_fixture import in_panel

    if kind == "negative":
        return copy.deepcopy(w6.RUN_DOCUMENTS["no_variants"])
    doc = copy.deepcopy(w6.RUN_DOCUMENTS["one_engine_shaped_variant"])
    doc["variants"] = [in_panel(v, "BRCA1") for v in doc["variants"]]
    return doc


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8800)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--console", required=True, help="the staff-console folder of geper-hospital-portal")
    ap.add_argument("--out", default="demo_accounts.json", help="where to write the demo sign-in details")
    args = ap.parse_args()
    dsn = os.getenv("CLINICAL_TEST_DSN")
    if not dsn or os.getenv("CLINICAL_TEST_DB_DISPOSABLE") != "1":
        print("Set CLINICAL_TEST_DSN to a SCRATCH database and CLINICAL_TEST_DB_DISPOSABLE=1 (its public schema is dropped).", file=sys.stderr)
        return 2
    if args.host not in ("127.0.0.1", "localhost"):
        print("Refusing to listen on anything but the loopback address: demo accounts, demo passwords.", file=sys.stderr)
        return 2
    console = pathlib.Path(args.console).resolve()
    if not (console / "index.html").is_file():
        print(f"{console} is not the staff-console folder (no index.html).", file=sys.stderr)
        return 2

    import boto3
    import moto
    import psycopg
    import uvicorn
    from fastapi import FastAPI, HTTPException
    from starlette.staticfiles import StaticFiles

    from clinical import artifact_store as astore
    from clinical import data_access as da_module
    from clinical.bootstrap import apply_schema, ensure_roles
    from clinical.data_access import PATIENT_SUMMARY_ENV, BcryptHasher, DataAccess
    from clinical.tests import test_patient_report_summary as summary_tests
    from clinical.tests import test_w136_trends_retraction as w136
    from clinical.tests.panel_fixture import record_panel

    os.environ.update(AWS_ACCESS_KEY_ID="demo", AWS_SECRET_ACCESS_KEY="demo", AWS_DEFAULT_REGION="us-east-1")
    for name in ("AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_S3", "AWS_PROFILE", "AWS_CA_BUNDLE"):
        os.environ.pop(name, None)

    conn = psycopg.connect(dsn, autocommit=False, connect_timeout=10)
    with conn.cursor() as cur:
        cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    ensure_roles(conn, app_password=w136.APP_PASSWORD, retention_password=w136.RETENTION_PASSWORD)
    apply_schema(conn)
    conn.commit()
    os.environ["CLINICAL_DSN"] = dsn
    os.environ["CLINICAL_TENANT_MODE"] = "legacy"
    os.environ.setdefault("CLINICAL_STAFF_SETUP_NETWORKS", "127.0.0.1/32")
    os.environ[PATIENT_SUMMARY_ENV] = "1"
    da_module._STAFF_MFA_MANDATORY = False  # DEMO ONLY: see the module docstring

    dao = DataAccess(conn, password_hasher=BcryptHasher(rounds=4))
    org_id = dao.create_organisation(HOSPITAL)
    t0 = dt.datetime.now(dt.timezone.utc)

    # ── staff: one person per role, so the two-person rule and every role's own view are real ──
    users = {}
    for key, name, roles, reg in STAFF:
        email = f"{key}@{DOMAIN}"
        user_id = dao.create_user(org_id, email, PASSWORD, full_name=name)
        with conn.cursor() as cur:
            for role in roles:
                cur.execute(
                    "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at, basis) VALUES (%s, %s, %s, %s, %s, %s)",
                    (user_id, org_id, role, user_id, t0, "Demo: synthetic account" if role == "Approver" else None),
                )
        users[key] = {"email": email, "name": name, "roles": list(roles), "user_id": user_id}
    conn.commit()
    sess = {key: dao.login(u["email"], org_id, PASSWORD) for key, u in users.items()}

    test_id = uuid.uuid4()
    with conn.cursor() as cur:
        cur.execute("INSERT INTO tests (test_id, org_id, name, assembly, status, created_at) VALUES (%s, %s, %s, %s, %s, %s)",
                    (test_id, org_id, PANEL_TEST, "GRCh38", "active", t0))
    record_panel(conn, org_id, test_id, users["admin"]["user_id"], PANEL_GENES)
    for key, name, _roles, reg in STAFF:
        if reg:  # a signed report prints the signer's name, registration number and hospital
            dao.set_clinician_identity(sess["admin"], users[key]["user_id"], name, reg, HOSPITAL)
    conn.commit()

    work = pathlib.Path(tempfile.mkdtemp(prefix="geper-demo-"))
    vcf_path = work / "demo.vcf"
    vcf_path.write_text(VCF_TEXT, encoding="utf-8")
    vcf_hash = hashlib.sha256(vcf_path.read_bytes()).hexdigest()

    def record_result(sample_id, kind):
        system = dao._create_system_session(org_id)
        result = dao.record_pipeline_result(system, sample_id, str(vcf_path), vcf_hash, run_document(kind))
        conn.commit()
        if kind == "negative":
            ids = {"sample_id": sample_id, "interpretation_id": result.interpretation_id}
            summary_tests._docs(dao, conn, {"org_id": org_id}, ids)  # the layer documents a patient summary is written from
        return result

    order_of_stops = ["consented", "placed", "sample", "qc_passed", "draft", "under_review", "approved", "released"]

    with moto.mock_aws():
        bucket = "demo-final-reports"
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket=bucket, ObjectLockEnabledForBucket=True)
        store = astore.S3ObjectStore(bucket=bucket, lock_mode="GOVERNANCE", prefix="", region="us-east-1")
        DataAccess._artifact_settings = lambda self: (store, 1)

        seeded = []
        for name, dob, sex, mrn, stop, result_kind in PATIENTS:
            reach = order_of_stops.index(stop)
            patient_id = dao.create_patient(sess["orderer"], name, dob, sex)
            dao.set_patient_mrn(sess["orderer"], patient_id, mrn)
            consent_id = dao.record_consent(sess["orderer"], patient_id, "testing")
            entry = {"name": name, "mrn": mrn, "stop": stop, "patient_id": str(patient_id)}
            conn.commit()
            if reach >= 1:
                order_id = dao.create_order(sess["orderer"], patient_id=patient_id, test_id=test_id, required_scope="testing",
                                            consent_id=consent_id, priority="routine",
                                            clinical_indication="Family history of breast cancer (demo)")
                dao.place_order(sess["orderer"], order_id)
                entry["order_id"] = str(order_id)
                conn.commit()
            if reach >= 2:
                sample_id = dao.receive_sample(sess["lab"], order_id, "blood")
                entry["sample_id"] = str(sample_id)
                conn.commit()
            if reach >= 3:
                dao.record_qc(sess["lab"], sample_id, "passed")
                conn.commit()
            if reach >= 4:
                result = record_result(sample_id, result_kind)
                entry["report_id"] = str(result.report_id)
            if reach >= 5:
                dao.record_sole_signatory_claim(sess["interpreter"], interpretation_id=result.interpretation_id,
                                                report_id=result.report_id, reason="Reviewed the panel result; agree with it.")
                dao.submit_for_review(sess["interpreter"], result.report_id)
                conn.commit()
            if reach >= 6:
                dao.approve_report(sess["approver"], result.report_id)
                conn.commit()
            if reach >= 7:
                dao.finalise_report(sess["approver"], result.report_id)
                dao.seal_patient_summary(sess["approver"], result.report_id)
                dao.release_report(sess["approver"], result.report_id)
                conn.commit()
            seeded.append(entry)
            print(f"  seeded {name:<14} -> {stop}", flush=True)

        from clinical.app import app as clinical_app

        demo = FastAPI()

        @demo.post("/samples/{sample_id}/sequencing-result")
        def simulate_sequencing(sample_id: str, kind: str = "pathogenic"):
            """DEMO ONLY: stands in for the sequencing pipeline (no HTTP route exists for it in GEPER)."""
            if kind not in ("pathogenic", "negative"):
                raise HTTPException(400, "kind is pathogenic or negative")
            try:
                result = record_result(uuid.UUID(sample_id), kind)
            except Exception as exc:  # the real writer's refusal, shown to the presenter
                conn.rollback()
                raise HTTPException(409, f"{type(exc).__name__}: {exc}") from None
            return {"report_id": str(result.report_id), "interpretation_id": str(result.interpretation_id)}

        @demo.get("/info")
        def info():
            return {"hospital": HOSPITAL, "demo": True}

        outer = FastAPI()
        outer.mount("/demo", demo)
        outer.mount("/staff", StaticFiles(directory=str(console), html=True))
        outer.mount("/", clinical_app)

        accounts = {"hospital": HOSPITAL, "org_id": str(org_id), "password": PASSWORD,
                    "staff": [{"email": u["email"], "name": u["name"], "roles": u["roles"]} for u in users.values()],
                    "patients": seeded}
        out = pathlib.Path(args.out)
        out.write_text(json.dumps(accounts, indent=2), encoding="utf-8")
        os.chmod(out, 0o600)
        print(f"\nDEMO ready (synthetic data only). Open http://{args.host}:{args.port}/staff/\n"
              f"  Organisation id: {org_id}\n  Password for every account: {PASSWORD}\n"
              + "".join(f"  {', '.join(u['roles']):<18} {u['email']}  ({u['name']})\n" for u in users.values())
              + f"  Sign-in details also in {out}\n  Ctrl+C to stop.\n", flush=True)
        uvicorn.run(outer, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
