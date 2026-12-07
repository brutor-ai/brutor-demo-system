"""The cost scene: declared tool prices (tool_prices.py), their provisioning
(setup.py step 9d) and the read-back (verify.py)."""

import json
import csv
import io
from decimal import Decimal

import pytest

import setup
import tool_prices as tp
import verify
from test_release_identity import FakeCP, StrictCP, provisioner


# --------------------------------------------------------------------------- #
# The declarations and the arithmetic
# --------------------------------------------------------------------------- #
def test_prices_are_declared_in_euros_for_the_two_bureau_tools_and_the_fraud_task():
    t = tp.mcp_tool_pricing()
    assert t["currency"] == "EUR" and set(t["tools"]) == {"bureau_get_report", "bureau_verify_identity"}
    assert tp.task_pricing("screening.fraud_sanctions")["skills"] == {"screening.fraud_sanctions": {"per_task": 0.05}}
    assert tp.rate_body()["usd_per_unit"] == "1.08"


def _numbers(value):
    if isinstance(value, dict):
        for k, v in value.items():
            if k != "currency" and k != "source":
                yield from _numbers(v)
    else:
        yield value


def test_every_declared_price_is_a_json_number():
    """The Control Plane takes a price only as a JSON number (a price table's rule:
    not a boolean, not a string; 422 tool_pricing_invalid otherwise). The rate alone is
    an exact decimal string."""
    for table in (tp.mcp_tool_pricing(), tp.task_pricing("screening.fraud_sanctions")):
        prices = list(_numbers(table))
        assert prices and all(isinstance(p, (int, float)) and not isinstance(p, bool) for p in prices), prices
        assert json.loads(json.dumps(table)) == table
    assert tp.mcp_tool_pricing()["tools"]["bureau_get_report"] == {"per_call": 0.03}
    assert isinstance(tp.rate_body()["usd_per_unit"], str)


def test_usd_rounds_half_even_to_the_micro_dollar():
    assert tp.usd("0.03") == Decimal("0.032400")
    assert tp.usd("0.000001", "0.5") == Decimal("0.000000")  # half to even
    assert tp.usd("0.000003", "0.5") == Decimal("0.000002")


def test_a_run_of_the_demo_stays_under_the_envelope_ceilings():
    one_run = sum(tp.usd(p) for p in [*tp.BUREAU_TOOL_PRICES.values(), tp.FRAUD_TASK_PRICE])
    assert one_run == Decimal("0.097200")
    assert one_run + Decimal("0.03") < Decimal(str(setup.ENVELOPE["max_avg_cost_per_completed_task_usd"]))
    assert one_run < Decimal(str(setup.ENVELOPE["max_cost_per_run_usd"]))


def test_contains_ignores_echoed_defaults_and_compares_numbers_as_decimals():
    have = {"currency": "EUR", "tools": {"bureau_get_report": {"per_call": 0.0300, "charge_on": "dispatch"}}, "x": 1}
    assert tp.contains(have, {"currency": "EUR", "tools": {"bureau_get_report": {"per_call": "0.03"}}})
    assert not tp.contains(have, {"currency": "USD"})
    assert not tp.contains(have, {"tools": {"bureau_get_report": {"per_call": "0.04"}}})
    assert not tp.contains({}, {"currency": "EUR"})


# --------------------------------------------------------------------------- #
# setup.py provisions them, idempotently
# --------------------------------------------------------------------------- #
def _cp(state):
    """A Control Plane holding the rate, the bureau table and the card's task pricing."""
    def put_rate(body):
        state["rate"] = body["usd_per_unit"]
        return {"rate": {"currency": "EUR", "usd_per_unit": body["usd_per_unit"]}}

    def patch_mcp(body):
        state["mcp"] = body["tool_pricing"]
        return {"message": "Server updated successfully", "server": {"tool_pricing": state["mcp"]}}

    def patch_card(body):
        state["card"] = body["task_pricing"]
        return {"task_pricing": state["card"]}

    return StrictCP({
        ("GET", "/v1/admin/currency-rates"): lambda b: {"rates": [{"currency": "EUR", "usd_per_unit": state["rate"]}]
                                                       if state.get("rate") else []},
        ("PUT", "/v1/admin/currency-rates/EUR"): put_rate,
        ("GET", "/v1/admin/mcp-servers/mcp-bureau"): lambda b: {"server": {"tool_pricing": state.get("mcp")}},
        ("PATCH", "/v1/admin/mcp-servers/mcp-bureau"): patch_mcp,
        ("GET", "/v1/admin/agent-cards/card-1"): lambda b: {"task_pricing": state.get("card")},
        ("PATCH", "/v1/admin/agent-cards/card-1"): patch_card,
    })


def _prov(cp):
    prov = provisioner(cp)
    prov.ids.update({"bureau_mcp_server_id": "mcp-bureau", "fraud_card_id": "card-1"})
    return prov


def test_setup_sets_the_rate_before_any_price_and_declares_both_tables():
    state = {}
    cp = _cp(state)
    _prov(cp).tool_prices()
    order = [(m, p) for m, p, _ in cp.writes()]
    assert order == [("PUT", "/v1/admin/currency-rates/EUR"), ("PATCH", "/v1/admin/mcp-servers/mcp-bureau"),
                     ("PATCH", "/v1/admin/agent-cards/card-1")]
    assert state["mcp"] == tp.mcp_tool_pricing() and state["card"] == tp.task_pricing(setup.FRAUD_CAPABILITY)


def test_a_rerun_writes_nothing():
    state = {"rate": "1.080000", "mcp": tp.mcp_tool_pricing(), "card": tp.task_pricing(setup.FRAUD_CAPABILITY)}
    cp = _cp(state)
    _prov(cp).tool_prices()
    assert cp.writes() == []


def test_a_drifted_price_is_put_back_and_a_changed_rate_is_set_again():
    state = {"rate": "1.20", "mcp": {**tp.mcp_tool_pricing(), "tools": {"bureau_get_report": {"per_call": "9"}}},
             "card": tp.task_pricing(setup.FRAUD_CAPABILITY)}
    cp = _cp(state)
    _prov(cp).tool_prices()
    assert [(m, p) for m, p, _ in cp.writes()] == [("PUT", "/v1/admin/currency-rates/EUR"),
                                                   ("PATCH", "/v1/admin/mcp-servers/mcp-bureau")]


def test_setup_fails_loudly_when_the_control_plane_does_not_keep_a_table():
    cp = _cp({})
    cp.routes[("PATCH", "/v1/admin/mcp-servers/mcp-bureau")] = lambda b: {"server": {"tool_pricing": None}}
    with pytest.raises(setup.StepError):
        _prov(cp).tool_prices()


def test_the_step_runs_before_the_contract_is_minted():
    import inspect
    body = inspect.getsource(setup.Provisioner.run if hasattr(setup.Provisioner, "run") else setup)
    assert body.index("self.tool_prices()") < body.index("self.contract_and_gate()")


# --------------------------------------------------------------------------- #
# verify.py judgements
# --------------------------------------------------------------------------- #
def test_tables_judged():
    assert tp.judge_mcp_table(tp.mcp_tool_pricing())[0]
    assert not tp.judge_mcp_table(None)[0]
    bad = tp.mcp_tool_pricing()
    bad["currency"] = "USD"
    assert not tp.judge_mcp_table(bad)[0]
    assert tp.judge_task_table(tp.task_pricing("s"), "s")[0]
    assert not tp.judge_task_table(tp.task_pricing("other"), "s")[0]


def _meta(amount, eur, cur="EUR"):
    return {"brutor/price": {"amount": amount, "currency": "USD",
                             "list": {"currency": cur, "amount": eur, "usd_per_unit": "1.08"}}}


def test_advertised_prices():
    tools = [{"name": "bureau_get_report", "_meta": _meta("0.0324", "0.03")},
             {"name": "bureau_verify_identity", "_meta": _meta("0.0108", "0.01")}]
    assert tp.judge_advertised(tools)[0]
    assert not tp.judge_advertised(tools[:1])[0]
    tools[1]["_meta"] = _meta("0.01", "0.01", "USD")
    assert not tp.judge_advertised(tools)[0]
    assert not tp.judge_advertised(None)[0]


def test_resolve_preview():
    ok = {"priced": 32400, "amount": "0.032400", "charge_on": "dispatch", "list_currency": "EUR",
          "list_amount": "0.03", "usd_per_unit": "1.08"}
    assert tp.judge_resolve(ok, "bureau_get_report")[0]
    assert not tp.judge_resolve({"unpriced": True}, "bureau_get_report")[0]
    assert not tp.judge_resolve({**ok, "amount": "0.03"}, "bureau_get_report")[0]


RUN = {"total_cost_usd": 0.1272, "model_cost_usd": 0.03, "tool_cost_usd": 0.0972, "unpriced_tool_call_count": 3}


def test_run_cost_is_model_plus_declared_prices():
    assert tp.judge_run_cost(RUN)[0]
    assert not tp.judge_run_cost({**RUN, "total_cost_usd": 0.5})[0]          # does not add up
    assert not tp.judge_run_cost({**RUN, "tool_cost_usd": 0, "total_cost_usd": 0.03})[0]  # tools not charged
    assert not tp.judge_run_cost({**RUN, "tool_cost_usd": 0.05, "total_cost_usd": 0.08})[0]  # not a price sum
    assert not tp.judge_run_cost({**RUN, "model_cost_usd": 0, "total_cost_usd": 0.0972})[0]
    assert not tp.judge_run_cost({"total_cost_usd": 1})[0]                    # no split


def test_breakdown_equals_the_run_ledger():
    runs = [{"model_cost_usd": 0.03, "tool_cost_usd": 0.0972}, {"model_cost_usd": 0.02, "tool_cost_usd": 0.0324}]
    good = {"by_resource_type": {"model": {"cost": 0.05}, "tool": {"cost": 0.1296}}}
    assert tp.judge_breakdown(good, runs)[0]
    assert not tp.judge_breakdown({"by_resource_type": {"model": {"cost": 0.05}, "tool": {"cost": 0.2}}}, runs)[0]
    assert not tp.judge_breakdown({}, runs)[0]


def test_a_run_counts_its_delegates_spend_and_the_breakdown_counts_each_systems_own():
    """A run's cost covers the whole run, its delegates' model calls included; the
    breakdown of one AI System counts that system's own calls. The two agree once the
    delegate segments of the ledger's runs are added to the caller's breakdown."""
    runs = [{"id": "r1", "model_cost_usd": 0.0307, "tool_cost_usd": 0.1512},
            {"id": "r2", "model_cost_usd": 0.0207, "tool_cost_usd": 0.0540}]
    own = {"by_resource_type": {"model": {"cost": 0.0500}, "tool": {"cost": 0.2052}}}
    served = [{"run_id": "r1", "model_cost_usd": 0.0007, "tool_cost_usd": 0.0},
              {"run_id": "r2", "model_cost_usd": 0.0007, "tool_cost_usd": 0.0},
              {"run_id": "another-callers-run", "model_cost_usd": 0.9, "tool_cost_usd": 0.9}]
    delegated = tp.delegated_sums(served, {"r1", "r2"})
    assert delegated == {"model": tp.dec("0.0014"), "tool": tp.dec("0")}
    good, text = tp.judge_breakdown(own, runs, delegated)
    assert good, text
    assert "delegates" in text
    assert not tp.judge_breakdown(own, runs)[0]
    assert not tp.judge_breakdown(own, runs, {"model": tp.dec("0.0024"), "tool": tp.dec("0")})[0]


def _focus(rows):
    cols = ["x_ToolName", "x_PriceKind", "x_ListCurrency", "x_ListUnitPrice", "x_FxRate"]
    out = io.StringIO()
    w = csv.DictWriter(out, cols)
    w.writeheader()
    w.writerows(rows)
    return out.getvalue()


FOCUS_ROWS = [
    {"x_ToolName": "bureau_get_report", "x_PriceKind": "tool", "x_ListCurrency": "EUR", "x_ListUnitPrice": "0.03", "x_FxRate": "1.080000"},
    {"x_ToolName": "bureau_verify_identity", "x_PriceKind": "tool", "x_ListCurrency": "EUR", "x_ListUnitPrice": "0.0100", "x_FxRate": "1.08"},
    {"x_ToolName": "screening.fraud_sanctions", "x_PriceKind": "a2a_task", "x_ListCurrency": "EUR", "x_ListUnitPrice": "0.05", "x_FxRate": "1.08"},
]


def test_focus_export_carries_the_list_prices():
    assert tp.judge_focus(_focus(FOCUS_ROWS))[0]
    assert not tp.judge_focus(_focus(FOCUS_ROWS[:2]))[0]
    assert not tp.judge_focus("")[0]
    wrong = [dict(FOCUS_ROWS[0], x_ListCurrency="USD")] + FOCUS_ROWS[1:]
    assert not tp.judge_focus(_focus(wrong))[0]


#: What the gateway answers (429) to the call that would take the run past its cost
#: ceiling: a message only; `run_cap_reached` is the subtype of the call's record.
CEILING_REFUSAL = {"error": {"message": "Refused: this run has spent $0.496800 of its $0.500000 cost ceiling "
                                        "(max_cost_per_run_usd), and this tool call is priced at $0.032400"}}


def test_a_refusal_by_another_limit_is_not_the_run_ceiling():
    budget = {"error": {"message": "Refused: the group 'brutor-demo-system' has spent $9.990000 of its "
                                   "$10.000000 daily budget (daily_budget), and this tool call is priced at $0.032400"}}
    good, text = tp.judge_ceiling([200] * 15 + [429], budget, 0.50)
    assert not good and "max_cost_per_run_usd" in text
    assert tp.judge_ceiling([200] * 15 + [429], CEILING_REFUSAL, 0.50)[0]


def test_the_ceiling_counts_the_kyc_check_the_run_made_first():
    """The price probe verifies the applicant once before its reports (the run policy
    requires a KYC pass), so the run has spent that price before the first report."""
    kyc = tp.usd(tp.BUREAU_TOOL_PRICES["bureau_verify_identity"])
    assert tp.calls_to_reach(0.10) == 4                 # 3 x 0.0324 = 0.0972 stays under 0.10
    assert tp.calls_to_reach(0.10, spent_usd=kyc) == 3  # 0.0108 + 2 x 0.0324 = 0.0756; the 3rd passes
    refusal = CEILING_REFUSAL
    assert tp.judge_ceiling([200, 200, 429], refusal, 0.10)[0]
    assert not tp.judge_ceiling([200, 200, 200, 429], refusal, 0.10)[0]


def test_ceiling_arithmetic_and_judgement():
    n = tp.calls_to_reach(0.50)
    assert n == 16  # 15 x 0.0324 = 0.486 stays under, the 16th would pass 0.50
    refusal = CEILING_REFUSAL
    assert tp.judge_ceiling([200] * (n - 1) + [429], refusal, 0.50)[0]
    assert not tp.judge_ceiling([200] * n, None, 0.50)[0]                      # never stopped
    assert not tp.judge_ceiling([200] * 3 + [429], refusal, 0.50)[0]           # stopped early
    assert not tp.judge_ceiling([200] * (n - 1) + [403], refusal, 0.50)[0]     # wrong status
    assert not tp.judge_ceiling([200] * (n - 1) + [429, 200], refusal, 0.50)[0]
    assert tp.judge_ceiling_names_price(refusal)[0]
    assert not tp.judge_ceiling_names_price({"error": {"message": "Refused: this run has spent its cost ceiling"}})[0]


# --------------------------------------------------------------------------- #
# verify.py reads it all back
# --------------------------------------------------------------------------- #
class Rep:
    def __init__(self):
        self.lines = []
        self.payloads = {}

    def line(self, label, text, good=None):
        self.lines.append((label, good))

    def detail(self, text):
        pass


def _verify_cp(state):
    runs = [{"id": "r1", "step_count": verify.EXPECT_STEPS, "model_cost_usd": 0.03, "tool_cost_usd": 0.0972, "total_cost_usd": 0.1272}]
    breakdown = {"by_resource_type": {"model": {"cost": 0.03}, "tool": {"cost": 0.0972}}}
    cp = FakeCP({
        ("GET", "/v1/admin/currency-rates"): {"rates": [{"currency": "EUR", "usd_per_unit": "1.080000"}]},
        ("GET", "/v1/admin/mcp-servers/mcp-bureau"): {"server": {"tool_pricing": state["mcp"]}},
        ("GET", "/v1/admin/agent-cards/card-1"): {"task_pricing": state["card"]},
        # The Control Plane's request: exactly {kind, item} (and an optional table); anything else is 422.
        ("POST", "/v1/admin/mcp-servers/mcp-bureau/tool-pricing/resolve"): lambda b: {
            "priced": 1, "amount": str(tp.usd(tp.BUREAU_TOOL_PRICES[b["item"]])), "list_currency": "EUR",
            "list_amount": tp.BUREAU_TOOL_PRICES[b["item"]]} if set(b) == {"kind", "item"} and b["kind"] == "tool" else None,
        ("GET", "/v1/admin/ai-systems/rg/runs"): {"runs": runs},
        ("GET", "/v1/admin/runs/r1"): dict(RUN, tool_cost_usd=0.0972, model_cost_usd=0.03),
        ("GET", "/v1/admin/runs/r1/trajectory"): {"steps": [{"step_id": s} for s in ("gather", "assess", "decide")], "turns": [{"tools": sorted(verify.SCREENING_GATHER_TOOLS)}]},
        ("GET", "/v1/admin/metrics/cost/breakdown"): breakdown,
        ("GET", "/v1/admin/ai-systems/rg-fraud/served-calls"): {"calls": [], "total": 0},
    })
    return cp


def test_verify_adds_the_delegate_segments_of_the_ledgers_runs():
    state = {"mcp": tp.mcp_tool_pricing(), "card": tp.task_pricing(setup.FRAUD_CAPABILITY)}
    cp = _verify_cp(state)
    runs = [{"id": "r1", "step_count": verify.EXPECT_STEPS, "model_cost_usd": 0.0314, "tool_cost_usd": 0.0972,
             "total_cost_usd": 0.1286, "via_system_ids": ["rg-fraud"]}]
    cp.routes[("GET", "/v1/admin/ai-systems/rg/runs")] = {"runs": runs}
    cp.routes[("GET", "/v1/admin/ai-systems/rg-fraud/served-calls")] = {
        "calls": [{"run_id": "r1", "model_cost_usd": 0.0014, "tool_cost_usd": 0.0}], "total": 1}
    rep = Rep()
    verify.check_tool_prices(cp, rep, "rg", "mcp-bureau", "card-1", runs_limit=50)
    assert dict(rep.lines)["prices.breakdown"] is True
    # More served calls than one page holds: not compared, never guessed.
    cp.routes[("GET", "/v1/admin/ai-systems/rg-fraud/served-calls")] = {
        "calls": [{"run_id": "r1", "model_cost_usd": 0.0014, "tool_cost_usd": 0.0}], "total": 900}
    rep = Rep()
    verify.check_tool_prices(cp, rep, "rg", "mcp-bureau", "card-1", runs_limit=50)
    assert dict(rep.lines)["prices.breakdown"] is None


def test_verify_reads_the_scene_back_green_and_red():
    state = {"mcp": tp.mcp_tool_pricing(), "card": tp.task_pricing(setup.FRAUD_CAPABILITY)}
    rep = Rep()
    verify.check_tool_prices(_verify_cp(state), rep, "rg", "mcp-bureau", "card-1", runs_limit=50)
    labels = dict(rep.lines)
    assert labels["prices.rate"] and labels["prices.bureau"] and labels["prices.fraud"]
    assert labels["prices.run_cost"] and labels["prices.breakdown"]
    assert labels["prices.resolve.bureau_get_report"] and labels["prices.resolve.bureau_verify_identity"]
    state["mcp"] = None
    rep = Rep()
    verify.check_tool_prices(_verify_cp(state), rep, "rg", "mcp-bureau", "card-1", runs_limit=50)
    assert dict(rep.lines)["prices.bureau"] is False


def test_the_breakdown_reads_a_day_of_runs_in_one_page():
    """The Demo System makes about 360 screening runs a day, plus verify.py's own: the
    ledger is read with the largest page the Control Plane serves (500), not 50, so the
    breakdown is compared on a normal day instead of being skipped."""
    state = {"mcp": tp.mcp_tool_pricing(), "card": tp.task_pricing(setup.FRAUD_CAPABILITY)}
    cp = _verify_cp(state)
    asked = []
    plain_get = cp.get

    def get(path, params=None, tolerate=()):
        asked.append((path, dict(params or {})))
        return plain_get(path, params=params, tolerate=tolerate)
    cp.get = get
    verify.check_tool_prices(cp, Rep(), "rg", "mcp-bureau", "card-1")
    limits = [p.get("limit") for path, p in asked if path == "/v1/admin/ai-systems/rg/runs"]
    assert limits == [verify.RUNS_PAGE_MAX] and verify.RUNS_PAGE_MAX == 500
