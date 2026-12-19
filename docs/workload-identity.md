# Workload identity, with proof of possession

How the two agents authenticate without API keys or bearer tokens: SPIRE, DPoP and mutual TLS, the two trust domains, and the probes `verify.py` runs. Part of the [Brutor Demo System](../README.md).

Neither agent has an API key, and neither presents a bearer
token. Each gets its identity from the demo's SPIRE (trust domain
`borealis.example`), which issues it only to the attested container (docker
workload attestor: the container's `io.brutor.demo.workload` label), and each
proves on every call that it holds that identity's private key, the
credential level `workload_pop`. That is what a high-risk AI System requires
in production, so both AI Systems go to `active`:

| Scene | Agent | What it presents | Its identity's binding |
|---|---|---|---|
| **DPoP** (RFC 9449) | screening agent (high-risk Demo System) | its JWT-SVID, exchanged at the gateway for a short-lived token bound to a key pair it holds in memory; every request carries the token and a proof for that request's method and URL | `pop` |
| **mutual TLS** | fraud screener (minimal-risk Fraud Screener) | its X.509-SVID, in the TLS handshake with the gateway's mutual-TLS listener; the request carries no `Authorization` header | `mtls` |

Both use the SDK `brutor-agent-auth` 0.2.0 (`dpop=True`, `mtls=True`). A
binding makes the gateway refuse every other credential of the agent, on
every call and at every lifecycle stage (403 `CREDENTIAL_BINDING_REQUIRED`):
its JWT-SVID as a bearer token too.

**Two trust domains.** The gateway runs in Brutor Agent Control's own trust
domain, `brutor.local` (`./docker-start.sh --with-spire --with-mtls`): its mutual-TLS
server certificate is the gateway's X.509-SVID,
`spiffe://brutor.local/brutor-core`, renewed hourly. The trust runs both ways
through SPIFFE bundle endpoints, with nothing copied:

- the gateway trusts the agents through the demo's bundle endpoint
  (`https://brutor-demo-spire-server:8444`, `https_web`), the one trust bundle
  source of the demo's identity provider, which `setup.py` adds through
  `POST /v1/admin/idps/{idp_id}/trust-bundle-sources`; the bundle's authorities
  verify the JWT-SVIDs and the X.509-SVIDs alike, and the gateway refetches it
  as SPIRE rotates its CA;
- the fraud screener trusts the gateway through federation: the demo's SPIRE
  Server fetches the bundle of `brutor.local` from the package's bundle
  endpoint, the fraud screener's registration entry federates with it, and the
  SDK verifies the gateway's certificate against it and checks its SPIFFE ID.

Both bundle endpoints serve https under Brutor Agent Control's installation
CA: `demo.sh` has that CA sign the demo's certificates, and the demo's SPIRE
Server trusts the package's endpoint by that CA alone (`SSL_CERT_FILE`).
Details, the picture, why that design, the join-token bootstrap and the
fallback without the Docker socket:
[brutor-demo-setup/spire/README.md](../brutor-demo-setup/spire/README.md).

**What `verify.py` shows.** It runs a probe in each agent's container
(`docker compose exec`) and judges what the gateway answers:

| Probe | Request | The gateway answers |
|---|---|---|
| DPoP | one request (the model list) through a client signed as the agent's is | 200 |
| | the identical request again | 401 `invalid_dpop_proof` (`dpop_replayed`) |
| | the bound token as `Bearer`, without its proof | 401 `invalid_token` (`dpop_bound_token_as_bearer`) |
| | the agent's JWT-SVID as `Bearer` | 403 `CREDENTIAL_BINDING_REQUIRED` (required `pop`, presented a bearer token) |
| mutual TLS | one request (the model list) over the mTLS listener with the X.509-SVID, no `Authorization` header | 200 |
| | the agent's JWT-SVID as `Bearer` on the plain listener | 403 `CREDENTIAL_BINDING_REQUIRED` (required `mtls`) |
| | a TLS connection without a client certificate | the handshake is refused |
| | the gateway's readiness | every trust bundle serves |

The probes make no model call and open no run of the systems they check (the
authenticated requests are the model list). Then `verify.py` reads back what the Control Plane recorded of
the agents' own traffic: the trust bundle `ok`, the
fraud screener's calls as `x509_svid` credentials grouped by its SPIFFE ID
(`x509:spiffe://borealis.example/brutor-demo/fraud-screener-agent`, with the
number of certificates), calls at `workload_pop` in both systems' Identity
summaries, and no call of either agent admitted below `workload_pop` since its
binding was set.

**No key can stand in for them.** A key never authenticates an agent bound to
`pop` or `mtls`, so with workload identity neither identity has one (`setup.py`
revokes the keys an API-key walkthrough left before it binds them). The rule is
held where a key would come from, and again where one would be used:

- the Control Plane binds no key to such an agent (409
  `credential_binding_refuses_api_key` when one is minted) and binds no agent
  that still has a live key (409, naming the `api_key_ids`);
- the gateway refuses such a key on every request, at authentication (403
  `CREDENTIAL_BINDING_REQUIRED`), as it refuses the agents' bearer JWT-SVIDs
  (the probes above).

`./demo.sh copied-key` (`copied_key.py`) asks the Control Plane, as the
administrator, for the key someone would want to copy: one bound to each agent,
in its AI System and in the organisation group, outside both systems, where
their identity policies do not apply and the binding stands in the way. It reports each answer,
409 `credential_binding_refuses_api_key` (or 422
`key_refused_by_identity_policy`, when the system's identity policy refuses the
key before the binding is asked), requires each agent to be refused by its
binding at least once, and exits 1 if a key is minted (it revokes that key at
once). The development-stage walkthrough (`BRUTOR_DEMO_AUTH=api_key`) binds
the identities to `any` instead, the binding a key authenticates under, and
mints their keys into `.demo.env`, for the development stage.
