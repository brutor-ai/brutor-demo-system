"""Run data scope provisioning (setup.py step 12, DESIGN.md section 5.7)."""

import copy

import setup
from tests.test_release_identity import FakeCP, provisioner

PATH = "/v1/admin/ai-systems/rg-demo/data-scope"
IDS = {"applications_mcp_server_id": "mcp-apps", "bureau_mcp_server_id": "mcp-bureau"}
#: What the demo writes on the installation IDS names (Community).
WANT = setup.data_scope_for(False, IDS)


def _prov(cp):
    prov = provisioner(cp)
    prov.ids.update(IDS)
    return prov


def _stored(**overrides):
    row = copy.deepcopy(WANT)
    row.update({"ai_system_id": "rg-demo", "version": 3, "updated_at": "2026-11-09T08:00:00Z", "warnings": []})
    row.update(overrides)
    return row


def test_a_system_without_a_scope_gets_the_demo_scope():
    cp = FakeCP({("PUT", PATH): _stored(version=1)})
    _prov(cp).data_scope()
    assert cp.writes() == [("PUT", PATH, WANT)]


def test_an_unchanged_scope_is_not_written_again():
    # The scope is in the contract closure: a re-run must not drift it.
    stored = _stored()
    stored["rules"] = list(reversed(stored["rules"]))  # order is not a difference
    cp = FakeCP({("GET", PATH): stored})
    _prov(cp).data_scope()
    assert cp.writes() == []


def test_the_scope_is_enforced():
    # Enforced, every tool with a rule is a protected action: the run identity
    # scene (a protected action without a run handle is refused) needs one.
    assert setup.DATA_SCOPE["mode"] == "enforce"


def test_a_scope_moved_to_audit_is_moved_back_to_enforce(capsys):
    cp = FakeCP({("GET", PATH): _stored(mode="audit"), ("PUT", PATH): _stored()})
    _prov(cp).data_scope()
    assert cp.writes() == [("PUT", PATH, WANT)]
    assert "moved to enforce" in capsys.readouterr().out


def test_a_drifted_rule_set_is_converged():
    cp = FakeCP({("GET", PATH): _stored(rules=WANT["rules"][:2]), ("PUT", PATH): _stored()})
    _prov(cp).data_scope()
    ((method, path, body),) = cp.writes()
    assert (method, path) == ("PUT", PATH)
    assert body == WANT


def test_a_scope_naming_tools_without_their_server_is_rewritten():
    # A scope keyed by the tool's name alone (as before) judged every server's
    # tool of that name; the Control Plane no longer takes one.
    bare = _stored(rules=[dict(r, tool=r["tool"].split("/", 1)[-1]) for r in WANT["rules"]])
    cp = FakeCP({("GET", PATH): bare, ("PUT", PATH): _stored()})
    _prov(cp).data_scope()
    assert cp.writes() == [("PUT", PATH, WANT)]


def test_the_rules_cover_every_tool_that_names_a_record_each_on_its_server():
    rules = {(r["tool"], r["argument"], r["key"]) for r in WANT["rules"]}
    assert rules == {
        ("mcp-apps/applications_get", "application_id", "application"),
        ("mcp-apps/applications_set_recommendation", "application_id", "application"),
        ("mcp-apps/applications_add_note", "application_id", "application"),
        ("mcp-apps/applications_hand_off", "application_id", "application"),
        ("mcp-bureau/bureau_verify_identity", "applicant_id", "applicant"),
        ("mcp-bureau/bureau_get_report", "applicant_id", "applicant"),
        (f"a2a:{setup.FRAUD_CARD_NAME}", "applicant_id", "applicant"),
    }
    assert set(WANT["unscoped_tools"]) == {"mcp-apps/applications_list_pending", "mcp-apps/applications_stats"}
    assert setup.DATA_SCOPE_RULE_COUNT == len(WANT["rules"])
    # Every MCP name is <server id>/<tool>: no bare tool name.
    for name in [r["tool"] for r in WANT["rules"]] + WANT["unscoped_tools"]:
        assert name.startswith("a2a:") or name.count("/") == 1, name
