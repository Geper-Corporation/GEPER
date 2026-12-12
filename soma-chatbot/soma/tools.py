"""Tools the language model may call.

Integrations add tools here instead of editing the conversation loop:

    registry.add("lookup_gene", "Look up a gene.", {"type": "object", ...},
                 handler, label="Looking up the gene")
"""
import json
from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict
    handler: Callable[[dict], Any]
    label: str = ""


class ToolRegistry:
    def __init__(self):
        self._tools = {}

    def add(self, name, description, parameters, handler, label=""):
        if name in self._tools:
            raise ValueError(f"A tool named {name} is already registered.")
        self._tools[name] = Tool(name, description, parameters, handler, label)
        return handler

    def tool(self, name, description, parameters=None, label=""):
        """Decorator form of `add`."""
        def decorate(handler):
            return self.add(name, description, parameters or {"type": "object", "properties": {}}, handler, label)
        return decorate

    def __contains__(self, name):
        return name in self._tools

    def __len__(self):
        return len(self._tools)

    def names(self):
        return list(self._tools)

    def without(self, names):
        """A registry with the same tools except `names` (the original is unchanged)."""
        other = ToolRegistry()
        other._tools = {n: t for n, t in self._tools.items() if n not in set(names)}
        return other

    def schemas(self):
        return [
            {"type": "function", "function": {
                "name": t.name, "description": t.description, "parameters": t.parameters}}
            for t in self._tools.values()
        ]

    def label(self, name):
        tool = self._tools.get(name)
        return tool.label if tool and tool.label else f"Using {name}"

    def run(self, name, arguments):
        """Run a tool. Failures come back as {"error": ...} for the model to read."""
        tool = self._tools.get(name)
        if tool is None:
            return {"error": f"Unknown tool: {name}"}
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments or "{}")
            except ValueError:
                return {"error": "Tool arguments are not valid JSON."}
        if not isinstance(arguments, dict):
            return {"error": "Tool arguments must be an object."}
        try:
            return tool.handler(arguments)
        except KeyError as error:
            return {"error": f"Missing argument: {error.args[0]}"}
        except Exception as error:  # a tool failure must not end the conversation
            return {"error": f"{type(error).__name__}: {error}"}
