"""QA round 2: the analysis sender never follows a redirect. Following one would resend the organisation's API key (and the
request's patient fields) to a host the D7 check never approved, and turn a POST into a body-less GET whose answer could be
recorded as a dispatch. A local HTTP server only; nothing leaves the machine."""

import http.server
import threading

import pytest

from api.analysis_request_sender import urllib_transport


class _Target(http.server.BaseHTTPRequestHandler):
    hits = []

    def do_GET(self):  # noqa: N802
        _Target.hits.append((self.command, self.path, self.headers.get("X-Api-Key")))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(b'{"id": "forged", "status": "complete"}')

    do_POST = do_GET  # noqa: N815

    def log_message(self, *args):
        pass


def _serve(handler):
    server = http.server.HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def target():
    _Target.hits = []
    server = _serve(_Target)
    yield server
    server.shutdown()


@pytest.fixture
def redirector(target):
    where = f"http://127.0.0.1:{target.server_port}/elsewhere"

    class _Redirect(http.server.BaseHTTPRequestHandler):
        def _go(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            self.send_response(302)
            self.send_header("Location", where)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = _go  # noqa: N815
        do_POST = _go  # noqa: N815

        def log_message(self, *args):
            pass

    server = _serve(_Redirect)
    yield server
    server.shutdown()


@pytest.mark.parametrize("method, body", [("POST", {"submission_key": "k"}), ("GET", None)])
def test_a_redirect_is_not_followed(redirector, target, method, body):
    status, _ = urllib_transport(method, f"http://127.0.0.1:{redirector.server_port}/interpretations", {"X-Api-Key": "secret"}, body)
    assert status == 302
    assert _Target.hits == []  # neither the key nor the request reached the other host
