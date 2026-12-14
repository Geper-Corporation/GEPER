"""
clinical/india_privacy.py
─────────────────────────
INDIA PRIVACY DEFAULTS (migration 0059). The values below are PROTOTYPE DEFAULTS chosen by engineering so the features work end to end.
A lawyer must confirm or replace each one before a hospital relies on it; docs/india_readiness/56_INDIA_PRIVACY_DEFAULTS.md lists them
with the question each leaves open. Nothing here is a statement of what the law requires.

  * the privacy notice a consent is recorded under (DPDP Act s.5, s.6(1); Rules 2025, Rule 3): its version, text and SHA-256;
  * the erasure warning period (Rule 8(2): the Data Principal is told at least 48 hours before erasure) and the plain-language lists of
    what an erasure deletes and what it keeps (s.12(3) erasure, s.8(7) retention "unless retention is necessary for compliance with any
    law"; the clinical record is kept under the laboratory's record-keeping duties);
  * the age below which a guardian may sign in for a patient (Rule 10; s.2(f): a child is a person under eighteen).

The patient-facing words are plain on purpose. The law references live here, in comments and docstrings, not in what the patient reads.
"""

from __future__ import annotations

import datetime as _datetime
import hashlib

# ── the privacy notice (s.5; Rule 3) ──────────────────────────────────────────────────────────────────────────────────────────
# A new version of the text needs a new version string: a consent records the version AND the hash of the text it was given under,
# so changing the words under an old version string would make old consents point at words the patient never saw.
CONSENT_NOTICE_VERSION = "2026-12-v1"
CONSENT_NOTICE_EFFECTIVE_FROM = _datetime.datetime(2026, 12, 14, tzinfo=_datetime.timezone.utc)
CONSENT_NOTICE_TEXT = (
    "How your hospital uses your information\n\n"
    "Your hospital collects your name, date of birth, sex, contact details and the samples and results of the genetic tests your doctor "
    "orders. It uses them to carry out those tests, to write your report and to keep the medical record the law requires.\n\n"
    "Your results are shared only with the doctors and laboratory staff looking after your test, and with anyone you or the law allow.\n\n"
    "You can see a summary of what is held about you, ask for it to be corrected, ask for information you no longer want kept to be "
    "deleted, withdraw your consent, and make a complaint. Use 'My requests' in the patient portal, or contact the person named under "
    "'Questions about your data'. Withdrawing consent stops new work; it does not undo tests already done.\n\n"
    "If you are not satisfied with the answer, you may complain to the Data Protection Board of India."
)
CONSENT_NOTICE_SHA256 = hashlib.sha256(CONSENT_NOTICE_TEXT.encode("utf-8")).hexdigest()


def consent_notice() -> dict:
    """The notice in force: version, text, the date it applies from, and the SHA-256 recorded on each consent."""
    return {
        "version": CONSENT_NOTICE_VERSION,
        "text": CONSENT_NOTICE_TEXT,
        "effective_from": CONSENT_NOTICE_EFFECTIVE_FROM,
        "sha256": CONSENT_NOTICE_SHA256,
    }


# ── erasure (s.12(3); Rule 8(2)) ──────────────────────────────────────────────────────────────────────────────────────────────
# The database refuses a shorter period (patient_erasures_warning_period); a longer one is allowed.
ERASURE_WARNING_HOURS = 48

# What `erasure_complete_due` (migration 0059) deletes. Keep the two lists in step with that function.
ERASURE_DELETES = (
    "Your patient portal sign-in: your email address, mobile number and password",
    "The devices and internet addresses used to sign in to the portal",
    "Contact details recorded for your parent or guardian",
)
# What is KEPT, because the law requires the hospital and laboratory to keep it (clinical record retention; the audit trail; the breach
# record). A lawyer must confirm each line for the hospital's own obligations.
ERASURE_KEEPS = (
    "Your test orders, samples, results and reports, for as long as the law requires",
    "Your name, date of birth and hospital number on those records, so they stay linked to you",
    "The record of who looked at or changed your records",
    "Any record of a data breach that affected you",
)

# ── a guardian's sign-in for a child (Rule 10) ────────────────────────────────────────────────────────────────────────────────
# The same figure is in `patient_login_guardian` (migration 0059). It is the DPDP Act's age (s.2(f)), not the organisation's
# configurable age of majority for consent (`guardian_consent_policy_versions.age_of_majority`): the login ends on the 18th birthday.
GUARDIAN_LOGIN_AGE_LIMIT = 18

GUARDIAN_RELATIONSHIP_WORDS = {
    "mother": "mother",
    "father": "father",
    "legal_guardian": "legal guardian",
    "court_appointed_guardian": "court-appointed guardian",
    "other_lawful_guardian": "guardian",
}


def guardian_label(child_first_name: object) -> str:
    """The words a sign-in choice shows for a guardian's login, e.g. "As guardian of Asha"."""
    name = child_first_name.strip() if isinstance(child_first_name, str) else ""
    return f"As guardian of {name}" if name else "As a guardian"
