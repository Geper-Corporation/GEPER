# ruff: noqa: F811
"""INDIA-READINESS: the production probe (scripts/compliance/verify_production.py) judges a LOCAL stand-in server correctly.

Nothing here observes a real deployment. It pins that the probe says FAIL for a missing HSTS header or an unsafe cookie, PASS only when
the observation supports it, and NOT_TESTED for everything it cannot see from outside (backups, restores, monitoring, encryption at rest).
"""

import datetime as dt
import http.server
import ssl
import threading

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from scripts.compliance import verify_production as vp


def _self_signed(tmp_path, days_valid):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=days_valid))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("localhost")]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / "c.pem", tmp_path / "k.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()
        )
    )
    return str(cert_path), str(key_path)


def _serve(tmp_path, days_valid, headers):
    cert, key = _self_signed(tmp_path, days_valid)

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            for k, v in headers:
                self.send_header(k, v)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, cert


GOOD = [
    ("Strict-Transport-Security", "max-age=31536000; includeSubDomains"),
    ("Set-Cookie", "clinical_session=abc; Secure; HttpOnly; SameSite=Strict"),
]


def _status(checks):
    return {c.name: c.status for c in checks}


def test_a_well_configured_endpoint_passes_and_the_unobservable_is_never_a_pass(tmp_path):
    srv, ca = _serve(tmp_path, 90, GOOD)
    try:
        checks = vp.run("localhost", srv.server_port, "/", ca, None)
    finally:
        srv.shutdown()
    s = _status(checks)
    assert s["tls_handshake"] == vp.PASS and s["tls_minimum_1_2"] == vp.PASS and s["certificate_days_left"] == vp.PASS
    assert s["hsts"] == vp.PASS and s["cookie_flags"] == vp.PASS
    for name in vp.NOT_VISIBLE_FROM_OUTSIDE:
        assert s[name] == vp.NOT_TESTED, (
            name
        )  # restores, backups and monitoring are never reported as passed from outside


def test_missing_hsts_a_weak_cookie_and_a_nearly_expired_certificate_fail(tmp_path):
    weak = [("Set-Cookie", "clinical_session=abc; HttpOnly")]
    srv, ca = _serve(tmp_path, 3, weak)
    try:
        s = _status(vp.run("localhost", srv.server_port, "/", ca, None))
    finally:
        srv.shutdown()
    assert s["hsts"] == vp.FAIL and s["cookie_flags"] == vp.FAIL and s["certificate_days_left"] == vp.FAIL


def test_an_untrusted_certificate_fails_the_handshake(tmp_path):
    srv, _ca = _serve(tmp_path, 90, GOOD)
    try:
        checks = vp.check_tls(
            "localhost", srv.server_port, None
        )  # no CA given: the self-signed certificate is not trusted
    finally:
        srv.shutdown()
    assert checks[0].name == "tls_handshake" and checks[0].status == vp.FAIL


@pytest.mark.parametrize("path", [None, "/"])
def test_a_path_that_sets_no_cookie_is_not_tested_not_passed(tmp_path, path):
    srv, ca = _serve(tmp_path, 90, [GOOD[0]])
    try:
        s = _status(vp.check_https("localhost", srv.server_port, path, ca))
    finally:
        srv.shutdown()
    assert s["cookie_flags"] == vp.NOT_TESTED
