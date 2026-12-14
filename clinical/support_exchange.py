"""
clinical/support_exchange.py
────────────────────────────
TICKETS FOR HOSPITALS WITHOUT A LIVE LINK TO GEPER (migration 0049, `platform_support_import`). No database access here; the callers are
DataAccess (the hospital side) and PlatformAccess (GEPER's side).

THE ROUTE. A hospital that runs GEPER on its own servers sets `CLINICAL_SUPPORT_TICKETS=offline`. Its Administrator raises the ticket there as
usual, then downloads it as a SIGNED FILE ("Export for GEPER") and emails it to support@geper.in. GEPER support imports the file into the
support console, which checks the signature and creates the ticket (or adds the hospital's newer replies to it). GEPER's answer goes back
the same way: the console downloads a signed reply file, GEPER emails it to the hospital, and the Administrator imports it. Nothing in a
file is patient data beyond what the Administrator typed into the ticket (the same warning applies); attachments are never included.

THE OPTIONAL LINK (`CLINICAL_SUPPORT_TICKETS=link`). For a hospital that has approved ONE outbound connection, to GEPER's support address
only (`CLINICAL_SUPPORT_LINK_URL`, https), the Administrator's "Sync with GEPER" sends the same signed files there and fetches the signed
replies. GEPER's side accepts a hospital only if it is listed in `CLINICAL_SUPPORT_LINK_ORGS`; a delivered file waits in the support
console's inbox until an operator imports it (every write on GEPER's side is an operator's act).

THE SIGNATURE. HMAC-SHA256 over the canonical JSON of the file without its `signature`. Each hospital has its own key, derived from GEPER's
master key (`CLINICAL_SUPPORT_EXCHANGE_MASTER_KEY_FILE`, GEPER's servers only) and the hospital's id, so a key leaked at one hospital signs
for that hospital only. `python -m clinical.support_exchange hospital-key ORG_ID` prints a hospital's key for its installer, who puts it in
that hospital's `CLINICAL_SUPPORT_EXCHANGE_KEY_FILE`. A file signed for another hospital, edited, older than its ticket's state, or larger
than the limits is refused, with a code and never with the file's content.
"""

from __future__ import annotations

import base64
import datetime as _dt
import hashlib
import hmac
import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Dict, List, Mapping, Optional

from clinical import secret_files

FORMAT = "geper-support-exchange/1"
TO_GEPER = "to_geper"
TO_HOSPITAL = "to_hospital"
REPLY_REQUEST = "reply_request"
DIRECTIONS = (TO_GEPER, TO_HOSPITAL, REPLY_REQUEST)

MASTER_KEY_ENV = "CLINICAL_SUPPORT_EXCHANGE_MASTER_KEY"
HOSPITAL_KEY_ENV = "CLINICAL_SUPPORT_EXCHANGE_KEY"
LINK_URL_ENV = "CLINICAL_SUPPORT_LINK_URL"
LINK_ORGS_ENV = "CLINICAL_SUPPORT_LINK_ORGS"
LINK_INBOX_ENV = "CLINICAL_SUPPORT_LINK_INBOX"
DEFAULT_LINK_INBOX = "/var/lib/clinical/support-link"
OFF = "off"

MAX_FILE_BYTES = 512 * 1024
MAX_MESSAGES = 500
LINK_TIMEOUT_SECONDS = 15
LINK_MAX_AGE_SECONDS = 300

# refusal codes (clinical/support_tickets.py holds the hospital-side messages; clinical/platform_access.py the console's)
INVALID_FILE = "invalid_support_file"
BAD_SIGNATURE = "support_file_signature_invalid"
WRONG_HOSPITAL = "support_file_wrong_hospital"
WRONG_DIRECTION = "support_file_wrong_direction"
NOT_SET_UP = "support_exchange_not_set_up"
LINK_UNAVAILABLE = "support_link_unavailable"

_KEY_CONTEXT = FORMAT + ":"
_TICKET_FIELDS = ("ticket_id", "subject", "category", "priority", "description", "status", "created_by_name", "created_at", "status_changed_at")
_MESSAGE_FIELDS = ("message_id", "kind", "body", "from_status", "to_status", "author_name", "created_at")


class SupportExchangeError(ValueError):
    """A file or a link exchange was refused. `code` is one of the codes above; the message never carries the file's content."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# ── keys ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────


def _read_key(name: str, environ: Optional[Mapping[str, str]]) -> Optional[bytes]:
    env = os.environ if environ is None else environ
    try:
        value = secret_files.read(name, env)
    except secret_files.SecretFileError:
        return None
    if value is None or value.strip().lower() == OFF or len(value.strip()) < 32:
        return None
    return value.strip().encode("utf-8")


def derive_hospital_key(master: bytes, org_id: Any) -> bytes:
    """One hospital's key: HMAC(master, FORMAT + ':' + org id), hex. Deterministic, so GEPER never stores per-hospital keys."""
    org = str(uuid.UUID(str(org_id)))
    return hmac.new(master, (_KEY_CONTEXT + org).encode("utf-8"), hashlib.sha256).hexdigest().encode("ascii")


def hospital_key(environ: Optional[Mapping[str, str]] = None) -> Optional[bytes]:
    """The hospital's own key (`CLINICAL_SUPPORT_EXCHANGE_KEY_FILE`), or None when it is not set up."""
    return _read_key(HOSPITAL_KEY_ENV, environ)


def geper_key_for(org_id: Any, environ: Optional[Mapping[str, str]] = None) -> Optional[bytes]:
    """On GEPER's servers: the key of one hospital, derived from the master key, or None when the master key is not set up."""
    master = _read_key(MASTER_KEY_ENV, environ)
    return derive_hospital_key(master, org_id) if master else None


# ── signing ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────


def _canonical(payload: Mapping[str, Any]) -> bytes:
    body = {k: v for k, v in payload.items() if k != "signature"}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")


def sign(payload: Dict[str, Any], key: bytes) -> Dict[str, Any]:
    signed = dict(payload)
    signed["signature"] = hmac.new(key, _canonical(signed), hashlib.sha256).hexdigest()
    return signed


def _iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, _dt.datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=_dt.timezone.utc)
        return value.astimezone(_dt.timezone.utc).isoformat()
    return str(value)


def _now_iso(now: Optional[_dt.datetime] = None) -> str:
    return _iso(now or _dt.datetime.now(_dt.timezone.utc)) or ""


def _message(m: Mapping[str, Any]) -> Dict[str, Any]:
    return {k: (_iso(m.get(k)) if k == "created_at" else (str(m.get(k)) if m.get(k) is not None else None)) for k in _MESSAGE_FIELDS}


def ticket_file(org_id: Any, organisation_name: Optional[str], ticket: Mapping[str, Any], key: bytes) -> Dict[str, Any]:
    """The hospital's export: the ticket and the hospital's own messages (never GEPER's, never the attachment), signed."""
    t = {k: (_iso(ticket.get(k)) if k.endswith("_at") else (str(ticket.get(k)) if ticket.get(k) is not None else None)) for k in _TICKET_FIELDS}
    messages = [_message(m) for m in ticket.get("messages") or [] if m.get("author_kind") == "hospital"]
    return sign(
        {
            "format": FORMAT,
            "direction": TO_GEPER,
            "org_id": str(org_id),
            "organisation_name": organisation_name,
            "issued_at": _now_iso(),
            "ticket": t,
            "messages": messages[-MAX_MESSAGES:],
        },
        key,
    )


def reply_file(ticket: Mapping[str, Any], key: bytes) -> Dict[str, Any]:
    """GEPER's answer: GEPER's messages on the ticket and its current status, signed with that hospital's key."""
    messages = [_message(m) for m in ticket.get("messages") or [] if m.get("author_kind") == "geper"]
    return sign(
        {
            "format": FORMAT,
            "direction": TO_HOSPITAL,
            "org_id": str(ticket["org_id"]),
            "issued_at": _now_iso(),
            "ticket": {
                "ticket_id": str(ticket["ticket_id"]),
                "status": ticket["status"],
                "status_changed_at": _iso(ticket["status_changed_at"]),
                "assigned_name": ticket.get("assigned_name"),
            },
            "messages": messages[-MAX_MESSAGES:],
        },
        key,
    )


def encode(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=False).encode("utf-8")


def file_name(payload: Mapping[str, Any]) -> str:
    ref = str(payload.get("ticket", {}).get("ticket_id", ""))[:8].upper()
    kind = "ticket" if payload.get("direction") == TO_GEPER else "reply"
    return f"geper-support-{kind}-{ref}.json"


# ── reading ──────────────────────────────────────────────────────────────────────────────────────────────────────────────────────────


def parse(raw: Any) -> Dict[str, Any]:
    """The file as a dict (bytes, text, base64 text or an already-decoded dict), checked for shape only; refused with INVALID_FILE."""
    if isinstance(raw, Mapping):
        data: Any = dict(raw)
    else:
        if isinstance(raw, str):
            raw = raw.strip()
            if raw and not raw.startswith("{"):
                try:
                    raw = base64.b64decode(raw, validate=True)
                except ValueError:
                    raise SupportExchangeError(INVALID_FILE) from None
            raw = raw.encode("utf-8") if isinstance(raw, str) else raw
        if not isinstance(raw, (bytes, bytearray)) or not raw or len(raw) > MAX_FILE_BYTES:
            raise SupportExchangeError(INVALID_FILE)
        try:
            data = json.loads(bytes(raw).decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise SupportExchangeError(INVALID_FILE) from None
    if (
        not isinstance(data, dict)
        or data.get("format") != FORMAT
        or data.get("direction") not in DIRECTIONS
        or not isinstance(data.get("signature"), str)
        or not isinstance(data.get("ticket", {}), dict)
        or not isinstance(data.get("messages", []), list)
        or len(data.get("messages", [])) > MAX_MESSAGES
    ):
        raise SupportExchangeError(INVALID_FILE)
    try:
        data["org_id"] = str(uuid.UUID(str(data.get("org_id"))))
    except ValueError:
        raise SupportExchangeError(INVALID_FILE) from None
    if len(_canonical(data)) > MAX_FILE_BYTES:
        raise SupportExchangeError(INVALID_FILE)
    return data


def verify(data: Mapping[str, Any], key: Optional[bytes], direction: str) -> None:
    """Refuse a file that is not set up for, not signed by this key, or not travelling in `direction`."""
    if key is None:
        raise SupportExchangeError(NOT_SET_UP)
    expected = hmac.new(key, _canonical(data), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, str(data.get("signature", ""))):
        raise SupportExchangeError(BAD_SIGNATURE)
    if data.get("direction") != direction:
        raise SupportExchangeError(WRONG_DIRECTION)


_STATUSES = ("open", "in_progress", "waiting_on_hospital", "resolved", "closed")


def _when(value: Any) -> str:
    try:
        parsed = _dt.datetime.fromisoformat(str(value))
    except ValueError:
        raise SupportExchangeError(INVALID_FILE) from None
    if parsed.tzinfo is None:
        raise SupportExchangeError(INVALID_FILE)
    return parsed.isoformat()


def checked_messages(data: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """The file's messages, each checked against the table's own rules (so a bad file is a refusal, never a database error)."""
    found = []
    for m in data.get("messages") or []:
        if not isinstance(m, dict):
            raise SupportExchangeError(INVALID_FILE)
        try:
            message_id = str(uuid.UUID(str(m.get("message_id"))))
        except ValueError:
            raise SupportExchangeError(INVALID_FILE) from None
        kind = m.get("kind")
        body, before, after = m.get("body"), m.get("from_status"), m.get("to_status")
        if kind == "reply":
            if not isinstance(body, str) or not body.strip() or len(body) > 10000 or before is not None or after is not None:
                raise SupportExchangeError(INVALID_FILE)
        elif kind == "status_change":
            if body is not None or before not in _STATUSES or after not in _STATUSES or before == after:
                raise SupportExchangeError(INVALID_FILE)
        else:
            raise SupportExchangeError(INVALID_FILE)
        name = m.get("author_name")
        if name is not None and (not isinstance(name, str) or len(name) > 200):
            raise SupportExchangeError(INVALID_FILE)
        found.append(
            {"message_id": message_id, "kind": kind, "body": body, "from_status": before, "to_status": after, "author_name": name,
             "created_at": _when(m.get("created_at"))}
        )
    return found


def checked_status(data: Mapping[str, Any]) -> tuple:
    """(status, status_changed_at) of the file's ticket, checked."""
    t = data.get("ticket") or {}
    if t.get("status") not in _STATUSES:
        raise SupportExchangeError(INVALID_FILE)
    return t["status"], _when(t.get("status_changed_at"))


def import_rows(data: Mapping[str, Any]) -> tuple:
    """(ticket JSON, messages JSON) for `platform_support_import` from a checked hospital file, every value a plain string or None."""
    t = data.get("ticket") or {}
    ticket = {k: (str(t.get(k)) if t.get(k) is not None else None) for k in _TICKET_FIELDS}
    ticket["org_id"] = data["org_id"]
    if not ticket.get("ticket_id") or not ticket.get("created_at"):
        raise SupportExchangeError(INVALID_FILE)
    try:
        ticket["ticket_id"] = str(uuid.UUID(str(ticket["ticket_id"])))
    except ValueError:
        raise SupportExchangeError(INVALID_FILE) from None
    ticket["status"], ticket["status_changed_at"] = checked_status(data)
    ticket["created_at"] = _when(ticket["created_at"])
    for field, limit in (("subject", 200), ("description", 10000)):
        if not ticket.get(field) or not ticket[field].strip() or len(ticket[field]) > limit:
            raise SupportExchangeError(INVALID_FILE)
    if ticket.get("category") not in ("sign_in_or_access", "reports", "lab_or_samples", "analysis", "integration", "performance", "other"):
        raise SupportExchangeError(INVALID_FILE)
    if ticket.get("priority") not in ("low", "normal", "high", "urgent"):
        raise SupportExchangeError(INVALID_FILE)
    if ticket.get("created_by_name") is not None and len(ticket["created_by_name"]) > 200:
        raise SupportExchangeError(INVALID_FILE)
    return ticket, checked_messages(data)


# ── the optional link ────────────────────────────────────────────────────────────────────────────────────────────────────────────────


def link_url(environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    env = os.environ if environ is None else environ
    raw = (env.get(LINK_URL_ENV) or "").strip().rstrip("/")
    parts = urllib.parse.urlsplit(raw) if raw else None
    if not parts or parts.scheme != "https" or not parts.hostname or parts.username or parts.password or parts.query or parts.fragment:
        return None
    return raw


def linked_orgs(environ: Optional[Mapping[str, str]] = None) -> frozenset:
    """GEPER's side: the hospitals allowed to use the live link (`CLINICAL_SUPPORT_LINK_ORGS`, comma-separated ids)."""
    env = os.environ if environ is None else environ
    found = set()
    for part in (env.get(LINK_ORGS_ENV) or "").split(","):
        try:
            found.add(str(uuid.UUID(part.strip())))
        except ValueError:
            continue
    return frozenset(found)


def link_inbox(environ: Optional[Mapping[str, str]] = None) -> str:
    env = os.environ if environ is None else environ
    return (env.get(LINK_INBOX_ENV) or "").strip() or DEFAULT_LINK_INBOX


def reply_request(org_id: Any, key: bytes) -> Dict[str, Any]:
    """The hospital's signed request for its waiting replies (fresh: GEPER refuses one older than LINK_MAX_AGE_SECONDS)."""
    return sign({"format": FORMAT, "direction": REPLY_REQUEST, "org_id": str(org_id), "issued_at": _now_iso(), "ticket": {}, "messages": []}, key)


def fresh(data: Mapping[str, Any], now: Optional[_dt.datetime] = None) -> bool:
    try:
        issued = _dt.datetime.fromisoformat(str(data.get("issued_at")))
    except ValueError:
        return False
    if issued.tzinfo is None:
        return False
    current = now or _dt.datetime.now(_dt.timezone.utc)
    return abs((current - issued).total_seconds()) <= LINK_MAX_AGE_SECONDS


def post_json(url: str, payload: Mapping[str, Any], opener: Any = None) -> Any:
    """POST one signed file to GEPER over https; the parsed answer. Any failure is LINK_UNAVAILABLE (the hospital falls back to email)."""
    request = urllib.request.Request(url, data=encode(payload), method="POST", headers={"Content-Type": "application/json"})
    try:
        if opener is not None:
            response = opener(request, timeout=LINK_TIMEOUT_SECONDS)
        else:
            response = urllib.request.urlopen(request, timeout=LINK_TIMEOUT_SECONDS, context=ssl.create_default_context())  # noqa: S310
        with response:
            body = response.read(MAX_FILE_BYTES * 8 + 1)
        if len(body) > MAX_FILE_BYTES * 8:
            raise SupportExchangeError(LINK_UNAVAILABLE)
        return json.loads(body.decode("utf-8")) if body else None
    except SupportExchangeError:
        raise
    except (urllib.error.URLError, OSError, ValueError):
        raise SupportExchangeError(LINK_UNAVAILABLE) from None


# ── the link's inbox on GEPER's servers ──────────────────────────────────────────────────────────────────────────────────────────────


def _safe_dir(base: str, *parts: str) -> str:
    path = os.path.join(base, *parts)
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


def inbox_save(data: Mapping[str, Any], environ: Optional[Mapping[str, str]] = None) -> str:
    """Keep a delivered, already-verified hospital file for an operator to import. One file per ticket: a newer delivery replaces it."""
    ticket_id = str(uuid.UUID(str((data.get("ticket") or {}).get("ticket_id"))))
    folder = _safe_dir(link_inbox(environ), "inbox")
    path = os.path.join(folder, f"{data['org_id']}_{ticket_id}.json")
    temp = path + ".part"
    with open(temp, "wb") as handle:
        handle.write(encode(data))
    os.replace(temp, path)
    return os.path.basename(path)


def inbox_list(environ: Optional[Mapping[str, str]] = None) -> List[Dict[str, Any]]:
    folder = os.path.join(link_inbox(environ), "inbox")
    if not os.path.isdir(folder):
        return []
    found = []
    for name in sorted(os.listdir(folder)):
        if not name.endswith(".json"):
            continue
        path = os.path.join(folder, name)
        try:
            with open(path, "rb") as handle:
                data = parse(handle.read(MAX_FILE_BYTES + 1))
        except (OSError, SupportExchangeError):
            continue
        found.append({"name": name, "path": path, "data": data})
    return found


def _move(path: str, folder: str, environ: Optional[Mapping[str, str]]) -> None:
    target = _safe_dir(link_inbox(environ), folder)
    try:
        os.replace(path, os.path.join(target, os.path.basename(path)))
    except OSError:
        pass


def inbox_done(path: str, environ: Optional[Mapping[str, str]] = None) -> None:
    """An imported file leaves the inbox (kept under `imported/` until the next delivery of the same ticket replaces it there)."""
    _move(path, "imported", environ)


def inbox_set_aside(path: str, environ: Optional[Mapping[str, str]] = None) -> None:
    """A refused file leaves the inbox, so one bad file does not block the rest; it is kept under `refused/` for a person to look at."""
    _move(path, "refused", environ)


def outbox_save(payload: Mapping[str, Any], environ: Optional[Mapping[str, str]] = None) -> None:
    """Keep GEPER's latest signed reply file for a linked hospital to fetch (one per ticket)."""
    ticket_id = str(uuid.UUID(str(payload["ticket"]["ticket_id"])))
    folder = _safe_dir(link_inbox(environ), "outbox", str(uuid.UUID(str(payload["org_id"]))))
    path = os.path.join(folder, f"{ticket_id}.json")
    temp = path + ".part"
    with open(temp, "wb") as handle:
        handle.write(encode(payload))
    os.replace(temp, path)


def outbox_for(org_id: Any, environ: Optional[Mapping[str, str]] = None) -> List[Dict[str, Any]]:
    folder = os.path.join(link_inbox(environ), "outbox", str(uuid.UUID(str(org_id))))
    if not os.path.isdir(folder):
        return []
    found = []
    for name in sorted(os.listdir(folder)):
        if name.endswith(".json"):
            try:
                with open(os.path.join(folder, name), "rb") as handle:
                    found.append(parse(handle.read(MAX_FILE_BYTES + 1)))
            except (OSError, SupportExchangeError):
                continue
    return found


def deployment_check(environ: Optional[Mapping[str, str]] = None) -> int:
    """GEPER's side, after a deploy (scripts/aws_smoke_test.py): is the master key set up and is the link inbox writable? Never prints a key.

    Exit 0 both fine; 2 the key is `off` or not set (file exchange refused, nothing else affected); 1 a broken key setting or an inbox
    that cannot be written."""
    env = os.environ if environ is None else environ
    code = 0
    try:
        raw = secret_files.read(MASTER_KEY_ENV, env)
    except secret_files.SecretFileError:
        print(f"FAIL {MASTER_KEY_ENV}_FILE is set but cannot be read")
        raw, code = None, 1
    if code == 0:
        if _read_key(MASTER_KEY_ENV, env) is not None:
            print("PASS the support signing key is set up")
        elif raw is not None and raw.strip().lower() != OFF:
            print("FAIL the support signing key is shorter than 32 characters")
            code = 1
        else:
            print("OFF  the support signing key is not set up: hospitals' ticket files cannot be imported or answered")
            code = 2
    folder = link_inbox(env)
    try:
        inbox = _safe_dir(folder, "inbox")
        probe = os.path.join(inbox, f".write-check-{uuid.uuid4().hex}")
        with open(probe, "wb") as handle:
            handle.write(b"ok")
        os.remove(probe)
        print(f"PASS the support inbox {folder} is writable")
    except OSError:
        print(f"FAIL the support inbox {folder} cannot be written (mount a writable volume there)")
        code = 1
    return code


def main(argv: Optional[List[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["check"]:
        return deployment_check()
    if len(args) != 2 or args[0] != "hospital-key":
        print("usage: python -m clinical.support_exchange hospital-key ORG_ID | check", file=sys.stderr)
        return 2
    master = _read_key(MASTER_KEY_ENV, None)
    if master is None:
        print(f"{MASTER_KEY_ENV}_FILE is not set up (at least 32 characters)", file=sys.stderr)
        return 1
    try:
        print(derive_hospital_key(master, args[1]).decode("ascii"))
    except ValueError:
        print("ORG_ID is not a hospital id", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
