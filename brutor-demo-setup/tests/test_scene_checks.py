"""verify.py's governance scenes (scene_checks.py) against a fake Control Plane and fake
scene processes: what each scene is expected to print, what is read back, and that
everything done outside the agent is undone."""

import json
import types

import pytest

import scene_checks as sc
import scene_policies as sp
from test_runtime_hooks import FakeCP

GID, FID = "rg-demo", "rg-fraud"
POLICY = sc.policy_path(GID)
BASE = f"/v1/admin/ai-systems/{GID}/run-policies"
HOOKS = "/v1/admin/runtime-hooks"


class Rep:
    def __init__(self):
        self.lines, self.failures = [], []

    def line(self, label, text, good=None):
        self.lines.append((label, text, good))
        if good is False:
            self.failures.append(label)

    def detail(self, text):
        pass

    def ok(self, label):
        return [g for lab, _t, g in self.lines if lab == label]


class FakeScene:
    """A scene process: prints `events`, and records the answers it is sent."""

    def __init__(self, events):
        self.events, self.sent = events, []

    def lines(self):
        for event in self.events:
            yield json.dumps(event) + "\n"

    def send(self, line):
        self.sent.append(json.loads(line))

    def wait(self, timeout):
        return 0, ""


class Spawner:
    def __init__(self, *scripts):
        self.scripts, self.argvs, self.procs = list(scripts), [], []

    def __call__(self, argv):
        self.argvs.append(argv)
        proc = FakeScene(self.scripts.pop(0))
        self.procs.append(proc)
        return proc


class Runner:
    def __init__(self, stdout='{"ok": true, "version": 2}', code=0):
        self.calls, self.stdout, self.code = [], stdout, code

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        return types.SimpleNamespace(returncode=self.code, stdout=self.stdout, stderr="")


def never_sleep(_):
    pass


def clock():
    state = {"t": 0.0}

    def now():
        state["t"] += 1.0
        return state["t"]

    return now


# --------------------------------------------------------------------------- #
# Consumption
# --------------------------------------------------------------------------- #
def denial(reason, **kw):
    """The commit's refusal as the agent reports it: on MCP a tool result, HTTP 200."""
    return {"status": 200, "kind": "consumes", "missing": "outcome", "reason": reason,
            "policy_id": sp.CONSUMPTION_POLICY_ID, "header": sp.CONSUMPTION_POLICY_ID,
            "text": f"RUN_POLICY_DENIED: {sp.CONSUMPTION_MESSAGE}", **kw}


SCENES = {"event": "done", "scenes": [
    {"event": "scene", "name": "fresh", "run": "bds-A-scene-fresh", "root": "root-fresh", "application_id": "A1", "version": 1,
     "outcome": "screening_completed.clear", "committed": True},
    {"event": "scene", "name": "stale", "run": "bds-A-scene-stale", "root": "root-stale", "application_id": "A2", "waited": 6.0, "committed": False,
     "denied": denial("expired"), "second": {"committed": True}},
    {"event": "scene", "name": "changed", "run": "bds-A-scene-changed", "root": "root-changed", "application_id": "A3", "screened_version": 1,
     "committed_version": 2, "committed": False, "denied": denial("version_mismatch"),
     "second": {"committed": True, "version": 2}},
    {"event": "scene", "name": "forged", "run": "bds-A-scene-forged", "root": "root-forged", "application_id": "A4", "screened": False,
     "committed": False, "denied": denial("no_outcome")},
]}
AUDIT = {"event": "done", "scenes": [{"event": "scene", "name": "stale", "run": "bds-A5-scene-stale", "root": "root-audit",
                                      "application_id": "A5",
                                      "committed": True}]}


def stored_policy(mode):
    return {**sp.consumption_policy("brutor-demo-applications", "dep-1", mode), "version": 2, "hits_7d": {}}


class Policy:
    """The policy route: GET answers the current mode, PUT changes it."""

    def __init__(self, mode):
        self.mode, self.puts = mode, []

    def get(self, _body=None):
        return stored_policy(self.mode)

    def put(self, body):
        self.puts.append(body["mode"])
        self.mode = body["mode"]
        return {"applies_within_seconds": 30}


def consumption_cp(policy, *, would=3, drafts=True, decisions=True):
    state = {"polls": 0}

    def job(_body=None):
        state["polls"] += 1
        done = state["polls"] >= 2
        return {"job_id": "rpbj_1", "state": "succeeded" if done else "running",
                "result": {"would_refuse": {"steps": would, "runs": 2}, "by_reason": {"expired": would}} if done else None}

    passed = {"decisions": [{"policy_id": sp.CONSUMPTION_POLICY_ID, "verdict": "pass", "relied_on_seqs": [4]}]}
    audited = {"decisions": [{"policy_id": sp.CONSUMPTION_POLICY_ID, "verdict": "deny", "mode": "audit"}]}
    routes = {
        ("GET", POLICY): policy.get, ("PUT", POLICY): policy.put,
        ("GET", "/v1/admin/runs/root-fresh/policy-decisions"): passed if decisions else {"decisions": []},
        ("GET", "/v1/admin/runs/root-audit/policy-decisions"): audited,
        ("POST", f"{BASE}/{sp.CONSUMPTION_POLICY_ID}/backtest"): (202, {"job_id": "rpbj_1", "state": "queued"}),
        ("GET", f"{BASE}/backtest-jobs/rpbj_1"): job,
        ("GET", f"{BASE}/backtest-jobs/rpbj_1/samples"): {"samples": [{"seq": 3}] * would, "total": would, "next": None},
        ("POST", f"{BASE}/propose"): {"window_days": 14, "runs": 80, "drafts": [
            {"definition": {"kind": "at_most", "event": {"action": "mcp:brutor-demo-credit-bureau/bureau_get_report"}},
             "backtest": {"would_refuse": {"steps": 1}}}] if drafts else []},
    }
    return FakeCP(routes)


def run_consumption(policy, spawner, runner=None, **kw):
    cp, rep, runner = consumption_cp(policy, **kw), Rep(), runner or Runner()
    sc.consumption(cp, rep, GID, spawn=spawner, runner=runner, sleep=never_sleep, clock=clock(), environ={})
    return cp, rep, runner


def test_every_consumption_scene_passes_against_a_stack_that_behaves():
    policy = Policy("audit")
    spawner = Spawner([SCENES], [AUDIT])
    cp, rep, runner = run_consumption(policy, spawner)
    assert rep.failures == [], rep.lines
    # the scenes ran in enforce, the audit scene in audit, and the mode it had is back
    assert policy.puts == ["enforce", "audit", "enforce", "audit"]
    assert spawner.argvs[0][-3:] == ["consumption", "--scenes", "fresh,stale,changed,forged"]
    assert spawner.argvs[1][-3:] == ["consumption", "--scenes", "stale"]
    # the fraud screener lives 5 s for the scenes and is put back to 600 s
    assert [c[-1] for c in runner.calls if "--ttl" in c] == ["5", "600"]


def test_the_administrator_changes_the_application_the_scene_names():
    policy = Policy("enforce")
    spawner = Spawner([{"event": "await", "what": "application_update", "application_id": "APP-9", "version": 1},
                       SCENES], [AUDIT])
    cp, rep, runner = run_consumption(policy, spawner)
    update = [c for c in runner.calls if "applications_mcp.update" in " ".join(c)]
    assert update and update[0][-3] == "APP-9" and update[0][-2] == "--set" and update[0][-1].startswith("purpose=")
    assert spawner.procs[0].sent == [{"ok": True, "version": 2}]
    assert rep.ok("consumption.administrator") == [True]


def test_a_commit_that_should_have_been_refused_is_a_failure():
    stale_ok = json.loads(json.dumps(SCENES))
    stale_ok["scenes"][1] = {"event": "scene", "name": "stale", "run": "r", "committed": True, "waited": 6.0}
    cp, rep, _ = run_consumption(Policy("enforce"), Spawner([stale_ok], [AUDIT]))
    assert "consumption.stale" in rep.failures


@pytest.mark.parametrize("scene, reason", [(1, "version_mismatch"), (2, "expired"), (3, "expired")])
def test_a_refusal_for_the_wrong_reason_is_a_failure(scene, reason):
    wrong = json.loads(json.dumps(SCENES))
    wrong["scenes"][scene]["denied"]["reason"] = reason
    cp, rep, _ = run_consumption(Policy("enforce"), Spawner([wrong], [AUDIT]))
    assert rep.failures, "the wrong reason is not accepted"


def test_a_refusal_on_mcp_is_a_tool_result_not_an_http_error():
    """The gateway answers a run policy's refusal on an MCP route with HTTP 200
    and `isError`; a 403 there is not the refusal the scene asks for."""
    as_403 = json.loads(json.dumps(SCENES))
    as_403["scenes"][1]["denied"]["status"] = 403
    cp, rep, _ = run_consumption(Policy("enforce"), Spawner([as_403], [AUDIT]))
    assert "consumption.stale" in rep.failures


def test_audit_that_refuses_is_a_failure():
    refused = {"event": "done", "scenes": [{"event": "scene", "name": "stale", "run": "run-audit", "committed": False,
                                            "denied": denial("expired")}]}
    cp, rep, _ = run_consumption(Policy("enforce"), Spawner([SCENES], [refused]))
    assert "consumption.audit" in rep.failures


def test_a_backtest_that_would_refuse_nothing_is_a_failure():
    cp, rep, _ = run_consumption(Policy("enforce"), Spawner([SCENES], [AUDIT]), would=0)
    assert "consumption.backtest" in rep.failures


def test_a_baseline_too_short_to_propose_says_how_many_runs_it_needs():
    policy = Policy("enforce")
    cp = consumption_cp(policy)
    cp.routes[("POST", f"{BASE}/propose")] = (422, {"detail": {"code": "not_enough_runs", "runs": 4, "needed": 50}})
    rep = Rep()
    sc.consumption(cp, rep, GID, spawn=Spawner([SCENES], [AUDIT]), runner=Runner(), sleep=never_sleep,
                   clock=clock(), environ={})
    assert "consumption.propose" in rep.failures
    assert "needs 50 runs" in [t for lab, t, _ in rep.lines if lab == "consumption.propose"][0]


def test_the_mode_and_the_screener_are_restored_when_a_scene_breaks():
    policy = Policy("audit")

    class Broken(Spawner):
        def __call__(self, argv):
            raise OSError("docker is not running")

    runner = Runner()
    cp, rep = consumption_cp(policy), Rep()
    with pytest.raises(OSError):
        sc.consumption(cp, rep, GID, spawn=Broken(), runner=runner, sleep=never_sleep, clock=clock(), environ={})
    assert policy.mode == "audit" and [c[-1] for c in runner.calls if "--ttl" in c] == ["5", "600"]


def test_a_stack_without_the_policy_says_to_run_setup():
    cp, rep = FakeCP({}), Rep()
    sc.consumption(cp, rep, GID, spawn=Spawner(), runner=Runner(), sleep=never_sleep, clock=clock(), environ={})
    assert rep.failures == ["consumption.policy"]


def test_keeping_the_screener_as_it_is():
    policy = Policy("enforce")
    runner = Runner()
    cp, rep = consumption_cp(policy), Rep()
    sc.consumption(cp, rep, GID, spawn=Spawner([SCENES], [AUDIT]), runner=runner, sleep=never_sleep, clock=clock(),
                   environ={}, fraud_restart=False)
    assert not [c for c in runner.calls if "--ttl" in c]


def test_the_commands_can_be_overridden():
    env = {sc.SCENES_COMMAND_ENV: "kubectl exec agent -- python -m screening_agent.scenes"}
    assert sc.command(sc.SCENES_COMMAND_ENV, sc.DEFAULT_SCENES_COMMAND, env)[:3] == ["kubectl", "exec", "agent"]


def test_play_reports_a_scene_that_prints_nothing():
    rep = Rep()
    assert sc.play(rep, "x", ["cmd"], Spawner([{"event": "error", "error": "no applications"}])) is None
    assert [lab for lab, _t, g in rep.lines if g is False] == ["x", "x"]


# --------------------------------------------------------------------------- #
# Required hooks
# --------------------------------------------------------------------------- #
def settings_route(gid, mode):
    return {("GET", f"{HOOKS}/ai-systems/{gid}"): {"mode": mode}}


HOOKLESS = {"event": "done", "scenes": [{"event": "scene", "name": "hookless", "model_call": {
    "status": 403, "code": "RUNTIME_HOOKS_REQUIRED", "run_context": "not-admitted"},
    "poll_approval": {"status": 404}, "end_run": {"status": 200}}]}
JOINED = {"event": "done", "scenes": [{"event": "scene", "name": "delegate", "delegated": True, "run": "root-1",
                                       "outcome": "screening_completed.clear"}]}
NOT_HOOKED = {"event": "done", "scenes": [{"event": "scene", "name": "delegate", "delegated": False,
                                           "error": "DelegateFailed: a2a task ended TASK_STATE_FAILED",
                                           "body": "DELEGATE_NOT_HOOKED: AI System requires runtime hooks"}]}


def required_cp(demo="required", fraud="required", coverage=1):
    return FakeCP({**settings_route(GID, demo), **settings_route(FID, fraud),
                   ("GET", f"{HOOKS}/runs/root-1/decisions"): {"decisions": [
                       {"point": "agent_startup"}, {"point": "agent_startup"}, {"point": "pre_model_call"}]},
                   ("GET", f"{HOOKS}/ai-systems/{FID}/coverage/runs"): [{"root_task_id": "root-1", "mode": "required", "gaps": {"delegate_not_hooked": 1},
                                                    "facts": {}, "inbox_item_ids": []}] * coverage})


def test_required_hooks_scenes_pass():
    spawner, runner, rep = Spawner([HOOKLESS], [JOINED], [NOT_HOOKED]), Runner(), Rep()
    sc.required_hooks(required_cp(), rep, GID, FID, spawn=spawner, runner=runner, sleep=never_sleep, clock=clock(),
                      environ={})
    assert rep.failures == [], rep.lines
    assert [c[-2:] for c in runner.calls] == [["--hooks", "0"], ["--hooks", "1"]]
    assert [a[-1] for a in spawner.argvs] == ["hookless", "delegate", "delegate"]


def test_a_system_that_does_not_require_hooks_stops_with_the_way_to_set_it():
    rep = Rep()
    sc.required_hooks(required_cp(demo="enforce"), rep, GID, FID, spawn=Spawner(), runner=Runner(), sleep=never_sleep,
                      clock=clock(), environ={})
    assert rep.failures == ["required_hooks.settings"]
    assert any("setup.py --require-hooks" in t for _l, t, _g in rep.lines)


def test_the_screener_gets_its_hooks_back_when_the_unhooked_scene_breaks():
    class Breaking(Spawner):
        def __call__(self, argv):
            if len(self.argvs) == 2:
                raise OSError("boom")
            return super().__call__(argv)

    runner, rep = Runner(), Rep()
    with pytest.raises(OSError):
        sc.required_hooks(required_cp(), rep, GID, FID, spawn=Breaking([HOOKLESS], [JOINED]), runner=runner,
                          sleep=never_sleep, clock=clock(), environ={})
    assert runner.calls[-1][-2:] == ["--hooks", "1"]


def test_a_hookless_call_that_was_admitted_is_a_failure():
    admitted = {"event": "done", "scenes": [{"name": "hookless", "model_call": {"status": 200}}]}
    rep = Rep()
    sc.check_hookless(None, rep, admitted)
    assert "required_hooks.hookless" in rep.failures


def test_a_delegate_that_was_refused_without_the_code_is_a_failure():
    rep = Rep()
    bare = {"scenes": [{"delegated": False, "error": "502", "body": "oops"}]}
    sc.check_unhooked(required_cp(coverage=1), rep, FID, bare, never_sleep, clock())
    assert "required_hooks.unhooked" in rep.failures


def test_the_coverage_finding_is_waited_for_then_reported_missing():
    rep = Rep()
    sc.check_unhooked(required_cp(coverage=0), rep, FID, NOT_HOOKED, never_sleep, clock())
    assert rep.failures == ["required_hooks.unhooked.coverage"]


# --------------------------------------------------------------------------- #
# The customer's ACS manifests
# --------------------------------------------------------------------------- #
def quiet(environ=None):
    """The stand-in classifier endpoint: no connection so far."""
    return 0


def acs_step(label, **kw):
    return {"label": label, "path": f"/letters/{label}.md", "file_exists": False, **kw}


ACS_DONE = {"event": "done", "run": "run-acs", "steps": [
    acs_step("decline_without_reason", decision="deny", reason="decline_letter_missing_reason_code",
             receipt={"decided_by": {"kind": "acs", "id": "att-2:letters"}, "acs": []}),
    acs_step("promissory_letter", decision="deny", reason="letter_promissory_language",
             receipt={"decided_by": {"kind": "acs", "id": "att-1:letters"}, "acs": []}),
    acs_step("outside_letters", decision="deny", reason="argument_policy_denied",
             receipt={"decided_by": {"kind": "brutor"}, "acs": []}),
    acs_step("letter_with_phone_number", decision="deny", reason="letter_contains_pii",
             receipt={"decided_by": {"kind": "acs", "id": "att-1:letters"}, "acs": [
                 {"policy": "letters", "decision": "deny", "reason": "letter_contains_pii", "annotators": [
                     {"name": "pii", "guardrail_config_id": "gc-1", "config_version": 1, "passed": False,
                      "hit_count": 1, "duration_us": 900}]}]}),
    acs_step("compliant_letter", decision="allow", file_exists=True),
    {"label": "final_output_with_phone", "original": "Please call the applicant on +46 70 123 45 67.",
     "decision": "transform", "delivered": "Please call the applicant on [REDACTED].", "phone_delivered": False},
    {"label": "gateway_tool_call", "refused": True, "status": 403,
     "text": "blocked by policy: ACS_POLICY_DENIED: An approval needs a clear fraud verdict"},
]}


NO_IMPACT = {"applies": True, "refused_tools": [], "refused_count": 0, "held_streams": False,
             "points_not_evaluated": []}


def acs_cp(over=None, policy=None):
    policy = policy or Policy("enforce")
    routes = {
        ("GET", POLICY): policy.get, ("PUT", POLICY): policy.put,
        ("GET", f"{HOOKS}/ai-systems/{GID}/acs-attachments"): {"attachments": [
            {"name": "lending-compliance", "position": 0, "scope": "all", "mode": "enforce", "enabled": True,
             "gateway_impact": NO_IMPACT},
            {"name": "lending-compliance-cedar", "position": 1, "scope": "hooks", "mode": "enforce", "enabled": True}]},
        ("GET", f"{HOOKS}/runs/run-acs/decisions"): {"decisions": [
            {"decision": "deny", "reason": "decline_letter_missing_reason_code"},
            {"decision": "deny", "reason": "letter_promissory_language"},
            {"decision": "deny", "reason": "letter_contains_pii"},
            {"point": "output", "decision": "transform"}]},
    }
    routes.update(over or {})
    return FakeCP(routes), policy


def test_the_acs_scene_passes():
    cp, policy = acs_cp()
    rep = Rep()
    sc.acs(cp, rep, GID, spawn=Spawner([ACS_DONE]), sleep=never_sleep, environ={}, standin=quiet)
    assert rep.failures == [], rep.lines
    assert policy.puts == ["audit", "enforce"], "the run policy is audited for the scene and put back"


def test_a_letter_the_manifest_should_have_refused_but_was_written_is_a_failure():
    done = json.loads(json.dumps(ACS_DONE))
    done["steps"][1].update(decision="allow", file_exists=True)
    cp, _ = acs_cp()
    rep = Rep()
    sc.acs(cp, rep, GID, spawn=Spawner([done]), sleep=never_sleep, environ={}, standin=quiet)
    assert rep.failures == ["acs.promissory_letter"]


def test_the_cedar_refusal_must_be_decided_by_acs():
    done = json.loads(json.dumps(ACS_DONE))
    done["steps"][0]["receipt"] = {"decided_by": {"kind": "brutor"}, "acs": []}
    cp, _ = acs_cp()
    rep = Rep()
    sc.acs(cp, rep, GID, spawn=Spawner([done]), sleep=never_sleep, environ={}, standin=quiet)
    assert "acs.decline_without_reason" in rep.failures


def test_a_missing_attachment_is_a_failure():
    cp, _ = acs_cp({("GET", f"{HOOKS}/ai-systems/{GID}/acs-attachments"): {"attachments": []}})
    rep = Rep()
    sc.acs(cp, rep, GID, spawn=Spawner([ACS_DONE]), sleep=never_sleep, environ={}, standin=quiet)
    assert rep.ok("acs.attachment") == [False, False]


def test_a_catalog_that_misses_a_gateway_tool_is_a_failure():
    """Every call to a tool the catalog does not name is refused ACS_POLICY_DENIED."""
    impact = {**NO_IMPACT, "refused_tools": ["system:skills__read_resource"], "refused_count": 1}
    cp, _ = acs_cp({("GET", f"{HOOKS}/ai-systems/{GID}/acs-attachments"): {"attachments": [
        {"name": "lending-compliance", "position": 0, "scope": "all", "mode": "enforce", "enabled": True,
         "gateway_impact": impact},
        {"name": "lending-compliance-cedar", "position": 1, "scope": "hooks", "mode": "enforce", "enabled": True}]}})
    rep = Rep()
    sc.acs(cp, rep, GID, spawn=Spawner([ACS_DONE]), sleep=never_sleep, environ={}, standin=quiet)
    assert rep.ok("acs.gateway_impact") == [False]
    assert "acs.gateway_impact" in rep.failures


def test_a_gateway_call_the_manifest_let_through_is_a_failure():
    done = json.loads(json.dumps(ACS_DONE))
    done["steps"][-1] = {"label": "gateway_tool_call", "refused": False}
    cp, _ = acs_cp()
    rep = Rep()
    sc.acs(cp, rep, GID, spawn=Spawner([done]), sleep=never_sleep, environ={}, standin=quiet)
    assert "acs.gateway_tool_call" in rep.failures


def test_the_pii_refusal_names_its_annotator():
    done = json.loads(json.dumps(ACS_DONE))
    done["steps"][3]["receipt"]["acs"][0]["annotators"] = []
    cp, _ = acs_cp()
    rep = Rep()
    sc.acs(cp, rep, GID, spawn=Spawner([done]), sleep=never_sleep, environ={}, standin=quiet)
    assert rep.failures == ["acs.annotators"]


# --------------------------------------------------------------------------- #
# The command line
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("flag", ["required_hooks", "acs"])
def test_the_enterprise_scenes_stop_on_a_community_control_plane(flag, capsys):
    import verify

    args = types.SimpleNamespace(consumption=False, required_hooks=flag == "required_hooks", acs=flag == "acs",
                                 keep_fraud=False, json=False, acs_dotnet=False)
    rep = Rep()
    assert verify.governance_scene(FakeCP({}), rep, GID, FID, args) == 1
    assert rep.failures == ["runtime_hooks"]


def test_the_flags_are_on_the_command_line(monkeypatch, capsys):
    import verify

    monkeypatch.setattr("sys.argv", ["verify.py", "--help"])
    with pytest.raises(SystemExit):
        verify.main()
    out = capsys.readouterr().out
    assert all(flag in out for flag in ("--consumption", "--required-hooks", "--acs", "--keep-fraud"))


# --------------------------------------------------------------------------- #
# The .NET agent's letters
# --------------------------------------------------------------------------- #
def dotnet_done():
    done = json.loads(json.dumps(ACS_DONE))
    done["steps"] = done["steps"][:-1]
    for step in done["steps"]:
        step.pop("verdict", None)
    done["language"] = "dotnet"
    return done


def test_the_dotnet_scene_passes_on_the_control_planes_decisions():
    cp, _ = acs_cp()
    rep, spawner = Rep(), Spawner([dotnet_done()])
    sc.acs_dotnet(cp, rep, GID, spawn=spawner, environ={})
    assert rep.failures == [], rep.lines
    assert spawner.argvs[0][-2:] == ["dotnet-letters", "scene"]


def test_the_dotnet_scene_that_ran_as_something_else_is_a_failure():
    done = dotnet_done()
    done["language"] = "python"
    cp, _ = acs_cp()
    rep = Rep()
    sc.acs_dotnet(cp, rep, GID, spawn=Spawner([done]), environ={})
    assert rep.failures == ["acs_dotnet.language"]


def test_the_dotnet_agents_promise_that_was_written_is_a_failure():
    done = dotnet_done()
    done["steps"][1].update(decision="allow", file_exists=True)
    cp, _ = acs_cp()
    rep = Rep()
    sc.acs_dotnet(cp, rep, GID, spawn=Spawner([done]), environ={})
    assert rep.failures == ["acs_dotnet.promissory_letter"]


def test_a_final_output_that_is_delivered_with_the_phone_number_is_a_failure():
    done = json.loads(json.dumps(ACS_DONE))
    done["steps"][5].update(decision="allow", delivered=done["steps"][5]["original"], phone_delivered=True)
    cp, _ = acs_cp()
    rep = Rep()
    sc.acs(cp, rep, GID, spawn=Spawner([done]), sleep=never_sleep, environ={}, standin=quiet)
    assert "acs.output" in rep.failures


def test_an_output_transform_missing_from_the_decisions_is_a_failure():
    cp, _ = acs_cp({("GET", f"{HOOKS}/runs/run-acs/decisions"): {"decisions": [
        {"decision": "deny", "reason": "letter_contains_pii"}] * 3}})
    rep = Rep()
    sc.acs(cp, rep, GID, spawn=Spawner([ACS_DONE]), sleep=never_sleep, environ={}, standin=quiet)
    assert rep.failures == ["acs.decisions.output"]


@pytest.mark.parametrize("seen", [1, None])
def test_the_classifier_standin_must_have_seen_nothing(seen):
    cp, _ = acs_cp()
    rep = Rep()
    sc.acs(cp, rep, GID, spawn=Spawner([ACS_DONE]), sleep=never_sleep, environ={}, standin=lambda environ=None: seen)
    assert rep.failures == ["acs.classifier_standin"]


def test_the_standin_count_is_read_from_its_count_route(monkeypatch):
    import io

    asked = []

    def fake(url, timeout):
        asked.append(url)
        return io.BytesIO(b'{"requests": 0}')

    monkeypatch.setattr(sc.urllib.request, "urlopen", fake)
    assert sc.standin_requests({"CLASSIFIER_STANDIN_URL": "http://stand-in:9/"}) == 0
    assert asked == ["http://stand-in:9/count"]
    monkeypatch.setattr(sc.urllib.request, "urlopen", lambda url, timeout: (_ for _ in ()).throw(OSError("down")))
    assert sc.standin_requests({}) is None


def test_a_scene_without_its_runs_root_fails_the_decision_lines():
    """The agent's own `bds-` run id is unknown to the Control Plane: without the root the
    gateway named, the policy decisions cannot be read, and that is a failure, not a skip."""
    no_root = json.loads(json.dumps(SCENES))
    del no_root["scenes"][0]["root"]
    audit = json.loads(json.dumps(AUDIT))
    del audit["scenes"][0]["root"]
    cp, rep, _ = run_consumption(Policy("enforce"), Spawner([no_root], [audit]))
    assert {"consumption.fresh.root", "consumption.audit.decision"} <= set(rep.failures)
