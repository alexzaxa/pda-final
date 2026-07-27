from __future__ import annotations

from datetime import datetime, timedelta, timezone
import ipaddress
import os
from pathlib import Path
import socket

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

ROOT = Path(__file__).resolve().parents[1]
CERT_DIR = Path(os.getenv("PDA_CERT_DIR", str(ROOT / "certs")))
CERT_DIR.mkdir(parents=True, exist_ok=True)


def local_ips() -> list[str]:
    found = {"127.0.0.1"}
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("10.255.255.255", 1))
        found.add(sock.getsockname()[0])
        sock.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.add(info[4][0])
    except OSError:
        pass
    return sorted(ip for ip in found if not ip.startswith("169.254."))


ca_key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
ca_subject = x509.Name([
    x509.NameAttribute(NameOID.COUNTRY_NAME, "GR"),
    x509.NameAttribute(NameOID.ORGANIZATION_NAME, "More Than a Kiosk"),
    x509.NameAttribute(NameOID.COMMON_NAME, "More Than a Kiosk Restaurant PDA CA"),
])
now = datetime.now(timezone.utc)
ca_certificate = (
    x509.CertificateBuilder().subject_name(ca_subject).issuer_name(ca_subject)
    .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
    .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=3650))
    .add_extension(x509.BasicConstraints(ca=True,path_length=0),critical=True)
    .add_extension(x509.KeyUsage(digital_signature=True,content_commitment=False,key_encipherment=False,data_encipherment=False,
        key_agreement=False,key_cert_sign=True,crl_sign=True,encipher_only=False,decipher_only=False),critical=True)
    .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()),critical=False)
    .sign(ca_key,hashes.SHA256())
)

server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
server_subject = x509.Name([
    x509.NameAttribute(NameOID.COUNTRY_NAME, "GR"),
    x509.NameAttribute(NameOID.ORGANIZATION_NAME, "More Than a Kiosk"),
    x509.NameAttribute(NameOID.COMMON_NAME, "restaurant-pda.local"),
])
alt_names: list[x509.GeneralName] = [
    x509.DNSName("localhost"),
    x509.DNSName("restaurant-pda.local"),
    x509.DNSName(socket.gethostname()),
]
for ip in local_ips():
    alt_names.append(x509.IPAddress(ipaddress.ip_address(ip)))

certificate = (
    x509.CertificateBuilder()
    .subject_name(server_subject)
    .issuer_name(ca_subject)
    .public_key(server_key.public_key())
    .serial_number(x509.random_serial_number())
    .not_valid_before(now - timedelta(minutes=5))
    .not_valid_after(now + timedelta(days=825))
    .add_extension(x509.SubjectAlternativeName(alt_names), critical=False)
    .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
    .add_extension(x509.KeyUsage(
        digital_signature=True, content_commitment=False, key_encipherment=True,
        data_encipherment=False, key_agreement=False, key_cert_sign=False,
        crl_sign=False, encipher_only=False, decipher_only=False,
    ), critical=True)
    .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),critical=False)
    .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),critical=False)
    .sign(ca_key, hashes.SHA256())
)

(CERT_DIR / "server.key").write_bytes(server_key.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.TraditionalOpenSSL,
    serialization.NoEncryption(),
))
(CERT_DIR / "server.crt").write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
(CERT_DIR / "restaurant-pda-ca.cer").write_bytes(ca_certificate.public_bytes(serialization.Encoding.DER))
(CERT_DIR / "restaurant-pda-ca.key").write_bytes(ca_key.private_bytes(
    serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption(),
))
for private_key in (CERT_DIR / "server.key", CERT_DIR / "restaurant-pda-ca.key"):
    try: private_key.chmod(0o600)
    except OSError: pass
(CERT_DIR / "certificate-info.txt").write_text(
    "Local HTTPS certificate for More Than a Kiosk Restaurant PDA\n"
    f"Created: {now.isoformat()}\n"
    f"Server certificate valid until: {(now + timedelta(days=825)).isoformat()}\n"
    f"CA certificate valid until: {(now + timedelta(days=3650)).isoformat()}\n"
    f"Addresses: localhost, restaurant-pda.local, {', '.join(local_ips())}\n"
    "Install restaurant-pda-ca.cer as a trusted certificate on each device to remove the browser warning.\n",
    encoding="utf-8",
)
print(CERT_DIR / "server.crt")
print(CERT_DIR / "server.key")
print(CERT_DIR / "restaurant-pda-ca.cer")
