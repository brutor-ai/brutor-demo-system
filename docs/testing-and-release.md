# Tests, verification and release status

How the demo is tested without a stack, how `verify.py` verifies it against one, and how it relates to the Brutor Agent Control release. Part of the [Brutor Demo System](../README.md).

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
[Quick start](../README.md#quick-start)). The Enterprise Edition of the same release runs it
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
[Workload identity](workload-identity.md#workload-identity-with-proof-of-possession)) and as the
Control Plane recorded them; the
contract not drifted;
an unexpired impact assessment on file; the agents' declared releases and
outcomes as setup wrote them. Without a stack, `brutor-demo-setup/tests`
checks every route the scripts call against the Control Plane's Community API
description when the Control Plane source is checked out beside this
repository.
