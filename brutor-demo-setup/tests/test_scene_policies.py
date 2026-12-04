"""What setup.py declares for the governance scenes: the run policy that consumes the
screening (step 11d), the customer's ACS manifests (11f), the required hooks mode
(11g). Against a fake Control Plane; nothing here needs a stack."""

import copy
import hashlib
import json
from pathlib import Path

import pytest

import scene_policies as sp
import setup
from test_runtime_hooks import FakeCP

GID, FID, EDGE = "rg-demo", "rg-fraud", "dep-1"
#: sha256 over the relative paths and bytes of acs/lending-compliance/ (the customer manifests as supplied)
PINNED = "e3ef901bd417f2e456bead013583b9cfeead7260337e4af081ba57c2d319ada7"
POLICIES = f"/v1/admin/ai-systems/{GID}/run-policies"
ATTACH = f"{setup.RUNTIME_HOOKS_PREFIX}/ai-systems/{GID}/acs-attachments"


def provisioner(cp, **attrs):
    prov = setup.Provisioner.__new__(setup.Provisioner)
    prov.cp = prov.raw = cp
    prov.ids = {"demo_group_id": GID, "fraud_group_id": FID}
    prov.env = {}
    for key, value in attrs.items():
        setattr(prov, key, value)
    return prov


def edge_route():
    return {("GET", f"/v1/admin/ai-systems/{GID}/dependencies"):
            {"dependencies": [{"id": EDGE, "depends_on_system_id": FID}]}}


# --------------------------------------------------------------------------- #
# The consuming run policy
# --------------------------------------------------------------------------- #
def test_the_policy_names_the_recommendation_and_the_screeners_outcome():
    policy = sp.consumption_policy(setup.APPLICATIONS_MCP_NAME, EDGE)
    assert policy["kind"] == "consumes" and policy["mode"] == "audit" and policy["effect"] == "deny"
    assert policy["applies_to"] == {"action": "mcp:brutor-demo-applications/applications_set_recommendation"}
    assert policy["outcome"] == {"dependency": EDGE, "id": "screening_completed"}
    assert policy["match"]["record"] == {"kind": "application", "action_arg": "/application_id",
                                         "version_arg": "/application_version"}
    assert policy["match"]["ruleset"] == ["fc-rules@2026.11.*"] and policy["max_age_seconds"] == 600


def test_the_outcome_is_one_the_screener_declares():
    outcomes = json.loads((Path(setup.SYSTEM_ROOT) / setup.FRAUD_DIST / "fraud_screener" / "outcomes.json").read_text())
    assert sp.FRAUD_OUTCOME in {o["id"] for o in outcomes["outcomes"]}
    assert sp.FRAUD_OUTCOME in setup.expected_delegate_outcomes(setup.SCREENING_DIST, setup.FRAUD_DIST) or any(
        o.startswith(sp.FRAUD_OUTCOME + ".") for o in setup.expected_delegate_outcomes(setup.SCREENING_DIST,
                                                                                      setup.FRAUD_DIST))


def test_the_recommendation_tool_is_one_the_applications_server_has():
    source = (Path(setup.SYSTEM_ROOT) / "brutor-demo-applications-mcp" / "src" / "applications_mcp" / "server.py")
    assert f"def {sp.RECOMMENDATION_TOOL}(" in source.read_text()


def test_a_bad_mode_is_refused():
    with pytest.raises(ValueError):
        sp.consumption_policy("s", EDGE, "warn")


def test_first_setup_creates_the_policy_in_audit():
    created = []
    cp = FakeCP({**edge_route(), ("GET", POLICIES): {"policies": []},
                 ("POST", POLICIES): lambda body: created.append(body) or (201, body)})
    provisioner(cp).consumption_setup()
    assert [b["mode"] for b in created] == ["audit"] and created[0]["outcome"]["dependency"] == EDGE


def test_enforce_consumption_creates_it_enforced():
    created = []
    cp = FakeCP({**edge_route(), ("GET", POLICIES): {"policies": []},
                 ("POST", POLICIES): lambda body: created.append(body) or (201, body)})
    provisioner(cp, enforce_consumption=True).consumption_setup()
    assert created[0]["mode"] == "enforce"


def test_a_rerun_keeps_an_enforced_policy_enforced_and_writes_nothing():
    stored = dict(sp.consumption_policy(setup.APPLICATIONS_MCP_NAME, EDGE, "enforce"), version=3, hits_7d={})
    cp = FakeCP({**edge_route(), ("GET", POLICIES): {"policies": [stored]}})
    provisioner(cp).consumption_setup()
    assert cp.writes() == []


def test_a_rerun_converges_a_changed_policy_but_keeps_its_mode():
    stored = dict(sp.consumption_policy(setup.APPLICATIONS_MCP_NAME, EDGE, "enforce"), max_age_seconds=60)
    puts = []
    cp = FakeCP({**edge_route(), ("GET", POLICIES): {"policies": [stored]},
                 ("PUT", f"{POLICIES}/{sp.CONSUMPTION_POLICY_ID}"): lambda body: puts.append(body) or (200, body)})
    provisioner(cp).consumption_setup()
    assert puts[0]["mode"] == "enforce" and puts[0]["max_age_seconds"] == 600


def test_the_flag_moves_an_audited_policy_to_enforce():
    stored = sp.consumption_policy(setup.APPLICATIONS_MCP_NAME, EDGE, "audit")
    puts = []
    cp = FakeCP({**edge_route(), ("GET", POLICIES): {"policies": [stored]},
                 ("PUT", f"{POLICIES}/{sp.CONSUMPTION_POLICY_ID}"): lambda body: puts.append(body) or (200, body)})
    provisioner(cp, enforce_consumption=True).consumption_setup()
    assert puts[0]["mode"] == "enforce"


def test_a_refused_policy_stops_setup_with_the_reason():
    cp = FakeCP({**edge_route(), ("GET", POLICIES): {"policies": []},
                 ("POST", POLICIES): (422, {"detail": {"code": "basis_not_required:record"}})})
    with pytest.raises(setup.StepError, match="basis_not_required:record"):
        provisioner(cp).consumption_setup()


def test_no_dependency_edge_is_a_clear_error():
    cp = FakeCP({("GET", f"/v1/admin/ai-systems/{GID}/dependencies"): {"dependencies": []}})
    with pytest.raises(setup.StepError, match="no dependency"):
        provisioner(cp).consumption_setup()


# --------------------------------------------------------------------------- #
# The customer's ACS manifests
# --------------------------------------------------------------------------- #
def test_the_two_attachments_are_the_manifests_byte_for_byte():
    rego, cedar = sp.acs_attachment_bodies("gc-1")
    assert (rego["name"], rego["position"], rego["scope"]) == ("lending-compliance", 0, "all")
    assert (cedar["name"], cedar["position"], cedar["scope"]) == ("lending-compliance-cedar", 1, "hooks")
    assert rego["manifest_yaml"] == (Path(sp.ACS_DIR) / "manifest.yaml").read_text()
    assert rego["rego_bundles"]["letters_rego"]["modules"]["letters.rego"] == \
        (Path(sp.ACS_DIR) / "policy" / "letters.rego").read_text()
    assert rego["annotator_bindings"] == {"pii": {"guardrail_config_id": "gc-1", "detectors": ["pii"],
                                                  "input": "target"}}
    assert "rego_bundles" not in cedar and cedar["mode"] == "enforce"


def test_the_cedar_manifest_carries_its_policy_file_verbatim():
    """The manifest holds the policy inline; the separate file is that text."""
    manifest = (Path(sp.ACS_DIR) / "manifest-cedar.yaml").read_text()
    policy = (Path(sp.ACS_DIR) / "policy" / "letters.cedar").read_text()
    inline = "".join("      " + line if line.strip() else line for line in policy.splitlines(True))
    assert inline in manifest


def test_the_gateway_tools_the_manifest_judges_are_the_demos():
    manifest = (Path(sp.ACS_DIR) / "manifest.yaml").read_text()
    assert f"mcp:{setup.APPLICATIONS_MCP_NAME}/{sp.ACS_GATEWAY_TOOL}" in manifest
    assert f"a2a:{setup.FRAUD_CARD_NAME}" in manifest
    assert sp.PII_ANNOTATOR + ":" in manifest


def test_the_attachment_files_are_pinned():
    """A change to the customer manifests is a decision: it moves these hashes."""
    digest = hashlib.sha256()
    for path in sorted(Path(sp.ACS_DIR).rglob("*")):
        if path.is_file():
            digest.update(path.relative_to(sp.ACS_DIR).as_posix().encode() + path.read_bytes())
    assert digest.hexdigest() == PINNED


SURFACES = f"{setup.RUNTIME_HOOKS_PREFIX}/ai-systems/{GID}/guardrail-surfaces"


def test_setup_creates_the_guardrails_then_both_attachments():
    posts, puts = [], []
    cp = FakeCP({("GET", "/v1/admin/guardrails/configs"): {"configs": []},
                 ("POST", "/v1/admin/guardrails/configs"): lambda b: posts.append(("config", b)) or (201, {"config": {"id": "gc-9"}}),
                 ("GET", f"{setup.RUNTIME_HOOKS_PREFIX}/ai-systems/{GID}"): {"guardrail_surfaces": {
                     "host_input": [], "host_output": [], "host_tool_output": ["secrets"]}},
                 ("PUT", SURFACES): lambda b: puts.append(b) or (200, b),
                 ("GET", ATTACH): {"attachments": []},
                 ("POST", ATTACH): lambda b: posts.append(("attachment", b)) or (201, {"attachment": {"id": "at"}})})
    provisioner(cp).customer_acs_setup()
    assert [k for k, _ in posts] == ["config", "config", "attachment", "attachment"]
    config = posts[0][1]
    assert config["builtin"]["pii_enabled"] is True and not any(config["surfaces"].values()) and config["group_ids"] == []
    output = posts[1][1]
    assert output["name"] == sp.OUTPUT_GUARDRAIL_NAME and output["group_ids"] == [GID]
    assert output["builtin"]["pii_action"] == "redact" and output["builtin"]["pii_surfaces"] == []
    assert not any(output["surfaces"].values())
    # the host surface is named through the runtime hooks route, keeping the other checks
    assert puts == [{"host_input": [], "host_output": ["pii"], "host_tool_output": ["secrets"]}]
    assert posts[2][1]["annotator_bindings"]["pii"]["guardrail_config_id"] == "gc-9"


def test_output_surfaces_keeps_what_is_there_and_adds_pii_once():
    assert sp.output_surfaces({"host_output": ["pii"], "host_input": ["jailbreak"]}) == {
        "host_input": ["jailbreak"], "host_output": ["pii"], "host_tool_output": []}
    assert sp.output_surfaces({})["host_output"] == ["pii"]


def test_a_rerun_puts_each_attachment_by_id():
    puts = []
    cp = FakeCP({("GET", "/v1/admin/guardrails/configs"): {"configs": [
                     {"id": "gc-9", "name": sp.PII_GUARDRAIL_NAME}, {"id": "gc-10", "name": sp.OUTPUT_GUARDRAIL_NAME}]},
                 ("GET", f"{setup.RUNTIME_HOOKS_PREFIX}/ai-systems/{GID}"): {"guardrail_surfaces": {}},
                 ("PUT", SURFACES): (200, {}),
                 ("GET", ATTACH): {"attachments": [{"id": "a1", "name": "lending-compliance"},
                                                   {"id": "a2", "name": "lending-compliance-cedar"}]},
                 ("PUT", f"{ATTACH}/a1"): lambda b: puts.append("a1") or (200, {}),
                 ("PUT", f"{ATTACH}/a2"): lambda b: puts.append("a2") or (200, {})})
    provisioner(cp).customer_acs_setup()
    assert puts == ["a1", "a2"] and not [c for c in cp.writes() if c[0] == "POST"]


def test_a_refused_manifest_names_what_was_refused():
    cp = FakeCP({("GET", "/v1/admin/guardrails/configs"): {"configs": [{"id": "g", "name": sp.PII_GUARDRAIL_NAME},
                                                                       {"id": "g2", "name": sp.OUTPUT_GUARDRAIL_NAME}]},
                 ("GET", f"{setup.RUNTIME_HOOKS_PREFIX}/ai-systems/{GID}"): {"guardrail_surfaces": {}},
                 ("PUT", SURFACES): (200, {}),
                 ("GET", ATTACH): {"attachments": []},
                 ("POST", ATTACH): (422, {"detail": {"code": "acs_manifest_refused", "findings": [{"code": "x"}]}})})
    with pytest.raises(setup.StepError, match="acs_manifest_refused"):
        provisioner(cp).customer_acs_setup()


# --------------------------------------------------------------------------- #
# --require-hooks
# --------------------------------------------------------------------------- #
FRAUD_SETTINGS = f"{setup.RUNTIME_HOOKS_PREFIX}/ai-systems/{FID}"


def test_the_fraud_screener_goes_required():
    puts = []
    cp = FakeCP({("GET", FRAUD_SETTINGS): {"mode": "observe", "declared_host_tools": []},
                 ("PUT", FRAUD_SETTINGS): lambda b: puts.append(b) or (200, b)})
    provisioner(cp).fraud_hooks_setup()
    assert puts[0]["mode"] == "required"


def test_a_required_fraud_screener_is_left_alone():
    cp = FakeCP({("GET", FRAUD_SETTINGS): {"mode": "required"}})
    provisioner(cp).fraud_hooks_setup()
    assert cp.writes() == []


def test_required_is_a_mode_a_rerun_keeps():
    assert "required" in setup.RUNTIME_HOOKS_MODES_KEPT



# --------------------------------------------------------------------------- #
# The .NET letters agent
# --------------------------------------------------------------------------- #
def test_the_dotnet_agents_release_is_read_from_its_project_file():
    declared = setup.implementation_declaration(setup.DOTNET_DIST)
    assert declared == {"implementation_name": "brutor-demo-dotnet-letters", "approved_versions": ["0.1.0"],
                        "require_release": True}


def test_a_project_file_that_names_another_assembly_is_refused(tmp_path, monkeypatch):
    (tmp_path / "x").mkdir()
    (tmp_path / "x" / "X.csproj").write_text("<Project><PropertyGroup><AssemblyName>other</AssemblyName>"
                                             "<Version>1.0.0</Version></PropertyGroup></Project>")
    monkeypatch.setattr(setup, "SYSTEM_ROOT", str(tmp_path))
    with pytest.raises(ValueError, match="AssemblyName"):
        setup.component_version("x")


def test_the_dotnet_agent_gets_an_identity_a_membership_and_the_host_tool():
    posts = []
    aid = "agent-dotnet"
    grants = f"{setup.RUNTIME_HOOKS_PREFIX}/agents/{aid}/grants"
    cp = FakeCP({
        ("GET", "/v1/admin/agent-identities"): {"agents": [{"id": aid, "name": setup.DOTNET_IDENTITY}]},
        ("GET", f"/v1/admin/agent-identities/{aid}"): {"id": aid, "idp_server_id": "idp-1",
                                                       "idp_subject": setup.DOTNET_SPIFFE_ID,
                                                       **setup.implementation_declaration(setup.DOTNET_DIST)},
        ("POST", f"/v1/admin/agent-identities/{aid}/memberships"): (201, {}),
        ("GET", f"/v1/admin/agent-identities/{aid}/grants"): {"grants": []},
        ("GET", grants): {"grants": []},
        ("POST", grants): lambda body: posts.append(body) or (201, body),
    })
    prov = provisioner(cp)
    prov.ids["workload_idp_id"] = "idp-1"
    prov.dotnet_agent_setup()
    assert posts == [{"action_type": "host_tool", "target": "write_file", "effect": "allow"}]
    assert prov.ids["dotnet_agent_id"] == aid


def test_the_dotnet_project_is_the_scene_the_python_agent_plays():
    root = Path(setup.SYSTEM_ROOT) / setup.DOTNET_DIST
    program = (root / "Program.cs").read_text()
    for label in ("decline_without_reason", "promissory_letter", "outside_letters", "letter_with_phone_number",
                  "compliant_letter"):
        assert f'"{label}"' in program
    assert "Tools = [Tool]" in program and 'Tool = "write_file"' in program
    assert "--uid 10103" in (root / "Dockerfile").read_text()
