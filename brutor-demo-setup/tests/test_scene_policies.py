"""What setup.py declares for the governance scenes: the run policy that consumes the
screening (step 11d), the customer's ACS manifests (11f), the required hooks mode
(11g). Against a fake Control Plane; nothing here needs a stack."""

import copy
import hashlib
import json
import re
from pathlib import Path

import pytest

import scene_policies as sp
import setup
from test_runtime_hooks import FakeCP

GID, FID, EDGE = "rg-demo", "rg-fraud", "dep-1"
#: sha256 over the relative paths and bytes of acs/lending-compliance/ (the customer manifests as supplied)
PINNED = "f70ec2906e9b07868bf2db26d384b1e31cba5163d337f9197d0fa00aadf01e7b"
POLICIES = f"/v1/admin/ai-systems/{GID}/run-policies"
ATTACH = f"{setup.RUNTIME_HOOKS_PREFIX}/ai-systems/{GID}/acs-attachments"


def provisioner(cp, **attrs):
    prov = setup.Provisioner.__new__(setup.Provisioner)
    prov.cp = prov.raw = cp
    prov.ids = {"demo_group_id": GID, "fraud_group_id": FID, **INSTALLED}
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
#: What setup.Provisioner.ids holds for the catalog once the servers, the skill and the card exist.
INSTALLED = {"applications_mcp_server_id": "mcp-APPS", "bureau_mcp_server_id": "mcp-BUREAU",
             "skill_id": "skill-AFF", "fraud_card_id": "agentcard-FRAUD"}
CATALOG_IDS = setup.acs_catalog_ids(INSTALLED)


def catalog(manifest_yaml):
    """The keys of the manifest's `tools` map (the file is plain block YAML)."""
    section = manifest_yaml.split("\ntools:\n", 1)[1]
    keys = set()
    for line in section.splitlines():
        if line and not line.startswith(" ") and not line.startswith("#"):
            break
        m = re.match(r'^  (?:"([^"]+)"|([A-Za-z_][\w-]*)):\s*$', line)
        if m:
            keys.add(m.group(1) or m.group(2))
    return keys


def test_the_two_attachments_are_the_manifests_with_this_installation_s_ids():
    rego, cedar = sp.acs_attachment_bodies("gc-1", CATALOG_IDS)
    assert (rego["name"], rego["position"], rego["scope"]) == ("lending-compliance", 0, "all")
    assert (cedar["name"], cedar["position"], cedar["scope"]) == ("lending-compliance-cedar", 1, "hooks")
    text = (Path(sp.ACS_DIR) / "manifest.yaml").read_text()
    assert rego["manifest_yaml"] == sp.installed_manifest(text, CATALOG_IDS) != text
    assert cedar["manifest_yaml"] == (Path(sp.ACS_DIR) / "manifest-cedar.yaml").read_text()
    assert rego["rego_bundles"]["letters_rego"]["modules"]["letters.rego"] == \
        (Path(sp.ACS_DIR) / "policy" / "letters.rego").read_text()
    assert rego["annotator_bindings"] == {"pii": {"guardrail_config_id": "gc-1", "detectors": ["pii"],
                                                  "input": "target"}}
    assert "rego_bundles" not in cedar and cedar["mode"] == "enforce"


def test_no_attachment_acknowledges_a_gateway_impact():
    """A catalog that misses a tool of the AI System must be refused at attach time,
    not acknowledged into refusing the agents' calls (ACS_POLICY_DENIED)."""
    assert not any("acknowledge_gateway_impact" in b for b in sp.acs_attachment_bodies("gc-1", CATALOG_IDS))


def test_the_catalog_names_gateway_tools_by_canonical_action():
    """On gateway traffic a call is named mcp:<server id>/<tool>, skill:<skill id>,
    a2a:<agent card id> or system:<tool>: never by a server, skill or card name."""
    tools = catalog(sp.acs_attachment_bodies("gc-1", CATALOG_IDS)[0]["manifest_yaml"])
    apps, bureau = INSTALLED["applications_mcp_server_id"], INSTALLED["bureau_mcp_server_id"]
    assert f"mcp:{apps}/{sp.ACS_GATEWAY_TOOL}" in tools
    assert {f"mcp:{bureau}/bureau_verify_identity", f"mcp:{bureau}/bureau_get_report"} <= tools
    assert f"skill:{INSTALLED['skill_id']}" in tools and f"a2a:{INSTALLED['fraud_card_id']}" in tools
    # the skills system server's tools the screening agent reaches
    assert {f"system:{t}" for t in setup.SCREENING_MCP_TOOLS["skills_mcp_server_id"]} <= tools
    for name in (setup.APPLICATIONS_MCP_NAME, setup.BUREAU_MCP_NAME, setup.SKILL_NAME, setup.FRAUD_CARD_NAME):
        assert not any(name in t for t in tools), name


def test_every_tool_the_screening_agent_is_granted_is_in_the_catalog():
    tools = catalog(sp.acs_attachment_bodies("gc-1", CATALOG_IDS)[0]["manifest_yaml"])
    for key, names in setup.SCREENING_MCP_TOOLS.items():
        for tool in names:
            want = f"system:{tool}" if key == "skills_mcp_server_id" else f"mcp:{INSTALLED[key]}/{tool}"
            assert want in tools, want


def test_a_name_setup_has_no_id_for_is_an_error_before_any_write():
    with pytest.raises(ValueError, match="brutor-demo-applications"):
        sp.installed_manifest('"mcp:{brutor-demo-applications}/x": {}', {})
    assert sp.installed_manifest('"skill:{a}": {} # ({<name>})', {"a": "skill-1"}) == '"skill:skill-1": {} # ({<name>})'


def test_the_recommendation_rule_reads_the_catalog_never_a_tool_name():
    rego = (Path(sp.ACS_DIR) / "policy" / "letters.rego").read_text()
    assert "input.tool.requires_fraud_clearance == true" in rego
    assert "input.tool.name" not in rego
    manifest = (Path(sp.ACS_DIR) / "manifest.yaml").read_text()
    entry = manifest.split(f'/{sp.ACS_GATEWAY_TOOL}":', 1)[1].split('\n  "', 1)[0]
    assert "requires_fraud_clearance: true" in entry and "letter_field: customer_letter" in entry


def letter_byte_range(target, field):
    """letters.rego's arithmetic, in Python: the byte range of the letter's text inside the
    canonical JSON (RFC 8785, keys sorted) the `pii` annotator reads and counts its hit
    offsets into."""
    canonical = json.dumps(target, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    key = json.dumps(field) + ":"
    letter = json.dumps(target[field], ensure_ascii=False)
    at = canonical.index(key + letter)                        # characters, as Rego's indexof
    start = len(canonical[:at].encode()) + len(key.encode()) + 1
    return canonical.encode(), start, start + len(letter.encode()) - 2


@pytest.mark.parametrize("letter", [
    "Dear applicant, call +46 70 123 4567.",
    "Kära sökande — \"tack\"\tring +46 70 123 4567 €.",
])
def test_the_letter_rule_locates_the_letter_in_what_the_annotator_read(letter):
    """A hit in the application id (phone-shaped to the built-in detector) is outside the
    letter; the same number inside the letter is inside it, byte for byte."""
    target = {"application_id": "APP-20261206-0001", "customer_letter": letter, "amount_eur": 12000,
              "rationale": "Rule applied: none."}
    text, start, end = letter_byte_range(target, "customer_letter")
    assert text[start:end].decode() == json.dumps(letter, ensure_ascii=False)[1:-1]
    phone = "+46 70 123 4567".encode()
    in_letter = text.index(phone)
    assert start <= in_letter and in_letter + len(phone) <= end
    in_id = text.index(b"20261206-0001")
    assert not (in_id < end and in_id + len(b"20261206-0001") > start)


def test_the_letter_rule_counts_only_hits_in_the_letter_and_fails_closed():
    rego = (Path(sp.ACS_DIR) / "policy" / "letters.rego").read_text()
    rule = rego.split('"reason": "letter_contains_pii"', 1)[1].split("} else", 1)[0]
    assert "pii_in_letter" in rule and "input.annotations.pii.passed == false" not in rule
    assert "canonical := json.marshal(input.policy_target.value)" in rego
    assert "span.start < letter_end" in rego and "span.end > letter_start" in rego
    # a letter the rule cannot find in the annotator's text: any hit refuses
    assert "not letter_member_at >= 0" in rego


def test_the_cedar_manifest_carries_its_policy_file_verbatim():
    """The manifest holds the policy inline; the separate file is that text."""
    manifest = (Path(sp.ACS_DIR) / "manifest-cedar.yaml").read_text()
    policy = (Path(sp.ACS_DIR) / "policy" / "letters.cedar").read_text()
    inline = "".join("      " + line if line.strip() else line for line in policy.splitlines(True))
    assert inline in manifest


def test_the_gateway_tools_the_manifest_judges_are_the_demos():
    manifest = (Path(sp.ACS_DIR) / "manifest.yaml").read_text()
    assert f"mcp:{{{setup.APPLICATIONS_MCP_NAME}}}/{sp.ACS_GATEWAY_TOOL}" in manifest
    assert f"a2a:{{{setup.FRAUD_CARD_NAME}}}" in manifest
    assert f"skill:{{{setup.SKILL_NAME}}}" in manifest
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


def test_a_catalog_that_misses_a_gateway_tool_stops_setup_naming_the_tools():
    impact = {"applies": True, "refused_tools": ["mcp:mcp-APPS/applications_new_tool"], "refused_count": 1,
              "held_streams": False, "points_not_evaluated": []}
    cp = FakeCP({("GET", "/v1/admin/guardrails/configs"): {"configs": [{"id": "g", "name": sp.PII_GUARDRAIL_NAME},
                                                                       {"id": "g2", "name": sp.OUTPUT_GUARDRAIL_NAME}]},
                 ("GET", f"{setup.RUNTIME_HOOKS_PREFIX}/ai-systems/{GID}"): {"guardrail_surfaces": {}},
                 ("PUT", SURFACES): (200, {}),
                 ("GET", ATTACH): {"attachments": [{"id": "a1", "name": "lending-compliance"}]},
                 ("PUT", f"{ATTACH}/a1"): (409, {"detail": {"code": "acs_gateway_impact_unacknowledged",
                                                           "message": "This attachment would refuse 1 tool call",
                                                           "gateway_impact": impact}})})
    with pytest.raises(setup.StepError, match="does not list 1 tool.*applications_new_tool"):
        provisioner(cp).customer_acs_setup()


def test_setup_without_an_id_for_a_catalog_name_stops_before_attaching():
    cp = FakeCP({("GET", "/v1/admin/guardrails/configs"): {"configs": [{"id": "g", "name": sp.PII_GUARDRAIL_NAME},
                                                                       {"id": "g2", "name": sp.OUTPUT_GUARDRAIL_NAME}]},
                 ("GET", f"{setup.RUNTIME_HOOKS_PREFIX}/ai-systems/{GID}"): {"guardrail_surfaces": {}},
                 ("PUT", SURFACES): (200, {}),
                 ("GET", ATTACH): {"attachments": []}})
    prov = provisioner(cp)
    del prov.ids["skill_id"]
    with pytest.raises(setup.StepError, match="needs skill_id"):
        prov.customer_acs_setup()
    assert not [c for c in cp.writes() if c[0] == "POST" and c[1] == ATTACH]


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
