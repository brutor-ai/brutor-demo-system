# Runs, steps and failures

What one run of the screening agent is: the run handle, the eight steps, human oversight within a run, and how failures are classified. Part of the [Brutor Demo System](../README.md).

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

The details: [DESIGN.md section 5.12](../DESIGN.md) and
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
