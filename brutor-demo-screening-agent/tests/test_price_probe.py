"""The cost probe (screening_agent/price_probe.py): what it sends and what it reports."""

import json

import httpx

from screening_agent import price_probe


class Signed:
    def __init__(self, handler):
        self.client = httpx.Client(transport=httpx.MockTransport(handler))

    def close(self):
        self.client.close()


def gateway(stop_at, seen):
    state = {"n": 0}

    def handler(request):
        body = json.loads(request.content) if request.content else {}
        seen.append((request.url.path, body.get("method"), request.headers.get("x-brutor-run-id")))
        if request.url.path == "/v1/runs":
            return httpx.Response(201, headers={"x-brutor-run-id": "brr_h0"})
        if request.url.path.endswith("/end"):
            return httpx.Response(200, json={})
        if body.get("method") == "tools/list":
            return httpx.Response(200, json={"result": {"tools": [{"name": "bureau_get_report", "_meta": {"brutor/price": {"amount": "0.0324"}}}]}})
        if body.get("params", {}).get("name") == "bureau_verify_identity":
            return httpx.Response(200, headers={"x-brutor-run-id": "brr_kyc"},
                                  json={"result": {"content": [{"type": "text", "text": "{}"}]}})
        state["n"] += 1
        if state["n"] >= stop_at:
            return httpx.Response(429, json={"error": {"message": "Refused: this run has spent $0.496800 of its $0.500000 "
                                                              "cost ceiling (max_cost_per_run_usd), and this tool call is priced at $0.032400"}})
        return httpx.Response(200, headers={"x-brutor-run-id": f"brr_h{state['n']}"}, json={"result": {}})
    return handler


def test_the_probe_calls_until_the_gateway_stops_the_run_and_ends_it(settings):
    seen = []
    settings.bureau_mcp_server_id = "mcp-b"
    out = price_probe.observe(settings, 30, Signed(gateway(4, seen)))
    assert out["statuses"] == [200, 200, 200, 429]
    assert "max_cost_per_run_usd" in out["refusal"]["error"]["message"]
    assert out["tools"][0]["_meta"]["brutor/price"]["amount"] == "0.0324"
    assert seen[-1][0].endswith("/end")  # the run is ended, not left open
    assert "error" not in out


def test_the_probe_stops_at_max_calls_when_nothing_stops_it(settings):
    settings.bureau_mcp_server_id = "mcp-b"
    out = price_probe.observe(settings, 3, Signed(gateway(99, [])))
    assert out["statuses"] == [200, 200, 200] and out["refusal"] is None


def test_the_run_declares_the_applicant_and_passes_kyc_before_the_reports(settings):
    """The demo system's data scope refuses a call whose applicant the run does not
    declare (unbound), and its run policy refuses a credit report without a KYC pass
    for the same applicant in the run: the probe declares the applicant on every call
    and verifies the applicant first; only the reports count toward the ceiling scene."""
    seen, sent = [], []
    settings.bureau_mcp_server_id = "mcp-b"
    handler = gateway(3, seen)

    def recording(request):
        sent.append(request)
        return handler(request)

    out = price_probe.observe(settings, 30, Signed(recording))
    calls = [(json.loads(r.content)["params"]["name"], r.headers.get("x-brutor-run-scope"))
             for r in sent if r.content and json.loads(r.content).get("method") == "tools/call"]
    assert calls[0] == ("bureau_verify_identity", f"applicant={price_probe.PROBE_APPLICANT}")
    assert all(c == ("bureau_get_report", f"applicant={price_probe.PROBE_APPLICANT}") for c in calls[1:])
    assert out["kyc"] == {"status": 200, "is_error": False}
    assert out["statuses"] == [200, 200, 429]


def test_a_kyc_check_that_does_not_pass_stops_the_probe(settings):
    settings.bureau_mcp_server_id = "mcp-b"
    handler = gateway(99, [])

    def refusing(request):
        body = json.loads(request.content) if request.content else {}
        if body.get("params", {}).get("name") == "bureau_verify_identity":
            return httpx.Response(403, json={"error": {"code": -32000, "message": "Data scope: refused"}})
        return handler(request)

    out = price_probe.observe(settings, 30, Signed(refusing))
    assert out["statuses"] == [] and "KYC" in out["error"]
