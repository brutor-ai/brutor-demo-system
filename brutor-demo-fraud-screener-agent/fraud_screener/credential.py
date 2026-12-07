"""The credential the agent presents to the gateway.

*Who* is acting is decided by the credential alone, and the agent has three:

    mtls (default)      its X.509-SVID, presented in the TLS handshake with the
                        gateway's mutual-TLS listener (BRUTOR_GATEWAY_MTLS_URL,
                        https://core:8443). The certificate is the credential:
                        the model call carries no Authorization header at all,
                        and the gateway records it at `workload_pop` (the
                        certificate's key was proven in the handshake). The SDK
                        (brutor-agent-auth, `mtls=True`) fetches the SVID from the
                        SPIRE Agent's Workload API, presents the current one on
                        every new connection as SPIRE rotates it, and verifies the
                        gateway's own certificate against the trust bundles the
                        same Workload API returns: the gateway's trust domain
                        `brutor.local` is federated with the demo's
                        `borealis.example`, so no CA file is copied anywhere.
    workload            a JWT-SVID, fetched from the SPIRE Agent's Workload API
                        (SPIFFE_ENDPOINT_SOCKET) with audience `brutor`, sent as a
                        bearer token to the plain listener. Kept to show what the
                        gateway does with it: an identity bound to `mtls` refuses
                        it (403 CREDENTIAL_BINDING_REQUIRED, mtls_probe.py).
    api_key             the API key in FRAUD_BRUTOR_API_KEY. Development stage only:
                        an AI System in production requires workload identity, and
                        a key that works anywhere it is copied to is what that
                        requirement refuses.

`BRUTOR_CREDENTIAL` picks one. Nothing here prints or logs a token, a key or a
certificate's private key; the log names the SPIFFE ID and the expiry only.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, NamedTuple, Protocol

log = logging.getLogger("fraud_screener.credential")

MTLS = "mtls"
WORKLOAD = "workload"
API_KEY = "api_key"
CREDENTIAL_KINDS = (MTLS, WORKLOAD, API_KEY)

# The audience the gateway's workload identity provider accepts.
DEFAULT_AUDIENCE = "brutor"


class CredentialError(Exception):
    """No credential could be obtained (the Workload API refused or is unreachable)."""


class Svid(NamedTuple):
    token: str
    expires_at: float  # epoch seconds
    spiffe_id: str


class Credential(Protocol):
    kind: str

    def authorization(self) -> dict[str, str]:
        """The headers that carry the credential on this call (empty for mtls)."""
        ...


class ApiKey:
    """A static API key (development stage)."""

    kind = API_KEY

    def __init__(self, key: str):
        self._key = key

    def bearer(self) -> str:
        if not self._key:
            raise CredentialError("BRUTOR_CREDENTIAL=api_key needs FRAUD_BRUTOR_API_KEY")
        return self._key

    def authorization(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.bearer()}"}


def fetch_from_spire(audience: str, socket: str | None = None, timeout: float = 10.0) -> Svid:
    """One JWT-SVID from the SPIRE Agent's Workload API (py-spiffe). The socket
    is SPIFFE_ENDPOINT_SOCKET unless given."""
    from spiffe import WorkloadApiClient

    try:
        with WorkloadApiClient(socket_path=socket, default_timeout=timeout) as client:
            svid = client.fetch_jwt_svid(audience={audience})
    except Exception as exc:  # the client raises its own error types and grpc's
        raise CredentialError(f"the Workload API gave no JWT-SVID: {type(exc).__name__}: {exc}") from exc
    return Svid(svid.token, float(svid.expiry), str(svid.spiffe_id))


class WorkloadToken:
    """A JWT-SVID, cached and fetched again once half its lifetime has passed.

    `fetch` returns an Svid (tests inject a fake); `clock` is epoch seconds."""

    kind = WORKLOAD

    def __init__(
        self,
        audience: str = DEFAULT_AUDIENCE,
        fetch: Callable[[str], Svid] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.audience = audience
        self._fetch = fetch or fetch_from_spire
        self._clock = clock
        self._lock = threading.Lock()
        self._svid: Svid | None = None
        self._refresh_at = 0.0

    def bearer(self) -> str:
        with self._lock:
            now = self._clock()
            if self._svid is None or now >= self._refresh_at:
                svid = self._fetch(self.audience)
                if svid.expires_at <= now:
                    raise CredentialError(f"the Workload API returned an expired JWT-SVID for {svid.spiffe_id}")
                if self._svid is None or self._svid.spiffe_id != svid.spiffe_id:
                    log.info("workload identity %s (audience %s)", svid.spiffe_id, self.audience)
                self._svid = svid
                self._refresh_at = now + (svid.expires_at - now) / 2
                log.debug("JWT-SVID for %s valid until %.0f, refreshed after %.0f",
                          svid.spiffe_id, svid.expires_at, self._refresh_at)
            return self._svid.token

    def authorization(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.bearer()}"}

    @property
    def spiffe_id(self) -> str | None:
        return self._svid.spiffe_id if self._svid else None


def workload_auth(**kwargs: Any) -> Any:
    """The SDK's WorkloadAuth (brutor-agent-auth); tests pass a fake factory."""
    from brutor.auth import WorkloadAuth

    return WorkloadAuth(**kwargs)


class MutualTls:
    """The X.509-SVID over mutual TLS (brutor-agent-auth, `mtls=True`).

    One `WorkloadAuth` and one long-lived HTTP client for the process: the
    SDK's TLS context follows every SVID and trust bundle rotation, so new
    connections present the current SVID and trust the current bundles, and
    the client keeps its connections to the gateway open between calls.
    `gateway_spiffe_id` (BRUTOR_GATEWAY_SPIFFE_ID) pins the gateway's SPIFFE ID:
    its certificate must carry exactly that URI SAN. `auth_factory` builds the
    WorkloadAuth from keyword arguments (tests inject one).
    """

    kind = MTLS

    def __init__(
        self,
        gateway_url: str,
        *,
        gateway_spiffe_id: str = "",
        auth_factory: Callable[..., Any] | None = None,
    ):
        if not gateway_url.lower().startswith("https://"):
            raise ValueError(
                f"BRUTOR_CREDENTIAL=mtls needs the gateway's mutual-TLS listener as an https URL "
                f"(BRUTOR_GATEWAY_MTLS_URL), got {gateway_url!r}")
        self.gateway_url = gateway_url.rstrip("/")
        self.gateway_spiffe_id = gateway_spiffe_id or None
        self._factory = auth_factory or workload_auth
        self._lock = threading.Lock()
        self._auth: Any = None
        self._client: Any = None

    def auth_kwargs(self) -> dict[str, Any]:
        """What the WorkloadAuth is made of: the SPIFFE source, mutual TLS, the
        listener; no token exchange, no DPoP (the certificate is the proof)."""
        kwargs: dict[str, Any] = {"source": "spiffe", "mtls": True, "gateway_url": self.gateway_url}
        if self.gateway_spiffe_id:
            kwargs["gateway_spiffe_id"] = self.gateway_spiffe_id
        return kwargs

    def auth(self) -> Any:
        """The WorkloadAuth, made on first use. Blocking: the first call waits
        for the Workload API's first X.509-SVID (call it off the event loop)."""
        with self._lock:
            if self._auth is None:
                try:
                    auth = self._factory(**self.auth_kwargs())
                    auth.ssl_context()  # the first SVID and trust bundles, or the reason there are none
                except Exception as exc:  # the SDK's WorkloadTokenError, ssl and gRPC errors
                    raise CredentialError(f"no X.509-SVID for mutual TLS: {type(exc).__name__}: {exc}") from exc
                self._auth = auth
                log.info("mutual TLS to %s with the X.509-SVID%s", self.gateway_url,
                         f"; the gateway must prove {self.gateway_spiffe_id}" if self.gateway_spiffe_id else "")
            return self._auth

    def authorization(self) -> dict[str, str]:
        """No Authorization header: the certificate presented in the handshake is the credential."""
        return {}

    def async_client(self, timeout: float) -> Any:
        """The one httpx.AsyncClient of the mTLS path: the SDK's TLS context
        (TLS 1.3, the current SVID, the gateway verified) and its request
        signer (which refuses to send to any other origin). Blocking on first use."""
        import httpx

        auth = self.auth()
        with self._lock:
            if self._client is None:
                self._client = httpx.AsyncClient(
                    verify=auth.ssl_context(), auth=auth.httpx_auth(), timeout=timeout, follow_redirects=False)
            return self._client

    async def aclose(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await client.aclose()
        auth, self._auth = self._auth, None
        if auth is not None:
            auth.close()


def from_settings(
    kind: str,
    api_key: str,
    audience: str = DEFAULT_AUDIENCE,
    *,
    mtls_url: str = "",
    gateway_spiffe_id: str = "",
) -> Credential:
    if kind == API_KEY:
        return ApiKey(api_key)
    if kind == WORKLOAD:
        return WorkloadToken(audience)
    if kind == MTLS:
        return MutualTls(mtls_url, gateway_spiffe_id=gateway_spiffe_id)
    raise ValueError(f"BRUTOR_CREDENTIAL must be one of {CREDENTIAL_KINDS}, got {kind!r}")
