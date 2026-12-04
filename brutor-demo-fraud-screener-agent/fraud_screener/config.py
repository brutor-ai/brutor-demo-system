"""Environment configuration for the fraud screener."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timedelta


def _env(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    return default if value is None or value == "" else value


def _positive_int(name: str, default: int) -> int:
    raw = _env(name, str(default))
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be a whole number of seconds, got {raw!r}") from None
    if value < 1:
        raise ValueError(f"{name} must be at least 1 second, got {value}")
    return value


CREDENTIALS = ("mtls", "workload", "api_key")


@dataclass
class Settings:
    gateway_url: str = "http://core:8100"
    # The credential the screener presents (credential.py): "mtls", its
    # X.509-SVID in the TLS handshake with the gateway's mutual-TLS listener at
    # gateway_mtls_url (no Authorization header); "workload", a JWT-SVID from
    # the SPIRE Agent's Workload API at SPIFFE_ENDPOINT_SOCKET as a bearer
    # token on gateway_url; or "api_key", FRAUD_BRUTOR_API_KEY (development
    # stage only).
    credential: str = "mtls"
    # The gateway's mutual-TLS listener, and the SPIFFE ID its server
    # certificate must carry (empty: any SPIFFE ID the trust bundles verify).
    gateway_mtls_url: str = "https://core:8443"
    gateway_spiffe_id: str = "spiffe://brutor.local/brutor-core"
    spiffe_endpoint_socket: str = ""
    workload_audience: str = "brutor"
    api_key: str = ""
    tenant_id: str = "default"
    classifier_model: str = "gpt-5.2"
    public_url: str = "http://brutor-demo-fraud-screener-agent:9200"
    bind_host: str = "0.0.0.0"
    port: int = 9200
    llm_timeout_seconds: float = 20.0
    # How long a verdict stays good: the basis a completed screening reports
    # expires at as_of + this many seconds. A run policy that consumes the
    # verdict refuses a commit after that (`expired`). The stale-verdict scene
    # runs the screener with 5.
    verdict_ttl_seconds: int = 600
    log_level: str = "INFO"
    # The release's build id, e.g. the git SHA the image was built
    # from; baked in by the Dockerfile's BRUTOR_AGENT_BUILD build arg. Empty =
    # no build header. Name and version come from the installed distribution.
    agent_build: str = ""
    # The ruleset the screening judged against, reported in the outcome basis.
    fraud_ruleset: str = "fc-rules@2026.11.3"
    # Demo Ed25519 key (base64url of the 32-byte seed) the basis is signed with,
    # and the kid of its public JWK on the agent card's outcome_signing_jwks.
    # setup.py generates it into .demo.env (git-ignored). Empty = no signature.
    basis_signing_key: str = ""
    basis_signing_kid: str = "fraud-demo-1"

    def expires_at(self, as_of: datetime) -> datetime:
        """When a verdict reached at `as_of` stops being good."""
        return as_of + timedelta(seconds=self.verdict_ttl_seconds)

    @classmethod
    def from_env(cls) -> "Settings":
        credential = _env("BRUTOR_CREDENTIAL", "mtls").strip().lower()
        if credential not in CREDENTIALS:
            raise ValueError(f"BRUTOR_CREDENTIAL must be one of {CREDENTIALS}, got {credential!r}")
        return cls(
            gateway_url=_env("BRUTOR_GATEWAY_URL", "http://core:8100").rstrip("/"),
            credential=credential,
            gateway_mtls_url=_env("BRUTOR_GATEWAY_MTLS_URL", "https://core:8443").rstrip("/"),
            gateway_spiffe_id=_env("BRUTOR_GATEWAY_SPIFFE_ID", "spiffe://brutor.local/brutor-core").strip(),
            spiffe_endpoint_socket=_env("SPIFFE_ENDPOINT_SOCKET"),
            workload_audience=_env("BRUTOR_WORKLOAD_AUDIENCE", "brutor"),
            # `.demo.env` is shared by both agents and carries the screening
            # agent's key as BRUTOR_API_KEY; the fraud screener's own key is
            # FRAUD_BRUTOR_API_KEY. Prefer the specific name so the container
            # never runs as the wrong identity.
            api_key=_env("FRAUD_BRUTOR_API_KEY") or _env("BRUTOR_API_KEY"),
            tenant_id=_env("BRUTOR_TENANT_ID", "default"),
            classifier_model=_env("CLASSIFIER_MODEL", "gpt-5.2"),
            public_url=_env("A2A_PUBLIC_URL", "http://brutor-demo-fraud-screener-agent:9200").rstrip("/"),
            bind_host=_env("A2A_BIND_HOST", "0.0.0.0"),
            port=int(_env("A2A_PORT", "9200")),
            llm_timeout_seconds=float(_env("LLM_TIMEOUT_SECONDS", "20")),
            verdict_ttl_seconds=_positive_int("FRAUD_VERDICT_TTL_SECONDS", 600),
            log_level=_env("LOG_LEVEL", "INFO").upper(),
            agent_build=_env("BRUTOR_AGENT_BUILD").strip(),
            fraud_ruleset=_env("FRAUD_RULESET", "fc-rules@2026.11.3").strip(),
            basis_signing_key=_env("FRAUD_BASIS_SIGNING_KEY").strip(),
            basis_signing_kid=_env("FRAUD_BASIS_SIGNING_KID", "fraud-demo-1").strip(),
        )

    @property
    def llm_base_url(self) -> str:
        """Where the model call goes: the mutual-TLS listener for `mtls`, the
        plain listener otherwise."""
        return self.gateway_mtls_url if self.credential == "mtls" else self.gateway_url

    def credential_problems(self) -> list[str]:
        """Why the chosen credential cannot work, empty when it can."""
        if self.credential == "api_key":
            return [] if self.api_key else ["BRUTOR_CREDENTIAL=api_key and FRAUD_BRUTOR_API_KEY is empty"]
        problems = [] if self.spiffe_endpoint_socket else [
            f"BRUTOR_CREDENTIAL={self.credential} and SPIFFE_ENDPOINT_SOCKET is empty: no SVID can be fetched"]
        if self.credential == "mtls" and not self.gateway_mtls_url.lower().startswith("https://"):
            problems.append(f"BRUTOR_CREDENTIAL=mtls needs BRUTOR_GATEWAY_MTLS_URL as an https URL, "
                            f"not {self.gateway_mtls_url!r}")
        return problems
