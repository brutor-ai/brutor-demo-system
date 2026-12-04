"""The run-policy probe (screening_agent/run_policy_probe.py): what it sends for each
scene and what it reports. It judges nothing; verify.py does."""

import json

import httpx
import pytest

from screening_agent import run_policy_probe as probe

A, B = "CUST-483920", "CUST-483921"


class Signed:
    def __init__(self, handler):
        self.client = httpx.Client(transport=httpx.MockTransport(handler))

    def close(self):
        self.client.close()


def gateway(seen, refuse=lambda n, args: None, sse=False):
    """The gateway as the demo sees it: opens a run, answers MCP calls, refuses as asked."""
    state = {"n": 0}

    def handler(request):
        body = json.loads(request.content) if request.content else {}
        path = request.url.path
        if path == "/v1/runs":
            return httpx.Response(201, headers={"x-brutor-run-id": "brr_h0", "cache-control": "no-store"},
                                  json={"run": "brr_h0", "root_task_id": "01HXROOT", "opened_by": "api"})
        if path.endswith("/end"):
            seen.append(("end", path, body))
            return httpx.Response(200, json={"state": "cancelled"})
        params = body["params"]
        args = params["arguments"]
        seen.append((params["name"], args, dict(request.headers)))
        state["n"] += 1
        refusal = refuse(state["n"], args)
        if refusal:
            payload = {"jsonrpc": "2.0", "id": 1, "result": {
                "content": [{"type": "text", "text": refusal["text"]}], "isError": True,
                "structuredContent": {"run_requirement": refusal["member"]}}}
            headers = {"brutor-run-requirement": refusal["member"]["policy_id"]}
        else:
            payload = {"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "{}"}],
                                                              "structuredContent": {"verified": True}}}
            headers = {"x-brutor-run-id": f"brr_h{state['n']}"}
        if sse:
            return httpx.Response(200, headers={**headers, "content-type": "text/event-stream"},
                                  content=f"event: message\ndata: {json.dumps(payload)}\n\n".encode())
        return httpx.Response(200, headers=headers, json=payload)
    return handler


MEMBER = {"policy_id": "credit-report-after-kyc", "policy_version": 2, "kind": "requires", "reason": "no_event",
          "missing": "mcp:brutor-demo-credit-bureau/bureau_verify_identity", "message": "Verify first."}


def refuse_report(n, args):
    return {"text": "RUN_POLICY_DENIED: Verify first. (run policy 'credit-report-after-kyc')", "member": MEMBER} \
        if "full_name" not in args else None


@pytest.fixture
def cfg(settings):
    settings.bureau_mcp_server_id = "mcp-b"
    return settings


def test_the_scenes_are_the_four_of_the_demo():
    assert {k: [(t, a) for t, a, _ in v] for k, v in probe.SCENES.items()} == {
        "normal": [("bureau_verify_identity", A), ("bureau_get_report", A)],
        "skip_kyc": [("bureau_get_report", A)],
        "other_applicant": [("bureau_verify_identity", A), ("bureau_get_report", B)],
        "invalidated": [("bureau_verify_identity", A), ("bureau_verify_identity", A), ("bureau_get_report", A)],
    }


def test_the_failed_verification_of_the_invalidated_scene_is_an_invalid_input():
    first, second, _ = probe.SCENES["invalidated"]
    assert first[2] is True and second[2] is False
    assert probe.kyc_arguments(A, True)["date_of_birth"] == "1985-04-12"
    assert probe.kyc_arguments(A, False)["date_of_birth"] != "1985-04-12"


def test_a_scene_runs_in_one_run_with_the_handle_echoed_and_the_scope_declaring_both_applicants(cfg):
    seen = []
    out = probe.observe(cfg, "other_applicant", Signed(gateway(seen, refuse_report)))
    calls = [s for s in seen if s[0] != "end"]
    assert [c[0] for c in calls] == ["bureau_verify_identity", "bureau_get_report"]
    assert calls[0][2]["x-brutor-run-id"] == "brr_h0" and calls[1][2]["x-brutor-run-id"] == "brr_h1"
    for call in calls:
        assert call[2]["x-brutor-run-scope"] == f"applicant={A},{B}"
    assert calls[1][1] == {"applicant_id": B}
    assert out["root"] == "01HXROOT" and out["scene"] == "other_applicant" and "error" not in out
    assert seen[-1][0] == "end" and seen[-1][2] == {"state": "cancelled"}  # the run is ended


def test_it_reports_the_refusal_as_the_gateway_answered_it(cfg):
    out = probe.observe(cfg, "skip_kyc", Signed(gateway([], refuse_report)))
    (call,) = out["calls"]
    assert call["status"] == 200 and call["is_error"] is True and call["tool"] == "bureau_get_report"
    assert call["text"].startswith("RUN_POLICY_DENIED: ")
    assert call["header"] == "credit-report-after-kyc" and call["run_requirement"]["reason"] == "no_event"


def test_it_reads_an_event_stream_answer_too(cfg):
    out = probe.observe(cfg, "skip_kyc", Signed(gateway([], refuse_report, sse=True)))
    assert out["calls"][0]["is_error"] is True and out["calls"][0]["run_requirement"]["policy_id"]


def test_an_allowed_call_has_no_requirement(cfg):
    out = probe.observe(cfg, "normal", Signed(gateway([])))
    assert [c["is_error"] for c in out["calls"]] == [False, False]
    assert all(c["run_requirement"] is None and c["header"] is None for c in out["calls"])


def test_it_stops_at_an_unexpected_refusal_and_still_ends_the_run(cfg):
    seen = []
    out = probe.observe(cfg, "invalidated", Signed(gateway(seen, lambda n, a: refuse_report(n, {}) if n == 1 else None)))
    assert len(out["calls"]) == 1 and seen[-1][0] == "end"


def test_an_http_error_is_reported_with_its_status(cfg):
    def handler(request):
        if request.url.path == "/v1/runs":
            return httpx.Response(201, headers={"x-brutor-run-id": "brr_h0"}, json={"root_task_id": "01HXROOT"})
        if request.url.path.endswith("/end"):
            return httpx.Response(200, json={})
        return httpx.Response(503, headers={"retry-after": "1"}, json={"error": {"code": "RUN_HISTORY_UNAVAILABLE", "message": "m"}})
    out = probe.observe(cfg, "skip_kyc", Signed(handler))
    assert out["calls"][0]["status"] == 503 and out["calls"][0]["is_error"] is False
    assert "RUN_HISTORY_UNAVAILABLE" in out["calls"][0]["text"]


def test_a_run_that_does_not_open_is_an_error_not_a_scene(cfg):
    out = probe.observe(cfg, "normal", Signed(lambda r: httpx.Response(401, json={})))
    assert "did not open" in out["error"] and out["calls"] == []


def test_an_unknown_scene_is_refused():
    with pytest.raises(ValueError):
        probe.observe(None, "nope")
