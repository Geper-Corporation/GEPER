# 55. Clickable prototype: the patient's and staff views (synthetic data only)

**A prototype for judging the design. Not a deployment, not a medical report, not validated, and not approved by any clinician.** Every screen carries
a banner saying so. Validation and clinical review come after the design is accepted.

## Run it
Needs a SCRATCH PostgreSQL (its `public` schema is dropped), `moto` and the project's Python dependencies.
```bash
export CLINICAL_TEST_DSN='postgresql://postgres:<pw>@127.0.0.1:<port>/postgres' CLINICAL_TEST_DB_DISPOSABLE=1
PYTHONPATH=. python -m clinical.tests.w6_prototype_server --port 8780
# then open http://127.0.0.1:8780/prototype/   (stop with Ctrl+C)
```
It listens on the loopback address only and refuses any other host.

## What you can click
* **Patient one**: signs in, sees the order journey finished, a released report, and "Show summary" (the plain-language summary, doc 51).
* **Patient two**: signs in and sees a report that is approved and "waiting to be released". After staff release it (below), the same patient sees the report and the summary.
* **Patient three**: a placed order with an open cancel request (shown to staff in the inbox).
* **Staff page** (`/prototype/staff.html`): sign in as the demo **Approver** and run the four real steps on patient two's report: preview the summary,
  generate and store the final signed report, seal the summary, release. Pressing Release before step 2 is refused (HTTP 409): the gate is real.
  Sign in as the demo **Administrator** to read the cancel-request inbox.
Credentials are printed when the server starts (made-up).

![patient one](img/55_prototype_patient_one.png)

## What is real and what is not
* Real: the clinical service and its portal routes, the release gate, the sealed summary, the real report renderer, the real database schema.
* Emulated: the final-report store is an in-process S3 emulator (nothing about real Amazon S3, KMS or Object Lock behaviour is shown).
* Synthetic: all people, the sequencing result documents and the one variant. Nothing is an analysis result.
* **Staff MFA is switched OFF in this demo process** (as the test suite pins it) so the staff page can sign in; production requires it. The process listens
  on the loopback address only and the staff page says so in its banner.
* The patient-summary switch is on **inside this process only**; no default changes.

![staff release](img/55_prototype_staff_release.png)
![staff inbox](img/55_prototype_staff_inbox.png)

## Not shown
Ordering, sample receipt, QC, the analysis itself and clinical review are not on any page (the seed performs them through the real service before you start);
acknowledging, cancelling or resolving a cancel request is API only. There is no production-grade staff front end.
