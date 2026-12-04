"""The screener as a delegate of a runtime hooks `required` AI System: its host joins
the caller's run through hooks with the delegation it received, sends the run handle
(never the delegation) on its model call, and fails the delegation when the gateway
refuses a call that comes without a hooked run. A stand-in for the SDK stands in for
the package; its behaviour is the documented one."""

import json
import types

import httpx
import pytest
import respx
from starlette.testclient import TestClient

from fraud_screener import hooked
from fraud_screener.app import create_app
from tests.conftest import LLM_URL, llm_response, payload, send_body

CHAIN = {"x-brutor-delegation-chain": "signed-chain", "x-brutor-delegation-sig": "sig", "x-brutor-delegation-depth": "1"}
HANDLE = "root-of-the-callers-run"


class HookDenied(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.verdict = {"decision": "deny", "reason": reason}


def fake_sdk(deny: str | None = None):
    events = []

    class Interceptor:
        def __init__(self, **kw):
            events.append(("interceptor", kw["tenant_id"]))

        async def aclose(self):
            events.append(("closed",))

    class Session:
        def __init__(self, interceptor, **kw):
            self.kw = kw
            self.joined = {"root_task_id": HANDLE, "depth": 1}

        async def __aenter__(self):
            events.append(("startup", dict(self.kw["delegation"] or {})))
            if deny:
                raise HookDenied(deny)
            return self

        async def __aexit__(self, *exc):
            events.append(("shutdown",))

        def outbound_headers(self, headers):
            kept = {k: v for k, v in headers.items()
                    if not k.lower().startswith("x-brutor-delegation-") and k.lower() != "x-brutor-run-id"}
            return {**kept, "X-Brutor-Run-Id": HANDLE}

    sdk = types.SimpleNamespace(
        BrutorInterceptor=Interceptor, HookSession=Session, HookDenied=HookDenied,
        delegation_from_headers=lambda h: {k: v for k, v in h.items() if k.lower().startswith("x-brutor-delegation-")})
    return sdk, events


@pytest.fixture
def hooked_client(settings, monkeypatch):
    sdk, events = fake_sdk()
    monkeypatch.setenv("BRUTOR_DEMO_RUNTIME_HOOKS", "1")
    monkeypatch.setattr(hooked, "load_sdk", lambda: sdk)
    with TestClient(create_app(settings)) as c:
        yield c, events


def test_the_host_joins_with_the_delegation_it_received(hooked_client):
    client, events = hooked_client
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(LLM_URL).mock(return_value=llm_response())
        r = client.post("/message:send", json=send_body(payload()), headers=CHAIN)
    assert r.status_code == 200 and r.json()["task"]["status"]["state"] == "TASK_STATE_COMPLETED"
    startup = next(e for e in events if e[0] == "startup")
    assert startup[1] == CHAIN
    sent = route.calls.last.request.headers
    assert sent["x-brutor-run-id"] == HANDLE, "the model call is a step of the caller's run"
    assert not [k for k in sent if k.startswith("x-brutor-delegation-")], "the chain is not forwarded"
    assert [e[0] for e in events if e[0] in ("startup", "shutdown", "closed")] == ["startup", "shutdown", "closed"]


def test_without_the_variant_the_chain_goes_out_as_before(client):
    with respx.mock(assert_all_called=False) as mock:
        route = mock.post(LLM_URL).mock(return_value=llm_response())
        client.post("/message:send", json=send_body(payload()), headers=CHAIN)
    sent = route.calls.last.request.headers
    assert sent["x-brutor-delegation-chain"] == "signed-chain" and "x-brutor-run-id" not in sent


def test_a_refused_join_fails_the_delegation(settings, monkeypatch):
    sdk, events = fake_sdk(deny="delegation_target_mismatch")
    monkeypatch.setenv("BRUTOR_DEMO_RUNTIME_HOOKS", "1")
    monkeypatch.setattr(hooked, "load_sdk", lambda: sdk)
    with TestClient(create_app(settings)) as client, respx.mock(assert_all_called=False) as mock:
        route = mock.post(LLM_URL).mock(return_value=llm_response())
        r = client.post("/message:send", json=send_body(payload()), headers=CHAIN)
    task = r.json()["task"]
    assert task["status"]["state"] == "TASK_STATE_FAILED" and "metadata" not in task
    assert "delegation_target_mismatch" in task["status"]["message"]["parts"][0]["text"]
    assert not route.called and "x-brutor-outcome-id" not in r.headers
    assert ("closed",) in events


@pytest.mark.parametrize("code", ["DELEGATE_NOT_HOOKED", "RUNTIME_HOOKS_REQUIRED"])
def test_a_call_the_gateway_refuses_for_want_of_hooks_fails_the_delegation(client, code):
    refusal = httpx.Response(403, json={"error": {"code": code, "message": f"{code}: AI System requires runtime hooks"}})
    with respx.mock(assert_all_called=False) as mock:
        mock.post(LLM_URL).mock(return_value=refusal)
        r = client.post("/message:send", json=send_body(payload()), headers=CHAIN)
    task = r.json()["task"]
    assert task["status"]["state"] == "TASK_STATE_FAILED"
    assert code in json.loads(task["status"]["message"]["parts"][0]["text"])["error"]
    assert "x-brutor-outcome-id" not in r.headers


def test_another_403_still_degrades_to_heuristics(client):
    with respx.mock(assert_all_called=False) as mock:
        mock.post(LLM_URL).mock(return_value=httpx.Response(403, json={"error": "guardrail"}))
        r = client.post("/message:send", json=send_body(payload()))
    assert r.json()["task"]["status"]["state"] == "TASK_STATE_COMPLETED"


def test_hooks_requested_reads_the_switch():
    assert hooked.hooks_requested({"BRUTOR_DEMO_RUNTIME_HOOKS": "1"}) and not hooked.hooks_requested({})
    assert not hooked.hooks_requested({"BRUTOR_DEMO_RUNTIME_HOOKS": "0"})
