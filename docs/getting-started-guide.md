# Getting started with the Brutor Demo System

From a freshly downloaded Brutor Agent Control Community Edition package to a
governed agent run, a decision held for a person, and that decision approved.
The outputs below are examples of what the scripts print; identifiers, counts
and timings are your installation's.

The Demo System is a loan pre-screening agent for a fictional lender. It works
through two models, two MCP servers, a skill and a second agent over A2A, and
every one of those calls goes through the Core Gateway. All data is synthetic.
[README.md](../README.md) describes what it shows; [DESIGN.md](../DESIGN.md) is
the design.

## What you need

- Docker with Compose v2 (`docker compose version`).
- Python 3.11 or later, for the set-up scripts.
- An OpenAI API key. The demo uses `gpt-5.2` and `gpt-5.5` by default; one
  screening run makes three model calls.
- Free ports: 3014, 3015, 9200, 9201 and 9208 for the demo, and 3002, 5050 and
  8100 for Brutor Agent Control.
- The Brutor Agent Control Community Edition package, release 0.11.34 or later
  (it carries workload identity and proof of possession), from
  https://trial.brutor.ai/community/ ("Download Community Edition").

## 1. Start Brutor Agent Control

In the unzipped package folder, start it with its SPIRE and the gateway's
mutual-TLS listener:

```bash
./docker-start.sh --with-spire --with-mtls
docker compose ps
```

The package's `.env` already holds its secrets and the administrator's
password, generated for your download. There is nothing to edit and no license
key. `docker-start.sh` checks this machine, starts the stack and waits until it
is healthy. (In a clone of https://github.com/brutor-ai/brutor-agent-control the
package is `deploy/compose`, and
`COMPOSE_FILE=docker-compose.yml:docker-compose.build.yml ./docker-start.sh --with-spire --with-mtls`
there fills the empty secrets in its `.env`, builds every image from source and
starts the same stack.)
All seven services (`admin-console`, `control-plane`, `core`, `postgres`,
`redis`, `skill-runner`, `witness`) must be `healthy`, and with them the SPIRE
services of `--with-spire` and the gateway's TLS helper of `--with-mtls`.

`--with-spire` gives Brutor Agent Control its own SPIFFE trust domain,
`brutor.local`, with a bundle endpoint at `https://spire-server:8444`.
`--with-mtls` opens the gateway's mutual-TLS listener on `core:8443` (published
on `127.0.0.1:8443`), whose server certificate is the gateway's own X.509-SVID,
`spiffe://brutor.local/brutor-core`, renewed hourly. The demo's fraud screener
calls the gateway there with its own X.509-SVID. Without the listener the demo
stops at its first step and names this command. The package's own
`docs/getting-started-guide.md` covers the first start, sign-in and a first API
key.

Do not export `COMPOSE_PROJECT_NAME` in the shell you start the package from:
it overrides the package's project name, and `docker compose down` then does
nothing, without saying so.

## 2. Configure the demo

```bash
git clone https://github.com/brutor-ai/brutor-demo-system.git
cd brutor-demo-system/brutor-demo-setup
cp .env.example .env
```

Set two values in `.env` (the other values have working defaults):

```bash
OPENAI_API_KEY=...                           # your key
BRUTOR_ENV_FILE=/path/to/the/package/.env    # the Community package's .env
```

`BRUTOR_ENV_FILE` is how the demo signs in. Brutor Agent Control has no stock
password: the administrator's password is `BRUTOR_DEFAULT_TENANT_ADMIN_PASSWORD` in
the package's `.env`, and the demo reads the administrator's user name and
password from that file and nothing else. Leave `ADMIN_USER` and
`ADMIN_PASSWORD` empty unless you changed the password in the Admin Console:
they are read first, so a value left there from another installation wins over
the package's.

The contracts the demo puts in force are approved by a second administrator,
`approver`: the administrator who mints a contract may not approve it (separation
of duty, `403 self_approval_refused`). If you already created `approver` (the
Getting Started video does, for the Hello World agent), set its password too:

```bash
APPROVER_PASSWORD=...                        # the password of admin user `approver`
```

Otherwise leave it empty: setup creates `approver` and writes its generated
password into `brutor-demo-setup/.env` as `APPROVER_PASSWORD`.

The agents' image builds install their SDK, `brutor-agent-auth` 0.2.0, from
PyPI; `sdk-wheels/README.md` shows how to build them with a wheel of your own
instead.

## 3. Start the demo

Before that, allow the Core Gateway to reach the demo's containers: in the
package's `.env`, set
`BRUTOR_OUTBOUND_ALLOW_HOSTS=witness,brutor-demo-spire-server,brutor-demo-applications-mcp,brutor-demo-credit-bureau-mcp,brutor-demo-fraud-screener-agent`
and start the package again (`./docker-start.sh --with-spire --with-mtls` in its
folder). The gateway refuses outbound calls to private addresses (the Docker
network included) that are not listed; the package adds its own `spire-oidc`
and `spire-server`. `setup.py` reads the running gateway's value before it
creates anything and stops, naming the value to set, when a host is missing.

```bash
python3 -m venv .venv && source .venv/bin/activate
python -m pip install -r requirements.txt
./demo.sh up
```

`demo.sh up` checks the gateway's mutual-TLS listener, starts SPIRE (the
agents' workload identity, trust domain `borealis.example`: server with its
bundle endpoint, agent and OIDC Discovery Provider, see `spire/README.md`),
builds four images, starts the two MCP servers and the fraud screener,
provisions the AI System through the Control Plane, and starts the screening
agent. The four containers join the package's Docker network `brutor-network`
and call the Core Gateway as `http://core:8100`; the fraud screener calls its
mutual-TLS listener as `https://core:8443`.

The demo's two HTTPS endpoints, the SPIRE Server's bundle endpoint (which the
gateway fetches the demo's trust bundle from) and the OIDC Discovery Provider,
serve https only. Before SPIRE starts, `demo.sh` has the package's own
installation CA sign both certificates (the `install-ca` module of the
package's Control Plane image, run with `--existing-ca` against the package's
CA volume, which it finds from the running Control Plane). The gateway already
trusts that CA, so nothing else is set and nothing restarts. The same CA
certificate is how the demo's SPIRE Server trusts the package's bundle
endpoint: it federates with `brutor.local`, so the fraud screener can verify
the gateway's certificate. What `demo.sh` prints there:

```text
Checking the gateway's mutual-TLS listener (core:8443)
  ✓ the gateway answers TLS 1.3 at core:8443 as spiffe://brutor.local/brutor-core
Signing the bundle endpoint's and the OIDC Discovery Provider's certificates with Brutor Agent Control's installation CA
  ✓ ... (CA volume brutor-agent-control_install_ca)
Starting SPIRE: server and OIDC Discovery Provider
  ✓ brutor-demo-spire-oidc answers (https://localhost:9208/keys)
Waiting for the bundle of brutor.local (https://spire-server:8444, the package's SPIRE)
  ✓ federated with brutor.local
Registering the agents' workload identities (docker attestor)
  ✓ spiffe://borealis.example/brutor-demo/screening-agent (docker:label:io.brutor.demo.workload:screening-agent) registered
  ✓ spiffe://borealis.example/brutor-demo/fraud-screener-agent (docker:label:io.brutor.demo.workload:fraud-screener-agent) registered, federates with brutor.local
```

Without the listener it stops at the first line instead:

```text
  ✗ no mutual-TLS listener at core:8443 on the docker network 'brutor-network' (...). The demo's fraud screener presents its X.509-SVID there: start Brutor Agent Control with ./docker-start.sh --with-spire --with-mtls (in its folder), then run this again.
```

Provisioning prints one line per step: `✓` done, `⚠` a warning, `✗` an error
that stops it. Some of the lines:

```text
✓ login: admin @ default (http://localhost:5050)
✓ models.classifier: gpt-5.2 (llm-...) provider key set
✓ models.drafter: gpt-5.5 (llm-...) provider key set
✓ ai_system.demo: brutor-demo-system (group-...) created
✓ mcp.applications.capabilities: 6 tool(s) enabled: applications_list_pending, applications_get, ...
✓ skill.publish: published
✓ preflight.outbound: the gateway admits brutor-demo-spire-server, brutor-demo-applications-mcp, brutor-demo-credit-bureau-mcp, brutor-demo-fraud-screener-agent
✓ preflight.public_url: DPoP proofs name http://localhost:8100
✓ workload_idp: Borealis SPIRE (demo) (idp-...) created: issuer https://brutor-demo-spire-oidc:8443, audience brutor
✓ workload_idp.bundle_source: https://brutor-demo-spire-server:8444 added (https_web, tbsrc-...)
✓ workload_idp.bundle_status: ok on replica ...: 1 X.509 and 1 JWT authority(ies), grace 14400 s
✓ identity.screening.workload: subject spiffe://borealis.example/brutor-demo/screening-agent
✓ identity.screening.binding: any -> pop
✓ identity.fraud.binding: any -> mtls
✓ api_key.screening: brutor-demo-screening-agent minted (bound to agent-...)
✓ approvers.admin: admin decides held calls in the Admin Console, Mission Control -> Approvals, or with ./demo.sh approve (0 pending in the tenant now)
✓ frameworks: eu-ai-act enabled
✓ identity_policy.demo: workload_pop, enforced, no personal keys
✓ data_scope: enforce, 7 rules over application, applicant (written)
✓ run_continuity: required_for_protected (written); enforced required_for_protected (setting), 7 protected action(s)
✓ contract.approver.user: approver created (id ..., 'Contract Approver', approver@example.com, role Tenant Admin); its generated password was written to brutor-demo-setup/.env as APPROVER_PASSWORD
✓ contract.approver: approver signed in, holds ai_system_contract:approve
✓ contract.fraud: v1 ctr-... (minted by admin), approved and promoted by approver (four eyes)
✓ lifecycle.fraud: -> approved (approved_by Erik Holm, Financial Crime)
✓ lifecycle.fraud: -> active (approved_by Erik Holm, Financial Crime)
✓ contract.demo: v1 ctr-... (minted by admin), approved and promoted by approver (four eyes)
✓ lifecycle.demo: -> approved (approved_by Anna Berg, Head of Credit Risk)
✓ lifecycle.demo: -> active (approved_by Anna Berg, Head of Credit Risk)
✓ write_env: .../brutor-demo-setup/.demo.env
  ✓ screening-agent healthy (http://127.0.0.1:9201/health)
```

Both AI Systems reach `active`. The Brutor Demo System is a high-risk AI
System under the EU AI Act (credit scoring, Annex III 5(b)): in production
Brutor Agent Control requires its agents to prove they hold their credential's
key, the credential level `workload_pop`, and no gate exception or tenant
setting lowers that floor. The demo's agents do:

- the **screening agent** (Demo System) uses DPoP: the SDK exchanges its
  JWT-SVID at the gateway for a short-lived token bound to a key pair held in
  memory, and signs every request with a proof for that request alone;
- the **fraud screener** (Fraud Screener, minimal-risk) uses mutual TLS: its
  X.509-SVID in the handshake with `https://core:8443`, no token at all.

`setup.py` binds each identity to its form (`pop`, `mtls`): from then on the
gateway refuses every other credential of that agent, its JWT-SVID as a bearer
token included (403 `CREDENTIAL_BINDING_REQUIRED`), and the lifecycle gate no
longer counts the agent's earlier bearer calls. The Demo System's own identity
policy requires `workload_pop` from its first call. When the gate refuses a
move, `setup.py` prints, per agent, which form at the required level it cannot
present and why (a certificate form the installation does not offer, for
instance, names `./docker-start.sh --with-spire --with-mtls`).

`setup.py` can be run again at any time: it finds what exists by name and only
fills gaps. `.demo.env` holds each agent's credential (`BRUTOR_CREDENTIAL=dpop`,
`FRAUD_BRUTOR_CREDENTIAL=mtls`), when each binding was set, and the ids it
created; it is git-ignored. It holds no API key: an agent bound to `pop` or
`mtls` takes none. `./demo.sh copied-key` asks the Control Plane for one anyway
and shows the refusal (409 `credential_binding_refuses_api_key`).

## 4. The first governed run

The agent screens one application on its first tick: four tool calls, one
skill run, one A2A call to the fraud screener and three model calls, one of
them made by the fraud screener.

```bash
./demo.sh logs screening-agent
```

```text
gateway kind=run_open target=api status=201 node=- step=- ... ms=6
run=bds-APP-20261112-0001-... root=01K... opened by the agent (POST /v1/runs), AI System group-..., lapses unused at ...
gateway kind=mcp target=applications_get status=200 node=intake step=gather ... ms=19
gateway kind=mcp target=bureau_verify_identity status=200 node=verify_identity ... ms=19
gateway kind=mcp target=bureau_get_report status=200 node=credit_report ... ms=14
gateway kind=mcp target=skills__run_script status=200 node=affordability ... ms=53
gateway kind=llm target=gpt-5.2 status=200 node=classify step=assess ... ms=3800
gateway kind=a2a target=screening.fraud_sanctions status=200 node=fraud_screen ... ms=1595
gateway kind=llm_responses target=gpt-5.5 status=200 node=decide step=decide ... ms=8121
gateway kind=mcp target=applications_set_recommendation status=200 node=record ... ms=17
run=bds-APP-20261112-0001-... root=01K... state=completed outcome=application_processed.loan_approved application=APP-20261112-0001 ms=13850
```

The agent opened the run with `POST /v1/runs` and sent the run handle the gateway
returned on every call after it: each answer carries a fresh one, and the agent echoes
the latest. The run is named in the log by the agent's own id and by its root, the id
the Admin Console shows; a handle is never logged.

```bash
./demo.sh status
```

```text
✓ identity_policy.demo: workload_pop, enforce, personal keys refused (risk tier high)
✓ lifecycle: stage=active (risk tier high)
✓ contract: active v1, 1 version(s), drifted=False
✓ contract.approval.demo: v1 minted by admin, approved by approver (four eyes)
✓ contract.approval.fraud: v1 minted by admin, approved by approver (four eyes)
✓ approvals: 0 pending for an underwriter
✓ obligations: 37 (applies=31, not_applicable=6)
✓ evidence: 19 sealed record(s)
```

In the Admin Console (http://localhost:3002, user name `admin`, password the
value of `BRUTOR_DEFAULT_TENANT_ADMIN_PASSWORD` in the package's `.env`), the run is
under AI Systems, Brutor Demo System, Runs: its details count the steps by how they
joined the run (`handle` for the agent's own, `chain` for the fraud screener's).

## 4a. Proof of possession, checked

`python verify.py` (the full read-back; `status` runs the brief one) also runs a
probe inside each agent's container, with the agent's own Workload API, and
judges what the gateway answers. The probes call the model list, so they cost
no tokens and open no run:

```bash
python verify.py
```

```text
✓ probe.dpop.dpop_call: HTTP 200, 1 model(s) listed (expected: HTTP 200 with a DPoP-bound token and a proof)
✓ probe.dpop.replayed_proof: HTTP 401, DPoP error=invalid_dpop_proof (dpop_replayed) (expected: ...)
✓ probe.dpop.token_as_bearer: HTTP 401, Bearer error=invalid_token (dpop_bound_token_as_bearer) (expected: ...)
✓ probe.dpop.jwt_svid: HTTP 403, credential_binding required=pop presented=bearer (expected: ...)
✓ probe.mtls.federated_bundle: 1 authority(ies) of brutor.local (expected: ...)
✓ probe.mtls.certificate_call: HTTP 200, 1 model(s) listed (expected: HTTP 200 over mutual TLS with the X.509-SVID, no Authorization header)
✓ probe.mtls.bearer_on_plain_listener: HTTP 403, credential_binding required=mtls presented=bearer (expected: ...)
✓ probe.mtls.handshake_without_certificate: refused: TLS alert: ... (expected: ...)
✓ probe.mtls.trust_bundles_ready: ok=2, degraded=0, grace=0, stale=0, error=0, distrusted=0, awaiting_fetch=0, not_loaded=0 (expected: ...)
✓ identity.demo.workload_pop: ... call(s) at workload_pop in 24 h (...)
✓ identity.fraud.x509: x509:spiffe://borealis.example/brutor-demo/fraud-screener-agent workload_pop calls=... certificates=...
```

The replayed request, the token without its proof and the JWT-SVID on its own
are each refused; the fraud screener's calls are listed as one credential per
SPIFFE ID, with the number of certificates SPIRE issued it in the window (the
X.509-SVID is renewed hourly). In the Admin Console, the AI System's Identity
tab shows the same, and Identity providers, Borealis SPIRE (demo), its trust
bundle source and state.

## 4b. Run identity, checked

`setup.py` enforced the Demo System's data scope and set its run continuity to
`required_for_protected`: every tool the data scope has a rule for is a protected
action, which the gateway refuses without the run handle. `python verify.py` then
runs the run-identity scene in the agents' containers: the screening agent opens a
run, makes a step, refreshes its workload token, makes a second step and ends the run
by its handle; the fraud screener presents that handle with its own certificate; and
a protected action is tried without a handle:

```text
✓ run_continuity: declared required_for_protected, enforced required_for_protected (setting); protected: applications_get, ...
✓ probe.run_identity.run_opened: HTTP 201, a run handle, root 01K..., opened_by api, AI System group-... (expected: ...)
✓ probe.run_identity.first_step: HTTP 200 with a fresh handle (expected: ...)
✓ probe.run_identity.token_refreshed: a new DPoP-bound token (a fresh JWT-SVID exchanged again, a new key) (expected: ...)
✓ probe.run_identity.same_run_after_refresh: HTTP 200 with a fresh handle (expected: ...)
✓ probe.run_identity.run_ended: HTTP 200, root 01K... (the opening's): one run across the refresh (expected: ...)
✓ probe.run_identity.protected_without_handle: HTTP 428, Brutor-Run-Context: required, reason protected_action, action applications_get, ... (expected: ...)
✓ probe.stolen_handle.stolen_handle_on_a_call: HTTP 403, RUN_PRINCIPAL_MISMATCH, Brutor-Run-Context: mismatch, reason principal_mismatch (expected: ...)
✓ probe.stolen_handle.stolen_handle_on_the_run: HTTP 403, RUN_PRINCIPAL_MISMATCH (expected: ...)
✓ run_identity.run: run 01K...: steps by continuity {'handle': 2, 'chain': 0, 'asserted': 0, 'minted': 0}, credential_mixed=False (1 credential reference(s)), state=cancelled
```

A token refresh keeps the run, because a run belongs to the agent identity, not to
the token; another agent's handle opens nothing; and a protected action needs the
handle. The probe's run is ended `cancelled`: it is no screening.

## 5. The first approval

Every decline and every loan over 25,000 EUR is held for a person. Most
applications are neither, so a hold does not appear on demand: about one
application in sixty is held.

```bash
./demo.sh generate 5         # add five synthetic applications
./demo.sh run-one            # screen one now; repeat until a run ends held
```

```text
run=bds-APP-20261112-0007-... state=completed outcome=application_processed.held_for_underwriter
```

Decide it in the Admin Console under Mission Control, Approvals, or from the
terminal:

```bash
./demo.sh approve                    # list the held decisions
./demo.sh approve <approval-id>      # approve one
./demo.sh approve --reject <id>      # reject one
./demo.sh resolve                    # one agent tick now, so the decision is applied
```

`approve` signs in as the administrator and calls the Control Plane's
`/v1/admin/approvals` routes, the same ones the Admin Console uses. Approving
the same hold twice is refused with 409. On its next tick the agent polls the
Core Gateway, receives a one-time token and repeats the identical call as a
step of the held run (the token is bound to it), which is then forwarded; the
held run ends with `application_processed.underwriter_decision_applied`. A rejected decision goes to manual review:

```text
gateway kind=approval_poll target=01m76h5r24k1wvnd760vx25922 status=200 ...
gateway kind=mcp target=applications_hand_off status=200 step=approval_closed ...
run=... state=completed outcome=application_processed.sent_to_manual_review application=APP-20261112-0015 status=needs_manual_review
```

`resolve` runs a whole tick, so it also screens up to `MAX_PER_TICK` pending
applications, with their model calls.

## 6. Read it back

```bash
python verify.py
```

`verify.py` reads health, lifecycle, contract, runs, evidence, oversight and
documentation back through the Control Plane and exits 1 if an expectation
fails. This is the check that the demo works on your stack: a full screening
run (three steps, three turns, nine actions, three model calls, one skill
call, one A2A call, an intact chain), both AI Systems `active` with the Demo
System's identity policy requiring `workload_pop`, the trust bundle served `ok`,
both proof-of-possession scenes as the probes see them (section 4a) and as the
Control Plane recorded them (no call of either agent admitted below
`workload_pop` since its binding), the run-identity scene (section 4b), the
contract not drifted, an unexpired
impact assessment on file, the agents' releases and declared outcomes as
set-up wrote them, the fraud screener's outcome basis (the served call judged
`ok`, its record sealed as `rid1:<key version>:...`, the signature `verified`, and a
tampered signature shown non-conforming; README, The outcome basis), and the cost scene: the bureau and fraud screener prices
declared in EUR (rate 1.08 USD), a run's cost as model tokens plus those prices,
the run ceiling stopping a run with 429 `run_cap_reached`, and Mission Control's
cost breakdown equal to the run ledger (README, Declared tool prices), and the run-policy scenes: a credit report is allowed after a KYC pass and refused (`RUN_POLICY_DENIED`) when KYC was skipped, when KYC was done for another applicant, or after a failed verification (README, The run policy; `python verify.py --run-policy-audit` also shows the audit mode and its Inbox item).

## 7. Stop

Stop the demo before the package: `docker compose down` removes
`brutor-network`, which the demo's containers are attached to.

```bash
./demo.sh down                 # add --volumes to forget applications and approvals
docker compose down            # in the package folder; data is kept
./docker-cleanup.sh            # ... or remove the installation and all its data
```

`./docker-cleanup.sh` (`.\docker-cleanup.ps1` on Windows) lists the
package's containers, volumes, networks and images, asks, and removes only
those.

## On the Enterprise Edition trial

The demo runs the same way against the Enterprise Edition trial package. What
differs:

- The trial package is started the same way, with
  `./docker-start.sh --with-spire --with-mtls`, and needs its license key. It publishes the same addresses (Admin Console 3002, Control Plane 5050,
  Core Gateway 8100), uses the same Docker network `brutor-network`, and keeps
  the tenant administrator's password under the same name,
  `BRUTOR_DEFAULT_TENANT_ADMIN_PASSWORD`, in its own `.env`. Point `BRUTOR_ENV_FILE`
  at that file.
- The Enterprise Edition has a User Portal (http://localhost:3001), which the
  Community Edition does not serve. With `./demo.sh up --portal-approver` (or
  `python setup.py --portal-approver`) set-up also creates the portal user
  `underwriter` in the end-user group `borealis-underwriters` and writes her
  generated credentials to `.demo.env`; she decides held decisions in the User
  Portal under Inbox, Approvals. Approval by the administrator, in the Admin
  Console or with `./demo.sh approve`, works on both editions.
- On the Community Edition `--portal-approver` stops before it creates
  anything and says why (exit status 1).
- A recommendation that consumes the screening: step 11d adds a run policy in
  audit. Four pending applications (`./demo.sh generate 4`), then
  `./demo.sh consumption-scene` shows a fresh screening pass and a stale one, a
  changed application and a forged verdict refused, then audit, backtest and
  propose. `./demo.sh up --enforce-consumption` enforces it for good.
- Required hooks, the customer's ACS manifests and the .NET agent
  (Enterprise Edition): `./demo.sh up --require-hooks`, then
  `./demo.sh required-hooks-scene`, `./demo.sh acs-scene` and
  `./demo.sh acs-dotnet-scene`. `acs-scene` also redacts a phone number in the agent's
  final output (a `transform` at the `output` point) and starts a stand-in for the
  customer's classifier endpoint, which must receive no request. The changed-application
  scene uses the `applications_update` tool (the administrator's, not the agent's). See the
  README sections of the same names.
- Runtime hooks: `setup.py` finds the Enterprise Edition's runtime hooks
  routes and adds step 11e, which governs a tool the screening agent runs in
  its own process (`write_file`, the decision letter). Put the
  `brutor-runtime-hooks` and `brutor-agent-auth` wheels in one directory, set
  `BRUTOR_RUNTIME_HOOKS_WHEEL` (the `brutor_runtime_hooks` wheel) and
  `BRUTOR_DEMO_RUNTIME_HOOKS=1` in `.env`, run `./demo.sh start`, then:

  ```bash
  ./demo.sh hooks-scene
  ```

  A letter outside `/letters/` is refused and not written; a decline letter is
  held, approved by the script as the administrator, and written; the hook
  session's run and its decisions are read back. Every line starts with `✓`
  when it worked. The scene is described in
  [Enterprise Edition scenes](enterprise-scenes.md#runtime-hooks-the-agents-own-tool-enterprise-edition).

## Which Brutor Agent Control

The demo needs the Community Edition package (or the Enterprise Edition trial
package) of release 0.11.34 or later, which carries workload identity with
proof of possession, started with `./docker-start.sh --with-spire --with-mtls`
(section 1). `python verify.py` exiting 0 is how a stack is shown to run it.

## More

- [README.md](../README.md): what the demo is, and a table of contents of the
  deep-dive pages beside this one, the [EU AI Act mapping](eu-ai-act.md)
  among them.
- [brutor-demo-setup/README.md](../brutor-demo-setup/README.md): every
  `demo.sh`, `setup.py`, `verify.py` and `approve.py` option.
- Brutor Agent Control documentation: https://docs.brutor.ai
