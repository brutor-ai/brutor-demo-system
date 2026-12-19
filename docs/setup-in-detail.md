# Setup in detail

Everything the quick start leaves out: which Brutor Agent Control, the SDK, the outbound allow-list, ports, the installation CA, the administrator's password, the two administrators, and the virtual environment. Part of the [Brutor Demo System](../README.md).

Prerequisites: **Brutor Agent Control Community Edition (or Enterprise)**
running (Control Plane :5050, Core Gateway :8100, docker network
`brutor-network`), started with SPIRE and the gateway's mutual-TLS listener
(`./docker-start.sh --with-spire --with-mtls`), Docker with Compose v2, Python 3.11+,
an OpenAI key.
[docs/getting-started-guide.md](getting-started-guide.md) walks through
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
([sdk-wheels/README.md](../brutor-demo-setup/sdk-wheels/README.md)).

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
Console or with `./demo.sh approve` (see [below](human-oversight.md#approving-a-held-decision)).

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
