"""A tiny stand-in for Ollama's HTTP API, for tests. Synthetic answers only."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeOllama:
    """Each queued reply is a (status, body) pair. A list body is streamed as NDJSON."""

    def __init__(self, models=("test-model:latest",)):
        self.models = list(models)
        self.replies = []
        self.requests = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                if self.path == "/api/tags":
                    self._send(200, {"models": [{"name": m} for m in owner.models]})
                else:
                    self._send(404, {"error": "not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                owner.requests.append(json.loads(self.rfile.read(length) or b"{}"))
                status, body = owner.replies.pop(0) if owner.replies else (200, [{"message": {"content": "ok"}, "done": True}])
                if isinstance(body, list):
                    self.send_response(status)
                    self.send_header("Content-Type", "application/x-ndjson")
                    self.end_headers()
                    for chunk in body:
                        self.wfile.write(json.dumps(chunk).encode() + b"\n")
                        self.wfile.flush()
                else:
                    self._send(status, body)

            def _send(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/api/chat"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    @staticmethod
    def stream(*pieces, tool_calls=None):
        chunks = [{"message": {"role": "assistant", "content": p}, "done": False} for p in pieces]
        if tool_calls:
            chunks.append({"message": {"role": "assistant", "content": "", "tool_calls": tool_calls}, "done": False})
        chunks.append({"message": {"role": "assistant", "content": ""}, "done": True})
        return 200, chunks
