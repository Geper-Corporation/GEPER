"""Shared pieces every web feature uses: settings, workspaces and request helpers.

A feature's router depends on `get_workspace` or `get_conversation` and never
builds its own state, so all features see the same user session.
"""
import hashlib
import os
import secrets
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import Depends, Request

from .. import SomaError

SESSION_COOKIE = "soma_session"


def _env(name, default=""):
    return os.environ.get(name, "").strip() or default


@dataclass
class Settings:
    geper_url: str = "http://127.0.0.1:8000"
    host: str = "127.0.0.1"
    port: int = 8765
    idle_minutes: int = 60
    absolute_hours: int = 12
    max_upload_mb: int = 200
    max_workspaces: int = 10
    max_held_variants: int = 1_000_000   # all uploaded VCFs held in memory together, across every signed-in person
    features: list = field(default_factory=list)   # empty means all built-in features
    extra_features: list = field(default_factory=list)
    public_hosts: list = field(default_factory=list)  # names the HTTPS proxy serves SOMA under
    knowledge_base: bool = False
    staff_sign_in: bool = False   # hospital mode: use the staff app's GEPER session (staff_sign_in.py)
    usage_log: str = ""           # where staff sign-in mode writes its usage log
    prefs_path: Path = None
    app_name: str = "SOMA-1"

    @property
    def max_upload_bytes(self):
        return self.max_upload_mb * 1024 * 1024

    @classmethod
    def from_env(cls, **values):
        def number(name, default):
            try:
                return int(_env(name, str(default)))
            except ValueError:
                raise SystemExit(f"{name} must be a whole number.")

        def listing(name):
            return [x.strip() for x in _env(name).split(",") if x.strip()]

        settings = cls(**values)
        settings.host = _env("SOMA_WEB_HOST", settings.host)
        settings.port = number("SOMA_WEB_PORT", settings.port)
        settings.idle_minutes = number("SOMA_WEB_IDLE_MINUTES", settings.idle_minutes)
        settings.max_upload_mb = number("SOMA_WEB_MAX_UPLOAD_MB", settings.max_upload_mb)
        settings.max_workspaces = number("SOMA_WEB_MAX_SESSIONS", settings.max_workspaces)
        settings.max_held_variants = number("SOMA_WEB_MAX_HELD_VARIANTS", settings.max_held_variants)
        settings.features = listing("SOMA_WEB_FEATURES") or settings.features
        settings.extra_features = listing("SOMA_WEB_EXTRA_FEATURES") or settings.extra_features
        settings.public_hosts = [h.lower() for h in listing("SOMA_WEB_PUBLIC_HOSTS")] or settings.public_hosts
        from .staff_sign_in import required_from_env
        settings.staff_sign_in = required_from_env()
        settings.usage_log = _env("SOMA_USAGE_LOG", settings.usage_log)
        return settings


class Workspace:
    """One browser session: a ChatSession plus the Stop switch of running answers."""

    def __init__(self, session):
        self.session = session
        self.created = self.seen = time.time()
        self.stops = {}   # conversation id -> threading.Event

    def stop_event(self, conversation_id):
        event = threading.Event()
        self.stops[conversation_id] = event
        return event


class SomaFull(SomaError):
    """Refused instead of signing somebody else out (HTTP 503)."""

    status = 503


class MemoryFull(SomaError):
    """Refused instead of running the server out of memory (HTTP 507)."""

    status = 507


class WorkspaceStore:
    """In-memory only: patient data never reaches disk, and ends with the session.

    A new session never pushes out somebody who is still using SOMA: only sessions past their idle or absolute
    time are ended to make room, and when every place is in use the newcomer is told SOMA is full (503 `soma_full`).
    """

    def __init__(self, factory, idle_seconds, absolute_seconds, limit, max_held_variants=None):
        self._factory = factory
        self._idle = idle_seconds
        self._absolute = absolute_seconds
        self._limit = limit
        self._max_held = max_held_variants
        self._items = {}
        self._lock = threading.Lock()
        self._uploads = threading.Lock()

    @staticmethod
    def _key(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def _expired(self, workspace, now):
        return now - workspace.seen > self._idle or now - workspace.created > self._absolute

    def _discard(self, key):
        workspace = self._items.pop(key, None)
        if workspace:
            for event in workspace.stops.values():
                event.set()
            try:
                workspace.session.client.logout()
            except Exception:
                pass

    def _discard_expired(self, now):
        for key in [k for k, w in self._items.items() if self._expired(w, now)]:
            self._discard(key)

    def get(self, token):
        now = time.time()
        with self._lock:
            self._discard_expired(now)
            workspace = self._items.get(self._key(token)) if token else None
            if workspace:
                workspace.seen = now
            return workspace

    def create(self, token=None):
        token = token or secrets.token_urlsafe(32)
        with self._lock:
            self._discard_expired(time.time())
            if len(self._items) >= self._limit:
                raise SomaFull(
                    f"SOMA is already in use by {self._limit} people, the most it serves at once. "
                    "Try again in a few minutes.", code="soma_full")
            workspace = Workspace(self._factory())
            self._items[self._key(token)] = workspace
        return token, workspace

    def drop(self, token):
        with self._lock:
            self._discard(self._key(token))

    def held_variants(self, leaving=None):
        """Variants of every uploaded file SOMA holds now, in every session; `leaving` is about to be replaced."""
        with self._lock:
            workspaces = list(self._items.values())
        total = 0
        for workspace in workspaces:
            for conversation in list(workspace.session.conversations.values()):
                upload = conversation.upload
                if upload is not None and conversation is not leaving:
                    total += len(upload.variants)
        return total

    @contextmanager
    def admit_upload(self, conversation, upload):
        """Hold the upload lock while the new file is checked against the server-wide total and attached."""
        with self._uploads:
            if self._max_held is not None:
                held = self.held_variants(leaving=conversation)
                if held + len(upload.variants) > self._max_held:
                    raise MemoryFull(
                        "SOMA is holding as many uploaded variants as this server safely can. Close a file you no "
                        "longer need (or wait for others to finish), then upload again.", code="upload_memory_full")
            yield

    def __len__(self):
        return len(self._items)


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_workspace(request: Request) -> Workspace:
    """The caller's workspace, created on first use. The cookie is set by the guard."""
    store = request.app.state.store
    geper_session = getattr(request.state, "geper_session", None)
    if geper_session:
        # Staff sign-in mode: the workspace belongs to this GEPER session, and to nobody else.
        workspace = store.get(geper_session)
        if workspace is None:
            _, workspace = store.create(geper_session)
            workspace.session.adopt_staff_session(geper_session, request.state.geper_identity)
        return workspace
    token = request.cookies.get(SESSION_COOKIE, "")
    workspace = store.get(token)
    if workspace is None:
        new_token, workspace = store.create()
        request.state.soma_new_token = new_token
        if token:
            # The old session expired: the interface clears what it shows.
            request.state.soma_session_reset = True
    return workspace


def staff_access(request: Request):
    """The person's own GEPER roles and capabilities, asked fresh from GEPER.

    {'roles': [...], 'capabilities': [...] or None}, or None outside hospital
    mode (one person's own Soma, where nothing is hidden). Capabilities are None
    when GEPER's answer did not carry them: then nothing is hidden either.
    """
    check = getattr(request.app.state, "session_check", None)
    if check is None:
        return None
    token = (request.scope.get("state") or {}).get("geper_session")
    ask = getattr(check, "access", None)
    if callable(ask):
        access = ask(token)
        if access is None:
            return None  # GEPER did not answer: Soma's usual screen, and GEPER still checks every request
        caps = access.get("capabilities")
        return {"roles": list(access.get("roles") or []), "capabilities": None if caps is None else list(caps)}
    ask_roles = getattr(check, "roles", None)
    if not callable(ask_roles):
        return None
    return {"roles": list(ask_roles(token) or []), "capabilities": None}


def require_feature(feature):
    """A route dependency: refuse (403) a feature the person's GEPER capabilities do not allow."""
    def check(request: Request):
        from ..roles import require
        access = staff_access(request)
        require(None if access is None else access["capabilities"], feature)
    return check


def get_conversation(cid: str, workspace: Workspace = Depends(get_workspace)):
    return workspace.session.conversation(cid)


def conversation_payload(conversation):
    return {"conversation": conversation.to_dict()}
