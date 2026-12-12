"""Breach reporting clocks: two separate regimes, never merged.

CERT-In Directions of 28 April 2022 (s.70B(6) IT Act 2000), direction (ii): report the incident types listed in Annexure I
"within 6 hours of noticing such incidents or being brought to notice about such incidents". In force now. Partial information
may be reported first and completed "within reasonable time" (CERT-In FAQ Q30, May 2022).

DPDP Rules 2025, Rule 7: each affected Data Principal "without delay"; the Board "without delay" (initial description) and
"within seventy-two hours of becoming aware of the breach, or within such longer period as the Board may allow on a request made
in writing" (detailed report). Rule 7 is among Rules 3, 5 to 16, 22 and 23, which Rule 1(4) brings into force eighteen months after
the 13 November 2025 publication: 13 May 2027. Until then Rule 7 binds nobody.

This module only computes dates. It sends nothing, decides nothing about whether an event is a "personal data breach" or a
reportable CERT-In incident, and is not legal advice.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

CERT_IN_REPORT_HOURS = 6
DPDP_BOARD_DETAILED_REPORT_HOURS = 72
DPDP_RULE_7_IN_FORCE_FROM = dt.date(2027, 5, 13)  # Rule 1(4): eighteen months after the gazette of 13 Nov 2025
CERT_IN_LOG_RETENTION_DAYS = 180  # direction (iv): rolling, within Indian jurisdiction
DPDP_RULE_6_LOG_RETENTION_DAYS = 365  # Rule 6(1)(e): one year, unless another law requires otherwise


@dataclass(frozen=True)
class Obligation:
    regime: str
    what: str
    due: str  # an ISO-8601 instant, or the words "without delay" (no fixed hours in the text)
    in_force: bool
    basis: str


def obligations(aware_at: dt.datetime) -> list[Obligation]:
    """Every reporting duty a Data Fiduciary that is also a CERT-In "body corporate" would have, from the moment of awareness."""
    if aware_at.tzinfo is None:
        raise ValueError("aware_at must be timezone-aware")
    rule7 = aware_at.date() >= DPDP_RULE_7_IN_FORCE_FROM
    cert_due = aware_at + dt.timedelta(hours=CERT_IN_REPORT_HOURS)
    board_due = aware_at + dt.timedelta(hours=DPDP_BOARD_DETAILED_REPORT_HOURS)
    return [
        Obligation(
            "CERT-In",
            "report the incident (Annexure I type) to incident@cert-in.org.in; partial information is allowed first",
            cert_due.isoformat(),
            True,
            "CERT-In Directions 28.04.2022, direction (ii); FAQ Q30",
        ),
        Obligation(
            "DPDP",
            "intimate each affected Data Principal: nature, extent, timing, consequences, measures, safety steps, contact",
            "without delay",
            rule7,
            "DPDP Rules 2025, Rule 7(1)",
        ),
        Obligation(
            "DPDP",
            "intimate the Board: description, nature, extent, timing, location, likely impact",
            "without delay",
            rule7,
            "DPDP Rules 2025, Rule 7(2)(a)",
        ),
        Obligation(
            "DPDP",
            "give the Board the detailed report (facts, mitigation, findings on the cause, remedies, report of the intimations)",
            board_due.isoformat(),
            rule7,
            "DPDP Rules 2025, Rule 7(2)(b): 72 hours, or longer if the Board allows on a written request",
        ),
    ]


def seconds_until(due_iso: str, now: dt.datetime) -> float:
    return (dt.datetime.fromisoformat(due_iso) - now).total_seconds()
