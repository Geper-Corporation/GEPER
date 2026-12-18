#!/usr/bin/env python3
"""
deployment/aws/render_policies.py
─────────────────────────────────
Fills in the REVIEWED least-privilege policies of docs/review/s3/ for one AWS account, and adds the two documents the EC2 host's own
role needs, so the developer applies files that were reviewed instead of writing IAM by hand (docs/AWS_DEPLOYMENT.md, step 2).

    python3 -I deployment/aws/render_policies.py --out ./aws-policies \\
        --account-id 123456789012 --region ap-south-1 \\
        --bucket geper-demo-reports-ap-south-1-123456789012 --prefix geper --lock-mode GOVERNANCE \\
        --kms-key-arn arn:aws:kms:ap-south-1:123456789012:key/KEY-ID \\
        --app-role-name geper-ec2-host --admin-principal-arn arn:aws:iam::123456789012:role/Admin \\
        --backup-bucket geper-demo-backups-ap-south-1-123456789012 --secrets-prefix geper/demo

It writes, and never overwrites (a new --out each time):
  bucket_policy.json         the report bucket's policy (TLS only, delete/bypass only for the break-glass principal, writes must carry the lock mode)
  kms_key_policy.json        the report key's policy (the host role uses it only through S3)
  auditor_doctor_policy.json read-only checks for scripts/run_artifact_store_contract.py doctor
  host_role_trust.json       lets EC2 assume the host role
  host_role_policy.json      the host role: exactly the S3 calls of the report store (docs/review/s3/README.md), plus READ of the secrets under
                             --secrets-prefix, plus PUT-only into the backup bucket (it can neither read nor delete a backup)
It calls nothing, creates nothing and needs no credential. Every REPLACE_ placeholder must be filled or it exits 1 naming it.

--admin-principal-arn stands in for the four separate roles the review asks for in production (break-glass, infrastructure admin, key
admin, disaster-recovery reader). That is acceptable for the synthetic demo; for real patients pass the four separately
(--breakglass-role-arn, --infra-admin-role-arn, --key-admin-role-arn, --dr-reader-role-arn). The principal must already exist, or AWS
refuses the key and bucket policies.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional

REPO = Path(__file__).resolve().parents[2]
REVIEW = REPO / "docs" / "review" / "s3"
REVIEWED = ("bucket_policy.json", "kms_key_policy.json", "auditor_doctor_policy.json")
APP_POLICY = "application_principal_policy.json"
PLACEHOLDER = re.compile(r"REPLACE_[A-Z_]+")

ACCOUNT = re.compile(r"^\d{12}$")
REGION = re.compile(r"^[a-z]{2}-[a-z]+-\d$")
BUCKET = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
PREFIX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,62}$")
ARN = re.compile(r"^arn:aws:[a-z0-9-]+:[a-z0-9-]*:\d{12}:[A-Za-z0-9_+=,.@:/-]+$")
ROLE_NAME = re.compile(r"^[A-Za-z0-9_+=,.@-]{1,64}$")
SECRETS_PREFIX = re.compile(r"^[A-Za-z0-9_+=.@-]+(/[A-Za-z0-9_+=.@-]+)*$")


class RenderError(Exception):
    pass


def _check(name: str, value: str, pattern: "re.Pattern[str]") -> str:
    if not pattern.match(value or ""):
        raise RenderError(f"{name} is not valid: {value!r}")
    return value


def substitute(text: str, values: Dict[str, str], prefix: str) -> str:
    if not prefix:
        # docs/review/s3/README.md: with an empty prefix, remove `REPLACE_PREFIX/` from the resources and the s3:prefix condition.
        text = text.replace("REPLACE_PREFIX/", "")
    for key, value in values.items():
        text = text.replace(key, value)
    left = sorted(set(PLACEHOLDER.findall(text)))
    if left:
        raise RenderError("unfilled placeholders: " + ", ".join(left))
    return text


def host_role_policy(app_policy: dict, args: argparse.Namespace) -> dict:
    statements: List[dict] = list(app_policy["Statement"])
    statements.append(
        {
            "Sid": "ReadOnlyTheGeperSecrets",
            "Effect": "Allow",
            "Action": ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"],
            "Resource": f"arn:aws:secretsmanager:{args.region}:{args.account_id}:secret:{args.secrets_prefix}/*",
        }
    )
    statements.append(
        {
            "Sid": "ListSecretNamesForPull",
            "Effect": "Allow",
            "Action": "secretsmanager:ListSecrets",
            "Resource": "*",
        }
    )
    if args.backup_bucket:
        statements.append(
            {
                "Sid": "BackupsArePutOnlyFromTheHost",
                "Effect": "Allow",
                # AbortMultipartUpload: backup.sh streams the dump (`aws s3 cp -`), so the CLI uploads it in parts. Without this
                # a failed stream cannot clean up after itself and leaves billable orphaned parts; the backups bucket's
                # AbortIncompleteMultipartUpload rule is the backstop, this is the immediate tidy-up. It removes only the
                # host's own unfinished upload, never a stored backup -- those stay denied below.
                "Action": ["s3:PutObject", "s3:AbortMultipartUpload"],
                "Resource": f"arn:aws:s3:::{args.backup_bucket}/db/*",
            }
        )
        statements.append(
            {
                "Sid": "TheHostCanNeverReadOrDeleteABackup",
                "Effect": "Deny",
                "Action": [
                    "s3:GetObject",
                    "s3:GetObjectVersion",
                    "s3:DeleteObject",
                    "s3:DeleteObjectVersion",
                    "s3:BypassGovernanceRetention",
                ],
                "Resource": f"arn:aws:s3:::{args.backup_bucket}/*",
            }
        )
    return {"Version": "2012-10-17", "Statement": statements}


TRUST = {
    "Version": "2012-10-17",
    "Statement": [{"Effect": "Allow", "Principal": {"Service": "ec2.amazonaws.com"}, "Action": "sts:AssumeRole"}],
}


def render(args: argparse.Namespace) -> Dict[str, str]:
    _check("--account-id", args.account_id, ACCOUNT)
    _check("--region", args.region, REGION)
    _check("--bucket", args.bucket, BUCKET)
    if args.prefix:
        _check("--prefix", args.prefix, PREFIX)
    if args.lock_mode not in ("GOVERNANCE", "COMPLIANCE"):
        raise RenderError("--lock-mode must be GOVERNANCE or COMPLIANCE")
    _check("--kms-key-arn", args.kms_key_arn, ARN)
    if f":{args.region}:{args.account_id}:key/" not in args.kms_key_arn:
        raise RenderError("--kms-key-arn must be a key in --region and --account-id")
    _check("--app-role-name", args.app_role_name, ROLE_NAME)
    _check("--secrets-prefix", args.secrets_prefix, SECRETS_PREFIX)
    if args.backup_bucket:
        _check("--backup-bucket", args.backup_bucket, BUCKET)
        if args.backup_bucket == args.bucket:
            raise RenderError("--backup-bucket must not be the report bucket")
    admin: Optional[str] = args.admin_principal_arn
    roles = {}
    for flag, attr in (
        ("--breakglass-role-arn", "breakglass_role_arn"),
        ("--infra-admin-role-arn", "infra_admin_role_arn"),
        ("--key-admin-role-arn", "key_admin_role_arn"),
        ("--dr-reader-role-arn", "dr_reader_role_arn"),
    ):
        value = getattr(args, attr) or admin
        if not value:
            raise RenderError(f"{flag} (or --admin-principal-arn) is required")
        roles[attr] = _check(flag, value, ARN)
    app_role_arn = f"arn:aws:iam::{args.account_id}:role/{args.app_role_name}"
    values = {
        "REPLACE_BUCKET": args.bucket,
        "REPLACE_REGION": args.region,
        "REPLACE_ACCOUNT_ID": args.account_id,
        "REPLACE_KMS_KEY_ARN": args.kms_key_arn,
        "REPLACE_LOCK_MODE": args.lock_mode,
        "REPLACE_APPLICATION_ROLE_ARN": app_role_arn,
        "REPLACE_BREAKGLASS_ROLE_ARN": roles["breakglass_role_arn"],
        "REPLACE_INFRASTRUCTURE_ADMIN_ROLE_ARN": roles["infra_admin_role_arn"],
        "REPLACE_KEY_ADMIN_ROLE_ARN": roles["key_admin_role_arn"],
        "REPLACE_DR_READER_ROLE_ARN": roles["dr_reader_role_arn"],
        "REPLACE_PREFIX": args.prefix,
    }
    out: Dict[str, str] = {}
    for name in REVIEWED:
        text = substitute((REVIEW / name).read_text(encoding="utf-8"), values, args.prefix)
        json.loads(text)
        out[name] = text
    app = json.loads(substitute((REVIEW / APP_POLICY).read_text(encoding="utf-8"), values, args.prefix))
    out["host_role_policy.json"] = json.dumps(host_role_policy(app, args), indent=2) + "\n"
    out["host_role_trust.json"] = json.dumps(TRUST, indent=2) + "\n"
    return out


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(
        prog="render_policies.py", description="Fill in GEPER's reviewed AWS policies (writes files only)."
    )
    p.add_argument("--out", required=True)
    p.add_argument("--account-id", required=True)
    p.add_argument("--region", default="ap-south-1")
    p.add_argument("--bucket", required=True)
    p.add_argument("--prefix", default="geper", help="CLINICAL_ARTIFACT_S3_PREFIX (empty string for none)")
    p.add_argument("--lock-mode", required=True)
    p.add_argument("--kms-key-arn", required=True)
    p.add_argument("--app-role-name", default="geper-ec2-host")
    p.add_argument("--admin-principal-arn", default=None)
    p.add_argument("--breakglass-role-arn", default=None)
    p.add_argument("--infra-admin-role-arn", default=None)
    p.add_argument("--key-admin-role-arn", default=None)
    p.add_argument("--dr-reader-role-arn", default=None)
    p.add_argument("--backup-bucket", default=None)
    p.add_argument("--secrets-prefix", default="geper/demo")
    args = p.parse_args(argv)
    try:
        files = render(args)
    except RenderError as exc:
        print(f"render_policies: {exc}", file=sys.stderr)
        return 1
    out = Path(args.out)
    if out.exists():
        print(f"render_policies: {out} exists; give a new --out (nothing is overwritten)", file=sys.stderr)
        return 1
    out.mkdir(parents=True)
    for name, text in files.items():
        (out / name).write_text(text, encoding="utf-8")
        print(f"wrote {out / name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
