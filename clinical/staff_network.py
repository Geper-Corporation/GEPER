"""
clinical/staff_network.py
─────────────────────────
HOSPITAL NETWORK ONLY: the staff side of the tenant API answers only callers whose address is on their organisation's own network.

THE RULE, in one place (every caller below asks `decide`):
  * an organisation's Administrator keeps the list of networks its staff may work from (`staff_network_ranges`, migration 0051,
    `/admin/network-ranges`). When the list is NOT empty it is the whole answer: an address inside one of its ranges is allowed,
    every other address is refused with 403 `outside_hospital_network`;
  * when the list is EMPTY (a fresh organisation) the deployment's SETUP NETWORKS (`CLINICAL_STAFF_SETUP_NETWORKS`) stand in for it,
    so the first Administrator can activate, sign in and add the hospital's ranges from the place the installer named. They stop
    counting for an organisation the moment its own list has one range;
  * an empty list and no setup networks: nobody is allowed, with 403 `hospital_network_not_configured` (deny by default; the
    message says an administrator must finish network setup).
The caller's address is `auth_endpoints._client_ip`: the socket peer, or the forwarded client ONLY when the peer is one of the
configured `CLINICAL_TRUSTED_PROXIES`. `X-Forwarded-For` from anybody else is never read, so a caller cannot choose the address the
gate judges. An address that is not an IP (a unix socket, a test client) is inside no network.

WHERE IT IS ENFORCED (no middleware; AUTH-11 pins `app.user_middleware == []`):
  * every authenticated STAFF route, `/auth/me` and `/auth/me/roles` included: `endpoints._get_session_password_change_allowed`, the
    one dependency every staff session passes through;
  * the staff sign-in routes (login, first enrolment, activation, password-reset completion), BEFORE any credential is looked at:
    an address that is inside no organisation's list and not in the setup networks is refused, so an outsider learns nothing about
    passwords (`auth_endpoints._require_known_staff_network`);
  * after the credentials were proven and the organisation is known, and BEFORE a session is minted: that organisation's own list
    (`DataAccess._refuse_outside_staff_network`, armed for the request by `login_gate`).
The patient portal, the platform plane and the probes are not touched.

THE PIN. `STAFF_NETWORK_GATE_ENFORCED` is a module constant that NO environment variable reads, in the manner of
`password_policy.PASSWORD_POLICY_ENFORCED` and the mandatory staff second factor in `data_access`: production always enforces. The clinical test
suite pins it off per test (its TestClient's peer is the string "testclient", which is no address) and the tests of this feature
turn it back on with the `staff_network_gate` marker. There is deliberately no deployment switch to turn the gate off; a developer
running the API on a laptop sets `CLINICAL_STAFF_SETUP_NETWORKS=127.0.0.1/32` instead.

The module imports nothing from the rest of `clinical` except `trusted_proxies` (pure), so `app.py` can validate the configuration
at import, before anything else.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import ipaddress
import os
from typing import Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

from clinical import trusted_proxies

#: Production default ON. Not read from the environment, ever (see the module docstring).
STAFF_NETWORK_GATE_ENFORCED = True

SETUP_NETWORKS_ENV = "CLINICAL_STAFF_SETUP_NETWORKS"

OUTSIDE = "outside_hospital_network"
NOT_CONFIGURED = "hospital_network_not_configured"
#: the Administrator routes' own refusals (400 / 409 bodies `{"detail": message, "code": code}`)
INVALID_RANGE = "invalid_network_range"
DUPLICATE_RANGE = "network_range_exists"
LOCKOUT = "network_range_lockout"
LABEL_INVALID = "invalid_network_label"

MESSAGES = {
    OUTSIDE: "This is only available on the hospital network.",
    NOT_CONFIGURED: (
        "This is only available on the hospital network, and the hospital network has not been set up yet. "
        "An administrator must finish network setup."
    ),
    INVALID_RANGE: "That is not a network range this service accepts.",
    DUPLICATE_RANGE: "That network range is already on the list.",
    LOCKOUT: "This change would leave your own current address outside the hospital network, so it was not made.",
    LABEL_INVALID: "The label must be between 1 and 200 characters.",
}

LABEL_MAX = 200

Network = ipaddress._BaseNetwork  # type: ignore[attr-defined]  (IPv4Network | IPv6Network)


class StaffNetworkConfigError(ValueError):
    """`CLINICAL_STAFF_SETUP_NETWORKS` is invalid. The message names the setting and the entry, never anything else."""


def gate_enforced() -> bool:
    return bool(STAFF_NETWORK_GATE_ENFORCED)


def refusal_body(code: str) -> dict:
    return {"detail": MESSAGES[code], "code": code}


# ── validation (the same acceptance rule as CLINICAL_TRUSTED_PROXIES) ───────────────────────────────────────────────────────────────


def entry_problem(entry: str) -> str:
    """Why one network entry is refused, or '' when it is acceptable. The ACCEPTANCE rule is `trusted_proxies.entry_problem`'s (a
    malformed entry, a wildcard, a /0 and the unspecified address are refused); only the sentence is about networks, not proxies."""
    why = trusted_proxies.entry_problem(entry)
    if not why:
        return ""
    if "*" in entry or "/0" in why:
        return "a wildcard or a /0 network admits every address, so the hospital-network restriction would mean nothing"
    if "unspecified" in why:
        return "the unspecified address is not a network a hospital can have"
    return "not an IP address or CIDR network (e.g. 10.20.0.0/16, 192.0.2.10, 2001:db8::/48)"


def problems(raw: str) -> List[str]:
    found: List[str] = []
    for part in (raw or "").split(","):
        entry = part.strip()
        if not entry:
            continue
        why = entry_problem(entry)
        if why:
            found.append(f"{trusted_proxies._echo(entry)}: {why}")
    return found


def configuration_problems(environ: Optional[Mapping[str, str]] = None) -> List[str]:
    env = os.environ if environ is None else environ
    return [f"{SETUP_NETWORKS_ENV} {p}" for p in problems(env.get(SETUP_NETWORKS_ENV, ""))]


def require_valid_configuration(environ: Optional[Mapping[str, str]] = None) -> None:
    found = configuration_problems(environ)
    if found:
        raise StaffNetworkConfigError(
            "Refusing to start: the hospital-network setup configuration is invalid (docs/HOSPITAL_NETWORK.md). "
            + "; ".join(found)
            + ". Fix the value, or unset it once every organisation has its own network ranges."
        )


def normalise_range(raw: object) -> str:
    """The canonical text of an Administrator's range (`10.20.0.0/16`; a bare address becomes a /32 or /128), or ValueError carrying
    `INVALID_RANGE`. Host bits are cleared (`10.20.1.7/16` is stored as `10.20.0.0/16`), which the response shows."""
    if not isinstance(raw, str):
        raise ValueError(INVALID_RANGE)
    entry = raw.strip()
    if not entry or len(entry) > 64 or entry_problem(entry):
        raise ValueError(INVALID_RANGE)
    return str(ipaddress.ip_network(entry, strict=False))


# ── the decision ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────


@functools.lru_cache(maxsize=16)
def _parse(raw: str) -> Tuple[Network, ...]:
    networks = []
    for part in (raw or "").split(","):
        entry = part.strip()
        if entry and not entry_problem(entry):
            networks.append(ipaddress.ip_network(entry, strict=False))
    return tuple(networks)


def setup_networks() -> Tuple[Network, ...]:
    """The setup networks of this process (read at call time; an invalid entry is dropped here and refused at start by `app.py`)."""
    return _parse(os.environ.get(SETUP_NETWORKS_ENV, ""))


def _address(value: Optional[str]):
    if not value:
        return None
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def address_in(address: Optional[str], networks: Iterable[object]) -> bool:
    ip = _address(address)
    if ip is None:
        return False
    for network in networks:
        if not isinstance(network, ipaddress._BaseNetwork):  # type: ignore[attr-defined]
            try:
                network = ipaddress.ip_network(str(network), strict=False)
            except ValueError:
                continue
        if ip.version == network.version and ip in network:
            return True
    return False


def decide(address: Optional[str], org_ranges: Sequence[str]) -> Optional[str]:
    """None when `address` may use the staff side of the organisation whose ACTIVE ranges are `org_ranges`; otherwise the refusal code."""
    if org_ranges:
        return None if address_in(address, org_ranges) else OUTSIDE
    setup = setup_networks()
    if not setup:
        return NOT_CONFIGURED
    return None if address_in(address, setup) else OUTSIDE


def precheck(address: Optional[str], known: bool, any_configured: bool) -> Optional[str]:
    """The sign-in pre-check, BEFORE any credential: allowed when the address is in some organisation's list (`known`) or in the setup
    networks. Refused otherwise: `hospital_network_not_configured` only when this installation has no network at all (no organisation
    has a range and there are no setup networks), else `outside_hospital_network`."""
    if known or address_in(address, setup_networks()):
        return None
    if not any_configured and not setup_networks():
        return NOT_CONFIGURED
    return OUTSIDE


# ── arming the post-authentication check for one request ─────────────────────────────────────────────────────────────────────────

_UNARMED = object()
_login_gate: contextvars.ContextVar = contextvars.ContextVar("clinical_staff_network_login_gate", default=_UNARMED)


@contextlib.contextmanager
def login_gate(address: Optional[str]) -> Iterator[None]:
    """Within this block a staff session the data layer is about to open is first checked against its organisation's own ranges,
    for `address`. Used by the sign-in handlers around their one data-layer call (same thread, so the ContextVar is seen). A no-op
    while the pin is off. Code that never enters the block (the CLIs, the signing workflow, the fixtures) is not gated."""
    if not gate_enforced():
        yield
        return
    token = _login_gate.set(address)
    try:
        yield
    finally:
        _login_gate.reset(token)


def armed() -> bool:
    return _login_gate.get() is not _UNARMED


def gated_address() -> Optional[str]:
    value = _login_gate.get()
    return None if value is _UNARMED else value
