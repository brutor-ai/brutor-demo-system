"""Run continuity of the Demo System (setup.py step 12, DESIGN.md section 5.12):
declared through PUT /v1/admin/ai-systems/{id}/run-continuity, written only
when it differs (it is in the contract closure), and reported as the gateway
enforces it."""

import pytest

import setup
from tests.test_release_identity import FakeCP, provisioner

PATH = "/v1/admin/ai-systems/rg-demo/run-continuity"
#: The gateway names an MCP protected action by its server and tool.
PROTECTED = [{"action": t, "source": "data_scope"} for t in (
    "mcp-apps/applications_get", "mcp-apps/applications_set_recommendation", "mcp-apps/applications_add_note",
    "mcp-apps/applications_hand_off", "mcp-bureau/bureau_verify_identity", "mcp-bureau/bureau_get_report",
    f"a2a:{setup.FRAUD_CARD_NAME}")]


def _answer(stored, effective="required_for_protected", kind="setting", protected=PROTECTED):
    return {"ai_system_id": "rg-demo", "run_continuity": stored, "effective": effective,
            "effective_source": {"kind": kind, "group_id": "rg-demo"}, "protected_actions": protected,
            "principal_ceilings": {}, "config_drifted": False}


def test_the_demo_system_requires_the_handle_for_its_protected_actions():
    assert setup.RUN_CONTINUITY == "required_for_protected"


def test_an_optional_system_is_set(capsys):
    cp = FakeCP({("GET", PATH): _answer("optional", effective="optional", kind="production_default"),
                 ("PUT", PATH): _answer("required_for_protected")})
    provisioner(cp).run_continuity()
    assert cp.writes() == [("PUT", PATH, {"run_continuity": "required_for_protected"})]
    out = capsys.readouterr().out
    assert "required_for_protected (written)" in out and "7 protected action(s)" in out


def test_an_unchanged_value_is_not_written_again():
    # The value is in the contract closure: a re-run must not drift it.
    cp = FakeCP({("GET", PATH): _answer("required_for_protected")})
    provisioner(cp).run_continuity()
    assert cp.writes() == []


def test_a_stricter_value_an_operator_set_is_brought_back_to_the_demos():
    cp = FakeCP({("GET", PATH): _answer("required", effective="required"), ("PUT", PATH): _answer("required_for_protected")})
    provisioner(cp).run_continuity()
    assert cp.writes() == [("PUT", PATH, {"run_continuity": "required_for_protected"})]


def test_a_gateway_that_does_not_enforce_it_stops_setup():
    cp = FakeCP({("GET", PATH): _answer("optional", effective="optional"), ("PUT", PATH): _answer("optional", effective="optional")})
    with pytest.raises(setup.StepError, match="enforces 'optional'"):
        provisioner(cp).run_continuity()


def test_no_protected_action_is_warned(capsys):
    cp = FakeCP({("GET", PATH): _answer("required_for_protected", protected=[])})
    provisioner(cp).run_continuity()
    assert "no protected action" in capsys.readouterr().out


def test_continuity_is_declared_after_the_scope_and_before_the_contract():
    """The contract closure carries both: they are set before setup mints it."""
    import inspect

    assurance = inspect.getsource(setup.Provisioner.assurance)
    assert assurance.index("self.data_scope()") < assurance.index("self.run_continuity()")
    run = inspect.getsource(setup.Provisioner.run)
    assert run.index("self.assurance()") < run.index("self.contract_and_gate()")
