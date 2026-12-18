"""
WHERE THE PATIENT'S DATA IS ALLOWED TO SIT.

The ABDM Health Data Management Policy requires health data to be held in India, and what decides that in practice is a
handful of environment variables. A deploy that names the wrong region is not a visible failure: everything works, and
the data is simply in the wrong country. This module turns that into a service that does not come up, in the same shape
as the other start-up refusals `clinical/app.py` performs at import (`artifact_store.require_no_endpoint_override`,
`key_custody.require_valid_configuration`, `kms.require_valid_configuration`).

WHAT THIS IS NOT. It reads CONFIGURATION. It cannot see where a vendor really keeps anything, it makes no network call,
and it proves nothing about a provider's own storage. For the SMS gateway -- an arbitrary URL the operator chooses, to
which a patient's number and their one-time code are sent -- it therefore asks the operator to DECLARE the region
rather than pretending to check it. The declaration is a record someone can be held to, which is what a
records-of-processing audit needs; it is not a verification, and the refusal says so in those words.

NOTHING CONFIGURED: NOTHING TO REFUSE. Local development and the test harness set none of this, and a guard that
invented a problem there would simply be switched off.
"""

import os
from typing import Mapping, Optional

# ap-south-1 is Mumbai, ap-south-2 Hyderabad. Both are in India; no other AWS region is.
INDIAN_REGIONS = frozenset({"ap-south-1", "ap-south-2"})

# Every variable that names the region a store, a key or a backup lives in. A name absent from the environment says
# nothing and is skipped; a name present and wrong is the mistake this module exists to catch.
REGION_ENV = (
    "AWS_DEFAULT_REGION",
    "AWS_REGION",
    "CLINICAL_ARTIFACT_S3_REGION",
    "CLINICAL_KMS_REGION",
)

GATEWAY_ENV = ("CLINICAL_SMS_GATEWAY_URL", "CLINICAL_SMS_GATEWAY_USER", "CLINICAL_SMS_GATEWAY_PASSWORD")
GATEWAY_REGION_ENV = "CLINICAL_SMS_GATEWAY_DATA_REGION"


class DataResidencyRefused(RuntimeError):
    """The configuration would put patient data outside India, or does not say where it puts it."""


def _value(env: Mapping[str, str], name: str) -> str:
    return (env.get(name) or "").strip()


def residency_problem(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """None when the configuration keeps patient data in India as far as configuration can say; otherwise why not, in one
    sentence naming the variable and its value. Safe to call from a readiness probe: it touches nothing."""
    env = os.environ if env is None else env

    for name in REGION_ENV:
        region = _value(env, name).lower()
        if region and region not in INDIAN_REGIONS:
            return (
                f"{name} is {region!r}, which is outside India. Health data under the ABDM Health Data Management "
                f"Policy is held in India: use ap-south-1 (Mumbai) or ap-south-2 (Hyderabad)."
            )

    # The gateway is guarded exactly when it would be used, which is the condition `sms_gateway.enabled()` applies.
    if all(_value(env, name) for name in GATEWAY_ENV):
        declared = _value(env, GATEWAY_REGION_ENV).lower()
        if not declared:
            return (
                f"An SMS gateway is configured but {GATEWAY_REGION_ENV} does not say where it keeps the messages. A "
                f"patient's mobile number and their one-time code are sent to it. Declare the region: set it to "
                f"'india' for a gateway that stores them in India. This is a declaration by the operator, not a "
                f"verification -- nothing here can check a vendor's own storage."
            )
        if declared != "india":
            return (
                f"{GATEWAY_REGION_ENV} is {declared!r}: the SMS gateway is declared to keep a patient's number and "
                f"one-time code outside India. Use a gateway that stores them in India and declare 'india'."
            )
    return None


def require_india(env: Optional[Mapping[str, str]] = None) -> None:
    """START-UP refusal (`clinical/app.py` calls it at import). Raises rather than letting the service come up in the
    wrong country, because a wrong region is otherwise invisible: everything works and the data is simply elsewhere."""
    problem = residency_problem(env)
    if problem:
        raise DataResidencyRefused(problem)
