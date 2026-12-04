"""The run-policy scene: the KYC prerequisite of the credit report
(run_policy_scenes.py), its provisioning (setup.py step 9e, audit then enforce)
and the read-back (verify.py scenes 1-4 and the audit scene)."""

import copy

import pytest

import run_policy_scenes as rps
import setup
import verify
from test_release_identity import FakeCP, StrictCP, provisioner

SERVER = "mcp-bureau"
GID = "rg-demo"
BASE = f"/v1/admin/ai-systems/{GID}"
KYC = "mcp:brutor-demo-credit-bureau/bureau_verify_identity"
REPORT = "mcp:brutor-demo-credit-bureau/bureau_get_report"


# --------------------------------------------------------------------------- #
# The declarations
# --------------------------------------------------------------------------- #
def test_the_names_are_the_ones_setup_registers():
    assert rps.BUREAU_SERVER_NAME == setup.BUREAU_MCP_NAME
    assert rps.KYC_ACTION == KYC and rps.REPORT_ACTION == REPORT


def test_the_extractor_reads_the_kyc_result_and_hides_the_applicant():
    body = rps.extractor_body()
    assert body["action"] == KYC and body["phase"] == "response"
    facts = {f["name"]: f for f in body["facts"]}
    assert facts["verified"] == {"name": "verified", "path": "/structuredContent/verified", "type": "boolean"}
    assert facts["applicant_id"]["sensitive"] is True and facts["applicant_id"]["type"] == "string"
    assert facts["checked_at"]["type"] == "timestamp"


def test_the_rule_requires_a_kyc_pass_for_the_same_applicant_and_starts_in_audit_on_request():
    rule = rps.policy_body("enforce")
    assert rule["id"] == "credit-report-after-kyc" and rule["kind"] == "requires"
    assert rule["applies_to"] == {"action": REPORT}
    assert rule["event"]["action"] == KYC and rule["event"]["provenance"] == ["gateway_observed"]
    assert rule["event"]["where"] == {"fact": "verified", "eq": True}
    assert rule["correlate"] == {"event_fact": "applicant_id", "action_arg": "/applicant_id"}
    assert rule["within"] == "PT30M" and rule["effect"] == "deny" and rule["mode"] == "enforce"
    assert rule["invalidated_by"]["where"] == {"fact": "verified", "eq": False}
    assert rule["invalidated_by"]["correlate"] == rule["correlate"]
    assert rps.policy_body("audit")["mode"] == "audit"
    assert rps.policy_body("audit") == {**rule, "mode": "audit"}


def test_the_policy_body_is_a_copy():
    rps.policy_body()["event"]["where"]["eq"] = False
    assert rps.policy_body()["event"]["where"]["eq"] is True


def test_the_demo_applicants_are_two_verified_applicants_of_the_bureau():
    import os
    import sys

    src = os.path.join(os.path.dirname(setup.HERE), "brutor-demo-credit-bureau-mcp", "src")
    sys.path.insert(0, src)
    bureau = pytest.importorskip("credit_bureau_mcp.bureau")
    for applicant in (rps.APPLICANT_A, rps.APPLICANT_B):
        assert bureau.verify_identity(applicant, "Pat Example", "1985-04-12")["verified"] is True
    assert rps.APPLICANT_A != rps.APPLICANT_B


# --------------------------------------------------------------------------- #
# The judgements
# --------------------------------------------------------------------------- #
def refusal(reason, missing=KYC, status=200, is_error=True, header=rps.POLICY_ID, text=None, **member):
    member = {"policy_id": rps.POLICY_ID, "policy_version": 2, "kind": "requires", "missing": missing,
              "reason": reason, "message": rps.MESSAGE, **member}
    return {"tool": "bureau_get_report", "applicant": rps.APPLICANT_A, "status": status, "is_error": is_error,
            "text": text if text is not None else f"RUN_POLICY_DENIED: {rps.MESSAGE} (run policy '{rps.POLICY_ID}')",
            "header": header, "run_requirement": member}


def allowed(tool="bureau_get_report", applicant=rps.APPLICANT_A):
    return {"tool": tool, "applicant": applicant, "status": 200, "is_error": False, "text": "ok",
            "header": None, "run_requirement": None}


def good(results):
    return all(ok for _, _, ok in results)


def bad(results, label):
    return [ok for name, _, ok in results if name == label] == [False]


def test_an_allowed_scene_is_judged_on_every_call():
    scene = rps.SCENES["normal"]
    doc = {"calls": [allowed("bureau_verify_identity"), allowed()]}
    assert good(rps.judge_calls(scene, doc))
    doc["calls"][1] = refusal("no_event")
    assert bad(rps.judge_calls(scene, doc), "scene.normal.report")


def test_a_refusal_must_be_the_run_policy_code_not_just_a_refusal():
    scene = rps.SCENES["skip_kyc"]
    assert good(rps.judge_calls(scene, {"calls": [refusal("no_event")]}))
    # a 403 with some other sentence (the data scope, a grant) is not this scene
    other = refusal("no_event", text="data_scope_denied: applicant not in scope")
    assert bad(rps.judge_calls(scene, {"calls": [other]}), "scene.skip_kyc.code")
    # the right code with the wrong header or member
    assert bad(rps.judge_calls(scene, {"calls": [refusal("no_event", header="other")]}), "scene.skip_kyc.header")
    assert bad(rps.judge_calls(scene, {"calls": [refusal("condition_failed")]}), "scene.skip_kyc.reason")
    assert bad(rps.judge_calls(scene, {"calls": [refusal("no_event", missing=None)]}), "scene.skip_kyc.missing")
    # the call was let through: the policy is not enforced
    assert not good(rps.judge_calls(scene, {"calls": [allowed()]}))
    # an MCP refusal is a result with isError, not an HTTP error
    assert bad(rps.judge_calls(scene, {"calls": [refusal("no_event", status=403, is_error=False)]}),
               "scene.skip_kyc.result")


def test_the_member_never_carries_a_correlation_value_or_an_applicant():
    scene = rps.SCENES["other_applicant"]
    doc = {"calls": [allowed("bureau_verify_identity"), refusal("condition_failed", applicant_id=rps.APPLICANT_A)]}
    assert bad(rps.judge_calls(scene, doc), "scene.other_applicant.member_private")
    doc = {"calls": [allowed("bureau_verify_identity"), refusal("condition_failed")]}
    assert good(rps.judge_calls(scene, doc))


def test_the_scene_names_the_prerequisite_only_for_the_reasons_that_have_one():
    scene = rps.SCENES["invalidated"]
    doc = {"calls": [allowed("bureau_verify_identity"), allowed("bureau_verify_identity"), refusal("invalidated")]}
    assert good(rps.judge_calls(scene, doc))
    doc["calls"][0] = refusal("no_event")  # an earlier step refused: the scene never got going
    assert not good(rps.judge_calls(scene, doc))


def test_a_scene_with_the_wrong_number_of_calls_is_not_judged_green():
    assert not good(rps.judge_calls(rps.SCENES["skip_kyc"], {"calls": []}))
    assert not good(rps.judge_calls(rps.SCENES["normal"], {"calls": [allowed()]}))


def event(seq, action, decision, facts=None, **extra):
    return {"seq": seq, "action": action, "decision": decision, "phase": "response" if decision == "allowed" else "request",
            "facts": facts, "facts_state": "extracted" if facts else "none", **extra}


def decision(seq, verdict, reason=None, relied=(), mode="enforce"):
    return {"seq": seq, "policy_id": rps.POLICY_ID, "kind": "requires", "verdict": verdict, "mode": mode,
            "reason": reason, "relied_on_seqs": list(relied)}


SENS = "(sensitive)"


def test_the_normal_scene_relies_on_the_verifys_sequence_number():
    events = [event(1, KYC, "allowed", {"verified": True, "applicant_id": SENS, "checked_at": "2026-11-23T10:00:00Z"}),
              event(2, REPORT, "allowed")]
    assert good(rps.judge_history(rps.SCENES["normal"], events, [decision(2, "pass", relied=[1])]))
    assert not good(rps.judge_history(rps.SCENES["normal"], events, [decision(2, "pass", relied=[])]))
    assert not good(rps.judge_history(rps.SCENES["normal"], events, [decision(2, "pass", relied=[1]), decision(2, "pass", relied=[1])]))


def test_a_fact_value_that_is_the_applicant_in_plain_is_a_failure():
    events = [event(1, KYC, "allowed", {"verified": True, "applicant_id": rps.APPLICANT_A, "checked_at": "t"}),
              event(2, REPORT, "allowed")]
    assert bad(rps.judge_history(rps.SCENES["normal"], events, [decision(2, "pass", relied=[1])]),
               "scene.normal.sensitive")


def test_a_refused_scene_has_one_deny_record_for_the_refused_step():
    events = [event(1, REPORT, "refused")]
    assert good(rps.judge_history(rps.SCENES["skip_kyc"], events, [decision(1, "deny", "no_event")]))
    assert bad(rps.judge_history(rps.SCENES["skip_kyc"], events, [decision(1, "deny", "invalidated")]),
               "scene.skip_kyc.decision")
    assert not good(rps.judge_history(rps.SCENES["skip_kyc"], events, []))
    assert not good(rps.judge_history(rps.SCENES["skip_kyc"], [event(1, REPORT, "allowed")], [decision(1, "deny", "no_event")]))


def test_the_invalidated_scene_shows_both_verdicts_in_the_timeline():
    events = [event(1, KYC, "allowed", {"verified": True, "applicant_id": SENS, "checked_at": "t"}),
              event(2, KYC, "allowed", {"verified": False, "applicant_id": SENS, "checked_at": "t"}),
              event(3, REPORT, "refused")]
    assert good(rps.judge_history(rps.SCENES["invalidated"], events, [decision(3, "deny", "invalidated", relied=[1, 2])]))
    events[1]["facts"]["verified"] = True
    assert not good(rps.judge_history(rps.SCENES["invalidated"], events, [decision(3, "deny", "invalidated")]))


def test_audit_mode_lets_the_call_through_and_records_the_hit():
    scene = rps.SCENES["skip_kyc"]
    doc = {"calls": [allowed()]}
    assert good(rps.judge_audit_calls(doc))
    assert not good(rps.judge_audit_calls({"calls": [refusal("no_event")]}))
    events = [event(1, REPORT, "allowed")]
    assert good(rps.judge_audit_history(events, [decision(1, "deny", "no_event", mode="audit")]))
    assert not good(rps.judge_audit_history(events, [decision(1, "pass", mode="audit")]))
    assert scene.reason == "no_event"


def test_the_inbox_item_is_one_per_policy_per_day_and_may_not_be_swept_yet():
    item = {"category": "run_policy", "ai_system_id": GID, "severity": "warning",
            "fingerprint": f"run_policy:audit_hits:{GID}:{rps.POLICY_ID}:2026-11-23",
            "title": f"Run policy '{rps.POLICY_ID}' in audit mode would have refused 1 step(s) today"}
    ok, text = rps.judge_inbox({"items": [item]}, GID)
    assert ok is True and "1 step" in text
    ok, text = rps.judge_inbox({"items": []}, GID)
    assert ok is None and "sweep" in text  # the assurance scheduler has not ticked yet: not a failure
    assert rps.judge_inbox({"items": [dict(item, ai_system_id="other")]}, GID)[0] is None


# --------------------------------------------------------------------------- #
# setup.py provisions the flag, the extractor and the rule: audit, then enforce
# --------------------------------------------------------------------------- #
def _cp(state):
    def patch_server(body):
        state["server"].update(body)
        return {"message": "Server updated successfully", "server": dict(state["server"])}

    def post_extractor(body):
        state["extractors"].append({"id": "rfx_1", "version": 1, **copy.deepcopy(body)})
        return state["extractors"][-1]

    def put_extractor(body):
        state["extractors"][0] = {"id": "rfx_1", "version": 2, **copy.deepcopy(body)}
        return state["extractors"][0]

    def post_policy(body):
        state["policies"].append({"version": 1, **copy.deepcopy(body)})
        state["log"].append(("created", body["mode"]))
        return state["policies"][-1]

    def put_policy(body):
        state["policies"][0] = {"version": 2, **copy.deepcopy(body)}
        state["log"].append(("replaced", body["mode"]))
        return state["policies"][0]

    return StrictCP({
        ("GET", f"/v1/admin/mcp-servers/{SERVER}"): lambda b: {"server": dict(state["server"])},
        ("PATCH", f"/v1/admin/mcp-servers/{SERVER}"): patch_server,
        ("GET", f"{BASE}/fact-extractors"): lambda b: {"extractors": list(state["extractors"])},
        ("POST", f"{BASE}/fact-extractors"): post_extractor,
        ("PUT", f"{BASE}/fact-extractors/rfx_1"): put_extractor,
        ("GET", f"{BASE}/run-policies"): lambda b: {"policies": list(state["policies"])},
        ("POST", f"{BASE}/run-policies"): post_policy,
        ("PUT", f"{BASE}/run-policies/{rps.POLICY_ID}"): put_policy,
    })


def _state(**over):
    return {"server": {"trusted_fact_source": False}, "extractors": [], "policies": [], "log": [], **over}


def _prov(cp, audit_shown=None):
    prov = provisioner(cp)
    prov.ids.update({"bureau_mcp_server_id": SERVER})
    seen = [] if audit_shown is None else audit_shown
    prov.show_audit_hit = lambda: seen.append(state_at(cp)) or True
    return prov


def state_at(cp):
    return [c for c in cp.calls if c[0] != "GET"]


def test_setup_flags_the_server_extracts_the_kyc_and_creates_the_rule_in_audit_then_enforce():
    state = _state()
    cp = _cp(state)
    shown = []
    _prov(cp, shown).run_policies()
    assert state["server"]["trusted_fact_source"] is True
    assert state["extractors"][0]["action"] == KYC
    assert state["log"] == [("created", "audit"), ("replaced", "enforce")]
    # the audit hit was shown between the creation and the switch
    assert len(shown) == 1 and [c[0] for c in shown[0]][-1] == "POST"
    assert state["policies"][0] == {"version": 2, **rps.policy_body("enforce")}
    order = [(m, p) for m, p, _ in cp.writes()]
    assert order[0] == ("PATCH", f"/v1/admin/mcp-servers/{SERVER}")  # trust before the extractor reads a result


def test_a_rerun_writes_nothing():
    state = _state(server={"trusted_fact_source": True},
                   extractors=[{"id": "rfx_1", "version": 1, "ai_system_id": GID, **rps.extractor_body()}],
                   policies=[{"version": 2, "ai_system_id": GID, "enabled": True, "hits_7d": {}, **rps.policy_body("enforce")}])
    cp = _cp(state)
    shown = []
    _prov(cp, shown).run_policies()
    assert cp.writes() == [] and shown == []


def test_a_rule_left_in_audit_is_shown_then_enforced():
    state = _state(server={"trusted_fact_source": True},
                   extractors=[{"id": "rfx_1", "version": 1, **rps.extractor_body()}],
                   policies=[{"version": 1, "enabled": True, **rps.policy_body("audit")}])
    cp = _cp(state)
    shown = []
    _prov(cp, shown).run_policies()
    assert state["log"] == [("replaced", "enforce")] and len(shown) == 1


def test_a_drifted_rule_and_extractor_are_put_back():
    drifted = dict(rps.policy_body("enforce"), within="PT5M")
    state = _state(server={"trusted_fact_source": True},
                   extractors=[{"id": "rfx_1", "version": 1, **dict(rps.extractor_body(), facts=[])}],
                   policies=[{"version": 3, "enabled": True, **drifted}])
    cp = _cp(state)
    _prov(cp, []).run_policies()
    assert state["policies"][0]["within"] == "PT30M" and state["policies"][0]["mode"] == "enforce"
    assert state["extractors"][0]["facts"] == rps.extractor_body()["facts"]


def test_a_disabled_rule_is_enabled_again():
    state = _state(server={"trusted_fact_source": True},
                   extractors=[{"id": "rfx_1", "version": 1, **rps.extractor_body()}],
                   policies=[{"version": 3, "enabled": False, **rps.policy_body("enforce")}])
    cp = _cp(state)
    _prov(cp, []).run_policies()
    assert state["policies"][0].get("enabled", True) is True


def test_the_audit_hit_not_shown_does_not_stop_the_switch_but_says_so(capsys):
    state = _state()
    cp = _cp(state)
    prov = provisioner(cp)
    prov.ids.update({"bureau_mcp_server_id": SERVER})
    prov.show_audit_hit = lambda: False  # the agent is not running yet
    prov.run_policies()
    out = capsys.readouterr().out
    assert state["policies"][0]["mode"] == "enforce"
    assert "run_policy.audit" in out and "verify.py --run-policy-audit" in out


def test_show_audit_hit_runs_the_skip_kyc_probe_in_audit_and_reads_the_hit(monkeypatch):
    cp = FakeCP({
        ("GET", f"{BASE}/run-policies"): {"policies": [{"id": rps.POLICY_ID, "hits_7d": {"audit": 1}}]},
    })
    prov = provisioner(cp)
    ran = []

    def fake_run_probe(service, module, profiles=(), runner=None, args=(), stdin=None):
        ran.append((service, module, args))
        return {"calls": [allowed()], "root": "01HX"}, ""

    monkeypatch.setattr(verify, "run_probe", fake_run_probe)
    assert prov.show_audit_hit() is True
    assert ran == [("screening-agent", "screening_agent.run_policy_probe", ("--scene", "skip_kyc"))]
    monkeypatch.setattr(verify, "run_probe", lambda *a, **k: (None, "exit 1: no such service"))
    assert prov.show_audit_hit() is False


# --------------------------------------------------------------------------- #
# verify.py reads it back
# --------------------------------------------------------------------------- #
class Rep:
    def __init__(self):
        self.lines, self.payloads = [], {}

    def line(self, label, text, good=None):
        self.lines.append((label, good))

    def detail(self, text):
        pass


def probe_doc(scene):
    calls = {
        "normal": [allowed("bureau_verify_identity"), allowed()],
        "skip_kyc": [refusal("no_event")],
        "other_applicant": [allowed("bureau_verify_identity"), refusal("condition_failed")],
        "invalidated": [allowed("bureau_verify_identity"), allowed("bureau_verify_identity"), refusal("invalidated")],
    }[scene]
    return {"probe": "screening_agent.run_policy_probe", "scene": scene, "root": f"root-{scene}", "calls": calls}


HISTORY = {
    "normal": ([event(1, KYC, "allowed", {"verified": True, "applicant_id": SENS, "checked_at": "t"}),
                event(2, REPORT, "allowed")], [decision(2, "pass", relied=[1])]),
    "skip_kyc": ([event(1, REPORT, "refused")], [decision(1, "deny", "no_event")]),
    "other_applicant": ([event(1, KYC, "allowed", {"verified": True, "applicant_id": SENS, "checked_at": "t"}),
                         event(2, REPORT, "refused")], [decision(2, "deny", "condition_failed", relied=[1])]),
    "invalidated": ([event(1, KYC, "allowed", {"verified": True, "applicant_id": SENS, "checked_at": "t"}),
                     event(2, KYC, "allowed", {"verified": False, "applicant_id": SENS, "checked_at": "t"}),
                     event(3, REPORT, "refused")], [decision(3, "deny", "invalidated", relied=[1, 2])]),
}


def _verify_cp(trusted=True, mode="enforce", extractor=True, history=None):
    history = history or HISTORY
    routes = {
        ("GET", f"/v1/admin/mcp-servers/{SERVER}"): {"server": {"trusted_fact_source": trusted}},
        ("GET", f"{BASE}/fact-extractors"): {"extractors": [{"id": "rfx_1", **rps.extractor_body()}] if extractor else []},
        ("GET", f"{BASE}/run-policies"): {"policies": [{"enabled": True, **rps.policy_body(mode)}]},
    }
    for scene, (events, decisions) in history.items():
        routes[("GET", f"/v1/admin/runs/root-{scene}/events")] = {"events": events, "history": {"incomplete": False}}
        routes[("GET", f"/v1/admin/runs/root-{scene}/policy-decisions")] = {"decisions": decisions}
    return FakeCP(routes)


def runner_for(seen=None, broken=()):
    def run(service, module, profiles=(), runner=None, args=(), stdin=None):
        scene = args[args.index("--scene") + 1]
        if seen is not None:
            seen.append((service, module, scene))
        if scene in broken:
            return None, "exit 1: no output"
        return probe_doc(scene), ""
    return run


def test_verify_runs_scenes_one_to_four_and_reads_each_one_back(monkeypatch):
    seen = []
    monkeypatch.setattr(verify, "run_probe", runner_for(seen))
    rep = Rep()
    verify.check_run_policies(_verify_cp(), rep, GID, SERVER, probes=True)
    assert [s for _, _, s in seen] == ["normal", "skip_kyc", "other_applicant", "invalidated"]
    assert all(m == "screening_agent.run_policy_probe" for _, m, _ in seen)
    failed = [label for label, ok in rep.lines if ok is False]
    assert failed == [], failed
    labels = {label for label, _ in rep.lines}
    for scene in rps.SCENES:
        assert f"scene.{scene}.code" in labels or scene == "normal"
        assert f"scene.{scene}.timeline" in labels
    assert "run_policy.trusted" in labels and "run_policy.extractor" in labels and "run_policy.rule" in labels


def test_verify_without_probes_reads_the_configuration_only(monkeypatch):
    monkeypatch.setattr(verify, "run_probe", runner_for(None, broken=tuple(rps.SCENES)))
    rep = Rep()
    verify.check_run_policies(_verify_cp(), rep, GID, SERVER, probes=False)
    assert [ok for label, ok in rep.lines if label.startswith("run_policy.")] == [True, True, True, None]


@pytest.mark.parametrize("kwargs,label", [
    ({"trusted": False}, "run_policy.trusted"),
    ({"extractor": False}, "run_policy.extractor"),
])
def test_verify_fails_when_the_configuration_is_missing(monkeypatch, kwargs, label):
    monkeypatch.setattr(verify, "run_probe", runner_for())
    rep = Rep()
    verify.check_run_policies(_verify_cp(**kwargs), rep, GID, SERVER, probes=False)
    assert dict(rep.lines)[label] is False


def test_verify_fails_a_rule_still_in_audit_and_every_refusal_scene_with_it(monkeypatch):
    def let_through(service, module, profiles=(), runner=None, args=(), stdin=None):
        scene = args[args.index("--scene") + 1]
        doc = probe_doc(scene)
        doc["calls"] = [allowed(c["tool"], c["applicant"]) for c in doc["calls"]]
        return doc, ""

    monkeypatch.setattr(verify, "run_probe", let_through)
    rep = Rep()
    verify.check_run_policies(_verify_cp(mode="audit"), rep, GID, SERVER, probes=True)
    assert dict(rep.lines)["run_policy.rule"] is False
    failed = {label for label, ok in rep.lines if ok is False}
    assert any(label.startswith("scene.skip_kyc") for label in failed)
    assert any(label.startswith("scene.other_applicant") for label in failed)
    assert any(label.startswith("scene.invalidated") for label in failed)


def test_a_probe_that_could_not_run_is_a_failure_not_a_pass(monkeypatch):
    monkeypatch.setattr(verify, "run_probe", runner_for(None, broken=("skip_kyc",)))
    rep = Rep()
    verify.check_run_policies(_verify_cp(), rep, GID, SERVER, probes=True)
    assert dict(rep.lines)["scene.skip_kyc"] is False


def test_the_audit_scene_switches_to_audit_runs_skip_kyc_and_always_restores_enforce(monkeypatch):
    modes = []

    def put(path, body=None, params=None, tolerate=()):
        modes.append(body["mode"])
        return 200, body

    cp = _verify_cp(history={"skip_kyc": ([event(1, REPORT, "allowed")], [decision(1, "deny", "no_event", mode="audit")]),
                             **{k: v for k, v in HISTORY.items() if k != "skip_kyc"}})
    cp.put = put
    cp.routes[("GET", "/v1/admin/assurance-inbox")] = {"items": []}
    doc = {"probe": "x", "scene": "skip_kyc", "root": "root-skip_kyc", "calls": [allowed()]}
    monkeypatch.setattr(verify, "run_probe", lambda *a, **k: (doc, ""))
    rep = Rep()
    verify.check_run_policy_audit(cp, rep, GID)
    assert modes == ["audit", "enforce"]
    labels = dict(rep.lines)
    assert labels["audit.call"] is True and labels["audit.decision"] is True and labels["audit.inbox"] is None

    modes.clear()
    monkeypatch.setattr(verify, "run_probe", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        verify.check_run_policy_audit(cp, Rep(), GID)
    assert modes == ["audit", "enforce"]  # restored even when the probe blew up
