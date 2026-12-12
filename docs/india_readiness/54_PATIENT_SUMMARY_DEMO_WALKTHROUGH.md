# 54. Seeing the patient summary: a demo walkthrough (synthetic data only)

**Not a deployment, not a clinical result, and not evidence about real Amazon S3.** Everything below is synthetic and ran against an
emulated S3 bucket (moto) with the real report renderer.

## Why the summary was not visible before
The patient summary (doc 51) is off by default and only reaches a patient after the report is **released**. Release needs a signed final
report in an Object-Lock store, which a plain local demo does not have. So a demo showed no summary. Nothing was broken.

## How to see it
```bash
pytest -s -o python_files='w6_*.py' clinical/tests/w6_demo_patient_summary_walkthrough.py   # needs moto and a scratch PostgreSQL
```
The switch (`CLINICAL_PATIENT_SUMMARY_ENABLED=1`) is set **only inside that run**. No default changes. For your own local prototype
(doc 47) you would set that variable for the service, **and** configure the final-artefact store; without the second, release is refused.
Turning it on for real patients still waits on the disclosure decisions in doc 50 and clinical approval of the wording.

## What the run printed (patient-facing parts)
```
=== 1. Switch OFF (the production default): the patient asks for the summary of an unreleased report
--- GET summary (nothing exists for the patient yet)  [HTTP 401]
{
  "detail": "Authentication failed."
}
=== 2. Staff side: finalise the signed report, preview then seal the summary (Approver who signed)
preview body: {
  "sealed": false,
  "body": {
    "template_version": "patient-summary/1",
    "items": [
      {
        "analysis_type": "small_variant",
        "title": "Small changes in genes",
        "state": "negative",
        "text": "No reportable change was found in the parts of this area that the test could examine. This does not rule out every genetic cause, because no test examines everything."
      }
    ],
    "next_steps": "Please speak with your clinician about this summary. They will explain what it means for you and what, if anything, happens next.",
    "limits": "This is a short summary written in plain words. It is not your full report and it is not medical advice. If anything here worries you, please speak with your clinician."
  },
  "body_sha256": "fc7811ac2cf296774cecc2db1d0dcb559ab46f6c4b6a8256682e7e823444fc5d",
  "sealed_at": null
}
=== 3. Sealed but NOT released: the patient still sees nothing
reports list: []
--- GET summary  [HTTP 401]
{
  "detail": "Authentication failed."
}
=== 4. Released (gate ON, three locked artefacts in the emulated bucket)
--- GET /portal/me/reports  [HTTP 200]
[
  {
    "report_id": "9115d399-6b12-4aab-b06c-4d5029427a25",
    "order_id": "8a8c253d-cdde-4f35-8eec-30d7fbddc54d",
    "released_at": "2026-12-11T23:14:59.017885+00:00",
    "is_retracted": false
  }
]
--- GET summary (switch ON)  [HTTP 200]
{
  "report_id": "9115d399-6b12-4aab-b06c-4d5029427a25",
  "released_at": "2026-12-11T23:14:59.017885+00:00",
  "template_version": "patient-summary/1",
  "items": [
    {
      "analysis_type": "small_variant",
      "title": "Small changes in genes",
      "state": "negative",
      "text": "No reportable change was found in the parts of this area that the test could examine. This does not rule out every genetic cause, because no test examines everything."
    }
  ],
  "next_steps": "Please speak with your clinician about this summary. They will explain what it means for you and what, if anything, happens next.",
  "limits": "This is a short summary written in plain words. It is not your full report and it is not medical advice. If anything here worries you, please speak with your clinician."
}
=== 5. Same released report with the switch OFF again
--- GET summary  [HTTP 401]
{
  "detail": "Authentication failed."
}
```
Reading it: with the switch off, or before release, the patient gets one identical anonymous refusal (HTTP 401) whatever the reason, so
nothing leaks about whether a summary exists. After release, with the switch on, the patient sees the fixed plain-language summary above.
The wording is a proposal pending clinical-lead approval.
