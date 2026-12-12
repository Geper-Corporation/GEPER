"""
Secrets read from mounted files by the SERVICE ITSELF (BE-015), so a database credential is not copied into the process environment.

WHY. The container entrypoint used to read `NAME_FILE`, put the content into `NAME`, and exec the service. A value in the environment is visible in
/proc/<pid>/environ, is inherited by every child process, and appears in crash and diagnostic dumps. The same value read from the file on demand, and kept only in the
variables of the code that connects, is not in any of those.

RULES (each a refusal, not a guess; none of them prints or returns the content in an error):
  * `read(NAME)` returns the plain variable `NAME` if it is set and non-empty, else the content of the file named by `NAME_FILE`, else None.
  * BOTH set is an error (`SecretFileError`): preferring one silently could leave a service on a stale credential. The entrypoint refuses the same case.
  * A `NAME_FILE` that is missing, unreadable, empty or larger than 64 KiB is an error that names the variable, never the content.
  * Trailing newlines are stripped (a secret written with `echo` or an editor works).
Only the names a caller passes are ever read; an arbitrary `*_FILE` in the environment is never followed.
"""

from __future__ import annotations

import os
from typing import Mapping, Optional

_MAX_BYTES = 65536


class SecretFileError(RuntimeError):
    """A secret file is missing, unreadable, empty, too large, or the variable is set both ways. Never carries the content."""


def file_variable(name: str) -> str:
    return f"{name}_FILE"


def read(name: str, environ: Optional[Mapping[str, str]] = None) -> Optional[str]:
    env = os.environ if environ is None else environ
    direct = str(env.get(name, "") or "")
    path = str(env.get(file_variable(name), "") or "").strip()
    if direct.strip() and path:
        raise SecretFileError(f"both {name} and {file_variable(name)} are set; set exactly one")
    if direct.strip():
        return direct
    if not path:
        return None
    try:
        with open(path, "rb") as handle:
            raw = handle.read(_MAX_BYTES + 1)
    except OSError:
        raise SecretFileError(f"{file_variable(name)} points at a file that is missing or unreadable") from None
    if len(raw) > _MAX_BYTES:
        raise SecretFileError(f"the file named by {file_variable(name)} is larger than {_MAX_BYTES} bytes")
    try:
        value = raw.decode("utf-8").rstrip("\r\n")
    except UnicodeDecodeError:
        raise SecretFileError(f"the file named by {file_variable(name)} is not UTF-8 text") from None
    if not value.strip():
        raise SecretFileError(f"the file named by {file_variable(name)} is empty")
    return value
