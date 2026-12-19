# Brutor Demo System

A governed AI agent that pre-screens consumer loan applications for a
fictional EU lender, **Borealis Consumer Finance AB** (Stockholm), running
through the Core Gateway. It exists to show what AI system assurance looks
like on a real, running, high-risk agent: one skill, two MCP servers, two
models, a delegated second agent, a ten-minute schedule, and the EU AI Act
obligations that come with creditworthiness evaluation of natural persons
(Annex III point 5(b)).

Everything is synthetic. No real person, lender or bureau is involved. See
[what the demo does not claim](#what-the-demo-does-not-claim).

The design is in [DESIGN.md](DESIGN.md); every repo here implements a part of
it.

## Architecture

```
                         every 10 min tick
┌──────────────────────────────┐
│ brutor-demo-screening-agent  │  LangGraph graph, one run per application
│ (AI System: Brutor Demo      │
│  System, kind=agent)         │
└──────────────┬───────────────┘
               │ all calls carry a DPoP-bound token and a proof per
               │ request (its SPIRE identity, proof of possession)
               │ + run/turn/step headers
               ▼
┌────────────────────────────────────────────────────────────────────┐
│ Brutor Core Gateway  http://core:8100, mTLS https://core:8443      │
│  /v1/proxy/llm/chat/completions      -> OpenAI gpt-5.2 / gpt-5.5   │
│  /v1/proxy/mcp/{applications id}     -> brutor-demo-applications-mcp│
│  /v1/proxy/mcp/{bureau id}           -> brutor-demo-credit-bureau-mcp│
│  /v1/proxy/mcp/system-agent-skill-server-default -> skill runner   │
│  /v1/proxy/a2a/outbound              -> brutor-demo-fraud-screener  │
│  governance: grants, capability filters, argument bands (approval),│
│  guardrails, limits, run caps, residency, evidence sealing         │
└────────────────────────────────────────────────────────────────────┘
               ▲
               │ echoes the signed x-brutor-delegation-* chain on its own LLM call,
               │ over mutual TLS with its X.509-SVID (no token at all)
┌──────────────┴───────────────┐
│ brutor-demo-fraud-screener   │  A2A remote agent (AI System: Brutor Demo Fraud
│ -agent                       │  Screener, kind=agent, minimal risk)
└──────────────────────────────┘
```

All demo containers join the external docker network of the running Brutor
Agent Control stack (`brutor-network`, or the name in `BRUTOR_NETWORK`) and
address the gateway as `http://core:8100`, the fraud screener its mutual-TLS
listener as `https://core:8443`. The gateway addresses the demo containers by
container name.

## Components

| Repo | What it is | Container | Port |
|---|---|---|---|
| [brutor-demo-applications-mcp](brutor-demo-applications-mcp/README.md) | Mock loan origination system (FastMCP): pending applications, records, notes, recommendations; generates synthetic applications | `brutor-demo-applications-mcp` | 3014 |
| [brutor-demo-credit-bureau-mcp](brutor-demo-credit-bureau-mcp/README.md) | Mock KYC and credit reference agency (FastMCP): identity verification, credit report | `brutor-demo-credit-bureau-mcp` | 3015 |
| [brutor-demo-affordability-skill](brutor-demo-affordability-skill/README.md) | The `affordability-check` Agent Skill: deterministic policy script, published to the gateway | none (lives in the gateway) | n/a |
| [brutor-demo-fraud-screener-agent](brutor-demo-fraud-screener-agent/README.md) | Fraud and sanctions screener: A2A remote agent, its own AI System | `brutor-demo-fraud-screener-agent` | 9200 |
| [brutor-demo-screening-agent](brutor-demo-screening-agent/README.md) | The screening agent: LangGraph, eight steps, tick loop, approval handling | `brutor-demo-screening-agent` | 9201 (health) |
| [brutor-demo-dotnet-letters](brutor-demo-dotnet-letters/README.md) | The loan letters written from .NET through runtime hooks (Enterprise Edition scene; a third workload identity) | `brutor-demo-dotnet-letters` (run once, profile `dotnet`) | n/a |
| [brutor-demo-setup](brutor-demo-setup/README.md) | Provisioning (`setup.py`), read-back (`verify.py`), docker compose, `demo.sh`, the compliance documents | none | n/a |
| [brutor-demo-setup/spire](brutor-demo-setup/spire/README.md) | SPIRE server (with its bundle endpoint, federated with the gateway's trust domain), agent and OIDC Discovery Provider (https, under Brutor Agent Control's installation CA): the agents' workload identity | `brutor-demo-spire-server`, `-agent`, `-oidc` | 9208 (OIDC over https, loopback) |

## Workload identity, with proof of possession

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
[brutor-demo-setup/spire/README.md](brutor-demo-setup/spire/README.md).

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

## Run identity

Every governed answer of the gateway carries a fresh, opaque **run handle**
(`X-Brutor-Run-Id: brr_v1.…`), bound to the agent identity, the tenant and the AI
System. The screening agent echoes the latest one on the run's next call, so the
gateway joins every step to its run by a value it issued itself, not by an id the
client chose. Each application run is opened with `POST /v1/runs` before its first
call; the scheduler's tick names its run with its own id on its first call and
echoes the handle from then on; an approved retry re-joins the held run. The fraud
screener joins the caller's run through the signed delegation chain instead. Handles
are never logged.

`setup.py` enforces the Demo System's data scope and sets its **run continuity** to
`required_for_protected`: every tool the data scope has a rule for is a protected
action, refused `428 RUN_CONTEXT_REQUIRED` without a handle (or a verified chain).
`verify.py` then runs the run-identity scene in the agents' containers:

| Scene | The gateway answers |
|---|---|
| a run opened with `POST /v1/runs`, two steps across a refresh of the agent's workload token, ended by its handle | one run: both steps joined by `handle`, one principal (`credential_mixed: false`) |
| the fraud screener presenting the screening agent's handle with its own certificate | 403 `RUN_PRINCIPAL_MISMATCH` (`Brutor-Run-Context: mismatch`) |
| a protected action (`applications_get`) without a handle | 428 `RUN_CONTEXT_REQUIRED` (`Brutor-Run-Context: required`, reason `protected_action`) |

The details: [DESIGN.md section 5.12](DESIGN.md) and
[docs.brutor.ai: Runs and run handles](https://docs.brutor.ai/build-demo-system-agent/runs/).

## The task, step by step

One run is one application. The graph is linear; each node is a step, and
every node that calls the gateway gets a turn id.

| # | Step | Through the gateway | Notes |
|---|---|---|---|
| 1 | `intake` | MCP `applications_get` | Loads the application |
| 2 | `verify_identity` | MCP `bureau_verify_identity` | `verified=false` forces `refer` |
| 3 | `credit_report` | MCP `bureau_get_report` | Sensitive read, sealed as evidence |
| 4 | `affordability` | Skills MCP `skills__run_script` | Deterministic policy; `unaffordable` forces `decline` |
| 5 | `classify` | LLM `gpt-5.2`, JSON | `risk_band` low, medium, high |
| 6 | `fraud_screen` | A2A outbound to the fraud screener | `hit` forces `decline`, `review` forces `refer`; the verdict is the screener's declared outcome as the gateway checked it |
| 7 | `decide` | LLM `gpt-5.5`, JSON | Recommendation, rationale, customer letter; hard rules override the model; letter carries the AI disclosure |
| 8 | `record` | MCP `applications_set_recommendation` | Last action carries `X-Brutor-Run-End: completed` and `X-Brutor-Outcome-Id: application_processed.loan_approved` / `loan_rejected` / `loan_referred` |

Human oversight: `applications_set_recommendation` is governed by an argument
policy. A `decline`, or an `amount_eur` above 25,000, returns HTTP 202
`approval_required`. The agent adds a note, stores the pending approval, ends
the run `application_processed.held_for_underwriter`, and polls on later ticks. When an underwriter approves,
the agent re-issues the identical call with the approval token as a step
(`apply_approved_decision`) of the held run: the approval is bound to the run
that raised the hold. Expired holds are re-raised; a rejected one is
handed off to manual review (`applications_hand_off`, status
`needs_manual_review`) and dropped.

Failures are classified (`screening_agent/failures.py`): a guardrail or policy
refusal of an application's content, or a tool error about it, is the
application's and hands it off to manual review after three attempts; an
outage, a provider out of credits (429), a resilience gate (503), an
`approval_required` hold after an autonomy demotion, `autonomy_denied` or a run
abort is the system's: never counted, the tick stops and the agent backs off
(10, 20, 40, 80 minutes, then every 70). Held and skipped applications never
starve new ones (the pending listing pages on). `./demo.sh requeue` puts
handed-off applications back in the queue.

Terminal states: `completed` with a declared outcome on every path that did its
job; `errored` if a node raises or a guardrail or policy blocks a call (the
gateway records the cause, e.g. `blocked_by_policy`; a refusal is not a
terminal state of its own). A failed run reports no outcome. Nothing ends as
`exhausted`: the graph has no loop.

## Declared outcomes

Each agent ships the catalogue of how its runs may end inside its package, and
that one file is what the agent validates its `X-Brutor-Outcome-Id` against and
what `setup.py` declares on the AI System (`PUT /v1/admin/ai-systems/{id}/outcomes`)
before minting the contract:

- **Screening agent** (`screening_agent/outcomes.json`): `application_processed`
  (counts toward the operating baseline) with the variants `loan_approved`,
  `loan_rejected`, `loan_referred` (the recorded recommendation),
  `held_for_underwriter`, `underwriter_decision_applied`,
  `underwriter_hold_renewed`, `underwriter_hold_closed` and
  `sent_to_manual_review`; and two **no-work** outcomes that do not count:
  `no_applications_available` (a tick with nothing to screen) and
  `applications_dispatched` (a tick that found work and handed it to
  per-application runs). An empty poll is therefore never read as a success of
  the work, and does not dilute cost per processed outcome or the baselines.
- **Fraud screener** (`fraud_screener/outcomes.json`): `screening_completed`
  with `clear`, `review`, `hit`, returned on every A2A response as
  `X-Brutor-Outcome-Id` and in the final Task's `metadata["brutor.outcome.id"]`.
  The gateway checks it against the screener's contract and hands the caller
  `X-Brutor-Outcome-Conformance`; the screening agent fails the run (like an
  unreachable delegate) on anything but a `declared` outcome among the three it
  expects, and branches on that checked value, not on the response body. Its
  dependency edge declares the same three as `expected_outcomes`.

### The outcome basis (what the screening was judged on)

The fraud screener's outcome carries its basis. Every record in the applications MCP server
has a `version`; the screening agent sends the version it read with the delegation, and the
screener reports `record=application:<id>@<version>; as_of=...; ruleset=fc-rules@2026.11.3;
expires=...` on both carriers and signs it (a demo Ed25519 key; `setup.py` writes its seed to
the git-ignored `.demo.env`, never printed, and registers the public JWK as the card's
`outcome_signing_jwks`). The gateway judges the basis against the screener's catalogue
(`require: record, as_of, ruleset`, validity at most 900 s), seals the record id as
`rid1:<key version>:<hmac>` (the key version the gateway sealed it under, such as `boot-4f112d0d1e5`; the application id is never stored in clear in the sealed form), verifies
the signature, and hands the caller `X-Brutor-Outcome-Basis-Conformance`. The screening agent
accepts only `ok` and `capped`. `setup.py` also switches `delegate_basis_health` on for the
screener, so its served basis deviations count in its health.

```bash
# after a full screening run (section "Quick start"):
python verify.py            # the basis lines, then the tampered-signature probe
```

Expected (abridged; sealed values differ):

```text
✓ basis.served: conformance=ok
✓ basis.record: sealed record kind=application version=1 id_hmac=rid1 form
✓ basis.signature: basis_signature=verified kid=fraud-demo-1
✓ basis.expires: effective expiry 2026-11-24T10:10:00Z
✓ basis.no_clear_id: the served call and its sealed basis hold no application id
✓ basis.outbound: the run's outbound action names application:APP-20261124-0007@1
✓ probe.basis.signed: basis ok (expected: basis ok or capped)
✓ probe.basis.tampered: basis invalid (expected: basis invalid (non-conforming))
```

`basis.no_clear_id` and `basis.outbound` need the application the run was for, read
independently of the basis: the agent opens each run with `POST /v1/runs`, so the Control
Plane knows the run by its root task id, not by the agent's `bds-<application>-<ulid>`, and
`verify.py` takes the application from the gateway's record of the run's own
`applications_get` call (its arguments, `GET /v1/admin/proxy-logs/thread/{correlation_id}`).

The tampered scene is `docker compose --profile agent exec screening-agent python -m
screening_agent.basis_probe --json`: two delegations on a probe applicant, the second asking
the screener to corrupt its signature (`demo_tamper_basis_signature`); the gateway judges it
`invalid` and the screening agent would fail the run. The version check is a system-of-record
fact: if `applications_update` changes an application between the screening agent's read and
its recommendation, `applications_set_recommendation` answers `version_conflict` and the run
errors `tool_failed` with nothing recorded.

The scheduler's tick is its own run (`bds-tick-<ulid>`), closed with one of the
two no-work outcomes before any application is screened; each application is a
run of its own.

## The run policy (a credit report needs a KYC pass)

A run policy judges a step by what already happened in the same run. The demo
declares one for the standard loan AI System: "a credit report is requested only
after the applicant's identity was verified in this run, for the same applicant,
within 30 minutes". `setup.py` step 9e declares it through the product's own
Control Plane API and writes only what differs:

1. the credit bureau MCP server is a trusted fact source
   (`PATCH /v1/admin/mcp-servers/{id}` `{"trusted_fact_source": true}`): only a
   result of a source the operator vouches for may carry facts;
2. a fact extractor for the KYC result (`POST /v1/admin/ai-systems/{id}/fact-extractors`):
   `verified`, `applicant_id` (sensitive: kept only as a keyed hash, shown as
   `(sensitive)`) and `checked_at`, read from the result's `structuredContent`;
3. the rule `credit-report-after-kyc` (`POST .../run-policies`): kind `requires`,
   applies to `bureau_get_report`, needs a gateway-observed `bureau_verify_identity`
   response with `verified = true` whose `applicant_id` equals the report's
   `applicant_id`, invalidated by a later failed verification of that applicant.
   It is created in **audit** mode, the audit hit is shown (the screening agent's
   probe runs the skip-KYC scene; the call is let through and recorded), and then
   it is switched to **enforce** (`PUT .../run-policies/credit-report-after-kyc`).
   When the agent is not running yet at setup, the hit is not shown and setup says
   so; `python verify.py --run-policy-audit` shows it later.

`verify.py` runs four scenes, each in a run of its own by the screening agent's
probe (`screening_agent.run_policy_probe --scene <name>`), and judges the gateway's
answer, the run's timeline (`GET /v1/admin/runs/{id}/events`) and its verdict
records (`GET /v1/admin/runs/{id}/policy-decisions`). A refusal is an MCP tool
result with `isError: true` whose text starts `RUN_POLICY_DENIED: `, with the
header `Brutor-Run-Requirement: credit-report-after-kyc` and a `run_requirement`
member (`reason`, `missing`); verify asserts that code, not just a refusal.

| Scene | Calls | Expected |
|---|---|---|
| `normal` | verify A, report A | allowed; the verdict is `pass` and relies on the verify's event |
| `skip_kyc` | report A first | refused, `reason: no_event`, `missing: mcp:brutor-demo-credit-bureau/bureau_verify_identity` |
| `other_applicant` | verify A, report B | refused, `reason: condition_failed` (the run declares data scope for both applicants, so the refusal comes from the run policy, not the data scope) |
| `invalidated` | verify A (verified), verify A (a failed check), report A | refused, `reason: invalidated` |

The facts of the KYC event are shown in the timeline with the applicant as
`(sensitive)`; verify fails if an applicant appears in plain anywhere.

```bash
cd brutor-demo-setup
python verify.py                       # the four scenes, with the other surfaces
python verify.py --run-policy-audit    # also: rule to audit, skip-KYC let through and recorded, back to enforce
```

Expected (excerpt):

```text
✓ run_policy.trusted: brutor-demo-credit-bureau is a trusted fact source
✓ run_policy.extractor: mcp:brutor-demo-credit-bureau/bureau_verify_identity: facts verified, applicant_id (sensitive), checked_at
✓ run_policy.rule: credit-report-after-kyc: requires a KYC pass for the same applicant, enforce
✓ scene.normal.report: bureau_get_report: allowed
✓ scene.skip_kyc.code: RUN_POLICY_DENIED: Verify the applicant's identity in this run before requesting a credit report. (run policy 'credit-report-after-kyc')
✓ scene.skip_kyc.reason: policy credit-report-after-kyc (requires): reason no_event
✓ scene.other_applicant.reason: policy credit-report-after-kyc (requires): reason condition_failed
✓ scene.invalidated.reason: policy credit-report-after-kyc (requires): reason invalidated
✓ audit.call: bureau_get_report without KYC: let through (audit mode)
⚠ audit.inbox: no Inbox item yet: the assurance sweep raises it on its next tick; look again in a minute
```

In the Admin Console the audit hit is one **Mission Control → Inbox** item per policy per day ("Run
policy 'credit-report-after-kyc' in audit mode would have refused 1 step(s) today"),
and each run's timeline shows the steps, the facts and the verdict records.

## Declared tool prices (the cost scene)

The credit bureau and the fraud screener are paid dependencies, and the demo
declares what they cost through the product's own Control Plane API, in euros
(Borealis keeps its books in EUR). `setup.py` step 9d does it, before the
contracts are minted, and writes only what differs:

1. the tenant's exchange rate, `PUT /v1/admin/currency-rates/EUR`
   `{"usd_per_unit": "1.08"}` (every price is charged in US dollars at the rate
   in effect when it was declared);
2. the credit bureau MCP server's `tool_pricing`
   (`PATCH /v1/admin/mcp-servers/{id}`): `bureau_get_report` 0.03 EUR and
   `bureau_verify_identity` 0.01 EUR per call;
3. the fraud screener card's `task_pricing`
   (`PATCH /v1/admin/agent-cards/{id}`): 0.05 EUR per A2A task.

A screening run pays one report, one identity check and one fraud task:
0.09 EUR = 0.0972 USD, on top of its model tokens (about 0.02 USD), so a run
stays under the 0.15 USD mean per completed task and the 0.50 USD run ceiling of
the operating envelope. The gateway adds the declared price of each call to the
run's cost as the call is admitted: **a run's cost is its model tokens plus its
tool prices**, and when the next call would push the run over its ceiling the
gateway refuses it with HTTP 429 `run_cap_reached` and names the price (the
AI System's budget holds spend the same way). A system that sets
`require_tool_prices` in its envelope is refused 403 `TOOL_PRICE_REQUIRED` for
any call without a declared price; the demo leaves that flag off because its
applications server, skill and system tools declare no price (they are counted
as unpriced calls, not charged).

Where to see it, in the Admin Console: **AI Estate → AI Systems → Brutor Demo System →
Runs** (open a run: total = model + tools, with the unpriced call count), **Mission
Control → Analytics → Cost** (the model/tool split by kind), and the FOCUS export
(`x_ListCurrency` EUR, `x_ListUnitPrice`, `x_FxRate` 1.08 on each priced row).

`python verify.py` reads the scene back:

```
✓ prices.rate: 1 EUR = 1.080000 USD
✓ prices.bureau: EUR per call: bureau_get_report 0.03, bureau_verify_identity 0.01
✓ prices.resolve.bureau_get_report: bureau_get_report: 0.03 EUR = 0.032400 USD
✓ prices.fraud: EUR 0.05 per task
✓ prices.run_cost: <run>: total 0.1190 USD = model 0.0218 + tools 0.0972 (3 unpriced call(s))
✓ prices.breakdown: model 0.0211 / tools 0.0972 USD in the breakdown + delegates 0.000716 / 0.000000; 0.0218 / 0.0972 in the 1 run(s) of the ledger
✓ prices.focus: bureau_get_report 0.03 EUR, bureau_verify_identity 0.01 EUR, the fraud screener task 0.05 EUR at 1.08
✓ prices.advertised: bureau_get_report 0.03 EUR (0.032400 USD), bureau_verify_identity 0.01 EUR (0.010800 USD)
✓ prices.ceiling: run ceiling 0.5 USD: 15 call(s) answered, then HTTP 429
✓ prices.ceiling.names_price: the refusal names the price
```

`prices.advertised` is `tools/list` through the gateway, where each priced tool
carries `_meta["brutor/price"]` (the USD it charges, with the euro list price).
`prices.ceiling` is a probe in the screening agent's container: one run that
calls `bureau_get_report` until the gateway stops it (15 calls at 0.0324 USD
stay under 0.50 USD; the 16th is refused), then ends the run `cancelled`.
`prices.breakdown` compares Mission Control's cost breakdown with the run ledger
(`model_cost_usd` and `tool_cost_usd` summed over the system's runs in the
period). A run's cost is the whole run's, the fraud screener's model call in it
included, while the breakdown of the Demo System counts its own calls: the
screener's segments of those runs (its served calls) are added to the breakdown
before the two are compared. Run `python verify.py --no-probes` to skip the probes.

## Governance configuration

| Control | Setting |
|---|---|
| Agent grants (`brutor-demo-screening-worker`) | `llm_call *` allow, rate 300/hour; `mcp_tool` allow, each on its own server (`<server id>/<tool>`), for the applications tools, the two bureau tools and the Agent Skills server's `skills__list`, `skills__load`, `skills__run_script`; `a2a_call` allow on the fraud card with `max_delegation_depth` 2 |
| Agent grants (`brutor-demo-fraud-screener`) | `llm_call *` allow, rate 300/hour; nothing else |
| Argument policy | `<applications server id>/applications_set_recommendation`: schema guard (`recommendation`, `amount_eur` required) then `decline` and `amount_eur > 25000` need approval |
| Resource-group tree | Org `Borealis Consumer Finance AB` binds gpt-5.2 and carries the company-wide limits and baseline guardrails; both AI Systems inherit resources from the parent (gpt-5.2 inherited, gpt-5.5 direct on the demo system). Resources compose additively and gated; limits and policies compose restrictively |
| Guardrails | Org baseline "Borealis Baseline Guardrails" (inherited): prompt injection **block** on `chat_input`, `mcp_output`, `a2a_inbound`; secrets **block** on `chat_input`, `mcp_input`. System config "Brutor Demo Screening Guardrails": banned words on `chat_output` ("guaranteed approval", "pre-approved", "no credit check"); PII detection off because the letter carries the applicant's name |
| Limits | Org: 50 USD/day, 1,000 USD/month, 120 requests/minute, concurrency 4, 2,000 MCP calls/hour. Demo system (tighter, so it wins): 15 USD/day, 300 USD/month, warning at 80 percent; 60 requests/minute; concurrency 2; 600 MCP calls/hour; 500 skill executions/day. Fraud screener: 2/40 USD |
| Operating envelope | 0.50 USD, 6 LLM calls, 60,000 tokens, depth 2, 300 s per run; 0.15 USD mean per completed task; completion rate at least 0.9; error rate at most 0.1; approval escalation rate at most 0.5 |
| Response policy | Drift at severity high or above sets autonomy to `approval_required`; a human restores it; 3600 s cooldown; no suspend |
| Continuous checks | `run.guardrail_block_count > 0` (critical), `run.max_delegation_depth > 2` (critical), `run.policy_denial_count > 0` (warning) |
| Liveness | Demo system continuous, window 1800 s, grace 600 s, at least one run; fraud screener on demand |

## EU AI Act mapping

| Article | What the demo does | Where to look |
|---|---|---|
| Art 6 + Annex III 5(b) | Declared high-risk creditworthiness system; the fraud screener declared minimal under the fraud carve-out | AI System, Compliance tab; profile |
| Art 9 risk management | `docs/risk-assessment.md` on file as `risk_assessment` evidence; response policy downgrades autonomy on drift | Evidence rows; Response policies |
| Art 10 data governance | `docs/data-governance.md`; synthetic data only; bureau reads sealed as sensitive reads | Evidence rows; Evidence Ledger |
| Art 11 + Annex IV | Technical documentation export | `GET /v1/admin/ai-systems/{gid}/documentation?framework=eu-ai-act` |
| Art 12 logging | Every action is a proxy_logs row in a signed chain; sealed action records per verdict | Runs, Audit chains, Evidence Ledger |
| Art 13 transparency to deployers | `docs/instructions-for-use.md` | Evidence + profile reference |
| Art 14 human oversight | Argument band holds every decline and every loan over 25,000 for an underwriter; operator run abort | Admin Console: Mission Control → Approvals (or `./demo.sh approve`); Compliance → Human Oversight tiles; `GET /compliance/oversight` |
| Art 15 accuracy/robustness | Envelope caps, guardrails, `eval_report` evidence, continuous checks | AI System → Contract; Mission Control → Inbox (checks) |
| Art 26 deployer obligations | Owner + oversight assignment declared; FRIA on file (Art 27) | AI System → Lifecycle: gate requirements |
| Art 27 FRIA | `docs/fria.md` as `impact_assessment`; required by the gate for high risk | AI System → Lifecycle |
| Art 49 registration | Asset register sync | Asset Register |
| Art 50 transparency to persons | Disclosure sentence in every letter; notice config | `GET /compliance/transparency` |
| Art 72 post-market monitoring | Liveness, drift, health, weekly digest, monthly report | Mission Control; Compliance → Reports |
| Art 73 serious incidents | Incident endpoint with the 15/10/2-day deadline rules; `verify.py --open-incident` shows the flow | Compliance → Incidents |

## Quick start

Prerequisites: **Brutor Agent Control Community Edition (or Enterprise)**
running (Control Plane :5050, Core Gateway :8100, docker network
`brutor-network`), started with SPIRE and the gateway's mutual-TLS listener
(`./docker-start.sh --with-spire --with-mtls`), Docker with Compose v2, Python 3.11+,
an OpenAI key.
[docs/getting-started-guide.md](docs/getting-started-guide.md) walks through
the whole path, with the output of a real run. Everything the demo does by
default works on the Community Edition; the one Enterprise Edition variant is
named where it appears.

**Which Brutor Agent Control.** The demo's agents authenticate with workload
identity and proof of possession (DPoP, mutual TLS), which Brutor Agent Control
carries from release 0.11.34. Download the Community Edition package
(**Download Community Edition** at https://trial.brutor.ai/community/), unzip it
and, in its folder, start it with SPIRE and the mutual-TLS listener:

```bash
./docker-start.sh --with-spire --with-mtls
```

`docker-start.sh` checks this machine, starts the stack with its own SPIRE
(trust domain `brutor.local`, its bundle endpoint at `https://spire-server:8444`)
and the gateway's mutual-TLS listener (`https://core:8443`, its certificate the
gateway's X.509-SVID), and waits until every service is healthy. The package's
`README.md` explains the rest; `./docker-cleanup.sh` in the same folder removes
the installation. Without the listener `./demo.sh up` stops at once and names
that command. In a clone of https://github.com/brutor-ai/brutor-agent-control
the package is `deploy/compose`, and
`COMPOSE_FILE=docker-compose.yml:docker-compose.build.yml ./docker-start.sh --with-spire --with-mtls`
there builds every Brutor image from source and starts the same stack.

**The SDK.** The two agents depend on `brutor-agent-auth>=0.2.0,<0.3`, which
their image builds install from PyPI. To build them with a wheel of the SDK of
your own, put it in `brutor-demo-setup/sdk-wheels/`
([sdk-wheels/README.md](brutor-demo-setup/sdk-wheels/README.md)).

```bash
cd brutor-demo-system/brutor-demo-setup
cp .env.example .env          # set OPENAI_API_KEY and BRUTOR_ENV_FILE (below)
python3 -m venv .venv         # a virtual environment for the setup scripts
source .venv/bin/activate
python -m pip install -r requirements.txt
./demo.sh up
```

**The gateway must be allowed to reach the demo.** Brutor Agent Control refuses
outbound calls to private addresses (the docker network included) unless they are
listed. In the `.env` of the Brutor folder (`brutor-agent-control/deploy/compose/.env`
for a source build), set
`BRUTOR_OUTBOUND_ALLOW_HOSTS=witness,brutor-demo-spire-server,brutor-demo-applications-mcp,brutor-demo-credit-bureau-mcp,brutor-demo-fraud-screener-agent`
and start it again before `./demo.sh up` (the same `./docker-start.sh --with-spire --with-mtls`).
The package adds its own `spire-oidc` and `spire-server` to the list. `setup.py`
reads the running gateway's value first and stops, naming the value to set, when
one of the demo's hosts is missing.

**Free ports.** The demo publishes 3014, 3015, 9200, 9201 and 9208 (SPIRE's OIDC
discovery, https) on 127.0.0.1; Brutor Agent Control uses 3002, 5050 and 8100.

**Its installation CA.** The demo's SPIRE serves https (its bundle endpoint, its
OIDC Discovery Provider) under the CA that Brutor Agent Control's package makes
for its installation (its `install-ca` job): `demo.sh` finds it from the running
Control Plane and signs both certificates with it, with the package's own code,
and the demo's SPIRE Server trusts the package's bundle endpoint by that CA's
certificate alone (`BRUTOR_PACKAGE_CA_FILE`, `SSL_CERT_FILE`). A Brutor Agent
Control without that job (or one not started from its Compose package on this
Docker host) is refused with the reason (brutor-demo-setup/spire/README.md).

**The administrator's password.** Brutor Agent Control has no stock password:
each installation has its own, in the `.env` of the Brutor folder, as
`BRUTOR_DEFAULT_TENANT_ADMIN_PASSWORD`. Set `BRUTOR_ENV_FILE=/path/to/that/.env` in
the demo's `.env` (only the administrator's user name and password are read
from it), or export `BRUTOR_DEFAULT_TENANT_ADMIN_PASSWORD` in your shell. If you
changed the password in the Admin Console, set `ADMIN_PASSWORD` instead.
Without a password the scripts stop at sign-in and say so.

**Two administrators: who mints a contract and who approves it.** Every AI
System's contract is decided by two people. The tenant administrator (`admin`)
mints each contract draft; a second administrator, `approver`, approves and
promotes it. Brutor Agent Control enforces separation of duty: the person who
minted a draft may not approve or promote it (`403 self_approval_refused`;
self-approval is off unless the installation sets
`BRUTOR_CONTRACT_SELF_APPROVAL_ENABLED`), so a single administrator cannot put a
contract into force. It is the same `approver` that approves the Hello World
agent's contract in the Getting Started video. If it exists already, put its
password in `APPROVER_PASSWORD` in `brutor-demo-setup/.env`: setup signs in as it
and never changes it (its password, role and second factor stay as they are).
If it does not exist, setup creates it (full name `Contract Approver`,
`approver@example.com`, role Tenant Admin, which holds
`ai_system_contract:approve`) with `APPROVER_PASSWORD`, or with a generated
password that it writes to `brutor-demo-setup/.env` as `APPROVER_PASSWORD` (it
prints that it wrote it, never the value). An `approver` with a second factor
stops setup: approve and promote the drafts in the Admin Console as `approver`
(**AI Estate → AI Systems → *system* → Contract**), then run setup again. `verify.py` checks that each
active contract was approved by someone other than its minter (`self_approved`
false).

The virtual environment keeps the setup scripts' dependencies (`setup.py`,
`verify.py`) out of your system Python; `.venv/` is git-ignored. `demo.sh` runs
whichever `python3` is first on your `PATH`, which is the environment's while it
is active, so activate it again in every new terminal before running `demo.sh`
or the scripts: `source .venv/bin/activate` from `brutor-demo-setup`. The
containers bring their own Python and need nothing from it.

`demo.sh up` builds and starts the two MCP servers and the fraud agent, waits
for their `/health`, runs `setup.py` (which prints one line per provisioning
step and writes `.demo.env`), and starts the screening agent. The first tick
runs at start; the origination mock has already created three applications.
Held decisions wait for a person: the administrator decides them in the Admin
Console or with `./demo.sh approve` (see [below](#approving-a-held-decision)).

Then:

```bash
./demo.sh status              # container health + verify.py --brief
./demo.sh logs screening-agent
./demo.sh run-one [APP-id]    # process exactly one pending application now
./demo.sh approve             # list the held decisions; --all approves them
./demo.sh resolve             # one agent tick now, so decisions are applied
./demo.sh generate 5          # add five synthetic applications
./demo.sh requeue --all-skipped   # re-queue what the agent handed off to manual review
./demo.sh copied-key          # ask for an API key bound to each agent: the Control Plane refuses it
python verify.py              # full read-back with the section 9 expectations
```

## What to look at afterwards

In the Admin Console (http://localhost:3002; sign in as the administrator of
your installation, `BRUTOR_DEFAULT_TENANT_ADMIN_USERNAME` /
`BRUTOR_DEFAULT_TENANT_ADMIN_PASSWORD` in Brutor's `.env`):

- **AI Estate → AI Systems → Brutor Demo System.** *Lifecycle*: stage `active`: a
  high-risk AI System in production requires proof of possession (`workload_pop`),
  which its agent presents with DPoP, and the gate recorded the floor it held the
  move to. *Contract*: the minted, approved and promoted configuration; `drifted` turns
  true the moment you change anything bound to the system. *Signals*:
  completion, error and cost against the envelope, drift, liveness. *Runs*:
  one row per application; open one to see its three steps (gather, assess,
  decide) over the eight nodes' calls, the model calls,
  the skill call, the fraud screener at depth 1 with a verified chain, the steps
  counted by continuity (`handle` for the agent's own, `chain` for the fraud
  screener's), and the guardrail and policy counters. A held run that an
  underwriter approved shows the applied decision as its last step. *Contract,
  Run continuity*: `required_for_protected` and the protected actions.
- **AI Estate → Resource Groups → Brutor Demo System → Governance → Identity.**
  The calls at `workload_pop`, the credential forms each agent can present and
  why not the others (its binding `pop`). The Fraud Screener is `active` too;
  its *Governance → Identity* tab lists its certificate calls under its SPIFFE
  ID, with the number of certificates (SPIRE renews the X.509-SVID hourly).
- **AI Estate → Resources → Identity Providers.** Borealis SPIRE (demo), its
  trust bundle source and state.
- **Mission Control → Analytics → Cost.** The model/tool split of the demo's
  spend: the bureau and fraud screener prices declared in EUR and charged in USD
  (see Declared tool prices).
- **Mission Control → Analytics → Agents.** The two agent identities, what they
  called, what was allowed and what was denied.
- **Mission Control → Approvals.** Every held decision (a decline or a loan
  over 25,000 EUR) waits here with its full arguments, for an administrator
  with `tool_approval:manage` to approve or reject.
- **Compliance → Obligations** (framework EU AI Act). The obligations board with
  dates; the profile, transparency, incidents and the monthly report are the
  sibling sections **Compliance → Profiles**, **Transparency**, **Incidents** and
  **Reports**.
- **Compliance → Human Oversight.** The tiles: requested, decided by a human,
  lapsed.
- **Compliance → Evidence Ledger.** Sealed records: every bureau read (the system is
  flagged `sensitive_data`) and every governed verdict, verifiable against
  the tenant's public key at `/.well-known/brutor-evidence-keys.json`.

## Approving a held decision

Setup gives every approval hold a 24-hour window: the organisation's approval
window (**AI Estate → Resource Groups → Borealis Consumer Finance AB → Governance →
Approvals**, inherited by both AI
Systems) covers every hold — the recommendation band, notes, skill runs and holds raised
while a drift response has demoted the system. If nobody decides in time, the agent
records a note, the application stays in `received`, and the next tick screens it
again and raises a fresh approval, so the queue always shows the current decision
until an underwriter acts. Rejecting an approval hands the application off to
manual review (status `needs_manual_review`, with a note), so it is not screened
into a fresh hold again.


1. Wait for a run to end `application_processed.held_for_underwriter` (the log line says "held for
   underwriter, approval id ..."; `verify.py` lists pending approvals, and so
   does `./demo.sh approve`).
2. Admin Console (http://localhost:3002), **Mission Control → Approvals**. Open
   the request. You see the tool (`applications_set_recommendation`), the
   full arguments (recommendation, amount, rationale, affordability class,
   fraud verdict, the letter) and which policy rule held it. Deciding needs
   `tool_approval:manage`, which the tenant administrator has. **Compliance →
   Human Oversight** shows the tiles (requested, decided by a human, lapsed).
3. Approve (optionally with a note) or reject.
4. On its next tick the agent polls `GET /v1/approvals/{id}/poll` with its
   workload identity, receives the one-time approval token, and re-issues the identical
   write with `X-Approval-Token` as a step of the held run (`apply_approved_decision`,
   outcome `application_processed.underwriter_decision_applied`): the token is bound to
   that run, so the run that was held is the one that ends with the applied decision. A rejection
   hands the application off to manual review (outcome
   `application_processed.sent_to_manual_review`) and the recommendation is dropped. Approvals expire; an expired hold is
   re-raised by the agent, so the queue always holds the current decision.

**From a terminal, or unattended.** `approve.py` makes the same decision
through the same control-plane routes, signed in as the administrator:

```bash
./demo.sh approve                    # list the pending holds (id, application, recommendation, amount)
./demo.sh approve <approval-id>      # approve one
./demo.sh approve --reject <id>      # reject one
./demo.sh approve --all --wait 900   # wait up to 15 minutes for a hold, then approve every pending one
./demo.sh resolve                    # run one agent tick now instead of waiting for the next
```

`approve` exits 0 when every decision was recorded, 1 when the Control Plane
refused one (already decided, expired, gateway unreachable), 3 when `--wait`
ran out with nothing pending.

**Enterprise Edition variant: an underwriter in the User Portal.** The
Enterprise Edition has a User Portal with end-user sign-in, where a member of
the system's resource group can decide instead of an administrator. Run
`./demo.sh up --portal-approver` (or `python setup.py --portal-approver`):
it creates the portal user `underwriter` ("Anna Berg (Underwriter)") in the
end-user group `borealis-underwriters`, binds the group to the demo system,
and writes her credentials to `.demo.env` (`PORTAL_UNDERWRITER_USER` /
`PORTAL_UNDERWRITER_PASSWORD`; the password is generated unless you set
`PORTAL_UNDERWRITER_PASSWORD`). She then decides in the User Portal
(http://localhost:3001), Inbox, Approvals. On a Community Edition gateway,
which serves no User Portal, the flag stops the setup before it creates
anything and says why.

Nothing changes between what the underwriter saw and what is recorded: the
gateway matches the retried call against the approved arguments.

## Runtime hooks: the agent's own tool (Enterprise Edition)

Every action above goes through the gateway. Some agent work does not: a tool
the agent runs in its own process never crosses the gateway, so nothing would
see it. The Enterprise Edition governs those steps with **runtime hooks**: the
agent asks the gateway's Decision API before the step, runs it only on an
`allow`, and reports it afterwards, under the same grants, argument policies,
data scope and approvals as gateway traffic. The decision travels as an
[Agent Hooks 0.1](https://github.com/responsibleai/agent-hooks) interceptor call,
made by the `brutor-runtime-hooks` Python package.

The scene: the screening agent writes each decision letter to disk with a tool
of its own, `write_file(path, kind, body)` (`screening_agent/letters.py`).
On an Enterprise Edition stack `setup.py` (step 11e) declares the tool on the
demo system in mode `enforce`, grants it to the screening agent, and adds two
host-tool argument policies:

| Policy | What the gateway decides |
|---|---|
| Customer letters are written under /letters/ only | a path with `..`, a relative path, or a path outside `/letters/` is refused (`argument_policy_denied`); no file is written |
| A decline letter needs an underwriter | `kind == "decline"` is held (`approval_required`); the agent waits, the underwriter approves in Mission Control → Approvals, the agent sends the same step again with the approval token, and only then writes the file |

`./demo.sh hooks-scene` (`verify.py --runtime-hooks`) plays it in the
screening agent's container, with its workload identity: a letter to
`/outbox/` is refused and not written; a decline letter is held, approved by
`verify.py` as the administrator, then written. It then reads back the hook
session's run (`GET /v1/admin/runs/{run}`: source `hooks`, the host steps, the
refused one, the hold and the executed write) and the run's hook decisions
(`GET /v1/admin/runtime-hooks/runs/{run}/decisions`: `pre_tool_call` and
`post_tool_call`).

With `BRUTOR_DEMO_RUNTIME_HOOKS=1` the running agent writes every recorded
decision letter the same way, one hook session per application run (the
session id is the application run's id, so the two runs find each other). A
recommendation the gateway holds for an underwriter writes no letter until it
is decided. A letter the gateway refuses is logged and never fails the run:
the recommendation is already recorded.

To run it:

1. Build or download the `brutor-runtime-hooks` wheel and the
   `brutor-agent-auth` wheel into one directory (both packages are published to
   PyPI with the release; `brutor-runtime-hooks` is licensed for the
   Enterprise Edition).
2. In `brutor-demo-setup/.env`: `BRUTOR_RUNTIME_HOOKS_WHEEL=<path to the
   brutor_runtime_hooks wheel>` and `BRUTOR_DEMO_RUNTIME_HOOKS=1`.
3. `./demo.sh up` (or `./demo.sh provision` then `./demo.sh start`): setup
   finds the runtime hooks routes and runs step 11e; `start` builds the agent
   image with the extra `runtime-hooks`.
4. `./demo.sh hooks-scene`.

On the Community Edition the runtime hooks routes are not served: setup skips
step 11e, the agent image has no runtime hooks package, and the agent writes no
letter file. `BRUTOR_DEMO_RUNTIME_HOOKS=1` without the package stops the agent
at start (a host that cannot ask the gateway must not run the tool).
Background: https://docs.brutor.ai/runtime-hooks/.

## A recommendation that consumes the screening (run policy)

The fraud screener's verdict is a declared outcome, and a run policy can say a
later step may rely on it only while it is true. Setup (step 11d) adds the run
policy `recommend-on-fresh-screening` to the demo system: the
`applications_set_recommendation` call is allowed only in a run that holds a
screening of **this version of this application**, not older than 600 seconds,
by the screener's current rules (`fc-rules@2026.11.*`). It starts in **audit**
(what it would refuse is recorded, nothing is refused); `python setup.py
--enforce-consumption` (or `./demo.sh up --enforce-consumption`) moves it to
**enforce**, and a re-run keeps the mode it is in. The policy is Community
Edition.

`./demo.sh consumption-scene` (`verify.py --consumption`) restarts the fraud
screener with a 5 second verdict lifetime (`FRAUD_VERDICT_TTL_SECONDS`; it puts
600 back at the end), puts the policy in enforce for the scenes and plays them in
the screening agent's container (`python -m screening_agent.scenes consumption`):

| Scene | What happens | Expected |
|---|---|---|
| fresh | the run screens the application, then commits | the commit passes; one `pass` decision relying on the delegate event |
| stale | the run waits 6 s after the screening, then commits | a tool result (HTTP 200, `isError: true`), `RUN_POLICY_DENIED: ...`, `kind: consumes`, `missing: outcome`, `reason: expired`, header `Brutor-Run-Requirement`; the agent screens again and the second commit passes |
| changed | after the screening the administrator changes the application (the `applications_update` tool, which raises its version and is not granted to the agent; `python -m applications_mcp.update` is the administrator's client of it); the agent reads it again and commits | `reason: version_mismatch`; the agent screens again and commits the new version |
| forged | a run commits `fraud_verdict: "clear"` and sets outcome conformance and basis headers itself, without screening | `reason: no_outcome`: a caller's claim is not a screening |

It then puts the policy in audit and repeats the stale scene (the commit succeeds
and a would-refuse decision is recorded), starts a **backtest** of the policy over
7 days through the Control Plane and polls the job to `succeeded` (it must report
`would_refuse.steps >= 1`, `by_reason.expired`, and list the refused step in its
samples), and asks for a **proposal** from the baseline (`tool_call_count`): an
`at_most` draft for `bureau_get_report`, backtested (the baseline needs 50 runs in
the window). The policy goes back to the mode it had. The agent's own behaviour is
the "refusals teach" path: a refusal that names a missing outcome makes it read the
application again and screen again once; a second refusal hands the application to
a person.

The scenes need four pending applications of at most 25,000 EUR
(`./demo.sh generate 4`).

## Required runtime hooks (Enterprise Edition)

Runtime hooks mode `required` makes hooks a condition of running: an AI System in
that mode refuses every governed step of a run that did not come through hooks.
`python setup.py --require-hooks` sets it on the demo system **and** on the fraud
screener; set `RUNTIME_HOOKS_REQUIRED=1` in `.env` so the screening agent sends
its hooked run's handle on every call, and `BRUTOR_DEMO_RUNTIME_HOOKS=1` so both
agents use hooks (`./demo.sh start` builds both images with the wheels).

`./demo.sh required-hooks-scene` (`verify.py --required-hooks`):

1. **A hook-less agent is refused.** The screening agent's credential, with no hook
   session, makes a model call: `403`, code `RUNTIME_HOOKS_REQUIRED`, header
   `Brutor-Run-Context: not-admitted`. Polling an approval and ending the run still
   answer.
2. **A hooked delegate joins.** A hooked run delegates to the fraud screener; its
   host starts a hook session with the delegation it received (`agent_startup`
   with the signed `x-brutor-delegation-*` headers) and sends the run handle, not
   the delegation, on its model call. The screening completes on one run: two
   `agent_startup` decisions, the caller's and the delegate's join.
3. **The same delegate without hooks is refused.** `verify.py` restarts the screener
   with `FRAUD_RUNTIME_HOOKS=0` (and puts hooks back): its first call is refused
   with `DELEGATE_NOT_HOOKED`, the delegation fails, and a `delegate_not_hooked`
   coverage finding appears on the fraud screener's AI System.

## The customer's ACS manifests (Enterprise Edition)

A customer who already writes policy in the Agent Control Specification (ACS)
brings it as it is. Setup (step 11f) attaches two manifests from
`brutor-demo-setup/acs/lending-compliance/` to the demo system, in enforce, beside
Brutor's own policies:

| Attachment | Scope | What it decides |
|---|---|---|
| `lending-compliance` (Rego, position 0) | all: hooked actions and gateway tool calls | a letter must not promise an outcome (`guaranteed`, `pre-approved`); a letter must not contain personal data (the `pii` annotator is bound to a PII guardrail config made for it); a recommendation may approve only with a clear fraud verdict |
| `lending-compliance-cedar` (Cedar, position 1) | hooks | a decline letter must name a `reason_code` |

The Rego manifest's tool catalog is an allowlist, and on gateway traffic the gateway names a call by
its canonical action: `mcp:<server id>/<tool>`, `system:<tool>`, `skill:<skill id>`,
`a2a:<agent card id>`. The ids exist only once an installation made the servers, the skill and the
card, so the catalog names each by its name in braces (`"mcp:{brutor-demo-applications}/applications_get"`)
and setup writes this installation's id in its place before it attaches the manifest. The catalog
lists every tool of the AI System, the skills system server's `system:skills__*` tools included,
and setup does not acknowledge a gateway impact: a catalog that misses one is refused when it is
attached (`409 acs_gateway_impact_unacknowledged`, setup names the tools), instead of every call
to it being refused `ACS_POLICY_DENIED`. The policy's rules read what the catalog says about a
tool (`letter_field`, `requires_fraud_clearance`), never its name. `verify.py --acs` checks the
attachment's `gateway_impact` refuses nothing.

The letter's PII rule counts only what the `pii` annotator found **in the letter**. The annotator
reads the whole policy target (all the call's arguments, as canonical JSON) and reports each hit as
byte offsets into it; the policy finds the letter's text there and refuses only a hit inside it. An
application id such as `APP-20261206-0001`, which the built-in detector reads as a phone number, or
a file path that carries it, does not refuse the recommendation or the letter it goes with.

`./demo.sh acs-scene` (`verify.py --acs`) plays five letters through hooks (the
Brutor policies and the manifests decide together): a decline without a reason code
and a letter that promises an approval are refused by the manifests; a letter
outside `/letters/` by Brutor's argument policy; a letter with a phone number by the
manifest's PII rule (the receipt, which the agent reports, names the `pii` annotator and
that it found a hit); a compliant letter is written. The agent's final output, a sentence
with an applicant's phone number, goes through the `output` point: the gateway answers a
`transform` (setup made a guardrail config bound to the system that redacts PII on
`host_output`) and the agent delivers the redacted text. It then makes one gateway tool call the manifest refuses (an `approve`
recommendation with a fraud verdict that is not `clear`): `403`, `ACS_POLICY_DENIED:
...`. The decline letters the screening agent writes carry the reason that decided
them (`reason_code`), which is why the older hooks scene's decline letter does too.

Who decided a letter is in the receipt of its decision (`decided_by`: `brutor` or `acs`),
which the agent reports; the Control Plane's decision rows
(`GET /v1/admin/runtime-hooks/runs/{run}/decisions`) carry the point, decision and reason, and
`verify.py` reads those too. The manifest's `pii` annotator declares an endpoint,
`classifier.lending.example`; Brutor never calls it (the guardrail serves the annotator), and
`./demo.sh acs-scene` starts a stand-in there (`classifier-standin`, host port
`CLASSIFIER_HOST_PORT`, default 3016) that counts connections and fails the scene if it saw one.

**From .NET.** `brutor-demo-dotnet-letters` is a small .NET 8 program with a
workload identity of its own (a third SPIRE entry, `dotnet-letters`, registered by
`./demo.sh up`; step 11h gives it an identity and the `write_file` grant). It
writes the same five letters through the `Brutor.RuntimeHooks` package.
`./demo.sh acs-dotnet-scene` (`verify.py --acs-dotnet`) builds and runs it once and
checks the same expectations against what the Control Plane recorded.
`BRUTOR_DOTNET_PACKAGES` names a folder with the Brutor `.nupkg` files until they are
on nuget.org.

## EU residency

Off by default. The OpenAI and Anthropic providers are `global` as shipped,
so enabling `block_global` refuses every model call. To turn it on, point the
two models at an EU-hosted endpoint in the Admin Console first (**AI Estate →
Resources → AI Models → Configuration**, the model's **⋮** → **Edit** → **API**), then run
`setup.py --residency` (or set `EU_STRICT_RESIDENCY=1` in `.env`). Details in
[brutor-demo-setup/README.md](brutor-demo-setup/README.md#residency).

## Get the code

The demo system is published as one public repository:
https://github.com/brutor-ai/brutor-demo-system (the six component folders in this tree).

```
git clone https://github.com/brutor-ai/brutor-demo-system.git
cd brutor-demo-system/brutor-demo-setup
cp .env.example .env        # set OPENAI_API_KEY and BRUTOR_ENV_FILE
python3 -m venv .venv && source .venv/bin/activate
python -m pip install -r requirements.txt
./demo.sh up                # against a running Brutor Agent Control (Community Edition or Enterprise)
```

## Tests

Nothing here needs a running Brutor Agent Control or an OpenAI key. CI
(`.github/workflows/ci.yml`) runs the same commands on Python 3.12 and 3.13 (and the two agents on 3.11, their floor).

```bash
# set-up scripts: provisioning, read-back and approval against a fake Control Plane
cd brutor-demo-setup
python -m pip install -r requirements.txt pytest
python -m pytest -q tests
python setup.py --dry-run            # the provisioning plan; no network

# each agent and MCP server, from its own folder
cd ../brutor-demo-screening-agent    # or -fraud-screener-agent, -applications-mcp, -credit-bureau-mcp
python -m pip install ".[test]"
python -m pytest -q

# the skill (needs only pytest)
cd ../brutor-demo-affordability-skill
python -m pytest -q
```

`brutor-demo-setup/tests/test_names_and_credentials.py` holds the whole
repository to the product's names and refuses a written-out password or a
secret with a value in a template. It also refuses a pointer at a record a
reader cannot open (an internal design-document, finding or build number);
published standards are cited by number from the test's `PUBLIC_STANDARDS` list.

## Release status

The demo is a source-built add-on and the Community Edition's sample and
acceptance test. It is not part of the platform release scripts or of the
Community or Enterprise packages: `./demo.sh up` builds its four images locally
and provisions against the Brutor Agent Control stack that is running.

**What it needs.** The Brutor Agent Control Community Edition package of
release 0.11.34 or later, which carries workload identity with proof of
possession, started with `./docker-start.sh --with-spire --with-mtls` (see
[Quick start](#quick-start)). The Enterprise Edition of the same release runs it
too and adds the User Portal variant (`--portal-approver`) and the runtime hooks
scene (`./demo.sh hooks-scene`).

**How it is verified.** Against a running stack, `python verify.py` (in
`brutor-demo-setup`) reads back what setup declared and what the agents did,
and exits 0 only when every expectation is met: a full screening run (the latest
run whose steps are gather, assess and decide and whose gather step made every
screening call, so a consumption scene's run is not taken for one) with its
three steps, three turns, nine actions, three model calls, one skill call and
one A2A call on an intact chain; both AI Systems `active`, the Demo System's
identity policy requiring `workload_pop`, enforced; the trust bundle served `ok`;
both proof-of-possession scenes as the probes see them (the table under
[Workload identity](#workload-identity-with-proof-of-possession)) and as the
Control Plane recorded them; the
contract not drifted;
an unexpired impact assessment on file; the agents' declared releases and
outcomes as setup wrote them. Without a stack, `brutor-demo-setup/tests`
checks every route the scripts call against the Control Plane's Community API
description when the Control Plane source is checked out beside this
repository.

## What the demo does not claim

- It does not claim the models run in the EU. OpenAI and Anthropic are
  `global` providers as shipped; EU residency enforcement is opt-in and
  documented.
- It does not claim the fraud screener detects real fraud; it is a mock with
  a synthetic sanctions list.
- It does not claim conformity with the EU AI Act. It shows the evidence,
  oversight and documentation mechanisms a real deployment would rely on, on
  synthetic data.
- Evidence sealing only happens when Brutor Agent Control was started with
  `BRUTOR_EVIDENCE_SIGNING_KEY` set (the downloaded package has it;
  `./docker-start.sh` generates it for a clone). `setup.py` warns when it is absent.
- The screening agent has no loop, so a run never ends `exhausted`; the demo
  says so rather than faking it.

## License

Apache License 2.0; see [LICENSE](LICENSE) and [NOTICE](NOTICE). You may copy, change
and build on the demo, including commercially. The Brutor name and logo are trademarks
of Brutor AI Ltd. and are not covered by the licence. Brutor Agent Control, which the
demo runs against, is licensed separately (the Community Edition under Apache-2.0).
