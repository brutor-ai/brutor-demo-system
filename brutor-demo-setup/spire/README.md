# Workload identity for the demo's agents (SPIRE)

The two agents do not authenticate with API keys, and neither presents a
bearer token. Each gets its identity from
[SPIRE](https://spiffe.io/docs/latest/spire-about/), which issues it to the
agent's container only after checking which container is asking, and each
proves on every call that it holds the private key of that identity:

| Agent | SPIFFE ID (the identity's subject) | Agent identity | Presents | Binding |
|---|---|---|---|---|
| screening agent | `spiffe://borealis.example/brutor-demo/screening-agent` | `brutor-demo-screening-worker` | its JWT-SVID exchanged for a DPoP-bound token, a proof per request | `pop` |
| fraud screener | `spiffe://borealis.example/brutor-demo/fraud-screener-agent` | `brutor-demo-fraud-screener` | its X.509-SVID over mutual TLS, no token | `mtls` |

Both calls are recorded at the credential level `workload_pop`, which a
high-risk AI System requires in production. The identity's credential binding
makes the gateway refuse anything else from that agent (403
`CREDENTIAL_BINDING_REQUIRED`), its own JWT-SVID as a bearer token included.

## Two trust domains

```
   borealis.example (this demo's SPIRE)              brutor.local (Brutor Agent Control's SPIRE,
                                                                   ./docker-start.sh --with-spire --with-mtls)
   brutor-demo-spire-server                          spire-server
     bundle endpoint :8444 (https_web) ─────────────▶ Core Gateway: trust bundle source of the
     │                                                  demo's IdP; verifies every JWT-SVID and
     │                                                  X.509-SVID of borealis.example
     │ federates_with "brutor.local" ◀──────────────── bundle endpoint :8444 (https_web)
     ▼
   brutor-demo-spire-agent (Workload API)            spire-tls-helper ─▶ the gateway's mTLS server
     screening agent: JWT-SVID                         certificate, the X.509-SVID of
     fraud screener: X.509-SVID + the bundle of         spiffe://brutor.local/brutor-core
       brutor.local (-federatesWith)
```

- The gateway trusts the agents through the demo's **bundle endpoint**
  (`https://brutor-demo-spire-server:8444`), the one trust bundle source of
  the demo's identity provider (setup.py adds it through
  `POST /v1/admin/idps/{idp_id}/trust-bundle-sources`, kind `https_web`, the
  grace at its default). The identity provider has no JWKS URI: the bundle's
  JWT authorities verify the JWT-SVIDs and its X.509 authorities the
  X.509-SVIDs, and the gateway refetches the bundle at SPIRE's refresh hint, so
  a rotation of the demo's CA needs nothing on the gateway.
- The fraud screener trusts the gateway through **federation**. The demo's
  SPIRE Server fetches the bundle of `brutor.local` from the package's bundle
  endpoint (`https://spire-server:8444`), and the fraud screener's registration
  entry federates with it (`-federatesWith spiffe://brutor.local`), so its
  Workload API returns that bundle next to its own. The SDK verifies the
  gateway's server certificate (itself a SPIRE X.509-SVID that rotates hourly)
  against it and checks its SPIFFE ID, `spiffe://brutor.local/brutor-core`:
  nothing is copied to the agent, through every rotation of either CA.

## What runs

| Service | Image | Role |
|---|---|---|
| `brutor-demo-spire-server` | `ghcr.io/spiffe/spire-server:1.15.5` (by digest) | The trust domain `borealis.example`: registration entries, signing keys, the bundle endpoint on 8444, the federation with `brutor.local`. `server.conf` |
| `brutor-demo-spire-oidc` | `ghcr.io/spiffe/oidc-discovery-provider:1.15.5` (by digest) | Publishes the signing keys at `https://brutor-demo-spire-oidc:8443/keys` and the discovery document, over https only, for other relying parties and `curl`. The gateway takes the same keys from the bundle. `oidc-discovery-provider.conf` |
| `brutor-demo-spire-agent` | `ghcr.io/spiffe/spire-agent:1.15.5` (by digest) | Serves the Workload API on a unix socket that both agents mount, and attests every caller. `agent.conf` |
| `brutor-demo-spire-certs` | Brutor Agent Control's own Control Plane image | Runs once before SPIRE starts: signs the certificates of the bundle endpoint and of the OIDC Discovery Provider with Brutor Agent Control's installation CA (below) |

Every service is named `brutor-demo-spire-*`: the demo shares the docker
network with Brutor Agent Control, whose SPIRE services are `spire-server`,
`spire-agent` and `spire-oidc`, and a second service of the same name would
answer for those names too.

`./demo.sh up` (or `./demo.sh spire` alone) first checks that the gateway's
mutual-TLS listener answers on `core:8443` with the gateway's SPIFFE ID, and
stops, naming `./docker-start.sh --with-spire --with-mtls`, when it does not. Then it
signs the certificates, starts SPIRE, attests the SPIRE Agent, waits for the
bundle of `brutor.local`, and registers the two agents. Then `setup.py`
registers the demo's SPIRE as an identity provider of the tenant
(`/v1/admin/idps`: the SPIFFE preset, workload kind `spiffe` and trust domain
`borealis.example`, issuer `https://brutor-demo-spire-oidc:8443`, workload
audience `brutor`, the trust bundle source), waits until the gateway serves
the bundle (`GET /v1/admin/idps/{idp_id}/trust-bundle-status`: `ok`), gives
each agent identity its SPIFFE ID as subject and binds it.

## HTTPS, under Brutor Agent Control's installation CA

Brutor Agent Control accepts a SPIFFE issuer and a trust bundle endpoint over
https only, and verifies an `https_web` endpoint under Web PKI: its
installation CA and the system roots. So the demo's two HTTPS endpoints serve
TLS alone, and their certificates are signed by the CA that Brutor Agent
Control makes for its own installation. Its package makes that CA with the
one-shot `install-ca` job (which also signs its Valkey's and its own SPIRE's
certificates), and the gateway and the Control Plane already trust it
(`BRUTOR_EXTRA_CA_FILE`).

`demo.sh spire` (and `demo.sh up`) has that same CA sign the demo's
certificates, before SPIRE starts:

1. It finds the running Control Plane on the docker network (`brutor-network`,
   or `BRUTOR_NETWORK`) and, from its Compose labels, the installation's CA
   volume (`install_ca` of that Compose project: the Community package or the
   Enterprise trial bundle, whatever the project is called) and the exact
   Control Plane image it runs.
2. It runs `brutor-demo-spire-certs`: that image's own `install-ca` module
   with `--existing-ca` (sign with the CA that is there, never make one), for
   `brutor-demo-spire-oidc` (names `brutor-demo-spire-oidc`, `localhost`,
   `127.0.0.1`) and `brutor-demo-spire-server` (the bundle endpoint). No
   network, a read-only root, no capability but the one that hands each key to
   its server's user. The certificates and keys go to the demo's volumes
   `brutor-demo-spire-oidc-tls` and `brutor-demo-spire-server-tls`; the CA
   certificate alone to `spire/runtime/install-ca/ca.crt` (git-ignored).
3. It starts SPIRE and checks the keys over https against that CA:

   ```bash
   curl --cacert spire/runtime/install-ca/ca.crt https://localhost:9208/keys
   ```

Each run signs again only what is due: a certificate that expires within 30
days, or one signed by a CA Brutor Agent Control has since made anew (after
`docker compose down -v` of its package). Both servers read their files again
every minute, so a renewed certificate is served without a restart.

The same CA certificate is how the demo's SPIRE Server trusts the package's
bundle endpoint for the federation. SPIRE's `https_web` federation client
verifies the endpoint with Go's system roots, and Go reads them from the file
`SSL_CERT_FILE` names: the compose file mounts `ca.crt` read-only
(`BRUTOR_PACKAGE_CA_FILE`, `.env`) and names it there, so the server trusts
the package's endpoint and nothing else. Go reads the roots once per process,
so when the installation's CA changes `demo.sh` restarts the server.

Why this design rather than a CA of the demo's own: the gateway trusts the
installation's CA from its first start, so there is nothing to hand over and
nothing to restart, and there is one CA to rotate. The CA's key never leaves
Brutor Agent Control's volume, and nothing of the demo mounts it while it runs:
the signing is Brutor Agent Control's own code, in its own image, in a
container that lives for the signing alone. A demo with a CA of its own would
need its CA certificate added to the gateway's trust (`BRUTOR_EXTRA_CA_FILE`),
and the gateway and the Control Plane restarted to read it, before every first
run.

## How a call is authenticated

**The screening agent (DPoP).**

1. The SDK (`brutor-agent-auth`, `dpop=True`) asks the Workload API
   (`SPIFFE_ENDPOINT_SOCKET`) for a JWT-SVID with audience `brutor`. The SPIRE
   Agent attests the caller first (below).
2. It generates a key pair in memory (ES256, never written anywhere) and
   exchanges the JWT-SVID at the gateway's token exchange (`POST
   /v1/auth/token`) with a DPoP proof: the gateway verifies the JWT-SVID
   against the bundle's JWT authorities and issues a short-lived Brutor token
   bound to the key (`cnf.jkt`, `token_type` `DPoP`).
3. Every request carries `Authorization: DPoP <token>` and a `DPoP` header: a
   proof signed with the key, for that request's method and URL (the gateway's
   public URL, `BRUTOR_GATEWAY_PUBLIC_URL`), with a new `jti`, the token's hash
   and the gateway's current nonce. The gateway checks the proof and that its
   `jti` was never used: a replayed request is refused, and a copied token
   without the key is useless.

**The fraud screener (mutual TLS).**

1. The SDK (`mtls=True`) asks the Workload API for the agent's X.509-SVID
   (one hour, renewed by SPIRE) and the trust bundles, its own trust domain's
   and the federated `brutor.local`.
2. It connects to the gateway's mutual-TLS listener (`https://core:8443`),
   TLS 1.3, presents the X.509-SVID and verifies the gateway's certificate
   against the bundle of `brutor.local` and its SPIFFE ID.
3. The gateway verifies the X.509-SVID against the bundle of
   `borealis.example`, resolves the agent identity by its SPIFFE ID, and
   records the call at `workload_pop`. The request carries no `Authorization`
   header at all.

**Attestation.** With the **docker workload attestor** (default) the SPIRE
Agent reads the calling process's container through the Docker socket: the
container must carry the label `io.brutor.demo.workload` with the value a
registration entry names (`screening-agent`, `fraud-screener-agent`). Nothing
the caller sends about itself counts. A container without the label gets no
identity (`PERMISSION_DENIED`).

## Bootstrap and the join token

The SPIRE Agent's own node is attested with SPIRE's `join_token` node attestor:
`demo.sh` generates a single-use token on the server (`spire-server token
generate`, ten-minute lifetime), passes it to the agent's first start only, and
never prints it. Once attested, the agent keeps its identity in its data volume
and renews it itself; `demo.sh spire` generates a new token only when the agent
is not healthy. The agent trusts the server by its CA bundle, which `demo.sh`
writes to `spire/runtime/bundle.pem` (git-ignored) from `spire-server bundle
show`. The agent's own SPIFFE ID contains the (spent) token, which SPIRE logs.

A cloud or Kubernetes deployment uses its platform's node attestor (`aws_iid`,
`gcp_iit`, `azure_msi`, `k8s_psat`) instead of join tokens.

## Fallback: no Docker socket

The docker workload attestor needs the Docker socket (mounted read-only) and the
host's process table (`pid: host`) in the SPIRE Agent's container. If the socket
may not be given to it, attest by user id instead:

```bash
SPIRE_WORKLOAD_ATTESTOR=unix ./demo.sh up      # or: ./demo.sh spire
```

`demo.sh` then lays `docker-compose.unix-attestor.yml` over the compose file: the
SPIRE Agent runs with `agent-unix.conf` (the `unix` workload attestor, no Docker
socket), and the registration entries select `unix:uid:10101` (screening agent)
and `unix:uid:10102` (fraud screener), the fixed user ids the agents' images run
as. Node attestation stays the join token. Set the same variable for every later
`demo.sh` command (or put it in `.env`).

## What this shows, and what it does not

- The credentials are attested, short-lived and bound to a key the agent holds:
  a copied token or request is refused (`verify.py` runs both agents' probes:
  the replayed request, the bound token as a bearer, the JWT-SVID on its own,
  a TLS connection without the certificate), and only the labelled container
  (or, in the fallback, the user id) can get a new identity.
  Neither identity has an API key: `./demo.sh copied-key` shows the Control
  Plane refusing one for an agent bound to `pop` or `mtls`.
- The Docker host is the trust boundary. Anyone who can start a container on it
  with the label (or run a process as the user id) can obtain the identity; that is
  what the docker and unix attestors attest. Production attests on stronger
  selectors (image digest, Kubernetes service account) on hosts that only the
  platform controls.
- The bundle endpoint and the OIDC Discovery Provider serve https under Brutor
  Agent Control's installation CA, at names inside the docker network. A
  deployment whose agents and gateway run elsewhere serves the bundle endpoint
  at a public name, with a certificate of a public CA (SPIRE's `acme`) or of a
  private CA the gateway trusts (`BRUTOR_EXTRA_CA_FILE`), or uses the
  `https_spiffe` profile, where the endpoint is authenticated by its own
  X.509-SVID.
- The Core Gateway must be allowed to fetch the bundle: the stack's
  `BRUTOR_OUTBOUND_ALLOW_HOSTS` lists `brutor-demo-spire-server` (next to the
  demo's MCP servers and the fraud screener, which the gateway calls as well).
  `setup.py` reads the running gateway's value and stops, naming the value to
  set, when one is missing.
