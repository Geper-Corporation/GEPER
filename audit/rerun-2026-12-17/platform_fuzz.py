"""QA rerun, platform plane: fail-closed census + hostile-input fuzz of clinical.platform_app.

Nobody has fuzzed this app: the first audit drove Schemathesis from the TENANT app's OpenAPI document, which
contains zero /platform paths (verified: 0 of 212 paths). This runs Schemathesis over the platform app's OWN
document, UNAUTHENTICATED, and asks two questions of every operation:

  1. does it FAIL CLOSED -- no session, no answer?
  2. can any generated input make it return 5xx, or let an exception escape the app?

No database is needed for question 1 on a protected route: a missing or malformed cookie is refused by
parse_token() before any statement runs. Routes that legitimately take no session (healthz, readyz, login,
activation) are reported separately, never counted as leaks, and are the only ones that can reach the database --
with no DSN configured they may answer 5xx honestly, so they are excluded from the 5xx verdict and listed.
"""

from __future__ import annotations

import json
import os
import re

from hypothesis import HealthCheck, given, settings, strategies as st
import schemathesis
from schemathesis import GenerationMode
from fastapi.testclient import TestClient

from clinical.platform_app import app

EXAMPLES = int(os.environ.get("QA_FUZZ_EXAMPLES", "20"))
OUT = os.environ.get("QA_OUT", "/out")

# PUBLIC BY DESIGN: liveness/readiness and the three pre-session auth routes.
PUBLIC = re.compile(r"^/(healthz|readyz)$|^/platform/auth/(login|activate/begin|activate/complete)$")

SCHEMA = schemathesis.openapi.from_dict(app.openapi())
OPS = {}
for _result in SCHEMA.get_all_operations():
    _op = _result.ok()
    if _op is not None:
        OPS[f"{_op.method.upper()} {_op.path}"] = _op

client = TestClient(app, base_url="https://testserver", raise_server_exceptions=False)

leaks: list[dict] = []
server_errors: list[dict] = []
public_seen: list[str] = []
codes: dict[int, int] = {}
counter = {"sent": 0}


def make_runner(op, label, is_public):
    @settings(
        max_examples=EXAMPLES, deadline=None, derandomize=True, database=None, suppress_health_check=list(HealthCheck)
    )
    @given(data=st.data())
    def run(data):
        mode = data.draw(st.sampled_from([GenerationMode.POSITIVE, GenerationMode.NEGATIVE]), label="mode")
        case = data.draw(op.as_strategy(generation_mode=mode), label="case")
        kw = case.as_transport_kwargs(base_url="https://testserver")
        kw.pop("base_url", None)
        # Send NO platform cookie. Any cookie the generator invented is dropped, so the question stays
        # "what does this route do for an unauthenticated caller", not "how does it parse a junk cookie".
        kw.pop("cookies", None)
        kw["headers"] = {k: v for k, v in (kw.get("headers") or {}).items() if k.lower() != "cookie"}
        try:
            response = client.request(**kw)
        except Exception as exc:  # noqa: BLE001 - an exception escaping the app is itself a finding
            server_errors.append(
                {"op": label, "mode": mode.value, "raised": type(exc).__name__ + ": " + str(exc)[:200]}
            )
            return
        counter["sent"] += 1
        codes[response.status_code] = codes.get(response.status_code, 0) + 1
        if is_public:
            return
        if response.status_code >= 500:
            server_errors.append(
                {"op": label, "mode": mode.value, "status": response.status_code, "body": response.text[:200]}
            )
        elif response.status_code < 400:
            leaks.append(
                {
                    "op": label,
                    "mode": mode.value,
                    "status": response.status_code,
                    "request": f"{kw['method']} {kw['url']}",
                    "body": response.text[:300],
                }
            )

    return run


for _label, _o in sorted(OPS.items()):
    if _label.split(" ", 1)[1].startswith(("/docs", "/redoc", "/openapi")):
        continue
    _is_public = bool(PUBLIC.search(_o.path))
    if _is_public:
        public_seen.append(_label)
    make_runner(_o, _label, _is_public)()

protected = len([label for label in OPS if not PUBLIC.search(OPS[label].path)])
summary = {
    "operations_in_schema": len(OPS),
    "protected_operations": protected,
    "public_by_design": sorted(public_seen),
    "requests_sent": counter["sent"],
    "examples_per_operation": EXAMPLES,
    "status_code_histogram": {str(k): v for k, v in sorted(codes.items())},
    "unauthenticated_successes_on_protected_routes": leaks,
    "server_errors_on_protected_routes": server_errors,
}
os.makedirs(OUT, exist_ok=True)
with open(os.path.join(OUT, "platform_fuzz.json"), "w", encoding="utf-8") as fh:
    json.dump(summary, fh, indent=1)

print(json.dumps({k: v for k, v in summary.items() if k != "public_by_design"}, indent=1)[:2500])
print("\nPUBLIC BY DESIGN (excluded from the verdicts):")
for p in sorted(public_seen):
    print("  ", p)
print(
    f"\nVERDICT: leaks={len(leaks)} server_errors={len(server_errors)} over {counter['sent']} unauthenticated requests"
)
