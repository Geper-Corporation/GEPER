"""BE-017: the load tool (scripts/loadtest/clinical_load.py) reports honestly and refuses unsafe targets.

Tested against a small in-process HTTP server, no database: the statistics, the target evaluation, the exit codes, the loopback refusal and that the
session cookie is never printed. The tool's run against the real application is recorded in docs/india_readiness/40_LOAD_TEST.md.
"""

import http.server
import importlib.util
import json
import pathlib
import threading

import pytest

PATH = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "loadtest" / "clinical_load.py"
spec = importlib.util.spec_from_file_location("clinical_load", PATH)
load = importlib.util.module_from_spec(spec)
spec.loader.exec_module(load)


class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen_cookies: list = []
    mode = "ok"

    def log_message(self, *a):  # silence
        pass

    def _send(self, status, body=b"{}"):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.headers.get("Cookie"):
            _Handler.seen_cookies.append(self.headers["Cookie"])
        if _Handler.mode == "broken" and self.path == "/readyz":
            return self._send(503)
        self._send(200)

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", "0")))
        self._send(401)


@pytest.fixture()
def server():
    _Handler.mode, _Handler.seen_cookies = "ok", []
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


class TestTheReport:
    def test_a_healthy_target_meets_its_targets_and_the_numbers_add_up(self, server, capsys, tmp_path):
        out = tmp_path / "r.json"
        code = load.main(["--base-url", server, "--duration", "1", "--concurrency", "4", "--max-p95-ms", "2000", "--json", str(out)])
        assert code == load.EXIT_OK
        report = json.loads(out.read_text())
        assert set(report["scenarios"]) == {"health", "ready", "failed_login"} and report["targets_missed"] == []
        for s in report["scenarios"].values():
            assert s["requests"] == sum(s["statuses"].values()) > 0
            assert s["p50_ms"] <= s["p95_ms"] <= s["p99_ms"] <= s["max_ms"]
        assert report["scenarios"]["failed_login"]["statuses"] == {"401": report["scenarios"]["failed_login"]["requests"]}
        assert "all targets met" in capsys.readouterr().out

    def test_a_server_error_misses_the_target_and_is_named(self, server, capsys):
        _Handler.mode = "broken"
        code = load.main(["--base-url", server, "--duration", "1", "--concurrency", "2", "--scenarios", "ready"])
        assert code == load.EXIT_TARGET_MISSED
        assert "ready" in capsys.readouterr().out

    def test_the_throttle_answer_is_expected_for_a_failed_login_but_a_success_is_not(self):
        sc = {s.name: s for s in load.build_scenarios(["failed_login"], [], None)}["failed_login"]
        assert 401 in sc.expected and 429 in sc.expected and 200 not in sc.expected and 204 not in sc.expected

    def test_evaluate_counts_unanswered_requests_as_server_errors(self):
        report = {"scenarios": {"x": {"requests": 10, "errors": 10, "statuses": {"no_answer": 10}, "p95_ms": 1.0}}}
        assert load.evaluate(report, None, 0, 0.0)
        assert load.evaluate({"scenarios": {}}, None, 0, 0.0) == ["no request was made"]

    def test_percentiles(self):
        assert load.percentile([], 0.5) == 0.0
        assert load.percentile([1.0, 2.0, 3.0, 4.0, 5.0], 0.5) == 3.0 and load.percentile([1.0, 2.0, 3.0, 4.0, 5.0], 0.99) == 5.0


class TestSafety:
    def test_a_remote_target_is_refused_unless_explicitly_allowed(self, capsys):
        assert load.main(["--base-url", "http://clinical.example.org", "--duration", "1"]) == load.EXIT_USAGE
        assert "not loopback" in capsys.readouterr().err
        assert load._refuse_remote("http://127.0.0.1:8000", False) is None and load._refuse_remote("http://[::1]:8000", False) is None
        assert load._refuse_remote("http://clinical.example.org", True) is None

    def test_a_dead_target_is_a_usage_error_not_a_pass(self, capsys):
        assert load.main(["--base-url", "http://127.0.0.1:1", "--duration", "1", "--concurrency", "1", "--timeout", "1"]) == load.EXIT_USAGE

    def test_the_cookie_is_sent_but_never_printed(self, server, tmp_path, capsys):
        cookie = tmp_path / "cookie"
        cookie.write_text("clinical_session=SECRET-VALUE-123")
        code = load.main(["--base-url", server, "--duration", "1", "--concurrency", "2", "--scenarios", "health", "--cookie-file", str(cookie), "--read-path", "/auth/me"])
        out = capsys.readouterr()
        assert code == load.EXIT_OK and "SECRET-VALUE-123" not in out.out + out.err
        assert _Handler.seen_cookies and set(_Handler.seen_cookies) == {"clinical_session=SECRET-VALUE-123"}

    @pytest.mark.parametrize("args", [["--concurrency", "0"], ["--duration", "0"], ["--scenarios", "nonsense"], ["--scenarios", "reads"]])
    def test_bad_arguments_are_usage_errors(self, server, args):
        assert load.main(["--base-url", server, *args]) == load.EXIT_USAGE
