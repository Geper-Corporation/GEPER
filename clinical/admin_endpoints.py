"""
clinical/admin_endpoints.py
───────────────────────────
w152 (WAVE 2) — THE ADMINISTRATIVE HTTP SURFACE. The outermost layer, which
is the one that was missing.

WHY THIS FILE EXISTS, STATED AS THE MEASUREMENT AND NOT AS A STORY.
`w150-reachability-audit.md` counted fourteen unreachable capabilities and
found that in thirteen of them the broken link is the SAME one and it is the
outermost: no HTTP route and no CLI command. Not one of them is "a route
exists but nothing calls the domain method". Re-measured at `e1be7ab` by AST
(`ast.Call` nodes in production files, never grep — grep credits a docstring
as a caller, which is how `_release_report` came to be recorded as having
thirteen callers and zero calls): `assign_role`, `set_user_disabled`,
`set_patient_login_disabled` and `read_audit` each have ZERO production call
sites, and the seventeen production routes contain ZERO administrative ones.

So this is ONE MISSING SURFACE, not fourteen wiring problems, and this module
is that surface.

WHAT IS AND IS NOT IN IT.
Every handler below is a TRANSLATION — HTTP in, one existing domain method,
HTTP out. There is no business logic here, no second permission system, no
second session type, no second refusal vocabulary and no SQL. The role gate
is `DataAccess._require_role`, called from inside the domain method's own
body, exactly where it already was; this file never asks what roles a caller
holds and never decides. A handler that made that decision itself would be a
second authorisation system whose answer could drift from the first one's,
and the first one is the one the database's composite foreign keys back up.

Four capabilities were wired at w152, a fifth (role revocation) at w154, and
a sixth (patient credential issuance) at w155. The rest are NOT, each for a
stated reason, and the reasons are in `WHAT IS DELIBERATELY NOT HERE` at the
bottom of this docstring. A capability that needs a product decision is
stopped and carded rather than guessed.

w155 (WAVE 5) — TWO SHAPES OF ROUTE, AND WHICH ONE THE NEW ONE IS.
The requirement "a patient ID never comes from an unauthenticated public
request as authority" is met in this repository by TWO different mechanisms
and it matters which is which:

  DEFENCE BY ABSENT PARAMETER — the portal. `list_my_report_trend(self,
  patient_session)` takes NO patient identifier, so the wrong version is
  UNWRITABLE rather than merely untested. Every `/portal/` route is this
  shape and none of them may ever stop being it.

  AN AUTHENTICATED ADMINISTRATOR NAMING A TARGET — this surface, including
  `POST /admin/patients/{patient_id}/logins`. Administration is by definition
  acting on somebody else, so the identifier is in the path. It is not an
  authority claim and cannot become one: the caller is authenticated as
  STAFF, the ORGANISATION the identifier is resolved in comes from
  `Session.org_id` and never from the request, and the role gate runs before
  the identifier is read at all. A `patient_id` here selects a row WITHIN the
  caller's own tenant; it never selects an identity, and it never selects a
  tenant.

The one shape that exists nowhere is the third: an UNAUTHENTICATED request
carrying a patient identifier. There is no self-registration route, and
`test_w155_patient_administration.py` proves it by enumerating the served
surface rather than by asserting it.

──────────────────────────────────────────────────────────────────────────
THE SECURITY MODEL, IN THE ORDER A REQUEST MEETS IT
──────────────────────────────────────────────────────────────────────────

1. AUTHENTICATION — `Depends(_get_session)`, imported from
   `clinical/endpoints.py` and NOT reimplemented. It is the same dependency
   the exception routes use: `_presented_session_id` reads the cookie or the
   bearer header and shape-checks it while touching no database, then
   `DataAccess.session_valid` validates it. Every failure — absent, malformed,
   unknown, expired, terminated, or a PATIENT session id presented to a staff
   route — is `_anonymous_refusal()`: 401, `GENERIC_AUTH_ERROR`, byte for
   byte. There is no route on this router without that dependency, and
   `test_w152_admin_surface.py` proves that by enumerating the router rather
   than by reading it.

2. ORGANISATION CONTEXT — DERIVED, NEVER SUPPLIED. `Session.org_id` comes
   out of the `sessions` row. Not one route below accepts an organisation in
   a path segment, a query parameter or a body field, and the request models
   set `extra="forbid"` so that a body which tries to carry one is REFUSED
   rather than silently ignored — a silent ignore is correct today and is one
   careless `**body` away from not being.

   THE HOUSE PATTERN IS DEFENCE BY ABSENT PARAMETER and it is preferred
   wherever it is expressible: `list_my_report_trend(self, patient_session)`
   takes no patient identifier, so the wrong version is UNWRITABLE. An
   administrative route cannot be quite that shape — administration is by
   definition acting on somebody else — so the weaker form is used and it is
   the same rule one level down: the caller may name a TARGET, and the
   ORGANISATION that target is looked up in comes from the principal. Every
   domain method below binds `org_id = session.org_id` in its own SQL, and
   the schema's composite foreign keys refuse the row even if that layer were
   wrong.

3. ROLE AUTHORISATION — `_require_role`, inside the domain method, FIRST.
   Administrator for the three writes, Auditor for the audit read. The order
   is load-bearing and it is the domain layer's, not this file's:
   `assign_role`'s own docstring says "THE ORDER MATTERS: the Administrator
   check stays FIRST, so a caller without it learns nothing about which roles
   are assignable". Because the gate precedes every target read, a 403 from
   this surface is a function of the CALLER'S ROLES ALONE and carries no
   information whatever about whether the named target exists.

4. AUDIT ATTRIBUTION — `@auditable` on the domain method, unchanged and
   untouched. The actor is `session.user_id`, the organisation is
   `session.org_id`, the target is the `resource_id_param` the decorator
   already names. Nothing in this file writes an audit row.

   AND NOTHING IN THIS FILE COMPOSES TWO DECORATED METHODS INTO ONE
   OPERATION. `@auditable` COMMITS after each audit row it writes, so a
   handler assembled out of "check it, then do it" would commit the first
   half's audit row when the second half failed — an audit that records
   something that did not happen. Each handler calls EXACTLY ONE decorated
   domain method, which is why, for example, the disable routes do not
   read the user back to return it.

5. ERROR MODEL — THREE REFUSALS, EACH A SET OF SIZE ONE ACROSS THE WHOLE
   SURFACE. The precedent is `clinical/portal_endpoints.py`, whose refusals
   are one object, and `clinical/endpoints.py::_anonymous_refusal`, whose
   docstring explains why a per-case equality is not enough (Standing Rule 8:
   an oracle can live in the STATUS channel or the BODY channel, so both are
   pinned, as a set).

       401 + GENERIC_AUTH_ERROR   not authenticated, in any of its six ways
       403 + ADMIN_FORBIDDEN      authenticated, lacks the required role
       404 + ADMIN_NOT_FOUND      no such target IN THIS ORGANISATION

   `ADMIN_FORBIDDEN` and `ADMIN_NOT_FOUND` are module constants and are the
   same string on every route, so a caller cannot tell from a refusal WHICH
   administrative object it named, nor which role it was short of.

   THE SURFACE ALSO ANSWERS 400, 409 AND 422, AND NONE OF THE THREE IS AN
   IDENTIFIER CHANNEL. 400 is the role vocabulary (a closed public list of
   seven strings), raised after the gate. 422 is a request SHAPE refusal
   (a forbidden extra field, a missing one, a `limit` out of range) and is
   the one refusal FastAPI answers BEFORE the handler runs — which is why no
   route on this surface may ever put a VALUE check in a request model.
   Hazard, measured this run: validation order leaks. An `EmailStr` or a
   `min_length` on the enrolment body would be answered to a caller holding
   no Administrator role at all, and the refusal would then vary with
   something evaluated before the caller's authorisation was. The enrolment
   model therefore declares `str` and `str` and checks neither.
   409 is `PatientAlreadyEnrolledError`, raised strictly after the
   Administrator gate AND after the patient-exists-in-this-organisation
   read, so it is visible only to an Administrator naming a patient in their
   own tenant. It varies with nothing outside that tenant.

6. NO INFORMATION ORACLE. The 404 is the same object for an identifier that
   is malformed, an identifier that exists nowhere, and an identifier that
   names a REAL ROW IN ANOTHER ORGANISATION. That last case is the one a
   behavioural test cannot reach by accident — two randomly generated UUIDs
   never collide — so `test_w152_admin_surface.py` CONSTRUCTS the collision:
   it plants a real user, and a real patient credential, in organisation B
   and names them from an organisation A session. Without that row a missing
   `org_id` predicate is invisible to every other test in the file.

   THE 403/404 DISTINCTION IS NOT AN ORACLE, and this is the reasoning rather
   than an assertion. A distinction leaks only if it varies with something the
   caller is not entitled to know. Here 403 depends on the caller's own roles
   and NOTHING else — the gate runs before any target is read, so a
   non-Administrator gets the identical 403 whether the target is real,
   invented, or in another tenant. And 404 depends on existence-within-the-
   caller's-own-organisation and nothing else. Neither varies with the
   existence of another tenant's row. Collapsing 403 into 404 as well would
   cost an Administrator any way to tell "I am not an Administrator" from "no
   such user" and buy nothing.

──────────────────────────────────────────────────────────────────────────
WHAT THIS SURFACE DOES NOT CLAIM — READ THIS BEFORE BELIEVING ANY OF IT
──────────────────────────────────────────────────────────────────────────

CORRECTION (IDN-21): the next paragraph records the state when it was written. The first-administrator deadlock it
names was closed by `clinical/provision.py` (`python -m clinical.provision`: an organisation and its first Administrator
through `DataAccess.provision_organisation`; w153/w165). These routes ARE reachable in a provisioned deployment.

NO ROUTE IN THIS FILE IS REACHABLE BY A REAL DEPLOYMENT TODAY. Every one of
them requires a session holding Administrator or Auditor, and `assign_role`
is the only production writer of a human role assignment while itself
requiring an existing Administrator. A fresh deployment has none: measured at
`e1be7ab`, `INSERT INTO role_assignments` occurs at exactly two production
sites, one inside `assign_role` and one that writes `'System'`, which w141
made unassignable to people. That is the first-administrator deadlock and it
is WAVE 3's, not this wave's.

So these routes are IMPLEMENTED + UNREACHABLE, in the report's own
vocabulary, and they are classified that way rather than as complete. The
tests provision their Administrator BY INSERTING THE ROLE ROW DIRECTLY, the
same way `test_identity.py::admin_session` and
`test_w133_staff_revocation.py::_staff_session` already do — a FIXTURE, not
a bootstrap. No bootstrap was invented here to make this file's own tests
pass; inventing one would be doing Wave 3's work badly and would have to be a
permanent part of the product.

──────────────────────────────────────────────────────────────────────────
WHAT IS DELIBERATELY NOT HERE, AND WHY — each of these is a card, not an
oversight. See `hive/agents/god/w152-decision-cards.md`.
──────────────────────────────────────────────────────────────────────────

* ORGANISATION CREATION (`create_organisation`) and STAFF CREATION
  (`create_user`). Both are `@auditable(requires_session=False)` and neither
  has a `_require_role` call anywhere in its body — AST-confirmed, not read
  off the docstring. A route onto either would therefore be an UNAUTHENTICATED
  route that creates a tenant or a principal, or it would need an
  authorisation rule invented at the HTTP layer, which is the second
  permission system this wave is forbidden to build. Which principal may
  create an organisation, and may create a user, is a product decision nobody
  has made. STOPPED.

* FIRST ADMINISTRATOR PROVISIONING. The deadlock above. WAVE 3.

* ROLE REVOCATION. ABSENT AT `e1be7ab`, WHERE THIS BULLET WAS WRITTEN, AND
  BUILT AT w154 (WAVE 4). The measurement that made it absent was right: no
  `DataAccess` method had `revoke` in its name and `revoked_at`/`revoked_by`
  appeared only in `revoked_at IS NULL` read predicates, so the enforcement
  model was continuous and strong and the state it enforced on had no writer.
  `DataAccess.revoke_role` is now that writer and `DELETE
  /admin/users/{user_id}/roles/{role}` is its route. It ends no sessions, and
  that is a measurement rather than an omission -- see the method's own
  docstring, and `revoke_role` below.

* PATIENT CREDENTIAL ISSUANCE (`enrol_patient_login`). STOPPED AT w152 AND
  WIRED AT w155 (WAVE 5). The w152 reasoning is left standing below in full,
  because it was right when it was written and because the thing that changed
  is not the code — it is the authority. READ BOTH HALVES.

  w152's ground, unedited: "Administrator-gated and audited, so it is
  mechanically pure wiring — and it is stopped anyway, on the one ground this
  wave is not allowed to resolve. `GEPER_CLINICAL_PLATFORM_SPEC.md` §16 reads
  '**Recommendation: no patient access in v1**', and carries an unanswered
  EXPERT call-out about what counselling provision must accompany patient
  access. Seven `/portal/` routes are nevertheless mounted and tested, and the
  tension is reported and unresolved. Issuing the credential is the act that
  converts that recommendation into a live patient-facing deployment — nothing
  else can, because there is no self-registration path of any kind. That is a
  product decision, and this wave does not silently reinterpret the product
  spec."

  WHAT SUPERSEDED IT. The human's Wave 5 dispatch instructs, in terms, "Wire
  patient enrolment and credential operations through the administrative
  surface", and sets eight requirements for it, the first being
  Administrator-only enrolment. A product decision that has been MADE is not
  the same object as one that is missing, and the thing w152 correctly refused
  to do — settle §16 BY IMPLEMENTATION — is not what w155 did: the ruling came
  first and from the person entitled to make it. `POST
  /admin/patients/{patient_id}/logins` is that wiring.

  AND THE TENSION IS RECORDED RATHER THAN DISSOLVED, WHICH IS THE PART A
  LATER READER NEEDS. §16 still says what it says. The EXPERT call-out about
  counselling provision is still unanswered. Seven `/portal/` routes and now
  one issuing route are mounted against a spec section that recommends against
  the whole surface, and the correct resolution is an edit to §16 by whoever
  owns it — not a further re-reading by an implementer. It is not reinterpreted
  here, in either direction. See `hive/agents/god/w155-decision-cards.md`.

  REVOCATION WAS WIRED BEFORE ISSUANCE WAS, and the asymmetry was the point
  rather than an inconsistency: revocation only ever CONTRACTS patient access
  and no citation anywhere opposes contracting it, while issuance expands it
  and §16 speaks directly to that. The safe half of a carded pair was not held
  hostage by the half that needed the ruling, and when the ruling came only
  the second half had to move.

* PATIENT RECORD CREATION AND CONSENT (`create_patient`, `record_consent`,
  `withdraw_consent`). STILL STOPPED AT w155, AND THE MEASUREMENT IS WHY.

  Re-measured at 60c48d9 by syntax tree, not grep: all three take a `Session`
  as their first parameter and bind `org_id` from it, all three are
  `@auditable(requires_session=True)`, and NONE of the three contains a
  `_require_role` call anywhere in its body. Production call sites: ZERO for
  each. Test call sites: 86, 57 and 6, across 43 files.

  So the gate CAN be added without breaking a single production caller —
  there are none. The question the gate cannot answer for itself is WHICH
  ROLE, and that is a product decision in the strict sense. "Administrator-only
  enrolment" is a ruling about ENROLMENT, and in this repository's own
  vocabulary enrolment is `enrol_patient_login` — the method named for it,
  whose audit action is `patient_login_enrolled`. `create_patient` is the
  clinical patient REGISTRATION that precedes an order, and `record_consent`
  is consent capture; making either Administrator-only would mean an
  Administrator must register every patient and capture every consent before
  any clinician can order a test. That is a workflow ruling with a cost, it is
  not what the dispatch said, and inventing it here would be exactly the
  "unresolved decision turned into an implementation assumption" the queue
  forbids. STOPPED and carded; no route is added onto any of the three, and
  none is gated, because a gate whose role is guessed is worse than a method
  with no HTTP surface.

  THE CONSEQUENCE IS HONEST AND IT IS STATED: the route this wave DOES add
  names a `patient_id`, and no route on this surface can create one. An
  Administrator enrolling a patient must be given a patient record that some
  other path made. That is the same class of gap as `provision_organisation`
  having no production caller outside `data_access.py` — the capability is
  IMPLEMENTED and the surface above it is not complete.

* PATIENT MFA. BLOCKED — a new security decision is required and none has been
  made. Re-verified at 60c48d9: `patient_logins` has no TOTP column of any
  kind and no patient code path mentions a second factor, so patient MFA is
  ABSENT rather than broken. Staff MFA is present and FAIL-CLOSED-BROKEN:
  `_verify_second_factor` raises `ConfigurationError` when `self._cipher` or
  `self._totp` is `None`, `enrol_totp` raises it too, and every production
  construction of `DataAccess` — `clinical/endpoints.py:262`,
  `geper/api/exception_retry_worker.py:132`, `geper/api/submission_worker.py:850`,
  `geper/review/signoff.py:936` — passes the connection alone, so both are
  always `None` in production. `enrol_totp` also takes the SECRET AS A
  PARAMETER, which means the caller generates it. Completing this needs a
  key-management ruling (where the cipher key lives and who rotates it), a
  secret-generation ruling, and for patients a schema change. No cryptography
  was invented here. See the card.

* REPORT RETRACTION. RESOLVED AT w156 (WAVE 6), and the claim above is
  corrected rather than left standing. `retract_report` did not exist at
  7bb6f8c — the `0003` schema landed and the domain method did not — so it was
  WRITTEN, in this tree's idiom rather than lifted from the held branch
  `w122-retraction` (read, never merged; the reasoning is in the long note
  above the method in `clinical/data_access.py`). It is reachable at
  `POST /admin/reports/{report_id}/retraction`, APPROVER-gated, which makes it
  the second route here whose role is not Administrator.

* EXCEPTION AMENDMENT. STILL BLOCKED, re-measured at 7bb6f8c: `create_amendment`
  (report amendment) exists and is Approver-gated with zero production callers;
  the exception-AMENDMENT verb does not exist, and cannot be written here,
  because `exception_events.action` is CHECKed to exactly
  ('open', 'resolve', 'reopen') and an amendment needs a value the vocabulary
  does not contain. Widening an inline CHECK is DROP + ADD — a destructive
  statement — so it is a MIGRATION, which migration `0004`'s own header says is
  exactly where the held branch stops being additive. w156 was instructed to
  add no schema and STOPPED rather than guessing. The relationship itself is
  landed and proved (`test_w149_migration_0004_amendment.py`): same-org
  accepted, cross-org refused by the database with SQLSTATE 23503, and
  `amends_event_id` still has zero writers anywhere.
"""

from __future__ import annotations

import contextlib
import uuid
from datetime import datetime
from typing import Any, Callable, Dict, Iterator, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from clinical.data_access import (
    AuthorizationError,
    ConfigurationError,
    LastAdministratorError,
    OnboardingConflictError,
    OnboardingInputError,
    SelfRoleGrantError,
    DataAccess,
    InvalidPasswordError,
    NotFoundError,
    PatientAlreadyEnrolledError,
    PatientLoginEmailInUseError,
    PatientLoginPhoneInUseError,
    RetentionPolicyBoundsError,
    Session,
    StepUpVerificationError,
    retention_policy_step_up_target,
    role_grant_step_up_purpose,
    scrub_audit_details,
)
from clinical import phone_verify
from clinical.endpoints import _get_data_access, _get_session, _request_scoped_data_access
from clinical.route_classes import BoundedBodyRoute, NoEchoRoute, UnprocessableResponse

# PREFIXED, so that every administrative path is visibly administrative in
# the route census and in any access log, and so that a reverse proxy or a
# future network policy can speak about the whole surface in one rule.
router = APIRouter(prefix="/admin", tags=["administration"], route_class=BoundedBodyRoute)


# ─── THE TWO REFUSALS THIS FILE OWNS ─────────────────────────────────────────
#
# The third one, 401, is `clinical.endpoints._anonymous_refusal` and is not
# re-declared here; this surface authenticates with the staff dependency and
# must not grow a second answer to "who are you".
#
# ONE STRING EACH, FOR EVERY ROUTE AND EVERY TARGET TYPE. "User not found"
# next to "Credential not found" would tell a caller which kind of object its
# guessed identifier named, which is the same class of disclosure as telling
# it the object exists.

ADMIN_FORBIDDEN = "Not permitted."
ADMIN_NOT_FOUND = "Not found."


def _forbidden() -> HTTPException:
    """403. The caller is authenticated and does not hold the required role.

    Carries no information about the target: the role gate runs FIRST, inside
    the domain method, before any row is read.
    """
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=ADMIN_FORBIDDEN)


def _not_found() -> HTTPException:
    """404. THE SAME OBJECT for a malformed identifier, an identifier that
    exists nowhere, and an identifier naming a real row in ANOTHER
    organisation. The third case is the one that matters and the one a test
    has to construct on purpose."""
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=ADMIN_NOT_FOUND)


def _target(raw: str) -> uuid.UUID:
    """
    A path identifier, parsed — and a MALFORMED one becomes an identifier
    that names nothing, rather than a refusal of its own.

    DECLARED `str` AND PARSED HERE, NOT DECLARED `uuid.UUID`, and the portal
    made the same choice for the same reason: FastAPI's own path coercion
    answers a malformed id with a 422 whose body names the parameter and the
    error, which makes "not a UUID" distinguishable from "a UUID that names
    nothing". That is a second refusal shape on a surface whose whole claim is
    that it has one.

    AND IT DOES NOT RAISE, WHICH IS THE PART THAT IS EASY TO GET WRONG — the
    first version of this function raised the 404 directly, and that was a
    measurable defect rather than a stylistic one. `_target` runs in the
    HANDLER BODY, which is AFTER the dependencies and BEFORE the domain
    method, so a raising version answered a caller who holds no Administrator
    role with 404 for a malformed id and 403 for a well-formed one. The
    refusal would then have varied with the SHAPE of the identifier at a point
    where the caller's authorisation had not yet been evaluated — the 403 set
    would no longer have been a function of the caller's roles alone, which is
    the whole argument for why a 403 and a 404 may differ here at all.

    Substituting a fresh random identifier makes the malformed case take the
    SAME path as "an id that exists nowhere": the role gate runs first, and
    only an authorised caller reaches the lookup that answers 404. A `uuid4`
    rather than a fixed sentinel because a constant is a value somebody could
    one day insert; a random 122-bit value colliding with a real row is not a
    risk anyone needs to reason about.
    """
    try:
        return uuid.UUID(raw)
    except ValueError:
        return uuid.uuid4()


# ─── HOSPITAL ONBOARDING (migration 0024, WP4): THE D5 STEP-UP, OBTAINED IN THE SAME REQUEST AS THE ACT ─────────────────────────────
#
# An Approver grant, EVERY grant of the Administrator role (WP9), the revocation of the Administrator role, a password-reset invitation and its
# resend (WP9) and a change of the organisation's contact details need a FRESH authenticator code of the Administrator's OWN (design D5). The check reads the second factor, which the request
# role cannot, so it runs on the AUTHENTICATOR connection (`issue_admin_step_up`) and returns a sealed ticket that the act, on the request
# connection, then takes. THE TICKET NEVER LEAVES THE SERVER: the handler obtains it and spends it inside one request; the browser sends a
# `totp_code` and never sees a ticket.
#
# The authenticator connection is opened LAZILY, only for a request that carries a `totp_code`, so a role grant that needs no step-up costs
# one connection exactly as before. Absent a code the ticket is None and the DATA LAYER refuses (it knows which acts need one): this module
# holds no list of which roles or fields are sensitive, because a second copy of that rule is a second answer to maintain.

STEP_UP_FAILED = "step_up_failed"


def _step_up_failed() -> HTTPException:
    """403. One fixed code for every way a step-up can fail (missing, wrong, replayed, expired, wrong target, no key configured)."""
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=STEP_UP_FAILED)


def _lazy_authenticator() -> Iterator[Callable[[], DataAccess]]:
    """FastAPI dependency: a callable that opens (once) this request's AUTHENTICATOR `DataAccess`, closed when the request ends."""
    stack = contextlib.ExitStack()

    def open_authenticator() -> DataAccess:
        return stack.enter_context(contextlib.contextmanager(_request_scoped_data_access)("auth"))

    try:
        yield open_authenticator
    finally:
        stack.close()


def _issue_step_up(
    open_authenticator: Callable[[], DataAccess],
    session: Session,
    totp_code: Optional[str],
    purpose: str,
    target: Optional[str],
) -> Optional[str]:
    """The sealed step-up ticket for `purpose` / `target`, or None when the request carried no code (the act then refuses by itself when it needs one)."""
    if totp_code is None:
        return None
    try:
        return open_authenticator().issue_admin_step_up(session, totp_code, purpose, target)
    except StepUpVerificationError:
        raise _step_up_failed()
    except AuthorizationError:
        raise _forbidden()  # not an Administrator: the same refusal every other administrative route gives
    except (ConfigurationError, ValueError):
        raise _step_up_failed()  # fail closed: no key, or a code / target the layer cannot use


def _onboarding_conflict(exc: OnboardingConflictError) -> HTTPException:
    """409 with the data layer's stable reason (429 when the database said rate-limited). Never database text."""
    code = status.HTTP_429_TOO_MANY_REQUESTS if exc.sqlstate == "54000" else status.HTTP_409_CONFLICT
    return HTTPException(status_code=code, detail=exc.reason)


# ─── request and response models ─────────────────────────────────────────────
#
# `extra="forbid"` ON EVERY REQUEST MODEL. Pydantic's default is to ignore an
# unknown field, which is safe and silent; forbidding it is safe and LOUD. The
# field nobody must ever be able to send is an organisation, and a caller who
# tries gets a 422 rather than a success that quietly did the right thing for
# a reason no test would notice if it stopped being true.


class RoleAssignmentRequest(BaseModel):
    """
    THERE IS NO `org_id` FIELD AND NO `assigned_by` FIELD, and both absences
    are the design. The organisation comes from the session; the assigning
    actor is `session.user_id`, written by `assign_role` itself. A validated
    caller-supplied actor is still a claim, and `ResolutionRequest` in
    `clinical/endpoints.py` already settled that rule for this repository:
    the field is removed rather than checked.
    """

    model_config = ConfigDict(extra="forbid")

    role: str
    # Mandatory for Approver — NABL 112A 6(j)(i) (ISO 15189:2022 Cl. 7.4.1) requires the reviewer's
    # authority to be retrievable, and both `assign_role` and the schema CHECK
    # refuse the row without it. NOT re-validated here: that rule lives in the
    # domain method and a copy of it here is a second answer to maintain.
    basis: Optional[str] = None
    # HOSPITAL ONBOARDING (0024, D5): the caller's OWN fresh authenticator code. REQUIRED BY THE DOMAIN METHOD (not by this model) when the role is
    # Approver; ignored by it for every other role. Unconstrained here for the reason every other field of this surface is.
    totp_code: Optional[str] = None


class RoleRevocationRequest(BaseModel):
    """
    The optional body of `DELETE /admin/users/{user_id}/roles/{role}` (HOSPITAL ONBOARDING, D5): the caller's OWN fresh authenticator code, which
    revoking the ADMINISTRATOR role requires (the domain method decides; no other role needs it). A DELETE without a body is as before.
    """

    model_config = ConfigDict(extra="forbid")

    totp_code: Optional[str] = None


class DisabledRequest(BaseModel):
    """
    ONE ROUTE FOR BOTH DIRECTIONS, mirroring the one domain method that takes
    a boolean. Two routes (`/disable` and `/enable`) would be two handlers
    around one method and would invite the pair to drift; the audit action is
    already a lambda on this same boolean (`user_disabled` / `user_enabled`),
    so the record distinguishes them without the URL having to.
    """

    model_config = ConfigDict(extra="forbid")

    disabled: bool


class PatientLoginEnrolmentRequest(BaseModel):
    """
    w155 (WAVE 5). The body of `POST /admin/patients/{patient_id}/logins`.

    THERE IS NO `patient_id` FIELD, NO `org_id` FIELD AND NO `enrolled_by`
    FIELD, and all three absences are the design. The patient is the PATH
    TARGET, resolved inside the caller's own organisation; the organisation
    is `Session.org_id`; the issuer is `session.user_id`, written to
    `patient_logins.enrolled_by` by `enrol_patient_login` itself. A
    caller-supplied issuer would be a claim, and the rule this repository
    already settled (`ResolutionRequest` in `clinical/endpoints.py`) is that
    the field is REMOVED rather than validated.

    NEITHER FIELD IS VALIDATED HERE, AND THAT IS DELIBERATE AND
    LOAD-BEARING, not laziness. Pydantic runs BEFORE the handler and
    therefore before the role gate inside the domain method. An `EmailStr`
    or a password `min_length` would be a 422 answered to a caller holding
    no Administrator role, so the refusal would vary with the CONTENT of the
    body at a point where the caller's authorisation had not been evaluated
    — the same defect `_target` was rewritten not to have for the SHAPE of
    an identifier. The gate goes first; everything that could answer before
    it is a leak. `str` and `str`, and no constraint on either.

    THE PASSWORD IS SUPPLIED BY THE ENROLLING ADMINISTRATOR rather than
    generated here, because that is what `enrol_patient_login` already
    takes. Generating one server-side and returning it once would be a new
    decision about a delivery channel nobody has ruled on, and would also
    mean this handler invented a credential policy the domain layer does
    not have. It is never echoed back: `PatientLoginEnrolled` carries the
    identifier and nothing else.

    0061: `email` IS NOW OPTIONAL and `phone`/`phone_code` join it, because in India a mobile number is what a patient
    has and an e-mail address often is not. At least one contact is required, and that requirement is stated by
    `enrol_patient_login` and by `patient_logins_has_a_contact` -- NOT by a pydantic validator, for the reason the
    paragraphs above give: a 422 chosen by the body's content would answer a caller whose authorisation has not been
    evaluated. All three are therefore plain optional strings with no constraints. `phone_code` is the code sent by
    `POST /admin/patients/{patient_id}/logins/phone-code`; the handler enrols the number `phone_verify.confirm` RETURNS,
    not the one repeated in this body.
    """

    model_config = ConfigDict(extra="forbid")

    email: Optional[str] = None
    password: str
    phone: Optional[str] = None
    phone_code: Optional[str] = None


class PatientLoginPhoneCodeRequest(BaseModel):
    """0061. The body of `POST /admin/patients/{patient_id}/logins/phone-code`. Not validated here, for the reason
    `PatientLoginEnrolmentRequest` states: the role gate is in the domain method and runs first."""

    model_config = ConfigDict(extra="forbid")

    phone: str


class PatientLoginPhoneCodeSent(BaseModel):
    """Where the code went, masked (`sms_gateway.hint`): never the whole number."""

    code_sent_to: str


class PatientLoginContactCorrection(BaseModel):
    """
    0061. The body of `PATCH /admin/patient-logins/{patient_login_id}/contact`.

    Not validated here, for the reason `PatientLoginEnrolmentRequest` states: the role gate is the domain method's and
    runs first, so a 422 chosen by this body's content would answer a caller whose authorisation was never evaluated.
    What may and may not be named together -- nothing at all, a contact both corrected and removed, or a correction that
    would leave the login with no contact -- is decided by `correct_patient_login_contact` and answered as 400.

    `remove_email` and `remove_phone` exist because a patient who gains an address may want the number off the record,
    and the other way round; they are refused when they would remove the last contact.
    """

    model_config = ConfigDict(extra="forbid")

    email: Optional[str] = None
    phone: Optional[str] = None
    phone_code: Optional[str] = None
    remove_email: bool = False
    remove_phone: bool = False


class PatientLoginEnrolled(BaseModel):
    """The credential's identifier, which is also the handle the revocation
    route already takes (`POST /admin/patient-logins/{id}/disabled`). No
    email, no patient name, no password — nothing the caller did not send or
    already hold."""

    patient_login_id: str


class RetractionRequest(BaseModel):
    """
    w156 (WAVE 6). The body of `POST /admin/reports/{report_id}/retraction`.

    THERE IS NO `org_id` FIELD, NO `report_id` FIELD AND NO `retracted_by`
    FIELD, and all three absences are the design, the same as every other
    request model on this surface. The report is the PATH TARGET, resolved
    inside the caller's own organisation; the organisation is
    `Session.org_id`; the retractor is `session.user_id`, written to
    `report_retractions.retracted_by` by `retract_report` itself. A
    caller-supplied retractor would be a claim, and this repository already
    settled that the field is REMOVED rather than validated
    (`ResolutionRequest` in `clinical/endpoints.py`).

    NEITHER FIELD IS VALIDATED HERE, AND THAT IS LOAD-BEARING. Pydantic runs
    BEFORE the handler and therefore before the role gate inside the domain
    method. A `min_length=1` on `reason` would be a 422 answered to a caller
    holding no Approver role, so the refusal would vary with the CONTENT of
    the body at a point where the caller's authorisation had not been
    evaluated -- the same defect `_target` was rewritten not to have for the
    SHAPE of an identifier. The non-empty rule lives in `retract_report`,
    after the gate, and is reached only by an Approver.

    `replacement_report_id` is `Optional[str]` rather than
    `Optional[uuid.UUID]` for exactly that reason: a declared UUID is parsed
    by Pydantic, pre-gate, and a malformed one would answer 422 to a caller
    who should have seen 403. It goes through `_target` in the handler, which
    turns a malformed identifier into one that names nothing.
    """

    model_config = ConfigDict(extra="forbid")

    reason: str
    # HUMAN RULING E4: optional. NULL means "no replacement report has been
    # issued", which is a statement the schema's nullable column already
    # makes; a required field would force a false row into existence.
    replacement_report_id: Optional[str] = None


class RetractionCreated(BaseModel):
    """
    The retraction's identifier, and nothing else.

    NOT the reason, not the retractor, not the from-state -- not because a
    staff Approver may not see them (they may; they just sent one of them),
    but because a response that re-derived them would be a second view of a
    row the caller can already read, and this surface renders rather than
    interprets.
    """

    retraction_id: str


class RoleAssignmentCreated(BaseModel):
    assignment_id: str


class RoleRevoked(BaseModel):
    """
    HOW MANY LIVE ASSIGNMENTS OF THAT ROLE THIS CALL WITHDREW.

    A RESPONSE model, so it declares no `extra="forbid"` and is deliberately
    outside the inbound scan in `test_w152_admin_surface.py`: there is no
    request body on this route at all.

    The count is here rather than a 204 because zero and one are genuinely
    different outcomes and only one of them changed anything -- revoking a
    role the user never held is not a refusal (the post-condition asked for
    is already true) and a caller is entitled to know which of the two
    happened. It discloses nothing: only an Administrator of the target's own
    organisation ever sees it, and it counts rows in that organisation.
    """

    revoked: int


class AuditEntry(BaseModel):
    """
    The columns `read_audit` selects, PASSED THROUGH AND NOT RE-DERIVED.

    `org_id` is in the shape even though it can only ever be the caller's own
    organisation — the method binds `WHERE org_id = %s` from the session. It
    is kept because it lets a test assert that invariant on the response
    itself rather than on the SQL, and a value that can only be one thing is
    not a disclosure.

    `ip_address` reaches an Auditor because the domain method selects it and
    the Auditor role is the one this platform defines for reading the audit
    trail. That is the existing decision, not a new one; this file discloses
    no column `read_audit` does not return.
    """

    log_id: int
    org_id: Optional[str] = None
    user_id: Optional[str] = None
    action: str
    details: Any = None
    ip_address: Optional[str] = None
    timestamp: str


class ErrorResponse(BaseModel):
    detail: str


# ─── the routes ──────────────────────────────────────────────────────────────


@router.post(
    "/users/{user_id}/roles",
    status_code=status.HTTP_201_CREATED,
    response_model=RoleAssignmentCreated,
    summary="Grant a role to a user in the CALLER'S OWN organisation",
    responses={
        201: {"description": "The role is assigned"},
        400: {"model": ErrorResponse, "description": "Unknown, unassignable, or under-justified role"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {
            "model": ErrorResponse,
            "description": "Not permitted, a self-grant of Approver, or `step_up_failed` (an Approver grant or an Administrator grant needs the caller's fresh `totp_code`)",
        },
        404: {"model": ErrorResponse, "description": "Not found"},
    },
)
def assign_role(
    user_id: str,
    body: RoleAssignmentRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
    open_authenticator: Callable[[], DataAccess] = Depends(_lazy_authenticator),
) -> RoleAssignmentCreated:
    """
    `DataAccess.assign_role_confirmed` (D5: `assign_role` with the step-up an APPROVER GRANT or, WP9, an ADMINISTRATOR GRANT needs), and nothing else.

    WP4 / 0024: the step-up ticket, when the request carries a `totp_code`, is issued on the authenticator connection first
    (`_issue_step_up`) and spent by the act in the same request. Granting Approver or Administrator without a fresh code of the caller's own is a 403
    `step_up_failed` (raised by the domain method, which knows which role needs it); no other role needs a code. The ticket's purpose label comes from
    `role_grant_step_up_purpose` (the data layer's: this module holds no list of which roles are sensitive).

    The Administrator check, the `ROLES` vocabulary check, the
    `HUMAN_ASSIGNABLE_ROLES` check that makes `'System'` ungrantable (w141),
    the Approver-needs-a-basis rule and the organisation predicate are all in
    the domain method. NONE of them is repeated here. If this handler
    validated the role name too, there would be two vocabularies and the day
    they disagreed the HTTP one would win silently.

    THE 400 CARRIES THE DOMAIN'S OWN MESSAGE and that is safe: every
    `ValueError` `assign_role` raises is about the ROLE VOCABULARY — a closed,
    public list of seven strings — and is raised strictly AFTER the
    Administrator gate, so only an Administrator of this organisation can see
    one. No identifier, no row and no other tenant appears in any of them.
    """
    target = _target(user_id)
    ticket = _issue_step_up(
        open_authenticator, session, body.totp_code, role_grant_step_up_purpose(body.role), str(target)
    )
    try:
        assignment_id = dao.assign_role_confirmed(session, target, body.role, body.basis, ticket)
    except SelfRoleGrantError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except StepUpVerificationError:
        raise _step_up_failed()
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return RoleAssignmentCreated(assignment_id=str(assignment_id))


@router.delete(
    "/users/{user_id}/roles/{role}",
    response_model=RoleRevoked,
    summary="Withdraw a role from a user in the CALLER'S OWN organisation",
    responses={
        200: {"description": "Every live assignment of that role is withdrawn; the count is returned"},
        400: {"model": ErrorResponse, "description": "Unknown or unrevocable role"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {
            "model": ErrorResponse,
            "description": "Not permitted, or `step_up_failed` (revoking Administrator needs the caller's fresh `totp_code`)",
        },
        404: {"model": ErrorResponse, "description": "Not found"},
        409: {
            "model": ErrorResponse,
            "description": "`last_administrator`: this would leave the organisation with no active Administrator (D6)",
        },
    },
)
def revoke_role(
    user_id: str,
    role: str,
    body: Optional[RoleRevocationRequest] = None,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
    open_authenticator: Callable[[], DataAccess] = Depends(_lazy_authenticator),
) -> RoleRevoked:
    """
    `DataAccess.revoke_role_confirmed` (D5: `revoke_role` with the step-up that REVOKING THE ADMINISTRATOR ROLE needs), and nothing else.

    WP4 / 0024: D6 (never the last active Administrator) is the data layer's and answers 409 `last_administrator`. Revoking Administrator
    without a fresh code of the caller's own (`{"totp_code": ...}` in the optional body) is a 403 `step_up_failed`.

    THE EXACT INVERSE OF THE ROUTE ABOVE, on the same collection. `POST
    /users/{id}/roles` grants; `DELETE /users/{id}/roles/{role}` withdraws.

    THE ROLE IS A PATH SEGMENT AND NOT A BODY FIELD, which is why this route
    adds no request model. A role name is a member of a closed, public
    vocabulary of seven strings, not an identifier -- it names no row, leaks
    nothing by being in a URL, and there is nothing else to send. It is also
    what makes the request idempotent in the way DELETE is supposed to be:
    the second call withdraws nothing and says so.

    NO VOCABULARY CHECK HAPPENS HERE. An unknown role, and "System", are
    both refused by the domain method, after its Administrator gate, with the
    same `ValueError` shape `assign_role` already uses -- so a
    non-Administrator sending a nonsense role still gets the plain 403 and
    learns nothing about the vocabulary. Validating the segment here would
    put a second copy of the role list in this file and would answer before
    the gate.

    NOTHING IS DONE ABOUT THE TARGET'S LIVE SESSIONS, and it is deliberate.
    Roles are resolved per request: `Session` carries no role, `session_valid`
    reads only the `sessions` row, and `_require_role` re-reads
    `role_assignments` on every gated call. The target's next administrative
    request is refused by the gate itself. Ending their sessions would be a
    second mechanism for an effect the first one already has -- and it would
    also log them out of everything they are still entitled to do.
    """
    target = _target(user_id)
    ticket = _issue_step_up(
        open_authenticator, session, body.totp_code if body else None, "administrator_revoke", str(target)
    )
    try:
        revoked = dao.revoke_role_confirmed(session, target, role, ticket)
    except LastAdministratorError:  # BEFORE ValueError: it is one (D6; 0024 / WP3 hand-over note 2a)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=LastAdministratorError.reason)
    except StepUpVerificationError:
        raise _step_up_failed()
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return RoleRevoked(revoked=revoked)


@router.post(
    "/users/{user_id}/disabled",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Disable or re-enable a staff user in the CALLER'S OWN organisation",
    responses={
        204: {"description": "The user's disabled flag is set and, on disable, their live sessions end"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
        404: {"model": ErrorResponse, "description": "Not found"},
        409: {
            "model": ErrorResponse,
            "description": "`last_administrator`: this would leave the organisation with no active Administrator (D6)",
        },
    },
)
def set_user_disabled(
    user_id: str,
    body: DisabledRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> Response:
    """
    `DataAccess.set_user_disabled`, and nothing else.

    204 AND NO BODY, deliberately. Returning the updated user would mean a
    second decorated call (`get_user`) after the write — and `@auditable`
    commits after each audit row, so a composition is exactly the atomicity
    hazard w133 wrote this method as one body to avoid. An empty response is
    also the honest one: the method returns `None`.

    NO SELF-DISABLE RULE IS ADDED HERE. An Administrator disabling their own
    account ends their own sessions, because the domain method ends the
    target's sessions and the target is them. Whether that should be refused
    is a product decision; the existing rule is that there is no rule, and
    preserving an existing rule includes preserving its absence.
    """
    target = _target(user_id)
    try:
        dao.set_user_disabled(session, target, body.disabled)
    except (
        LastAdministratorError
    ):  # D6 (0024 / WP3): deactivating the last active Administrator; BEFORE the generic handlers
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=LastAdministratorError.reason)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


class TotpEnrolled(BaseModel):
    """
    THE ONE MOMENT THE SECRET AND THE BACKUP CODES EXIST IN READABLE FORM.

    Neither can be read back: the secret is stored encrypted under the
    deployment's key and is selected by no read method, and the backup codes
    are stored only as bcrypt hashes. An administrator who loses this response
    re-enrols, which is why re-enrolment voids the previous codes.

    `otpauth_uri` IS DELIBERATELY NOT HERE. It would be the convenient thing to
    return -- it is what an authenticator app scans -- but building one means
    choosing an issuer label and an account label, which is what a person sees
    beside a code in their authenticator, and neither has been ruled. The
    secret is what the protocol needs; the label is presentation, and
    presentation is out of scope.

    NO `extra="forbid"`, AND THAT IS NOT AN OMISSION. On this surface that
    setting is the MARKER FOR A REQUEST MODEL -- it is what
    `test_w152_admin_surface.py::test_structurally_no_route_signature_or_
    request_model_names_an_organisation` scans for to decide which models a
    caller can send, and therefore which must never grow an inbound `org_id`.
    Every response model here (`PatientLoginEnrolled`, `RetractionCreated`,
    `RoleAssignmentCreated`, `RoleRevoked`, `AuditEntry`, `ErrorResponse`)
    omits it for the same reason. The first draft of this class carried it,
    and that guard correctly went red: declaring it would have put an OUTBOUND
    model inside an INBOUND scan, where the setting governs nothing and the
    census it feeds would have been wrong about what this surface accepts.
    """

    secret: str
    backup_codes: List[str]


@router.post(
    "/users/{user_id}/totp",
    status_code=status.HTTP_201_CREATED,
    response_model=TotpEnrolled,
    summary="Enrol a second factor for a staff user in the CALLER'S OWN organisation",
    responses={
        201: {"description": "Enrolled; the secret and the backup codes are returned once and never again"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
        404: {"model": ErrorResponse, "description": "Not found"},
    },
)
def enrol_totp(
    user_id: str,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> TotpEnrolled:
    """
    `DataAccess.enrol_totp`, and nothing else.

    w164. THE OUTERMOST LINK THAT WAS MISSING. `enrol_totp` has been
    Administrator-gated, audited and tenant-bound since Phase 1 and had ZERO
    production callers and no route -- the same shape as thirteen of the
    fourteen capabilities w150 counted. It also could not have worked if it had
    been called: every production `DataAccess` was built without a cipher, so
    the method could only raise. Both halves are fixed in the same commit,
    because either one alone would be a surface over a method that raises, or a
    working method nothing can reach.

    THERE IS NO REQUEST BODY, AND THAT IS THE POINT. The domain method used to
    take the SECRET as a parameter, so the caller chose it. It generates one
    now, and there is no field through which a weaker one could arrive --
    defence by absent parameter, applied to the one value in this system that
    must never be attacker-influenced.

    THE GATE IS NOT HERE. `_require_role(session, "Administrator")` is the
    first executable statement of the domain method, not a dependency on this
    route. Measured at w162: a router-side gate is invisible to the entire HTTP
    surface, and the method is reachable from workers, CLI paths and future
    routers that never pass through this router.
    `clinical/tests/test_w164_mfa.py` carries the row that calls the method
    DIRECTLY with an Orderer session.

    THE ORGANISATION IS NOT HERE EITHER. `user_id` is in the path; the
    organisation comes from `session.org_id`. `get_user` inside the method
    binds `WHERE org_id = %s AND user_id = %s`, so a real user in another
    tenant raises `NotFoundError` and arrives here as the SAME 404 an invented
    identifier gets.

    IT CAN 500, AND THAT IS CORRECT. `ConfigurationError` -- no key configured
    -- is deliberately not converted. The caller here is an authenticated
    Administrator acting inside their own organisation, so there is nobody to
    leak to, and an operator who has not set `CLINICAL_TOTP_SECRET_KEYS` needs
    to learn that rather than be told "not found". The LOGIN route is where
    that exception must be indistinguishable from every other failure, and
    `clinical/auth_endpoints.py::_refuse_uniformly` already flattens it there.
    """
    target = _target(user_id)
    try:
        enrolment = dao.enrol_totp(session, target)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    return TotpEnrolled(secret=enrolment.secret, backup_codes=enrolment.backup_codes)


class PatientLookupRequest(BaseModel):
    """The patient's hospital record number (MRN), exactly as the hospital recorded it. In the body, not the path, so it stays out of
    access logs. Validated inside the domain method, after the role gate."""

    mrn: str


class PatientLookupFound(BaseModel):
    """The patient's id and whether a portal login exists. Nothing else about the patient."""

    patient_id: str
    patient_login_id: Optional[str] = None
    portal_login_disabled: Optional[bool] = None


@router.post(
    "/patients/lookup",
    response_model=PatientLookupFound,
    summary="Find the patient with this exact hospital number, to set up their portal login (patient ID only)",
    responses={
        200: {"description": "The patient's id, and their portal login if one exists"},
        400: {"model": ErrorResponse, "description": "Not a valid hospital number"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
        404: {"model": ErrorResponse, "description": "No patient of this organisation has that hospital number"},
    },
)
def find_patient_by_mrn_for_login(
    body: PatientLookupRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> PatientLookupFound:
    """`DataAccess.find_patient_by_mrn_for_login`, and nothing else. An Administrator reads no patient record, so the answer is the
    patient's id (for `POST /admin/patients/{patient_id}/logins`) and the login it already has, if any."""
    try:
        found = dao.find_patient_by_mrn_for_login(session, body.mrn)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return PatientLookupFound(
        patient_id=str(found["patient_id"]),
        patient_login_id=str(found["patient_login_id"]) if found["patient_login_id"] else None,
        portal_login_disabled=found["portal_login_disabled"],
    )


@router.post(
    "/patients/{patient_id}/logins/phone-code",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=PatientLoginPhoneCodeSent,
    summary="Send a confirmation code to a mobile number about to be enrolled, in the CALLER'S OWN organisation",
    responses={
        202: {"description": "A code was sent to the number"},
        400: {"model": ErrorResponse, "description": "The number is not international"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
        404: {"model": ErrorResponse, "description": "Not found"},
        409: {"model": ErrorResponse, "description": "There is no way to send a code"},
    },
)
def start_patient_login_phone_verification(
    patient_id: str,
    body: PatientLoginPhoneCodeRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> PatientLoginPhoneCodeSent:
    """
    `DataAccess.start_patient_login_phone_verification`, and nothing else. 0061.

    THE FIRST OF TWO CALLS. The patient reads the code off their phone at the desk and the Administrator quotes it back to
    `POST /patients/{patient_id}/logins`. Nothing is stored here, so an enrolment abandoned after this call leaves no row
    and no unverified number -- which is what `patient_logins_phone_verified_together` exists to guarantee.

    THE GATE IS THE DOMAIN METHOD'S AND RUNS FIRST, as it does for enrolment: `_require_role(session, "Administrator")` is
    that method's first statement, before the patient read, so the 403 is a function of the caller's roles alone and a
    patient in another tenant reads exactly like an invented one.

    WHAT COMES BACK IS MASKED. `sms_gateway.hint` gives `+91•••••••210`, enough for the Administrator to see the code went
    to the number they typed and not enough to be a disclosure.
    """
    target = _target(patient_id)
    try:
        hint = dao.start_patient_login_phone_verification(session, target, body.phone)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except phone_verify.NowhereToSend:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="no_way_to_send_code")
    except phone_verify.PhoneNotSent:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="code_not_sent")
    except ValueError as exc:
        # A number that is not E.164. Fixed text; it never echoes the number.
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return PatientLoginPhoneCodeSent(code_sent_to=hint)


@router.post(
    "/patients/{patient_id}/logins",
    status_code=status.HTTP_201_CREATED,
    response_model=PatientLoginEnrolled,
    summary="Issue a portal credential for a patient in the CALLER'S OWN organisation",
    responses={
        201: {"description": "The credential is issued and the issuer is recorded"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
        404: {"model": ErrorResponse, "description": "Not found"},
        409: {"model": ErrorResponse, "description": "This patient already holds a credential"},
    },
)
def enrol_patient_login(
    patient_id: str,
    body: PatientLoginEnrolmentRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> PatientLoginEnrolled:
    """
    `DataAccess.enrol_patient_login`, and nothing else.

    w155 (WAVE 5). THE ISSUING HALF OF THE PAIR whose revoking half has been
    below since w152. The module docstring carries why the two arrived one
    wave apart and what superseded the stop; this docstring is about the
    route.

    THE SHAPE. An AUTHENTICATED ADMINISTRATOR NAMING A TARGET, which is the
    second of the two shapes the module docstring sets out — not defence by
    absent parameter, and it could not be: enrolment acts on a patient other
    than the caller, so there is a patient identifier and it is in the path.
    What makes that safe is not the identifier's absence but where its
    ORGANISATION comes from. `enrol_patient_login` binds `WHERE patient_id =
    %s AND org_id = %s` with `org_id` from `session.org_id`, so a real
    patient in another tenant reads exactly like an invented one and the
    refusal is byte-identical. The identifier selects a row inside the
    caller's tenant; it never selects a tenant, and it never selects an
    identity.

    THE GATE IS THE DOMAIN METHOD'S AND IT RUNS FIRST. `_require_role(session,
    "Administrator")` is the first statement of `enrol_patient_login`'s body,
    before the patient read and before the uniqueness read. Nothing in this
    handler asks what roles the caller holds. That ordering is what makes the
    403 a function of the caller's own roles alone: a non-Administrator gets
    the identical refusal whether the named patient is real, invented, in
    another tenant, or already enrolled.

    EXACTLY ONE DECORATED CALL. `@auditable` commits after each audit row, so
    a handler that read the patient back, or looked the credential up to
    return its email, would commit the enrolment's audit row and then fail
    with the record already written. The domain method is one `@transactional`
    body under one `@auditable` for that reason and this handler does not
    undo it.

    409, NOT 404 AND NOT 400. `PatientAlreadyEnrolledError` is the domain's
    own refusal and it carries the domain's own message, which explains that
    a second credential for one patient is a PROXY-ACCESS decision rather
    than a re-enrolment. Folding it into the 404 would tell an Administrator
    that a patient they can see does not exist, and folding it into the 403
    would tell them they are not an Administrator. It is raised strictly
    after the gate and after the same-organisation read, so the only
    principal who can ever see it is an Administrator naming a patient in
    their own tenant — it varies with nothing outside it.

    NOTHING IS RETURNED BUT THE IDENTIFIER, and in particular the password is
    not echoed. The credential the caller gets back is the handle the
    revocation route takes.
    """
    target = _target(patient_id)

    # 0061: the number is confirmed HERE, before the domain call, exactly as `credential_endpoints.py` confirms the
    # patient's own number -- and what is enrolled is the number `confirm` RETURNS, never `body.phone`. A body that
    # repeated a different number than the one the code was sent to would otherwise store the unproved one.
    confirmed_phone: Optional[str] = None
    if body.phone is not None:
        if body.phone_code is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="phone_code_required")
        try:
            confirmed_phone = phone_verify.confirm(phone_verify.enrol_account(session.org_id, target), body.phone_code)
        except phone_verify.PhoneCodeWrong:
            # 400, NOT the 401 the patient's own path answers: this Administrator IS authenticated, and a 401 would tell
            # their client to sign them in again over a mistyped six digits.
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="wrong_code")
        except phone_verify.PhoneCodeSpent:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="code_expired")

    try:
        patient_login_id = dao.enrol_patient_login(
            session,
            target,
            body.email,
            body.password,
            phone=confirmed_phone,
            phone_confirmed=confirmed_phone is not None,
        )
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except PatientAlreadyEnrolledError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except PatientLoginEmailInUseError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except PatientLoginPhoneInUseError as exc:
        # 0061, and 409 for AUTH-10's reason: the number belongs to another patient's login. The message never repeats it.
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except InvalidPasswordError as exc:
        # IDN-03: a password the service cannot store is the caller's error, not a server fault. The message is fixed
        # text and never contains the password.
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except (
        ValueError
    ) as exc:  # AUTH-09 follow-up: over-long / NUL e-mail or password (fixed text, never echoes the value)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return PatientLoginEnrolled(patient_login_id=str(patient_login_id))


@router.post(
    "/patient-logins/{patient_login_id}/disabled",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke or restore a patient portal credential in the CALLER'S OWN organisation",
    responses={
        204: {"description": "The credential's disabled flag is set and, on revoke, its live sessions end"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
        404: {"model": ErrorResponse, "description": "Not found"},
    },
)
def set_patient_login_disabled(
    patient_login_id: str,
    body: DisabledRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> Response:
    """
    `DataAccess.set_patient_login_disabled`, and nothing else.

    THE TARGET IS A CREDENTIAL, NOT A PATIENT. The path segment is a
    `patient_login_id`, which is what the domain method takes and what the
    audit row records, and it is deliberately not a `patient_id`: revocation
    withdraws the thing that mints sessions, and every session that credential
    minted ends with it.

    THIS IS A STAFF ROUTE ON THE STAFF ROUTER, authenticated by the STAFF
    session dependency. It touches patient credentials and no patient
    principal can reach it: a patient session id presented here is refused by
    `_get_session` as the anonymous refusal, like any other non-staff
    credential.

    ISSUANCE IS WIRED AS OF w155, above; between w152 and w155 it was not,
    and the module docstring gives the citation and the asymmetry.

    "REVOCATION INVALIDATES LIVE PATIENT SESSIONS" — MEASURED AT 60c48d9, NOT
    ASSUMED, because the answer decides whether anything had to be built here
    and the wrong answer builds a second mechanism.

    `patient_session_valid` reads ONE `patient_sessions` row by session id and
    checks `terminated_at`, `expires_at` and the idle window. It does NOT join
    `patient_logins` and it does NOT read `disabled`. So patient session
    validation does NOT consult the credential's disabled state, and this is
    the w133 `users.disabled` case rather than the w154 role case: the flag is
    read by nothing on the authenticated path, so writing it invalidates
    nothing by itself, and the termination MUST live in the domain method's
    body. It already does — the `UPDATE patient_sessions SET terminated_at`
    keyed on `patient_login_id`, inside the same `@transactional` body. NO
    SECOND MECHANISM WAS ADDED AT w155, because the first one is the only one
    and adding another could only disagree with it. What w155 added is the
    END-TO-END PROOF the requirement actually asks for: a live patient cookie
    that fetches `/portal/me` before this route is called and is refused by
    the same cookie afterwards, in
    `test_w155_patient_administration.py::TestRevocationInvalidatesLivePatientSessions`.
    """
    target = _target(patient_login_id)
    try:
        dao.set_patient_login_disabled(session, target, body.disabled)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/patient-logins/{patient_login_id}/contact/phone-code",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=PatientLoginPhoneCodeSent,
    summary="Send a confirmation code to a mobile number about to be CORRECTED onto an existing credential",
    responses={
        202: {"description": "A code was sent to the number"},
        400: {"model": ErrorResponse, "description": "The number is not international"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
        404: {"model": ErrorResponse, "description": "Not found"},
        409: {"model": ErrorResponse, "description": "There is no way to send a code"},
    },
)
def start_patient_login_contact_phone_verification(
    patient_login_id: str,
    body: PatientLoginPhoneCodeRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> PatientLoginPhoneCodeSent:
    """
    `DataAccess.start_patient_login_contact_phone_verification`, and nothing else. 0061.

    The correction's own code route, keyed on the CREDENTIAL. A code sent to begin an enrolment must not confirm a
    correction, which is why `phone_verify.correction_account` is a different key from `phone_verify.enrol_account`.
    Nothing is written here, so a correction abandoned after this call leaves the credential as it was.
    """
    target = _target(patient_login_id)
    try:
        hint = dao.start_patient_login_contact_phone_verification(session, target, body.phone)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except phone_verify.NowhereToSend:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="no_way_to_send_code")
    except phone_verify.PhoneNotSent:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="code_not_sent")
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return PatientLoginPhoneCodeSent(code_sent_to=hint)


@router.patch(
    "/patient-logins/{patient_login_id}/contact",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Correct the e-mail address or mobile number on a credential in the CALLER'S OWN organisation",
    responses={
        204: {"description": "The contact is corrected and the credential's live sessions have ended"},
        400: {
            "model": ErrorResponse,
            "description": "Nothing named, an unconfirmed number, or the last contact removed",
        },
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
        404: {"model": ErrorResponse, "description": "Not found"},
        409: {"model": ErrorResponse, "description": "Another patient's login already holds that contact"},
    },
)
def correct_patient_login_contact(
    patient_login_id: str,
    body: PatientLoginContactCorrection,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> Response:
    """
    `DataAccess.correct_patient_login_contact`, and nothing else. 0061.

    WHY THIS ROUTE EXISTS AT ALL. `patient_logins_one_per_patient` forbids a second own login for a patient, so a desk
    that mistyped the address could not revoke and re-enrol: the credential stayed reachable only at an address its owner
    does not read, or that somebody else does. The domain method ends every live session on the credential for that
    second reason, in the same transaction as the change.

    THE NUMBER IS CONFIRMED HERE, as it is for enrolment, and what is corrected onto the row is the number
    `phone_verify.confirm` RETURNS -- never the one repeated in the body.

    204, carrying nothing: the corrected contact is not echoed back to the caller.
    """
    target = _target(patient_login_id)

    confirmed_phone: Optional[str] = None
    if body.phone is not None:
        if body.phone_code is None:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="phone_code_required")
        try:
            confirmed_phone = phone_verify.confirm(
                phone_verify.correction_account(session.org_id, target), body.phone_code
            )
        except phone_verify.PhoneCodeWrong:
            # 400, not 401: this Administrator is authenticated. The same ruling the enrolment route states.
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="wrong_code")
        except phone_verify.PhoneCodeSpent:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="code_expired")

    try:
        dao.correct_patient_login_contact(
            session,
            target,
            email=body.email,
            phone=confirmed_phone,
            phone_confirmed=confirmed_phone is not None,
            remove_email=body.remove_email,
            remove_phone=body.remove_phone,
        )
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except PatientLoginEmailInUseError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except PatientLoginPhoneInUseError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except ValueError as exc:
        # Nothing named, an unconfirmed number, a number that is not E.164, or a correction that would leave the login
        # with no contact at all. Fixed text; never echoes the value.
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/audit",
    response_model=List[AuditEntry],
    summary="Read the CALLER'S OWN organisation's audit trail (Auditor)",
    responses={
        200: {"description": "Audit entries, oldest first unless order=desc"},
        400: {"model": ErrorResponse, "description": "after_log_id and after_timestamp must be given together"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
    },
)
def read_audit(
    action: Optional[List[str]] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=1000),
    order: str = Query(default="asc", pattern="^(asc|desc)$"),
    after_log_id: Optional[int] = Query(default=None, ge=0),
    after_timestamp: Optional[datetime] = Query(default=None),
    since: Optional[datetime] = Query(default=None),
    until: Optional[datetime] = Query(default=None),
    user_id: Optional[uuid.UUID] = Query(default=None),
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> List[AuditEntry]:
    """
    `DataAccess.read_audit`, and nothing else.

    AUDITOR, NOT ADMINISTRATOR — the one route on this surface with a
    different gate, and the gate is the domain method's, unchanged. Reading
    the audit log is itself NOT audited (`@auditable(..., auditable=False)`,
    "audit access is not a resource action"); that is an existing decision and
    this route does not revisit it.

    THERE IS NO ORGANISATION PARAMETER. The filters are `action` (a vocabulary
    rather than an identifier), `user_id` (narrowing to one user of the CALLER'S
    organisation -- it cannot widen the read beyond it), `since`/`until`, and
    `limit`; paging is by a cursor taken from the last row of the previous page
    (IDN-06). A caller cannot ask for another organisation's trail because
    there is nowhere to put the request, and the method's own
    `WHERE org_id = %s` is bound from the session regardless.

    `limit` IS BOUNDED AT THE EDGE (1..1000) because an unbounded one is an
    availability lever an authenticated Auditor should not have; the domain
    method's default of 100 is unchanged and the bound is a ceiling on the
    parameter, not a change to what the method does with it.

    ROWS ARE RENDERED, NOT INTERPRETED. `details` is passed through as the
    JSONB object the method returned; `ip_address` and the identifiers are
    stringified because a UUID and an `inet` are not JSON. Nothing is
    reordered or summarised here — a second view of the audit trail is a second
    answer to "what happened".

    ONE THING IS REWRITTEN, and it narrows what an Auditor can see. A session id
    is the bearer credential (it is the cookie value), and rows written before
    audit rows stopped carrying it still hold one in `details`. They cannot be
    changed (append-only by grant), so this route shows a REFERENCE in place of
    the id (`session_ref`, `target_session_ref`): the same value the newer rows
    carry, so a login and its logout still match, and nothing that can be
    presented as a cookie leaves the service through this route.
    """
    # IDN-06 -- EVERY ROW IS REACHABLE. To read past the first `limit` rows, pass the LAST row of the previous page as
    # the cursor (`after_log_id` AND `after_timestamp`, together), or ask for `order=desc` to start from the newest.
    # `since`/`until` bound the timestamp and `user_id` narrows to one user's entries. These are filters and a cursor on
    # the caller's own organisation's rows; none of them can name another organisation, and the default (no new
    # parameter) is exactly what this route returned before.
    if (after_log_id is None) != (after_timestamp is None):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="after_log_id and after_timestamp are one cursor and must be given together.",
        )
    cursor = (after_timestamp, after_log_id) if after_log_id is not None else None
    try:
        rows = dao.read_audit(
            session,
            action or None,
            limit,
            after=cursor,
            newest_first=(order == "desc"),
            since=since,
            until=until,
            user_id=user_id,
        )
    except AuthorizationError:
        raise _forbidden()

    return [
        AuditEntry(
            log_id=row[0],
            org_id=str(row[1]) if row[1] is not None else None,
            user_id=str(row[2]) if row[2] is not None else None,
            action=row[3],
            details=scrub_audit_details(row[4]),
            ip_address=str(row[5]) if row[5] is not None else None,
            timestamp=row[6].isoformat(),
        )
        for row in rows
    ]


@router.post(
    "/reports/{report_id}/retraction",
    status_code=status.HTTP_201_CREATED,
    response_model=RetractionCreated,
    summary="Retract a report in the CALLER'S OWN organisation (Approver)",
    responses={
        201: {"description": "The retraction is recorded"},
        400: {
            "model": ErrorResponse,
            "description": "Not retractable from this state, empty reason, or already retracted",
        },
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
        404: {"model": ErrorResponse, "description": "Not found"},
    },
)
def retract_report(
    report_id: str,
    body: RetractionRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> RetractionCreated:
    """
    `DataAccess.retract_report`, and nothing else.

    APPROVER, NOT ADMINISTRATOR -- the second route on this surface with a
    gate of its own, and the gate is the domain method's, unchanged.
    `/admin/audit` already established that a prefix naming the surface does
    not dictate the role behind it: that one is Auditor. Retraction is an act
    on an approved report, and every verb in this platform that acts on an
    approved report is Approver-gated. The prefix is here so the route is
    visibly administrative in a census and in an access log, which is what
    the prefix is for.

    NO CONDITION IS REPEATED HERE. The Approver check, the E1 state rule, the
    non-empty reason, the E5 already-retracted refusal, the E4 replacement
    rules and every organisation predicate are all in the domain method. If
    this handler re-checked the state there would be two answers to "is this
    retractable", and the day they disagreed the HTTP one would win silently.

    THE 400 CARRIES THE DOMAIN'S OWN MESSAGE, and the check that this is safe
    is the same one `assign_role` made: every `ValueError` `retract_report`
    raises is raised strictly AFTER the Approver gate, so only an Approver of
    THIS organisation can see one. The already-retracted message names the
    `report_id` THE CALLER JUST SENT, and the state message names a state of
    a report in the caller's own organisation. Neither names another tenant,
    another row, or an identifier the caller did not supply.

    THE REPLACEMENT IDENTIFIER GOES THROUGH `_target` for the reason that
    function's docstring gives: a malformed one becomes an identifier that
    names nothing, so it takes the same path as an id that exists nowhere,
    and the role gate still runs first.
    """
    target = _target(report_id)
    replacement = _target(body.replacement_report_id) if body.replacement_report_id is not None else None
    try:
        retraction_id = dao.retract_report(session, target, body.reason, replacement)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return RetractionCreated(retraction_id=str(retraction_id))


# ─── the test catalogue (stage 2) ────────────────────────────────────────────
#
# ADMINISTRATOR-GATED, inside the domain method and first. The catalogue is
# per-organisation; there is no org_id field on any body here because the
# organisation is Session.org_id. A test is created and retired, never edited.


class TestCreateRequest(BaseModel):
    """The body of `POST /admin/tests`. `extra="forbid"`, so a body naming an
    organisation or an approver is refused rather than ignored. Every value
    rule (name length, assembly vocabulary, gene-symbol shape) lives in
    `DataAccess.create_test`, after its role gate."""

    model_config = ConfigDict(extra="forbid")

    name: str
    assembly: str
    genes: List[str]
    cdsco_class: Optional[str] = None


class TestCreated(BaseModel):
    test_id: str


@router.post(
    "/tests",
    status_code=status.HTTP_201_CREATED,
    response_model=TestCreated,
    summary="Add a test to the caller's own organisation's catalogue (Administrator)",
    responses={
        201: {"description": "The test is active and orderable"},
        400: {"model": ErrorResponse, "description": "Invalid name, assembly or gene list; or the name is in use"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
    },
)
def create_test(
    body: TestCreateRequest,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> TestCreated:
    """`DataAccess.create_test`, and nothing else."""
    try:
        test_id = dao.create_test(session, body.name, body.assembly, body.genes, body.cdsco_class)
    except AuthorizationError:
        raise _forbidden()
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return TestCreated(test_id=str(test_id))


@router.post(
    "/tests/{test_id}/retirement",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Retire a test so it can no longer be ordered (Administrator)",
    responses={
        204: {"description": "The test is retired"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
        404: {"model": ErrorResponse, "description": "Not found, in another organisation, or already retired"},
    },
)
def retire_test(
    test_id: str,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> Response:
    """`DataAccess.retire_test`, and nothing else. The path id goes through
    `_target` so a malformed one still meets the role gate first."""
    target = _target(test_id)
    try:
        dao.retire_test(session, target)
    except AuthorizationError:
        raise _forbidden()
    except NotFoundError:
        raise _not_found()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ─── Milestone 2, Phase A: the STAFF DIRECTORY (read-only) ──────────────────────────────────────────
#
# THREE READS, ADMINISTRATOR ONLY, AUDITED WITH NO PAYLOAD. The role gate is the domain method's FIRST statement, so
# a refusal never depends on the query string or the identifier. No route accepts an organisation: `Session.org_id`
# is the only scope. Nothing here writes, creates, invites, resets or changes MFA, and nothing selects a password
# hash, a TOTP secret or a backup code.
#
# LIST PARAMETERS ARE `Optional[str]` ON PURPOSE, for the reason given with the clinic read routes: FastAPI validates
# a typed query parameter BEFORE the handler, hence before the role gate; the domain method validates AFTER its gate
# (a bad value is a 400 with fixed text), so a caller without the Administrator role gets the one 403 whatever the
# query says.


def _iso_or_none(value):
    return None if value is None else value.isoformat()


class StaffUserSummary(BaseModel):
    """One staff member in the directory. No authentication material of any kind."""

    user_id: str
    email: str
    full_name: Optional[str] = None
    disabled: bool
    mfa_enrolled: bool
    roles: List[str]
    created_at: str


class StaffUserPage(BaseModel):
    items: List[StaffUserSummary]
    total: int
    limit: int
    offset: int


class StaffRoleAssignment(BaseModel):
    """A CURRENT role assignment. `basis` is the qualification statement an Approver grant requires."""

    role: str
    assigned_at: str
    assigned_by: str
    basis: Optional[str] = None


class StaffUserProfile(BaseModel):
    """One staff member's profile. `mfa_enrolled` is a flag only; `locked_until` is present only while a lock is in
    force. No password hash, TOTP secret or backup code is part of this model."""

    user_id: str
    email: str
    full_name: Optional[str] = None
    registration_number: Optional[str] = None
    hospital: Optional[str] = None
    disabled: bool
    mfa_enrolled: bool
    locked_until: Optional[str] = None
    password_changed_at: str
    created_at: str
    updated_at: str
    roles: List[StaffRoleAssignment]


class OrganisationProfile(BaseModel):
    """
    The CALLER'S OWN organisation, as an Administrator sees it (HOSPITAL ONBOARDING, migration 0024). The first four fields are the original
    shape and are unchanged. `status` is `pending` / `active` / `suspended` (the operator's act, never the Administrator's); `editable` says,
    per field, whether THIS role may change it, so a client cannot offer an edit the server will refuse. No deployment metadata, no operator
    identity and no status reason are part of the model (the request role cannot read them).
    """

    org_id: str
    name: str
    created_at: str
    disabled: bool
    org_code: Optional[str] = None
    status: Optional[str] = None
    updated_at: Optional[str] = None
    updated_by_kind: Optional[str] = None
    status_changed_at: Optional[str] = None
    registration_channel: Optional[str] = None
    address_line1: Optional[str] = None
    address_line2: Optional[str] = None
    city: Optional[str] = None
    region: Optional[str] = None
    postal_code: Optional[str] = None
    country: Optional[str] = None
    phone: Optional[str] = None
    general_email: Optional[str] = None
    authorised_contact_name: Optional[str] = None
    authorised_contact_email: Optional[str] = None
    authorised_contact_phone: Optional[str] = None
    external_reference: Optional[str] = None
    editable: Dict[str, bool] = {}


class OrganisationProfilePatch(BaseModel):
    """
    The body of `PATCH /admin/organisation`: THE ALLOW-LIST, as a closed set of fields (`extra="forbid"`). The name, the organisation code, the
    status, the authorised contact, the deployment fields and any organisation id are NOT here, so a body that names one is a 422 before anything
    runs; the database function enforces the same list (`field_not_editable`) whatever this model says. Only the fields SENT change; an explicit
    `null` clears one. `totp_code` is the caller's own fresh authenticator code, which the domain method requires only when `phone` or
    `general_email` changes (D5). Lengths are bounded (the data layer's ceiling is 500 characters).
    """

    model_config = ConfigDict(extra="forbid")

    address_line1: Optional[str] = Field(default=None, max_length=500)
    address_line2: Optional[str] = Field(default=None, max_length=500)
    city: Optional[str] = Field(default=None, max_length=500)
    region: Optional[str] = Field(default=None, max_length=500)
    postal_code: Optional[str] = Field(default=None, max_length=500)
    country: Optional[str] = Field(default=None, max_length=500)
    phone: Optional[str] = Field(default=None, max_length=500)
    general_email: Optional[str] = Field(default=None, max_length=500)
    external_reference: Optional[str] = Field(default=None, max_length=500)
    totp_code: Optional[str] = Field(default=None, max_length=64)


class OrganisationProfileUpdated(BaseModel):
    """What changed (`{field: {"old": ..., "new": ...}}`; empty when the patch changed nothing, in which case nothing was written) and when."""

    changes: Dict[str, Dict[str, Optional[str]]]
    updated_at: Optional[str] = None


@router.get(
    "/users",
    response_model=StaffUserPage,
    summary="List and search the staff of the CALLER'S OWN organisation (Administrator)",
    responses={
        400: {"model": ErrorResponse, "description": "A list parameter is malformed (checked after the role gate)"},
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
    },
)
def list_staff_users(
    q: Optional[str] = None,
    role: Optional[str] = None,
    disabled: Optional[str] = None,
    limit: Optional[str] = None,
    offset: Optional[str] = None,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> StaffUserPage:
    """
    `DataAccess.list_staff_users`, and nothing else. `q` is a case-insensitive contains match on the email or full
    name (2 to 100 characters; `%` and `_` are literal). `role` filters on a currently held role; `disabled=true|false`
    filters; the default includes disabled staff. `limit` is a whole number 1 to 200 (default 50); `offset` is 0 or
    more. Newest first. SYSTEM (machine) ACCOUNTS ARE NOT STAFF: they are never listed, and reading one by id is a 404
    (see `GET /admin/users/{user_id}`).
    """
    try:
        page = dao.list_staff_users(session, q=q, role=role, disabled=disabled, limit=limit, offset=offset)
    except AuthorizationError:
        raise _forbidden()
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return StaffUserPage(
        items=[
            StaffUserSummary(
                user_id=str(r["user_id"]),
                email=r["email"],
                full_name=r["full_name"],
                disabled=bool(r["disabled"]),
                mfa_enrolled=bool(r["mfa_enrolled"]),
                roles=list(r["roles"]),
                created_at=r["created_at"].isoformat(),
            )
            for r in page["items"]
        ],
        total=page["total"],
        limit=page["limit"],
        offset=page["offset"],
    )


@router.get(
    "/users/{user_id}",
    response_model=StaffUserProfile,
    summary="One staff member of the CALLER'S OWN organisation, with current roles (Administrator)",
    responses={
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
        404: {
            "model": ErrorResponse,
            "description": "Not found: absent, malformed, another organisation's, or a SYSTEM (machine) account",
        },
    },
)
def read_staff_user(
    user_id: str,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> StaffUserProfile:
    """
    `DataAccess.read_staff_user`, and nothing else.

    SYSTEM ACCOUNTS ARE NOT STAFF. The per-organisation machine principals (`users.is_system_account`) that the
    processing workers act as are excluded from the directory: they are omitted from `GET /admin/users`, and a read
    of one by id is the SAME 404 as an absent, malformed or other-organisation id, so the response cannot reveal
    that one exists. (Decision recorded for Milestone 2, Phase A.)
    """
    target = _target(user_id)
    try:
        row = dao.read_staff_user(session, target)
    except AuthorizationError:
        raise _forbidden()
    if row is None:
        raise _not_found()
    return StaffUserProfile(
        user_id=str(row["user_id"]),
        email=row["email"],
        full_name=row["full_name"],
        registration_number=row["registration_number"],
        hospital=row["hospital"],
        disabled=bool(row["disabled"]),
        mfa_enrolled=bool(row["mfa_enrolled"]),
        locked_until=_iso_or_none(row["locked_until"]),
        password_changed_at=row["password_changed_at"].isoformat(),
        created_at=row["created_at"].isoformat(),
        updated_at=row["updated_at"].isoformat(),
        roles=[
            StaffRoleAssignment(
                role=a["role"],
                assigned_at=a["assigned_at"].isoformat(),
                assigned_by=str(a["assigned_by"]),
                basis=a["basis"],
            )
            for a in row["roles"]
        ],
    )


@router.get(
    "/organisation",
    response_model=OrganisationProfile,
    summary="The CALLER'S OWN organisation: profile, status and which fields this role may edit (Administrator)",
    responses={
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
        404: {"model": ErrorResponse, "description": "Not found"},
    },
)
def read_own_organisation(
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> OrganisationProfile:
    """`DataAccess.read_organisation_profile` (WP4: the profile read; `read_own_organisation` is unchanged), and nothing else. It takes no identifier."""
    try:
        row = dao.read_organisation_profile(session)
    except AuthorizationError:
        raise _forbidden()
    if row is None:
        raise _not_found()
    fields: Dict[str, Any] = {
        k: (v.isoformat() if hasattr(v, "isoformat") else v) for k, v in row.items() if k != "editable"
    }
    fields["org_id"] = str(row["org_id"])
    return OrganisationProfile(**fields, editable=dict(row.get("editable") or {}))


def update_own_organisation(
    body: OrganisationProfilePatch,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
    open_authenticator: Callable[[], DataAccess] = Depends(_lazy_authenticator),
) -> OrganisationProfileUpdated:
    """
    `DataAccess.update_organisation_profile`, and nothing else. The organisation is the session's, never the request's; the allow-list is
    enforced three times (this model, the data layer, the database function) and the name, code, status, authorised contact and deployment fields
    are the operator's, not the Administrator's.
    """
    changes = {name: getattr(body, name) for name in body.model_fields_set if name != "totp_code"}
    ticket = _issue_step_up(open_authenticator, session, body.totp_code, "contact_change", "organisation")
    try:
        result = dao.update_organisation_profile(session, changes, ticket)
    except StepUpVerificationError:
        raise _step_up_failed()
    except AuthorizationError:
        raise _forbidden()
    except OnboardingConflictError as exc:
        raise _onboarding_conflict(exc)
    except OnboardingInputError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=exc.reason)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="invalid_input")
    stamp = result.get("updated_at")
    return OrganisationProfileUpdated(
        changes={k: dict(v) for k, v in (result.get("changes") or {}).items()},
        updated_at=None if stamp is None else (stamp.isoformat() if hasattr(stamp, "isoformat") else str(stamp)),
    )


# The profile edit carries contact details and an authenticator code, so a malformed request to it is answered WITHOUT the pydantic `input` echo: it is registered with
# the route class `clinical.route_classes.NoEchoRoute` (`route_class_override`), not by decorator, because the router's own class is the default one. The older routes of
# this surface keep FastAPI's default 422.
router.add_api_route(
    "/organisation",
    update_own_organisation,
    methods=["PATCH"],
    route_class_override=NoEchoRoute,
    response_model=OrganisationProfileUpdated,
    summary="Edit the CALLER'S OWN organisation's address, phone, general e-mail and reference (Administrator)",
    responses={
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {
            "model": ErrorResponse,
            "description": "Not permitted, or `step_up_failed` (changing `phone` or `general_email` needs the caller's fresh `totp_code`)",
        },
        409: {
            "model": ErrorResponse,
            "description": "`organisation_not_active`: a pending or suspended organisation cannot be edited",
        },
        422: {
            "model": UnprocessableResponse,
            "description": "A field outside the allow-list, an empty patch, or a value the database refused",
        },
    },
)


# ─── ONB-53 (founder decision, option C): the organisation's retention policy ───────────────────────────────────────────────────────────────────────────────────────
#
# `GET` / `PUT /admin/organisation/retention-policy`. Translations of `DataAccess.read_retention_policy` and `DataAccess.set_retention_policy_confirmed`: the role gate,
# the clinical floor, the step-up ticket (`retention_policy_change`, bound to the exact values) and the audit are the data layer's. The artefact class is fixed (`vcf`, the
# only class with a purge path) and the organisation is the session's; neither is in the request. docs/onboarding/ONB53_RETENTION_POLICY_ROUTES.md.

RETENTION_ROUTE_ARTEFACT_CLASS = "vcf"


class RetentionPolicyOut(BaseModel):
    """The organisation's retention policy: the overrides as stored (`null` = not set), the period each then effectively gets, and the bounds a PUT is held to."""

    artefact_class: str
    retention_days: Optional[int] = None
    retention_days_minor: Optional[int] = None
    effective_retention_days: int
    effective_retention_days_minor: int
    min_days: int
    max_days: int
    floor_days: int
    floor_minor_days: int


class RetentionPolicyPut(BaseModel):
    """
    The body of `PUT /admin/organisation/retention-policy` (`extra="forbid"`: no organisation, no artefact class). The PUT REPLACES the stored policy: an omitted or
    `null` `retention_days_minor` clears the minor override (minors then get the product default). Whole numbers only (a string, a float or a boolean is a 422).
    `totp_code` is the caller's own fresh authenticator code, which this act always needs (D5).
    """

    model_config = ConfigDict(extra="forbid")

    retention_days: StrictInt
    retention_days_minor: Optional[StrictInt] = None
    totp_code: Optional[str] = Field(default=None, max_length=64)


def _retention_view(row: Dict[str, Any]) -> RetentionPolicyOut:
    return RetentionPolicyOut(**row)


def read_retention_policy(
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> RetentionPolicyOut:
    """`DataAccess.read_retention_policy`, and nothing else. It takes no identifier."""
    try:
        return _retention_view(dao.read_retention_policy(session, RETENTION_ROUTE_ARTEFACT_CLASS))
    except AuthorizationError:
        raise _forbidden()


def put_retention_policy(
    body: RetentionPolicyPut,
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
    open_authenticator: Callable[[], DataAccess] = Depends(_lazy_authenticator),
) -> RetentionPolicyOut:
    """
    `DataAccess.set_retention_policy_confirmed`, and nothing else. The ticket (`retention_policy_change`) is bound to the class and the exact values in the body, so it
    cannot confirm another value. Refusals: 401, 403 (not an Administrator, or `step_up_failed` for a missing, wrong, replayed or mismatched code or ticket), 422 with
    `below_clinical_floor`, `above_maximum` or `invalid_value`.
    """
    ticket = _issue_step_up(
        open_authenticator,
        session,
        body.totp_code,
        "retention_policy_change",
        retention_policy_step_up_target(RETENTION_ROUTE_ARTEFACT_CLASS, body.retention_days, body.retention_days_minor),
    )
    try:
        return _retention_view(
            dao.set_retention_policy_confirmed(
                session, RETENTION_ROUTE_ARTEFACT_CLASS, body.retention_days, body.retention_days_minor, ticket
            )
        )
    except StepUpVerificationError:
        raise _step_up_failed()
    except AuthorizationError:
        raise _forbidden()
    except RetentionPolicyBoundsError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=exc.reason)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="invalid_input")


router.add_api_route(
    "/organisation/retention-policy",
    read_retention_policy,
    methods=["GET"],
    response_model=RetentionPolicyOut,
    summary="The CALLER'S OWN organisation's retention policy for VCF-derived records, with the bounds a change is held to (Administrator)",
    responses={
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
    },
)
router.add_api_route(
    "/organisation/retention-policy",
    put_retention_policy,
    methods=["PUT"],
    route_class_override=NoEchoRoute,
    response_model=RetentionPolicyOut,
    summary="Replace the CALLER'S OWN organisation's retention policy (Administrator; step-up; clinical floor)",
    responses={
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {
            "model": ErrorResponse,
            "description": "Not permitted, or `step_up_failed` (the caller's fresh `totp_code` is required for every change)",
        },
        422: {
            "model": UnprocessableResponse,
            "description": "`below_clinical_floor`, `above_maximum`, `invalid_value`, or a malformed body",
        },
    },
)


# ── THE ADMIN VERSION PAGE: the offline update status (read-only) ─────────────────────────────────────────────────────
# Decision of the founder (2026-12-12): the clinical web app gets an admin page that shows which offline update is
# installed, whether rollback is possible, how old the reference data is and whether an update is waiting. This is
# that page's one route. It READS the last `status.json` the hospital's update tool wrote (shared/update_package.py,
# docs/OFFLINE_UPDATES.md) and nothing else: installing, rolling back and checking stay the update tool's, run by IT
# on the host. Administrator only, by `DataAccess.read_system_update_status`'s own gate; audited.


class UpdateInstalled(BaseModel):
    version: str
    release_number: int
    kind: str
    base_version: Optional[str] = None
    installed_at: Optional[str] = None
    staff_portal_version: Optional[str] = None  # the staff portal release this installation serves at /staff/


class UpdateDataAge(BaseModel):
    released_on: Optional[str] = None
    age_days: Optional[int] = None
    max_age_days: int
    state: str


class UpdateWaiting(BaseModel):
    version: str
    kind: str
    urgent: bool
    notes: str


class SystemUpdateStatus(BaseModel):
    state: str = Field(
        description="`ok`, `not_configured` (offline updates are not set up here), `not_checked_yet` or `unreadable`"
    )
    installed: Optional[UpdateInstalled] = None
    rollback_available: Optional[bool] = None
    data: Optional[UpdateDataAge] = None
    waiting_to_install: List[UpdateWaiting] = Field(default_factory=list)
    urgent_update_waiting: Optional[bool] = None
    checked_at: Optional[str] = Field(default=None, description="when the offline updater last wrote this status")


@router.get(
    "/system/update-status",
    response_model=SystemUpdateStatus,
    summary="The status of offline updates on this installation: installed version, rollback, data age, waiting packages (Administrator)",
    responses={
        401: {"model": ErrorResponse, "description": "Not authenticated"},
        403: {"model": ErrorResponse, "description": "Not permitted"},
    },
)
def read_system_update_status(
    session: Session = Depends(_get_session),
    dao: DataAccess = Depends(_get_data_access),
) -> SystemUpdateStatus:
    """`DataAccess.read_system_update_status`, and nothing else. It takes no parameter: the file it reads is set by the deployment."""
    try:
        report = dao.read_system_update_status(session)
    except AuthorizationError:
        raise _forbidden()
    return SystemUpdateStatus(**report)
