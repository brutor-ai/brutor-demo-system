# Declared tool prices (the cost scene)

How the paid dependencies declare their prices in euros, and how a run's cost becomes model tokens plus tool prices. Part of the [Brutor Demo System](../README.md).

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
