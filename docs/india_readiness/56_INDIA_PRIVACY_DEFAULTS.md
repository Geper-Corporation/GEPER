# 56. India privacy defaults (migration 0059): prototype defaults a lawyer must confirm

**These are engineering defaults, chosen so the five features work end to end. None of them is legal advice, and none has been reviewed by a
lawyer.** Each section below says what the system does by default and the question a lawyer must answer before a hospital relies on it.
The numbers live in one place in the code, `clinical/india_privacy.py` (and, where the database enforces them, in
`clinical/migrations/0059_india_privacy.sql`), so a change after review is a small, visible edit.

The patient-facing words are plain on purpose. The law references are in the code comments and here, not in what the patient reads.

## 1. Data contact (DPDP Rules 2025, Rule 9)

* **What it does.** An Administrator publishes the name, title, e-mail and optionally phone and address of the person who answers
  patients' questions about how their data is used (`PUT /admin/data-contact`). Every change is a new version; earlier versions stay
  readable with who set them (`GET /admin/data-contact`). The patient portal shows the latest (`GET /portal/me/data-contact`), or `null`
  until one is published. The same contact is used in the erasure e-mail and pre-filled into breach notice drafts.
* **Default.** No contact until the hospital sets one. Only an Administrator can set it; Administrator, Legal and Privacy and Auditor can read it.
* **For the lawyer.** Is the person a Data Protection Officer (a Significant Data Fiduciary must appoint one) or a contact person? Must
  the contact also appear in the privacy notice and on the hospital's website? Is a phone number or a postal address required?

## 2. Consent notice version (DPDP Act s.5, s.6; Rules 2025, Rule 3)

* **What it does.** Every consent recorded from now on stores the version and the SHA-256 of the privacy notice in force
  (`consents.notice_version`, `consents.notice_sha256`). Consents recorded earlier read `null`; nothing is invented for them. The patient sees
  the version on each consent (`GET /portal/me/consents`) and the current notice (`GET /portal/me/consent-notice`).
* **Default.** One notice for every hospital, version `2026-12-v1`, effective 14 December 2026, text in `clinical/india_privacy.py`
  (`CONSENT_NOTICE_TEXT`). A new text needs a new version string.
* **For the lawyer.** The notice TEXT itself (Rule 3 lists what it must contain: the data, the purposes, how to withdraw consent, how to
  exercise rights and complain to the Board). Should each hospital have its own notice? Must the notice be available in the languages of
  the Eighth Schedule? Does a consent recorded under an older notice need to be renewed when the notice changes?

## 3. Erasure (DPDP Act s.12(3); Rules 2025, Rule 8(2))

* **What it does.**
  1. The patient asks with the existing request route (`POST /portal/me/requests`, kind `erasure`).
  2. An Administrator or Legal and Privacy approves it (`POST /admin/data-principal-requests/{id}/erasure-approval`). At once the record is
     **restricted**: no new order can be created (409), the staff patient view carries `restriction: "erasure_scheduled"`, and the patient
     portal keeps working (the patient can still read and still send a request, which is how they object). The request is acknowledged.
  3. Deletion is scheduled **48 hours** after approval. The patient sees what will be deleted, when, and what is kept
     (`GET /portal/me/erasure`) and, where patient e-mails are switched on, gets an e-mail saying the same and whom to contact to object.
  4. Staff can cancel before the time (`POST /admin/erasures/{id}/cancellation`); the restriction is lifted and nothing is deleted.
  5. At the due time the retention run (`python -m clinical.retention_run --apply`) or an Administrator (`POST /admin/erasures/run-due`)
     carries it out, through the database function `erasure_complete_due`, on the database clock (no client can bring it forward).
* **What is deleted** (`india_privacy.ERASURE_DELETES`): the portal sign-in (e-mail address, mobile number, password; the login is disabled),
  the device and internet addresses of portal sessions, and the contact details recorded for the patient's guardians.
* **What is kept** (`india_privacy.ERASURE_KEEPS`): orders, samples, results and reports; the name, date of birth and hospital number on
  them; the audit log; the breach ledger. The record is marked `restriction: "erased"`, the request is resolved, and one audit row is
  written per erasure (`patient_erasure_completed`).
* **Defaults.** 48 hours (`ERASURE_WARNING_HOURS`; the database refuses less). The 48 hours run from approval whether or not an e-mail
  could be sent: the portal always shows the warning, and `warning_emailed` records whether an e-mail was queued.
* **Not done here.** Soma's chat history is kept by the Soma service (`soma-chatbot/`), outside this database, and is not deleted by this
  run. This backend has no booking-request table; if one is added it must join the list. Backups keep the old values until they expire.
* **For the lawyer.** Which records must be kept and for how long under the laboratory's and hospital's record-keeping duties (NABL /
  ISO 15189, the Clinical Establishments rules, medico-legal practice) and whether the name and date of birth on them may be kept; whether
  48 hours from approval is enough notice and whether it must run from a delivered e-mail; whether "restricted" (no new orders) is the
  right interim state; how backups must be treated; who may approve (Administrator, Legal and Privacy).

## 4. Breach notices to patients (DPDP Rules 2025, Rule 7)

* **What it does.** For an incident in the existing ledger, `GET /review/breach-incidents/{id}/draft?regime=...` returns a pre-filled
  content mapping (the incident summary, type, times, affected counts, the published data contact, standard safety advice) for a person to
  edit, then the existing prepare and approve steps. Once the notice to affected people (`dpdp_principal_notice`) is APPROVED,
  `POST /review/breach-reports/{report_id}/send-to-affected` gives it to each affected patient: posted to their portal
  (`GET /portal/me/breach-notices`) and, where patient e-mails are switched on, e-mailed to the address on their portal login. Each patient
  gets one `breach_notice_deliveries` row: `delivered` (channel `portal` or `portal and email`) or `could_not_deliver` (no portal login; staff
  must reach them another way: the existing notice worklist lists them). Sending again notifies nobody twice.
* **72 hours.** The Board's detailed report keeps its `due_at` (awareness + 72 hours); the incident view and the draft now also show
  `hours_left`.
* **For the lawyer.** The wording of the notice and of the safety advice; whether a portal post counts as intimation "in a concise, clear
  and plain manner" through the user account; how to reach patients without a portal login; whether a guardian must be told for a child.

## 5. A guardian's sign-in for a child (DPDP Rules 2025, Rule 10; Act s.2(f), s.9)

* **What it does.** An Administrator gives a guardian a portal login for a child
  (`POST /clinic/patients/{patient_id}/guardians/{guardian_id}/portal-login`, body `{"email"}`), only when the guardian holds a guardian
  authorisation for that child that is **verified** (under the existing guardian-consent policy, migration 0029), not withdrawn and not
  expired, and the child is **under 18**. The login starts with no usable password: the guardian sets one with "Forgot password?" on the sign-in page
  (`POST /portal/password-reset`, a code e-mailed to the guardian's address; the choice lists "As guardian of …"), signs in with Google
  or Microsoft (a verified address), or an Administrator sets a hand-over password through the existing `POST /admin/patient-logins/{id}/password`.
* **When it stops.** On the child's 18th birthday (on the hospital's local date; India's if no time zone is set) and as soon as no verified,
  unwithdrawn, unexpired authorisation is left. This is checked at sign-in AND on every portal request, so a live session ends at its next
  request. The child then gets their own login through the hospital (a guardian login does not block it).
* **Who is acting.** `GET /portal/me` carries `acting_as: {"kind": "guardian", "guardian_name", "relationship", "until"}` (null for the
  patient's own login), and every audit row written for the session carries `acting_guardian_id`.
* **One address, two accounts.** A parent may use the same e-mail for their own patient login and a guardian login. When one password opens
  both, sign-in answers 409 `organisation_choice_required` listing each account with `account_id` and a `label` ("As guardian of Asha");
  the person signs in again with that `account_id`. Google / Microsoft sign-in only works when the address has exactly one login.
* **Defaults.** Age 18, fixed (the Act's definition of a child), not the hospital's configurable age of majority for consent. One login per
  guardian.
* **For the lawyer.** Whether the existing verification methods are the "due diligence" Rule 10 requires; whether a guardian of a child
  aged 16-17 should see everything (results, reports) or less; what happens at 18 to records the guardian saw; whether the Fourth Schedule
  exemption for clinical establishments changes any of this.

## E-mails to patients

Both e-mails (the erasure warning and the breach notice) are **off by default**. They are sent only when the operator sets
`CLINICAL_PATIENT_PRIVACY_EMAILS=on` and outgoing mail is configured (the sign-in codes' SMTP settings). They are sent after the change is
committed, on a background thread; a failure never undoes the change and is logged without any address, name or patient identifier
(`clinical/patient_privacy_notices.py`).
