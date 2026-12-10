import ipaddress
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.db.models import CertificateAuthority
from ferryway_central.security import pki

DB_KEY = bytes(32)


@pytest.fixture(scope="module")
def ca() -> pki.CaMaterial:
    return pki.create_ca()


def _csr(key: ec.EllipticCurvePrivateKey | rsa.RSAPrivateKey) -> str:
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "node-example")]))
        .sign(key, hashes.SHA256())
    )
    return csr.public_bytes(serialization.Encoding.PEM).decode()


def test_ca(ca: pki.CaMaterial) -> None:
    cert = ca.cert
    bc = cert.extensions.get_extension_for_class(x509.BasicConstraints)
    assert bc.critical and bc.value.ca and bc.value.path_length == 0
    assert cert.extensions.get_extension_for_class(x509.KeyUsage).value.key_cert_sign
    assert isinstance(ca.key.curve, ec.SECP256R1)
    cert.verify_directly_issued_by(cert)
    assert cert.not_valid_after_utc - cert.not_valid_before_utc > timedelta(days=3000)
    fp = pki.fingerprint(cert)
    assert len(fp) == 64 and fp == fp.lower()
    assert pki.fingerprint(ca.cert_pem) == fp
    assert "BEGIN" not in repr(ca)


def test_server_cert(ca: pki.CaMaterial) -> None:
    issued = pki.issue_server_cert(ca, ["central.example.test", "192.0.2.10"])
    cert = x509.load_pem_x509_certificate(issued.cert_pem.encode())
    cert.verify_directly_issued_by(ca.cert)
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.DNSName) == ["central.example.test"]
    assert san.get_values_for_type(x509.IPAddress) == [ipaddress.ip_address("192.0.2.10")]
    eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert list(eku) == [ExtendedKeyUsageOID.SERVER_AUTH]
    assert not cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
    assert issued.key_pem is not None
    key = serialization.load_pem_private_key(issued.key_pem, password=None)
    assert isinstance(key, ec.EllipticCurvePrivateKey)
    assert key.public_key().public_numbers() == cert.public_key().public_numbers()  # type: ignore[union-attr]
    assert timedelta(days=89) < issued.not_after - issued.not_before <= timedelta(days=91)
    assert "PRIVATE" not in repr(issued)


def test_server_cert_needs_hosts(ca: pki.CaMaterial) -> None:
    with pytest.raises(pki.CertificateError):
        pki.issue_server_cert(ca, [])
    with pytest.raises(pki.CertificateError):
        pki.issue_server_cert(ca, ["bad/host"])


def test_client_cert_from_csr(ca: pki.CaMaterial) -> None:
    node = uuid.UUID("01890a5d-ac96-774b-bcce-b302099a8057")
    node_key = ec.generate_private_key(ec.SECP256R1())
    issued = pki.issue_client_cert(ca, _csr(node_key), node)
    assert issued.key_pem is None
    cert = x509.load_pem_x509_certificate(issued.cert_pem.encode())
    cert.verify_directly_issued_by(ca.cert)
    assert cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[0].value == str(node)
    san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    assert san.get_values_for_type(x509.UniformResourceIdentifier) == [pki.node_uri(node)]
    eku = cert.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
    assert list(eku) == [ExtendedKeyUsageOID.CLIENT_AUTH]
    assert cert.public_key().public_numbers() == node_key.public_key().public_numbers()  # type: ignore[union-attr]
    assert issued.serial == cert.serial_number
    assert issued.fingerprint == pki.fingerprint(cert)


def test_client_cert_rejects_bad_csr(ca: pki.CaMaterial) -> None:
    node = uuid.uuid4()
    with pytest.raises(pki.CertificateError):
        pki.issue_client_cert(ca, "garbage", node)
    rsa_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    with pytest.raises(pki.CertificateError, match="P-256"):
        pki.issue_client_cert(ca, _csr(rsa_key), node)
    p384 = ec.generate_private_key(ec.SECP384R1())
    with pytest.raises(pki.CertificateError, match="P-256"):
        pki.issue_client_cert(ca, _csr(p384), node)
    # CSR whose signature does not match its public key.
    good = x509.load_pem_x509_csr(_csr(ec.generate_private_key(ec.SECP256R1())).encode())
    other = ec.generate_private_key(ec.SECP256R1())
    forged = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(good.subject)
        .sign(other, hashes.SHA256())
        .public_bytes(serialization.Encoding.DER)
    )
    pub_good = good.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    pub_other = other.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    tampered = x509.load_der_x509_csr(forged.replace(pub_other, pub_good))
    pem = tampered.public_bytes(serialization.Encoding.PEM).decode()
    with pytest.raises(pki.CertificateError, match="signature"):
        pki.issue_client_cert(ca, pem, node)


def test_leaf_never_outlives_ca() -> None:
    now = datetime(2030, 1, 1, tzinfo=UTC)
    short_ca = pki.create_ca(now=now, validity=timedelta(days=30))
    issued = pki.issue_server_cert(short_ca, ["central.example.test"], now=now)
    assert issued.not_after == short_ca.cert.not_valid_after_utc


def test_needs_renewal(ca: pki.CaMaterial) -> None:
    now = datetime(2030, 1, 1, tzinfo=UTC)
    issued = pki.issue_server_cert(ca, ["central.example.test"], now=now)
    assert not pki.needs_renewal(issued.cert_pem, now + timedelta(days=55))
    assert pki.needs_renewal(issued.cert_pem, now + timedelta(days=61))


async def test_store_and_load(session: AsyncSession, ca: pki.CaMaterial) -> None:
    assert await pki.load_ca(session, DB_KEY) is None
    await pki.store_ca(session, DB_KEY, ca)
    await session.commit()
    row = await session.scalar(select(CertificateAuthority))
    assert row is not None
    assert b"PRIVATE KEY" not in row.key_pem
    loaded = await pki.load_ca(session, DB_KEY)
    assert loaded is not None
    assert pki.fingerprint(loaded.cert) == pki.fingerprint(ca.cert)
    assert loaded.key.private_numbers() == ca.key.private_numbers()
    with pytest.raises(pki.CaAlreadyExistsError):
        await pki.store_ca(session, DB_KEY, pki.create_ca())


def test_short_lifetime_not_due_at_once(ca: pki.CaMaterial) -> None:
    """Regression (stage 3 e2e): with a 120 s lifetime, the 5 minute back-dating made a new
    node certificate due for renewal as soon as it was issued."""
    now = datetime.now(UTC)
    key = ec.generate_private_key(ec.SECP256R1())
    csr = (
        x509.CertificateSigningRequestBuilder()
        .subject_name(x509.Name([]))
        .sign(key, hashes.SHA256())
        .public_bytes(serialization.Encoding.PEM)
        .decode()
    )
    issued = pki.issue_client_cert(ca, csr, uuid.uuid4(), now=now, validity=timedelta(seconds=120))
    assert abs((issued.not_after - now).total_seconds() - 120) < 1
    assert not pki.needs_renewal(issued.cert_pem, now + timedelta(seconds=60))
    assert pki.needs_renewal(issued.cert_pem, now + timedelta(seconds=80))
