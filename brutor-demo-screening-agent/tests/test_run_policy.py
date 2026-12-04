"""A run policy that consumes the fraud screener's outcome: the refusal
the commit gets for a stale, changed or missing screening, and what the agent
does with it. The fake gateway answers the refusal; nothing here needs a stack.

On an MCP route the gateway answers a `RUN_POLICY_DENIED` as a tool result
the model reads, not as an HTTP error: HTTP 200, a JSON-RPC `result` with
`isError: true`, the sentence as its text, the `run_requirement` member in
`structuredContent`, and the `Brutor-Run-Requirement` header (the Core
Gateway's `PolicyRefusal::mcp_response`). Every other surface answers 403
in its own envelope."""

import httpx
import pytest

from screening_agent.approvals import PendingApprovals
from screening_agent.gateway import PolicyBlocked, RunPolicyDenied
from screening_agent.graph import process_application

APP = "APP-20260923-001"
SENTENCE = ("RUN_POLICY_DENIED: Screen the application again: a recommendation needs a fresh screening "
            "of this version. (run policy 'recommend-on-fresh-screening')")


def member(reason: str, *, missing: str = "outcome", kind: str = "consumes") -> dict:
    return {"policy_id": "recommend-on-fresh-screening", "policy_version": 1,
            "kind": kind, "missing": missing, "reason": reason,
            "message": "Screen the application again: a recommendation needs a fresh screening of this version."}


def denial(reason: str, *, missing: str = "outcome", kind: str = "consumes", rpc_id: int = 1) -> httpx.Response:
    """The gateway's refusal of an MCP tools/call: a tool result, HTTP 200."""
    return httpx.Response(
        200,
        headers={"Brutor-Run-Requirement": "recommend-on-fresh-screening"},
        json={"jsonrpc": "2.0", "id": rpc_id, "result": {
            "content": [{"type": "text", "text": SENTENCE}],
            "isError": True,
            "structuredContent": {"run_requirement": member(reason, missing=missing, kind=kind)}}},
    )


def canonical_denial(reason: str) -> httpx.Response:
    """The same refusal in the canonical envelope (every surface but MCP): HTTP 403."""
    return httpx.Response(
        403,
        headers={"Brutor-Run-Requirement": "recommend-on-fresh-screening"},
        json={"error": {"code": "RUN_POLICY_DENIED", "message": SENTENCE, "run_requirement": member(reason)}},
    )


def refusing(times: int, reason: str = "expired", **kwargs):
    """An intercept that refuses the first `times` recommendation commits."""
    state = {"left": times}

    def intercept(tool, args, call):
        if tool == "applications_set_recommendation" and state["left"] > 0:
            state["left"] -= 1
            return denial(reason, **kwargs)
        return None

    return intercept


def run(settings, fake, tmp_path):
    gw = fake.gateway(settings)
    return process_application(gw, settings, PendingApprovals(tmp_path), APP)


def screenings(fake):
    return [c for c in fake.calls if c.kind == "a2a"]


def test_the_refusal_is_parsed_into_its_member(settings, fake):
    fake.intercept = refusing(1, "version_mismatch")
    gw = fake.gateway(settings)
    with pytest.raises(RunPolicyDenied) as raised:
        gw.mcp_call(settings.applications_mcp_server_id, "applications_set_recommendation", {"application_id": APP})
    denied = raised.value
    assert isinstance(denied, PolicyBlocked)
    assert (denied.kind, denied.missing, denied.reason) == ("consumes", "outcome", "version_mismatch")
    assert denied.policy_id == "recommend-on-fresh-screening" and denied.needs_fresh_outcome


def test_the_mcp_refusal_is_a_tool_result_with_its_status_header_and_sentence(settings, fake):
    fake.intercept = refusing(1, "expired")
    gw = fake.gateway(settings)
    with pytest.raises(RunPolicyDenied) as raised:
        gw.mcp_call(settings.applications_mcp_server_id, "applications_set_recommendation", {"application_id": APP})
    denied = raised.value
    assert denied.status == 200 and denied.header == "recommend-on-fresh-screening"
    assert denied.reason == "expired" and denied.needs_fresh_outcome
    assert str(denied) == SENTENCE


def test_the_canonical_403_envelope_is_a_run_policy_refusal_too(settings, fake):
    state = {"left": 1}

    def intercept(tool, args, call):
        if state["left"]:
            state["left"] -= 1
            return canonical_denial("version_mismatch")
        return None

    fake.intercept = intercept
    gw = fake.gateway(settings)
    with pytest.raises(RunPolicyDenied) as raised:
        gw.mcp_call(settings.applications_mcp_server_id, "applications_set_recommendation", {"application_id": APP})
    assert raised.value.status == 403 and raised.value.reason == "version_mismatch"


def _tool_result(text: str, structured: dict | None = None) -> httpx.Response:
    result = {"content": [{"type": "text", "text": text}], "isError": True}
    if structured is not None:
        result["structuredContent"] = structured
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})


@pytest.mark.parametrize("answer", [
    # the tool's own error
    lambda: _tool_result("application not found"),
    # a tool that merely mentions the code, without the gateway's member
    lambda: _tool_result("RUN_POLICY_DENIED: made up by the tool"),
    # the member without the gateway's sentence
    lambda: _tool_result("could not record", {"run_requirement": member("expired")}),
])
def test_a_tools_own_error_is_a_tool_error_not_a_run_policy_refusal(settings, fake, answer):
    from screening_agent.gateway import ToolError

    fake.intercept = lambda tool, args, call: answer() if tool == "applications_set_recommendation" else None
    gw = fake.gateway(settings)
    with pytest.raises(ToolError) as raised:
        gw.mcp_call(settings.applications_mcp_server_id, "applications_set_recommendation", {"application_id": APP})
    assert not isinstance(raised.value, PolicyBlocked)


def test_a_refusal_is_classified_alike_on_mcp_and_in_the_canonical_envelope(settings, fake):
    """A run policy's refusal is a governance refusal (the gateway logs it 403),
    not a tool error about the application, whatever HTTP status carried it."""
    from screening_agent.failures import classify_failure

    kinds = []
    for answer in (denial("no_event", missing="mcp:x/y", kind="requires"), canonical_denial("expired")):
        fake.intercept = lambda tool, args, call, answer=answer: answer
        gw = fake.gateway(settings)
        with pytest.raises(RunPolicyDenied) as raised:
            gw.mcp_call(settings.applications_mcp_server_id, "applications_set_recommendation",
                        {"application_id": APP})
        failure = classify_failure(raised.value)
        kinds.append((failure.failure_class, failure.kind))
    assert kinds[0] == kinds[1] == ("system", "governance_refusal")


def test_another_policy_refusal_is_not_a_missing_outcome(settings, fake):
    fake.intercept = refusing(1, "no_event", missing="mcp:brutor-demo-credit-bureau/bureau_verify_identity",
                              kind="requires")
    gw = fake.gateway(settings)
    with pytest.raises(RunPolicyDenied) as raised:
        gw.mcp_call(settings.applications_mcp_server_id, "applications_set_recommendation", {"application_id": APP})
    assert raised.value.needs_fresh_outcome is False


def test_a_plain_403_stays_a_policy_block(settings, fake):
    fake.block_tool = "applications_set_recommendation"
    gw = fake.gateway(settings)
    with pytest.raises(PolicyBlocked) as raised:
        gw.mcp_call(settings.applications_mcp_server_id, "applications_set_recommendation", {"application_id": APP})
    assert not isinstance(raised.value, RunPolicyDenied)


@pytest.mark.parametrize("reason", ["expired", "version_mismatch", "no_outcome"])
def test_one_refusal_screens_again_and_the_second_commit_passes(settings, fake, tmp_path, reason):
    fake.intercept = refusing(1, reason)
    result = run(settings, fake, tmp_path)
    assert result.state == "completed" and result.outcome == "application_processed.loan_approved"
    assert len(screenings(fake)) == 2, "the application was screened again"
    assert len(fake.recorded) == 1 and not fake.handed_off
    commits = [c for c in fake.calls if c.tool == "applications_set_recommendation"]
    assert len(commits) == 2
    assert commits[-1].headers["x-brutor-run-end"] == "completed", "the run closes on the commit that passes"


def test_the_agent_reads_the_application_again_before_it_screens_again(settings, fake, tmp_path):
    fake.intercept = refusing(1, "version_mismatch")
    run(settings, fake, tmp_path)
    tools = [c.tool for c in fake.calls if c.kind in ("mcp", "a2a")]
    first_commit = tools.index("applications_set_recommendation")
    after = tools[first_commit + 1:]
    assert after[0] == "applications_get"


def test_the_commit_carries_the_record_version_it_read(settings, fake, tmp_path):
    fake.application["version"] = 7
    run(settings, fake, tmp_path)
    assert fake.recorded[0]["args"]["application_version"] == 7


def test_a_second_refusal_hands_the_application_off(settings, fake, tmp_path):
    fake.intercept = refusing(2, "expired")
    result = run(settings, fake, tmp_path)
    assert result.state == "completed" and result.outcome == "application_processed.sent_to_manual_review"
    assert len(screenings(fake)) == 2, "screened again once, not more"
    assert not fake.recorded
    assert len(fake.handed_off) == 1 and "second screening" in fake.handed_off[0]["reason"]


def test_a_refusal_that_screening_cannot_cure_is_not_retried(settings, fake, tmp_path):
    fake.intercept = refusing(1, "no_event", missing="mcp:x/y", kind="requires")
    result = run(settings, fake, tmp_path)
    assert result.state == "errored"
    assert len(screenings(fake)) == 1 and not fake.handed_off


def test_the_member_is_found_in_every_envelope_the_gateway_answers_in():
    from screening_agent.gateway import _run_requirement

    member = {"policy_id": "p", "policy_version": 2, "kind": "consumes", "missing": "outcome", "reason": "expired",
              "message": "m", "docs_url": "https://docs.brutor.ai/x"}
    # OpenAI-shaped and coded envelopes, and an MCP result's structuredContent: under `run_requirement`
    assert _run_requirement({"error": {"code": "RUN_POLICY_DENIED", "run_requirement": member}}) == member
    assert _run_requirement({"error": "RUN_POLICY_DENIED: m", "run_requirement": member}) == member
    assert _run_requirement({"result": {"isError": True, "structuredContent": {"run_requirement": member}}}) == member
    # a google.rpc status (Gemini, A2A v1) flattens it into a typed `details` entry
    rpc = {"error": {"code": 403, "status": "PERMISSION_DENIED",
                     "details": [{"@type": "type.brutor.ai/RunRequirement", **member}]}}
    assert _run_requirement(rpc) == {"@type": "type.brutor.ai/RunRequirement", **member}
    assert _run_requirement({"error": {"code": 500}}) is None
