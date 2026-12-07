"""The run-identity probe (screening_agent/run_probe.py) against the fake
gateway: what it sends, how it judges each answer, and that it never prints a
handle unless verify.py asks for it."""

from __future__ import annotations

import json

import httpx
import pytest

from screening_agent import run_probe
from tests.fake_gateway import FakeGateway


class FakeSigned:
    """A signed client whose credential changes on refresh(), the way a new
    token exchange gives the agent a new token."""

    def __init__(self, fake: FakeGateway):
        self.token = 1
        self.refreshes = 0
        signer = self

        class Sign(httpx.Auth):
            def auth_flow(self, request):
                request.headers["Authorization"] = f"Bearer eyJ.token-{signer.token}"
                yield request

        self.client = httpx.Client(transport=fake.transport(), auth=Sign())

    def refresh(self) -> None:
        self.token += 1
        self.refreshes += 1

    def close(self) -> None:
        self.client.close()


@pytest.fixture
def probe_settings(settings):
    settings.spiffe_endpoint_socket = "unix:///run/spire/sockets/agent.sock"
    return settings


def test_the_scene_meets_every_check_on_a_gateway_that_enforces(probe_settings, fake):
    fake.protected_tools = {"applications_get"}
    signed = FakeSigned(fake)
    scene = run_probe.run(probe_settings, signed)
    assert {c.name: c.met for c in scene.checks} == {
        "run_opened": True, "first_step": True, "token_refreshed": True, "same_run_after_refresh": True,
        "run_ended": True, "protected_without_handle": True, "ungranted_system_tool": True}, \
        [c.observed for c in scene.checks]
    opening, first, second, end, refused, ungranted = fake.calls
    assert ungranted.tool == run_probe.UNGRANTED_SYSTEM_TOOL
    assert ungranted.path == f"/v1/proxy/mcp/{probe_settings.skills_mcp_server_id}"
    assert opening.kind == "run_open" and scene.root == opening.root
    # both steps joined the opened run by handle, the second under the new token
    assert first.run_id == fake.issued[opening.root][0] and second.run_id == fake.issued[opening.root][1]
    assert first.root == second.root == opening.root and {first.continuity, second.continuity} == {"handle"}
    assert first.headers["authorization"] != second.headers["authorization"] and signed.refreshes == 1
    assert first.tool == second.tool == "applications_list_pending" and first.body["params"]["arguments"] == {"limit": 1}
    assert first.headers["x-brutor-step-id"] == run_probe.STEP_ID
    # ended by the latest handle, as a probe run: cancelled, no outcome
    assert end.path == f"/v1/runs/{fake.issued[opening.root][2]}/end"
    assert fake.run_ends == [{"root": opening.root, "body": {"state": "cancelled"}}]
    # the protected action: no run header at all
    assert refused.tool == "applications_get" and "x-brutor-run-id" not in refused.headers
    assert refused.headers["x-brutor-run-scope"] == f"application={run_probe.PROBE_APPLICATION}"
    assert scene.handle == fake.issued[opening.root][2]


def test_a_gateway_that_lets_the_protected_action_through_fails_the_check(probe_settings, fake):
    scene = run_probe.run(probe_settings, FakeSigned(fake))
    [protected] = [c for c in scene.checks if c.name == "protected_without_handle"]
    assert not protected.met and "run setup.py" in protected.observed


def test_a_refused_opening_judges_the_rest_as_not_judged(probe_settings, fake):
    fake.open_failure = lambda: httpx.Response(429, json={"error": {"message": "too many open runs"}})
    scene = run_probe.run(probe_settings, FakeSigned(fake))
    by = {c.name: c for c in scene.checks}
    assert not by["run_opened"].met and "HTTP 429" in by["run_opened"].observed
    assert "not judged" in by["first_step"].observed and "not judged" in by["run_ended"].observed
    assert scene.root is None and scene.handle is None


def test_a_refresh_that_kept_the_token_is_not_a_refresh(probe_settings, fake):
    signed = FakeSigned(fake)
    signed.refresh = lambda: None
    scene = run_probe.run(probe_settings, signed)
    [refresh] = [c for c in scene.checks if c.name == "token_refreshed"]
    assert not refresh.met and "same token" in refresh.observed


@pytest.mark.parametrize("status, headers, body, problem", [
    (201, {"x-brutor-run-id": "brr_v1.k.a", "cache-control": "no-store"},
     {"run": "brr_v1.k.a", "root_task_id": "01JDQ7Z3K9M2N4P6R8T0V2X4YB", "opened_by": "first_call"}, "opened_by"),
    (201, {"x-brutor-run-id": "brr_v1.k.a"},
     {"run": "brr_v1.k.a", "root_task_id": "01JDQ7Z3K9M2N4P6R8T0V2X4YB", "opened_by": "api"}, "no-store"),
    (201, {"x-brutor-run-id": "brr_v1.k.a", "cache-control": "no-store"},
     {"run": "brr_v1.k.b", "root_task_id": "01JDQ7Z3K9M2N4P6R8T0V2X4YB", "opened_by": "api"}, "not the header"),
    (201, {"x-brutor-run-id": "01JDQ7Z3K9M2N4P6R8T0V2X4YB", "cache-control": "no-store"},
     {"run": "01JDQ7Z3K9M2N4P6R8T0V2X4YB", "root_task_id": "01JDQ7Z3K9M2N4P6R8T0V2X4YB", "opened_by": "api"}, "no run handle"),
    (201, {"x-brutor-run-id": "brr_v1.k.a", "cache-control": "no-store"},
     {"run": "brr_v1.k.a", "root_task_id": "r-1", "opened_by": "api"}, "26-character"),
])
def test_an_opening_is_judged_on_every_member(status, headers, body, problem):
    met, observed, _, _ = run_probe.judge_opened(status, headers, body)
    assert not met and problem in observed


def test_a_step_that_returns_the_same_handle_is_not_met():
    assert not run_probe.judge_step(200, {"x-brutor-run-id": "brr_v1.k.a"}, "brr_v1.k.a")[0]
    assert run_probe.judge_step(200, {"x-brutor-run-id": "brr_v1.k.b"}, "brr_v1.k.a")[0]


def test_an_end_in_another_run_is_not_one_run():
    met, observed = run_probe.judge_end(200, {"root_task_id": "R2"}, "R1")
    assert not met and "not one run" in observed


def test_the_428_must_name_the_protected_action_and_the_header():
    body = {"error": {"code": "RUN_CONTEXT_REQUIRED", "message": "RUN_CONTEXT_REQUIRED: x",
                      "run_context": {"reason": "protected_action", "action": "applications_get"}}}
    assert run_probe.judge_protected(428, {"brutor-run-context": "required"}, body)[0]
    assert not run_probe.judge_protected(428, {}, body)[0]  # no header
    qualified = json.loads(json.dumps(body))
    qualified["error"]["run_context"]["action"] = "mcp-01ABC/applications_get"  # the data-scope name
    assert run_probe.judge_protected(428, {"brutor-run-context": "required"}, qualified)[0]
    wrong = json.loads(json.dumps(body))
    wrong["error"]["run_context"]["action"] = "mcp-01ABC/bureau_get_report"
    assert not run_probe.judge_protected(428, {"brutor-run-context": "required"}, wrong)[0]
    hold = {"approval_required": True, "approval_request_id": "a"}
    assert not run_probe.judge_protected(428, {"brutor-run-context": "required"}, hold)[0]  # a hold is no run refusal
    other = json.loads(json.dumps(body))
    other["error"]["run_context"]["reason"] = "continuity_required"
    assert not run_probe.judge_protected(428, {"brutor-run-context": "required"}, other)[0]


def test_the_handle_is_printed_only_when_verify_asks(probe_settings, fake, monkeypatch, capsys):
    fake.protected_tools = {"applications_get"}
    monkeypatch.setattr(run_probe.Settings, "from_env", classmethod(lambda cls: probe_settings))
    monkeypatch.setattr(run_probe, "SignedClient", lambda s: FakeSigned(fake))
    assert run_probe.main(["--json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["met"] and doc["root"] and "handle" not in doc
    assert not any(h in json.dumps(doc) for h in fake.handles)
    assert run_probe.main(["--json", "--emit-handle"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["handle"] in fake.handles
    assert run_probe.main([]) == 0
    text = capsys.readouterr().out
    assert "✓ run_opened" in text and not any(h in text for h in fake.handles)


def test_the_probe_needs_the_workload_api(settings, monkeypatch, capsys):
    settings.spiffe_endpoint_socket = ""
    monkeypatch.setattr(run_probe.Settings, "from_env", classmethod(lambda cls: settings))
    assert run_probe.main(["--json"]) == 2
    assert "SPIFFE_ENDPOINT_SOCKET" in capsys.readouterr().err


def test_a_gateway_that_serves_an_ungranted_system_tool_fails_the_check(probe_settings, fake):
    fake.protected_tools = {"applications_get"}
    fake.ungranted_system_tools = set()
    scene = run_probe.run(probe_settings, FakeSigned(fake))
    check = {c.name: c for c in scene.checks}["ungranted_system_tool"]
    assert not check.met and "HTTP 200" in check.observed


@pytest.mark.parametrize("status, body, met", [
    (403, {"error": {"message": "agent_not_authorized: no grant"}}, True),
    (403, {"error": {"message": "autonomy_denied: x"}}, False),
    (200, {"result": {}}, False),
])
def test_the_ungranted_check_is_judged_on_status_and_code(status, body, met):
    assert run_probe.judge_ungranted(status, body)[0] is met
