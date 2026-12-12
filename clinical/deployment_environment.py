"""
clinical/deployment_environment.py
──────────────────────────────────
Which environment this service runs in, and whether synthetic data may ever be approved or shown to a patient.

PRODUCTION IS THE DEFAULT. With `CLINICAL_DEPLOYMENT_ENVIRONMENT` unset the service behaves as production.

Synthetic data is eligible only when THREE independent things are all true, and no one of them is enough:

  1. the environment is `development` or `test`;
  2. `CLINICAL_PATIENT_REPORT_ALLOW_SYNTHETIC_DATA=1`;
  3. the DATABASE itself is marked as non-production, which only its owner or a superuser can do:

         ALTER DATABASE <name> SET clinical.data_environment = 'non_production';

The switch outside development or test REFUSES TO START the service. A marked database behind a production or staging
service, or the switch against an unmarked database, is NOT READY, and the report operations refuse as well.
"""

from __future__ import annotations

import os
from typing import Optional

ENVIRONMENT_ENV = "CLINICAL_DEPLOYMENT_ENVIRONMENT"
SYNTHETIC_SWITCH_ENV = "CLINICAL_PATIENT_REPORT_ALLOW_SYNTHETIC_DATA"

ENVIRONMENTS = ("production", "staging", "development", "test")
NON_PRODUCTION = ("development", "test")

MARKER_SETTING = "clinical.data_environment=non_production"

# Read from the catalogue, not with current_setting(): any session can SET a custom setting for itself, but only the database's
# owner or a superuser can write it here. The one parameter is MARKER_SETTING.
MARKER_SQL = (
    "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_db_role_setting s JOIN pg_catalog.pg_database d ON d.oid = s.setdatabase "
    "WHERE d.datname = current_database() AND s.setrole = 0 AND %s = ANY (s.setconfig))"
)


def environment() -> str:
    return os.environ.get(ENVIRONMENT_ENV, "").strip().lower() or "production"


def configuration_problem() -> Optional[str]:
    """Pure configuration: an unknown environment name, or the synthetic-data switch where it must not exist."""
    name = environment()
    if name not in ENVIRONMENTS:
        return f"{ENVIRONMENT_ENV} must be one of {', '.join(ENVIRONMENTS)}."
    switch = os.environ.get(SYNTHETIC_SWITCH_ENV, "").strip()
    if not switch:
        return None
    if switch != "1":
        return f"{SYNTHETIC_SWITCH_ENV} is either unset or 1."
    if name not in NON_PRODUCTION:
        return (
            f"{SYNTHETIC_SWITCH_ENV} is set in a {name} environment. Synthetic data can never be approved or released there: "
            f"unset it ({ENVIRONMENT_ENV} is {name}, or unset, which means production)."
        )
    return None


def require_valid_configuration() -> None:
    problem = configuration_problem()
    if problem:
        raise RuntimeError(problem)


def _switch_is_on() -> bool:
    return configuration_problem() is None and os.environ.get(SYNTHETIC_SWITCH_ENV, "").strip() == "1"


def database_problem(marked_non_production: bool) -> Optional[str]:
    """What is wrong with this environment and this database together, or None."""
    problem = configuration_problem()
    if problem:
        return problem
    if marked_non_production and environment() not in NON_PRODUCTION:
        return f"This database is marked as non-production and cannot serve a {environment()} environment."
    if _switch_is_on() and not marked_non_production:
        return f"{SYNTHETIC_SWITCH_ENV} is set but the database is not marked as non-production."
    return None


def synthetic_data_allowed(marked_non_production: bool) -> bool:
    return marked_non_production and _switch_is_on()
