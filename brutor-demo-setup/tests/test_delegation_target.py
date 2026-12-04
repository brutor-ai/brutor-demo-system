"""The delegation to the fraud screener (DESIGN.md sections 5.4 and 5.12): the
Fraud Screener's card names the fraud screener's agent identity as its serving
identity (setup.py, step 9), so the gateway can bind a delegation under the
screening agent's depth limit; verify.py checks the card and that a full run's
delegation is at depth 1."""

from __future__ import annotations

import pytest

import setup
import verify
from test_release_identity import FakeCP, provisioner

CARD = "/v1/admin/agent-cards/card-1"


def _prov(cp):
    prov = provisioner(cp)
    prov.ids["fraud_card_id"] = "card-1"
    return prov


def test_an_unbound_card_is_bound_to_the_fraud_screeners_identity(capsys):
    cp = FakeCP({("GET", CARD): {"id": "card-1", "serving_agent_id": None},
                 ("PATCH", CARD): {"id": "card-1", "serving_agent_id": "agent-fraud"}})
    _prov(cp).card_serving_identity("card-1", "agent-fraud")
    # only the binding: no card body, so the signature stays
    assert cp.writes() == [("PATCH", CARD, {"serving_agent_id": "agent-fraud"})]
    assert "(written)" in capsys.readouterr().out


def test_a_bound_card_is_left_alone():
    cp = FakeCP({("GET", CARD): {"id": "card-1", "serving_agent_id": "agent-fraud"}})
    _prov(cp).card_serving_identity("card-1", "agent-fraud")
    assert cp.writes() == []


def test_a_card_bound_to_another_identity_is_rebound():
    cp = FakeCP({("GET", CARD): {"id": "card-1", "serving_agent_id": "agent-other"},
                 ("PATCH", CARD): {"id": "card-1", "serving_agent_id": "agent-fraud"}})
    _prov(cp).card_serving_identity("card-1", "agent-fraud")
    assert cp.writes() == [("PATCH", CARD, {"serving_agent_id": "agent-fraud"})]


@pytest.mark.parametrize("answer", [
    None,  # the route refused (422 serving_agent_invalid)
    {"id": "card-1", "serving_agent_id": None},  # a Control Plane that drops the field
])
def test_a_binding_that_did_not_take_stops_setup(answer):
    cp = FakeCP({("GET", CARD): {"id": "card-1"}, ("PATCH", CARD): answer})
    with pytest.raises(setup.StepError, match="serving identity"):
        _prov(cp).card_serving_identity("card-1", "agent-fraud")


def test_the_binding_follows_the_identity_and_comes_before_its_grants_are_used():
    import inspect

    source = inspect.getsource(setup.Provisioner.identities_and_keys)
    assert source.index('self.ids["fraud_agent_id"] = fid') < source.index("self.card_serving_identity(card_id, fid)")
    run = inspect.getsource(setup.Provisioner.run)
    assert run.index("self.agent_card()") < run.index("self.identities_and_keys()")


# --------------------------------------------------------------------------- #
# verify.py
# --------------------------------------------------------------------------- #
class _Rep:
    def __init__(self):
        self.lines = []

    def line(self, label, text, good=None):
        self.lines.append((label, text, good))


def _verify_cp(served):
    return FakeCP({
        ("GET", "/v1/admin/agent-cards"): {"cards": [{"id": "card-1", "name": setup.FRAUD_CARD_NAME}]},
        ("GET", CARD): {"id": "card-1", "name": setup.FRAUD_CARD_NAME, "serving_agent_id": served},
        ("GET", "/v1/admin/agent-identities"): {"agents": [{"id": "agent-fraud", "name": setup.FRAUD_IDENTITY}]},
    })


@pytest.mark.parametrize("served, good", [("agent-fraud", True), (None, False), ("agent-other", False)])
def test_verify_reads_the_cards_serving_identity(served, good):
    rep = _Rep()
    verify.check_card_serving(_verify_cp(served), rep)
    [(label, text, met)] = rep.lines
    assert label == "agent_card.serving" and met is good
    assert ("expected" in text) is (not good)


def _action(number, kind=None, entered_by=None, depth=0, continuity="handle"):
    return {"number": number, "target_kind": kind, "entered_by": entered_by, "delegation_depth": depth,
            "trace_continuity": continuity}


ACTIONS = [_action("1", "mcp"), _action("5", "model"), _action("6", "a2a"),
           _action("6a", "model", entered_by="6", depth=1, continuity="verified"), _action("7", "model")]


def test_a_delegation_at_depth_one_on_a_verified_chain_is_met():
    met, seen = verify.judge_delegation({"max_delegation_depth": 1}, {"actions": ACTIONS})
    assert met and "at depth 1 (verified)" in seen


@pytest.mark.parametrize("row, actions, why", [
    ({"max_delegation_depth": 2}, ACTIONS, "deepest delegation 2"),
    ({"max_delegation_depth": 1}, ACTIONS[:3] + ACTIONS[4:], "0 action(s)"),  # the screener never ran inside
    ({"max_delegation_depth": 1}, ACTIONS[:3] + [_action("6a", "model", "6", 2, "verified")], "depth 2"),
    ({"max_delegation_depth": 1}, ACTIONS[:3] + [_action("6a", "model", "6", 1, "minted")], "minted"),
    ({"max_delegation_depth": 1}, [a for a in ACTIONS if a["target_kind"] != "a2a"], "0 A2A call(s)"),
])
def test_anything_else_is_not_met(row, actions, why):
    met, seen = verify.judge_delegation(row, {"actions": actions})
    assert not met and why in seen


def test_verify_judges_the_delegation_of_the_full_run_and_the_card():
    import inspect

    main = inspect.getsource(verify.main)
    assert "judge_delegation(r, d)" in main and "check_card_serving(cp, rep)" in main
