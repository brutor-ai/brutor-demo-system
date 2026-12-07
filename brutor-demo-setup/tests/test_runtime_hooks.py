"""Runtime hooks, the Enterprise Edition variant (setup.py step 11e, verify.py
--runtime-hooks), against a fake Control Plane.

The screening agent's own tool, write_file, is declared on the demo system,
granted to the screening agent and confined by two host-tool argument
policies, only when the Control Plane serves the runtime hooks routes. A
Community Control Plane answers 404 there and nothing of it is created; the
Community data scope stays what it is.
"""

import copy
import json

import pytest

import setup
import verify

GID = "rg-demo"
AID = "agent-screening"
PREFIX = setup.RUNTIME_HOOKS_PREFIX
SETTINGS = f"{PREFIX}/ai-systems/{GID}"
GRANTS = f"{PREFIX}/agents/{AID}/grants"
POLICIES = f"{PREFIX}/argument-policies"


class FakeCP:
    """(method, path) -> body | (status, body) | callable(body). Unknown routes
    answer 404; a status the caller did not tolerate raises StepError."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self.step = ""

    def _answer(self, method, path, body=None, tolerate=()):
        self.calls.append((method, path, copy.deepcopy(body)))
        value = self.routes.get((method, path))
        if callable(value):
            value = value(body)
        status, data = value if isinstance(value, tuple) else ((200, value) if value is not None else (404, None))
        if status >= 400 and status not in tolerate:
            raise setup.StepError(self.step, f"{method} {path} -> HTTP {status}")
        return status, copy.deepcopy(data)

    def get(self, path, params=None, tolerate=()):
        return self._answer("GET", path, None, tolerate)

    def post(self, path, body=None, params=None, tolerate=(), headers=None):
        return self._answer("POST", path, body, tolerate)

    def put(self, path, body=None, params=None, tolerate=()):
        return self._answer("PUT", path, body, tolerate)

    def patch(self, path, body=None, params=None, tolerate=()):
        return self._answer("PATCH", path, body, tolerate)

    def writes(self):
        return [c for c in self.calls if c[0] != "GET"]


def provisioner(cp, runtime_hooks=True):
    prov = setup.Provisioner.__new__(setup.Provisioner)
    prov.cp = prov.raw = cp
    prov.ids = {"demo_group_id": GID, "screening_agent_id": AID}
    prov.env = {}
    prov.runtime_hooks = runtime_hooks
    return prov


def stored_policy(policy, pid, **changes):
    row = dict(copy.deepcopy(policy), id=pid, tenant_id="default", group_ids=[GID],
               groups=[{"id": GID, "name": setup.DEMO_SYSTEM_NAME}], created_at="2026-11-23T08:00:00Z")
    # The Control Plane echoes every rule member, null when unset.
    row["rules"] = [dict({"deny_if": None, "allow_only_if": None, "values": None, "field": None, "value": None,
                          "severity": None, "message": None}, **r) for r in row["rules"]]
    row.update(changes)
    return row


def stored_settings(**changes):
    row = {"ai_system_id": GID, "mode": "enforce", "declared_host_tools": copy.deepcopy(setup.DECLARED_HOST_TOOLS),
           "coverage_policy": None, "updated_at": None, "updated_by": None, "evaluations_per_minute": None,
           "evaluations_per_minute_default": 6000, "hold_principal_on_critical": True,
           "guardrail_surfaces": {"host_input": [], "host_output": [], "host_tool_output": []},
           "host_tool_grants": 1, "host_tool_policies": 2}
    row.update(changes)
    return row


def provisioned_routes():
    return {
        ("GET", SETTINGS): stored_settings(),
        ("GET", GRANTS): {"grants": [{"id": "grant-1", "action_type": "host_tool", "target": "write_file",
                                      "effect": "allow"}], "total": 1},
        ("GET", POLICIES): [stored_policy(setup.LETTERS_PATH_POLICY, "ap-path"),
                            stored_policy(setup.DECLINE_LETTER_POLICY, "ap-decline")],
    }


# --------------------------------------------------------------------------- #
# Detecting the edition
# --------------------------------------------------------------------------- #
def test_a_community_control_plane_has_no_runtime_hooks():
    cp = FakeCP({})
    assert provisioner(cp).detect_runtime_hooks() is False
    assert cp.calls == [("GET", POLICIES, None)]


def test_an_enterprise_control_plane_serves_them():
    assert provisioner(FakeCP({("GET", POLICIES): []})).detect_runtime_hooks() is True


@pytest.mark.parametrize("status", [401, 402, 403, 500, 503])
def test_an_enterprise_control_plane_that_refuses_stops_setup(status):
    with pytest.raises(setup.StepError, match=f"HTTP {status}"):
        provisioner(FakeCP({("GET", POLICIES): (status, {"detail": "x"})})).detect_runtime_hooks()


def test_step_11e_runs_only_on_an_enterprise_stack(monkeypatch):
    ran = []
    for name in ("login", "preflight", "models", "org_unit", "ai_systems", "bind_models", "mcp_servers", "skill",
                 "agent_card", "identities_and_keys", "demo_identity_policy", "composition", "declared_outcomes",
                 "tool_prices", "run_policies", "approvers", "governance",
                 "assurance", "compliance", "contract_and_gate", "write_env", "print_next", "runtime_hooks_setup",
                 "consumption_setup", "customer_acs_setup", "dotnet_agent_setup", "fraud_hooks_setup"):
        monkeypatch.setattr(setup.Provisioner, name, lambda self, _n=name: ran.append(_n))
    for edition in (False, True):
        ran.clear()
        prov = provisioner(FakeCP({}), runtime_hooks=edition)
        prov.residency = False
        prov.run()
        assert ("runtime_hooks_setup" in ran) is edition
        if edition:
            assert ran.index("governance") < ran.index("runtime_hooks_setup") < ran.index("assurance")
            assert ran.index("runtime_hooks_setup") < ran.index("contract_and_gate")


def test_the_default_provisioner_assumes_no_runtime_hooks_until_asked():
    assert setup.Provisioner(residency=False, skip_lifecycle=False).runtime_hooks is False


# --------------------------------------------------------------------------- #
# Step 11e
# --------------------------------------------------------------------------- #
def test_a_fresh_enterprise_stack_gets_the_mode_the_tool_the_grant_and_both_policies():
    cp = FakeCP({
        ("GET", SETTINGS): stored_settings(mode="off", declared_host_tools=[]),
        ("PUT", SETTINGS): stored_settings(),
        ("GET", GRANTS): {"grants": [], "total": 0},
        ("POST", GRANTS): (201, {"id": "grant-1"}),
        ("GET", POLICIES): [],
        ("POST", POLICIES): lambda body: (201, {"id": f"ap-{len(body['name'])}"}),
    })
    provisioner(cp).runtime_hooks_setup()
    writes = cp.writes()
    assert writes[0] == ("PUT", SETTINGS, {
        "mode": "enforce",
        "declared_host_tools": [{"name": "write_file", "read_only": False, "destructive": False, "open_world": False,
                                "trusted_fact_source": False}],
        "evaluations_per_minute": None, "hold_principal_on_critical": True})
    assert writes[1] == ("POST", GRANTS, {"action_type": "host_tool", "target": "write_file", "effect": "allow"})
    posted = [body for method, path, body in writes[2:]]
    assert [(m, p) for m, p, _ in writes[2:]] == [("POST", POLICIES)] * 2
    assert [b["name"] for b in posted] == [setup.LETTERS_PATH_POLICY_NAME, setup.DECLINE_LETTER_POLICY_NAME]
    assert all(b["group_ids"] == [GID] and b["surface"] == "host_tool_input" and b["target"] == "write_file"
               for b in posted)


def test_the_declared_tools_are_what_the_control_plane_returns():
    """The Control Plane returns every member of a declared host tool, with its
    default; setup declares each, so a re-run reads back equal and writes nothing."""
    returned = {"name": "write_file", "read_only": False, "destructive": False, "open_world": False,
                "trusted_fact_source": False}
    assert setup.DECLARED_HOST_TOOLS == [returned]


def test_an_unchanged_stack_is_not_written_again():
    cp = FakeCP(provisioned_routes())
    provisioner(cp).runtime_hooks_setup()
    assert cp.writes() == []


def test_the_operators_observe_mode_and_rate_are_kept():
    routes = provisioned_routes()
    routes[("GET", SETTINGS)] = stored_settings(mode="observe", declared_host_tools=[], evaluations_per_minute=120,
                                                hold_principal_on_critical=False)
    routes[("PUT", SETTINGS)] = stored_settings(mode="observe")
    cp = FakeCP(routes)
    provisioner(cp).runtime_hooks_setup()
    ((method, path, body),) = cp.writes()
    assert (method, path, body["mode"]) == ("PUT", SETTINGS, "observe")
    assert body["evaluations_per_minute"] == 120 and body["hold_principal_on_critical"] is False


@pytest.mark.parametrize("change", [
    {"severity": "warn"},
    {"enabled": False},
    {"group_ids": ["rg-other"]},
    {"rules": []},
    {"analyzer_config": {"schema": {"required": ["path"]}}},
])
def test_a_drifted_or_unbound_policy_is_converged(change):
    routes = provisioned_routes()
    routes[("GET", POLICIES)] = [stored_policy(setup.LETTERS_PATH_POLICY, "ap-path"),
                                 stored_policy(setup.DECLINE_LETTER_POLICY, "ap-decline", **change)]
    routes[("PUT", f"{POLICIES}/ap-decline")] = {"id": "ap-decline"}
    cp = FakeCP(routes)
    provisioner(cp).runtime_hooks_setup()
    assert cp.writes() == [("PUT", f"{POLICIES}/ap-decline", setup.policy_body(setup.DECLINE_LETTER_POLICY, GID))]


def test_the_path_policy_allows_only_plain_absolute_paths_under_letters():
    policy = setup.LETTERS_PATH_POLICY
    assert (policy["surface"], policy["target"], policy["argument_key"], policy["analyzer"]) == (
        "host_tool_input", "write_file", "path", "path")
    assert [(r.get("deny_if") or r.get("allow_only_if"), r.get("values"), r["severity"]) for r in policy["rules"]] == [
        ("traverses_parent", None, "deny"), ("absolute_required", None, "deny"), ("inside_root", ["/letters"], "deny")]


def test_the_decline_band_holds_declines_and_cannot_be_bypassed_by_omitting_the_kind():
    policy = setup.DECLINE_LETTER_POLICY
    rules = policy["rules"]
    assert rules[-1] == {"deny_if": "field_eq", "field": "kind", "value": "decline", "severity": "approval_required",
                         "message": rules[-1]["message"]}
    # the compared field is required, and a deny rule acts on the schema error
    assert "kind" in policy["analyzer_config"]["schema"]["required"]
    assert {"deny_if": "schema_invalid", "severity": "deny"}.items() <= rules[0].items()
    assert rules[1]["deny_if"] == "field_not_in" and rules[1]["values"] == ["approval", "decline", "referral"]
    assert policy["argument_key"] == "*"


IDS = {"applications_mcp_server_id": "mcp-apps", "bureau_mcp_server_id": "mcp-bureau"}


def test_the_data_scope_lists_the_letter_tool_only_on_an_enterprise_stack():
    community = setup.data_scope_for(False, IDS)
    enterprise = setup.data_scope_for(True, IDS)
    assert enterprise["unscoped_tools"] == community["unscoped_tools"] + ["model:write_file"]
    assert community["unscoped_tools"] == ["mcp-apps/applications_list_pending", "mcp-apps/applications_stats"]
    assert setup.DATA_SCOPE["unscoped_tools"] == []  # untouched


def test_the_enterprise_data_scope_is_written_by_the_data_scope_step():
    path = f"/v1/admin/ai-systems/{GID}/data-scope"
    cp = FakeCP({("PUT", path): {"warnings": []}})
    prov = provisioner(cp, runtime_hooks=True)
    prov.ids.update(IDS)
    prov.data_scope()
    assert cp.writes() == [("PUT", path, setup.data_scope_for(True, IDS))]


def test_the_plan_names_the_probe_and_step_11e(capsys):
    setup.dry_run(residency=False, skip_lifecycle=False)
    plan = capsys.readouterr().out
    assert "1h. preflight.runtime_hooks" in plan and "11e. runtime_hooks (Enterprise Edition only)" in plan
    assert plan.index("11. governance") < plan.index("11e. runtime_hooks") < plan.index("12. assurance")


# --------------------------------------------------------------------------- #
# verify.py: the read-back
# --------------------------------------------------------------------------- #
def verify_routes():
    routes = provisioned_routes()
    routes[("GET", "/v1/admin/agent-identities")] = {"agents": [{"id": AID, "name": setup.SCREENING_IDENTITY}]}
    return routes


def test_the_read_back_passes_on_a_provisioned_stack():
    rep = verify.Report(brief=True)
    verify.check_runtime_hooks(FakeCP(verify_routes()), rep, GID, {})
    assert rep.failures == []


@pytest.mark.parametrize("route, value", [
    (("GET", SETTINGS), stored_settings(mode="off")),
    (("GET", SETTINGS), stored_settings(declared_host_tools=[])),
    (("GET", GRANTS), {"grants": [], "total": 0}),
    (("GET", POLICIES), [stored_policy(setup.LETTERS_PATH_POLICY, "ap-path")]),
])
def test_the_read_back_fails_on_what_setup_did_not_leave(route, value):
    routes = verify_routes()
    routes[route] = value
    rep = verify.Report(brief=True)
    verify.check_runtime_hooks(FakeCP(routes), rep, GID, {})
    assert len(rep.failures) == 1


# --------------------------------------------------------------------------- #
# verify.py --runtime-hooks: the scene
# --------------------------------------------------------------------------- #
RUN = "rt-hooks-0001"
DONE = {"event": "done", "run": RUN, "session_id": "s-scene-1", "steps": [
    {"label": "outside_letters", "path": "/outbox/APP-HOOKS-SCENE.md", "kind": "approval", "decision": "deny",
     "reason": "argument_policy_denied", "written": False, "file_exists": False},
    {"label": "decline_letter", "path": "/letters/APP-HOOKS-SCENE-decline.md", "kind": "decline",
     "decision": "allow", "written": True, "file_exists": True, "reported": "allow", "sha256": "ab" * 32},
]}


class FakeScene:
    def __init__(self, lines, code=0, err=""):
        self._lines, self.code, self.err = lines, code, err
        self.argv = None

    def __call__(self, argv):
        self.argv = argv
        return self

    def lines(self):
        yield from self._lines

    def wait(self, timeout):
        return self.code, self.err


def scene_routes():
    routes = verify_routes()
    routes[("POST", f"{setup.TOOL_APPROVALS_PATH}/apr-1/approve")] = {"id": "apr-1", "status": "approved"}
    routes[("GET", f"/v1/admin/runs/{RUN}")] = {"id": RUN, "source": "hooks", "actions": [
        {"proxy_type": "host", "capability": "write_file", "outcome": "blocked"},
        {"proxy_type": "host", "capability": "write_file", "outcome": "held"},
        {"proxy_type": "host", "capability": "write_file", "outcome": "answered"},
    ]}
    routes[("GET", f"{PREFIX}/runs/{RUN}/decisions")] = {"decisions": [
        {"point": "agent_startup", "sequence": 0, "decision": "allow"},
        {"point": "pre_tool_call", "sequence": 1, "decision": "deny", "reason": "argument_policy_denied",
         "action": "host:write_file"},
        {"point": "pre_tool_call", "sequence": 2, "decision": "deny", "reason": "approval_required",
         "action": "host:write_file"},
        {"point": "pre_tool_call", "sequence": 2, "decision": "allow", "action": "host:write_file"},
        {"point": "post_tool_call", "sequence": 3, "decision": "allow", "action": "host:write_file"},
        {"point": "agent_shutdown", "sequence": 4, "decision": "allow"},
    ], "total": 6, "truncated": False}
    return routes


def scene_lines(done=DONE):
    return ["log noise that is not JSON\n", json.dumps({"event": "held", "approval_id": "apr-1"}) + "\n",
            json.dumps(done) + "\n"]


def test_the_scene_is_approved_as_the_administrator_and_checked_end_to_end(capsys):
    cp = FakeCP(scene_routes())
    rep = verify.Report(brief=False)
    scene = FakeScene(scene_lines())
    assert verify.runtime_hooks_scene(cp, rep, GID, {}, False, spawn=scene) == 0, rep.failures
    assert scene.argv == verify.scene_command({})
    assert ("POST", f"{setup.TOOL_APPROVALS_PATH}/apr-1/approve", {"note": verify.SCENE_APPROVAL_NOTE}) in cp.calls
    out = capsys.readouterr().out
    for label in ("hooks.hold", "hooks.outside_letters", "hooks.decline_letter", "hooks.run", "hooks.decisions"):
        assert f"✓ {label}" in out


def test_the_scene_command_is_the_agents_container_unless_overridden():
    assert verify.scene_command({}) == ["docker", "exec", "-i", "brutor-demo-screening-agent", "python", "-m",
                                        "screening_agent.letters", "scene"]
    assert verify.scene_command({verify.SCENE_COMMAND_ENV: "python -m screening_agent.letters scene"})[0] == "python"


def _failures(routes=None, done=DONE, lines=None):
    rep = verify.Report(brief=True)
    verify.runtime_hooks_scene(FakeCP(routes or scene_routes()), rep, GID, {}, False,
                               spawn=FakeScene(lines if lines is not None else scene_lines(done)))
    return rep.failures


def test_a_written_outside_file_fails():
    done = copy.deepcopy(DONE)
    done["steps"][0].update(decision="allow", reason=None, written=True, file_exists=True)
    assert [f.split(":")[0] for f in _failures(done=done)] == ["hooks.outside_letters"]


def test_a_decline_letter_written_without_a_hold_fails():
    lines = [json.dumps(DONE) + "\n"]
    assert [f.split(":")[0] for f in _failures(lines=lines)] == ["hooks.decline_letter"]


def test_a_timeline_without_the_hold_or_the_hooks_source_fails():
    routes = scene_routes()
    routes[("GET", f"/v1/admin/runs/{RUN}")]["actions"].pop(1)
    assert [f.split(":")[0] for f in _failures(routes)] == ["hooks.run"]
    routes = scene_routes()
    routes[("GET", f"/v1/admin/runs/{RUN}")]["source"] = "gateway"
    assert [f.split(":")[0] for f in _failures(routes)] == ["hooks.run"]


def test_decisions_without_the_post_point_fail():
    routes = scene_routes()
    rows = routes[("GET", f"{PREFIX}/runs/{RUN}/decisions")]["decisions"]
    routes[("GET", f"{PREFIX}/runs/{RUN}/decisions")]["decisions"] = [r for r in rows if r["point"] != "post_tool_call"]
    assert [f.split(":")[0] for f in _failures(routes)] == ["hooks.decisions"]


def test_a_scene_that_stops_is_reported_with_its_reason():
    lines = [json.dumps({"event": "error", "error": "RuntimeHooksUnavailable: needs the package"}) + "\n"]
    rep = verify.Report(brief=True)
    verify.runtime_hooks_scene(FakeCP(scene_routes()), rep, GID, {}, False, spawn=FakeScene(lines, code=2))
    assert [f.split(":")[0] for f in rep.failures] == ["hooks.scene", "hooks.scene"]
    assert "RuntimeHooksUnavailable" in rep.failures[0] and "exit 2" in rep.failures[1]


def test_a_refused_approval_is_a_failure():
    routes = scene_routes()
    routes[("POST", f"{setup.TOOL_APPROVALS_PATH}/apr-1/approve")] = (403, {"detail": "no"})
    failures = _failures(routes, lines=scene_lines())
    assert failures[0].startswith("hooks.hold")


def test_the_scene_on_a_community_stack_says_it_is_enterprise_only():
    rep = verify.Report(brief=True)
    scene = FakeScene([])
    assert verify.runtime_hooks_scene(FakeCP({}), rep, GID, {}, False, spawn=scene) == 1
    assert scene.argv is None and "Enterprise Edition" in rep.failures[0]
