# ruff: noqa: F811  (fixtures are imported from audit_anchor_support and used as parameters)
"""
Audit anchoring: configuration, signers, key handling and the command line. Mostly database-free. The KMS signer is checked against
botocore's own service model (a Stubber validates the request shape); it has NOT been run against a real KMS key.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import stat
import subprocess

import pytest

from clinical import audit_anchor_service as svc
from clinical import audit_anchor_signing as signing
from clinical.tests.audit_anchor_support import DEPLOYMENT, FlakyStore, anchor_world, keys, registry_for, world  # noqa: F401

GOOD = {
    "CLINICAL_AUDIT_ANCHOR_DEPLOYMENT_ID": "hospital-a.prod",
    "CLINICAL_AUDIT_ANCHOR_STORE": "s3",
    "CLINICAL_AUDIT_ANCHOR_S3_BUCKET": "geper-audit-anchors-test",
    "CLINICAL_AUDIT_ANCHOR_S3_REGION": "ap-south-1",
    "CLINICAL_AUDIT_ANCHOR_LOCK_MODE": "COMPLIANCE",
    "CLINICAL_AUDIT_ANCHOR_RETENTION_DAYS": "3650",
}


class TestConfiguration:
    def test_a_complete_configuration_builds_an_s3_store_with_a_real_store_identity(self):
        s = svc.settings_from_environment(GOOD)
        assert s.store.store_id == "s3:geper-audit-anchors-test" and s.store.lock_mode == "COMPLIANCE" and s.retention_days == 3650

    @pytest.mark.parametrize("missing", sorted(set(GOOD) - {"CLINICAL_AUDIT_ANCHOR_S3_REGION"}))  # the region may come from the AWS configuration chain
    def test_nothing_is_defaulted(self, missing):
        env = {k: v for k, v in GOOD.items() if k != missing}
        with pytest.raises(svc.AnchorConfigurationError):
            svc.settings_from_environment(env)

    def test_governance_mode_is_refused_unless_knowingly_accepted(self):
        with pytest.raises(svc.AnchorConfigurationError, match="BypassGovernanceRetention"):
            svc.settings_from_environment(dict(GOOD, CLINICAL_AUDIT_ANCHOR_LOCK_MODE="GOVERNANCE"))
        accepted = svc.settings_from_environment(dict(GOOD, CLINICAL_AUDIT_ANCHOR_LOCK_MODE="GOVERNANCE", CLINICAL_AUDIT_ANCHOR_ACCEPT_GOVERNANCE_MODE="1"))
        assert accepted.store.lock_mode == "GOVERNANCE"

    @pytest.mark.parametrize("bad", ["", "a b", "x" * 101, "a/b", "../x"])
    def test_the_deployment_id_is_a_safe_object_key_component(self, bad):
        with pytest.raises(svc.AnchorConfigurationError):
            svc.settings_from_environment(dict(GOOD, CLINICAL_AUDIT_ANCHOR_DEPLOYMENT_ID=bad))

    def test_an_endpoint_override_is_refused_outside_a_test_harness(self):
        with pytest.raises(svc.AnchorConfigurationError):
            svc.settings_from_environment(dict(GOOD, CLINICAL_AUDIT_ANCHOR_S3_TEST_ENDPOINT_URL="http://127.0.0.1:5000"))
        with pytest.raises(svc.AnchorConfigurationError):
            svc.settings_from_environment(dict(GOOD, AWS_ENDPOINT_URL="https://elsewhere.example"))

    def test_a_secret_in_the_environment_is_refused_by_name(self, keys):
        pem = open(keys["key-1"]["priv"]).read()
        for name in svc.FORBIDDEN_SECRET_ENVS:
            with pytest.raises(svc.AnchorConfigurationError, match="never be passed through the environment") as exc:
                svc.signer_from_environment({"CLINICAL_AUDIT_ANCHOR_SIGNER": "file", "CLINICAL_AUDIT_ANCHOR_KEY_ID": "k", name: pem})
            assert pem not in str(exc.value) and "BEGIN" not in str(exc.value)
        with pytest.raises(svc.AnchorConfigurationError):  # any variable of ours that carries PEM key text, whatever its name
            svc.signer_from_environment({"CLINICAL_AUDIT_ANCHOR_SIGNER": "file", "CLINICAL_AUDIT_ANCHOR_KEY_ID": "k", "CLINICAL_AUDIT_ANCHOR_WHATEVER": pem})

    def test_the_readiness_probe_reports_the_first_problem_without_touching_the_network(self, keys):
        assert svc.configuration_problem({}) is not None
        env = dict(GOOD, CLINICAL_AUDIT_ANCHOR_SIGNER="file", CLINICAL_AUDIT_ANCHOR_KEY_ID="key-1", CLINICAL_AUDIT_ANCHOR_SIGNING_KEY_FILE=keys["key-1"]["priv"])
        assert svc.configuration_problem(env) is None
        assert "SIGNER" in svc.configuration_problem(dict(env, CLINICAL_AUDIT_ANCHOR_SIGNER="none"))


class TestFileSigner:
    def test_it_signs_and_the_registry_verifies(self, keys):
        signer = keys["key-1"]["signer"]
        sig = signer.sign(b"message")
        reg = registry_for(keys)
        assert reg.verify("key-1", b"message", sig) and not reg.verify("key-1", b"messagE", sig) and not reg.verify("key-2", b"message", sig)
        assert "PRIVATE" not in repr(signer) and keys["key-1"]["priv"] not in repr(signer)

    def test_a_key_file_readable_by_others_is_refused(self, keys):
        os.chmod(keys["key-1"]["priv"], 0o644)
        with pytest.raises(signing.SigningError, match="0600"):
            signing.Ed25519FileSigner("key-1", keys["key-1"]["priv"])

    def test_a_missing_or_wrong_type_of_key_file_is_refused_without_echoing_its_content(self, tmp_path, keys):
        with pytest.raises(signing.SigningError):
            signing.Ed25519FileSigner("k", str(tmp_path / "nope.pem"))
        junk = tmp_path / "junk.pem"
        junk.write_text("not a key")
        junk.chmod(0o600)
        with pytest.raises(signing.SigningError) as exc:
            signing.Ed25519FileSigner("k", str(junk))
        assert "not a key" not in str(exc.value)
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        ec_pem = tmp_path / "ec.pem"
        ec_pem.write_bytes(ec.generate_private_key(ec.SECP256R1()).private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        ec_pem.chmod(0o600)
        with pytest.raises(signing.SigningError, match="Ed25519"):
            signing.Ed25519FileSigner("k", str(ec_pem))

    def test_keygen_writes_0600_refuses_to_overwrite_and_prints_only_a_fingerprint(self, tmp_path, capsys):
        priv, pub = str(tmp_path / "p.pem"), str(tmp_path / "p.pub")
        assert svc.main(["keygen", "--private", priv, "--public", pub]) == 0
        out = capsys.readouterr().out
        assert stat.S_IMODE(os.stat(priv).st_mode) == 0o600
        assert "fingerprint" in out and "PRIVATE" not in out and open(priv).read().split("\n")[1] not in out
        with pytest.raises(FileExistsError):
            signing.generate_ed25519_keypair(priv, str(tmp_path / "q.pub"))


class TestKmsSigner:
    def test_the_request_shape_is_valid_for_botocore_and_the_der_signature_verifies(self, tmp_path):
        import boto3
        from botocore.stub import Stubber
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        key = ec.generate_private_key(ec.SECP256R1())
        client = boto3.client("kms", region_name="ap-south-1", aws_access_key_id="x", aws_secret_access_key="y")
        message = b"anchor body"
        with Stubber(client) as stub:
            stub.add_response(
                "sign", {"Signature": key.sign(message, ec.ECDSA(hashes.SHA256())), "KeyId": "arn:aws:kms:ap-south-1:111122223333:key/abc", "SigningAlgorithm": "ECDSA_SHA_256"},
                {"KeyId": "arn:aws:kms:ap-south-1:111122223333:key/abc", "Message": message, "MessageType": "RAW", "SigningAlgorithm": "ECDSA_SHA_256"},
            )
            stub.add_response("get_public_key", {"PublicKey": key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)}, {"KeyId": "arn:aws:kms:ap-south-1:111122223333:key/abc"})
            signer = signing.KmsSigner("kms-2026a", "arn:aws:kms:ap-south-1:111122223333:key/abc", client=client)
            sig = signer.sign(message)
            pem = signer.public_key_pem().decode()
        reg = signing.TrustRegistry.from_json(signing.registry_json([signing.registry_entry("kms-2026a", signing.ALG_ECDSA_P256, pem, 1)]))
        assert reg.verify("kms-2026a", message, sig) and not reg.verify("kms-2026a", b"other", sig)

    def test_a_kms_failure_is_a_retryable_signer_outage_not_a_lost_anchor(self):
        import boto3
        from botocore.stub import Stubber

        client = boto3.client("kms", region_name="ap-south-1", aws_access_key_id="x", aws_secret_access_key="y")
        with Stubber(client) as stub:
            stub.add_client_error("sign", "KMSInternalException")
            with pytest.raises(signing.SignerUnavailable):
                signing.KmsSigner("k", "arn:aws:kms:ap-south-1:111122223333:key/abc", client=client).sign(b"m")


class TestNoSigningSecretsAnywhereItShouldNotBe:
    def test_no_private_key_material_is_committed(self):
        root = pathlib.Path(__file__).resolve().parents[2]
        listed = subprocess.run(["git", "ls-files"], cwd=root, capture_output=True, text=True).stdout.split("\n")
        hits = []
        for name in listed:
            if name.endswith((".py", ".md", ".sql", ".json", ".yml", ".yaml", ".txt", ".env", ".sh", ".toml")) and (root / name).is_file():
                try:
                    text = (root / name).read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                if re.search(r"-{5}BEGIN [A-Z ]*PRIVATE KEY-{5}", text):  # any PEM private-key header (written as a pattern so this file holds no PEM marker itself)
                    hits.append(name)
        assert hits == []

    def test_the_key_never_reaches_the_logs_the_ledger_the_events_or_the_store(self, world, keys, caplog):
        import logging

        from clinical.tests.audit_anchor_support import settings_for

        caplog.set_level(logging.DEBUG)
        priv_lines = open(keys["key-1"]["priv"]).read().strip().split("\n")
        body = priv_lines[1]
        store = FlakyStore()
        world.add_rows(3)
        with world.as_role("clinical_audit_anchor") as conn:
            store.down = True
            svc.run_cycle(conn, settings_for(store), keys["key-1"]["signer"], sleep=lambda s: None)  # a failing cycle logs and records events
            store.down = False
            svc.run_cycle(conn, settings_for(store), keys["key-1"]["signer"], sleep=lambda s: None)
        everything = caplog.text + json.dumps(world.rows("SELECT row(b.*)::text FROM public.audit_anchor_batches b"), default=str)
        everything += json.dumps(world.rows("SELECT row(e.*)::text FROM public.audit_anchor_events e"), default=str) + json.dumps(world.rows("SELECT row(r.*)::text FROM public.audit_anchor_receipts r"), default=str)
        everything += "".join(store.read(k, v).decode() for k, v, _ in store.list_versions("audit-anchors/"))
        assert body not in everything and "PRIVATE" not in everything


class TestCommandLine:
    def _env(self, world, keys, monkeypatch, store):
        for k, v in dict(GOOD, CLINICAL_AUDIT_ANCHOR_DEPLOYMENT_ID=DEPLOYMENT, CLINICAL_AUDIT_ANCHOR_SIGNER="file", CLINICAL_AUDIT_ANCHOR_KEY_ID="key-1",
                         CLINICAL_AUDIT_ANCHOR_SIGNING_KEY_FILE=keys["key-1"]["priv"], CLINICAL_AUDIT_ANCHOR_DSN=world.role_dsn("clinical_audit_anchor"),
                         CLINICAL_AUDIT_VERIFIER_DSN=world.role_dsn("clinical_audit_verifier")).items():
            monkeypatch.setenv(k, v)
        monkeypatch.setattr(svc, "store_from_environment", lambda env=None: store)

    def test_run_once_then_verify_then_tamper_then_verify(self, world, keys, monkeypatch, tmp_path, capsys):
        store = FlakyStore()
        self._env(world, keys, monkeypatch, store)
        trust = tmp_path / "trust.json"
        trust.write_text(signing.registry_json([signing.registry_entry("key-1", signing.ALG_ED25519, keys["key-1"]["pub"], 1)]))
        world.add_rows(5)
        assert svc.main(["run-once"]) == svc.EXIT_OK
        assert json.loads(capsys.readouterr().out)["published"] == 1
        assert svc.main(["verify", "--trust", str(trust)]) == svc.EXIT_OK
        assert json.loads(capsys.readouterr().out)["verdict"] == "VERIFIED"
        world.bypass("DELETE FROM public.audit_log WHERE log_id = 2")
        assert svc.main(["verify", "--trust", str(trust)]) == svc.EXIT_TAMPER
        assert json.loads(capsys.readouterr().out)["verdict"] == "TAMPERING_DETECTED"
        assert svc.main(["run-once"]) == svc.EXIT_TAMPER  # the sealer's own early warning raises the same alarm

    def test_monitor_reports_lag_and_exits_non_zero(self, world, keys, monkeypatch, capsys):
        self._env(world, keys, monkeypatch, FlakyStore())
        monkeypatch.setenv("CLINICAL_AUDIT_ANCHOR_MAX_LAG_SECONDS", "1")
        world.owner.execute("INSERT INTO public.audit_log (\"timestamp\", action) VALUES (now() - interval '1 hour', 'old')")
        assert svc.main(["monitor"]) == svc.EXIT_MISSING
        assert "anchor_lag" in capsys.readouterr().out

    def test_a_bad_configuration_exits_4_and_says_why(self, monkeypatch, capsys):
        for name in list(os.environ):
            if name.startswith("CLINICAL_AUDIT_"):
                monkeypatch.delenv(name)
        assert svc.main(["run-once"]) == svc.EXIT_CONFIG
        assert "configuration error" in capsys.readouterr().err
