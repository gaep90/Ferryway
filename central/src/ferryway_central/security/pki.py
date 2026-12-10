"""Private certificate authority for the agent channel.

All keys are ECDSA P-256 and signatures SHA-256. The CA is created once at the end of the
setup wizard and stored in the ``certificate_authorities`` table with its private key encrypted
(:func:`store_ca`, :func:`load_ca`). It issues:

- the server certificate of the agent port (:func:`issue_server_cert`), for the host names or
  IP addresses that agents use to reach the central;
- node client certificates from a CSR (:func:`issue_client_cert`): CN = node UUID, SAN URI
  ``urn:ferryway:node:<uuid>``, clientAuth EKU, lifetime from the setting
  ``nodes.cert_lifetime_seconds`` (default 90 days).

Leaf certificates get a random 128-bit serial number. Agents pin the CA by :func:`fingerprint`
(SHA-256 of the DER certificate, lower-case hex).
"""

import hashlib
import ipaddress
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ferryway_central.clock import utcnow
from ferryway_central.db.models import CertificateAuthority
from ferryway_central.security import crypto

CA_VALIDITY = timedelta(days=3650)
LEAF_VALIDITY = timedelta(days=90)
CLOCK_SKEW = timedelta(minutes=5)
"""Leaf certificates start this long before issuance (verifiers with a slightly slow clock),
but never more than a tenth of their validity: renewal happens at two thirds of
``not_after - not_before``, so a back-dating close to a short lifetime (tests use 120 s)
would make a new certificate due for renewal at once."""
CA_COMMON_NAME = "Ferryway private CA"


class CertificateError(Exception):
    """A CSR or certificate request was rejected."""


@dataclass(frozen=True, repr=False)
class CaMaterial:
    """Loaded CA certificate and private key."""

    cert: x509.Certificate
    key: ec.EllipticCurvePrivateKey

    @property
    def cert_pem(self) -> str:
        return self.cert.public_bytes(serialization.Encoding.PEM).decode("ascii")

    @property
    def fingerprint(self) -> str:
        return fingerprint(self.cert)

    def __repr__(self) -> str:
        return f"CaMaterial(fingerprint={fingerprint(self.cert)})"


@dataclass(frozen=True, repr=False)
class IssuedCertificate:
    """A newly issued certificate. ``key_pem`` is set only when the key was generated here."""

    cert_pem: str
    serial: int
    fingerprint: str
    not_before: datetime
    not_after: datetime
    key_pem: bytes | None = None

    @property
    def serial_hex(self) -> str:
        return serial_hex(self.serial)

    def __repr__(self) -> str:
        return f"IssuedCertificate(serial={self.serial:x}, not_after={self.not_after:%Y-%m-%d})"


def _new_key() -> ec.EllipticCurvePrivateKey:
    return ec.generate_private_key(ec.SECP256R1())


def _key_pem(key: ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


def fingerprint(cert: x509.Certificate | str) -> str:
    """SHA-256 of the DER encoding, lower-case hex."""
    if isinstance(cert, str):
        cert = x509.load_pem_x509_certificate(cert.encode("ascii"))
    return hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()


def create_ca(now: datetime | None = None, validity: timedelta = CA_VALIDITY) -> CaMaterial:
    """Generate a new self-signed CA (path length 0: it signs only leaf certificates)."""
    now = now or utcnow()
    key = _new_key()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, CA_COMMON_NAME)])
    ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - CLOCK_SKEW)
        .not_valid_after(now + validity)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(ski, critical=False)
        .sign(key, hashes.SHA256())
    )
    return CaMaterial(cert=cert, key=key)


def load_ca_pem(cert_pem: str, key_pem: bytes) -> CaMaterial:
    """CA from PEM certificate and unencrypted PKCS#8 PEM key."""
    cert = x509.load_pem_x509_certificate(cert_pem.encode("ascii"))
    key = serialization.load_pem_private_key(key_pem, password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise CertificateError("CA key is not an EC key")
    return CaMaterial(cert=cert, key=key)


def _leaf_key_usage() -> x509.KeyUsage:
    return x509.KeyUsage(
        digital_signature=True,
        content_commitment=False,
        key_encipherment=False,
        data_encipherment=False,
        key_agreement=False,
        key_cert_sign=False,
        crl_sign=False,
        encipher_only=False,
        decipher_only=False,
    )


def random_serial() -> int:
    """Random 128-bit certificate serial number (positive, non-zero; RFC 5280 4.1.2.2 allows
    up to 20 octets)."""
    while True:
        serial = secrets.randbits(128)
        if serial:
            return serial


def serial_hex(serial: int) -> str:
    """Text form of a serial number: lower-case hex without leading zeros."""
    return format(serial, "x")


def parse_serial(text: str) -> int | None:
    """Serial from its hex text (case, colons and leading zeros ignored); None if invalid."""
    compact = text.replace(":", "").strip()
    if not compact or len(compact) > 40:
        return None
    try:
        return int(compact, 16)
    except ValueError:
        return None


def _sign_leaf(
    ca: CaMaterial,
    public_key: ec.EllipticCurvePublicKey,
    subject: x509.Name,
    san: list[x509.GeneralName],
    usage: x509.ObjectIdentifier,
    now: datetime,
    validity: timedelta,
) -> x509.Certificate:
    not_after = min(now + validity, ca.cert.not_valid_after_utc)
    return (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(ca.cert.subject)
        .public_key(public_key)
        .serial_number(random_serial())
        .not_valid_before(now - min(CLOCK_SKEW, validity / 10))
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(_leaf_key_usage(), critical=True)
        .add_extension(x509.ExtendedKeyUsage([usage]), critical=False)
        .add_extension(x509.SubjectAlternativeName(san), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca.key.public_key()),
            critical=False,
        )
        .sign(ca.key, hashes.SHA256())
    )


def _issued(cert: x509.Certificate, key_pem: bytes | None = None) -> IssuedCertificate:
    return IssuedCertificate(
        cert_pem=cert.public_bytes(serialization.Encoding.PEM).decode("ascii"),
        serial=cert.serial_number,
        fingerprint=fingerprint(cert),
        not_before=cert.not_valid_before_utc,
        not_after=cert.not_valid_after_utc,
        key_pem=key_pem,
    )


def host_name(host: str) -> x509.GeneralName:
    """SAN entry for a host: an IP address, or a DNS name (lower case)."""
    try:
        return x509.IPAddress(ipaddress.ip_address(host))
    except ValueError:
        pass
    if not host or host != host.strip() or "/" in host:
        raise CertificateError("invalid host name")
    return x509.DNSName(host.lower())


def issue_server_cert(
    ca: CaMaterial,
    hosts: list[str],
    now: datetime | None = None,
    validity: timedelta = LEAF_VALIDITY,
) -> IssuedCertificate:
    """New key and server certificate for the agent port, valid for ``hosts`` (DNS or IP)."""
    if not hosts:
        raise CertificateError("at least one host is required")
    now = now or utcnow()
    key = _new_key()
    san = [host_name(h) for h in hosts]
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hosts[0])])
    cert = _sign_leaf(
        ca, key.public_key(), subject, san, ExtendedKeyUsageOID.SERVER_AUTH, now, validity
    )
    return _issued(cert, _key_pem(key))


def node_uri(node_id: UUID) -> str:
    """Identity of a node in its client certificate (SAN URI)."""
    return f"urn:ferryway:node:{str(node_id).lower()}"


def issue_client_cert(
    ca: CaMaterial,
    csr_pem: str,
    node_id: UUID,
    now: datetime | None = None,
    validity: timedelta = LEAF_VALIDITY,
) -> IssuedCertificate:
    """Client certificate for a node from its CSR.

    The CSR must be a valid self-signed ECDSA P-256 request; its subject is ignored. The
    certificate names the node by CN = node UUID and SAN URI :func:`node_uri`.
    """
    try:
        csr = x509.load_pem_x509_csr(csr_pem.encode("ascii"))
    except (ValueError, UnicodeEncodeError):
        raise CertificateError("CSR cannot be parsed") from None
    if not csr.is_signature_valid:
        raise CertificateError("CSR signature is invalid")
    public_key = csr.public_key()
    if not isinstance(public_key, ec.EllipticCurvePublicKey) or not isinstance(
        public_key.curve, ec.SECP256R1
    ):
        raise CertificateError("CSR key must be ECDSA P-256")
    now = now or utcnow()
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, str(node_id).lower())])
    san: list[x509.GeneralName] = [x509.UniformResourceIdentifier(node_uri(node_id))]
    cert = _sign_leaf(ca, public_key, subject, san, ExtendedKeyUsageOID.CLIENT_AUTH, now, validity)
    return _issued(cert)


def needs_renewal(cert_pem: str, now: datetime | None = None) -> bool:
    """True once two thirds of the certificate lifetime have passed."""
    cert = x509.load_pem_x509_certificate(cert_pem.encode("ascii"))
    start, end = cert.not_valid_before_utc, cert.not_valid_after_utc
    return (now or utcnow()) >= start + (end - start) * 2 / 3


# --- storage ---------------------------------------------------------------------------


class CaAlreadyExistsError(Exception):
    """The installation already has a certificate authority."""


async def store_ca(session: AsyncSession, db_key: bytes, ca: CaMaterial) -> CertificateAuthority:
    """Persist ``ca`` (key encrypted with the db-secrets key). Only one CA may exist."""
    if await session.scalar(select(CertificateAuthority.id).limit(1)) is not None:
        raise CaAlreadyExistsError("certificate authority already exists")
    row = CertificateAuthority(cert_pem=ca.cert_pem)
    crypto.seal(db_key, row, "key_pem", _key_pem(ca.key))
    session.add(row)
    await session.flush()
    return row


async def load_ca(session: AsyncSession, db_key: bytes) -> CaMaterial | None:
    """The stored CA, or None before the setup wizard has created it."""
    row = await session.scalar(select(CertificateAuthority).limit(1))
    if row is None:
        return None
    return load_ca_pem(row.cert_pem, crypto.unseal(db_key, row, "key_pem"))
