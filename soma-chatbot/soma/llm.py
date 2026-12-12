"""Ollama chat client: streams answers, runs tool calls, reports health."""
import json
from urllib.parse import urlsplit

import requests

from . import Cancelled, SomaError

CONNECT_TIMEOUT = 10
# Time allowed between two pieces of the answer. Loading a large model into
# memory can take minutes on a laptop.
READ_TIMEOUT = 600


class ToolsUnsupported(Exception):
    pass


def _emit(on_event, kind, **data):
    if on_event:
        on_event(kind, data)


class OllamaChat:
    def __init__(self, url, model, num_ctx=16384):
        self.url = url
        self.model = model
        # Ollama's default context window is small and silently cuts the prompt,
        # which makes the model forget the conversation. Always ask for a large one.
        self.num_ctx = num_ctx
        self._http = requests.Session()
        self._http.trust_env = urlsplit(url).hostname not in ("localhost", "127.0.0.1", "::1")

    @property
    def base_url(self):
        parts = urlsplit(self.url)
        return f"{parts.scheme}://{parts.netloc}"

    def _missing_model(self):
        return SomaError(
            f"Ollama does not have the model '{self.model}'. Choose an installed model in Settings, "
            "run .\\setup.ps1, or set SOMA_MODEL to a model shown by 'ollama list'.",
            code="model_missing",
        )

    def complete(self, messages, tools=None, on_event=None, cancel=None, options=None):
        """One model call, streamed. Returns {"content", "tool_calls"}."""
        body = {"model": self.model, "messages": messages, "stream": True,
                "options": {"num_ctx": self.num_ctx, **(options or {})}}
        if tools:
            body["tools"] = tools
        try:
            response = self._http.post(self.url, json=body, stream=True, timeout=(CONNECT_TIMEOUT, READ_TIMEOUT))
        except requests.ConnectionError:
            raise SomaError("Cannot reach Ollama. Start the Ollama app and try again.", code="ollama_unreachable")
        except requests.Timeout:
            raise SomaError("The local model took too long to answer.", code="ollama_timeout")

        content, tool_calls, thinking = [], [], False
        with response:
            if not response.ok:
                text = response.text
                if response.status_code == 400 and tools and "does not support tools" in text:
                    raise ToolsUnsupported()
                if response.status_code == 404:
                    raise self._missing_model()
                raise SomaError(f"Ollama error {response.status_code}: {text[:300]}", code="ollama_error")
            if "application/json" in response.headers.get("Content-Type", ""):
                # A server that answers in one piece instead of streaming.
                try:
                    message = response.json().get("message") or {}
                except ValueError:
                    raise SomaError("Ollama sent a response SOMA cannot read.", code="ollama_error")
                if message.get("content"):
                    _emit(on_event, "delta", text=message["content"])
                return {"role": "assistant", "content": message.get("content") or "",
                        "tool_calls": message.get("tool_calls") or []}
            try:
                finished = False
                for line in response.iter_lines():
                    if cancel and cancel():
                        raise Cancelled(partial="".join(content))
                    if not line:
                        continue
                    chunk = json.loads(line)
                    if "error" in chunk:
                        raise SomaError(f"Ollama error: {chunk['error']}", code="ollama_error")
                    message = chunk.get("message") or {}
                    piece = message.get("content") or ""
                    if piece:
                        content.append(piece)
                        _emit(on_event, "delta", text=piece)
                    if message.get("thinking") and not thinking:
                        thinking = True
                        _emit(on_event, "status", text="Thinking")
                    tool_calls.extend(message.get("tool_calls") or [])
                    if chunk.get("done"):
                        finished = True
                        break
            except requests.RequestException:
                raise SomaError("The connection to Ollama was interrupted.", code="ollama_interrupted")
            except ValueError:
                raise SomaError("Ollama sent a response SOMA cannot read.", code="ollama_error")
            if not finished:
                raise SomaError("The model stopped before finishing its answer.", code="ollama_interrupted")
        return {"role": "assistant", "content": "".join(content), "tool_calls": tool_calls}

    def answer(self, messages, registry=None, on_event=None, cancel=None, no_tools_note="", max_rounds=12,
               used_tools=None):
        """Run the model, calling tools until it gives a final answer.

        The names of tools that ran are appended to `used_tools` when given.
        """
        messages = [dict(m) for m in messages]
        use_tools = bool(registry and len(registry))
        for _ in range(max_rounds):
            try:
                reply = self.complete(messages, registry.schemas() if use_tools else None, on_event, cancel)
            except ToolsUnsupported:
                use_tools = False
                if messages and messages[0].get("role") == "system":
                    messages[0]["content"] += no_tools_note
                reply = self.complete(messages, None, on_event, cancel)
            if not reply["tool_calls"]:
                return reply["content"].strip() or "The model returned an empty answer. Please rephrase."
            if reply["content"]:
                _emit(on_event, "reset")
            messages.append(reply)
            for call in reply["tool_calls"]:
                function = call.get("function") or {}
                name = function.get("name", "")
                if used_tools is not None:
                    used_tools.append(name)
                _emit(on_event, "status", text=registry.label(name))
                result = registry.run(name, function.get("arguments", {}))
                messages.append({"role": "tool", "tool_name": name, "content": json.dumps(result, default=str)})
            if cancel and cancel():
                raise Cancelled()
        return "SOMA-1 could not complete the request."

    def generate(self, messages, options=None, timeout=900):
        """A single non-streamed call, for answers that are checked before display."""
        try:
            response = self._http.post(
                self.url, json={"model": self.model, "messages": messages, "stream": False,
                                "options": {"num_ctx": self.num_ctx, **(options or {})}},
                timeout=(CONNECT_TIMEOUT, timeout),
            )
        except requests.ConnectionError:
            raise SomaError("Cannot reach Ollama. Start the Ollama app and try again.", code="ollama_unreachable")
        except requests.Timeout:
            raise SomaError("The local model took too long to answer.", code="ollama_timeout")
        if response.status_code == 404:
            raise self._missing_model()
        if not response.ok:
            raise SomaError(f"Ollama error {response.status_code}: {response.text[:300]}", code="ollama_error")
        try:
            message = response.json().get("message") or {}
        except ValueError:
            raise SomaError("Ollama sent a response SOMA cannot read.", code="ollama_error")
        return str(message.get("content") or "").strip()

    def models(self):
        """Installed model names. Raises SomaError if Ollama is unreachable."""
        try:
            response = self._http.get(self.base_url + "/api/tags", timeout=5)
            response.raise_for_status()
            return sorted(m["name"] for m in response.json().get("models", []))
        except (requests.RequestException, ValueError, KeyError, TypeError):
            raise SomaError("Cannot reach Ollama. Start the Ollama app and try again.", code="ollama_unreachable")

    def health(self):
        try:
            models = self.models()
        except SomaError as error:
            return {"ok": False, "reachable": False, "model": self.model, "models": [], "message": str(error)}
        present = self.model in models or f"{self.model}:latest" in models
        return {
            "ok": present, "reachable": True, "model": self.model, "models": models,
            "message": "" if present else f"The model '{self.model}' is not installed in Ollama.",
        }
