"""Check that the model behind soma-1 can do what Soma needs, against a running Ollama.

Run this after building the soma-1 alias (setup.ps1 or deploy/prepare-model.sh), before staff use it:

    python scripts/check_model.py                      # Ollama on this computer
    python scripts/check_model.py --url http://ollama:11434

It checks three things and prints PASS or FAIL for each:

1. Ollama reports the "tools" capability for the model.
2. Asked to look a variant up, in English and in Hindi, the model calls Soma's local ClinVar tool.
3. Asked a general question, it answers without calling a tool.

No tool is run and nothing is looked up: only the model's choice of tool is checked. Every prompt is
synthetic. The tools offered are the hospital-mode set (SOMA_LOCAL_ONLY=1), so no tool that reaches
the internet is offered. The exit code is 0 only when every check passes.
"""
import argparse
import json
import os
import sys
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))

CHOICE = json.loads((HERE / "soma" / "model.json").read_text(encoding="utf-8"))

# (label, prompt, expected tool or None for "no tool")
CASES = [
    ("English lookup calls the local ClinVar tool",
     "Look up BRCA1 c.68_69del in the local ClinVar copy and tell me its clinical significance.",
     "search_local_clinvar"),
    ("Hindi lookup calls the local ClinVar tool",
     "लोकल ClinVar कॉपी में BRCA1 c.68_69del खोजिए और उसका क्लिनिकल महत्व बताइए।",
     "search_local_clinvar"),
    ("General question uses no tool",
     "In one sentence, what does the ACMG criterion PVS1 describe?",
     None),
]


def tool_schemas():
    os.environ["SOMA_LOCAL_ONLY"] = "1"
    import soma_agent  # noqa: E402  (imported late so hospital mode applies)
    return soma_agent.active_tools().schemas()


def base_url(url):
    url = url.rstrip("/")
    for suffix in ("/api/chat", "/api"):
        if url.endswith(suffix):
            url = url[: -len(suffix)]
    return url


def capabilities(url, model, timeout):
    response = requests.post(f"{url}/api/show", json={"model": model}, timeout=timeout)
    response.raise_for_status()
    return response.json().get("capabilities") or []


def chosen_tools(url, model, prompt, tools, timeout):
    body = {"model": model, "stream": False, "messages": [{"role": "user", "content": prompt}],
            "tools": tools, "options": {"temperature": 0}}
    response = requests.post(f"{url}/api/chat", json=body, timeout=timeout)
    response.raise_for_status()
    calls = (response.json().get("message") or {}).get("tool_calls") or []
    return [((call.get("function") or {}).get("name")) for call in calls]


def run(url, model, timeout=600, out=print):
    url = base_url(url)
    results = []

    try:
        caps = capabilities(url, model, timeout)
        ok = "tools" in caps
        results.append(ok)
        out(f"{'PASS' if ok else 'FAIL'}  Ollama lists tool support for {model} (capabilities: {', '.join(caps) or 'none'})")
    except requests.RequestException as error:
        results.append(False)
        out(f"FAIL  Could not read {model} from Ollama at {url}: {error}")
        return False

    tools = tool_schemas()
    for label, prompt, expected in CASES:
        try:
            names = chosen_tools(url, model, prompt, tools, timeout)
        except requests.RequestException as error:
            results.append(False)
            out(f"FAIL  {label}: request failed ({error})")
            continue
        ok = (expected in names) if expected else not names
        results.append(ok)
        out(f"{'PASS' if ok else 'FAIL'}  {label} (called: {', '.join(n or '?' for n in names) or 'no tool'})")

    passed = all(results)
    out("All checks passed." if passed else "Some checks failed. Do not use this model with staff until they pass.")
    return passed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--url", default=os.environ.get("SOMA_OLLAMA_URL", "http://localhost:11434"))
    parser.add_argument("--model", default=os.environ.get("SOMA_MODEL", CHOICE["alias"]))
    parser.add_argument("--timeout", type=int, default=600, help="Seconds per request; loading a large model takes minutes")
    args = parser.parse_args(argv)
    return 0 if run(args.url, args.model, args.timeout) else 1


if __name__ == "__main__":
    sys.exit(main())
