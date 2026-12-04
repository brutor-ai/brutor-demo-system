"""Declared tool prices of the Demo System (the cost scene).

setup.py declares what the demo's two paid dependencies cost, through the
product's own Control Plane API and in euros (the Borealis books are in euros):

* the tenant's euro exchange rate (`PUT /v1/admin/currency-rates/EUR`);
* the credit bureau MCP server's per-call prices (`tool_pricing`);
* the fraud screener's A2A task price (`task_pricing`).

Every price is charged in US dollars at the rate in effect when it was declared;
a run's cost is its model tokens plus those prices. This module holds what both
scripts agree on: the declarations, the arithmetic the gateway uses (round half
to even, to the micro-dollar) and the judgements verify.py makes. No network, no
I/O: tests/test_tool_prices.py covers it.
"""

from __future__ import annotations

import csv
import io
import itertools
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

CURRENCY = "EUR"
#: US dollars per euro, a decimal string (kept exactly by the Control Plane).
EUR_USD_RATE = "1.08"
RATE_SOURCE = "Demo reference rate for Borealis Consumer Finance, set by setup.py"
PRICE_SOURCE = "Borealis Consumer Finance demo price list, declared by setup.py"

#: Per call, in euros: the credit bureau MCP server's two tools.
BUREAU_TOOL_PRICES: Dict[str, str] = {
    "bureau_get_report": "0.03",
    "bureau_verify_identity": "0.01",
}
#: Per task, in euros: one A2A task created at the fraud screener.
FRAUD_TASK_PRICE = "0.05"

MICRO = Decimal("0.000001")
#: The run ceiling and the tolerance of money comparisons (USD).
TOLERANCE = Decimal("0.0001")


def dec(value: Any) -> Optional[Decimal]:
    """`value` as a Decimal, or None when it is not a number (booleans are not)."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return Decimal(str(value))
    except Exception:  # noqa: BLE001 - InvalidOperation and friends: not a number
        return None


def usd(amount: Any, rate: Any = EUR_USD_RATE) -> Decimal:
    """What the gateway charges for a declared `amount` at `rate`: US dollars,
    round half to even, to the micro-dollar."""
    return (Decimal(str(amount)) * Decimal(str(rate))).quantize(MICRO, rounding=ROUND_HALF_EVEN)


# --------------------------------------------------------------------------- #
# What setup.py sends
# --------------------------------------------------------------------------- #
def price(amount: str) -> float:
    """A declared amount as the JSON number the Control Plane takes for a price: never
    a string, nor a boolean (422 tool_pricing_invalid). The number's shortest decimal
    is the amount as written ("0.03" -> 0.03), which is how the Control Plane reads it."""
    value = float(amount)
    if repr(value) != str(Decimal(amount).normalize()):
        raise ValueError(f"{amount} has no JSON number that reads back as itself")
    return value


def rate_body() -> Dict[str, Any]:
    return {"usd_per_unit": EUR_USD_RATE, "source": RATE_SOURCE}


def mcp_tool_pricing() -> Dict[str, Any]:
    """The bureau server's `tool_pricing` as declared (PATCH /v1/admin/mcp-servers/{id})."""
    return {
        "currency": CURRENCY,
        "tools": {name: {"per_call": price(amount)} for name, amount in BUREAU_TOOL_PRICES.items()},
        "source": PRICE_SOURCE,
    }


def task_pricing(skill_id: str) -> Dict[str, Any]:
    """The fraud screener card's `task_pricing` as declared (PATCH /v1/admin/agent-cards/{id}):
    the one skill the card advertises, and the default for a task naming none."""
    return {
        "currency": CURRENCY,
        "default_per_task": price(FRAUD_TASK_PRICE),
        "skills": {skill_id: {"per_task": price(FRAUD_TASK_PRICE)}},
        "source": PRICE_SOURCE,
    }


def contains(have: Any, want: Any) -> bool:
    """Whether the stored/declared `have` holds everything of `want`: every key of
    a mapping (extra keys, such as an echoed default, are fine), numbers compared
    as decimals ("0.03" equals 0.0300)."""
    if isinstance(want, Mapping):
        return isinstance(have, Mapping) and all(k in have and contains(have[k], v) for k, v in want.items())
    a, b = dec(have), dec(want)
    if a is not None and b is not None:
        return a == b
    return have == want


def rate_in_effect(rates: Any, currency: str = CURRENCY) -> Optional[Decimal]:
    """The rate of `currency` in a GET /v1/admin/currency-rates answer."""
    items = rates.get("rates") if isinstance(rates, Mapping) else None
    for item in items or []:
        if isinstance(item, Mapping) and item.get("currency") == currency:
            return dec(item.get("usd_per_unit"))
    return None


def rate_is_declared(rates: Any) -> bool:
    return rate_in_effect(rates) == Decimal(EUR_USD_RATE)


# --------------------------------------------------------------------------- #
# What verify.py judges
# --------------------------------------------------------------------------- #
def judge_mcp_table(stored: Any) -> Tuple[bool, str]:
    """The bureau server's stored table is the declared one, in euros."""
    if not isinstance(stored, Mapping) or not stored:
        return False, "no price table declared: run setup.py"
    if not contains(stored, mcp_tool_pricing()):
        return False, f"differs from the demo's declaration ({_summary_mcp(stored)}); re-run setup.py"
    return True, _summary_mcp(stored)


def _summary_mcp(stored: Mapping[str, Any]) -> str:
    tools = stored.get("tools") if isinstance(stored.get("tools"), Mapping) else {}
    parts = [f"{name} {entry.get('per_call') if isinstance(entry, Mapping) else '?'}" for name, entry in tools.items()]
    return f"{stored.get('currency')} per call: " + (", ".join(parts) or "none")


def judge_task_table(stored: Any, skill_id: str) -> Tuple[bool, str]:
    if not isinstance(stored, Mapping) or not stored:
        return False, "no task price declared: run setup.py"
    text = f"{stored.get('currency')} {stored.get('default_per_task')} per task"
    if not contains(stored, task_pricing(skill_id)):
        return False, f"differs from the demo's declaration ({text}); re-run setup.py"
    return True, text


def judge_resolve(answer: Any, tool: str) -> Tuple[bool, str]:
    """`POST .../tool-pricing/resolve` for one tools/call: priced at the converted amount."""
    want = usd(BUREAU_TOOL_PRICES[tool])
    if not isinstance(answer, Mapping) or answer.get("unpriced") or "amount" not in answer:
        return False, f"{tool} is unpriced"
    amount = dec(answer.get("amount"))
    cur = answer.get("list_currency")
    good = amount == want and cur == CURRENCY and dec(answer.get("list_amount")) == dec(BUREAU_TOOL_PRICES[tool])
    return good, (f"{tool}: {answer.get('list_amount')} {cur} = {answer.get('amount')} USD"
                  + ("" if good else f" (expected {BUREAU_TOOL_PRICES[tool]} EUR = {want} USD)"))


def judge_advertised(tools: Any, rate: Any = EUR_USD_RATE) -> Tuple[bool, str]:
    """`tools/list` through the gateway: each priced tool advertises
    `_meta["brutor/price"]` with the USD it charges and the euro list price."""
    by_name = {t.get("name"): t for t in tools or [] if isinstance(t, Mapping)}
    problems, seen = [], []
    for name, eur in BUREAU_TOOL_PRICES.items():
        meta = (by_name.get(name) or {}).get("_meta")
        price = meta.get("brutor/price") if isinstance(meta, Mapping) else None
        if not isinstance(price, Mapping):
            problems.append(f"{name}: no _meta[\"brutor/price\"]")
            continue
        listed = price.get("list") if isinstance(price.get("list"), Mapping) else {}
        if dec(price.get("amount")) != usd(eur, rate) or listed.get("currency") != CURRENCY \
                or dec(listed.get("amount")) != dec(eur):
            problems.append(f"{name}: advertises {price.get('amount')} USD / "
                            f"{listed.get('amount')} {listed.get('currency')}, expected {usd(eur, rate)} / {eur} {CURRENCY}")
        else:
            seen.append(f"{name} {eur} {CURRENCY} ({price.get('amount')} USD)")
    return not problems, "; ".join(problems) or ", ".join(seen)


def tool_cost_decomposes(cost: Any, rate: Any = EUR_USD_RATE, limit: int = 12) -> bool:
    """Whether `cost` is a sum of declared per-call prices (each at most `limit` times)."""
    total = dec(cost)
    if total is None:
        return False
    prices = [usd(p, rate) for p in BUREAU_TOOL_PRICES.values()] + [usd(FRAUD_TASK_PRICE, rate)]
    for counts in itertools.product(range(limit + 1), repeat=len(prices)):
        if abs(sum((c * p for c, p in zip(counts, prices)), Decimal(0)) - total) <= Decimal("0.000002"):
            return True
    return False


def judge_run_cost(detail: Any) -> Tuple[bool, str]:
    """A run read back: its cost is the model tokens plus the declared prices."""
    d = detail if isinstance(detail, Mapping) else {}
    total, model, tool = dec(d.get("total_cost_usd")), dec(d.get("model_cost_usd")), dec(d.get("tool_cost_usd"))
    if total is None or model is None or tool is None:
        return False, "the run carries no model/tool cost split (total_cost_usd, model_cost_usd, tool_cost_usd)"
    unpriced = d.get("unpriced_tool_call_count") or 0
    seen = f"total {total} USD = model {model} + tools {tool} ({unpriced} unpriced call(s))"
    problems = []
    if abs(total - (model + tool)) > Decimal("0.000002"):
        problems.append("total is not model + tools")
    if tool <= 0:
        problems.append("no tool cost: the bureau and the fraud screener are priced, so a full run pays them")
    elif not tool_cost_decomposes(tool):
        problems.append("tool cost is not a sum of the declared prices")
    if model <= 0:
        problems.append("no model cost")
    return not problems, seen + ("" if not problems else "; " + "; ".join(problems))


def ledger_sums(runs: Iterable[Any]) -> Dict[str, Decimal]:
    """The run ledger's model and tool cost over run rows (GET .../runs)."""
    out = {"model": Decimal(0), "tool": Decimal(0)}
    for r in runs:
        if isinstance(r, Mapping):
            out["model"] += dec(r.get("model_cost_usd")) or Decimal(0)
            out["tool"] += dec(r.get("tool_cost_usd")) or Decimal(0)
    return out


def breakdown_split(breakdown: Any) -> Optional[Dict[str, Decimal]]:
    """Mission Control's model/tool split (`by_resource_type`), or None."""
    split = breakdown.get("by_resource_type") if isinstance(breakdown, Mapping) else None
    if not isinstance(split, Mapping) or not isinstance(split.get("model"), Mapping) \
            or not isinstance(split.get("tool"), Mapping):
        return None
    return {"model": dec(split["model"].get("cost")) or Decimal(0), "tool": dec(split["tool"].get("cost")) or Decimal(0)}


def delegated_sums(served_calls: Iterable[Any], run_ids: Iterable[str]) -> Dict[str, Decimal]:
    """The model and tool cost of a delegate's segments in the runs `run_ids`
    (its served calls, GET .../served-calls); a segment of another caller's run is not counted."""
    ids = set(run_ids)
    out = {"model": Decimal(0), "tool": Decimal(0)}
    for c in served_calls:
        if isinstance(c, Mapping) and c.get("run_id") in ids:
            out["model"] += dec(c.get("model_cost_usd")) or Decimal(0)
            out["tool"] += dec(c.get("tool_cost_usd")) or Decimal(0)
    return out


def judge_breakdown(breakdown: Any, runs: Sequence[Any],
                    delegated: Optional[Mapping[str, Decimal]] = None) -> Tuple[bool, str]:
    """Mission Control's cost breakdown equals the run ledger, model and tool side. A
    run's cost is the whole run's, its delegates' calls included; the breakdown of one
    AI System is that system's own calls, so the delegate segments of the ledger's runs
    (`delegated`, from `delegated_sums`) are added to it before the two are compared."""
    split = breakdown_split(breakdown)
    if split is None:
        return False, "the cost breakdown has no by_resource_type split"
    ledger = ledger_sums(runs)
    extra = {k: (delegated or {}).get(k) or Decimal(0) for k in ("model", "tool")}
    off = [k for k in ("model", "tool") if abs(split[k] + extra[k] - ledger[k]) > TOLERANCE]
    seen = (f"model {split['model']:.6f} / tools {split['tool']:.6f} USD in the breakdown"
            + (f" + delegates {extra['model']:.6f} / {extra['tool']:.6f}" if delegated is not None else "")
            + f"; {ledger['model']:.6f} / {ledger['tool']:.6f} in the {len(runs)} run(s) of the ledger")
    return not off, seen + ("" if not off else f"; differs on {', '.join(off)}")


def judge_focus(text: Any, rate: Any = EUR_USD_RATE) -> Tuple[bool, str]:
    """The FOCUS export carries each declared price: its list currency, list unit
    price and the rate it was converted at."""
    if not isinstance(text, str) or not text.strip():
        return False, "the FOCUS export is empty"
    rows = [r for r in csv.DictReader(io.StringIO(text)) if r.get("x_ListCurrency")]
    problems, seen = [], []
    want = [("tool", name, price) for name, price in BUREAU_TOOL_PRICES.items()] + [("a2a_task", None, FRAUD_TASK_PRICE)]
    for kind, name, price in want:
        label = name or "the fraud screener task"
        match = [r for r in rows if r.get("x_PriceKind") == kind and (name is None or r.get("x_ToolName") == name)]
        if not match:
            problems.append(f"{label}: no row with a list price (not called yet, or not priced)")
            continue
        bad = [r for r in match if r["x_ListCurrency"] != CURRENCY or dec(r["x_ListUnitPrice"]) != dec(price)
               or dec(r["x_FxRate"]) != dec(rate)]
        if bad:
            problems.append(f"{label}: {bad[0]['x_ListCurrency']} {bad[0]['x_ListUnitPrice']} at {bad[0]['x_FxRate']}, "
                            f"expected {CURRENCY} {price} at {rate}")
        else:
            seen.append(f"{label} {price} {CURRENCY}")
    return not problems, "; ".join(problems) or ", ".join(seen) + f" at {rate}"


# --------------------------------------------------------------------------- #
# The ceiling scene (the probe inside the screening agent's container)
# --------------------------------------------------------------------------- #
def calls_to_reach(ceiling_usd: Any, tool: str = "bureau_get_report", rate: Any = EUR_USD_RATE,
                   spent_usd: Any = 0) -> int:
    """How many calls of `tool` it takes to pass `ceiling_usd` in a run that has
    already spent `spent_usd` (the call that would pass it is the one the gateway
    refuses: 429, recorded with the subtype run_cap_reached)."""
    per = usd(BUREAU_TOOL_PRICES[tool], rate)
    left = Decimal(str(ceiling_usd)) - Decimal(str(spent_usd))
    return int(left // per) + 1


#: What the price probe's run has spent before its first report: the one KYC check
#: the run policy requires (screening_agent/price_probe.py).
CEILING_RUN_SPENT_BEFORE_REPORTS = usd(BUREAU_TOOL_PRICES["bureau_verify_identity"])


def judge_ceiling(statuses: Sequence[int], refusal: Any, ceiling_usd: Any) -> Tuple[bool, str]:
    """A run that verified the applicant once and then kept calling for the credit
    report until the gateway stopped it: every report before the stop answered 200,
    the stop was 429 with the run's cost ceiling named (`max_cost_per_run_usd`: the
    answer is a message, its record's subtype `run_cap_reached`), and it came at the
    call the ceiling arithmetic predicts (the KYC check counted)."""
    want = calls_to_reach(ceiling_usd, spent_usd=CEILING_RUN_SPENT_BEFORE_REPORTS)
    stop = next((i for i, s in enumerate(statuses) if s != 200), None)
    text = str(refusal)
    problems = []
    if stop is None:
        problems.append(f"{len(statuses)} calls and no refusal: the ceiling did not stop the run")
    else:
        if statuses[stop] != 429:
            problems.append(f"stopped with HTTP {statuses[stop]}, expected 429")
        if "max_cost_per_run_usd" not in text:
            problems.append("the refusal does not name the run's cost ceiling (max_cost_per_run_usd)")
        if stop + 1 != want:
            problems.append(f"stopped at call {stop + 1}, the ceiling arithmetic says call {want}")
        if len(statuses) != stop + 1:
            problems.append("calls continued after the refusal")
    seen = f"{stop} call(s) answered, then HTTP {statuses[stop] if stop is not None else '-'}" if stop is not None \
        else f"{len(statuses)} call(s) answered"
    return not problems, seen + ("" if not problems else "; " + "; ".join(problems))


def judge_ceiling_names_price(refusal: Any) -> Tuple[bool, str]:
    """The refusal names the price that would have passed the ceiling."""
    text = str(refusal)
    price = str(usd(BUREAU_TOOL_PRICES["bureau_get_report"]))
    named = "bureau_get_report" in text or price.rstrip("0") in text
    return named, ("the refusal names the price" if named else "the refusal does not name the price or the tool")


def effective_rate(rates: Any) -> str:
    """The euro rate as a string for the comparisons that need the live rate."""
    value = rate_in_effect(rates)
    return str(value) if value is not None else EUR_USD_RATE


__all__: List[str] = [name for name in dir() if not name.startswith("_")]
