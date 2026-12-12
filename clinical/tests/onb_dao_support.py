"""
Shared support for the hospital-onboarding DATA-LAYER tests `test_onb_dao_*.py` (work package WP3; migration 0024; design docs/review/ONBOARDING_DESIGN.md
section 9). NOT a test module.

Everything runs on a SCRATCH PostgreSQL database built from the final schema (0001..0024, `schema.sql`), through the real `DataAccess` over the owner's
connection in the explicit legacy mode that the whole clinical suite uses. Under `CLINICAL_TEST_BOUND_ROLES=1` (and `_MFA=1`) the bound-role harness
(`bound_roles.py`) routes every public method of the SAME objects through the real restricted roles (`clinical_web` / `clinical_auth`), so the SAME tests are
the proof in all three modes. Nothing here is a mock: the invitations, tokens, hashes, tickets, sessions and audit rows are the database's own.

  * `Env`            a module-scoped scratch database and a `DataAccess` with a real bcrypt hasher (4 rounds), a real Fernet cipher and the real TOTP verifier;
  * `Hospital`       one organisation, its first Administrator (a real factor, a live session) and helpers to create staff, factors, sessions and codes;
  * `totp_now`       the current authenticator code of an account, honouring the replay guard (`next_code`);
  * `platform`       the operator plane of WP1's support module: real operator sessions, for the organisation-status and initial-administrator steps.
"""

from __future__ import annotations

import base64
import datetime as dt
import re
import uuid
from typing import Any, Optional

import pyotp
import pytest

from clinical.data_access import (
    BcryptHasher,
    DataAccess,
    FernetSecretCipher,
    PyOtpVerifier,
    Session,
)
from clinical.tests.verify_data11_support import build_database

# A value the system generated itself: a UUID, or a long hexadecimal / prefixed reference (a session reference, a hash, a ticket reference). Such a value is
# random, so a SHORT string (a six-digit code) can occur inside one by chance; looking for a short secret inside these says nothing about whether the
# secret was written down.
_GENERATED_IDENTIFIER = re.compile(
    r"^(?:[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}|(?:[A-Za-z]+_)?[0-9a-fA-F]{16,})$"
)


def _string_leaves(value: Any):
    """Every string a JSON-like value holds, keys included."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, inner in value.items():
            yield str(key)
            yield from _string_leaves(inner)
    elif isinstance(value, (list, tuple)):
        for inner in value:
            yield from _string_leaves(inner)
    elif value is not None:
        yield str(value)


def audit_rows_exposing(rows, needle: str) -> list[tuple]:
    """The `(action, details, resource_id)` rows in which `needle` was WRITTEN, as opposed to merely occurring by chance in an identifier.

    A row exposes the needle when any string it holds (a detail key, a detail value, the resource id) contains it, EXCEPT a string that is wholly a
    system-generated identifier (a UUID, or a long hexadecimal reference): those are random, and a short needle such as a six-digit code occurs
    inside one now and then (`00000011-d687-...`), which made `needle not in <the whole audit text>` fail at random (QA audit BE-018). Nothing
    else is excused: a needle that is a whole value, or part of free text, or a key, is still found."""
    if not needle:
        raise ValueError("an empty needle is found everywhere")
    found = []
    for action, details, resource_id in rows:
        leaves = list(_string_leaves(details)) + ([str(resource_id)] if resource_id is not None else []) + [str(action)]
        if any(needle in leaf and not _GENERATED_IDENTIFIER.match(leaf) for leaf in leaves):
            found.append((action, details, resource_id))
    return found


KEY = base64.urlsafe_b64encode(bytes(range(32))).decode("ascii")  # the key the whole suite's second-factor tests use
GOOD_PASSWORD = "correct horse battery staple 41"  # passes the AUTH-14 policy (12+ characters, not on the blocklist)
OTHER_PASSWORD = "another quite different passphrase 7"


class Env:
    """The module's scratch database and data-access layer."""

    def __init__(self) -> None:
        self.conn = build_database()
        self.conn.autocommit = False  # the DAO commits its own work; fixtures commit explicitly
        self.cipher = FernetSecretCipher([KEY])
        self.dao = DataAccess(
            self.conn, password_hasher=BcryptHasher(rounds=4), secret_cipher=self.cipher, totp_verifier=PyOtpVerifier()
        )
        self._orgs = 0

    # -- organisations and people ------------------------------------------------------------------------------------------------

    def org(self, name: Optional[str] = None) -> uuid.UUID:
        self._orgs += 1
        org = self.dao.create_organisation(name or f"Hospital {self._orgs} {uuid.uuid4().hex[:6]}")
        self.conn.commit()
        return org

    def user(
        self,
        org: uuid.UUID,
        email: Optional[str] = None,
        roles: tuple[str, ...] = (),
        password: str = GOOD_PASSWORD,
        factor: bool = True,
    ):
        """SETUP ONLY: an account with a password, (by default) an enrolled factor, and the given roles. Returns (user_id, email, secret)."""
        email = email or f"u-{uuid.uuid4().hex[:8]}@hospital.test"
        user = self.dao.create_user(org, email, password)
        secret = None
        if factor:
            secret = pyotp.random_base32()
            self.conn.execute(
                "UPDATE users SET totp_secret = %s, totp_enrolled_at = now(), totp_last_used_step = NULL WHERE user_id = %s",
                (self.cipher.encrypt(secret), user),
            )
        for role in roles:
            self.conn.execute(
                "INSERT INTO role_assignments (user_id, org_id, role, assigned_by, assigned_at, basis) VALUES (%s, %s, %s, %s, now(), %s)",
                (user, org, role, user, "scratch basis" if role == "Approver" else None),
            )
        self.conn.commit()
        return user, email, secret

    def code(self, secret: str, step_offset: int = 0) -> str:
        """The authenticator code of `secret` for the current 30-second step (+ offset steps), computed at the data layer's own clock."""
        return pyotp.TOTP(secret).at(self.dao._clock.now() + dt.timedelta(seconds=30 * step_offset))

    def login(self, email: str, org: uuid.UUID, secret: Optional[str], password: str = GOOD_PASSWORD) -> Session:
        """A REAL login. The replay guard is cleared first (the suite logs one account in many times inside one 30-second step); that clearing is
        the only liberty taken and is a setup statement, not part of what a test asserts."""
        if secret:
            self.conn.execute(
                "UPDATE users SET totp_last_used_step = NULL WHERE org_id = %s AND email = %s", (org, email)
            )
            self.conn.commit()
        return self.dao.login(email, org, password, self.code(secret) if secret else None)

    def clear_replay_guard(self, user: uuid.UUID) -> None:
        self.conn.execute("UPDATE users SET totp_last_used_step = NULL WHERE user_id = %s", (user,))
        self.conn.commit()

    def scalar(self, sql: str, params: Any = ()) -> Any:
        row = self.conn.execute(sql, params).fetchone()
        self.conn.rollback()
        return row[0] if row else None

    def rows(self, sql: str, params: Any = ()) -> list[tuple]:
        out = self.conn.execute(sql, params).fetchall()
        self.conn.rollback()
        return out

    def execute(self, sql: str, params: Any = ()) -> None:
        try:
            self.conn.execute(sql, params)
            self.conn.commit()
        except Exception:
            self.conn.rollback()  # a failed SETUP statement must not poison the next test's transaction
            raise

    def audit(self, org: Optional[uuid.UUID], action: str, since: int = 0) -> list[tuple]:
        return self.rows(
            "SELECT log_id, user_id, actor_role, outcome, resource_id, details FROM audit_log WHERE org_id IS NOT DISTINCT FROM %s AND action = %s AND log_id > %s ORDER BY log_id",
            (org, action, since),
        )

    def last_log(self) -> int:
        return self.scalar("SELECT coalesce(max(log_id), 0) FROM audit_log")

    def audit_exposes(self, needle: str) -> list[tuple]:
        """The audit rows in which a short secret (a one-time code) was written. See `audit_rows_exposing` for why this is not a substring test on the
        whole text. Long random secrets (tokens, passwords) are still checked with `whole_audit_text`: a chance collision with those is impossible."""
        return audit_rows_exposing(self.rows("SELECT action, details, resource_id FROM audit_log"), needle)

    def whole_audit_text(self) -> str:
        return "\n".join(
            f"{r[0]} {r[1]} {r[2]}" for r in self.rows("SELECT action, details::text, resource_id FROM audit_log")
        )

    def expire_invitation(self, invitation_id: uuid.UUID, hours_ago: float = 1.0) -> None:
        """Make an invitation EXPIRED the way time would: both its send time and its expiry in the past (the table's own CHECKs stay satisfied)."""
        self.execute(
            "UPDATE staff_invitations SET created_at = now() - (%s + 2) * interval '1 hour', last_sent_at = now() - (%s + 1) * interval '1 hour', "
            "expires_at = now() - %s * interval '1 hour' WHERE invitation_id = %s",
            (hours_ago, hours_ago, hours_ago, invitation_id),
        )

    def close(self) -> None:
        self.conn.close()


class Hospital:
    """One organisation with a first Administrator who has a live, real session and an enrolled factor."""

    def __init__(self, env: Env, name: Optional[str] = None) -> None:
        self.env = env
        self.org = env.org(name)
        self.admin, self.admin_email, self.admin_secret = env.user(self.org, roles=("Administrator",))
        self.session = env.login(self.admin_email, self.org, self.admin_secret)

    def staff(self, *roles: str, email: Optional[str] = None, factor: bool = True):
        """SETUP ONLY: (user_id, email, secret, session) for an account holding `roles` (the roles are written by the owner, as the suite's fixtures do)."""
        user, address, secret = self.env.user(self.org, email, roles, factor=factor)
        session = self.env.login(address, self.org, secret) if factor else None
        return user, address, secret, session

    def ticket(
        self,
        purpose: str,
        target: Optional[str] = None,
        session: Optional[Session] = None,
        secret: Optional[str] = None,
    ) -> str:
        """A step-up ticket for the Administrator (a fresh code of their own, one 30-second step after the last use)."""
        who = session or self.session
        key = secret or self.admin_secret
        self.env.clear_replay_guard(who.user_id)
        return self.env.dao.issue_admin_step_up(who, self.env.code(key), purpose, target)


@pytest.fixture(scope="module")
def env():
    e = Env()
    yield e
    e.close()


@pytest.fixture()
def hospital(env):
    return Hospital(env)


@pytest.fixture()
def two_hospitals(env):
    return Hospital(env, "Hospital A"), Hospital(env, "Hospital B")


def complete_activation(
    env: Env,
    token: str,
    password: str = GOOD_PASSWORD,
    full_name: Optional[str] = "New Person",
    ip: Optional[str] = "203.0.113.9",
):
    """Begin and complete an activation the way a person does: the secret is shown once, the first code is computed from it. Returns (ActivationResult, secret)."""
    begin = env.dao.begin_invitation_activation(token, password, full_name, ip)
    result = env.dao.complete_invitation_activation(
        token, password, begin.ticket, pyotp.TOTP(begin.secret).at(env.dao._clock.now()), full_name, ip, "pytest"
    )
    return result, begin.secret


# ── the operator plane, for the steps that are the operator's (register an organisation, invite its first Administrator, suspend it) ──────────────────────


class Operator:
    """Two operator_admins and a plain operator with live platform sessions (WP1's SETUP-only builders); every act below is the REAL `platform_*` function."""

    def __init__(self, env: Env) -> None:
        from clinical.tests.onb_db_support import make_ops

        self.env = env
        self.ops = make_ops(env.conn)
        env.conn.commit()

    def _connect(self, which: str = "t1"):
        from clinical.tests.onb_db_support import platform_conn

        return platform_conn(getattr(self.ops, which))

    def register_and_invite(
        self, email: str, name: Optional[str] = None, hours: float = 72.0
    ) -> tuple[uuid.UUID, str, uuid.UUID]:
        """An operator registers a PENDING organisation and invites its first Administrator. Returns (org_id, the raw token text, invitation_id)."""
        from clinical.session_tokens import encode_token, new_token, token_hash

        raw = new_token()
        with self._connect() as pc:
            org = pc.execute(
                "SELECT public.platform_register_organisation(%s, NULL, '{}'::jsonb)",
                (name or f"Registered {uuid.uuid4().hex[:8]}",),
            ).fetchone()[0]
            invitation = pc.execute(
                "SELECT public.platform_invite_initial_administrator(%s, %s, %s, now() + %s * interval '1 hour')",
                (org, email, token_hash(raw), hours),
            ).fetchone()[0]
            pc.commit()
        return org, encode_token(raw), invitation

    def set_status(self, org: uuid.UUID, status: str, reason: str = "scratch test") -> int:
        """Suspend (one operator) an organisation through the real function; returns the number of sessions it terminated."""
        with self._connect() as pc:
            n = pc.execute(
                "SELECT public.platform_set_organisation_status(%s, %s, %s)", (org, status, reason)
            ).fetchone()[0]
            pc.commit()
        return n

    def reactivate(self, org: uuid.UUID) -> None:
        """D4: a request by one operator and the act by a DIFFERENT one."""
        with self._connect("t1") as pc:
            pc.execute("SELECT public.platform_organisation_request_reactivation(%s, %s)", (org, "scratch test"))
            pc.commit()
        with self._connect("t2") as pc:
            pc.execute("SELECT public.platform_set_organisation_status(%s, 'active', %s)", (org, "scratch test"))
            pc.commit()


@pytest.fixture(scope="module")
def operator(env):
    return Operator(env)
