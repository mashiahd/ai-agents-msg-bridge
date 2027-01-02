"""The self-signed certificate between the proxy and the app."""

import os
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

TLS_NAME = "ai-agents-msg-bridge.internal"  # what the proxy checks, so the address can change
VALID_DAYS = 5 * 365


def create_certificate(cert_file: Path, key_file: Path, address: str, now: datetime | None = None) -> str:
    """Write a new key and certificate. Returns the public certificate."""
    now = now or datetime.now(UTC)
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, TLS_NAME)])
    names = x509.SubjectAlternativeName([x509.DNSName(TLS_NAME), x509.IPAddress(ip_address(address))])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=VALID_DAYS))
        .add_extension(names, critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([x509.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(key, hashes.SHA256())
    )
    private = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    public = certificate.public_bytes(serialization.Encoding.PEM)
    write_private(key_file, private)
    write_private(cert_file, public)
    return public.decode()


def ensure_certificate(cert_file: Path, key_file: Path, address: str) -> None:
    """Make a certificate if there is none."""
    if not (cert_file.is_file() and key_file.is_file()):
        create_certificate(cert_file, key_file, address)


def read_fingerprint(cert_file: Path) -> str:
    """Return the SHA-256 fingerprint of a certificate, as browsers show it."""
    certificate = x509.load_pem_x509_certificate(cert_file.read_bytes())
    return certificate.fingerprint(hashes.SHA256()).hex(":").upper()


def days_left(cert_file: Path, now: datetime | None = None) -> int:
    """Return how many days a certificate is still valid."""
    certificate = x509.load_pem_x509_certificate(cert_file.read_bytes())
    return (certificate.not_valid_after_utc - (now or datetime.now(UTC))).days


def write_private(path: Path, content: bytes) -> None:
    """Write a file only this user can read. It appears complete or not at all."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    draft = path.with_name(path.name + ".new")
    draft.unlink(missing_ok=True)
    with open(os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
        file.write(content)
        file.flush()
        os.fsync(file.fileno())
    draft.replace(path)
