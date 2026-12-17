"""Locust user mix for the clinical API (GET routes only). Run by test_load_locust.py, which plants synthetic data, starts the
server and passes everything through the environment: QA_LOAD_STAFF_COOKIE, QA_LOAD_PATIENT_COOKIE, QA_LOAD_IDS (JSON)."""

import json
import os

from locust import HttpUser, between, task

IDS = json.loads(os.environ.get("QA_LOAD_IDS", "{}"))
STAFF = {"Cookie": f"clinical_session={os.environ.get('QA_LOAD_STAFF_COOKIE', '')}"}
PATIENT = {"Cookie": f"clinical_patient_session={os.environ.get('QA_LOAD_PATIENT_COOKIE', '')}"}


class Staff(HttpUser):
    weight = 3
    wait_time = between(0.05, 0.3)

    @task(3)
    def patient(self):
        self.client.get(f"/clinic/patients/{IDS['patient_id']}", headers=STAFF, name="GET /clinic/patients/{id}")

    @task(2)
    def order(self):
        self.client.get(f"/clinic/orders/{IDS['order_id']}", headers=STAFF, name="GET /clinic/orders/{id}")

    @task(2)
    def report(self):
        self.client.get(f"/review/reports/{IDS['report_id']}", headers=STAFF, name="GET /review/reports/{id}")

    @task(1)
    def sample(self):
        self.client.get(f"/lab/samples/{IDS['passed_sample_id']}", headers=STAFF, name="GET /lab/samples/{id}")

    @task(1)
    def me(self):
        self.client.get("/auth/me", headers=STAFF, name="GET /auth/me")


class Patient(HttpUser):
    weight = 2
    wait_time = between(0.05, 0.3)

    @task(3)
    def me(self):
        self.client.get("/portal/me", headers=PATIENT, name="GET /portal/me")

    @task(2)
    def reports(self):
        self.client.get("/portal/me/reports", headers=PATIENT, name="GET /portal/me/reports")

    @task(2)
    def tests(self):
        self.client.get("/portal/me/tests", headers=PATIENT, name="GET /portal/me/tests")


class Anonymous(HttpUser):
    weight = 1
    wait_time = between(0.1, 0.5)

    @task
    def health(self):
        self.client.get("/healthz", name="GET /healthz")

    @task
    def refused(self):
        with self.client.get("/portal/me", name="GET /portal/me (no session)", catch_response=True) as r:
            if r.status_code == 401:
                r.success()
            else:
                r.failure(f"expected 401, got {r.status_code}")
