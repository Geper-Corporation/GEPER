"""
clinical/tenancy.py
───────────────────
DATA-11 cutover: which database role each process connects as, and how the data-access layer binds a tenant.

THE DEFAULT IS BOUND. A process that sets nothing connects as the role for its job and refuses to start without that role's DSN; it
never falls back to the shared `CLINICAL_DSN`, so a forgotten variable is an outage rather than a silent downgrade to a connection
that is not tenant-bound. The legacy single-DSN arrangement exists only when `CLINICAL_TENANT_MODE=legacy` is set explicitly, which
the test suite does and a deployment must not (after migration 0023 the legacy login role no longer holds the privileges to serve
requests, so it also fails by itself).

  web     CLINICAL_WEB_DSN     -> clinical_web     request handling; tenant bound from a live session token
  worker  CLINICAL_WORKER_DSN  -> clinical_worker  background processing; tenant bound per organisation
  auth    CLINICAL_AUTH_DSN    -> clinical_auth    credential verification and session minting only

HOSPITAL ONBOARDING (migration 0024), the operator plane:

  platform CLINICAL_PLATFORM_DSN -> clinical_platform  the platform operators' service (`clinical/platform_app.py`) ONLY. It is a connection KIND, not a
                                                       tenant mode: it binds no tenant, it is never a `DataAccess` mode (`data_access_mode('platform')` refuses),
                                                       and it NEVER follows `CLINICAL_TENANT_MODE=legacy` to the shared `CLINICAL_DSN` (a platform process that fell
                                                       back to a tenant or owner connection would hold more than the operator plane may). The tenant processes
                                                       never read this variable, so the public tenant listener never holds the platform credential.
"""

from __future__ import annotations

import os
from typing import Optional

TENANT_MODE_ENV = "CLINICAL_TENANT_MODE"
LEGACY_DSN_ENV = "CLINICAL_DSN"

#: DataAccess modes. `legacy` and `provision` bind nothing in the application (the owner / the INSERT-only provisioning role).
MODES = ("legacy", "web", "worker", "auth", "provision")
BOUND_MODES = ("web", "worker")

_DSN_ENV = {
    "web": "CLINICAL_WEB_DSN",
    "worker": "CLINICAL_WORKER_DSN",
    "auth": "CLINICAL_AUTH_DSN",
    "platform": "CLINICAL_PLATFORM_DSN",
    "directory": "CLINICAL_DIRECTORY_DSN",  # the public hospital directory (migration 0044)
}

#: Connection kinds that are NOT DataAccess modes and never fall back to the legacy shared DSN.
PLATFORM_ROLES = ("platform", "directory")


class TenancyConfigurationError(RuntimeError):
    """A role's DSN is not configured. Never carries a DSN or a secret."""


def legacy_requested() -> bool:
    return os.environ.get(TENANT_MODE_ENV, "bound").strip().lower() == "legacy"


def dsn_env_name(role: str) -> str:
    """The environment variable `role` ('web' | 'worker' | 'auth' | 'platform') reads its DSN from, under the current mode."""
    if role not in _DSN_ENV:
        raise ValueError(f"unknown role {role!r}")
    if role in PLATFORM_ROLES:
        return _DSN_ENV[role]  # never the legacy shared DSN, whatever CLINICAL_TENANT_MODE says
    return LEGACY_DSN_ENV if legacy_requested() else _DSN_ENV[role]


def dsn_for(role: str) -> Optional[str]:
    """The DSN for `role`, or None when it is not configured (the caller fails closed)."""
    from clinical import secret_files  # BE-015: a DSN may come from a mounted file; it is then NOT in the process environment

    value = secret_files.read(dsn_env_name(role))
    return value or None


def data_access_mode(role: str) -> str:
    """The DataAccess `tenant_mode` for a process acting as `role`."""
    if role in PLATFORM_ROLES:
        raise ValueError(f"{role!r} is a connection kind, not a DataAccess mode")
    if role not in _DSN_ENV:
        raise ValueError(f"unknown role {role!r}")
    return "legacy" if legacy_requested() else role
