"""The mutual-TLS scene, checked against the running gateway.

    docker compose exec fraud-screener-agent python -m fraud_screener.mtls_probe

Run inside the fraud screener's container (verify.py does it), with the
container's own SPIRE Workload API, so every credential below is the agent's
real one. Five checks, each judged from what the gateway actually answered:

    federated_bundle               the Workload API returns the gateway's trust
                                   domain (brutor.local) beside the agent's own:
                                   the demo's SPIRE federates with the package's
    certificate_call               a request (the model list) over mutual TLS
                                   to the mTLS listener with the X.509-SVID and
                                   no Authorization header: 200
    bearer_on_plain_listener       the same request on the plain listener with the
                                   agent's JWT-SVID as Bearer: 403
                                   CREDENTIAL_BINDING_REQUIRED (the identity is
                                   bound to mtls), presented `bearer`
    handshake_without_certificate  a TLS connection to the mTLS listener with
                                   no client certificate, the gateway's own
                                   certificate verified against the federated
                                   bundle: the listener refuses it, no HTTP
                                   answer comes back
    trust_bundles_ready            the gateway's readiness detail: every trust
                                   bundle it holds serves (none stale, in error,
                                   distrusted or awaiting a fetch)

Prints one line per check, or with `--json` one JSON document. Exit status:
0 every check met, 1 a check not met, 2 the probe could not run (settings).
No token, key or certificate is printed.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import ssl
import sys
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

import httpx

from .config import Settings
from .credential import CredentialError, MutualTls, WorkloadToken
from .identity import current_release

MODELS_PATH = "/v1/proxy/llm/models"
BINDING_CODE = "CREDENTIAL_BINDING_REQUIRED"
NOT_SERVING = ("stale", "error", "distrusted", "awaiting_fetch")


@dataclass
class Check:
    name: str
    expected: str
    met: bool
    observed: str
    run_id: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# Reading the gateway's answers
# --------------------------------------------------------------------------- #
def parse_body(raw: bytes) -> Any:
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return raw.decode("utf-8", "replace")[:500]


def contains_code(body: Any, code: str) -> bool:
    """Whether `code` is one of the body's string values (or starts one: the
    gateway's sentences begin with their reason code), at any depth."""
    if isinstance(body, str):
        return body == code or body.startswith(f"{code}:") or body.startswith(f"{code} ")
    if isinstance(body, Mapping):
        return any(contains_code(v, code) for v in body.values())
    if isinstance(body, (list, tuple)):
        return any(contains_code(v, code) for v in body)
    return False


def find_member(body: Any, name: str) -> Any:
    """The first value of the member `name` at any depth, or None."""
    if isinstance(body, Mapping):
        if name in body:
            return body[name]
        for value in body.values():
            found = find_member(value, name)
            if found is not None:
                return found
    elif isinstance(body, (list, tuple)):
        for value in body:
            found = find_member(value, name)
            if found is not None:
                return found
    return None


def judge_certificate_call(status: int, body: Any) -> tuple[bool, str]:
    rows = body.get("data") if isinstance(body, Mapping) else None
    if status == 200 and isinstance(rows, list):
        return True, f"HTTP 200, {len(rows)} model(s) listed"
    if status == 200:
        return False, "HTTP 200, but no model list in the answer"
    return False, f"HTTP {status}"


def judge_binding_refusal(status: int, body: Any, required: str) -> tuple[bool, str]:
    """403 CREDENTIAL_BINDING_REQUIRED whose `credential_binding` member says
    the identity requires `required` and the request presented a bearer token."""
    binding = find_member(body, "credential_binding")
    binding = binding if isinstance(binding, Mapping) else {}
    seen = f"HTTP {status}, credential_binding required={binding.get('required')} presented={binding.get('presented')}"
    met = (status == 403 and contains_code(body, BINDING_CODE)
           and binding.get("required") == required and binding.get("presented") == "bearer")
    if status == 403 and not contains_code(body, BINDING_CODE):
        seen += f" (no {BINDING_CODE} in the body)"
    return met, seen


def judge_ready(status: int, body: Any) -> tuple[bool, str]:
    bundles = body.get("trust_bundles") if isinstance(body, Mapping) else None
    if not isinstance(bundles, Mapping):
        return False, f"HTTP {status}, no trust_bundles detail in the readiness answer"
    counts = {k: bundles.get(k) for k in ("ok", "degraded", "grace", *NOT_SERVING, "not_loaded")}
    bad = {k: counts[k] for k in NOT_SERVING if isinstance(counts[k], int) and counts[k] > 0}
    serving = sum(counts[k] or 0 for k in ("ok", "degraded", "grace") if isinstance(counts[k], int))
    text = ", ".join(f"{k}={v}" for k, v in counts.items() if v is not None)
    return (not bad and serving >= 1 and (counts["ok"] or 0) >= 1), text


# --------------------------------------------------------------------------- #
# The checks
# --------------------------------------------------------------------------- #
def gateway_trust_domain(settings: Settings) -> str:
    """The gateway's trust domain: from the SPIFFE ID it must prove, else the
    package's own (brutor.local)."""
    sid = settings.gateway_spiffe_id
    if sid.startswith("spiffe://"):
        return sid[len("spiffe://"):].split("/", 1)[0]
    return "brutor.local"


def federated_authorities(settings: Settings, source_factory: Callable[..., Any] | None = None) -> list[Any]:
    """The X.509 authorities the agent's Workload API returns for the gateway's
    trust domain ([] when it returns none)."""
    from spiffe import TrustDomain, X509Source

    factory = source_factory or X509Source
    source = factory(socket_path=settings.spiffe_endpoint_socket or None, timeout_in_seconds=10)
    try:
        bundle = source.get_bundle_for_trust_domain(TrustDomain(gateway_trust_domain(settings)))
        return list(bundle.x509_authorities) if bundle is not None else []
    finally:
        source.close()


def check_federated_bundle(authorities: list[Any], trust_domain: str) -> Check:
    met = len(authorities) >= 1
    return Check("federated_bundle", f"the Workload API returns the bundle of {trust_domain}", met,
                 f"{len(authorities)} authority(ies) of {trust_domain}"
                 + ("" if met else ": is the fraud screener's entry registered with -federatesWith "
                                   f"spiffe://{trust_domain}, and has the demo's SPIRE fetched the bundle?"))


def check_certificate_call(settings: Settings, client: httpx.Client, release_headers: Mapping[str, str]) -> Check:
    """The model list (`GET /v1/proxy/llm/models`) over mutual TLS: authenticated
    by the certificate alone, like every governed route, with no model call and
    no run of the AI System (the screener roots none of its own; its calls at
    workload_pop that verify.py reads back are the ones it serves)."""
    base = settings.gateway_mtls_url
    headers = {"Accept": "application/json", "X-Tenant-ID": settings.tenant_id, **release_headers}
    response = client.get(f"{base}{MODELS_PATH}", headers=headers)
    sent = {k.lower() for k in response.request.headers}
    met, seen = judge_certificate_call(response.status_code, parse_body(response.content))
    if "authorization" in sent:
        met, seen = False, seen + "; the request carried an Authorization header"
    return Check("certificate_call", "HTTP 200 over mutual TLS with the X.509-SVID, no Authorization header",
                 met, seen, detail={"listener": base})


def check_bearer_on_plain(settings: Settings, client: httpx.Client, bearer: str,
                          release_headers: Mapping[str, str]) -> Check:
    headers = {"Accept": "application/json", "X-Tenant-ID": settings.tenant_id, **release_headers,
               "Authorization": f"Bearer {bearer}"}
    response = client.get(f"{settings.gateway_url}{MODELS_PATH}", headers=headers)
    met, seen = judge_binding_refusal(response.status_code, parse_body(response.content), "mtls")
    return Check("bearer_on_plain_listener",
                 f"HTTP 403 {BINDING_CODE} (required mtls, presented bearer) for the JWT-SVID on the plain listener",
                 met, seen, detail={"listener": settings.gateway_url})


def handshake_without_certificate(url: str, authorities_pem: str, timeout: float = 10.0) -> tuple[str, str]:
    """Connect to the mTLS listener at `url` with no client certificate, the
    server verified against `authorities_pem` and the URL's host name. Returns
    (`refused` | `accepted` | `server_unverified` | `unreachable` | `no_answer`, detail)."""
    parts = urlsplit(url)
    host, port = parts.hostname or "", parts.port or 443
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.load_verify_locations(cadata=authorities_pem)
    try:
        raw = socket.create_connection((host, port), timeout=timeout)
    except OSError as exc:
        return "unreachable", f"{host}:{port}: {exc}"
    try:
        with context.wrap_socket(raw, server_hostname=host) as tls:
            # TLS 1.3: the server's refusal of a missing certificate arrives
            # after the client's Finished, so it is read, not handshaken.
            tls.sendall(f"GET /health HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
            data = tls.recv(64)
    except ssl.SSLCertVerificationError as exc:
        return "server_unverified", f"the gateway's certificate did not verify: {exc.verify_message or exc}"
    except ssl.SSLError as exc:
        return "refused", f"TLS alert: {exc.reason or exc}"
    except (ConnectionResetError, BrokenPipeError) as exc:
        return "refused", f"connection closed: {type(exc).__name__}"
    except TimeoutError:
        return "no_answer", f"no answer within {timeout:.0f} s"
    finally:
        raw.close()
    if data.startswith(b"HTTP/"):
        return "accepted", "the listener answered HTTP to a client without a certificate"
    return "refused", "connection closed with no answer"


def check_handshake(url: str, authorities_pem: str) -> Check:
    verdict, seen = handshake_without_certificate(url, authorities_pem)
    return Check("handshake_without_certificate", "the mTLS listener refuses a client without a certificate",
                 verdict == "refused", f"{verdict}: {seen}", detail={"listener": url})


def check_ready(settings: Settings, client: httpx.Client) -> Check:
    response = client.get(f"{settings.gateway_url}/ready", headers={"Accept": "application/json"})
    met, seen = judge_ready(response.status_code, parse_body(response.content))
    return Check("trust_bundles_ready", "every trust bundle the gateway holds serves (ok, none stale)", met, seen)


def authorities_to_pem(authorities: list[Any]) -> str:
    from cryptography.hazmat.primitives.serialization import Encoding

    return "".join(cert.public_bytes(Encoding.PEM).decode("ascii") for cert in authorities)


def run(settings: Settings, *, mtls: MutualTls | None = None, svid: WorkloadToken | None = None,
        source_factory: Callable[..., Any] | None = None, plain: httpx.Client | None = None) -> list[Check]:
    release_headers = current_release(settings.agent_build).headers()
    trust_domain = gateway_trust_domain(settings)
    checks: list[Check] = []

    authorities = federated_authorities(settings, source_factory)
    checks.append(check_federated_bundle(authorities, trust_domain))

    mtls = mtls or MutualTls(settings.gateway_mtls_url, gateway_spiffe_id=settings.gateway_spiffe_id)
    try:
        auth = mtls.auth()
        with httpx.Client(verify=auth.ssl_context(), auth=auth.httpx_auth(),
                          timeout=settings.llm_timeout_seconds, follow_redirects=False) as client:
            checks.append(check_certificate_call(settings, client, release_headers))
    except (CredentialError, httpx.HTTPError, ssl.SSLError) as exc:
        checks.append(Check("certificate_call", "HTTP 200 over mutual TLS with the X.509-SVID", False,
                            f"no call: {type(exc).__name__}: {exc}"))

    own_plain = plain is None
    plain = plain or httpx.Client(timeout=settings.llm_timeout_seconds, follow_redirects=False)
    try:
        try:
            bearer = (svid or WorkloadToken(settings.workload_audience)).bearer()
            checks.append(check_bearer_on_plain(settings, plain, bearer, release_headers))
        except (CredentialError, httpx.HTTPError) as exc:
            checks.append(Check("bearer_on_plain_listener", f"HTTP 403 {BINDING_CODE}", False,
                                f"no call: {type(exc).__name__}: {exc}"))
        if authorities:
            checks.append(check_handshake(settings.gateway_mtls_url, authorities_to_pem(authorities)))
        else:
            checks.append(Check("handshake_without_certificate",
                                "the mTLS listener refuses a client without a certificate", False,
                                f"not judged: no bundle of {trust_domain} to verify the gateway with"))
        try:
            checks.append(check_ready(settings, plain))
        except httpx.HTTPError as exc:
            checks.append(Check("trust_bundles_ready", "every trust bundle the gateway holds serves", False,
                                f"no answer: {type(exc).__name__}: {exc}"))
    finally:
        if own_plain:
            plain.close()
    return checks


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fraud_screener.mtls_probe", description=__doc__.split("\n\n")[0])
    parser.add_argument("--json", action="store_true", help="print one JSON document")
    args = parser.parse_args(argv)
    try:
        settings = Settings.from_env()
    except ValueError as exc:
        print(f"mtls_probe: {exc}", file=sys.stderr)
        return 2
    if not settings.spiffe_endpoint_socket:
        print("mtls_probe: SPIFFE_ENDPOINT_SOCKET is empty: the probe needs the agent's Workload API",
              file=sys.stderr)
        return 2
    if not settings.gateway_mtls_url.lower().startswith("https://"):
        print(f"mtls_probe: BRUTOR_GATEWAY_MTLS_URL must be the mTLS listener's https URL, "
              f"not {settings.gateway_mtls_url!r}", file=sys.stderr)
        return 2
    os.environ.setdefault("BRUTOR_TENANT_ID", settings.tenant_id)
    checks = run(settings)
    met = all(c.met for c in checks)
    if args.json:
        print(json.dumps({"probe": "fraud_screener.mtls", "met": met, "checks": [asdict(c) for c in checks]}))
    else:
        for c in checks:
            print(f"{'✓' if c.met else '✗'} {c.name}: {c.observed}" + (f" (run {c.run_id})" if c.run_id else ""))
    return 0 if met else 1


if __name__ == "__main__":
    sys.exit(main())
