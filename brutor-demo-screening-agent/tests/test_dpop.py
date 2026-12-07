"""The DPoP scene: the screening agent's gateway client is signed by the SDK's
httpx adapter (a token bound to a key the agent holds in memory, a proof per
request, the gateway's nonce), the OpenAI SDK's requests included; and
probe.py judges the gateway's answers (the call, its replay, the token as
Bearer, the JWT-SVID) from what came back.

Everything runs against a fake gateway on a real local HTTP server that
verifies the proofs as the gateway does (fake_pop_gateway.py), through the
real brutor-agent-auth SDK: only the SPIFFE source is replaced by a token
file, since there is no Workload API here."""

from __future__ import annotations

import json
import logging

import pytest

from screening_agent import probe
from screening_agent.config import Settings
from screening_agent.credential import CredentialError, DpopToken, Svid, WorkloadToken, from_settings
from screening_agent.gateway import Gateway
from tests.fake_pop_gateway import SPIFFE_ID, FakePopGateway, jwt_svid

MSGS = [{"role": "system", "content": "Respond with JSON."}, {"role": "user", "content": "classify"}]


@pytest.fixture
def pop(request):
    gw = FakePopGateway(**getattr(request, "param", {}))
    gw.start()
    yield gw
    gw.stop()


@pytest.fixture
def token_file(tmp_path):
    path = tmp_path / "svid.jwt"
    path.write_text(jwt_svid())
    return path


def sdk_factory(token_file, made=None):
    """The real WorkloadAuth, with the SPIFFE source swapped for a token file."""
    from brutor.auth import WorkloadAuth

    def factory(**kwargs):
        if made is not None:
            made.append(dict(kwargs))
        assert kwargs["source"] == "spiffe" and kwargs["dpop"] is True
        return WorkloadAuth(**{**kwargs, "source": "file", "token_file": str(token_file)})

    return factory


def dpop_settings(tmp_path, base: str, public_url: str = "") -> Settings:
    return Settings(gateway_url=base, gateway_public_url=public_url, credential="dpop",
                    spiffe_endpoint_socket="unix:///run/spire/sockets/api.sock",
                    api_key="sk_brutor_api_FAKE_test_key_screening", tenant_id="default",
                    applications_mcp_server_id="a", bureau_mcp_server_id="b", fraud_card_id="c",
                    data_dir=tmp_path, http_timeout_seconds=10)


# --------------------------------------------------------------------------- #
# Settings and the credential
# --------------------------------------------------------------------------- #
def test_dpop_is_the_default_and_reads_the_public_url(monkeypatch):
    for name in ("BRUTOR_CREDENTIAL", "BRUTOR_GATEWAY_PUBLIC_URL"):
        monkeypatch.delenv(name, raising=False)
    assert Settings.from_env().credential == "dpop"
    assert Settings.from_env().gateway_public_url == ""
    monkeypatch.setenv("BRUTOR_GATEWAY_PUBLIC_URL", "https://gateway.example.com/")
    assert Settings.from_env().gateway_public_url == "https://gateway.example.com"


def test_dpop_needs_the_workload_api_not_a_key(monkeypatch):
    monkeypatch.setenv("BRUTOR_CREDENTIAL", "dpop")
    monkeypatch.delenv("SPIFFE_ENDPOINT_SOCKET", raising=False)
    for name, value in {"APPLICATIONS_MCP_SERVER_ID": "a", "BUREAU_MCP_SERVER_ID": "b", "FRAUD_CARD_ID": "c"}.items():
        monkeypatch.setenv(name, value)
    assert Settings.from_env().missing() == ["SPIFFE_ENDPOINT_SOCKET"]


def test_the_sdk_is_asked_for_dpop_from_the_spiffe_source():
    cred = from_settings("dpop", "", gateway_url="http://core:8100/", public_url="http://localhost:8100")
    assert isinstance(cred, DpopToken) and cred.kind == "dpop"
    assert cred.auth_kwargs() == {"audience": "brutor", "source": "spiffe", "dpop": True,
                                  "gateway_url": "http://core:8100", "public_url": "http://localhost:8100"}
    assert "public_url" not in DpopToken("http://core:8100").auth_kwargs()
    assert cred.authorization() == {}
    with pytest.raises(ValueError, match="BRUTOR_GATEWAY_URL"):
        DpopToken("")


def test_settings_the_sdk_refuses_are_a_credential_error():
    def refuse(**kwargs):
        raise ValueError("public_url without dpop")

    with pytest.raises(CredentialError, match="public_url without dpop"):
        DpopToken("http://core:8100", auth_factory=refuse).httpx_auth()


# --------------------------------------------------------------------------- #
# The agent's client, signed (real SDK, real HTTP)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("api", ["chat", "responses"])
def test_every_model_call_carries_a_bound_token_and_its_own_proof(tmp_path, pop, token_file, api, caplog):
    caplog.set_level(logging.DEBUG)
    settings = dpop_settings(tmp_path, pop.url)
    made = []
    cred = DpopToken(pop.url, auth_factory=sdk_factory(token_file, made))
    gw = Gateway(settings, credential=cred)
    with gw.run("bds-APP-1-X"):
        gw.llm("gpt-5.2", MSGS, api=api, step_id="assess", turn=("t1", 1))
        gw.llm("gpt-5.2", MSGS, api=api, step_id="assess", turn=("t1", 1))
        assert gw.end_run("abandoned")
    governed = [c for c in pop.governed() if c["path"].startswith("/v1/")]
    assert pop.exchanges == 1 and len(made) == 1
    served = [c for c in governed if c["headers"].get("authorization", "").startswith("DPoP ")]
    assert served == governed  # the OpenAI SDK's own "Bearer per-call" never reaches the gateway
    proofs = [c["headers"]["dpop"] for c in governed]
    assert len(set(proofs)) == len(proofs)  # a new proof per request, the retry included
    # The first request met the nonce challenge, answered by the adapter alone.
    assert len(governed) == 4  # challenge + 2 calls + end
    for secret in [c["headers"]["authorization"].split(" ", 1)[1] for c in governed] + proofs:
        assert secret not in caplog.text


@pytest.mark.parametrize("pop", [{"public_url": "https://gateway.example.com"}], indirect=True)
def test_the_proofs_name_the_gateways_public_url_not_the_compose_address(tmp_path, pop, token_file):
    settings = dpop_settings(tmp_path, pop.url, public_url="https://gateway.example.com")
    cred = DpopToken(pop.url, public_url=settings.gateway_public_url, auth_factory=sdk_factory(token_file))
    gw = Gateway(settings, credential=cred)
    with gw.run("bds-APP-1-Y"):
        assert gw.llm("gpt-5.2", MSGS, api="chat", step_id="assess", turn=("t1", 1)) == {"ok": True}
    assert pop.exchanges == 1


def test_a_proof_for_the_wrong_url_is_refused_by_the_gateway(tmp_path, pop, token_file):
    """Without the public URL the proofs name the Compose address, and a
    gateway whose public URL is another refuses them (dpop_htu)."""
    from screening_agent.gateway import GatewayError

    settings = dpop_settings(tmp_path, pop.url)
    gw = Gateway(settings, credential=DpopToken(pop.url, auth_factory=sdk_factory(token_file)))
    pop.public_url = "https://gateway.example.com"  # after start(): the exchange is refused too
    with pytest.raises(CredentialError) as caught, gw.run("bds-APP-1-Z"):
        gw.llm("gpt-5.2", MSGS, api="chat", step_id="assess", turn=("t1", 1))
    assert "dpop_htu" in str(caught.value)
    # A refused credential is the agent's no_credential failure, never "unreachable".
    from screening_agent.failures import classify_failure

    assert classify_failure(caught.value).kind == "no_credential"
    assert not isinstance(caught.value, GatewayError)


# --------------------------------------------------------------------------- #
# probe.py: judging the answers
# --------------------------------------------------------------------------- #
def test_the_challenge_is_read_from_www_authenticate():
    ch = probe.challenge({"www-authenticate": 'DPoP error="invalid_dpop_proof", error_description="dpop_replayed: a '
                                              'proof is good once, and only once", algs="ES256 EdDSA"'})
    assert ch["scheme"] == "DPoP" and ch["error"] == "invalid_dpop_proof"
    assert ch["error_description"].startswith("dpop_replayed")


@pytest.mark.parametrize("status,headers,body,met", [
    (401, {"www-authenticate": 'DPoP error="invalid_dpop_proof", error_description="dpop_replayed: x"'}, None, True),
    (401, {}, {"error": {"code": "invalid_dpop_proof", "message": "dpop_replayed: the proof was seen"}}, True),
    (401, {"www-authenticate": 'DPoP error="invalid_dpop_proof", error_description="dpop_iat: x"'}, None, False),
    (401, {"www-authenticate": 'DPoP error="use_dpop_nonce", error_description="dpop_nonce_stale"'}, None, False),
    (200, {}, {"choices": []}, False),
    (403, {}, {"error": {"code": "invalid_dpop_proof", "message": "dpop_replayed: x"}}, False),
])
def test_a_replay_refusal_is_judged_from_the_answer(status, headers, body, met):
    got, _ = probe.judge_refusal(status, headers, body, want_status=401, error="invalid_dpop_proof",
                                 reason="dpop_replayed")
    assert got is met


def test_the_jwt_svid_refusal_is_the_binding_not_the_level():
    body = {"error": {"code": "CREDENTIAL_BINDING_REQUIRED",
                      "credential_binding": {"required": "pop", "presented": "bearer"}}}
    assert probe.judge_binding(403, body, "pop")[0]
    assert not probe.judge_binding(403, {"error": {"code": "CREDENTIAL_ASSURANCE_INSUFFICIENT"}}, "pop")[0]
    assert not probe.judge_binding(403, body, "mtls")[0]


# --------------------------------------------------------------------------- #
# probe.py end to end, and its plants
# --------------------------------------------------------------------------- #
def run_probe(tmp_path, pop, token_file, **settings_over):
    settings = dpop_settings(tmp_path, pop.url)
    for k, v in settings_over.items():
        setattr(settings, k, v)
    svid = WorkloadToken(fetch=lambda aud: Svid(jwt_svid(), 9e12, SPIFFE_ID))
    return {c.name: c for c in probe.run(settings, dpop=DpopToken(pop.url, auth_factory=sdk_factory(token_file)),
                                         svid=svid)}


def test_the_probe_meets_every_check_against_a_gateway_that_behaves(tmp_path, pop, token_file):
    checks = run_probe(tmp_path, pop, token_file)
    assert list(checks) == ["dpop_call", "replayed_proof", "token_as_bearer", "jwt_svid"]
    assert all(c.met for c in checks.values()), [(c.name, c.observed) for c in checks.values()]
    # No model call and no run for the system it checks: the model list only.
    # No API key is presented: the agent has none (its binding pop takes none).
    governed = pop.governed()
    assert {(c["method"], c["path"]) for c in governed} == {("GET", "/v1/proxy/llm/models")}
    assert not [c for c in governed if c["headers"].get("authorization", "").startswith("Bearer sk_")]
    assert governed[0]["headers"]["x-brutor-agent-name"] == "brutor-demo-screening-agent"
    assert checks["dpop_call"].observed == "HTTP 200, 1 model(s) listed"


@pytest.mark.parametrize("pop", [{"replay_enforced": False}], indirect=True)
def test_a_gateway_that_takes_a_replayed_proof_is_caught(tmp_path, pop, token_file):
    checks = run_probe(tmp_path, pop, token_file)
    assert checks["dpop_call"].met and not checks["replayed_proof"].met
    assert "HTTP 200" in checks["replayed_proof"].observed


@pytest.mark.parametrize("pop", [{"bearer_downgrade": True}], indirect=True)
def test_a_gateway_that_takes_the_bound_token_as_bearer_is_caught(tmp_path, pop, token_file):
    checks = run_probe(tmp_path, pop, token_file)
    assert not checks["token_as_bearer"].met


def test_without_an_exchange_nothing_after_it_is_assumed(tmp_path, pop, token_file):
    def refuse(**kwargs):
        raise CredentialError("no JWT-SVID")

    settings = dpop_settings(tmp_path, pop.url)
    svid = WorkloadToken(fetch=lambda aud: Svid(jwt_svid(), 9e12, SPIFFE_ID))
    checks = {c.name: c for c in probe.run(settings, dpop=DpopToken(pop.url, auth_factory=refuse), svid=svid)}
    assert not checks["dpop_call"].met
    assert checks["replayed_proof"].observed.startswith("not judged")
    assert checks["jwt_svid"].met  # judged on its own


def test_the_probe_prints_no_credential(tmp_path, pop, token_file, monkeypatch, capsys):
    checks = list(run_probe(tmp_path, pop, token_file).values())
    monkeypatch.setenv("SPIFFE_ENDPOINT_SOCKET", "unix:///s")
    monkeypatch.setattr(probe, "run", lambda s: checks)
    assert probe.main(["--json"]) == 0
    out = capsys.readouterr().out
    doc = json.loads(out)
    assert doc["probe"] == "screening_agent.dpop" and doc["met"] is True
    for c in pop.calls:
        auth = c["headers"].get("authorization", "")
        if auth:
            assert auth.split(" ", 1)[1] not in out
        if c["headers"].get("dpop"):
            assert c["headers"]["dpop"] not in out
    monkeypatch.delenv("SPIFFE_ENDPOINT_SOCKET")
    assert probe.main([]) == 2
