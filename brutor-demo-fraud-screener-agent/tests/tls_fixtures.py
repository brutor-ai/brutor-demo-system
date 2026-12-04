"""Real TLS for the mutual-TLS tests: a CA, a server certificate for
`localhost`, a client certificate carrying a SPIFFE ID, and local HTTPS
servers that require (or do not require) a client certificate. Everything is
generated per test session; nothing is committed."""

from __future__ import annotations

import datetime as dt
import http.server
import json
import ssl
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

AGENT_SPIFFE_ID = "spiffe://borealis.example/brutor-demo/fraud-screener-agent"
GATEWAY_SPIFFE_ID = "spiffe://brutor.local/brutor-core"


def _name(cn: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


@dataclass
class Pki:
    ca: x509.Certificate
    ca_key: ec.EllipticCurvePrivateKey
    dir: Path

    @classmethod
    def make(cls, cn: str = "test CA") -> "Pki":
        key = ec.generate_private_key(ec.SECP256R1())
        now = dt.datetime.now(dt.timezone.utc)
        ca = (x509.CertificateBuilder().subject_name(_name(cn)).issuer_name(_name(cn))
              .public_key(key.public_key()).serial_number(x509.random_serial_number())
              .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(hours=1))
              .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
              .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True,
                                           content_commitment=False, key_encipherment=False,
                                           data_encipherment=False, key_agreement=False,
                                           encipher_only=False, decipher_only=False), critical=True)
              .sign(key, hashes.SHA256()))
        return cls(ca, key, Path(tempfile.mkdtemp(prefix="brutor-demo-tls-")))

    @property
    def ca_pem(self) -> str:
        return self.ca.public_bytes(serialization.Encoding.PEM).decode("ascii")

    def leaf(self, name: str, *, server: bool, dns: list[str] = (), uris: list[str] = ()) -> tuple[Path, Path]:
        key = ec.generate_private_key(ec.SECP256R1())
        now = dt.datetime.now(dt.timezone.utc)
        sans: list[x509.GeneralName] = [x509.DNSName(d) for d in dns]
        sans += [x509.UniformResourceIdentifier(u) for u in uris]
        if server:
            import ipaddress

            sans.append(x509.IPAddress(ipaddress.ip_address("127.0.0.1")))
        cert = (x509.CertificateBuilder().subject_name(_name(name)).issuer_name(self.ca.subject)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - dt.timedelta(minutes=5)).not_valid_after(now + dt.timedelta(hours=1))
                .add_extension(x509.SubjectAlternativeName(sans), critical=False)
                .add_extension(x509.ExtendedKeyUsage(
                    [ExtendedKeyUsageOID.SERVER_AUTH if server else ExtendedKeyUsageOID.CLIENT_AUTH]),
                    critical=False)
                .sign(self.ca_key, hashes.SHA256()))
        cert_path, key_path = self.dir / f"{name}.crt", self.dir / f"{name}.key"
        cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))
        key_path.chmod(0o600)
        return cert_path, key_path

    def client_context(self, client_cert: tuple[Path, Path] | None = None) -> ssl.SSLContext:
        """What the SDK's ssl_context() is to the agent: TLS 1.3, the server
        verified against this CA, the client certificate presented."""
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.load_verify_locations(cadata=self.ca_pem)
        if client_cert:
            context.load_cert_chain(*map(str, client_cert))
        return context


Handler = Callable[[str, str, dict[str, str], bytes], tuple[int, dict[str, str], Any]]


class _Quiet(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):  # a refused handshake is expected here
        pass


def serve(handler: Handler, *, pki: Pki | None = None, require_client_cert: bool = True,
          client_ca: Pki | None = None) -> tuple[str, Callable[[], None], list[dict[str, Any]]]:
    """Start a local HTTP(S) server answering with `handler(method, path,
    headers, body)`. With `pki`, TLS 1.3 with a certificate for localhost;
    `require_client_cert` asks for and verifies a client certificate against
    `client_ca` (default `pki`). Returns (base URL, stop, recorded requests)."""
    seen: list[dict[str, Any]] = []

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _do(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            headers = {k.lower(): v for k, v in self.headers.items()}
            peer = None
            if isinstance(self.connection, ssl.SSLSocket):
                peer = self.connection.getpeercert()
            seen.append({"method": self.command, "path": self.path, "headers": headers, "body": body,
                         "peer_cert": peer})
            status, out_headers, payload = handler(self.command, self.path, headers, body)
            raw = json.dumps(payload).encode() if not isinstance(payload, bytes) else payload
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for k, v in out_headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = _do

    server = _Quiet(("127.0.0.1", 0), H)
    scheme = "http"
    if pki is not None:
        cert, key = pki.leaf("server", server=True, dns=["localhost"], uris=[GATEWAY_SPIFFE_ID])
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        context.load_cert_chain(str(cert), str(key))
        if require_client_cert:
            context.verify_mode = ssl.CERT_REQUIRED
            context.load_verify_locations(cadata=(client_ca or pki).ca_pem)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        scheme = "https"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def stop() -> None:
        server.shutdown()
        server.server_close()

    host = "localhost" if pki is not None else "127.0.0.1"
    return f"{scheme}://{host}:{server.server_address[1]}", stop, seen
