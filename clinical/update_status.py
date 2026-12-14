"""
The offline update status an Administrator sees on the admin version page (`GET /admin/system/update-status`).

WHAT THIS READS. `shared/update_package.py status` writes `status.json` in the hospital's update folder each time
it runs (docs/OFFLINE_UPDATES.md, "The routine"). The clinical service does not run that tool and cannot install
anything: it only reads the last `status.json` the tool wrote, from the path in `GEPER_UPDATE_STATUS_FILE`
(mount the update folder read-only into the clinical container). Nothing here writes, and no part of the request
chooses the path.

WHAT IT RETURNS. A fixed shape, whatever the file holds: `state` is one of

* `not_configured` -- `GEPER_UPDATE_STATUS_FILE` is not set (a cloud deployment, or offline updates not set up);
* `not_checked_yet` -- the variable is set but no `status.json` exists yet (the routine has not run);
* `unreadable` -- the file exists but is too large, not JSON, or not the shape the tool writes;
* `ok` -- the facts below, copied field by field from the file.

Only the named fields are copied, each checked for its type, so a damaged or hand-edited file cannot put anything
else in the answer. `checked_at` is when the tool last wrote the file: a page shows it so an old check is visible.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

STATUS_FILE_ENV = "GEPER_UPDATE_STATUS_FILE"
#: `status.json` is a few hundred bytes; anything far larger is not the tool's file.
MAX_STATUS_BYTES = 256 * 1024
#: at most this many waiting packages are shown, and each note is cut to this many characters.
MAX_WAITING = 20
MAX_NOTES_CHARS = 500
#: the values `shared/update_package.py` writes for these two fields.
PACKAGE_KINDS = ("full", "security")
DATA_STATES = ("current", "ageing", "too_old", "unknown")


class _Malformed(Exception):
    """The file is not the shape the update tool writes."""


def empty_status(state: str) -> Dict[str, Any]:
    return {
        "state": state,
        "installed": None,
        "rollback_available": None,
        "data": None,
        "waiting_to_install": [],
        "urgent_update_waiting": None,
        "checked_at": None,
    }


def read_update_status(env: Optional[Mapping[str, str]] = None) -> Dict[str, Any]:
    """The admin view of the last `status.json`, in the fixed shape described in the module docstring."""
    env = os.environ if env is None else env
    raw_path = (env.get(STATUS_FILE_ENV) or "").strip()
    if not raw_path:
        return empty_status("not_configured")
    path = Path(raw_path)
    try:
        if not path.is_file():
            return empty_status("not_checked_yet")
        with path.open("rb") as handle:
            data = handle.read(MAX_STATUS_BYTES + 1)
    except OSError:
        return empty_status("unreadable")
    if len(data) > MAX_STATUS_BYTES:
        return empty_status("unreadable")
    try:
        return _parse(json.loads(data.decode("utf-8")))
    except (ValueError, UnicodeDecodeError, _Malformed):
        return empty_status("unreadable")


def _text(value: Any, *, optional: bool = False, limit: int = 200) -> Optional[str]:
    if value is None and optional:
        return None
    if not isinstance(value, str) or len(value) > limit:
        raise _Malformed()
    return value


def _whole(value: Any, *, optional: bool = False) -> Optional[int]:
    if value is None and optional:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise _Malformed()
    return value


def _flag(value: Any) -> bool:
    if not isinstance(value, bool):
        raise _Malformed()
    return value


def _choice(value: Any, allowed: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise _Malformed()
    return value


def _parse(report: Any) -> Dict[str, Any]:
    if not isinstance(report, dict):
        raise _Malformed()
    installed = report.get("installed")
    if installed is not None:
        if not isinstance(installed, dict):
            raise _Malformed()
        installed = {
            "version": _text(installed.get("version")),
            "release_number": _whole(installed.get("release_number")),
            "kind": _choice(installed.get("kind"), PACKAGE_KINDS),
            "base_version": _text(installed.get("base_version"), optional=True),
            "installed_at": _text(installed.get("installed_at"), optional=True),
            # The staff portal this release serves at /staff/ (absent in a status written before portals travelled in packages).
            "staff_portal_version": _text(installed.get("staff_portal_version"), optional=True),
        }
    data = report.get("data")
    if not isinstance(data, dict):
        raise _Malformed()
    data = {
        "released_on": _text(data.get("released_on"), optional=True),
        "age_days": _whole(data.get("age_days"), optional=True),
        "max_age_days": _whole(data.get("max_age_days")),
        "state": _choice(data.get("state"), DATA_STATES),
    }
    waiting_raw = report.get("waiting_to_install")
    if not isinstance(waiting_raw, list):
        raise _Malformed()
    waiting = []
    for item in waiting_raw[:MAX_WAITING]:
        if not isinstance(item, dict):
            raise _Malformed()
        notes = item.get("notes", "")
        if not isinstance(notes, str):
            raise _Malformed()
        waiting.append(
            {
                "version": _text(item.get("version")),
                "kind": _choice(item.get("kind"), PACKAGE_KINDS),
                "urgent": _flag(item.get("urgent")),
                "notes": notes[:MAX_NOTES_CHARS],
            }
        )
    return {
        "state": "ok",
        "installed": installed,
        "rollback_available": _flag(report.get("rollback_available")),
        "data": data,
        "waiting_to_install": waiting,
        "urgent_update_waiting": _flag(report.get("urgent_update_waiting")),
        "checked_at": _text(report.get("checked_at")),
    }
