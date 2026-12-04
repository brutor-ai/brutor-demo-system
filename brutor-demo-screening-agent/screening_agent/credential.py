"""The credential the agent presents to the gateway.

*Who* is acting is decided by the credential alone, and the agent has three:

    dpop (default)      proof of possession (RFC 9449). The SDK (brutor-agent-auth,
                        `dpop=True`) fetches the agent's JWT-SVID from the SPIRE
                        Agent's Workload API (SPIFFE_ENDPOINT_SOCKET, audience
                        `brutor`), exchanges it at the gateway's token exchange
                        for a short-lived Brutor token bound to a key pair it
                        holds in memory only, and signs every request with a
                        proof for its method and URL (`Authorization: DPoP ...`
                        and a `DPoP` header, the gateway's nonce in it). The
                        gateway records each call at `workload_pop`: a copied
                        token is useless without the key, and a proof is good for
                        one request. The proofs name the gateway's public URL
                        (BRUTOR_GATEWAY_PUBLIC_URL), not the Compose address the
                        agent reaches it at.
    workload            a JWT-SVID sent as a bearer token. Kept to show what the
                        gateway does with it: an identity bound to `pop` refuses
                        it (403 CREDENTIAL_BINDING_REQUIRED, probe.py).
    api_key             the API key in BRUTOR_API_KEY. Development stage only:
                        an AI System in production requires workload identity, and
                        a key that works anywhere it is copied to is what that
                        requirement refuses.

`BRUTOR_CREDENTIAL` picks one. Nothing here prints or logs a token, a key or a
proof; the log names the SPIFFE ID and the expiry only.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable, NamedTuple, Protocol

log = logging.getLogger("screening_agent.credential")

DPOP = "dpop"
WORKLOAD = "workload"
API_KEY = "api_key"
CREDENTIAL_KINDS = (DPOP, WORKLOAD, API_KEY)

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
        """The headers that carry the credential on this call; empty when the
        HTTP client signs each request itself (`httpx_auth`)."""
        ...

    def httpx_auth(self) -> Any:
        """The httpx.Auth that signs every request of the gateway client, or None."""
        ...


class ApiKey:
    """A static API key (development stage)."""

    kind = API_KEY

    def __init__(self, key: str):
        self._key = key

    def bearer(self) -> str:
        if not self._key:
            raise CredentialError("BRUTOR_CREDENTIAL=api_key needs BRUTOR_API_KEY")
        return self._key

    def authorization(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.bearer()}"}

    def httpx_auth(self) -> None:
        return None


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

    def invalidate(self) -> None:
        """Fetch a new JWT-SVID on the next call (the gateway refused this one)."""
        with self._lock:
            self._refresh_at = 0.0

    def authorization(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.bearer()}"}

    def httpx_auth(self) -> None:
        return None

    @property
    def spiffe_id(self) -> str | None:
        return self._svid.spiffe_id if self._svid else None


def workload_auth(**kwargs: Any) -> Any:
    """The SDK's WorkloadAuth (brutor-agent-auth); tests pass another factory."""
    from brutor.auth import WorkloadAuth

    return WorkloadAuth(**kwargs)


class DpopToken:
    """A DPoP-bound Brutor token, from the agent's JWT-SVID (brutor-agent-auth,
    `dpop=True`).

    One WorkloadAuth for the process: one key pair, in memory only, and the
    token bound to it, exchanged again before it expires (and with a new key
    after `invalidate()`). The gateway client is signed by the SDK's httpx
    adapter, which puts `Authorization: DPoP <token>` and a fresh proof on
    every request, keeps the gateway's latest nonce and answers a
    `use_dpop_nonce` challenge once by itself; it refuses to sign a request to
    any other origin, so the token never leaves for another host.

    `public_url` is the gateway's public URL (BRUTOR_GATEWAY_PUBLIC_URL), the
    base of each proof's `htu`; empty means `gateway_url`. `auth_factory`
    builds the WorkloadAuth from keyword arguments (tests inject one).
    """

    kind = DPOP

    def __init__(
        self,
        gateway_url: str,
        *,
        public_url: str = "",
        audience: str = DEFAULT_AUDIENCE,
        auth_factory: Callable[..., Any] | None = None,
    ):
        if not gateway_url:
            raise ValueError("BRUTOR_CREDENTIAL=dpop needs the gateway (BRUTOR_GATEWAY_URL): the token exchange is there")
        self.gateway_url = gateway_url.rstrip("/")
        self.public_url = public_url.rstrip("/")
        self.audience = audience
        self._factory = auth_factory or workload_auth
        self._lock = threading.Lock()
        self._auth: Any = None

    def auth_kwargs(self) -> dict[str, Any]:
        """The WorkloadAuth: the SPIFFE source, DPoP (which implies the token
        exchange), the gateway and its public URL."""
        kwargs: dict[str, Any] = {"audience": self.audience, "source": "spiffe", "dpop": True,
                                  "gateway_url": self.gateway_url}
        if self.public_url:
            kwargs["public_url"] = self.public_url
        return kwargs

    def auth(self) -> Any:
        with self._lock:
            if self._auth is None:
                try:
                    self._auth = self._factory(**self.auth_kwargs())
                except Exception as exc:  # the SDK refuses settings that cannot work
                    raise CredentialError(f"no DPoP credential: {type(exc).__name__}: {exc}") from exc
                log.info("proof of possession (DPoP) through %s, proofs for %s",
                         self.gateway_url, self._auth.public_url)
            return self._auth

    def authorization(self) -> dict[str, str]:
        """No header here: the adapter signs each request with its own proof."""
        return {}

    def httpx_auth(self) -> Any:
        return refusals_as_credential_errors(self.auth().httpx_auth())


def refusals_as_credential_errors(adapter: Any) -> Any:
    """The SDK's httpx adapter, with its refusals (a token exchange the gateway
    refused, a second nonce challenge in a row) raised as CredentialError, the
    agent's one "nothing to authenticate with" failure (failures.py), instead
    of an error httpx and the OpenAI SDK know nothing about."""
    import httpx
    from brutor.auth import WorkloadTokenError

    class SignedRequests(httpx.Auth):
        requires_request_body = adapter.requires_request_body
        requires_response_body = adapter.requires_response_body

        def auth_flow(self, request: httpx.Request) -> Any:
            flow = adapter.auth_flow(request)
            try:
                outgoing = next(flow)
                while True:
                    response = yield outgoing
                    outgoing = flow.send(response)
            except StopIteration:
                return
            except WorkloadTokenError as exc:
                raise CredentialError(f"the gateway refused the DPoP credential: {exc}") from exc

        def __repr__(self) -> str:
            return f"SignedRequests({adapter!r})"

    return SignedRequests()


def from_settings(
    kind: str, api_key: str, audience: str = DEFAULT_AUDIENCE, *, gateway_url: str = "", public_url: str = ""
) -> Credential:
    if kind == API_KEY:
        return ApiKey(api_key)
    if kind == WORKLOAD:
        return WorkloadToken(audience)
    if kind == DPOP:
        return DpopToken(gateway_url, public_url=public_url, audience=audience)
    raise ValueError(f"BRUTOR_CREDENTIAL must be one of {CREDENTIAL_KINDS}, got {kind!r}")
