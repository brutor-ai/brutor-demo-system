"""The mutual-TLS scene: the fraud screener's model call goes over the gateway's
mTLS listener with its X.509-SVID as the only credential (no Authorization
header), through one long-lived client built on the SDK's TLS context; and
mtls_probe.py judges the gateway's answers (a certificate call, a JWT-SVID on
the plain listener, a handshake without a certificate, the bundles' state)
from what came back, against real local TLS servers."""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import httpx
import pytest
import respx
from starlette.testclient import TestClient

from fraud_screener import mtls_probe
from fraud_screener.app import create_app
from fraud_screener.config import Settings
from fraud_screener.credential import CredentialError, MutualTls, Svid, WorkloadToken, from_settings
from tests.conftest import llm_response, payload, send_body, verdict_of
from tests.tls_fixtures import AGENT_SPIFFE_ID, GATEWAY_SPIFFE_ID, Pki, serve

MTLS_URL = "https://core.test:8443"


class FakeAdapter(httpx.Auth):
    """What the SDK's httpx_auth() does with mtls=True and no exchange: it adds
    the tenant and no credential header."""

    def auth_flow(self, request):
        request.headers["X-Tenant-ID"] = "default"
        yield request


class FakeWorkloadAuth:
    """Stands in for brutor.auth.WorkloadAuth(mtls=True): the kwargs it was
    made with, one TLS context, the adapter; counts how often it was made."""

    made: list[dict] = []

    def __init__(self, context=None, fail=None, **kwargs):
        if fail:
            raise fail
        FakeWorkloadAuth.made.append(kwargs)
        self.context = context
        self.closed = False

    def ssl_context(self):
        import ssl

        return self.context or ssl.create_default_context()

    def httpx_auth(self):
        return FakeAdapter()

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def _reset():
    FakeWorkloadAuth.made = []


def mtls_settings(settings: Settings) -> Settings:
    settings.credential = "mtls"
    settings.gateway_mtls_url = MTLS_URL
    settings.spiffe_endpoint_socket = "unix:///run/spire/sockets/api.sock"
    return settings


# --------------------------------------------------------------------------- #
# Settings and the credential
# --------------------------------------------------------------------------- #
def test_mtls_is_the_default_and_names_the_listener(monkeypatch):
    for name in ("BRUTOR_CREDENTIAL", "BRUTOR_GATEWAY_MTLS_URL", "BRUTOR_GATEWAY_SPIFFE_ID"):
        monkeypatch.delenv(name, raising=False)
    s = Settings.from_env()
    assert s.credential == "mtls"
    assert s.gateway_mtls_url == "https://core:8443"
    assert s.gateway_spiffe_id == GATEWAY_SPIFFE_ID
    assert s.llm_base_url == "https://core:8443"
    monkeypatch.setenv("BRUTOR_GATEWAY_MTLS_URL", "https://gw.example:9443/")
    assert Settings.from_env().gateway_mtls_url == "https://gw.example:9443"
    monkeypatch.setenv("BRUTOR_CREDENTIAL", "workload")
    assert Settings.from_env().llm_base_url == "http://core:8100"


def test_the_settings_say_why_the_credential_cannot_work(monkeypatch):
    s = Settings(credential="mtls", spiffe_endpoint_socket="", gateway_mtls_url="http://core:8443")
    problems = " ".join(s.credential_problems())
    assert "SPIFFE_ENDPOINT_SOCKET" in problems and "https" in problems
    assert Settings(credential="mtls", spiffe_endpoint_socket="unix:///s",
                    gateway_mtls_url="https://core:8443").credential_problems() == []
    assert "FRAUD_BRUTOR_API_KEY" in " ".join(Settings(credential="api_key").credential_problems())


@pytest.mark.parametrize("url", ["http://core:8443", "core:8443", ""])
def test_mutual_tls_refuses_anything_but_an_https_listener(url):
    with pytest.raises(ValueError, match="BRUTOR_GATEWAY_MTLS_URL"):
        MutualTls(url)


def test_the_sdk_is_asked_for_the_svid_over_mtls_with_no_exchange_and_no_dpop():
    cred = from_settings("mtls", "", mtls_url=MTLS_URL + "/", gateway_spiffe_id=GATEWAY_SPIFFE_ID)
    assert isinstance(cred, MutualTls) and cred.kind == "mtls"
    assert cred.auth_kwargs() == {"source": "spiffe", "mtls": True, "gateway_url": MTLS_URL,
                                  "gateway_spiffe_id": GATEWAY_SPIFFE_ID}
    assert "gateway_spiffe_id" not in MutualTls(MTLS_URL).auth_kwargs()
    assert cred.authorization() == {}


def test_no_svid_is_a_credential_error_with_the_reason():
    cred = MutualTls(MTLS_URL, auth_factory=lambda **kw: FakeWorkloadAuth(fail=RuntimeError("no identity issued")))
    with pytest.raises(CredentialError, match="no identity issued"):
        cred.auth()


# --------------------------------------------------------------------------- #
# The model call over mutual TLS
# --------------------------------------------------------------------------- #
def test_the_model_call_goes_to_the_mtls_listener_with_no_authorization(settings, caplog):
    caplog.set_level(logging.DEBUG)
    mtls_settings(settings)
    cred = MutualTls(MTLS_URL, auth_factory=lambda **kw: FakeWorkloadAuth(**kw))
    app = create_app(settings, credential=cred)
    inbound = {"x-brutor-delegation-depth": "1", "x-brutor-delegation-chain": "c1",
               "authorization": "Bearer caller-token-must-not-travel"}
    with TestClient(app) as c, respx.mock(assert_all_called=False) as mock:
        route = mock.post(f"{MTLS_URL}/v1/proxy/llm/chat/completions").mock(return_value=llm_response())
        plain = mock.post("http://gateway.test/v1/proxy/llm/chat/completions").mock(return_value=llm_response())
        v1 = verdict_of(c.post("/message:send", json=send_body(payload()), headers=inbound))
        v2 = verdict_of(c.post("/message:send", json=send_body(payload()), headers=inbound))
        assert not plain.called
    assert v1["model_used"] == "gpt-5.2" and v2["model_used"] == "gpt-5.2"
    sent = [call.request.headers for call in route.calls]
    assert len(sent) == 2
    for h in sent:
        assert "authorization" not in {k.lower() for k in h}
        assert h["x-brutor-delegation-depth"] == "1" and h["x-brutor-delegation-chain"] == "c1"
        assert h["x-tenant-id"] == "default"
        assert "x-brutor-run-id" not in h
    # One WorkloadAuth and one client for the process, the SDK's TLS context in it.
    assert FakeWorkloadAuth.made == [{"source": "spiffe", "mtls": True, "gateway_url": MTLS_URL}]
    assert "listener=mtls" in caplog.text


def test_the_client_is_closed_with_the_app(settings):
    mtls_settings(settings)
    made = []
    cred = MutualTls(MTLS_URL, auth_factory=lambda **kw: made.append(FakeWorkloadAuth(**kw)) or made[-1])
    with TestClient(create_app(settings, credential=cred)) as c, respx.mock() as mock:
        mock.post(f"{MTLS_URL}/v1/proxy/llm/chat/completions").mock(return_value=llm_response())
        verdict_of(c.post("/message:send", json=send_body(payload())))
    assert made and made[0].closed


def test_no_svid_means_heuristics_only_and_no_call(settings):
    mtls_settings(settings)
    cred = MutualTls(MTLS_URL, auth_factory=lambda **kw: FakeWorkloadAuth(fail=RuntimeError("PERMISSION_DENIED")))
    with TestClient(create_app(settings, credential=cred)) as c, respx.mock(assert_all_called=False) as mock:
        route = mock.post(f"{MTLS_URL}/v1/proxy/llm/chat/completions").mock(return_value=llm_response())
        v = verdict_of(c.post("/message:send", json=send_body(payload())))
    assert not route.called
    assert v["model_used"] is None and any("llm_unavailable" in r for r in v["reasons"])


def test_a_handshake_the_gateway_refuses_degrades_and_never_raises(settings):
    mtls_settings(settings)
    cred = MutualTls(MTLS_URL, auth_factory=lambda **kw: FakeWorkloadAuth(**kw))
    with TestClient(create_app(settings, credential=cred)) as c, respx.mock() as mock:
        mock.post(f"{MTLS_URL}/v1/proxy/llm/chat/completions").mock(
            side_effect=httpx.ConnectError("[SSL: TLSV13_ALERT_CERTIFICATE_REQUIRED]"))
        v = verdict_of(c.post("/message:send", json=send_body(payload())))
    assert v["model_used"] is None


def test_the_real_tls_path_presents_the_client_certificate():
    """The httpx client the credential builds really presents the context's
    certificate: a server that requires one sees the agent's SPIFFE ID."""
    pki = Pki.make()
    client_cert = pki.leaf("agent", server=False, uris=[AGENT_SPIFFE_ID])
    base, stop, seen = serve(lambda m, p, h, b: (200, {"x-brutor-run-id": "r1"}, {"ok": True}), pki=pki)
    try:
        cred = MutualTls(base, auth_factory=lambda **kw: FakeWorkloadAuth(context=pki.client_context(client_cert), **kw))
        import asyncio

        async def call():
            client = cred.async_client(5.0)
            r = await client.post(f"{base}/v1/proxy/llm/chat/completions", json={})
            await cred.aclose()
            return r

        response = asyncio.run(call())
    finally:
        stop()
    assert response.status_code == 200
    [request] = seen
    sans = dict((k, v) for k, v in request["peer_cert"]["subjectAltName"])
    assert sans["URI"] == AGENT_SPIFFE_ID
    assert "authorization" not in request["headers"]


# --------------------------------------------------------------------------- #
# mtls_probe: judging the gateway's answers
# --------------------------------------------------------------------------- #
BINDING_BODY = {"error": {"message": "CREDENTIAL_BINDING_REQUIRED: Agent 'brutor-demo-fraud-screener' must "
                                     "authenticate with a certificate; this request presented a bearer token",
                          "code": "CREDENTIAL_BINDING_REQUIRED",
                          "credential_binding": {"agent_id": "ag-1", "required": "mtls", "presented": "bearer",
                                                 "docs_path": "/build-demo-system-agent/identity/errors/"}}}


@pytest.mark.parametrize("status,body,required,met", [
    (403, BINDING_BODY, "mtls", True),
    (403, BINDING_BODY, "pop", False),
    (403, {"error": {"code": "CREDENTIAL_ASSURANCE_INSUFFICIENT"}}, "mtls", False),
    (200, {"choices": []}, "mtls", False),
    (403, {"error": {"code": "CREDENTIAL_BINDING_REQUIRED",
                     "credential_binding": {"required": "mtls", "presented": "dpop"}}}, "mtls", False),
    (401, "plain text", "mtls", False),
])
def test_the_binding_refusal_is_judged_from_the_answer(status, body, required, met):
    assert mtls_probe.judge_binding_refusal(status, body, required)[0] is met


@pytest.mark.parametrize("body,met", [
    ({"status": "ready", "trust_bundles": {"ok": 2, "stale": 0, "error": 0, "distrusted": 0, "awaiting_fetch": 0}}, True),
    ({"status": "ready", "trust_bundles": {"ok": 1, "stale": 1}}, False),
    ({"status": "ready", "trust_bundles": {"ok": 0, "grace": 1}}, False),
    ({"status": "ready", "trust_bundles": {"ok": 1, "distrusted": 1}}, False),
    ({"status": "ready"}, False),
    ("nope", False),
])
def test_the_bundles_are_judged_from_the_readiness_detail(body, met):
    assert mtls_probe.judge_ready(200, body)[0] is met


def test_a_certificate_call_needs_200_and_the_model_list():
    assert mtls_probe.judge_certificate_call(200, {"data": [{"id": "gpt-5.2"}]})[0]
    assert mtls_probe.judge_certificate_call(200, {"data": []})[0]
    assert not mtls_probe.judge_certificate_call(200, {"error": "x"})[0]
    assert not mtls_probe.judge_certificate_call(401, {"data": []})[0]


def test_the_gateway_trust_domain_comes_from_the_pinned_spiffe_id():
    assert mtls_probe.gateway_trust_domain(Settings(gateway_spiffe_id=GATEWAY_SPIFFE_ID)) == "brutor.local"
    assert mtls_probe.gateway_trust_domain(Settings(gateway_spiffe_id="spiffe://gw.example/x")) == "gw.example"
    assert mtls_probe.gateway_trust_domain(Settings(gateway_spiffe_id="")) == "brutor.local"


# --------------------------------------------------------------------------- #
# mtls_probe: a handshake without a certificate, on real TLS servers
# --------------------------------------------------------------------------- #
def ok_handler(method, path, headers, body):
    return 200, {}, {"status": "ok"}


def test_a_listener_that_requires_a_certificate_refuses_the_handshake():
    pki = Pki.make()
    base, stop, seen = serve(ok_handler, pki=pki, require_client_cert=True)
    try:
        verdict, detail = mtls_probe.handshake_without_certificate(base, pki.ca_pem, timeout=5)
    finally:
        stop()
    assert verdict == "refused", detail
    assert seen == []


def test_a_listener_that_serves_without_a_certificate_is_caught():
    """The plant: a listener that does not require a client certificate."""
    pki = Pki.make()
    base, stop, _ = serve(ok_handler, pki=pki, require_client_cert=False)
    try:
        verdict, _ = mtls_probe.handshake_without_certificate(base, pki.ca_pem, timeout=5)
    finally:
        stop()
    assert verdict == "accepted"


def test_a_gateway_certificate_outside_the_bundle_is_not_taken_for_a_refusal():
    pki, other = Pki.make("gateway CA"), Pki.make("another CA")
    base, stop, _ = serve(ok_handler, pki=pki, require_client_cert=True)
    try:
        verdict, detail = mtls_probe.handshake_without_certificate(base, other.ca_pem, timeout=5)
    finally:
        stop()
    assert verdict == "server_unverified", detail


def test_no_listener_is_unreachable_not_refused():
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    verdict, _ = mtls_probe.handshake_without_certificate(f"https://localhost:{port}", Pki.make().ca_pem, timeout=2)
    assert verdict == "unreachable"


# --------------------------------------------------------------------------- #
# mtls_probe end to end: a fake gateway with a real mTLS listener
# --------------------------------------------------------------------------- #
class FakeSource:
    def __init__(self, authorities):
        self.authorities = authorities
        self.closed = False

    def get_bundle_for_trust_domain(self, td):
        assert str(td) == "brutor.local"
        return SimpleNamespace(x509_authorities=set(self.authorities)) if self.authorities else None

    def close(self):
        self.closed = True


def gateway_handlers(listener_requires_certificate_seen: list):
    def mtls_handler(method, path, headers, body):
        if (method, path) == ("GET", "/v1/proxy/llm/models"):
            if "authorization" in headers:
                return 400, {}, {"error": "unexpected Authorization over mTLS"}
            return 200, {}, {"object": "list", "data": [{"id": "gpt-5.2"}]}
        return 404, {}, {}

    def plain_handler(method, path, headers, body):
        if path == "/ready":
            return 200, {}, {"status": "ready", "reason": None,
                             "trust_bundles": {"ok": 2, "degraded": 0, "grace": 0, "stale": 0, "error": 0,
                                               "distrusted": 0, "awaiting_fetch": 0, "not_loaded": 0}}
        if (method, path) == ("GET", "/v1/proxy/llm/models"):
            assert headers["authorization"].startswith("Bearer eyJ")
            return 403, {}, BINDING_BODY
        return 404, {}, {}

    return mtls_handler, plain_handler


def test_the_probe_meets_every_check_against_a_gateway_that_behaves(settings, capsys):
    pki = Pki.make()
    client_cert = pki.leaf("agent", server=False, uris=[AGENT_SPIFFE_ID])
    mtls_handler, plain_handler = gateway_handlers([])
    mtls_base, stop_mtls, mtls_seen = serve(mtls_handler, pki=pki)
    plain_base, stop_plain, plain_seen = serve(plain_handler)
    try:
        s = mtls_settings(settings)
        s.gateway_mtls_url, s.gateway_url = mtls_base, plain_base
        svid = WorkloadToken(fetch=lambda aud: Svid("eyJhbGciOiJFUzI1NiJ9.e30.sig", 9e12, AGENT_SPIFFE_ID))
        cred = MutualTls(mtls_base, auth_factory=lambda **kw: FakeWorkloadAuth(context=pki.client_context(client_cert), **kw))
        checks = mtls_probe.run(s, mtls=cred, svid=svid, source_factory=lambda **kw: FakeSource([pki.ca]))
    finally:
        stop_mtls()
        stop_plain()
    by = {c.name: c for c in checks}
    assert [c.name for c in checks] == ["federated_bundle", "certificate_call", "bearer_on_plain_listener",
                                        "handshake_without_certificate", "trust_bundles_ready"]
    assert all(c.met for c in checks), [(c.name, c.observed) for c in checks]
    assert by["certificate_call"].observed == "HTTP 200, 1 model(s) listed"
    # No model call, no run: the model list only, on both listeners.
    assert {(r["method"], r["path"]) for r in mtls_seen} == {("GET", "/v1/proxy/llm/models")}
    assert {(r["method"], r["path"]) for r in plain_seen} == {("GET", "/v1/proxy/llm/models"), ("GET", "/ready")}
    listed = mtls_seen[0]
    assert "authorization" not in listed["headers"]
    assert listed["headers"]["x-brutor-agent-name"] == "brutor-demo-fraud-screener-agent"
    assert dict(listed["peer_cert"]["subjectAltName"])["URI"] == AGENT_SPIFFE_ID


def test_the_probe_reports_a_gateway_that_accepts_the_bearer_on_the_plain_listener(settings):
    """The plant: the binding is not enforced."""
    pki = Pki.make()
    client_cert = pki.leaf("agent", server=False, uris=[AGENT_SPIFFE_ID])
    mtls_handler, _ = gateway_handlers([])
    mtls_base, stop_mtls, _ = serve(mtls_handler, pki=pki)
    plain_base, stop_plain, _ = serve(lambda m, p, h, b: (200, {}, {"object": "list", "data": []}))
    try:
        s = mtls_settings(settings)
        s.gateway_mtls_url, s.gateway_url = mtls_base, plain_base
        svid = WorkloadToken(fetch=lambda aud: Svid("eyJhbGciOiJFUzI1NiJ9.e30.sig", 9e12, AGENT_SPIFFE_ID))
        cred = MutualTls(mtls_base, auth_factory=lambda **kw: FakeWorkloadAuth(context=pki.client_context(client_cert), **kw))
        checks = {c.name: c for c in mtls_probe.run(s, mtls=cred, svid=svid,
                                                    source_factory=lambda **kw: FakeSource([pki.ca]))}
    finally:
        stop_mtls()
        stop_plain()
    assert not checks["bearer_on_plain_listener"].met
    assert not checks["trust_bundles_ready"].met  # this plant serves no readiness detail either


def test_without_the_federated_bundle_nothing_is_assumed(settings):
    s = mtls_settings(settings)
    cred = MutualTls(MTLS_URL, auth_factory=lambda **kw: FakeWorkloadAuth(fail=RuntimeError("no SVID")))
    svid = WorkloadToken(fetch=lambda aud: (_ for _ in ()).throw(CredentialError("no JWT-SVID")))
    with respx.mock() as mock:
        mock.get("http://gateway.test/ready").mock(return_value=httpx.Response(200, json={"status": "ready"}))
        checks = {c.name: c for c in mtls_probe.run(s, mtls=cred, svid=svid,
                                                    source_factory=lambda **kw: FakeSource([]))}
    assert not any(c.met for c in checks.values())
    assert "-federatesWith" in checks["federated_bundle"].observed
    assert checks["handshake_without_certificate"].observed.startswith("not judged")


def test_the_probe_exit_status_and_json(monkeypatch, capsys):
    from fraud_screener.mtls_probe import Check

    monkeypatch.setenv("SPIFFE_ENDPOINT_SOCKET", "unix:///run/spire/sockets/api.sock")
    monkeypatch.setenv("BRUTOR_GATEWAY_MTLS_URL", "https://core:8443")
    monkeypatch.setattr(mtls_probe, "run", lambda s: [Check("a", "x", True, "fine"), Check("b", "y", False, "no")])
    assert mtls_probe.main(["--json"]) == 1
    doc = json.loads(capsys.readouterr().out)
    assert doc["probe"] == "fraud_screener.mtls" and doc["met"] is False and len(doc["checks"]) == 2
    monkeypatch.setenv("BRUTOR_GATEWAY_MTLS_URL", "http://core:8443")
    assert mtls_probe.main([]) == 2
    monkeypatch.delenv("SPIFFE_ENDPOINT_SOCKET")
    assert mtls_probe.main([]) == 2
