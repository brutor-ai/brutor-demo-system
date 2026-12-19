# brutor-demo-setup

Provisioning, orchestration and the compliance documents for the
[Brutor Demo System](../README.md). Design:
[DESIGN.md sections 5.6, 6 and 7](../DESIGN.md#56-setup-and-orchestration-brutor-demo-setup).

## What is here

```
setup.py            idempotent REST provisioning (DESIGN section 6); writes .demo.env
verify.py           reads back health, runs, contract, gate, obligations, evidence, Annex IV, run continuity; runs the PoP and run-identity scenes
run_policy_scenes.py the run-policy scene (a credit report needs a KYC pass): the declarations and the judgements of verify.py's scenes 1-4
approve.py          lists, approves or rejects held decisions as the tenant administrator
copied_key.py       asks the Control Plane for an API key bound to each agent: refused by the binding
docker-compose.yml  the four demo containers and SPIRE on Brutor Agent Control's docker network (brutor-network)
spire/              SPIRE server, agent and OIDC Discovery Provider configuration; how workload identity works (README.md)
demo.sh             up | spire | provision | start | status | logs | down | run-one | approve | resolve | generate | requeue | copied-key
.env.example        OPENAI_API_KEY, CP_URL, GW_URL, where the administrator's password comes from, model names
requirements.txt    requests (the three scripts are otherwise standard library)
tests/              provisioning, read-back and approval tests against a fake Control Plane
docs/               fria.md, risk-assessment.md, data-governance.md, evaluation-report.md,
                    instructions-for-use.md (the evidence rows point at these, sha256 stamped)
```

## How it fits the system

Nothing in this repo runs at request time. `setup.py` tells the Control
Plane what the system is (two AI Systems under an organisation unit), what it
may use (models, MCP servers, the skill, the fraud screener's card), who it
runs as (the demo's SPIRE as workload identity provider, agent identities whose
subjects are the agents' SPIFFE IDs, with grants and bindings to `pop` and
`mtls`, so neither has an API key; one development-stage key per system only in
the API-key walkthrough), and how it is
governed (guardrails, the approval band, limits, envelope, liveness, response
policy, continuous checks, the EU AI Act profile, evidence, notice) and
finally mints the contract and moves the lifecycle to `active`. The
containers then run against that configuration.

Order matters. `demo.sh up` starts SPIRE first and registers the agents'
workload identities (spire/README.md), then the two MCP servers and the fraud agent so the gateway can discover their tools and fetch the live agent card,
then provisions, then starts the screening agent.

## Running it

Prerequisites: **Brutor Agent Control Community Edition (or Enterprise)**
running (Control Plane on :5050, Core Gateway on :8100, docker network
`brutor-network`), Docker, Python 3.11+. It must have workload identity with proof
of possession (release 0.11.34 or later), and run with its SPIRE and the gateway's
mutual-TLS listener (`./docker-start.sh --with-spire --with-mtls` in the package
folder), as the top-level [README](../README.md#quick-start) shows. `demo.sh`
checks the listener (a TLS 1.3 handshake to `core:8443` that must prove
`spiffe://brutor.local/brutor-core`) before it starts SPIRE, and stops, naming
that command, when it is absent.

The administrator's password is not in this repository and has no default:
Brutor Agent Control generates one per installation and keeps it in its own
`.env` as `BRUTOR_DEFAULT_TENANT_ADMIN_PASSWORD`. The scripts take, in this order:

1. `ADMIN_USER` / `ADMIN_PASSWORD` (set these if you changed the password in
   the Admin Console);
2. `BRUTOR_DEFAULT_TENANT_ADMIN_USERNAME` / `BRUTOR_DEFAULT_TENANT_ADMIN_PASSWORD` from the
   environment or this directory's `.env`;
3. the same two names from the file `BRUTOR_ENV_FILE` points at (Brutor's own
   `.env`; nothing else in that file is read).

With none of them, `setup.py`, `verify.py` and `approve.py` stop at sign-in
with a message that names these three.

The contracts are approved by a second administrator, `approver`
(`APPROVER_USER`), never by the one who minted them. Its password is
`APPROVER_PASSWORD` in this directory's `.env`: set it when `approver` exists
already (created in the Admin Console, as in the Getting Started video); when it
does not, setup creates it and, with `APPROVER_PASSWORD` empty, writes a
generated password there.

```bash
cd brutor-demo-setup
cp .env.example .env            # set OPENAI_API_KEY and BRUTOR_ENV_FILE=/path/to/brutor/.env
python3 -m venv .venv            # virtual environment for setup.py / verify.py (git-ignored)
source .venv/bin/activate        # again in every new terminal
python -m pip install -r requirements.txt
./demo.sh up                     # build, start, provision, start the agent
./demo.sh status                 # four /health endpoints + verify.py --brief
./demo.sh logs screening-agent   # watch the ticks
./demo.sh approve                # list held decisions; --all approves every pending one
./demo.sh resolve                # one agent tick now, so decisions are applied
./demo.sh down                   # stop; add --volumes to forget applications and approvals
```

`setup.py` on its own:

```bash
python3 setup.py --dry-run          # print the plan; no network
python3 setup.py                    # provision (re-runnable)
python3 setup.py --skip-lifecycle   # everything except contract + lifecycle
python3 setup.py --residency        # also set the tenant EU residency profile (see below)
python3 setup.py --portal-approver  # ENTERPRISE EDITION ONLY: also create the underwriter as a User Portal user (step 10e)
```

Every step prints `✓ step: id` or `⚠ step: reason`; an unrecoverable problem
prints `✗ step: reason` and stops. Re-runs find everything by name and only
fill gaps. In the API-key walkthrough the keys' plaintext is returned once, so
`.demo.env` is read first and a key it already holds is never overwritten; if a key exists on the
server but `.demo.env` has lost it, a replacement with a dated name is minted
and the script says so.

`verify.py`:

```bash
python3 verify.py                   # full read-back, both proof-of-possession probes and the run-identity scene; exit 1 if an expectation fails
python3 verify.py --no-probes       # the read-back alone (the probes make small calls of their own and one run)
python3 verify.py --brief           # one line per surface, no probes
python3 verify.py --json            # raw payloads
python3 verify.py --open-incident   # open a demo Art 73 incident linked to the latest run
```

The probes run inside the agents' own containers, with their own Workload API
and credentials (the screening agent must be running: `./demo.sh start`):

```bash
docker compose --profile agent exec screening-agent python -m screening_agent.probe   # the DPoP scene
docker compose exec fraud-screener-agent python -m fraud_screener.mtls_probe            # the mutual-TLS scene
```

Each prints one line per check (`--json`: one document), judged from what the
gateway answered (the table in the top-level README), and exits 1 when one is
not met. `verify.py` then reads the level of the runs they opened from the
Control Plane (`workload_pop`), the trust bundle's state, the fraud screener's
`x509:<SPIFFE ID>` credential with its certificate count, and every call of
each agent since its binding was set (`SCREENING_BINDING_SINCE`,
`FRAUD_BINDING_SINCE` in `.demo.env`): none may be admitted below
`workload_pop` (the probes' own refused attempts do not count).

**Run identity** (DESIGN section 5.12). `setup.py` enforces the Demo System's data
scope and sets its run continuity to `required_for_protected` (`PUT
/v1/admin/ai-systems/{id}/run-continuity`): every tool the data scope has a rule for is a
protected action, which must carry the run handle (or a verified delegation chain). The
scope is enforced, not audited, because under `audit` no action is protected and the
scene below would have nothing to refuse; the breach of DESIGN section 5.7 is then
refused rather than only recorded (a scope moved to `audit` in the console is moved back
on the next setup run). `verify.py` reads the run continuity back, then runs the scene
in the agents' containers:

```bash
docker compose --profile agent exec screening-agent python -m screening_agent.run_probe   # one run across a token refresh; a protected action without a handle
```

The screening agent's probe opens a run with `POST /v1/runs`, makes a step, refreshes
its workload token (a fresh JWT-SVID, a new DPoP token), makes a second step with the
latest handle and ends the run by its handle; then calls a protected action without a
handle (`428 RUN_CONTEXT_REQUIRED`). `verify.py` pipes that run's handle to
`fraud_screener.run_probe` on its standard input: the fraud screener presenting it with
its own certificate is refused `403 RUN_PRINCIPAL_MISMATCH`. Last, the run is read back
from the Control Plane: one run, both steps joined by handle, one principal
(`credential_mixed: false`), state `cancelled`. The handle is never printed and never in
the `--json` payloads.

**The delegation.** The Fraud Screener's agent card names the fraud screener's agent
identity as its serving identity (`serving_agent_id`, set by `setup.py` step 9 once the
identity exists): the gateway binds a delegation to the card to that identity and holds
it to the depth it was called at, and under the screening agent's depth limit it refuses
a card that names none (403 `DELEGATION_TARGET_UNBOUND`). `verify.py` checks the card
(`agent_card.serving`) and that the full run's delegation is at depth 1 (`delegation`:
the screener's action inside the A2A call on a verified chain).

**The skill.** `setup.py` step 7 tolerates the answers a re-run gets (409 for a file of a
published version or for publishing it again, 400 for a file already there), so a setup
that passed does not prove the skill is published. The step ends by reading the published
version back with its content manifest (`GET /v1/admin/agent-skills/{id}?include_content=true`):
the manifest must list exactly the script and the resource it uploads, each by the SHA-256
of the file in `brutor-demo-affordability-skill/affordability-check`, and the content hash
must be the manifest's SHA-256; else it stops (`skill.content`). Only then does it record
`SKILL_ID` and `SKILL_CONTENT_HASH` in `.demo.env`. `verify.py` reads the skill again:
status `published` (`skill.status`), the content hash equal to `SKILL_CONTENT_HASH`
(`skill.content_hash`), and a conformance report without a diagnostic
(`GET /v1/admin/agent-skills/{id}/conformance`, `skill.conformance`).

The expectations (DESIGN section 9): at least one run in the window with
three steps (gather, assess, decide), three turns and nine actions,
`chain_integrity` intact or client_asserted, one skill call, one A2A call,
three model calls; health readable; lifecycle `active`; an unexpired
`impact_assessment` on file.

## What setup.py provisions

| Step | Objects |
|---|---|
| 1 | Preflight: Control Plane, gateway, evidence signing key (warns if absent), the three containers; the running gateway's `BRUTOR_OUTBOUND_ALLOW_HOSTS` admits `brutor-demo-spire-server`, the two MCP servers and the fraud screener (read from its container, `docker inspect`; stops, naming the value to set), and its `BRUTOR_GATEWAY_PUBLIC_URL` (the base of every DPoP proof). 1h: whether the Control Plane serves `/v1/admin/runtime-hooks` (200: Enterprise Edition, step 11e runs; 404: Community Edition, it is skipped; anything else stops setup) |
| 2 | Models `gpt-5.2` and `gpt-5.5` found by `model_name`; provider key set; catalog import if missing |
| 3 | Organisation unit `borealis-consumer-finance`: gpt-5.2 bound here; company-wide LLM limits (50 USD/day, 1,000 USD/month, 120 rpm, concurrency 4) and MCP limits (2,000 calls/hour); approval window 24 h (every hold, inherited by both AI Systems) |
| 4 | AI Systems `brutor-demo-system` (agent, high risk, sensitive, autonomous; idle timeout 300 s, delegation depth 2) and `brutor-demo-fraud-screener` (agent, minimal), both with **inherit resources from parent** on |
| 5 | gpt-5.5 bound directly to the demo system (`portal_visible` false); gpt-5.2 is inherited from the org on both systems, and `effective-llm-models` is read back to confirm |
| 6 | MCP servers `brutor-demo-applications` and `brutor-demo-credit-bureau` with default server configs, tools discovered and enabled; the skills server config bound |
| 7 | Skill `affordability-check`: SKILL.md body + sidecar settings, `affordability.py` (sandbox), `policy.md`; validated, published, bound. A re-run's "already there" answer (400/409) passes only if the skill read back holds the file, status or group; any other refusal fails the step |
| 8 | Agent card `brutor-demo-fraud-screener` from the live card (exactly an A2A v1.0 card), its skill's `PII` classification kept beside it in `skill_settings`, signed, bound group-side |
| 9 | Workload identity provider `Borealis SPIRE (demo)` (OIDC with the SPIFFE preset, trust domain `borealis.example`, issuer `https://brutor-demo-spire-oidc:8443`, audience `brutor`, no JWKS URI) and its one trust bundle source, the demo SPIRE Server's bundle endpoint (`POST /v1/admin/idps/{idp_id}/trust-bundle-sources`, kind `https_web`, `https://brutor-demo-spire-server:8444`, the default grace); setup waits until the gateway serves it (`trust-bundle-status` `ok`) and stops with the source's error code otherwise. Identities `brutor-demo-screening-worker` and `brutor-demo-fraud-screener` with their SPIFFE IDs as subjects, the grants in DESIGN 7.1, and their credential bindings, `pop` (DPoP) and `mtls` (X.509-SVID over mutual TLS), which no API key authenticates: no key is minted, the walkthrough's keys bound to the agents are revoked first (`POST /v1/admin/resource-groups/api-keys/{id}/revoke`), and `BRUTOR_API_KEY` / `FRAUD_BRUTOR_API_KEY` in `.demo.env` are empty (the API-key walkthrough, `BRUTOR_DEMO_AUTH=api_key`, binds `any` and mints one key each instead; `copied_key.py` shows the Control Plane refusing a key for a bound agent); the demo system's own identity policy: `workload_pop`, enforced, no personal keys (its other members inherited), so a bearer token is refused at every stage and no key is minted in the system (cleared for the API-key walkthrough) |
| 9b | Composition: the demo system depends on the fraud screener (shared service, critical), with `expected_outcomes` = the screener's three verdicts, read from the screening agent's `outcomes.json` |
| 9c | Declared outcomes: `PUT /v1/admin/ai-systems/{id}/outcomes` with each agent's `outcomes.json` (`screening_agent/outcomes.json`, `fraud_screener/outcomes.json`), only when the stored catalogue differs; a catalogue that cannot be read or written stops the script. The contracts minted in step 14 capture them |
| 9d | Declared tool prices, in EUR: the tenant's EUR rate (`PUT /v1/admin/currency-rates/EUR`), the credit bureau server's per-call `tool_pricing` and the fraud screener card's `task_pricing` (`PATCH`), only when the stored tables differ; the declarations are `tool_prices.py`, which `verify.py` reads back (rate, tables, a run's model + tool cost, Mission Control against the run ledger, FOCUS, advertised `_meta["brutor/price"]`, and the run ceiling probe `screening_agent.price_probe`) |
| 9e | Run policy: the credit bureau server flagged `trusted_fact_source` (`PATCH /v1/admin/mcp-servers/{id}`), the KYC fact extractor (`POST /v1/admin/ai-systems/{id}/fact-extractors`: `verified`, `applicant_id` (sensitive), `checked_at`) and the rule `credit-report-after-kyc` (`POST .../run-policies`) created in `audit`, its hit shown by the screening agent's skip-KYC probe (`screening_agent.run_policy_probe`), then `PUT` in `enforce`; only what differs is written. `verify.py` runs scenes 1-4 (normal, skip KYC, KYC for A and credit for B, invalidated) and asserts `RUN_POLICY_DENIED`, the header, the reason, the run's timeline and its verdict record; `--run-policy-audit` shows the audit mode and the Inbox item. The scenes, commands and expected output: [../docs/run-policies.md](../docs/run-policies.md#the-run-policy-a-credit-report-needs-a-kyc-pass) |
| 10 | Human oversight: reads the approvals pending count (the administrator decides held calls; nothing is created). 10e, `--portal-approver`, Enterprise Edition only: end user `underwriter` ("Anna Berg (Underwriter)"), end-user group `borealis-underwriters`, membership, group bound to the demo system (see below) |
| 11 | Guardrail configs (org baseline: prompt injection + secrets; system: banned words only), argument policy, the systems' own LLM/MCP/skill limits, operating envelope (DESIGN 7.3) |
| 11e | Enterprise Edition only: runtime hooks for the screening agent's own tool `write_file` (the decision letter). Mode `enforce` on the demo system (an operator's `observe` is kept), `write_file` declared (`read_only`, `destructive`, `open_world`, `trusted_fact_source` false: every member the Control Plane returns, so the read-back compares equal), a `host_tool` grant to `brutor-demo-screening-worker`, and two `host_tool_input` argument policies: "Customer letters are written under /letters/ only" (path analyzer: no `..`, absolute, inside `/letters`; deny) and "A decline letter needs an underwriter" (`kind == "decline"` held; `path`, `kind` and `body` required). Each is written only when it differs. The data scope (step 12) then lists `model:write_file` as unscoped: the letter is written in the hook session's own run, which declares no records |
| 11d | The run policy `recommend-on-fresh-screening` (a recommendation consumes the fraud screener's verdict of this version of the application, at most 600 s old), in `audit`; `--enforce-consumption` makes it `enforce` and a re-run keeps the mode. Needs the screener's catalogue to require the record, the as_of and the ruleset |
| 11f | Enterprise Edition only: the customer's ACS manifests `lending-compliance` (Rego, scope all) and `lending-compliance-cedar` (Cedar, scope hooks) attached in enforce, and the PII guardrail config the `pii` annotator is bound to. The Rego catalog's `{name}` keys get this installation's server, skill and card ids (gateway tools are named by canonical action); no gateway impact is acknowledged, so a catalog missing a tool of the AI System stops setup with the tools named |
| 11g | Enterprise Edition, `--require-hooks` only: runtime hooks mode `required` on the demo system (11e) and on the fraud screener |
| 11h | Enterprise Edition only: the .NET letters agent's identity (`brutor-demo-dotnet-letters`, SPIFFE `.../dotnet-letters`), membership of the demo system, and the `write_file` grant |
| 12 | Liveness, response policy, three continuous checks; the run data scope |
| 13 | EU AI Act and GDPR enabled; profiles; four evidence rows with sha256 of the docs; Art 50 notice; asset sync; monthly report |
| 14 | Contract minted by the administrator, approved and promoted by `approver`, a second administrator (found, or created with role Tenant Admin; the minter may not approve: separation of duty, see the repository README); lifecycle proposed to approved to active for the fraud screener, then for the demo system: it is high risk, so in production it requires proof of possession (`workload_pop`), which its agent presents with DPoP; its earlier bearer calls no longer count once the identity is bound to `pop`. A refusal prints every unmet requirement and, per agent, why each form at the required level cannot be presented (a certificate form the installation does not offer names `./docker-start.sh --with-spire --with-mtls`) |
| 15 | `.demo.env` (keys, ids, model names; each agent's credential, `BRUTOR_CREDENTIAL=dpop` and `FRAUD_BRUTOR_CREDENTIAL=mtls`; the gateway's public URL; when each binding was first set; with `--portal-approver` also the underwriter's portal credentials) |

## Runtime hooks (Enterprise Edition)

`./demo.sh hooks-scene` runs `python verify.py --runtime-hooks`: it checks what
step 11e declared, runs `python -m screening_agent.letters scene` in the
screening agent's container (`docker exec -i brutor-demo-screening-agent ...`;
`RUNTIME_HOOKS_SCENE_COMMAND` names another command), approves the decline
letter's hold as the administrator (`POST /v1/admin/approvals/{id}/approve`)
when the scene reports it, and checks:

| Line | Expected |
|---|---|
| `hooks.outside_letters` | `/outbox/APP-HOOKS-SCENE.md`: `deny argument_policy_denied`, no file |
| `hooks.hold`, `hooks.decline_letter` | the decline letter held, approved, then `allow` and written |
| `hooks.run` | `GET /v1/admin/runs/{run}`: source `hooks`; `write_file` host steps that were refused, held and answered |
| `hooks.decisions` | `GET /v1/admin/runtime-hooks/runs/{run}/decisions`: the `argument_policy_denied` deny, the re-evaluated `pre_tool_call`, the `post_tool_call` |

The agent image carries the runtime hooks package only when
`BRUTOR_RUNTIME_HOOKS_WHEEL` names the `brutor-runtime-hooks` wheel (with the
`brutor-agent-auth` wheel beside it): `./demo.sh start` stages both in
`brutor-demo-screening-agent/wheels/` (never committed) and the image installs
the extra `runtime-hooks` from them. `BRUTOR_DEMO_RUNTIME_HOOKS=1` makes the
running agent write every recorded letter through the hooks;
`RUNTIME_HOOKS_APPROVAL_WAIT_SECONDS` (default 300) is how long a held letter
waits for the underwriter. On a Community Edition stack `verify.py
--runtime-hooks` says that runtime hooks are an Enterprise Edition feature and
exits 1; plain `verify.py` reads the runtime hooks settings back only on an
Enterprise Edition stack.

## Governance scenes

| Command | Edition | What it plays and checks |
|---|---|---|
| `./demo.sh consumption-scene` (`verify.py --consumption`) | Community | fresh, stale, changed and forged commits against the consuming run policy, then audit, backtest, propose. Restarts the fraud screener with a 5 s verdict lifetime (`--keep-fraud` when you did) and restores it |
| `./demo.sh required-hooks-scene` (`verify.py --required-hooks`) | Enterprise | a hook-less agent refused; a hooked delegate joined; the same delegate without hooks refused. Needs `setup.py --require-hooks` |
| `./demo.sh acs-scene` (`verify.py --acs`) | Enterprise | five letters and a gateway tool call against the customer's ACS manifests |
| `./demo.sh acs-dotnet-scene` (`verify.py --acs-dotnet`) | Enterprise | the same letters from the .NET agent |

Each scene runs `python -m screening_agent.scenes ...` in the screening agent's
container (`GOVERNANCE_SCENES_COMMAND` names another command; the .NET one is
`DOTNET_SCENE_COMMAND`, the screener restart `FRAUD_SCREENER_COMMAND`, the
administrator's application change `APPLICATION_UPDATE_COMMAND`). Anything a scene
changes outside the agent it restores: the policy's mode, the screener's verdict
lifetime and hooks. `FRAUD_VERDICT_TTL_SECONDS`, `FRAUD_RUNTIME_HOOKS` and
`RUNTIME_HOOKS_REQUIRED` are in `.env.example`. A scene fails with the line that
did not hold; offline, `python -m pytest -q tests` drives every scene against a
fake Control Plane and fake scene processes.

## Who decides a held decision

Held decisions (every decline, every loan over 25,000 EUR) wait for a person.

**Default, every edition: the administrator.** In the Admin Console,
**Mission Control, Approvals**, or from a terminal with `approve.py`, which
signs in as the tenant administrator and calls the same control-plane routes:

```bash
python approve.py                      # list the Demo System's pending holds
python approve.py <id> [<id> ...]      # approve these
python approve.py --reject <id> [...]  # reject these (the agent hands the application to manual review)
python approve.py --all                # approve every pending hold
python approve.py --all --wait 900     # unattended: wait up to 900 s for a hold, then approve
python approve.py --all --note "..."   # the note is recorded with each decision
```

Exit status 0 = recorded (or nothing pending); 1 = a decision was refused
(404 unknown, 409 already decided, 410 expired, 503 the Control Plane could
not reach the gateway and nothing changed) or a call failed; 3 = `--wait` ran
out. The agent applies a decision on its next tick; `./demo.sh resolve` runs
one tick now. Step 10 of `setup.py` creates nothing for this path: it reads
`GET /v1/admin/approvals/pending-count` once and stops if the route is
missing or the administrator lacks `tool_approval:read`. Compliance, Human
Oversight in the Admin Console shows the resulting tiles (requested, decided
by a human, lapsed).

**Enterprise Edition variant: `--portal-approver`.** The Enterprise Edition
has a User Portal, where a member of the system's resource group can decide
(**Inbox, Approvals**, http://localhost:3001). The Community Edition gateway
serves no `/v1/portal/*` and has no end-user sign-in, so this is off by
default and `setup.py --portal-approver` first asks the gateway
(`POST /v1/portal/auth/login` with an empty body): a 404 stops the setup
before anything is created. On an Enterprise gateway step 10e then creates
end user `underwriter` (display name "Anna Berg (Underwriter)",
`underwriter@borealis.example`) through `POST /v1/admin/end-users`, the manual
end-user group `borealis-underwriters`, the membership through
`POST /v1/admin/end-user-groups/{id}/members` (a `member_ids` key on the group
body is silently dropped), and binds the group to the demo system with
`POST /v1/admin/resource-groups/{gid}/end-user-groups`. The portal lists the
requests whose requester group is one of the caller's resource groups, and a
user's groups are direct memberships plus the end-user groups bound to a
resource group. Portal sign-in checks only the password and `is_active`, and
the Inbox tab is always shown, so no model is made portal-visible (the model
bindings' `portal_visible` flag is part of the contract closure; end-user
groups and their bindings are not, which is why this step cannot drift a
minted contract). The password is `PORTAL_UNDERWRITER_PASSWORD` if you set
it, otherwise generated; the credentials are written to `.demo.env` as
`PORTAL_UNDERWRITER_USER` / `PORTAL_UNDERWRITER_PASSWORD`. If the user
already exists her password is left as it is.

## Series helpers

For a recording that needs exactly one run, or more applications to screen:

```bash
./demo.sh run-one                # process the first pending application on the running agent
./demo.sh run-one APP-20260923-0004   # a specific one
./demo.sh generate 5             # add five synthetic applications to the origination mock
./demo.sh requeue APP-20260927-0042   # put a handed-off application back in the queue
./demo.sh requeue --all-skipped       # every application the agent gave up on
```

`run-one` execs `python -m screening_agent --application <id>` inside
`brutor-demo-screening-agent` (the agent container must be up; the default id
is the first row of `applications_list_pending`, fetched with a raw JSON-RPC
call to `http://127.0.0.1:3014/mcp`). `generate N` execs
`python -m applications_mcp.generate --count N` inside
`brutor-demo-applications-mcp`; the next tick, or `run-one`, picks them up.
`requeue` undoes a hand-off: the agent moves an application to the terminal status
`needs_manual_review` after three failures attributable to the application (or when an
underwriter rejects its recommendation). It execs `python -m screening_agent --requeue
...` (or `--requeue-all-skipped`) in the agent container to clear its skip list, then
`python -m applications_mcp.requeue ...` in the applications container to move the
applications back to `received`; the next tick screens them with fresh attempts. Outages
and governance holds never put an application on the skip list (DESIGN.md section 4,
"Failure classes"), so after an incident there is normally nothing to re-queue.

## Inheritance

The estate is one tree: the organisation group carries what every system
under Borealis shares (gpt-5.2, the company-wide budget and rate ceilings,
the baseline guardrails), and both AI Systems have *inherit resources from
parent* switched on. Resources compose additively: a system can use what it
is bound to directly (gpt-5.5 on the demo system) plus what it inherits
(gpt-5.2), and each inheritance is gated by the gateway. Limits and policies
compose restrictively: the demo system's own 15 USD/day cap wins over the
org's 50, never the other way round. Guardrail configs match nearest ancestor
first, so the baseline lives once, on the org, and the system config carries
only what is specific to it.

Note for the gateway: the core caches group bindings for 300 s, so after a
change to a model binding, either wait or restart the gateway (`docker compose restart core` in the
folder of the Brutor package) before the next run.

## Residency

`--residency` sets the tenant profile to `allowed_regions: [eu-west-1,
eu-central-1], block_global: true`. It is off by default because the OpenAI
and Anthropic providers are `global` as shipped; with `block_global` the
gateway refuses every model call. To use it, first point the two models at an
EU-hosted endpoint (an Azure OpenAI deployment in an EU region, or an EU
provider entry) in the Admin Console, then run `setup.py --residency`. The
bureau MCP server is meant to carry region `eu-west-1`; the current admin API
does not accept `region` on server create or update, so `setup.py` tries,
reads it back and warns if it is unset. Set it in the Admin Console if you
turn residency on.

## Why PII detection is off

The customer letter must carry the applicant's name; a PII guardrail on
`chat_output` would either block every letter or redact the one field that
makes it a letter. The guardrail config leaves PII detection off and says so
in its description; bureau reads are instead sealed as evidence so the
sensitive data path is provable rather than filtered.

## Gateway contracts this repo relies on

- Admin API on the Control Plane: login `POST /v1/admin/users/tenant/login`,
  then the `/v1/admin/*` routes named in the step table above. Every one is
  in the Community Edition API (`tests/test_community_approvals.py` checks the
  three scripts against the Control Plane's recorded Community OpenAPI
  document when that repository is checked out next to this one; the document
  read is the one committed there, `BRUTOR_SIBLINGS=worktree` reads its
  working tree and `BRUTOR_CONTROL_OPENAPI` names another file).
  Approvals: `GET /v1/admin/approvals/pending-count`,
  `GET /v1/admin/approvals?status_filter=pending&group_id=...`,
  `GET /v1/admin/approvals/{id}` and
  `POST /v1/admin/approvals/{id}/approve|reject` (body `{"note"}`;
  permissions `tool_approval:read` / `tool_approval:manage`).
  With `--portal-approver` (Enterprise Edition) also
  `POST /v1/admin/end-users`, `POST /v1/admin/end-user-groups`,
  `POST /v1/admin/end-user-groups/{id}/members` and
  `POST /v1/admin/resource-groups/{gid}/end-user-groups` for the underwriter.
  Declared outcomes: `GET` / `PUT /v1/admin/ai-systems/{id}/outcomes` (body
  `{"outcomes": [...]}`, answer `{"ai_system_id", "outcomes"}`) and `expected_outcomes`
  on `POST` / `PATCH /v1/admin/ai-systems/{id}/dependencies`.
- Gateway: `GET /health` and `GET /.well-known/brutor-evidence-keys.json`.
  The agent (not this repo) polls `GET /v1/approvals/{id}/poll` with its API
  key.
- Enterprise Edition only, with `--portal-approver`: `POST
  /v1/portal/auth/login` on the gateway is probed once with an empty body (a
  404 means Community Edition and stops the setup); the underwriter then uses
  the Portal API (`GET /v1/approvals`, `POST /v1/approvals/{id}/approve|reject`).
- The demo containers' `GET /health` and the fraud agent's
  `GET /.well-known/agent-card.json`.
