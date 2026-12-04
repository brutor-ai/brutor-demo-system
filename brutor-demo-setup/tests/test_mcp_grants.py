"""MCP servers are denied by default: the demo system reaches only the servers
bound to it. setup.py binds each one explicitly (the Agent Skills server too,
and stops when it cannot), and verify.py reads the grants back."""

import pytest

import setup
import verify
from test_release_identity import FakeCP, provisioner

GRANTS = f"/v1/admin/resource-groups/rg-demo/effective-server-configs"
BIND = "/v1/admin/resource-groups/rg-demo/server-configs"


def _config(server_id, name, enabled=True):
    return {"id": f"sc-{server_id}", "name": f"{name}-config", "enabled": enabled,
            "mcp_server": {"id": server_id, "name": name}}


ALL = [_config("ms-apps", setup.APPLICATIONS_MCP_NAME), _config("ms-bureau", setup.BUREAU_MCP_NAME),
       _config(setup.SKILLS_SERVER_ID, "Agent Skills")]


def _report():
    return verify.Report(brief=True)


def test_every_server_of_the_demo_system_granted_holds():
    rep = _report()
    verify.check_mcp_grants(FakeCP({("GET", GRANTS): {"effective_configs": ALL}}), rep, "rg-demo")
    assert rep.failures == []


@pytest.mark.parametrize("dropped", range(len(ALL)))
def test_a_server_not_granted_fails(dropped):
    rep = _report()
    configs = [c for i, c in enumerate(ALL) if i != dropped]
    verify.check_mcp_grants(FakeCP({("GET", GRANTS): {"effective_configs": configs}}), rep, "rg-demo")
    assert len(rep.failures) == 1 and "missing" in rep.failures[0]


def test_a_disabled_grant_is_no_grant():
    rep = _report()
    configs = ALL[:2] + [_config(setup.SKILLS_SERVER_ID, "Agent Skills", enabled=False)]
    verify.check_mcp_grants(FakeCP({("GET", GRANTS): {"effective_configs": configs}}), rep, "rg-demo")
    assert rep.failures and "skills" in rep.failures[0]


def test_unreadable_grants_fail():
    rep = _report()
    verify.check_mcp_grants(FakeCP({}), rep, "rg-demo")
    assert rep.failures and "not readable" in rep.failures[0]


def test_setup_binds_the_skills_server_to_the_demo_system():
    cp = FakeCP({("POST", BIND): {}})
    prov = provisioner(cp)
    prov.bind_skills_server("rg-demo")
    assert cp.writes() == [("POST", BIND, {"server_config_id": setup.SKILLS_CONFIG_ID})]
    assert prov.ids["skills_mcp_server_id"] == setup.SKILLS_SERVER_ID


def test_setup_stops_when_the_skills_server_config_is_missing():
    with pytest.raises(setup.StepError, match="mcp.skills"):
        provisioner(FakeCP({})).bind_skills_server("rg-demo")


# -- an mcp_tool grant and an mcp_input policy name their server --------------

IDS = {"applications_mcp_server_id": "ms-apps", "bureau_mcp_server_id": "ms-bureau",
       "skills_mcp_server_id": setup.SKILLS_SERVER_ID}


def test_each_screening_grant_names_the_server_that_offers_the_tool():
    grants = setup.screening_mcp_grants(IDS)
    targets = [t for (action, t, effect, _) in grants]
    assert all(action == "mcp_tool" and effect == "allow" for (action, _, effect, _) in grants)
    assert "ms-apps/applications_set_recommendation" in targets
    assert "ms-bureau/bureau_get_report" in targets
    assert f"{setup.SKILLS_SERVER_ID}/skills__run_script" in targets
    # Never a bare tool name, which the Control Plane refuses (and which
    # would reach a tool of the same name on any server).
    assert all(t.count("/") == 1 and not t.startswith(("/", "*")) for t in targets)
    assert len(targets) == len(set(targets)) == 10


def test_the_ungranted_system_tools_stay_ungranted():
    targets = {t.split("/", 1)[1] for (_, t, _, _) in setup.screening_mcp_grants(IDS)}
    assert "skills__read_resource" not in targets and "skills__render_template" not in targets


def test_the_oversight_policy_names_the_applications_server():
    import inspect

    src = inspect.getsource(setup.Provisioner._argument_policy)
    assert 'mcp_target(self.ids["applications_mcp_server_id"], "applications_set_recommendation")' in src
