"""What Soma offers each staff member, from their own GEPER roles and capabilities.

GEPER answers `GET /auth/me/roles` with the person's roles and the capabilities
they grant (clinical/data_access.py, STAFF_CAPABILITIES). Soma uses that answer
to fit itself to the person:

- the start screen greets them by role and offers questions that belong to
  their work (`starters`);
- features they cannot use are not offered (`FEATURE_NEEDS`): a Lab technician
  is not shown the case panel that compares a VCF with reviewed reports;
- the model is told their roles (`prompt_note`), so it answers for their job
  and does not walk them through steps that GEPER would refuse them.

This is a convenience, never the authority: GEPER checks every request with the
person's own session, and Soma's own routes refuse a feature that the person's
capabilities do not include (`require`).

Outside hospital mode (one person's own Soma) there is no profile and nothing
is hidden.
"""
import contextlib
import contextvars

from . import SomaError

# Soma feature -> the GEPER capabilities it needs (all of them).
FEATURE_NEEDS = {
    # Choosing a patient: GEPER's patient search.
    "geper": ("patient.read",),
    # The case: comparing a VCF with the patient's reviewed report document.
    "compare": ("patient.read", "report.document.read"),
    # The comparison report is made from a comparison.
    "reports": ("patient.read", "report.document.read"),
}

# Each role's work, said to the person ("you ..."), for the greeting and the model.
ROLE_WORK = {
    "Orderer": "order tests, take consent and read your patients' results",
    "Lab technician": "receive samples, record QC and send analyses",
    "Interpreter": "interpret variants and prepare reports",
    "Approver": "check, approve and release reports",
    "Administrator": "manage staff accounts, roles and the system",
    "Auditor": "review the audit trail and compliance",
    "Legal and Privacy": "handle data requests, retention and legal holds",
}

# Start-screen questions for each role, most relevant first. Each is
# {id, icon, title, text, prompt}; `feature` names a feature card it stands for.
_STARTERS = {
    "Interpreter": [
        {"id": "role-compare", "feature": "compare"},
        {"id": "role-acmg", "icon": "helix", "title": "Weigh the ACMG evidence",
         "text": "Which ACMG/AMP criteria apply to a variant, and how strong each one is.",
         "prompt": "Which ACMG/AMP criteria would apply to a frameshift variant in BRCA2, and how strong is each one?"},
    ],
    "Approver": [
        {"id": "role-compare", "feature": "compare"},
        {"id": "role-signoff", "icon": "check", "title": "Check a report before sign-off",
         "text": "What to confirm before approving and releasing a report.",
         "prompt": "What should I check in a germline report before I approve and release it?"},
    ],
    "Orderer": [
        {"id": "role-consent", "icon": "message", "title": "Consent before ordering",
         "text": "What the patient must agree to before a germline test is ordered.",
         "prompt": "What consent does a patient need to give before I order a germline genetic test?"},
        {"id": "role-corrected", "icon": "message", "title": "A report was corrected",
         "text": "What a corrected report means and what to tell the patient.",
         "prompt": "One of my patient's reports was corrected. What does that mean and what should I do?"},
    ],
    "Lab technician": [
        {"id": "role-qc", "icon": "check", "title": "Sample QC",
         "text": "When a sample passes or fails QC, and what to record.",
         "prompt": "What QC checks decide whether a DNA sample passes, and what should I record when one fails?"},
        {"id": "role-reject", "icon": "message", "title": "Rejecting a sample",
         "text": "Common reasons a sample is rejected, and what happens next.",
         "prompt": "What are the common reasons a sample is rejected on receipt, and what happens next?"},
    ],
    "Administrator": [
        {"id": "role-roles", "icon": "message", "title": "Roles and access",
         "text": "Which role can do what in GEPER, and why some are kept apart.",
         "prompt": "Explain the GEPER staff roles and which one can do what. Why are some roles kept apart?"},
    ],
    "Auditor": [
        {"id": "role-audit", "icon": "message", "title": "Reading the audit trail",
         "text": "What GEPER records about each action, and what to look for.",
         "prompt": "What does GEPER record in its audit trail, and what should an auditor look for?"},
    ],
    "Legal and Privacy": [
        {"id": "role-dpr", "icon": "message", "title": "Data principal requests",
         "text": "The time limits for access, correction and erasure requests.",
         "prompt": "What are the time limits and steps for a data principal's access, correction or erasure request?"},
        {"id": "role-hold", "icon": "message", "title": "Legal holds and retention",
         "text": "How long records are kept, and what a legal hold changes.",
         "prompt": "How long are genetic test records kept, and what does a legal hold change?"},
    ],
}

# The order roles are considered in when someone holds more than one.
ROLE_ORDER = ("Interpreter", "Approver", "Orderer", "Lab technician", "Administrator", "Auditor", "Legal and Privacy")
MAX_STARTERS = 4


def allowed_features(capabilities):
    """Feature ids, of those in FEATURE_NEEDS, that the person's capabilities allow. None: not known, all allowed."""
    if capabilities is None:
        return sorted(FEATURE_NEEDS)
    held = set(capabilities)
    return sorted(f for f, needs in FEATURE_NEEDS.items() if held.issuperset(needs))


def hidden_features(capabilities):
    if capabilities is None:
        return []
    held = set(capabilities)
    return sorted(f for f, needs in FEATURE_NEEDS.items() if not held.issuperset(needs))


def _ordered(roles):
    roles = [r for r in roles or () if r]
    known = [r for r in ROLE_ORDER if r in roles]
    return known + sorted(r for r in roles if r not in ROLE_ORDER)


def starters(roles, capabilities):
    """Start-screen questions for these roles, without features the person cannot use."""
    hidden = set(hidden_features(capabilities))
    picked, seen = [], set()
    for role in _ordered(roles):
        for item in _STARTERS.get(role, ()):
            if item["id"] in seen or item.get("feature") in hidden:
                continue
            seen.add(item["id"])
            picked.append(dict(item))
    return picked[:MAX_STARTERS]


def _join(words):
    words = list(words)
    if len(words) <= 1:
        return "".join(words)
    return ", ".join(words[:-1]) + " and " + words[-1]


def greeting(roles):
    roles = _ordered(roles)
    if not roles:
        return {"title": "Ask a question",
                "text": "Your GEPER account has no staff role yet, so Soma can answer general questions only. "
                        "Ask your hospital's Administrator for the role your work needs."}
    article = lambda r: "an" if r[0] in "AEIOU" else "a"  # noqa: E731
    text = " ".join(f"As {article(r)} {r}, you {ROLE_WORK[r]}." for r in roles if r in ROLE_WORK)
    others = [r for r in roles if r not in ROLE_WORK]
    if others:
        text = (text + " " if text else "") + "Your roles: " + _join(others) + "."
    return {"title": "What do you need today?", "text": text + " Soma shows what your roles allow."}


def profile(roles, capabilities):
    """The bootstrap's `access` block: what this person's Soma looks like."""
    roles = _ordered(roles)
    capabilities = None if capabilities is None else sorted(set(capabilities))
    return {
        "roles": roles,
        "capabilities": capabilities,
        "features": {"allowed": allowed_features(capabilities), "hidden": hidden_features(capabilities)},
        "greeting": greeting(roles),
        "starters": starters(roles, capabilities),
    }


def prompt_note(roles, capabilities):
    """A short note for the model's instructions. Holds role names only: no identity."""
    roles = _ordered(roles)
    if not roles:
        return ("\n\nSTAFF MEMBER: this person has no GEPER staff role. Answer general questions; for anything in "
                "GEPER, say their hospital's Administrator assigns roles.")
    work = [f"{r} (they {ROLE_WORK[r]})".replace("your ", "their ") if r in ROLE_WORK else r for r in roles]
    hidden = hidden_features(capabilities)
    lines = [
        "\n\nSTAFF MEMBER: you are talking to a hospital staff member whose GEPER roles are: " + "; ".join(work) + ".",
        "Fit your answers to that work. When they ask how to do something in GEPER that their roles do not allow, "
        "say which role does it, instead of giving them the steps.",
    ]
    if "compare" in hidden:
        lines.append("Their roles do not include reading patients' report documents, so do not offer to compare a "
                     "VCF with a patient's reviewed report.")
    return " ".join(lines)


# ----- one chat turn ---------------------------------------------------------
_turn_note = contextvars.ContextVar("soma_role_note", default="")


@contextlib.contextmanager
def turn(note):
    """Within this block the model's instructions carry `note` (this thread only)."""
    marker = _turn_note.set(note or "")
    try:
        yield
    finally:
        _turn_note.reset(marker)


def current_note():
    return _turn_note.get()


# ----- route checks ----------------------------------------------------------
def require(capabilities, feature):
    """Refuse (403) a feature whose capabilities the person does not hold. None means no check (personal Soma)."""
    if capabilities is None:
        return
    needs = FEATURE_NEEDS.get(feature, ())
    missing = [c for c in needs if c not in set(capabilities)]
    if missing:
        error = SomaError("Your GEPER roles do not include this. Ask your hospital's Administrator if your work needs it.",
                          code="role_not_permitted", missing=missing)
        error.status = 403
        raise error
