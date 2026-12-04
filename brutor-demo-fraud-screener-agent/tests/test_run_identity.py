"""Run identity for a delegate: the fraud screener joins the caller's run
through the delegation chain, never through a handle; the handle the gateway
returns to it is neither sent on nor logged; and the stolen-handle probe
(fraud_screener/run_probe.py) judges the gateway's refusal of another
principal's handle."""

from __future__ import annotations

import io
import json
import logging

import httpx
import pytest
import respx
from fraud_screener import run_probe
from fraud_screener.config import Settings
from fraud_screener.logs import HandleRedactor, install_handle_redactor

from tests.conftest import (
    CALLER_RUN_HANDLE,
    LLM_URL,
    llm_response,
    payload,
    send_body,
    verdict_of,
)

CHAIN = {
    "x-brutor-delegation-root": "01JDQ7Z3K9M2N4P6R8T0V2X4YB",
    "x-brutor-delegation-parent": "01JDQ7Z3K9M2N4P6R8T0V2X4YC",
    "x-brutor-delegation-depth": "1",
    "x-brutor-delegation-sig": "sig.VALUE==",
}


def test_the_screener_never_echoes_a_handle_it_was_given(client, caplog):
    """Two tasks in a row: the first answer carried a handle; the second model
    call still carries the chain and no run header. Every logger at DEBUG,
    through the redactor: no line names the handle."""
    caplog.set_level(logging.DEBUG)
    caplog.handler.addFilter(HandleRedactor())
    with respx.mock(assert_all_called=True) as mock:
        route = mock.post(LLM_URL).mock(return_value=llm_response())
        for _ in range(2):
            r = client.post("/message:send", json=send_body(payload()), headers=CHAIN)
            assert verdict_of(r)["verdict"] == "clear"
    for call in route.calls:
        sent = {k.lower(): v for k, v in call.request.headers.items()}
        assert "x-brutor-run-id" not in sent
        assert sent["x-brutor-delegation-sig"] == CHAIN["x-brutor-delegation-sig"]
    assert route.calls[0].response.headers["x-brutor-run-id"] == CALLER_RUN_HANDLE
    assert CALLER_RUN_HANDLE not in caplog.text


def test_a_callers_handle_is_never_forwarded(client):
    with respx.mock(assert_all_called=True) as mock:
        route = mock.post(LLM_URL).mock(return_value=llm_response())
        client.post("/message:send", json=send_body(payload()), headers={**CHAIN, "x-brutor-run-id": CALLER_RUN_HANDLE})
    assert "x-brutor-run-id" not in {k.lower() for k in route.calls[0].request.headers}


def test_the_redactor_masks_a_handle_in_any_record():
    root = logging.getLogger("redactor-test")
    root.propagate = False
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root.addHandler(handler)
    try:
        install_handle_redactor(root)
        install_handle_redactor(root)  # idempotent
        assert sum(isinstance(f, HandleRedactor) for f in handler.filters) == 1
        root.warning("receive_response_headers.complete return_value=%s",
                     [(b"x-brutor-run-id", CALLER_RUN_HANDLE.encode())])
        root.warning("plain %s", "line")
    finally:
        root.removeHandler(handler)
    assert CALLER_RUN_HANDLE not in stream.getvalue() and "<run handle>" in stream.getvalue()
    assert "plain line" in stream.getvalue()


# --------------------------------------------------------------------------- #
# The stolen-handle probe
# --------------------------------------------------------------------------- #
STOLEN = "brr_v1.k1.SGFuZGxlT2ZUaGVTY3JlZW5pbmdBZ2VudA"


def mismatch(member: bool = True) -> httpx.Response:
    error = {"message": "RUN_PRINCIPAL_MISMATCH: This run handle was issued to another caller; "
                        "open your own run with POST /v1/runs",
             "type": "permission_error", "code": "RUN_PRINCIPAL_MISMATCH"}
    if member:
        error["run_context"] = {"reason": "principal_mismatch"}
    return httpx.Response(403, headers={"brutor-run-context": "mismatch"} if member else {}, json={"error": error})


@pytest.fixture
def probe_settings():
    return Settings(gateway_mtls_url="https://core.test:8443", tenant_id="default", classifier_model="gpt-5.2")


def _client(handler):
    seen = []

    def record(request):
        seen.append(request)
        return handler(request)

    return httpx.Client(transport=httpx.MockTransport(record)), seen


def test_a_gateway_that_refuses_the_stolen_handle_meets_both_checks(probe_settings):
    client, seen = _client(lambda r: mismatch(member=r.method == "POST"))
    checks = run_probe.run(probe_settings, STOLEN, client=client)
    assert [(c.name, c.met) for c in checks] == [("stolen_handle_on_a_call", True), ("stolen_handle_on_the_run", True)]
    call, read = seen
    assert call.url.path == "/v1/proxy/llm/chat/completions" and call.headers["x-brutor-run-id"] == STOLEN
    assert "authorization" not in {k.lower() for k in call.headers}  # the certificate is the credential
    assert not any(k.lower().startswith("x-brutor-delegation-") for k in call.headers)
    assert read.method == "GET" and read.url.path == f"/v1/runs/{STOLEN}"
    assert not any(STOLEN in c.observed for c in checks)


@pytest.mark.parametrize("answer, why", [
    (lambda r: httpx.Response(200, json={"choices": []}), "accepted"),
    (lambda r: httpx.Response(403, json={"error": {"message": "Blocked by guardrail"}}), "sentence not starting"),
    (lambda r: mismatch(member=False), "Brutor-Run-Context: -"),
])
def test_anything_but_the_mismatch_refusal_fails_the_call_check(probe_settings, answer, why):
    client, _ = _client(answer)
    [call, _] = run_probe.run(probe_settings, STOLEN, client=client)
    assert not call.met and why in call.observed


@pytest.mark.parametrize("text, handle", [
    (STOLEN + "\n", STOLEN),
    ("  " + STOLEN + "  ", STOLEN),
    ("", None),
    ("01JDQ7Z3K9M2N4P6R8T0V2X4YB", None),
    ("brr_v1.k1.a b", None),
    ("brr_" + "a" * 2045, None),
    ("brr_v1.k1.a\nbrr_v1.k1.b", None),
])
def test_the_handle_is_read_from_standard_input_only_when_it_is_one(text, handle):
    assert run_probe.read_handle(text) == handle


def test_no_handle_on_standard_input_is_a_probe_that_cannot_run(capsys):
    assert run_probe.main(["--json"], stdin=io.StringIO("")) == 2
    assert "no run handle on standard input" in capsys.readouterr().err


def test_the_probe_prints_its_checks_and_never_the_handle(probe_settings, monkeypatch, capsys):
    client, _ = _client(lambda r: mismatch(member=r.method == "POST"))
    monkeypatch.setattr(run_probe.Settings, "from_env", classmethod(lambda cls: probe_settings))
    real_run = run_probe.run
    monkeypatch.setattr(run_probe, "run", lambda s, h: real_run(s, h, client=client))
    assert run_probe.main(["--json"], stdin=io.StringIO(STOLEN)) == 0
    out = capsys.readouterr().out
    doc = json.loads(out)
    assert doc["probe"] == "fraud_screener.run_identity" and doc["met"] is True
    assert STOLEN not in out
