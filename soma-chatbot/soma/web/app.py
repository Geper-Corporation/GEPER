"""The web server core: security, sessions, conversations and streamed chat.

Everything else (GEPER, files, comparison, reports, health) is a feature
plug-in from soma/web/features. The core does not know what they do.
"""
import asyncio
import contextlib
import json
import logging
import mimetypes
import threading
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException

from .. import Busy, SomaError, __version__, knowledge, roles, support
from ..backend import GeperClient
from ..local_only import local_only
from ..session import ChatSession, MAX_MESSAGE_CHARS
from .deps import (
    SESSION_COOKIE, Workspace, WorkspaceStore, conversation_payload,
    get_conversation, get_workspace, staff_access,
)
from .features import STATIC, load_features
from . import staff_sign_in

log = logging.getLogger("soma.web")

# Windows can map .js to text/plain, which browsers refuse for modules.
for _type, _ext in (("text/javascript", ".js"), ("text/css", ".css"), ("image/svg+xml", ".svg"),
                    ("image/webp", ".webp"), ("application/json", ".json")):
    mimetypes.add_type(_type, _ext)

LOOPBACK = {"127.0.0.1", "localhost", "::1"}

SECURITY_HEADERS = {
    "content-security-policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
        "connect-src 'self'; media-src 'self' blob:; font-src 'self'; object-src 'none'; base-uri 'none'; "
        "frame-ancestors 'none'; form-action 'self'"
    ),
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "x-frame-options": "DENY",
    "cross-origin-opener-policy": "same-origin",
    "cross-origin-resource-policy": "same-origin",
    "permissions-policy": "camera=(), microphone=(self), geolocation=(), payment=()",
}


def _host_name(value):
    return (urlsplit("//" + value).hostname or "") if value else ""


class Guard:
    """ASGI middleware: allowed hosts, request origin, security headers, session cookie."""

    def __init__(self, app, settings, session_check=None, usage_log=None):
        self.app = app
        self.settings = settings
        self.hosts = LOOPBACK | {settings.host.strip("[]")} | set(getattr(settings, "public_hosts", []) or [])
        self.session_check = session_check
        self.usage_log = usage_log

    async def _refuse(self, send, status, detail, code="request_refused"):
        body = json.dumps({"detail": detail, "code": code}).encode()
        await send({"type": "http.response.start", "status": status, "headers": [
            (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        path = scope["path"]
        # A web page on another site that resolves its name to this computer must not get in.
        if _host_name(headers.get("host", "")) not in self.hosts:
            return await self._refuse(send, 400, "Open SOMA at http://127.0.0.1 or http://localhost.")
        if path.startswith("/api/") and scope["method"] not in ("GET", "HEAD"):
            if headers.get("x-soma") != "1":
                return await self._refuse(send, 403, "This request did not come from SOMA's own page.")
            origin = headers.get("origin")
            if origin and _host_name(urlsplit(origin).netloc) not in self.hosts:
                return await self._refuse(send, 403, "This request came from another website.")
        state = scope.setdefault("state", {})
        secure = scope.get("scheme") == "https"
        identity = None
        if self.session_check and path.startswith("/api/"):
            # Hospital mode: one sign-in, the staff app's GEPER session (soma/web/staff_sign_in.py).
            token = staff_sign_in.staff_cookie(headers)
            identity = await run_in_threadpool(self.session_check.identity, token)
            if identity is None:
                self._log(None, scope, 401)
                return await self._refuse(send, 401, "Sign in to the GEPER staff app first.",
                                          code="geper_sign_in_required")
            if path in staff_sign_in.OWN_SIGN_IN_PATHS:
                self._log(identity, scope, 409)
                return await self._refuse(send, 409, "Sign in and out through the GEPER staff app.",
                                          code="sign_in_through_staff_app")
            state["geper_session"] = token
            state["geper_identity"] = identity
        result = {"status": 500}

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                result["status"] = message["status"]
                out = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    if name not in out:
                        out[name] = value
                if path.startswith("/api/") or path in ("/", "/soma"):
                    out["cache-control"] = "no-store"
                elif path.startswith(("/static/", "/ext/")):
                    out["cache-control"] = "no-cache"
                token = state.get("soma_new_token")
                if token and not identity:
                    cookie = f"{SESSION_COOKIE}={token}; Path=/; HttpOnly; SameSite=Strict"
                    out.append("set-cookie", cookie + ("; Secure" if secure else ""))
                if state.get("soma_session_reset"):
                    out["x-soma-session"] = "new"
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            if identity:
                self._log(identity, scope, result["status"])

    def _log(self, identity, scope, status):
        if not self.usage_log:
            return
        try:
            self.usage_log.write(identity, scope["method"], scope["path"], status)
        except OSError:
            log.exception("Could not write Soma's usage log.")


class NewConversation(BaseModel):
    title: str = Field(default="", max_length=200)


class Rename(BaseModel):
    title: str = Field(max_length=200)


class ChatMessage(BaseModel):
    text: str = Field(max_length=MAX_MESSAGE_CHARS * 2)
    retry_of: str = Field(default="", max_length=64)


def _sse(event):
    return "data: " + json.dumps(event, default=str) + "\n\n"


def create_app(settings, ask, llm=None, client_factory=GeperClient, features=None, session_check=None):
    """Build the server. `ask` answers chat turns (see ChatSession); `llm` is an OllamaChat."""
    if features is None:
        features = load_features(settings.features, settings.extra_features)
    try:
        client_factory(settings.geper_url)
    except SomaError as error:
        raise SystemExit(str(error))

    app = FastAPI(title=f"{settings.app_name} web API", version=__version__, docs_url="/api/docs",
                  redoc_url=None, openapi_url="/api/openapi.json")
    app.state.settings = settings
    app.state.llm = llm
    app.state.features = features
    app.state.store = WorkspaceStore(
        lambda: ChatSession(client_factory(settings.geper_url), ask),
        settings.idle_minutes * 60, settings.absolute_hours * 3600, settings.max_workspaces,
        getattr(settings, "max_held_variants", None),
    )

    @app.exception_handler(SomaError)
    async def soma_error(request, error):
        body = {"detail": str(error), "code": error.code, **error.details}
        return JSONResponse(body, status_code=getattr(error, "status", 400))

    @app.exception_handler(RequestValidationError)
    async def invalid(request, error):
        first = (error.errors() or [{}])[0]
        field = ".".join(str(p) for p in first.get("loc", ())[1:]) or "request"
        return JSONResponse({"detail": f"Invalid {field}: {first.get('msg', 'not accepted')}.",
                             "code": "invalid_request"}, status_code=422)

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, error):
        return JSONResponse({"detail": str(error.detail), "code": "http_error"}, status_code=error.status_code)

    @app.exception_handler(Exception)
    async def unexpected(request, error):
        log.exception("Unexpected error on %s", request.url.path)
        return JSONResponse({"detail": f"Unexpected error ({type(error).__name__}). See SOMA's console.",
                             "code": "unexpected"}, status_code=500)

    def status_of(workspace):
        status = {"app": {"name": settings.app_name, "version": __version__}}
        for feature in features:
            if feature.status:
                status[feature.id] = feature.status(workspace)
        return status

    @app.get("/", include_in_schema=False)
    @app.get("/soma", include_in_schema=False)
    def index():
        return FileResponse(STATIC / "index.html", media_type="text/html")

    def access_profile(request):
        access = staff_access(request)
        if access is None:
            return None
        return roles.profile(access["roles"], access["capabilities"])

    @app.get("/api/bootstrap")
    def bootstrap(request: Request, workspace: Workspace = Depends(get_workspace)):
        session = workspace.session
        return {
            "access": access_profile(request),
            "app": {"name": settings.app_name, "version": __version__, "local_only": local_only()},
            "features": [f.manifest() for f in features],
            "status": status_of(workspace),
            "conversations": session.list_conversations(),
            "current": session.current.id if session.current else None,
        }

    @app.get("/api/status")
    def status(workspace: Workspace = Depends(get_workspace)):
        return status_of(workspace)

    @app.get("/api/conversations")
    def conversations(workspace: Workspace = Depends(get_workspace)):
        return {"conversations": workspace.session.list_conversations()}

    @app.post("/api/conversations")
    def new_conversation(body: NewConversation, workspace: Workspace = Depends(get_workspace)):
        return conversation_payload(workspace.session.new_conversation(body.title))

    @app.get("/api/conversations/{cid}")
    def read_conversation(workspace: Workspace = Depends(get_workspace), conversation=Depends(get_conversation)):
        workspace.session.current = conversation
        return conversation_payload(conversation)

    @app.patch("/api/conversations/{cid}")
    def rename(body: Rename, workspace: Workspace = Depends(get_workspace), conversation=Depends(get_conversation)):
        return conversation_payload(workspace.session.rename(conversation, body.title))

    @app.delete("/api/conversations/{cid}")
    def delete(workspace: Workspace = Depends(get_workspace), conversation=Depends(get_conversation)):
        workspace.session.delete(conversation)
        return {"conversations": workspace.session.list_conversations(), "current": workspace.session.current.id}

    @app.post("/api/conversations/{cid}/stop")
    def stop(workspace: Workspace = Depends(get_workspace), conversation=Depends(get_conversation)):
        event = workspace.stops.get(conversation.id)
        if event:
            event.set()
        return {"stopping": bool(event)}

    @app.post("/api/conversations/{cid}/messages")
    async def send_message(body: ChatMessage, request: Request, workspace: Workspace = Depends(get_workspace),
                           conversation=Depends(get_conversation)):
        if not body.text.strip():
            raise SomaError("Type a message first.", code="empty_message")
        if conversation.busy:
            raise Busy("SOMA is still working on this conversation. Wait for it, or press Stop.", code="busy")
        loop = asyncio.get_running_loop()
        events = asyncio.Queue()
        stop_event = workspace.stop_event(conversation.id)
        # The staff member's own GEPER session, for the knowledge base. It is
        # kept for this turn's thread only: never logged, stored or prompted.
        # In hospital mode the Guard has already checked the staff app's sign-in
        # cookie and left that session here; otherwise it comes as a Bearer header.
        token = (request.scope.get("state") or {}).get("geper_session") or knowledge.bearer_token(
            request.headers.get("authorization"))

        def emit(event):
            try:
                loop.call_soon_threadsafe(events.put_nowait, event)
            except RuntimeError:
                pass  # the server is shutting down

        # First-line help (soma/support.py): the draft tool asks GEPER whether this person is an
        # Administrator, only if it is used. Without the support feature there are no drafts.
        support_turn = contextlib.nullcontext()
        if any(f.id == "support" for f in features):
            from .features.support import geper_token, is_administrator
            support_turn = support.turn(lambda: is_administrator(
                request, geper_token(request, workspace), workspace.session.client.base_url))

        # The person's roles, for the model's instructions (soma/roles.py). Asked fresh each turn.
        access = staff_access(request)
        role_note = "" if access is None else roles.prompt_note(access["roles"], access["capabilities"])

        def work():
            try:
                with knowledge.staff_token(token), support_turn, roles.turn(role_note):
                    message = workspace.session.chat(
                        conversation, body.text,
                        on_event=lambda kind, data: emit({"type": kind, **data}),
                        cancel=stop_event.is_set, retry_of=body.retry_of or None,
                    )
                emit({"type": "message", "message": message})
            except SomaError as error:
                emit({"type": "error", "message": str(error), "code": error.code})
            except Exception as error:
                log.exception("Chat turn failed")
                emit({"type": "error", "message": f"Unexpected error ({type(error).__name__}).", "code": "unexpected"})
            finally:
                if workspace.stops.get(conversation.id) is stop_event:
                    workspace.stops.pop(conversation.id, None)
                emit({"type": "done", "conversation": conversation.summary()})
                emit(None)

        threading.Thread(target=work, name="soma-chat", daemon=True).start()

        async def stream():
            try:
                while True:
                    try:
                        event = await asyncio.wait_for(events.get(), timeout=15)
                    except asyncio.TimeoutError:
                        yield ": still working\n\n"
                        continue
                    if event is None:
                        return
                    yield _sse(event)
            finally:
                # The page closed or the user stopped: let the model stop too.
                stop_event.set()

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"x-accel-buffering": "no"})

    for feature in features:
        if feature.router is not None:
            app.include_router(feature.router)
        if feature.static_dir:
            app.mount(f"/ext/{feature.id}", StaticFiles(directory=str(feature.static_dir)), name=f"ext-{feature.id}")
    app.mount("/static", StaticFiles(directory=str(STATIC)), name="static")
    check = log_writer = None
    if getattr(settings, "staff_sign_in", False):
        check = session_check or staff_sign_in.GeperSessionCheck(settings.geper_url)
        log_writer = staff_sign_in.UsageLog(getattr(settings, "usage_log", ""))
    app.state.staff_sign_in = check is not None
    app.state.session_check = check
    app.add_middleware(Guard, settings=settings, session_check=check, usage_log=log_writer)
    return app
