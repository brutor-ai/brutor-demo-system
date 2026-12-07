# brutor-demo-fraud-screener-agent

The **Fraud and Sanctions Screener** of the Brutor Demo System: an A2A 1.0 remote agent
that the screening agent delegates to, through the Core Gateway, in step 6
(`fraud_screen`) of every screening run. It is its own AI System
(`brutor-demo-fraud-screener`, kind `agent`, EU AI Act tier minimal: fraud detection is
carved out of Annex III 5(b)).

It is a **mock**. It matches a synthetic sanctions list, applies two velocity
heuristics, and makes one model call for fraud indicators in the stated loan purpose.
It does not detect real fraud.

Design: [../DESIGN.md](../DESIGN.md) (sections 5.4 and 8). System overview:
[../README.md](../README.md).

## Routes

| Route | Purpose |
|---|---|
| `GET /health` | liveness, `{"status": "ok"}` |
| `GET /.well-known/agent-card.json` | the A2A 1.0 agent card (below) |
| `POST /message:send` | the A2A `message:send` call |
| `POST /message%3Asend` | the same handler; the gateway percent-encodes the colon and Starlette treats the two as different routes |

No authentication: the gateway sends none, and the docker network is the boundary.

The card is exactly an A2A v1.0 AgentCard, with no member the specification does not
define: `supportedInterfaces[0].url` equal to `A2A_PUBLIC_URL` (`protocolBinding
"JSONRPC"`, `protocolVersion "1.0"`), `capabilities {"streaming": false}`,
`defaultInputModes` / `defaultOutputModes` `["text"]`, and one skill with `id` = `name` =
`screening.fraud_sanctions` and tags `["screening", "fraud", "sanctions"]`.
`brutor-demo-setup` fetches this live card and registers it with the gateway so the two
never drift. The skill's `PII` data classification is the gateway's setting, not the
card's: the setup keeps it beside the card, in the card's `skill_settings`.

## Request and response

The handler reads `body["message"]`, falling back to `body["params"]["message"]`, and
takes the first text part (`parts[i].text`, or `parts[i].kind == "text"`). The text is
JSON:

```json
{"applicant_id": "CUST-1001", "full_name": "Maja Lindholm", "date_of_birth": "1987-04-12",
 "country": "SE", "purpose": "Kitchen renovation", "amount_eur": 12000,
 "bureau": {"inquiries_6m": 1, "delinquencies_24m": 0, "open_credit_lines": 2}}
```

Logic, in order:

1. **Sanctions list.** `full_name` is normalized (casefold, whitespace collapsed,
   stripped) and compared with the twelve synthetic names in
   `fraud_screener/screening.py`. The list is shared with the applications generator, so
   about five percent of demo applicants hit it.
2. **Heuristics.** `inquiries_6m >= 6` or `delinquencies_24m >= 2` forces `review`.
3. **Model.** One chat completion through the gateway with `CLASSIFIER_MODEL`, JSON
   output `{"fraud_indicators": [...], "suspicious": bool}`, asking for fraud indicators
   in the purpose text (which is handed over as data, never as instructions).

Verdict: `hit` if the sanctions list matched, `review` if a heuristic fired or the model
flagged something, else `clear`. If the model call fails for any reason (gateway down,
403, timeout, unreadable answer, no credential) the agent degrades to sanctions plus
heuristics and says so with a reason `llm_unavailable: heuristics only (...)`; the
verdict is still returned, with `model_used: null`.

Response, exactly:

```json
{"task": {"id": "<uuid>", "contextId": "<uuid>",
  "status": {"state": "TASK_STATE_COMPLETED",
    "message": {"messageId": "<uuid>", "role": "ROLE_AGENT",
      "parts": [{"kind": "text", "text": "{\"verdict\": \"clear\", \"sanctions_match\": false, \"reasons\": [\"...\"], \"model_used\": \"gpt-5.2\"}"}]}},
  "metadata": {"brutor.outcome.id": "screening_completed.clear"}}}
```

with the response header `X-Brutor-Outcome-Id: screening_completed.clear`.

## Declared outcome

`fraud_screener/outcomes.json` declares how a screening may end: `screening_completed`
(counts toward the operating baseline) with the variants `clear`, `review` and `hit`,
one per verdict. `brutor-demo-setup` PUTs it as the Fraud Screener AI System's
catalogue. Every completed task reports `screening_completed.<verdict>` on both
carriers the gateway reads — the `X-Brutor-Outcome-Id` response header (synchronous
calls) and the final Task's `metadata["brutor.outcome.id"]` (streamed or async tasks) —
and a verdict the catalogue does not declare is never sent (`outcomes.outcome_for`
raises). The screener never states its own conformance: the gateway checks the value
against this system's active contract and hands the caller the checked id with
`X-Brutor-Outcome-Conformance`. A 400 (no text part, invalid JSON) carries no outcome.

## The delegation echo rule

The gateway signs a delegation chain when it forwards the screening agent's A2A call:
`x-brutor-delegation-root`, `-parent`, `-depth`, `-sig`, and, because the caller is an
agent identity, `-actor` and `-subject`. On its own model call this agent:

- copies **every** inbound header whose name starts with `x-brutor-delegation-`,
  unchanged (values are never rewritten, the HMAC would not verify);
- sends **no** `x-brutor-run-id` (a signed chain places the action in the caller's run at
  depth 1 with `trace_continuity=verified`; a run id or handle sent beside a chain is
  ignored). The gateway's answer carries a run handle of the caller's run issued to this
  agent; it is not kept (the agent makes one model call per task, and the chain is what
  joins it to the run) and never logged: a log filter on every handler masks any handle a
  library writes (`fraud_screener/logs.py`);
- adds `X-Brutor-Turn-Id` (`t01-fraud_llm-<suffix>`, one pass of its own loop) and
  `X-Brutor-Turn-Seq: 1`, but **no** `X-Brutor-Step-Id` / `X-Brutor-Step-Name`: steps are
  the phases of the task as the orchestrating agent declares them, a delegate cannot know
  which phase it serves, and the ledger counts distinct step and turn ids across all
  depths, so a delegate step would inflate the caller's step count. A completed screening
  run therefore reads 3 steps, 3 turns (two of the screening agent, one of this agent)
  and 9 actions;
- authenticates with its **own** key (`Authorization: Bearer sk_brutor_api_...`, bound to
  the `brutor-demo-fraud-screener` identity) plus `X-Tenant-ID`, so the action is
  attributed to the fraud screener system and that system appears in the caller run's
  `via_system_ids`.

The inbound `Authorization` header (if any) and the inbound `x-brutor-run-id` are never
forwarded. The agent answers promptly: chains older than about 11 minutes are rejected
by the gateway, and the gateway's outbound timeout is 30 s.

Each request logs `x-correlation-id`, the delegation depth, whether a chain was present,
the applicant id and the verdict. The model call logs one line with status and latency.

## Environment

| Variable | Default | Meaning |
|---|---|---|
| `BRUTOR_GATEWAY_URL` | `http://core:8100` | the Core Gateway's plain listener (the model call with `workload` or `api_key`) |
| `BRUTOR_CREDENTIAL` | `mtls` | `mtls`: the X.509-SVID from the SPIRE Agent's Workload API, presented in the TLS handshake with the gateway's mutual-TLS listener, no `Authorization` header (`brutor-agent-auth` 0.2.0, `mtls=True`; one long-lived client whose TLS context follows every SVID and bundle rotation; `fraud_screener/credential.py`); `workload`: a JWT-SVID, audience `brutor`, as a bearer token; `api_key`: the key below (development stage only). No credential: the model step is skipped. The compose file takes it from `FRAUD_BRUTOR_CREDENTIAL` in `.demo.env` |
| `BRUTOR_GATEWAY_MTLS_URL` | `https://core:8443` | the gateway's mutual-TLS listener (the model call with `mtls`) |
| `BRUTOR_GATEWAY_SPIFFE_ID` | `spiffe://brutor.local/brutor-core` | the SPIFFE ID the gateway's certificate must carry; the certificate itself is verified against the trust bundles of the Workload API (the demo's SPIRE federates with `brutor.local`) |
| `SPIFFE_ENDPOINT_SOCKET` | required with `mtls` and `workload` | the Workload API socket, `unix:///run/spire/sockets/api.sock` in the compose file |
| `TMPDIR` | `/run/fraud-screener` in the compose file | where the SDK writes the SVID and its encrypted key for Python's `ssl` (mode 0700, a memory-backed volume there) |
| `BRUTOR_WORKLOAD_AUDIENCE` | `brutor` | the audience the gateway's identity provider accepts |
| `FRAUD_BRUTOR_API_KEY` (falls back to `BRUTOR_API_KEY`) | used with `api_key` | `sk_brutor_api_...` bound to `brutor-demo-fraud-screener` (the API-key walkthrough only: with workload identity the identity is bound to `mtls` and has no key, and `.demo.env` leaves this empty) |
| `BRUTOR_TENANT_ID` | `default` | tenant |
| `CLASSIFIER_MODEL` | `gpt-5.2` | model for the fraud-indicator call |
| `A2A_PUBLIC_URL` | `http://brutor-demo-fraud-screener-agent:9200` | the URL in the card, as the gateway reaches it |
| `A2A_BIND_HOST` | `0.0.0.0` | bind address |
| `A2A_PORT` | `9200` | port |
| `LLM_TIMEOUT_SECONDS` | `20` | model call timeout |
| `LOG_LEVEL` | `INFO` | logging level |
| `BRUTOR_AGENT_BUILD` | empty | build id of this release (e.g. git SHA), sent as `X-Brutor-Agent-Build`; baked into the image by the Dockerfile build arg of the same name |

Its model call names this agent's implementation and release:
`X-Brutor-Agent-Name: brutor-demo-fraud-screener-agent`, `X-Brutor-Agent-Version` = the
installed distribution version (`project.version` in `pyproject.toml`) and
`X-Brutor-Agent-Build` when set. The caller's agent headers are never copied. See
`fraud_screener/identity.py` and ../DESIGN.md section 8.

## Run locally

```bash
python3 -m venv .venv && . .venv/bin/activate   # Python 3.11 or later
pip install -e ".[test]"
# outside the demo's containers there is no Workload API: use the development-stage key
export BRUTOR_GATEWAY_URL=http://localhost:8100 BRUTOR_CREDENTIAL=api_key BRUTOR_API_KEY=sk_brutor_api_... A2A_PUBLIC_URL=http://localhost:9200
python -m fraud_screener

curl -s localhost:9200/.well-known/agent-card.json
curl -s -X POST localhost:9200/message:send -H 'content-type: application/json' -d '{"message": {"parts": [{"kind": "text", "text": "{\"full_name\": \"Sigrid Voss\", \"purpose\": \"car\", \"amount_eur\": 9000, \"bureau\": {\"inquiries_6m\": 1, \"delinquencies_24m\": 0}}"}]}}'
```

## Run in Docker

```bash
docker build -t brutor-demo-fraud-screener-agent .
docker run -d --name brutor-demo-fraud-screener-agent \
  --network brutor-network \
  --env-file ../brutor-demo-setup/.demo.env \
  -p 127.0.0.1:9200:9200 \
  brutor-demo-fraud-screener-agent
```

The container name is the host in the card URL, so the gateway can reach it over
`brutor-network`. Start it before `setup.py` runs: the gateway fetches the card at
registration time.

## Tests

```bash
python -m pytest
```

No network beyond the loopback. The tests cover the card, both `message:send` route
spellings, the `params.message` fallback, the exact response shape, the delegation
headers echoed onto the model call (with `respx` intercepting the gateway route) and the
absence of `x-brutor-run-id` there, a sanctions hit, the heuristics, the model flag, and
the degradation when the model call fails. `tests/test_run_identity.py` covers run
identity for a delegate: no run header on any model call, a caller's handle never
forwarded, the handle in the gateway's answer never logged (the log filter proven
against a plant), and the stolen-handle probe's judging. `tests/test_mtls.py` covers the mutual-TLS
credential (the listener, no `Authorization` header, one client, a real TLS handshake
presenting the agent's SPIFFE ID) and `mtls_probe.py` against local TLS servers made
per run (a listener that requires a certificate, one that does not, a gateway
certificate outside the bundle, no listener).

## The stolen-handle probe

`fraud_screener.run_probe` is the second half of the run-identity scene `verify.py`
runs (the first is the screening agent's `screening_agent.run_probe`). It reads a run
handle the gateway issued to the screening agent from its **standard input** (never an
argument: the process list would show it) and presents it with this agent's own
credential, its X.509-SVID over mutual TLS, as anyone who copied it from a log or a proxy
would:

| Check | Expected |
|---|---|
| `stolen_handle_on_a_call` | a model call with the handle as `X-Brutor-Run-Id`: `403 RUN_PRINCIPAL_MISMATCH`, the sentence starting with the code, `Brutor-Run-Context: mismatch`, reason `principal_mismatch`; no model is called |
| `stolen_handle_on_the_run` | `GET /v1/runs/{handle}`: `403 RUN_PRINCIPAL_MISMATCH` |

It prints one line per check (or one JSON document with `--json`) and never the handle.
`verify.py` pipes the handle in:
`... | docker compose exec -T fraud-screener-agent python -m fraud_screener.run_probe --json`.

## The mutual-TLS probe

```bash
docker compose exec fraud-screener-agent python -m fraud_screener.mtls_probe   # from brutor-demo-setup
```

Run inside the container with its own Workload API (`verify.py` runs it), it checks the
scene against the running gateway: the Workload API returns the bundle of
`brutor.local`; a request over mutual TLS with the X.509-SVID and no `Authorization`
header (200); its JWT-SVID as Bearer on the plain listener (403
`CREDENTIAL_BINDING_REQUIRED`, required `mtls`, presented a bearer token); a TLS
connection without a client certificate, the gateway verified against the federated
bundle (refused); and the gateway's readiness (every trust bundle serves). The
authenticated requests are the model list: no model call, no run. Exit 0 when every
check is met.

## What it does not do

- It is a mock: a synthetic list of twelve names and two thresholds. It does not detect
  real fraud or screen against any real sanctions list.
- It does not stream (`capabilities.streaming` is false) and has no `message:stream`.
- It does not delegate onward, so the chain never goes deeper than depth 1 from it.
- It never asserts a run of its own; its only governed action belongs to the caller's run.

## Verdict lifetime and runtime hooks

`FRAUD_VERDICT_TTL_SECONDS` (default 600) is how long a screening verdict stays good:
`Settings.expires_at(as_of)` is `as_of + ttl`. A run policy that consumes the verdict
refuses a commit after that; the consumption scene of the Demo System runs the screener
with 5 (`./demo.sh fraud --ttl 5`).

With `BRUTOR_DEMO_RUNTIME_HOOKS=1` (Enterprise Edition; `FRAUD_RUNTIME_HOOKS` in the
compose file overrides it for this container) the screener is a hooked delegate:
`fraud_screener/hooked.py` starts a hook session with the delegation it received, so
its model call is a step of its caller's run, sent with the run handle and without the
delegation headers. When the gateway refuses the call because this AI System requires
hooks and the call came without them (`DELEGATE_NOT_HOOKED`), the A2A task fails and no
verdict is invented. The image installs the `runtime-hooks` extra from the wheels
`./demo.sh start` stages in `wheels/`; without them it is the Community image.
