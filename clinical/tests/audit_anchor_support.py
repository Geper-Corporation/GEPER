"""
Shared fixtures and helpers for the audit-anchor tests (migration 0028). A scratch DATABASE of its own is built from clinical/schema.sql
once per module; every test starts from an empty audit_log and ledger (cleared as the superuser with triggers off -- the one thing no
role in the product can do), and connects as the REAL roles (clinical_audit_anchor, clinical_audit_verifier, clinical_app, ...).
"""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import uuid
from typing import Any, Dict, Iterator, List, Optional

import psycopg
import pytest

from clinical import audit_anchor_service as svc
from clinical import audit_anchor_signing as signing
from clinical import artifact_store
from clinical.tests import migration_db

SCHEMA_PATH = pathlib.Path(__file__).resolve().parent.parent / "schema.sql"
PASSWORD = "anchor-test-only"
ROLES = ("clinical_audit_anchor", "clinical_audit_verifier", "clinical_app", "clinical_web", "clinical_worker", "clinical_retention", "clinical_platform")
DEPLOYMENT = "unit-test"


class World:
    """A scratch database plus helpers. `owner` is the superuser connection (autocommit)."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn

        self.psycopg = psycopg
        self.owner = psycopg.connect(dsn, autocommit=True)

    def as_role(self, role: str, autocommit: bool = True):
        """A connection that runs as `role`: a superuser session with SET ROLE, so no cluster-wide role is altered (roles outlive the scratch
        database, and the other suites count the LOGIN roles). Privileges, RLS and the superuser-only settings are all judged for `role`."""
        assert role in ROLES, role
        conn = self.psycopg.connect(self.dsn, autocommit=True)
        conn.execute(f"SET ROLE {role}")
        conn.autocommit = autocommit
        return conn

    def role_dsn(self, role: str) -> str:
        """A DSN whose sessions start as `role` (a startup option; no password and no LOGIN attribute needed)."""
        from psycopg.conninfo import make_conninfo

        assert role in ROLES, role
        return make_conninfo(self.dsn, options=f"-c role={role}")

    def reset(self) -> None:
        with self.owner.cursor() as cur:
            cur.execute("SET session_replication_role = replica")
            cur.execute("TRUNCATE public.audit_anchor_receipts, public.audit_anchor_events, public.audit_anchor_batches, public.audit_log RESTART IDENTITY CASCADE")
            cur.execute("SET session_replication_role = DEFAULT")

    def add_rows(self, n: int, org: Optional[uuid.UUID] = None, action: str = "test_action", conn: Any = None) -> List[int]:
        ids = []
        c = conn or self.owner
        for i in range(n):
            ids.append(
                c.execute(
                    'INSERT INTO public.audit_log (org_id, user_id, "timestamp", actor_role, action, resource_type, resource_id, outcome, details, ip_address) '
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s) RETURNING log_id",
                    (org, uuid.uuid4(), dt.datetime.now(dt.timezone.utc), "Clinician", action, "patient", f"res-{i}", "success",
                     json.dumps({"i": i, "note": "ü\n\x1f\"'"}), "10.0.0.%d" % (i % 250 + 1)),
                ).fetchone()[0]
            )
        return ids

    def rows(self, sql: str, params: tuple = ()):
        return self.owner.execute(sql, params).fetchall()

    def bypass(self, sql: str, params: tuple = ()) -> None:
        """What a superuser can do: skip every trigger for one session and change history."""
        with self.owner.cursor() as cur:
            cur.execute("SET session_replication_role = replica")
            cur.execute(sql, params)
            cur.execute("SET session_replication_role = DEFAULT")


@pytest.fixture(scope="module")
def anchor_world() -> Iterator[World]:
    migration_db.require_dsn()
    with migration_db.scratch_database("anchor") as dsn:
        w = World(dsn)
        w.owner.execute(SCHEMA_PATH.read_text(encoding="utf-8"))
        yield w
        w.owner.close()


@pytest.fixture()
def world(anchor_world: World) -> Iterator[World]:
    anchor_world.reset()
    yield anchor_world


class FlakyStore(artifact_store.InMemoryObjectStore):
    """An in-memory store with an outage switch (every call fails while `down`) -- a stand-in for an unreachable provider, nothing more."""

    def __init__(self) -> None:
        super().__init__(lock_mode="COMPLIANCE", store_id="s3:unit-test-anchor-bucket")
        self.down = False

    def _maybe_fail(self) -> None:
        if self.down:
            raise artifact_store.ArtifactStoreUnavailable("simulated outage")
        super()._maybe_fail()

    def list_versions(self, prefix):
        if self.down:
            raise artifact_store.ArtifactStoreUnavailable("simulated outage")
        return super().list_versions(prefix)


@pytest.fixture()
def keys(tmp_path) -> Dict[str, Any]:
    """Two Ed25519 key pairs on disk (0600) and a registry that trusts key-1 from seq 1."""
    out: Dict[str, Any] = {}
    for name in ("key-1", "key-2", "rogue"):
        priv, pub = str(tmp_path / f"{name}.pem"), str(tmp_path / f"{name}.pub")
        signing.generate_ed25519_keypair(priv, pub)
        out[name] = {"priv": priv, "pub": pathlib.Path(pub).read_text(), "signer": signing.Ed25519FileSigner(name, priv)}
    return out


def registry_for(keys: Dict[str, Any], **windows) -> signing.TrustRegistry:
    entries = []
    for name in ("key-1", "key-2"):
        if name in windows.get("only", ("key-1",)) or name in windows:
            e = signing.registry_entry(name, signing.ALG_ED25519, keys[name]["pub"], windows.get(name, {}).get("not_before_seq", 1))
            e.update({k: v for k, v in windows.get(name, {}).items() if k != "not_before_seq"})
            entries.append(e)
    return signing.TrustRegistry.from_json(signing.registry_json(entries))


def settings_for(store: Any, **over) -> svc.AnchorSettings:
    base = dict(deployment_id=DEPLOYMENT, store=store, retention_days=3650, publish_backoff_seconds=0.0, seal_busy_wait_seconds=0.0)
    base.update(over)
    return svc.AnchorSettings(**base)


def no_sleep(_s: float) -> None:
    return None
