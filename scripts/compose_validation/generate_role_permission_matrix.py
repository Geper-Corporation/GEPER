#!/usr/bin/env python3
"""
scripts/compose_validation/generate_role_permission_matrix.py
─────────────────────────────────────────────────────────────
Derives the role x route / act matrix of the GEPER clinical services FROM THE CODE: it imports the real FastAPI apps (`clinical.app`, `clinical.platform_app`;
no database is needed), walks every served route, reads each route's authentication dependency, parses the handler's source to find which `DataAccess` /
`PlatformAccess` methods it calls, and parses `clinical/data_access.py` (and `clinical/platform_access.py`) to find the role gates, step-up checks and
separation-of-duties checks those methods run (following calls to other `self._...` methods up to a bounded depth).

    PYTHONPATH=<repo> python3 scripts/compose_validation/generate_role_permission_matrix.py [--markdown OUT.md] [--json OUT.json] [--update-doc DOC.md]
    PYTHONPATH=<repo> python3 scripts/compose_validation/generate_role_permission_matrix.py --check-isolation-coverage

HOW TO READ THE RESULT. This is a STATIC derivation. A role named for a route is a role the data-layer method (or a helper it calls) requires, as written in
the source. It does not run anything, so it cannot see a rule that is expressed by data (for example "the preparer of a report cannot approve it": that is
reported as a separation-of-duties FLAG on the method, not as a role). Where a method takes its role from a variable it cannot resolve, the cell says `?`.
The generator needs the repository's runtime dependencies (fastapi, pydantic, psycopg ...): run it with the clinical virtual environment.

`--check-isolation-coverage` compares the tenant routes that carry a path parameter with the table `ID_ROUTES` of validate_onboarding_stack.py and exits 1 when a
route is missing from that table (so a new object-carrying route cannot slip past the cross-organisation scenario unnoticed).

No claim of approval or independent assessment is made by this tool or its output.
"""

from __future__ import annotations

import argparse
import ast
import importlib
import inspect
import json
import os
import re
import sys
import textwrap
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

ROLES = [
    "Orderer",
    "Lab technician",
    "Interpreter",
    "Approver",
    "Administrator",
    "Auditor",
    "Legal and Privacy",
    "System",
]
REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DATA_ACCESS = os.path.join(REPO, "clinical", "data_access.py")
PLATFORM_ACCESS = os.path.join(REPO, "clinical", "platform_access.py")

BEGIN, END = "<!-- BEGIN GENERATED: role matrix -->", "<!-- END GENERATED: role matrix -->"


def walk(router: Any) -> Iterable[Any]:
    for route in getattr(router, "routes", []):
        inner = getattr(route, "original_router", None)
        if inner is not None:
            yield from walk(inner)
        else:
            yield route


def dependency_names(dependant: Any, acc: Optional[List[str]] = None) -> List[str]:
    acc = [] if acc is None else acc
    for dep in dependant.dependencies:
        acc.append(getattr(dep.call, "__name__", str(dep.call)))
        dependency_names(dep, acc)
    return acc


def auth_class(deps: List[str], path: str) -> str:
    d = set(deps)
    if "_get_patient_session" in d or "_get_patient_session_password_change_allowed" in d:
        return "patient session"
    if "_get_session" in d:
        return "staff session"
    if "_get_session_password_change_allowed" in d:
        return "staff session (allowed while a forced password change is pending)"
    if "_rate_limit_activation" in d:
        return "none: one-time token in the body (throttled)"
    if "_rate_limit_login" in d:
        return "none: credentials in the body (throttled)"
    if "_cookie" in d:
        return "operator session (platform cookie)"
    return "none"


# ── parsing data_access.py ───────────────────────────────────────────────────────────────────────────────────────────────


class Module:
    def __init__(self, path: str, cls: str) -> None:
        self.tree = ast.parse(open(path, encoding="utf-8").read())
        self.constants: Dict[str, Tuple[str, ...]] = {}
        self.class_constants: Dict[str, Tuple[str, ...]] = {}
        self.methods: Dict[str, ast.FunctionDef] = {}
        for node in self.tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
                value = self._strings(node.value)
                if value is not None:
                    self.constants[node.targets[0].id] = value
            if isinstance(node, ast.ClassDef) and node.name == cls:
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        self.methods[item.name] = item  # type: ignore[assignment]
                    elif (
                        isinstance(item, ast.Assign)
                        and len(item.targets) == 1
                        and isinstance(item.targets[0], ast.Name)
                    ):
                        value = self._strings(item.value)
                        if value is not None:
                            self.class_constants[item.targets[0].id] = value

    def _strings(self, node: ast.AST) -> Optional[Tuple[str, ...]]:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return (node.value,)
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            out: List[str] = []
            for el in node.elts:
                sub = self._strings(el)
                if sub is None:
                    return None
                out.extend(sub)
            return tuple(out)
        if (
            isinstance(node, ast.Call)
            and getattr(node.func, "id", None) in ("frozenset", "tuple", "set", "list")
            and len(node.args) == 1
        ):
            return self._strings(node.args[0])
        if isinstance(node, ast.Name) and node.id in self.constants:
            return self.constants[node.id]
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in ("self", "DataAccess", "cls")
            and node.attr in self.class_constants
        ):
            return self.class_constants[node.attr]
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            a, b = self._strings(node.left), self._strings(node.right)
            return (a + b) if a is not None and b is not None else None
        return None

    def gates(self, name: str, depth: int = 4, seen: Optional[Set[str]] = None) -> Dict[str, Any]:
        seen = set() if seen is None else seen
        result: Dict[str, Any] = {
            "roles": [],
            "any_of": [],
            "unresolved": False,
            "step_up": False,
            "separation": [],
            "self_rules": [],
            "callees": [],
        }
        if name in seen or name not in self.methods or depth < 0:
            return result
        seen.add(name)
        for node in ast.walk(self.methods[name]):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "self"
            ):
                attr = node.func.attr
                if attr == "_require_role" and len(node.args) >= 2:
                    got = self._strings(node.args[1])
                    if got is None:
                        result["unresolved"] = True
                    else:
                        result["roles"].extend(got)
                elif attr == "_require_any_role" and len(node.args) >= 2:
                    got = self._strings(node.args[1])
                    if got is None:
                        result["unresolved"] = True
                    else:
                        result["any_of"].append(list(got))
                elif attr in ("_require_step_up", "_require_step_up_ticket", "_require_any_step_up"):
                    result["step_up"] = True
                elif attr == "_require_approver_is_not_the_preparer":
                    result["separation"].append("preparer of the report cannot approve it")
                elif attr in self.methods and attr not in ("_require_role", "_require_any_role"):
                    sub = self.gates(attr, depth - 1, seen)
                    result["callees"].append(attr)
                    result["roles"].extend(sub["roles"])
                    result["any_of"].extend(sub["any_of"])
                    result["unresolved"] = result["unresolved"] or sub["unresolved"]
                    result["step_up"] = result["step_up"] or sub["step_up"]
                    result["separation"].extend(sub["separation"])
                    result["self_rules"].extend(sub["self_rules"])
            if isinstance(node, ast.Name) and node.id in ("SelfRoleGrantError",):
                result["self_rules"].append("cannot grant oneself Approver")
            if isinstance(node, ast.Name) and node.id in ("LastAdministratorError",):
                result["self_rules"].append("last active Administrator is protected (409 last_administrator)")
            if isinstance(node, ast.Name) and node.id in ("TwoPersonApprovalError",):
                result["separation"].append("two-person approval")
        result["roles"] = sorted(set(result["roles"]))
        result["separation"] = sorted(set(result["separation"]))
        result["self_rules"] = sorted(set(result["self_rules"]))
        return result


def called_methods(fn: Any, known: Set[str]) -> List[str]:
    try:
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    except (OSError, TypeError, SyntaxError):
        return []
    found: List[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in known
            and node.func.attr not in found
        ):
            found.append(node.func.attr)
    return found


def tenant_rows() -> List[Dict[str, Any]]:
    from clinical.app import app

    mod = Module(DATA_ACCESS, "DataAccess")
    rows: List[Dict[str, Any]] = []
    for route in walk(app):
        if not hasattr(route, "dependant"):
            continue
        deps = dependency_names(route.dependant)
        methods = called_methods(route.endpoint, set(mod.methods))
        gates = [mod.gates(m) for m in methods]
        roles = sorted({r for g in gates for r in g["roles"]})
        any_of = [sorted(set(x)) for g in gates for x in g["any_of"]]
        any_roles = sorted({r for grp in any_of for r in grp})
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            rows.append(
                {
                    "method": method,
                    "path": route.path,
                    "auth": auth_class(deps, route.path),
                    "handler": f"{route.endpoint.__module__.split('.')[-1]}.{route.endpoint.__name__}",
                    "data_layer": methods,
                    "roles_all": roles,
                    "roles_any": any_roles,
                    "any_groups": any_of,
                    "unresolved": any(g["unresolved"] for g in gates),
                    "step_up": any(g["step_up"] for g in gates) or "_lazy_authenticator" in deps,
                    "separation": sorted({s for g in gates for s in g["separation"]}),
                    "rules": sorted({s for g in gates for s in g["self_rules"]}),
                    "deprecated": bool(getattr(route, "deprecated", False)),
                }
            )
    rows.sort(key=lambda r: (r["path"], r["method"]))
    return rows


def platform_rows() -> List[Dict[str, Any]]:
    from clinical.platform_app import app

    rows: List[Dict[str, Any]] = []
    src = open(os.path.join(REPO, "clinical", "platform_endpoints.py"), encoding="utf-8").read()
    for route in walk(app):
        if not hasattr(route, "dependant"):
            continue
        deps = dependency_names(route.dependant)
        try:
            body = inspect.getsource(route.endpoint)
        except OSError:
            body = ""
        admin = "support admin" in body or "operator_admin" in body or "require_admin" in body or "_admin(" in body
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            rows.append(
                {
                    "method": method,
                    "path": route.path,
                    "auth": auth_class(deps, route.path),
                    "handler": route.endpoint.__name__,
                    "operator_admin": admin,
                    "step_up": "totp_code" in body,
                    "source_mentions_two_person": "two_person" in body,
                }
            )
    rows.sort(key=lambda r: (r["path"], r["method"]))
    del src
    return rows


# ── rendering ──────────────────────────────────────────────────────────────────────────────────────────────────────────────


def cell(row: Dict[str, Any], role: str) -> str:
    if not row["auth"].startswith("staff"):
        return ""
    if row["unresolved"]:
        return "?"
    if not row["data_layer"] and not row["roles_all"] and not row["roles_any"]:
        return "any"
    mark = ""
    if role in row["roles_all"]:
        mark = "X"
    elif role in row["roles_any"]:
        mark = "x"
    return mark


def render_markdown(tenant: List[Dict[str, Any]], platform: List[Dict[str, Any]]) -> str:
    lines: List[str] = []
    lines.append(
        "### Tenant service: every route, its authentication class, the data-layer methods it calls and the roles those methods require"
    )
    lines.append("")
    lines.append(
        f"Derived from `clinical.app` ({len(tenant)} method+path pairs) by `scripts/compose_validation/generate_role_permission_matrix.py`. "
        "`X` = the role is required (alone, or together with others listed); `x` = the role is one of several accepted by an any-of gate; `any` = a live staff session is enough "
        "(the handler calls no role-gated method, so it acts only on the caller's own account or organisation); `?` = a gate whose role the static reader could not resolve; "
        "blank = not accepted. `step-up` = the act needs a fresh authenticator code (D5). `flags` = separation-of-duty or self-protection rules the method enforces."
    )
    lines.append("")
    head = "| Method | Path | Auth class | Orderer | Lab tech | Interpreter | Approver | Administrator | Auditor | Legal & Privacy | System | step-up | flags |"
    lines.append(head)
    lines.append("|" + "---|" * 13)
    for r in tenant:
        flags = "; ".join(r["separation"] + r["rules"]) + ("; DEPRECATED (D11)" if r["deprecated"] else "")
        cells = " | ".join(cell(r, role) for role in ROLES)
        auth = r["auth"].replace(
            "staff session (allowed while a forced password change is pending)",
            "staff session (also while a password change is pending)",
        )
        lines.append(
            f"| {r['method']} | `{r['path']}` | {auth} | {cells} | {'yes' if r['step_up'] else ''} | {flags.strip('; ')} |"
        )
    lines.append("")
    lines.append("### Platform service: every route and its operator class")
    lines.append("")
    lines.append(
        "`Op` = any active operator session; `Op-admin` = role `support_admin` (before migration 0054 `operator_admin`; the application checks it for reads, the database for every mutator). `step-up` = the body carries a fresh authenticator code. "
        "Whether the two-person rule applies is the route's contract (`docs/review/ONBOARDING_DESIGN.md`, W2.2), listed in the last column when the handler source names it."
    )
    lines.append("")
    lines.append("| Method | Path | Auth class | Op-admin only | step-up | two-person rule named in handler |")
    lines.append("|---|---|---|---|---|---|")
    for r in platform:
        lines.append(
            f"| {r['method']} | `{r['path']}` | {r['auth']} | {'yes' if r['operator_admin'] else ''} | {'yes' if r['step_up'] else ''} | {'yes' if r['source_mentions_two_person'] else ''} |"
        )
    lines.append("")
    # role summary
    lines.append("### Per role: the tenant routes each role can call (by the gates above)")
    lines.append("")
    for role in ROLES:
        mine = [r for r in tenant if cell(r, role) in ("X", "x")]
        lines.append(
            f"* **{role}** ({len(mine)} routes): "
            + (", ".join(f"`{r['method']} {r['path']}`" for r in mine) if mine else "none")
        )
    anyrole = [r for r in tenant if cell(r, "Orderer") == "any"]
    lines.append(
        f"* **Any staff session** ({len(anyrole)} routes, no role gate): "
        + ", ".join(f"`{r['method']} {r['path']}`" for r in anyrole)
    )
    anon = [r for r in tenant if not r["auth"].startswith("staff") and not r["auth"].startswith("patient")]
    lines.append(f"* **No session** ({len(anon)} routes): " + ", ".join(f"`{r['method']} {r['path']}`" for r in anon))
    pat = [r for r in tenant if r["auth"].startswith("patient")]
    lines.append(
        f"* **Patient session** (portal; out of scope of staff administration, {len(pat)} routes): "
        + ", ".join(f"`{r['method']} {r['path']}`" for r in pat)
    )
    return "\n".join(lines) + "\n"


def check_isolation_coverage() -> int:
    sys.path.insert(0, os.path.join(REPO, "scripts", "compose_validation"))
    v = importlib.import_module("validate_onboarding_stack")
    covered = set()
    for method, template, _ in v.ID_ROUTES:
        covered.add((method, re.sub(r"\{\w+\}", "{}", template)))
    # path templates in ID_ROUTES use concrete values for some parameters (role, kind, chromosome name): normalise them against the real routes
    rows = tenant_rows()
    missing: List[str] = []
    for r in rows:
        if "{" not in r["path"] or r["path"].startswith("/portal") or r["path"].startswith("/auth/"):
            continue
        shape = re.sub(r"\{\w+\}", "{}", r["path"])
        hit = any(
            m == r["method"]
            and (
                t == shape
                or re.fullmatch(re.escape(t).replace(r"\{\}", r"[^/]+"), shape.replace("{}", "x"))
                or re.fullmatch(re.escape(shape).replace(r"\{\}", r"[^/]+"), t.replace("{}", "x"))
            )
            for (m, t) in covered
        )
        if not hit:
            missing.append(f"{r['method']} {r['path']}")
    print(
        f"tenant routes carrying a path parameter (portal and /auth excluded): {sum(1 for r in rows if '{' in r['path'] and not r['path'].startswith(('/portal', '/auth/')))}; ID_ROUTES entries: {len(v.ID_ROUTES)}"
    )
    for m in missing:
        print("NOT COVERED by ID_ROUTES:", m)
    print("coverage:", "complete" if not missing else f"{len(missing)} route(s) missing")
    return 1 if missing else 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--markdown")
    parser.add_argument("--json")
    parser.add_argument(
        "--update-doc", help="rewrite the block between the BEGIN/END GENERATED markers of this Markdown file"
    )
    parser.add_argument("--check-isolation-coverage", action="store_true")
    args = parser.parse_args(argv)
    sys.path.insert(0, REPO)
    if args.check_isolation_coverage:
        return check_isolation_coverage()
    tenant, platform = tenant_rows(), platform_rows()
    md = render_markdown(tenant, platform)
    if args.markdown:
        open(args.markdown, "w", encoding="utf-8").write(md)
    if args.json:
        json.dump({"tenant": tenant, "platform": platform}, open(args.json, "w"), indent=1)
    if args.update_doc:
        text = open(args.update_doc, encoding="utf-8").read()
        if BEGIN not in text or END not in text:
            print(f"{args.update_doc} has no generated block markers", file=sys.stderr)
            return 2
        head, rest = text.split(BEGIN, 1)
        _, tail = rest.split(END, 1)
        open(args.update_doc, "w", encoding="utf-8").write(head + BEGIN + "\n\n" + md + "\n" + END + tail)
    if not (args.markdown or args.json or args.update_doc):
        sys.stdout.write(md)
    print(f"tenant routes: {len(tenant)}; platform routes: {len(platform)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
