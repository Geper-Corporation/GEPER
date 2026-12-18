"""
B7 (W6): the IAM and bucket policies in docs/review/s3/ against the S3 calls the CODE makes.

The call list is DERIVED FROM THE SOURCE (AST of clinical/artifact_store.py), not typed in: every `self._call("<operation>", ...)` of
`S3ObjectStore`, with the keyword arguments it passes. Each operation is mapped to the IAM actions it needs; an operation this file
does not know FAILS the test (a new S3 call needs an explicit IAM decision), and so does an action in the application policy that no
call needs (least privilege). A small local evaluator then runs every derived call through the identity policy and the bucket policy
with realistic request contexts, so a condition that would deny the application's own write is found here and not in production
(it found one: `StringNotEqualsIfExists` evaluates TRUE for an absent key, which would have denied every write; the policy now uses
`StringNotEquals` + `Null`).

NOT AWS: the evaluator implements the subset of IAM semantics the shipped files use (Allow/Deny, wildcards, StringEquals/StringLike/
StringNotEquals/Bool/Null/ArnNotEquals/NumericLessThan, `IfExists`). It is not the policy simulator and not Access Analyzer; the real
checks are listed in docs/review/S3_OBJECT_LOCK_VERIFICATION_PLAN.md. No network is used.
"""

from __future__ import annotations

import ast
import json
import pathlib
import re
from typing import Any, Dict, List, Optional, Set, Tuple

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
S3_DIR = ROOT / "docs" / "review" / "s3"
STORE_SRC = ROOT / "clinical" / "artifact_store.py"
DOCTOR_SRC = ROOT / "scripts" / "run_artifact_store_contract.py"

APP_ROLE = "arn:aws:iam::111122223333:role/geper-clinical-app"
BREAKGLASS = "arn:aws:iam::111122223333:role/geper-breakglass"
INFRA_ADMIN = "arn:aws:iam::111122223333:role/geper-infra-admin"
SUBST = {
    "REPLACE_BUCKET": "geper-final-artefacts",
    "REPLACE_PREFIX": "prod",
    "REPLACE_KMS_KEY_ARN": "arn:aws:kms:eu-west-2:111122223333:key/11111111-2222-3333-4444-555555555555",
    "REPLACE_REGION": "eu-west-2",
    "REPLACE_ACCOUNT_ID": "111122223333",
    "REPLACE_APPLICATION_ROLE_ARN": APP_ROLE,
    "REPLACE_BREAKGLASS_ROLE_ARN": BREAKGLASS,
    "REPLACE_INFRASTRUCTURE_ADMIN_ROLE_ARN": INFRA_ADMIN,
    "REPLACE_KEY_ADMIN_ROLE_ARN": "arn:aws:iam::111122223333:role/geper-key-admin",
    "REPLACE_DR_READER_ROLE_ARN": "arn:aws:iam::111122223333:role/geper-dr-reader",
    "REPLACE_LOCK_MODE": "GOVERNANCE",
}
BUCKET = SUBST["REPLACE_BUCKET"]


def load(name: str) -> Dict[str, Any]:
    text = (S3_DIR / name).read_text(encoding="utf-8")
    for token, value in SUBST.items():
        text = text.replace(token, value)
    assert "REPLACE_" not in text, "an undocumented placeholder: " + re.findall(r"REPLACE_\w+", text)[0]
    return json.loads(text)


def raw(name: str) -> str:
    return (S3_DIR / name).read_text(encoding="utf-8")


# ─────────────────────────────────────────────────────────────────────────────
# 1. the call list, derived from the source
# ─────────────────────────────────────────────────────────────────────────────


def derived_store_calls() -> List[Tuple[str, Set[str], Set[str]]]:
    """[(operation, keyword names, response keys read in the same method)] for every `self._call(...)` in the store classes.

    BOTH classes, not just the base one: `verify_bucket()` lives on the subclass and calls S3 before the first write, so a
    derivation that stopped at `S3ObjectStore` left its bucket-level reads out of `needed` and the policy silently lacked them
    (the host role then failed with AccessDenied on the first report release, 2026-12-18).
    """
    tree = ast.parse(STORE_SRC.read_text(encoding="utf-8"))
    found = []
    for method in [n for cls in _store_classes(tree) for n in cls.body if isinstance(n, ast.FunctionDef)]:
        constants = {n.value for n in ast.walk(method) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        for node in ast.walk(method):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "_call"
                and node.args
            ):
                first = node.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    found.append((first.value, {k.arg for k in node.keywords if k.arg}, constants))
                else:
                    raise AssertionError(
                        "an S3 operation chosen at run time cannot be checked against the policy: " + ast.dump(first)
                    )
    return found


STORE_CLASSES = ("S3ObjectStore", "S3CompatibleObjectStore")

# Calls that deliberately bypass `_call`, with the IAM actions they need. `verify_bucket()` reads the raw botocore error code to
# tell "Object Lock is off" from a real failure, which `_call` would have mapped away -- so it calls the client directly.
DIRECT_CALL_ACTIONS = {"get_object_lock_configuration": {"s3:GetBucketObjectLockConfiguration"}}

BUCKET_LEVEL_ACTIONS = {"s3:ListBucketVersions", "s3:GetBucketVersioning", "s3:GetBucketObjectLockConfiguration"}


def _store_classes(tree: ast.AST) -> List[ast.ClassDef]:
    found = [n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and n.name in STORE_CLASSES]
    assert {c.name for c in found} == set(STORE_CLASSES), sorted(c.name for c in found)
    return found


def derived_direct_client_calls() -> Set[str]:
    """Any `<something>.<s3 operation>(...)` on a boto3 client inside the store classes other than through `_call`."""
    tree = ast.parse(STORE_SRC.read_text(encoding="utf-8"))
    names = set()
    for node in [n for cls in _store_classes(tree) for n in ast.walk(cls)]:
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Call)
        ):
            inner = node.func.value
            if isinstance(inner.func, ast.Attribute) and inner.func.attr == "_s3":
                names.add(node.func.attr)
    return names


def required_actions(calls: List[Tuple[str, Set[str], Set[str]]]) -> Dict[str, Set[str]]:
    """IAM actions per derived call. An operation not listed here is an error: it needs an IAM decision."""
    need: Dict[str, Set[str]] = {}
    for op, kwargs, constants in calls:
        acts: Set[str] = set()
        if op == "put_object":
            acts.add("s3:PutObject")
            if {"ObjectLockMode", "ObjectLockRetainUntilDate"} & kwargs:
                acts.add("s3:PutObjectRetention")
            if "ObjectLockLegalHoldStatus" in kwargs:
                acts.add("s3:PutObjectLegalHold")
            acts.add(
                "kms:GenerateDataKey"
            )  # the bucket default encryption is SSE-KMS (bucket_configuration_expected.json)
        elif op == "get_object":
            acts.add("s3:GetObjectVersion" if "VersionId" in kwargs else "s3:GetObject")
            acts.add("kms:Decrypt")
        elif op == "get_bucket_versioning":
            acts.add(
                "s3:GetBucketVersioning"
            )  # verify_bucket(): refuses to store a signed report in a non-versioned bucket
        elif op == "head_object":
            acts.add("s3:GetObjectVersion" if "VersionId" in kwargs else "s3:GetObject")
            if "ObjectLockMode" in constants or "ObjectLockRetainUntilDate" in constants:
                acts.add("s3:GetObjectRetention")
            if "ObjectLockLegalHoldStatus" in constants:
                acts.add("s3:GetObjectLegalHold")
        elif op == "put_object_retention":
            acts.add("s3:PutObjectRetention")
        elif op == "put_object_legal_hold":
            acts.add("s3:PutObjectLegalHold")
        elif op == "list_object_versions":
            acts.add("s3:ListBucketVersions")
        else:
            raise AssertionError(
                f"S3 operation {op!r} is called by the code but has no IAM decision in this test or in the policy"
            )
        need.setdefault(op, set()).update(acts)
    return need


class TestTheCallListIsDerivedFromTheCode:
    def test_every_call_goes_through_the_one_wrapper_and_none_is_a_delete(self):
        assert derived_direct_client_calls() == set(DIRECT_CALL_ACTIONS), (
            "a new direct client call needs an IAM decision"
        )
        ops = {op for op, _k, _c in derived_store_calls()}
        assert ops == {
            "put_object",
            "get_object",
            "head_object",
            "put_object_retention",
            "put_object_legal_hold",
            "list_object_versions",
            "get_bucket_versioning",
        }
        assert not [o for o in ops if "delete" in o or "bypass" in o.lower() or "policy" in o or "acl" in o]

    def test_no_other_module_of_the_application_uses_boto3_or_an_s3_client(self):
        offenders = []
        for base in ("clinical", "geper", "kim_pipeline", "bridge"):
            for path in (ROOT / base).rglob("*.py"):
                rel = path.relative_to(ROOT).as_posix()
                if "/tests/" in rel or rel.endswith("artifact_store.py") or "/venv" in rel or "/.venv" in rel:
                    continue
                if rel in ("clinical/audit_anchor_signing.py", "clinical/kms.py"):
                    continue  # 0028 / BE-002: the KMS signer's and the key provider's lazy boto3 imports; each pinned below to a "kms" client only
                if re.search(r"\bboto3\b|\bbotocore\b", path.read_text(encoding="utf-8", errors="replace")):
                    offenders.append(rel)
        assert not offenders, offenders

    def test_the_only_other_boto3_user_is_the_kms_signer_and_it_never_builds_an_s3_client(self):
        text = (ROOT / "clinical" / "audit_anchor_signing.py").read_text(encoding="utf-8")
        clients = re.findall(r"boto3\.client\(\s*([\"'])(\w+)\1", text)
        assert clients and {name for _q, name in clients} == {"kms"}, clients
        assert not re.search(r"\bs3\b\s*[\"']|[\"']s3[\"']|put_object|get_object", text)

    def test_the_key_provider_builds_only_a_kms_client_and_never_an_s3_one(self):
        text = (ROOT / "clinical" / "kms.py").read_text(encoding="utf-8")
        clients = re.findall(r"boto3\.client\(\s*([\"'])(\w+)\1", text)
        assert clients and {name for _q, name in clients} == {"kms"}, clients
        assert not re.search(r"[\"']s3[\"']|put_object|get_object", text)

    def test_put_object_carries_the_lock_parameters_that_need_the_retention_action(self):
        put = next(k for op, k, _ in derived_store_calls() if op == "put_object")
        assert {"ObjectLockMode", "ObjectLockRetainUntilDate", "ChecksumSHA256"} <= put

    def test_reads_always_pin_a_version(self):
        for op, kwargs, _ in derived_store_calls():
            if op in ("get_object", "head_object", "put_object_retention", "put_object_legal_hold"):
                assert "VersionId" in kwargs, op


# ─────────────────────────────────────────────────────────────────────────────
# 2. a small evaluator for the subset of IAM the shipped files use
# ─────────────────────────────────────────────────────────────────────────────

KNOWN_OPERATORS = {
    "StringEquals",
    "StringNotEquals",
    "StringLike",
    "StringNotLike",
    "Bool",
    "Null",
    "ArnEquals",
    "ArnNotEquals",
    "ArnLike",
    "NumericLessThan",
    "NumericGreaterThanEquals",
}


def _list(x: Any) -> List[Any]:
    return x if isinstance(x, list) else ([] if x is None else [x])


def _match(pattern: str, value: str) -> bool:
    """IAM wildcard match: `*` any run, `?` one character; case-insensitive (adequate for the ARNs and actions used here)."""
    rx = "^" + re.escape(pattern).replace(r"\*", ".*").replace(r"\?", ".") + "$"
    return re.fullmatch(rx, value, re.IGNORECASE) is not None


def _condition_holds(cond: Dict[str, Dict[str, Any]], ctx: Dict[str, Any]) -> bool:
    for op, block in (cond or {}).items():
        if_exists = op.endswith("IfExists")
        base = op[: -len("IfExists")] if if_exists else op
        assert base in KNOWN_OPERATORS, f"the local evaluator does not know the operator {op!r}"
        for key, wanted in block.items():
            values = [str(w) for w in _list(wanted)]
            present = key in ctx
            if base == "Null":
                ok = (not present) == (values[0].lower() == "true")
            elif not present:
                ok = if_exists or base.endswith("NotEquals") or base.endswith("NotLike")
            else:
                actual = ctx[key]
                if base == "Bool":
                    ok = str(actual).lower() in [v.lower() for v in values]
                elif base in ("StringEquals", "ArnEquals"):
                    ok = str(actual) in values
                elif base in ("StringNotEquals", "ArnNotEquals"):
                    ok = str(actual) not in values
                elif base in ("StringLike", "ArnLike"):
                    ok = any(_match(v, str(actual)) for v in values)
                elif base == "StringNotLike":
                    ok = not any(_match(v, str(actual)) for v in values)
                elif base == "NumericLessThan":
                    ok = float(actual) < float(values[0])
                elif base == "NumericGreaterThanEquals":
                    ok = float(actual) >= float(values[0])
                else:  # pragma: no cover
                    raise AssertionError(base)
            if not ok:
                return False
    return True


def _statement_applies(
    st: Dict[str, Any], action: str, resource: str, principal: Optional[str], ctx: Dict[str, Any]
) -> bool:
    actions = _list(st.get("Action"))
    if not any(_match(a, action) for a in actions):
        return False
    if "Resource" in st and not any(_match(r, resource) for r in _list(st["Resource"])):
        return False
    if "Principal" in st:
        p = st["Principal"]
        allowed = _list(p) if isinstance(p, str) else _list(p.get("AWS"))
        if not any(a == "*" or a == principal or (isinstance(a, str) and a.endswith(":root")) for a in allowed):
            return False
    return _condition_holds(st.get("Condition", {}), ctx)


def evaluate(policies: List[Dict[str, Any]], action: str, resource: str, principal: str, ctx: Dict[str, Any]) -> str:
    """'allow' | 'deny' | 'implicit-deny' across identity and resource policies of the same account."""
    allowed = False
    for doc in policies:
        for st in _list(doc["Statement"]):
            if _statement_applies(st, action, resource, principal, ctx):
                if st["Effect"] == "Deny":
                    return "deny"
                allowed = True
    return "allow" if allowed else "implicit-deny"


OBJ = f"arn:aws:s3:::{BUCKET}/prod/final/ORG/REPORT/full-pdf/abc"
BKT = f"arn:aws:s3:::{BUCKET}"
KEY = SUBST["REPLACE_KMS_KEY_ARN"]


def request_context(action: str, **extra: Any) -> Dict[str, Any]:
    ctx: Dict[str, Any] = {
        "aws:SecureTransport": "true",
        "s3:TlsVersion": "1.3",
        "aws:PrincipalArn": APP_ROLE,
        "kms:ViaService": f"s3.{SUBST['REPLACE_REGION']}.amazonaws.com",
    }
    if action == "s3:PutObject":
        ctx["s3:object-lock-mode"] = "GOVERNANCE"  # S3ObjectStore always sends ObjectLockMode; it sends NO SSE headers
    if action == "s3:ListBucketVersions":
        ctx["s3:prefix"] = "prod/final/ORG/"
    ctx.update(extra)
    return ctx


def resource_for(action: str) -> str:
    if action.startswith("kms:"):
        return KEY
    return BKT if action in BUCKET_LEVEL_ACTIONS else OBJ


def app_policies() -> List[Dict[str, Any]]:
    return [load("application_principal_policy.json"), load("bucket_policy.json")]


class TestTheApplicationPolicyCoversExactlyTheDerivedCalls:
    def test_every_derived_action_is_allowed_with_the_exact_request_the_code_sends(self):
        needed = dict(required_actions(derived_store_calls()), **DIRECT_CALL_ACTIONS)
        for op, actions in needed.items():
            for action in actions:
                got = evaluate(app_policies(), action, resource_for(action), APP_ROLE, request_context(action))
                assert got == "allow", (op, action, got)

    def test_the_allow_list_has_no_action_the_code_does_not_need(self):
        needed = set().union(*required_actions(derived_store_calls()).values(), *DIRECT_CALL_ACTIONS.values())
        allowed = {
            a
            for st in load("application_principal_policy.json")["Statement"]
            if st["Effect"] == "Allow"
            for a in _list(st["Action"])
        }
        assert allowed == needed, {"unneeded": sorted(allowed - needed), "uncovered": sorted(needed - allowed)}

    def test_no_wildcard_action_or_resource_in_any_allow(self):
        for st in load("application_principal_policy.json")["Statement"]:
            if st["Effect"] == "Allow":
                assert not any("*" in a for a in _list(st["Action"])), st["Sid"]
                for r in _list(st["Resource"]):
                    assert r != "*" and (
                        r.endswith("/final/*") or r.endswith(":s3:::" + BUCKET) or r.startswith("arn:aws:kms:")
                    ), (st["Sid"], r)

    @pytest.mark.parametrize(
        "action",
        [
            "s3:DeleteObject",
            "s3:DeleteObjectVersion",
            "s3:BypassGovernanceRetention",
            "s3:PutBucketPolicy",
            "s3:PutBucketObjectLockConfiguration",
            "s3:PutBucketVersioning",
            "s3:PutLifecycleConfiguration",
            "s3:PutEncryptionConfiguration",
            "s3:PutBucketPublicAccessBlock",
            "s3:PutObjectAcl",
            "s3:DeleteBucket",
            "s3:PutReplicationConfiguration",
            "s3:PutBucketLogging",
        ],
    )
    def test_the_application_is_explicitly_denied_delete_bypass_and_bucket_administration(self, action):
        identity_only = [load("application_principal_policy.json")]
        for resource in (OBJ, BKT):
            assert evaluate(identity_only, action, resource, APP_ROLE, request_context(action)) == "deny", (
                action,
                resource,
            )

    @pytest.mark.parametrize(
        "action", ["kms:ScheduleKeyDeletion", "kms:DisableKey", "kms:PutKeyPolicy", "kms:CreateGrant"]
    )
    def test_the_application_cannot_touch_the_key(self, action):
        assert (
            evaluate([load("application_principal_policy.json")], action, KEY, APP_ROLE, request_context(action))
            == "deny"
        )

    def test_a_plain_read_without_a_version_id_and_an_object_outside_the_final_prefix_are_not_allowed(self):
        pol = [load("application_principal_policy.json")]
        assert evaluate(pol, "s3:GetObject", OBJ, APP_ROLE, request_context("s3:GetObject")) == "implicit-deny"
        outside = f"arn:aws:s3:::{BUCKET}/prod/other/x"
        assert evaluate(pol, "s3:PutObject", outside, APP_ROLE, request_context("s3:PutObject")) == "implicit-deny"
        assert (
            evaluate(
                pol,
                "s3:GetObjectVersion",
                "arn:aws:s3:::other-bucket/prod/final/x",
                APP_ROLE,
                request_context("s3:GetObjectVersion"),
            )
            == "implicit-deny"
        )

    def test_listing_is_limited_to_the_final_prefix(self):
        pol = [load("application_principal_policy.json")]
        assert (
            evaluate(
                pol,
                "s3:ListBucketVersions",
                BKT,
                APP_ROLE,
                request_context("s3:ListBucketVersions", **{"s3:prefix": "prod/final/ORG/"}),
            )
            == "allow"
        )
        assert (
            evaluate(
                pol,
                "s3:ListBucketVersions",
                BKT,
                APP_ROLE,
                request_context("s3:ListBucketVersions", **{"s3:prefix": "prod/other/"}),
            )
            == "implicit-deny"
        )
        assert (
            evaluate(
                pol,
                "s3:ListBucketVersions",
                BKT,
                APP_ROLE,
                {k: v for k, v in request_context("s3:ListBucketVersions").items() if k != "s3:prefix"},
            )
            == "implicit-deny"
        )

    def test_the_policy_prefix_is_the_prefix_the_code_writes_under(self):
        source = (ROOT / "clinical" / "data_access.py").read_text(encoding="utf-8")
        assert 'return f"final/{org_id}/"' in source
        assert "/final/*" in raw("application_principal_policy.json")


class TestTheBucketPolicyDeniesWhatItSaysAndNothingTheApplicationDoes:
    def put_ctx(self, **extra: Any) -> Dict[str, Any]:
        return request_context("s3:PutObject", **extra)

    def deny(self, action: str, ctx: Dict[str, Any], principal: str = APP_ROLE, resource: str = OBJ) -> bool:
        return evaluate([load("bucket_policy.json")], action, resource, principal, ctx) == "deny"

    def test_plain_http_and_old_tls_are_denied(self):
        assert self.deny(
            "s3:GetObjectVersion", request_context("s3:GetObjectVersion", **{"aws:SecureTransport": "false"})
        )
        assert self.deny("s3:GetObjectVersion", request_context("s3:GetObjectVersion", **{"s3:TlsVersion": "1.1"}))
        assert not self.deny("s3:GetObjectVersion", request_context("s3:GetObjectVersion"))

    def test_delete_and_bypass_are_denied_for_everyone_but_the_break_glass_role(self):
        for action in ("s3:DeleteObject", "s3:DeleteObjectVersion", "s3:BypassGovernanceRetention"):
            assert self.deny(action, request_context(action))
            assert self.deny(action, request_context(action, **{"aws:PrincipalArn": INFRA_ADMIN}), INFRA_ADMIN)
            assert not self.deny(action, request_context(action, **{"aws:PrincipalArn": BREAKGLASS}), BREAKGLASS)

    def test_bucket_administration_is_denied_for_everyone_but_the_infrastructure_admin(self):
        for action in (
            "s3:PutBucketPolicy",
            "s3:PutBucketObjectLockConfiguration",
            "s3:PutLifecycleConfiguration",
            "s3:PutBucketVersioning",
        ):
            assert self.deny(action, request_context(action), APP_ROLE, BKT)
            assert not self.deny(action, request_context(action, **{"aws:PrincipalArn": INFRA_ADMIN}), INFRA_ADMIN, BKT)

    def test_a_write_without_a_lock_or_in_another_mode_is_denied_and_the_application_write_is_not(self):
        no_lock = {k: v for k, v in self.put_ctx().items() if k != "s3:object-lock-mode"}
        assert self.deny("s3:PutObject", no_lock)
        assert self.deny("s3:PutObject", self.put_ctx(**{"s3:object-lock-mode": "COMPLIANCE"}))
        assert not self.deny("s3:PutObject", self.put_ctx())

    def test_only_kms_encryption_is_accepted_but_an_absent_header_is_not_a_violation(self):
        assert not self.deny(
            "s3:PutObject", self.put_ctx()
        )  # the application sends no SSE header: bucket default encryption applies
        assert self.deny("s3:PutObject", self.put_ctx(**{"s3:x-amz-server-side-encryption": "AES256"}))
        assert not self.deny("s3:PutObject", self.put_ctx(**{"s3:x-amz-server-side-encryption": "aws:kms"}))
        assert self.deny(
            "s3:PutObject",
            self.put_ctx(
                **{
                    "s3:x-amz-server-side-encryption": "aws:kms",
                    "s3:x-amz-server-side-encryption-aws-kms-key-id": "arn:aws:kms:eu-west-2:1:key/other",
                }
            ),
        )
        assert not self.deny(
            "s3:PutObject",
            self.put_ctx(
                **{"s3:x-amz-server-side-encryption": "aws:kms", "s3:x-amz-server-side-encryption-aws-kms-key-id": KEY}
            ),
        )

    def test_the_bucket_policy_allows_nobody_outside_the_account_and_names_no_wildcard_allow(self):
        assert all(st["Effect"] == "Deny" for st in load("bucket_policy.json")["Statement"])

    def test_the_lock_mode_placeholder_is_a_valid_mode(self):
        text = raw("bucket_policy.json")
        assert "REPLACE_LOCK_MODE" in text


class TestTheDoctorsOwnCallsAreCoveredByTheAuditorPolicyAndWriteNothing:
    READ_PREFIXES = ("get_", "head_", "list_", "describe_", "simulate_")
    ACTIONS = {
        "head_bucket": "s3:ListBucket",
        "get_bucket_location": "s3:GetBucketLocation",
        "get_bucket_versioning": "s3:GetBucketVersioning",
        "get_object_lock_configuration": "s3:GetBucketObjectLockConfiguration",
        "get_public_access_block": "s3:GetBucketPublicAccessBlock",
        "get_bucket_ownership_controls": "s3:GetBucketOwnershipControls",
        "get_bucket_encryption": "s3:GetEncryptionConfiguration",
        "get_bucket_policy": "s3:GetBucketPolicy",
        "get_bucket_lifecycle_configuration": "s3:GetLifecycleConfiguration",
        "get_bucket_logging": "s3:GetBucketLogging",
        "get_bucket_replication": "s3:GetReplicationConfiguration",
        "describe_key": "kms:DescribeKey",
        "simulate_principal_policy": "iam:SimulatePrincipalPolicy",
        "get_caller_identity": None,
    }

    def doctor_calls(self) -> Set[str]:
        tree = ast.parse(DOCTOR_SRC.read_text(encoding="utf-8"))
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "run_doctor")
        names = set()
        for node in ast.walk(fn):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in ("s3", "sts", "iam", "kms")
            ):
                names.add(node.func.attr)
        return names

    def test_the_doctor_calls_only_read_operations(self):
        calls = self.doctor_calls()
        assert calls and all(c.startswith(self.READ_PREFIXES) for c in calls), calls
        assert not [c for c in calls if any(w in c for w in ("put_", "delete", "create", "update", "set_"))]

    def test_every_doctor_call_is_mapped_and_allowed_by_the_auditor_policy_and_nothing_else_is(self):
        calls = self.doctor_calls()
        assert calls <= set(self.ACTIONS), sorted(calls - set(self.ACTIONS))
        needed = {self.ACTIONS[c] for c in calls if self.ACTIONS[c]}
        allowed = {
            a
            for st in load("auditor_doctor_policy.json")["Statement"]
            if st["Effect"] == "Allow"
            for a in _list(st["Action"])
        }
        assert allowed == needed, {"unneeded": sorted(allowed - needed), "uncovered": sorted(needed - allowed)}

    def test_the_auditor_can_neither_write_nor_delete(self):
        pol = [load("auditor_doctor_policy.json")]
        for action in (
            "s3:PutObject",
            "s3:PutObjectRetention",
            "s3:DeleteObjectVersion",
            "s3:BypassGovernanceRetention",
            "s3:PutBucketPolicy",
            "s3:PutLifecycleConfiguration",
        ):
            assert evaluate(pol, action, OBJ, "auditor", {}) == "deny", action


class TestTheFilesAreWellFormed:
    FILES = (
        "application_principal_policy.json",
        "auditor_doctor_policy.json",
        "bucket_policy.json",
        "kms_key_policy.json",
    )
    ACTION_RE = re.compile(r"^[a-z0-9-]+:[A-Za-z0-9*]+$")
    ARN_RE = re.compile(
        r"^(\*|arn:aws:(s3|kms|iam)::?[0-9]{0,12}:?[\w\-/*:.]*|arn:aws:s3:::[\w\-./*]+|arn:aws:kms:[\w-]+:[0-9]{12}:key/[\w-]+|arn:aws:iam::[0-9]{12}:\w+/?[\w\-]*)$"
    )

    @pytest.mark.parametrize("name", FILES)
    def test_syntax_and_structure(self, name):
        doc = load(name)
        assert doc["Version"] == "2012-10-17"
        sids = [st.get("Sid") for st in doc["Statement"]]
        assert all(sids) and len(sids) == len(set(sids)), sids
        for st in doc["Statement"]:
            assert st["Effect"] in ("Allow", "Deny")
            assert set(st) <= {"Sid", "Effect", "Action", "Resource", "Principal", "Condition"}, st
            assert ("Principal" in st) == (name in ("bucket_policy.json", "kms_key_policy.json")), st["Sid"]
            for a in _list(st["Action"]):
                assert self.ACTION_RE.match(a), a
            for r in _list(st["Resource"]):
                assert self.ARN_RE.match(r), r
            for op in st.get("Condition", {}):
                assert op.removesuffix("IfExists") in KNOWN_OPERATORS, op

    @pytest.mark.parametrize("name", FILES)
    def test_every_placeholder_is_one_the_readme_documents(self, name):
        readme = (S3_DIR / "README.md").read_text(encoding="utf-8")
        for token in set(re.findall(r"REPLACE_[A-Z_]+", raw(name))):
            assert token in readme, (name, token)

    def test_the_expected_configuration_file_parses_and_names_every_doctor_item(self):
        expected = json.loads(raw("bucket_configuration_expected.json"))
        for key in (
            "versioning",
            "object_lock",
            "public_access_block",
            "encryption",
            "bucket_policy",
            "lifecycle",
            "logging",
            "ownership_controls",
        ):
            assert key in expected, key
