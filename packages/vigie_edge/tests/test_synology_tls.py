"""Épinglage du certificat du NAS, sur une vraie poignée de main TLS en local."""

from __future__ import annotations

import datetime as dt
import socket
import ssl
import threading
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from vigie_edge.app_settings import SynologySettings
from vigie_edge.chat.synology import _verify


def _cert(subject: str, issuer: str, key, issuer_key, *, ca: bool) -> x509.Certificate:  # type: ignore[no-untyped-def]
    now = dt.datetime.now(dt.UTC)
    return (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer)]))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
        .sign(issuer_key, hashes.SHA256())
    )


def _serve(tmp_path: Path, leaf: x509.Certificate, key) -> int:  # type: ignore[no-untyped-def]
    """Serveur TLS qui, comme DSM, ne présente que son certificat, sans l'autorité émettrice."""
    cert_file, key_file = tmp_path / "cert.pem", tmp_path / "key.pem"
    cert_file.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_ctx.load_cert_chain(cert_file, key_file)
    listener = socket.create_server(("127.0.0.1", 0))

    def accept() -> None:
        conn, _ = listener.accept()
        try:
            with server_ctx.wrap_socket(conn, server_side=True):
                pass
        except ssl.SSLError:
            pass  # le client a refusé le certificat : c'est ce qu'on veut vérifier côté client
        listener.close()

    threading.Thread(target=accept, daemon=True).start()
    return int(listener.getsockname()[1])


def _handshake(port: int, context: ssl.SSLContext) -> bool:
    try:
        with (
            socket.create_connection(("127.0.0.1", port), timeout=5) as raw,
            context.wrap_socket(raw, server_hostname="192.168.1.20"),
        ):
            return True
    except ssl.SSLCertVerificationError:
        return False


def test_pinning_a_certificate_issued_by_the_nas_own_ca(tmp_path: Path) -> None:
    """Relevé réel : le certificat par défaut de DSM est émis par « Synology Inc. CA »."""
    ca_key, leaf_key = (
        ec.generate_private_key(ec.SECP256R1()),
        ec.generate_private_key(ec.SECP256R1()),
    )
    leaf = _cert("synology", "Synology Inc. CA", leaf_key, ca_key, ca=False)
    pem = leaf.public_bytes(serialization.Encoding.PEM).decode()

    context = _verify(SynologySettings(ca_cert_pem=pem))
    assert isinstance(context, ssl.SSLContext)
    assert _handshake(_serve(tmp_path, leaf, leaf_key), context)


def test_another_certificate_is_still_refused(tmp_path: Path) -> None:
    ca_key, leaf_key = (
        ec.generate_private_key(ec.SECP256R1()),
        ec.generate_private_key(ec.SECP256R1()),
    )
    pinned = _cert("synology", "Synology Inc. CA", leaf_key, ca_key, ca=False)
    other_key = ec.generate_private_key(ec.SECP256R1())
    impostor = _cert("synology", "Synology Inc. CA", other_key, ca_key, ca=False)
    context = _verify(
        SynologySettings(ca_cert_pem=pinned.public_bytes(serialization.Encoding.PEM).decode())
    )
    assert isinstance(context, ssl.SSLContext)
    assert not _handshake(_serve(tmp_path, impostor, other_key), context)
