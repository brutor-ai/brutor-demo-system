"""The required-hooks and ACS scenes (screening_agent.scenes), and what they rely on: a
decline letter's reason code, the run handle on every call of a hooked run. A stand-in for
the runtime hooks package answers like the gateway's Decision API; the real package is
exercised by test_letters.py when it is installed."""

import json
import types

import httpx
import pytest

from screening_agent import letters as L
from screening_agent import scenes

HANDLE = "handle-of-the-run"


class HookDenied(Exception):
    def __init__(self, verdict):
        super().__init__(str(verdict))
        self.verdict = verdict


class Outcome:
    """The 0.2 SDK's `HookOutcome`: the verdict enforced, whether the action proceeds, the target to use."""

    def __init__(self, verdict, proceeds, target=None):
        self.verdict, self.proceeds, self.target = verdict, proceeds, target

    @property
    def transformed(self):
        return self.proceeds and self.verdict.get("decision") == "transform"


def make_sdk(decide):
    """`decide(name, args) -> verdict` is what the gateway answers to a pre_tool_call."""
    seen = {"pre": [], "started": 0, "shutdown": 0, "receipt": {}, "output": []}

    class Interceptor:
        def __init__(self, **kw):
            pass

        def receipt(self, session_id):
            return {"root_task_id": "root-of-the-hooked-run", **seen["receipt"]}

        async def aclose(self):
            pass

    class Resolver:
        def __init__(self, interceptor, max_wait=None):
            pass

    class Session:
        def __init__(self, interceptor, **kw):
            self.kw = kw

        async def __aenter__(self):
            seen["started"] += 1
            return self

        async def __aexit__(self, *exc):
            seen["shutdown"] += 1

        async def pre_tool_call(self, call_id, name, args):
            seen["pre"].append(dict(args))
            verdict = dict(decide(name, args))
            # The verdict names no one: who decided is in the receipt (extensions.brutor.receipt).
            seen["receipt"] = {"decided_by": verdict.pop("decided_by", {"kind": "brutor"}), "acs": [
                {"policy": "letters", "decision": verdict["decision"], "reason": verdict.get("reason"),
                 "annotators": [{"name": "pii", "guardrail_config_id": "gc-1", "config_version": 1, "passed": False,
                                 "hit_count": 1, "duration_us": 700}]}] if verdict.get("reason") == "letter_contains_pii" else []}
            return Outcome(verdict, verdict["decision"] == "allow", dict(args) if verdict["decision"] == "allow" else None)

        async def output(self, content):
            seen["output"].append(content)
            if "+46" in content:
                redacted = content.replace("+46 70 123 45 67", "[REDACTED]")
                return Outcome({"decision": "transform", "transform": {"path": "$target.content", "value": redacted}},
                               True, {"content": redacted})
            return Outcome({"decision": "allow"}, True, {"content": content})

        async def post_tool_call(self, call_id, name, args, result, **kw):
            return Outcome({"decision": "allow"}, True, result)

        def run_headers(self):
            return {"X-Brutor-Run-Id": HANDLE}

    sdk = types.SimpleNamespace(BrutorInterceptor=Interceptor, BrutorApprovalResolver=Resolver, HookSession=Session,
                                HookDenied=HookDenied)
    return sdk, seen


def acs_decisions(name, args):
    body, path, kind = args["body"].lower(), args["path"], args["kind"]
    if not path.startswith("/letters/"):
        return {"decision": "deny", "reason": "argument_policy_denied", "decided_by": {"kind": "brutor"}}
    if kind == "decline" and "reason_code" not in args:
        return {"decision": "deny", "reason": "decline_letter_missing_reason_code", "decided_by": {"kind": "acs"},
                "policies": [{"name": "lending-compliance-cedar", "type": "cedar"}]}
    if "guaranteed" in body:
        return {"decision": "deny", "reason": "letter_promissory_language", "decided_by": {"kind": "acs"}}
    if "+46" in body:
        return {"decision": "deny", "reason": "letter_contains_pii", "decided_by": {"kind": "acs"}}
    return {"decision": "allow", "policies": [{"name": "lending-compliance"}, {"name": "lending-compliance-cedar"}]}


@pytest.fixture
def letters_root(tmp_path, monkeypatch):
    monkeypatch.setenv("LETTERS_ROOT", str(tmp_path / "letters-root"))
    return tmp_path / "letters-root"


def acs_refusal(request):
    return httpx.Response(403, json={"error": {"code": "ACS_POLICY_DENIED",
                                               "message": "ACS_POLICY_DENIED: An approval needs a clear fraud verdict"}})


def test_the_acs_scene_reports_what_each_letter_was_decided_by(settings, fake, capsys, letters_root):
    sdk, seen = make_sdk(acs_decisions)
    fake.intercept = lambda tool, args, call: (
        httpx.Response(403, json={"error": {"code": "ACS_POLICY_DENIED", "message":
                                            "ACS_POLICY_DENIED: An approval needs a clear fraud verdict"}})
        if tool == "applications_set_recommendation" else None)
    done = scenes.run_acs(fake.gateway(settings), settings, "APP-X", sdk=sdk)
    steps = {s["label"]: s for s in done["steps"]}
    assert list(steps) == ["decline_without_reason", "promissory_letter", "outside_letters",
                           "letter_with_phone_number", "compliant_letter", "final_output_with_phone",
                           "gateway_tool_call"]
    assert steps["decline_without_reason"]["receipt"]["decided_by"] == {"kind": "acs"}
    assert "decided_by" not in steps["decline_without_reason"]["verdict"], "the verdict names no one"
    assert steps["outside_letters"]["receipt"]["decided_by"] == {"kind": "brutor"}
    annotators = steps["letter_with_phone_number"]["receipt"]["acs"][0]["annotators"]
    assert annotators[0]["name"] == "pii" and annotators[0]["passed"] is False
    out = steps["final_output_with_phone"]
    assert out["decision"] == "transform" and out["phone_delivered"] is False
    assert scenes.OUTPUT_PHONE in out["original"] and scenes.OUTPUT_PHONE not in out["delivered"]
    assert seen["output"] == [scenes.FINAL_OUTPUT]
    assert steps["decline_without_reason"]["reason"] == "decline_letter_missing_reason_code"
    assert steps["promissory_letter"]["reason"] == "letter_promissory_language"
    assert steps["outside_letters"]["reason"] == "argument_policy_denied"
    assert steps["letter_with_phone_number"]["reason"] == "letter_contains_pii"
    assert steps["compliant_letter"]["decision"] == "allow" and steps["compliant_letter"]["file_exists"] is True
    assert [steps[k]["file_exists"] for k in list(steps)[:4]] == [False] * 4, "a refused letter is not written"
    gateway = steps["gateway_tool_call"]
    assert gateway["refused"] is True and gateway["status"] == 403 and "ACS_POLICY_DENIED: " in gateway["text"]
    assert done["run"] == "root-of-the-hooked-run" and seen["started"] == 1 and seen["shutdown"] == 1
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["event"] == "done"


def test_the_decline_letter_of_the_older_scene_names_its_reason(settings):
    declined = dict(scenes.acs_letter_writes("APP-X"))
    assert "reason_code" not in declined["decline_without_reason"]
    older = dict(L.scene_writes("APP-X"))
    assert older["decline_letter"]["reason_code"] == "scene_decline"


@pytest.mark.parametrize("kind, reason, expected", [("decline", "income_below_floor", True), ("approval", "x", False),
                                                    ("decline", None, False)])
def test_only_a_decline_letter_carries_a_reason_code(kind, reason, expected):
    recommendation = {"decline": "decline", "approval": "approve"}[kind]
    assert ("reason_code" in L.letter_args("APP-1", recommendation, "x", reason)) is expected


def test_the_hooked_tool_passes_the_reason_code_to_the_gateway(settings, fake, letters_root):
    sdk, seen = make_sdk(lambda name, args: {"decision": "allow"})
    letters = L.open_letters(fake.gateway(settings), "s-1", sdk=sdk)
    with letters:
        letters.write({"path": "/letters/A.md", "kind": "decline", "body": "No.", "reason_code": "income_below_floor"})
        letters.write({"path": "/letters/B.md", "kind": "approval", "body": "Yes."})
    assert seen["pre"][0]["reason_code"] == "income_below_floor" and "reason_code" not in seen["pre"][1]


def test_a_hooked_run_sends_its_handle_on_every_call(settings, fake):
    gw = fake.gateway(settings)
    gw.begin_run("bds-own-run-id")
    gw.run_headers = lambda: {"X-Brutor-Run-Id": HANDLE}
    gw.mcp_call(settings.applications_mcp_server_id, "applications_get", {"application_id": "APP-20260923-001"})
    assert fake.calls[-1].run_id == HANDLE
    gw.run_headers = None
    gw.mcp_call(settings.applications_mcp_server_id, "applications_get", {"application_id": "APP-20260923-001"})
    # Without the hooked session the call carries the run's own handle (the gateway's
    # latest answer), never the hooked session's.
    assert fake.calls[-1].sent_handle and fake.calls[-1].run_id != HANDLE


@pytest.mark.parametrize("value, on", [(None, False), ("0", False), ("1", True), ("true", True)])
def test_the_required_switch(value, on):
    assert L.hooks_required({} if value is None else {"RUNTIME_HOOKS_REQUIRED": value}) is on


def test_the_delegate_scene_delegates_under_the_hooked_runs_handle(settings, fake, letters_root):
    sdk, seen = make_sdk(lambda name, args: {"decision": "allow"})
    gw = fake.gateway(settings)
    done = scenes.run_delegate(gw, settings, "APP-20260923-001", sdk=sdk)
    assert done["delegated"] is True and done["outcome"] == "screening_completed.clear"
    assert done["run"] == "root-of-the-hooked-run"
    delegation = next(c for c in fake.calls if c.kind == "a2a")
    assert delegation.run_id == HANDLE, "the delegation is a step of the hooked run"
    assert gw.run_headers is None and gw.ctx is None, "the scene leaves the gateway client as it found it"


def test_a_delegate_that_is_refused_is_reported_not_raised(settings, fake, letters_root):
    sdk, _ = make_sdk(lambda name, args: {"decision": "allow"})
    fake.fail_a2a = True
    done = scenes.run_delegate(fake.gateway(settings), settings, "APP-20260923-001", sdk=sdk)
    assert done["delegated"] is False and done["status"] == 502


def hookless_gateway(settings, fake, handler):
    gw = fake.gateway(settings)
    gw.http = httpx.Client(transport=httpx.MockTransport(handler))
    return gw


def test_the_hookless_scene_reports_the_refusal_and_what_still_answers(settings, fake, capsys):
    seen = []

    def handler(request):
        seen.append((request.method, request.url.path))
        if request.url.path.startswith("/v1/proxy/llm/"):
            return httpx.Response(403, headers={"Brutor-Run-Context": "not-admitted"}, json={
                "error": {"code": "RUNTIME_HOOKS_REQUIRED",
                          "message": "RUNTIME_HOOKS_REQUIRED: AI System 'x' requires runtime hooks"}})
        if request.url.path.endswith("/poll"):
            return httpx.Response(404, json={"error": "Approval request not found"})
        return httpx.Response(200, json={"ok": True})

    step = scenes.run_hookless(hookless_gateway(settings, fake, handler), settings)
    assert step["model_call"]["status"] == 403 and step["model_call"]["code"] == "RUNTIME_HOOKS_REQUIRED"
    assert step["model_call"]["run_context"] == "not-admitted"
    assert step["poll_approval"]["status"] == 404 and step["end_run"]["status"] == 200
    assert seen[0][1] == "/v1/proxy/llm/chat/completions" and seen[-1][1].endswith("/end")
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["event"] == "done"


def test_the_cli_names_a_missing_package_in_one_line(monkeypatch, capsys):
    monkeypatch.setenv("BRUTOR_API_KEY", "sk_brutor_api_FAKE")
    monkeypatch.setenv("BRUTOR_CREDENTIAL", "api_key")

    def missing():
        raise L.RuntimeHooksUnavailable("the brutor-runtime-hooks package is not installed")

    monkeypatch.setattr(scenes, "load_sdk", missing)
    assert scenes.main(["acs"]) == 2
    assert json.loads(capsys.readouterr().out)["event"] == "error"


def test_an_output_the_gateway_refuses_is_reported_not_delivered(settings, fake, letters_root):
    sdk, _ = make_sdk(acs_decisions)
    letters = L.open_letters(fake.gateway(settings), "s-out", sdk=sdk)

    async def deny(content):
        return Outcome({"decision": "deny", "reason": "guardrail_blocked"}, False)

    with letters:
        letters._session.output = deny
        step = scenes.final_output_step(letters)
    assert step["decision"] == "deny" and step["delivered"] is None and step["phone_delivered"] is False


def test_a_transform_at_another_path_is_not_applied(settings, fake, letters_root):
    sdk, _ = make_sdk(acs_decisions)
    letters = L.open_letters(fake.gateway(settings), "s-out2", sdk=sdk)

    async def odd(content):
        # The SDK cannot apply a transform at another path: it answers the deny it became.
        return Outcome({"decision": "deny", "reason": "host_error:transform_invalid"}, False)

    with letters:
        letters._session.output = odd
        with pytest.raises(L.LetterRefused):
            letters.deliver("hello")
