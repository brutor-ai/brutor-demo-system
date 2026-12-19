# Run policies

Two run policies: a credit report needs a KYC pass in the same run, and a recommendation may rely only on a fresh screening of the same application. Part of the [Brutor Demo System](../README.md).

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
