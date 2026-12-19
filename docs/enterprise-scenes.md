# Enterprise Edition scenes

The scenes that need the Enterprise Edition: runtime hooks for the agent's own tool, required runtime hooks, and the customer's ACS manifests (also from .NET). Part of the [Brutor Demo System](../README.md).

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
