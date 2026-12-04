"""The run handle: kept from every answer, echoed on the run's next call,
opened with POST /v1/runs, and never written to a log.

The gateway returns a fresh opaque handle (`brr_v1.<kid>.<sealed>`) on every
governed answer. The client keeps the latest and sends it as x-brutor-run-id on
the run's next call; before it holds one, the agent's own run id names the run
(the tick run) or the run is opened first (every run whose first call is a
protected action). A 428 RUN_CONTEXT_REQUIRED on a run that holds no handle
opens the run and sends the call once more; a 403 RUN_PRINCIPAL_MISMATCH is a
run refusal of its own (system/run_context).
"""

from __future__ import annotations

import logging

import httpx
import pytest

from screening_agent.approvals import PendingApprovals
from screening_agent.failures import classify_failure
from screening_agent.gateway import (
    HANDLE_MAX,
    Gateway,
    GatewayError,
    HeldRun,
    PolicyBlocked,
    RunContext,
    RunContextRefused,
    RunContextRequired,
    install_handle_redactor,
    is_handle,
    redact_handle,
    refusal_code,
    run_context_refusal,
)
from screening_agent.graph import process_application
from screening_agent.scheduler import RetryTracker, Scheduler
from tests.fake_gateway import run_context_required, run_principal_mismatch

MSGS = [{"role": "system", "content": "You are the risk classification step. Respond with JSON."},
        {"role": "user", "content": "classify"}]


def _list(gw, settings, **kw):
    return gw.mcp_call(settings.applications_mcp_server_id, "applications_list_pending", {"limit": 1},
                       step_id="poll_pending", **kw)


# --------------------------------------------------------------------------- #
# What a handle is to the client
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("value, ok", [
    ("brr_v1.k3.8kHq2Yb0cJ5xVb1mLwqQe7Zr0n9PtAa4sXyUdF3gKhI", True),
    ("brr_" + "a" * (HANDLE_MAX - 4), True),
    ("brr_" + "a" * (HANDLE_MAX - 3), False),  # over the gateway's limit
    ("01JDQ7Z3K9M2N4P6R8T0V2X4YB", False),  # a raw root (a caller with no principal) is no handle
    ("bds-APP-1-X", False),
    ("brr_v1.k3.abc def", False),
    ("brr_v1.k3.abc\r\nX-Injected: 1", False),
    ("brr_v1.k3.ünicode", False),
    ("", False),
    (None, False),
])
def test_what_the_client_keeps_as_a_handle(value, ok):
    assert is_handle(value) is ok


def test_an_own_run_id_never_looks_like_a_handle():
    with pytest.raises(ValueError, match="must not start"):
        RunContext(run_id="brr_v1.mine")


def test_the_run_header_is_the_own_id_until_a_handle_then_always_the_latest_handle():
    ctx = RunContext(run_id="bds-tick-01ARZ3NDEKTSV4RRFFQ69G5FAV")
    assert ctx.run_header() == "bds-tick-01ARZ3NDEKTSV4RRFFQ69G5FAV"
    assert not ctx.keep("01JDQ7Z3K9M2N4P6R8T0V2X4YB") and ctx.run_header() == ctx.run_id
    assert ctx.keep("brr_v1.k1.first", now=10.0)
    assert ctx.run_header() == "brr_v1.k1.first" and ctx.handle_received_at == 10.0
    assert ctx.keep("brr_v1.k1.second", now=11.0) and ctx.run_header() == "brr_v1.k1.second"
    # an answer without a handle keeps the latest one
    assert not ctx.keep(None) and ctx.run_header() == "brr_v1.k1.second"


def test_a_resumed_run_sends_nothing_until_it_holds_a_handle():
    ctx = RunContext(run_id="bds-APP-1-X", asserted=False)
    assert ctx.run_header() is None
    ctx.keep("brr_v1.k1.h")
    assert ctx.run_header() == "brr_v1.k1.h"


def test_the_handle_is_never_in_the_contexts_repr_or_label():
    ctx = RunContext(run_id="bds-APP-1-X")
    ctx.keep("brr_v1.k1.DONOTLOG")
    ctx.root = "01JDQ7Z3K9M2N4P6R8T0V2X4YB"
    for text in (repr(ctx), str(ctx), ctx.label(), repr(ctx.held())):
        assert "DONOTLOG" not in text
    assert ctx.label() == "bds-APP-1-X root=01JDQ7Z3K9M2N4P6R8T0V2X4YB"
    assert redact_handle("failed for /v1/runs/brr_v1.k1.DONOTLOG/end", ctx.handle) == "failed for /v1/runs/<run handle>/end"


# --------------------------------------------------------------------------- #
# Keep and echo, on every surface
# --------------------------------------------------------------------------- #
def test_every_call_echoes_the_handle_the_previous_answer_returned(settings, fake):
    gw = fake.gateway(settings)
    with gw.run("bds-tick-X") as ctx:
        _list(gw, settings)
        gw.llm("gpt-5.2", MSGS, api="chat", step_id="assess")
        gw.llm("gpt-5.2", MSGS, api="responses", step_id="assess")
        gw.a2a_delegate("agentcard-fraud", "screening.fraud_sanctions",
                        {"full_name": "M", "bureau": {}}, step_id="assess")
        _list(gw, settings)
        root = fake.calls[0].root
        assert ctx.handle == fake.issued[root][-1]
    sent = [c.run_id for c in fake.calls]
    assert sent[0] == "bds-tick-X"  # the own id names the run on its first call only
    assert sent[1:] == fake.issued[root][:4]
    assert {c.root for c in fake.calls} == {root}
    assert [c.continuity for c in fake.calls] == ["asserted"] + ["handle"] * 4


def test_a_hold_and_a_refusal_still_return_the_runs_handle(settings, fake):
    """A 202 hold and a 403 guardrail are answers of the run: their handle is kept."""
    fake.approval_rule = lambda args: True
    fake.block_tool = "applications_get"
    gw = fake.gateway(settings)
    with gw.run("bds-APP-1-X") as ctx:
        with pytest.raises(PolicyBlocked):
            gw.mcp_call(settings.applications_mcp_server_id, "applications_get", {"application_id": "A"}, step_id="gather")
        after_refusal = ctx.handle
        assert after_refusal == fake.issued[fake.calls[-1].root][-1]
        with pytest.raises(Exception) as held:
            gw.mcp_call(settings.applications_mcp_server_id, "applications_set_recommendation",
                        {"application_id": "A", "recommendation": "decline", "amount_eur": 1}, step_id="decide")
        assert type(held.value).__name__ == "ApprovalRequired"
        assert fake.calls[-1].run_id == after_refusal and ctx.handle != after_refusal


def test_an_outage_keeps_the_last_handle(settings, fake):
    gw = fake.gateway(settings)
    with gw.run("bds-tick-X") as ctx:
        _list(gw, settings)
        kept = ctx.handle
        fake.down = True
        with pytest.raises(GatewayError):
            _list(gw, settings)
        assert ctx.handle == kept


# --------------------------------------------------------------------------- #
# POST /v1/runs
# --------------------------------------------------------------------------- #
def test_opening_a_run_takes_its_handle_before_the_first_call(settings, fake, caplog):
    caplog.set_level(logging.DEBUG)
    gw = fake.gateway(settings)
    with gw.run("bds-APP-1-X", scope={"application": "A"}) as ctx:
        gw.open_run()
        [opening] = fake.calls
        assert opening.method == "POST" and opening.path == "/v1/runs" and not opening.body
        assert "x-brutor-run-id" not in opening.headers and "x-brutor-run-scope" not in opening.headers
        assert ctx.opened and ctx.root == opening.root and ctx.handle == fake.issued[opening.root][0]
        gw.mcp_call(settings.applications_mcp_server_id, "applications_get", {"application_id": "APP-20260923-001"},
                    step_id="gather")
    first = fake.calls[1]
    assert first.run_id == fake.issued[opening.root][0] and first.continuity == "handle"
    assert first.headers["x-brutor-run-scope"] == "application=A"
    assert f"root={opening.root}" in caplog.text
    assert not any(h in caplog.text for h in fake.handles)


def test_a_run_is_opened_once_and_before_its_first_call(settings, fake):
    gw = fake.gateway(settings)
    with pytest.raises(ValueError):
        gw.open_run()  # outside a run
    with gw.run("bds-tick-X"):
        _list(gw, settings)
        with pytest.raises(ValueError, match="already under way"):
            gw.open_run()


@pytest.mark.parametrize("answer, error, status", [
    (lambda: httpx.Response(429, json={"error": {"message": "This principal has started 200 runs in the last 3600 seconds"}}),
     GatewayError, 429),
    (lambda: httpx.Response(503, json={"error": {"message": "RUN_ADMISSION_UNAVAILABLE: The run could not be admitted"}}),
     GatewayError, 503),
    (lambda: httpx.Response(403, json={"error": {"message": "RUN_PRINCIPAL_REQUIRED: Opening a run needs a caller with a stable identity",
                                                  "type": "permission_error", "code": "RUN_PRINCIPAL_REQUIRED"}}),
     RunContextRefused, 403),
    (lambda: httpx.Response(201, json={"run": "brr_v1.fk.x", "root_task_id": "R"}), GatewayError, 201),  # no header
    (lambda: httpx.Response(201, headers={"x-brutor-run-id": "brr_v1.fk.a"}, json={"run": "brr_v1.fk.b"}),
     GatewayError, 201),  # header and body disagree
    (lambda: httpx.Response(200, headers={"x-brutor-run-id": "brr_v1.fk.a"}, json={"run": "brr_v1.fk.a"}),
     GatewayError, 200),  # not 201
])
def test_an_opening_the_gateway_refuses_or_garbles_is_an_error(settings, fake, answer, error, status):
    fake.open_failure = answer
    gw = fake.gateway(settings)
    with gw.run("bds-APP-1-X") as ctx:
        with pytest.raises(error) as raised:
            gw.open_run()
        assert raised.value.status == status
        assert ctx.handle is None and not ctx.opened


def test_a_screening_that_cannot_open_its_run_errors_without_a_call(settings, fake, tmp_path):
    fake.open_failure = lambda: httpx.Response(429, json={"error": {"message": "too many open runs"}})
    result = process_application(fake.gateway(settings), settings, PendingApprovals(tmp_path), "APP-20260923-001")
    assert result.state == "errored" and result.failure.label() == "system/rate_limited"
    assert [c.kind for c in fake.calls] == ["run_open"] and fake.run_ends == []


# --------------------------------------------------------------------------- #
# 428 RUN_CONTEXT_REQUIRED and 403 RUN_PRINCIPAL_MISMATCH
# --------------------------------------------------------------------------- #
def test_a_protected_first_call_opens_the_run_and_is_sent_once_more(settings, fake):
    fake.protected_tools = {"applications_list_pending"}
    gw = fake.gateway(settings)
    with gw.run("bds-tick-X") as ctx:
        _list(gw, settings)
        assert ctx.opened
    refused, opening, sent = fake.calls
    assert refused.run_id == "bds-tick-X" and refused.continuity == "asserted"
    assert opening.kind == "run_open"
    assert sent.run_id == fake.issued[opening.root][0] and sent.continuity == "handle"
    assert refused.headers["x-brutor-turn-id"] == sent.headers["x-brutor-turn-id"] == "t1"


def test_a_run_that_requires_continuity_everywhere_is_opened_by_its_first_call(settings, fake):
    """The scheduler's tick under `required`: every call needs a handle."""
    fake.continuity_required = True
    fake.statuses["APP-20260923-001"] = "screened"
    gw = fake.gateway(settings)
    summary = Scheduler(settings, gw, PendingApprovals(settings.data_dir), RetryTracker(settings.data_dir)).tick()
    assert summary["tick_outcome"] == "no_applications_available" and "error" not in summary
    kinds = [(c.kind, c.continuity) for c in fake.calls]
    assert kinds == [("mcp", "asserted"), ("run_open", None), ("mcp", "handle"), ("mcp", "handle")]


def test_a_refusals_handle_is_never_kept(settings, fake):
    fake.protected_tools = {"applications_get"}
    gw = fake.gateway(settings)

    def refusal_with_a_handle(request):
        if request.url.path.startswith("/v1/proxy/"):
            fake.calls.append(None)
            response = run_context_required("applications_get", "asserted")
            response.headers["x-brutor-run-id"] = "brr_v1.fk.ofarefusedcall"
            return response
        return fake.handler(request)

    gw.http = httpx.Client(transport=httpx.MockTransport(refusal_with_a_handle))
    with gw.run("bds-APP-1-X") as ctx:
        with pytest.raises(RunContextRequired):
            gw.mcp_call(settings.applications_mcp_server_id, "applications_get", {"application_id": "A"}, step_id="g")
        # the refusal opened the run and the resend was refused again: no loop, no foreign handle
        assert ctx.opened and ctx.handle != "brr_v1.fk.ofarefusedcall"
    assert fake.calls.count(None) == 2


@pytest.mark.parametrize("ctx_kwargs, handle", [
    ({}, "brr_v1.k1.kept"),  # a handle that no longer opens: the run is not silently split
    ({"asserted": False}, None),  # an approved retry: the token names the held run
])
def test_a_428_the_client_cannot_satisfy_is_raised(settings, fake, ctx_kwargs, handle):
    fake.protected_tools = {"applications_get"}
    gw = fake.gateway(settings)
    with gw.run("bds-APP-1-X", resume=HeldRun("bds-APP-1-X") if ctx_kwargs else None) as ctx:
        if handle:
            ctx.keep(handle)  # not one the fake issued: treated as absent, minted
        with pytest.raises(RunContextRequired) as refused:
            gw.mcp_call(settings.applications_mcp_server_id, "applications_get", {"application_id": "A"}, step_id="g")
        assert not ctx.opened and refused.value.reason == "protected_action"
    assert "run_open" not in [c.kind for c in fake.calls]
    assert classify_failure(refused.value).label() == "system/run_context"


def test_another_callers_handle_is_a_run_refusal(settings, fake):
    gw = fake.gateway(settings)
    with gw.run("bds-APP-1-X") as ctx:
        ctx.keep(fake.foreign_handle)
        with pytest.raises(RunContextRefused) as refused:
            gw.llm("gpt-5.2", MSGS, api="chat", step_id="assess")
    assert refused.value.code == "RUN_PRINCIPAL_MISMATCH" and refused.value.status == 403
    assert refused.value.reason == "principal_mismatch"
    assert str(refused.value).startswith("RUN_PRINCIPAL_MISMATCH: This run handle was issued to another caller")
    assert classify_failure(refused.value).label() == "system/run_context"


def test_run_refusals_are_told_apart_from_holds_and_policy():
    assert refusal_code(run_principal_mismatch().json()) == "RUN_PRINCIPAL_MISMATCH"
    assert refusal_code({"error": {"message": "RUN_CONTEXT_REQUIRED: ..."}}) == "RUN_CONTEXT_REQUIRED"
    google = {"error": {"status": "FAILED_PRECONDITION", "message": "RUN_CONTEXT_REQUIRED: x",
                        "details": [{"@type": "type.brutor.ai/RunContext", "reason": "continuity_required"}]}}
    assert run_context_refusal(428, google).reason == "continuity_required"
    # a 428 approval hold and a 403 guardrail are not run refusals
    assert run_context_refusal(428, {"approval_required": True, "approval_request_id": "a"}) is None
    assert run_context_refusal(403, {"error": "guardrail_blocked"}) is None
    assert run_context_refusal(200, run_principal_mismatch().json()) is None


# --------------------------------------------------------------------------- #
# Never logged
# --------------------------------------------------------------------------- #
def test_no_handle_reaches_a_log_line_over_a_whole_screening(settings, fake, tmp_path, caplog):
    """Every logger at DEBUG, the libraries' included (the OpenAI SDK logs
    request headers, httpx the URL): through the redactor the agent installs on
    its handlers, no line carries a handle."""
    caplog.set_level(logging.DEBUG)
    root = logging.getLogger()
    redactor = install_handle_redactor(root)
    caplog.handler.addFilter(redactor)
    fake.approval_rule = lambda args: args["recommendation"] == "decline"
    fake.fraud_verdict = "hit"
    gw = fake.gateway(settings)
    store = PendingApprovals(tmp_path)
    result = process_application(gw, settings, store, "APP-20260923-001")
    assert result.outcome == "application_processed.held_for_underwriter"
    [entry] = store.all()
    fake.approval_statuses[entry["approval_id"]] = {"status": "approved", "approval_token": "tok"}
    fake.fail_a2a = True
    from screening_agent.approvals import resolve_pending

    resolve_pending(gw, settings, store)
    fake.application["status"] = "received"
    process_application(gw, settings, store, "APP-20260923-001")  # errors at the delegation, closed by handle
    assert fake.handles and fake.run_ends
    logged = caplog.text + " ".join(r.getMessage() for r in caplog.records)
    leaked = [h for h in fake.handles if h in logged]
    assert leaked == []
    assert "<run handle>" in caplog.text  # the libraries did try to log them
    assert f"root={result.root}" in caplog.text  # the run is named by its id and root instead


def test_the_end_route_error_is_logged_without_the_handle(settings, fake, caplog):
    gw = fake.gateway(settings)
    with gw.run("bds-APP-1-X") as ctx:
        ctx.keep("brr_v1.fk.notissued")
        assert gw.end_run("errored") is False  # 404: not a handle this caller holds
    assert "rejected: 404" in caplog.text and "notissued" not in caplog.text


def test_a_request_error_naming_the_url_is_logged_without_the_handle(settings, caplog):
    def boom(request):
        raise httpx.ConnectError(f"cannot reach {request.url}")

    gw = Gateway(settings, http=httpx.Client(transport=httpx.MockTransport(boom)))
    with gw.run("bds-APP-1-X") as ctx:
        ctx.keep("brr_v1.fk.inthepath")
        assert gw.end_run("errored") is False
    assert "inthepath" not in caplog.text and "<run handle>" in caplog.text


def test_the_redactor_masks_any_handle_in_any_record():
    from screening_agent.gateway import HandleRedactor

    record = logging.LogRecord("httpx", logging.INFO, __file__, 1, 'HTTP Request: POST %s "%s"',
                               ("http://core:8100/v1/runs/brr_v1.k-3.Qm9v_x-Y/end", "HTTP/1.1 200 OK"), None)
    assert HandleRedactor().filter(record)
    assert record.getMessage() == 'HTTP Request: POST http://core:8100/v1/runs/<run handle>/end "HTTP/1.1 200 OK"'
    plain = logging.LogRecord("x", logging.INFO, __file__, 1, "run=%s", ("bds-APP-1",), None)
    assert HandleRedactor().filter(plain) and plain.getMessage() == "run=bds-APP-1"


def test_the_agent_installs_the_redactor_on_its_handlers(settings, fake, tmp_path, monkeypatch):
    from screening_agent import __main__ as cli
    from screening_agent.gateway import HandleRedactor

    root = logging.getLogger()
    handler = logging.StreamHandler()
    root.addHandler(handler)
    try:
        for name, value in {"BRUTOR_CREDENTIAL": "api_key", "BRUTOR_API_KEY": settings.api_key, "DATA_DIR": str(tmp_path),
                            "APPLICATIONS_MCP_SERVER_ID": "mcp-apps", "BUREAU_MCP_SERVER_ID": "mcp-bureau",
                            "FRAUD_CARD_ID": "agentcard-fraud", "BRUTOR_GATEWAY_URL": "http://gateway.test"}.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setattr(cli, "Gateway", lambda s: fake.gateway(s))
        cli.main(["--application", "APP-20260923-001"])
        assert any(isinstance(f, HandleRedactor) for f in handler.filters)
    finally:
        root.removeHandler(handler)
