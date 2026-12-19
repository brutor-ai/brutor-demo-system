# Governance configuration

Every control setup declares: grants, argument policy, resource-group tree, guardrails, limits, envelope, response policy, checks, liveness; and the opt-in EU residency. Part of the [Brutor Demo System](../README.md).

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

## EU residency

Off by default. The OpenAI and Anthropic providers are `global` as shipped,
so enabling `block_global` refuses every model call. To turn it on, point the
two models at an EU-hosted endpoint in the Admin Console first (**AI Estate →
Resources → AI Models → Configuration**, the model's **⋮** → **Edit** → **API**), then run
`setup.py --residency` (or set `EU_STRICT_RESIDENCY=1` in `.env`). Details in
[brutor-demo-setup/README.md](../brutor-demo-setup/README.md#residency).
