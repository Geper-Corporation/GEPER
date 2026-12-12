"""Skeletons for the two breach intimations of DPDP Rules 2025, Rule 7. They are drafts for Legal/Privacy to approve: this module
sends nothing and decides nothing. Every field the Rule names is REQUIRED; a missing one raises, so a notice cannot be produced
with a silent gap."""

from __future__ import annotations

PRINCIPAL_FIELDS = (
    "description",  # Rule 7(1)(a): nature, extent, timing of occurrence
    "consequences",  # 7(1)(b): consequences relevant to the person
    "mitigation",  # 7(1)(c): measures implemented and being implemented
    "safety_measures",  # 7(1)(d): what the person can do to protect their interests
    "contact",  # 7(1)(e): business contact of a person who can respond
)
BOARD_INITIAL_FIELDS = ("description", "nature", "extent", "timing", "location", "likely_impact")  # Rule 7(2)(a)
BOARD_DETAILED_FIELDS = (  # Rule 7(2)(b)(i)-(vi)
    "updated_description",
    "events_and_reasons",
    "mitigation",
    "findings_on_cause",
    "remedies_against_recurrence",
    "report_of_intimations_to_principals",
)


def _require(fields: tuple[str, ...], values: dict[str, str], label: str) -> None:
    missing = [f for f in fields if not str(values.get(f, "")).strip()]
    if missing:
        raise ValueError(f"{label}: missing {', '.join(missing)}")


def principal_notice(values: dict[str, str]) -> str:
    """Rule 7(1): concise, clear, plain language. Carries no other person's data."""
    _require(PRINCIPAL_FIELDS, values, "principal notice")
    return (
        "Notice about a security incident affecting your personal data\n\n"
        f"What happened: {values['description']}\n"
        f"What it may mean for you: {values['consequences']}\n"
        f"What we have done and are doing: {values['mitigation']}\n"
        f"What you can do: {values['safety_measures']}\n"
        f"Who to ask: {values['contact']}\n"
    )


def board_initial(values: dict[str, str]) -> dict[str, str]:
    _require(BOARD_INITIAL_FIELDS, values, "Board intimation (Rule 7(2)(a))")
    return {f: values[f] for f in BOARD_INITIAL_FIELDS}


def board_detailed(values: dict[str, str]) -> dict[str, str]:
    _require(BOARD_DETAILED_FIELDS, values, "Board detailed report (Rule 7(2)(b))")
    return {f: values[f] for f in BOARD_DETAILED_FIELDS}
