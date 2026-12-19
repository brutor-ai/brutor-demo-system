# Brutor Demo System

A governed AI agent that pre-screens consumer loan applications for a
fictional EU lender, **Borealis Consumer Finance AB** (Stockholm), running
through the Brutor Agent Control gateway. It shows what AI system assurance
looks like on a real, running, high-risk agent.

- **Quick start:** one command, `./demo.sh up`, once Brutor Agent Control is
  running ([below](#quick-start)).
- **Deep dives:** one page per concept ([below](#deep-dives)).

## What this is

Every ten minutes the screening agent picks up pending loan applications and
screens each one in a run of eight steps: it loads the application, verifies
the applicant's identity, reads a credit report, runs an affordability check,
classifies the risk with one model, asks a second agent for a fraud screening,
decides with another model, and records a recommendation with a customer
letter. A decline, or a loan over 25,000 EUR, is held until an underwriter
approves it.

None of that is special. What the demo shows is everything around it. Every
call goes through the gateway, which:

- knows which agent is calling from its workload identity, with proof of
  possession and no API key;
- allows only what the agent was granted;
- holds decisions for a person;
- checks each run against run policies, guardrails, limits and an operating
  envelope;
- counts each run's cost, model tokens plus declared tool prices;
- records each run's declared outcome and seals the evidence.

The agent itself contains no governance code. Both AI Systems reach the
`active` lifecycle stage under the EU AI Act obligations for creditworthiness
evaluation of natural persons (Annex III point 5(b)).

It uses one skill, two MCP servers, two OpenAI models and a delegated second
agent over A2A. Everything is synthetic: no real person, lender or bureau is
involved. See [what the demo does not claim](#what-the-demo-does-not-claim).
The design is in [DESIGN.md](DESIGN.md).

### Architecture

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

### Components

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

## Quick start

### What you need

- **Brutor Agent Control** 0.11.34 or later, Community or Enterprise Edition,
  started with its SPIRE and the gateway's mutual-TLS listener. Download the
  Community Edition package from https://trial.brutor.ai/community/
  (**Download Community Edition**).
- **Docker** with Compose v2.
- **Python 3.11** or later, for the setup scripts.
- **An OpenAI API key.** One screening run makes three model calls.
- **Free ports:** 3014, 3015, 9200, 9201 and 9208 for the demo, and 3002, 5050
  and 8100 for Brutor Agent Control.

### Start it

1. **Start Brutor Agent Control.** In the unzipped package folder:

   ```bash
   ./docker-start.sh --with-spire --with-mtls
   ```

2. **Let the gateway reach the demo.** In that folder's `.env`, set the
   following, then run `./docker-start.sh --with-spire --with-mtls` again:

   ```bash
   BRUTOR_OUTBOUND_ALLOW_HOSTS=witness,brutor-demo-spire-server,brutor-demo-applications-mcp,brutor-demo-credit-bureau-mcp,brutor-demo-fraud-screener-agent
   ```

3. **Clone the demo and bring it up:**

   ```bash
   git clone https://github.com/brutor-ai/brutor-demo-system.git
   cd brutor-demo-system/brutor-demo-setup
   cp .env.example .env          # set OPENAI_API_KEY, and BRUTOR_ENV_FILE to the package's .env
   python3 -m venv .venv && source .venv/bin/activate
   python -m pip install -r requirements.txt
   ./demo.sh up
   ```

`demo.sh up` starts the demo's SPIRE, builds and starts the MCP servers and the
fraud screener, provisions everything with `setup.py`, and starts the screening
agent. Its first tick runs at once, on three applications that are already
waiting.

`setup.py` signs in as the package's administrator, with the password it reads
from `BRUTOR_ENV_FILE`. It also needs a second administrator, `approver`,
because the person who mints an AI System's contract may not approve it: it
creates one unless it exists.

When the SPIRE and mutual-TLS listener, the allow-list or the password is
missing, the scripts stop and say what to set.
[Setup in detail](docs/setup-in-detail.md) explains each requirement.

### Then

```bash
./demo.sh status              # container health and a short verify.py
./demo.sh logs screening-agent
./demo.sh approve             # list the held decisions; --all approves them
./demo.sh generate 5          # add five synthetic applications
python verify.py              # the full read-back: exits 0 when every expectation is met
```

Open the Admin Console at http://localhost:3002 and sign in as `admin`.
**AI Estate → AI Systems → Brutor Demo System → Runs** shows one run per
application, and **Mission Control → Approvals** shows the held decisions.
[What to look at in the Admin Console](docs/admin-console-tour.md) goes
further.

[docs/getting-started-guide.md](docs/getting-started-guide.md) walks through
the whole path with the output of a real run.

## Deep dives

| Page | What it explains |
|---|---|
| [Getting started guide](docs/getting-started-guide.md) | From a fresh Community Edition package to an approved decision, step by step, with real output |
| [Setup in detail](docs/setup-in-detail.md) | Which Brutor Agent Control, the SDK, the outbound allow-list, the installation CA, the administrator's password, the two administrators |
| [What to look at in the Admin Console](docs/admin-console-tour.md) | Where the demo shows up once it has run |
| [Workload identity, with proof of possession](docs/workload-identity.md) | SPIRE, DPoP and mutual TLS, the two trust domains, why no API key can stand in, the probes |
| [Runs, steps and failures](docs/runs.md) | The run handle and run continuity, the eight steps, human oversight within a run, failure classes |
| [Declared outcomes](docs/declared-outcomes.md) | How each run ends with a declared outcome; the fraud screener's signed outcome basis |
| [Run policies](docs/run-policies.md) | A credit report needs a KYC pass; a recommendation needs a fresh screening of the same application |
| [Declared tool prices](docs/tool-prices.md) | Prices in euros on the bureau and the fraud screener; a run's cost is tokens plus tools |
| [Approving a held decision](docs/human-oversight.md) | The approval window, deciding in the Admin Console, from a terminal, or in the User Portal |
| [Governance configuration](docs/governance.md) | Every grant, policy, guardrail, limit and envelope setup declares; opt-in EU residency |
| [EU AI Act mapping](docs/eu-ai-act.md) | Article by article: what the demo does and where to see it |
| [Enterprise Edition scenes](docs/enterprise-scenes.md) | Runtime hooks, required runtime hooks, the customer's ACS manifests, the .NET client |
| [Tests, verification and release status](docs/testing-and-release.md) | Tests without a stack, what `verify.py` checks, how the demo relates to a release |
| [DESIGN.md](DESIGN.md) | The full design |

Each component has its own README, linked from the [Components](#components)
table.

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
