"""Workload identity: the demo's SPIRE as the gateway's identity provider (its
one key authority the trust bundle of its bundle endpoint), each agent
identity's subject its SPIFFE ID, SPIRE's configuration and registration
entries saying the same, and copied_key.py judging the Control Plane's answer
to a request for an API key bound to a pop or mtls agent. The proof-of-possession
scenes are test_pop_scenes.py."""

import copy
import re
from pathlib import Path

import pytest

import copied_key
import setup
import verify
from test_release_identity import FakeCP, provisioner

HERE = Path(setup.HERE)
SPIRE = HERE / "spire"
COMPOSE = (HERE / "docker-compose.yml").read_text(encoding="utf-8")
DEMO_SH = (HERE / "demo.sh").read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# The identity provider (setup.py step 9)
# --------------------------------------------------------------------------- #
def _idp_cp(stored=None):
    """A Control Plane holding at most one IdP, which keeps what is written."""
    state = {"idp": copy.deepcopy(stored)}

    def create(body):
        state["idp"] = dict(body, id="idp-1")
        return {"idp": dict(state["idp"])}

    def patch(body):
        state["idp"].update(body)
        return {"idp": dict(state["idp"])}

    return FakeCP({
        ("GET", "/v1/admin/idps"): lambda _b: {"idps": {"idp-1": dict(state["idp"])} if state["idp"] else {}},
        ("GET", "/v1/admin/idps/idp-1"): lambda _b: {"idp": dict(state["idp"])},
        ("POST", "/v1/admin/idps"): create,
        ("PATCH", "/v1/admin/idps/idp-1"): patch,
    })


def test_the_idp_is_the_spire_issuer_with_the_audience_brutor():
    cp = _idp_cp()
    assert provisioner(cp).workload_idp() == "idp-1"
    [(_, path, body)] = cp.writes()
    assert path == "/v1/admin/idps"
    assert body["issuer"] == setup.SPIRE_OIDC_ISSUER == "https://brutor-demo-spire-oidc:8443"
    assert body["protocol"] == "oidc" and body["type"] == "spiffe" and body["enabled"] is True
    assert body["workload_audiences"] == ["brutor"]
    # The trust bundle shape: no JWKS URI and no discovery document; the keys
    # come from the bundle source (a JWKS URI beside it is refused).
    assert body["jwks_uri"] is None and body["well_known_url"] is None
    # The SPIFFE preset: without a workload kind the gateway authenticates no
    # workload with this provider, and the Control Plane checks the https
    # issuer and the trust domain only for a preset.
    assert body["workload_kind"] == "spiffe"
    assert body["spiffe_trust_domain"] == setup.SPIRE_TRUST_DOMAIN


def test_the_idp_is_found_by_issuer_and_only_what_differs_is_patched():
    cp = _idp_cp()
    provisioner(cp).workload_idp()
    provisioner(cp).workload_idp()  # unchanged re-run
    assert len(cp.writes()) == 1
    cp.routes[("GET", "/v1/admin/idps/idp-1")] = lambda _b: {"idp": {
        "id": "idp-1", "issuer": setup.SPIRE_OIDC_ISSUER, "type": "spiffe", "enabled": True,
        "workload_kind": "spiffe", "spiffe_trust_domain": setup.SPIRE_TRUST_DOMAIN,
        "jwks_uri": None, "well_known_url": None,
        "workload_audiences": ["something-else"]}}
    provisioner(cp).workload_idp()
    assert cp.writes()[-1][1:] == ("/v1/admin/idps/idp-1", {"workload_audiences": ["brutor"]})


def test_an_idp_of_an_earlier_run_loses_its_jwks_uri():
    """Before its source is added: the Control Plane refuses a trust bundle
    source on an IdP with a JWKS URI (one key authority per IdP)."""
    cp = _idp_cp({"id": "idp-1", "issuer": setup.SPIRE_OIDC_ISSUER, "type": "spiffe", "enabled": True,
                  "workload_kind": "spiffe", "spiffe_trust_domain": setup.SPIRE_TRUST_DOMAIN,
                  "jwks_uri": f"{setup.SPIRE_OIDC_ISSUER}/keys",
                  "well_known_url": f"{setup.SPIRE_OIDC_ISSUER}/.well-known/openid-configuration",
                  "workload_audiences": ["brutor"]})
    provisioner(cp).workload_idp()
    assert cp.writes() == [("PATCH", "/v1/admin/idps/idp-1", {"jwks_uri": None, "well_known_url": None})]


# --------------------------------------------------------------------------- #
# The agent identities' subjects
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("spiffe_id", [setup.SCREENING_SPIFFE_ID, setup.FRAUD_SPIFFE_ID])
def test_subjects_are_spiffe_ids_in_the_demo_trust_domain(spiffe_id):
    assert re.fullmatch(r"spiffe://borealis\.example/brutor-demo/[a-z-]+", spiffe_id)
    assert spiffe_id.startswith(f"spiffe://{setup.SPIRE_TRUST_DOMAIN}/")


def _identity_cp(row, keep=True):
    state = dict(row)

    def patch(body):
        if keep:
            state.update(body)
        return dict(state)

    return FakeCP({("GET", "/v1/admin/agent-identities/agent-1"): lambda _b: dict(state),
                   ("PATCH", "/v1/admin/agent-identities/agent-1"): patch})


def test_an_identity_without_its_subject_converges_once():
    cp = _identity_cp({"id": "agent-1", "idp_server_id": None, "idp_subject": None})
    prov = provisioner(cp)
    prov.ids["workload_idp_id"] = "idp-1"
    prov._converge_workload_subject("screening", "agent-1", setup.SCREENING_SPIFFE_ID)
    assert [c[2] for c in cp.writes()] == [{"idp_server_id": "idp-1", "idp_subject": setup.SCREENING_SPIFFE_ID}]
    prov._converge_workload_subject("screening", "agent-1", setup.SCREENING_SPIFFE_ID)
    assert len(cp.writes()) == 1


def test_a_subject_the_control_plane_does_not_keep_is_an_error():
    cp = _identity_cp({"id": "agent-1"}, keep=False)
    prov = provisioner(cp)
    prov.ids["workload_idp_id"] = "idp-1"
    with pytest.raises(setup.StepError, match="did not keep"):
        prov._converge_workload_subject("fraud", "agent-1", setup.FRAUD_SPIFFE_ID)


def test_a_new_identity_is_created_with_its_issuer_and_subject():
    created = {}

    def create(body):
        created.update(body)
        return {"agent": dict(body, id="agent-1")}

    cp = FakeCP({
        ("GET", "/v1/admin/agent-identities"): {"agents": []},
        ("POST", "/v1/admin/agent-identities"): create,
        ("GET", "/v1/admin/agent-identities/agent-1"): lambda _b: dict(created, id="agent-1"),
        ("GET", "/v1/admin/agent-identities/agent-1/grants"): {"grants": []},
    })
    prov = provisioner(cp)
    prov.ids["workload_idp_id"] = "idp-1"
    prov._ensure_identity("screening", setup.SCREENING_IDENTITY, "d", "o", "rg-demo", [], setup.SCREENING_DIST,
                          setup.SCREENING_SPIFFE_ID)
    assert created["source"] == "idp"
    assert (created["idp_server_id"], created["idp_subject"]) == ("idp-1", setup.SCREENING_SPIFFE_ID)


def test_demo_env_names_the_credential_and_the_key_names(monkeypatch):
    written = {}
    monkeypatch.setattr(setup, "write_demo_env", written.update)
    prov = provisioner(FakeCP({}))
    prov.env, prov.portal_approver = {}, False
    prov.ids.update({
        "screening_api_key": "k1", "fraud_api_key": "k2", "applications_mcp_server_id": "a",
        "bureau_mcp_server_id": "b", "skills_mcp_server_id": "s", "fraud_card_id": "c",
        "classifier_model_name": "gpt-5.2", "drafter_model_name": "gpt-5.5", "fraud_group_id": "rg-f",
        "org_group_id": "rg-o"})
    prov.write_env()
    # Each agent its proof-of-possession form; the key names always written
    # (empty with workload identity, test_agent_credentials.py).
    assert (written["BRUTOR_CREDENTIAL"], written["FRAUD_BRUTOR_CREDENTIAL"]) == ("dpop", "mtls")
    assert {"BRUTOR_API_KEY", "FRAUD_BRUTOR_API_KEY"} <= set(written)


# --------------------------------------------------------------------------- #
# SPIRE: configuration, compose and registration entries agree with setup.py
# --------------------------------------------------------------------------- #
def _conf(name, key):
    m = re.search(rf'^\s*{key}\s*=\s*"([^"]*)"', (SPIRE / name).read_text(encoding="utf-8"), re.M)
    return m.group(1) if m else None


def test_spire_issues_what_the_idp_verifies():
    assert _conf("server.conf", "trust_domain") == setup.SPIRE_TRUST_DOMAIN
    assert _conf("server.conf", "jwt_issuer") == setup.SPIRE_OIDC_ISSUER
    assert _conf("agent.conf", "trust_domain") == setup.SPIRE_TRUST_DOMAIN
    assert _conf("agent-unix.conf", "trust_domain") == setup.SPIRE_TRUST_DOMAIN
    assert "brutor-demo-spire-oidc" in (SPIRE / "oidc-discovery-provider.conf").read_text(encoding="utf-8")
    # minutes, not hours: the agents refresh it
    assert _conf("server.conf", "default_jwt_svid_ttl") == "5m"


def test_the_oidc_provider_serves_https_only_with_a_certificate_of_brutors_installation_ca():
    oidc = (SPIRE / "oidc-discovery-provider.conf").read_text(encoding="utf-8")
    code = "\n".join(line for line in oidc.splitlines() if not line.lstrip().startswith("#"))
    assert "allow_insecure_scheme" not in code and "insecure_addr" not in code
    assert _conf("oidc-discovery-provider.conf", "jwt_issuer") == setup.SPIRE_OIDC_ISSUER
    serving = re.search(r"serving_cert_file \{(.*?)\}", code, re.S).group(1)
    assert 'cert_file_path = "/run/spire-oidc/tls/server.crt"' in serving
    assert 'key_file_path = "/run/spire-oidc/tls/server.key"' in serving
    assert 'addr = ":8443"' in serving
    # The issuer is https, everywhere: nothing in the repository names the old one.
    root = Path(setup.SYSTEM_ROOT)
    for path in root.rglob("*"):
        if path.is_file() and path.suffix in (".md", ".py", ".sh", ".yml", ".yaml", ".conf", ".example") \
                and ".git" not in path.parts and path.name != "test_workload_identity.py":
            assert "http://brutor-demo-spire-oidc" not in path.read_text(encoding="utf-8", errors="replace"), path


def _service(name):
    """The block of one service in docker-compose.yml (the file is read as text:
    the tests need no YAML parser)."""
    m = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  [a-z][a-z0-9-]*:\n|^[a-z]+:)", COMPOSE, re.M | re.S)
    assert m, name
    return m.group(1)


def test_the_certificate_is_signed_by_brutors_install_ca_job_and_the_ca_key_stays_there():
    job = _service("brutor-demo-spire-certs")
    lines = [line.strip() for line in job.splitlines() if not line.strip().startswith("#")]
    assert "image: ${BRUTOR_INSTALL_CA_IMAGE:-}" in lines
    entry = lines[lines.index("entrypoint:") + 1:lines.index("network_mode: none")]
    assert entry == ["- python", "- -m", "- app.services.install_ca", "- /tls", "- --existing-ca", "- --server",
                     "- brutor-demo-spire-oidc:1000=brutor-demo-spire-oidc,localhost,127.0.0.1", "- --server",
                     "- brutor-demo-spire-server:1000=brutor-demo-spire-server"]
    for expected in ("- certificate", "read_only: true", 'restart: "no"', "- ALL", "- CHOWN",
                     "- no-new-privileges:true"):
        assert expected in lines, expected
    volumes = lines[lines.index("volumes:") + 1:]
    assert [v for v in volumes if v] == ["- brutor-install-ca:/tls/ca",
                                         "- brutor-demo-spire-oidc-tls:/tls/servers/brutor-demo-spire-oidc",
                                         "- brutor-demo-spire-server-tls:/tls/servers/brutor-demo-spire-server",
                                         "- ./spire/runtime/install-ca:/tls/trust"]
    assert re.search(r"^  brutor-install-ca:\n    external: true\n"
                     r"    name: \$\{BRUTOR_INSTALL_CA_VOLUME:-brutor-agent-control_install_ca\}$", COMPOSE, re.M)
    # Only the job mounts Brutor's CA volume.
    assert COMPOSE.count("brutor-install-ca:/") == 1
    oidc = _service("brutor-demo-spire-oidc")
    assert "- brutor-demo-spire-oidc-tls:/run/spire-oidc/tls:ro" in oidc
    assert '- "127.0.0.1:${SPIRE_OIDC_HOST_PORT:-9208}:8443"' in oidc


def test_demo_sh_finds_brutors_ca_and_signs_before_spire_starts():
    body = DEMO_SH[DEMO_SH.index("need_install_ca() {"):DEMO_SH.index("cmd_spire() {")]
    assert '--filter "label=com.docker.compose.service=control-plane"' in body
    assert '--filter "label=com.docker.compose.volume=install_ca"' in body
    assert "BRUTOR_INSTALL_CA_IMAGE=\"$(docker inspect -f '{{.Image}}' \"$plane\")\"" in body
    body = DEMO_SH[DEMO_SH.index("spire_certificates() {"):DEMO_SH.index("ca_fingerprint() {")]
    assert '--profile certificate run --rm --no-deps brutor-demo-spire-certs' in body
    spire = DEMO_SH[DEMO_SH.index("cmd_spire() {"):DEMO_SH.index("cmd_up() {")]
    assert spire.index("spire_certificates") < spire.index("up -d --wait brutor-demo-spire-server brutor-demo-spire-oidc")
    assert '"https://localhost:${SPIRE_OIDC_HOST_PORT:-9208}/keys"' in spire
    assert '--cacert "$HERE/spire/runtime/install-ca/ca.crt"' in spire


def test_spire_images_are_pinned_by_version_and_digest():
    images = re.findall(r"image:\s*(ghcr\.io/spiffe/\S+)", COMPOSE)
    assert len(images) == 3
    for image in images:
        assert re.fullmatch(r"ghcr\.io/spiffe/[a-z-]+:\d+\.\d+\.\d+@sha256:[0-9a-f]{64}", image), image


def test_each_agent_reaches_the_workload_api_and_carries_its_label():
    for label in ("screening-agent", "fraud-screener-agent", "dotnet-letters"):
        assert f"io.brutor.demo.workload: {label}" in COMPOSE
    assert COMPOSE.count("SPIFFE_ENDPOINT_SOCKET: unix:///run/spire/sockets/api.sock") == 3
    assert COMPOSE.count("brutor-demo-spire-agent-socket:/run/spire/sockets:ro") == 3


def test_registration_entries_name_the_subjects_setup_registers():
    entries = re.findall(r'^\s*"([a-z-]+) (\d+) spiffe://\$SPIRE_TRUST_DOMAIN(/\S+)"$', DEMO_SH, re.M)
    assert re.search(rf'^SPIRE_TRUST_DOMAIN="{re.escape(setup.SPIRE_TRUST_DOMAIN)}"$', DEMO_SH, re.M)
    by_label = {label: (uid, f"spiffe://{setup.SPIRE_TRUST_DOMAIN}{path}") for label, uid, path in entries}
    assert by_label == {
        "screening-agent": ("10101", setup.SCREENING_SPIFFE_ID),
        "fraud-screener-agent": ("10102", setup.FRAUD_SPIFFE_ID),
        "dotnet-letters": ("10103", setup.DOTNET_SPIFFE_ID),
    }
    # the unix fallback tells the agents apart by the user id their images run as
    for dist, (uid, _) in (("brutor-demo-screening-agent", by_label["screening-agent"]),
                           ("brutor-demo-fraud-screener-agent", by_label["fraud-screener-agent"]),
                           ("brutor-demo-dotnet-letters", by_label["dotnet-letters"])):
        dockerfile = (Path(setup.SYSTEM_ROOT) / dist / "Dockerfile").read_text(encoding="utf-8")
        assert f"--uid {uid}" in dockerfile


def test_the_join_token_is_never_echoed():
    body = DEMO_SH[DEMO_SH.index("cmd_spire() {"):DEMO_SH.index("cmd_up() {")]
    assert not re.search(r'(echo|printf|ok|log|warn)\b[^\n]*\$\{?token', body)


# --------------------------------------------------------------------------- #
# verify.py reads it back
# --------------------------------------------------------------------------- #
class _Rep:
    def __init__(self):
        self.lines = []
        self.payloads = {}

    def line(self, label, text, good=None):
        self.lines.append((label, good))

    def detail(self, text):
        pass


def test_verify_reads_back_the_idp_and_the_subjects():
    idp = {"id": "idp-1", "name": "x", "issuer": setup.SPIRE_OIDC_ISSUER, "enabled": True,
           "workload_audiences": ["brutor"], "jwks_uri": None,
           "workload_kind": "spiffe", "spiffe_trust_domain": setup.SPIRE_TRUST_DOMAIN}
    agents = {"agents": [{"id": "a1", "name": setup.SCREENING_IDENTITY}, {"id": "a2", "name": setup.FRAUD_IDENTITY}]}
    cp = FakeCP({
        ("GET", "/v1/admin/idps"): {"idps": {"idp-1": idp}},
        ("GET", "/v1/admin/idps/idp-1/trust-bundle-sources"): {"items": [
            {"id": "s1", "kind": "https_web", "url": setup.SPIRE_BUNDLE_ENDPOINT}], "total": 1},
        ("GET", "/v1/admin/idps/idp-1/trust-bundle-status"): {
            "state": "ok", "replica_id": "r1", "grace_s": 14400, "authorities": [{"sha256": "a"}],
            "jwt_authorities": [{"kid": "k"}], "sources": [{"id": "s1", "state": "ok", "verified_with": "webpki"}]},
        ("GET", "/v1/admin/agent-identities"): agents,
        ("GET", "/v1/admin/agent-identities/a1"): {"idp_server_id": "idp-1", "idp_subject": setup.SCREENING_SPIFFE_ID,
                                                   "credential_binding": "pop"},
        ("GET", "/v1/admin/agent-identities/a2"): {"idp_server_id": "idp-1", "idp_subject": "spiffe://elsewhere/x",
                                                   "credential_binding": "any"},
    })
    rep = _Rep()
    verify.check_workload_identity(cp, rep)
    assert rep.lines == [("workload_idp", True), ("trust_bundle.source", True), ("trust_bundle.status", True),
                         ("workload.screening", True), ("binding.screening", True),
                         ("workload.fraud", False), ("binding.fraud", False)]


# --------------------------------------------------------------------------- #
# copied_key.py: the Control Plane refuses a key for a pop or mtls agent
# --------------------------------------------------------------------------- #
BINDING_409 = {"detail": {"code": "credential_binding_refuses_api_key",
                          "message": "Agent identity 'ag-scr' has credential_binding pop", "binding": "pop"}}
POLICY_422 = {"detail": {"code": "key_refused_by_identity_policy", "message": "requires workload_pop"}}


@pytest.mark.parametrize("status, body, verdict, rule", [
    (409, BINDING_409, copied_key.REFUSED, "binding"),
    (422, POLICY_422, copied_key.REFUSED, "identity_policy"),
    (201, {"id": "apikey-1", "key_value": "sk_brutor_api_SECRET"}, copied_key.ACCEPTED, None),
    # a refusal for another reason is not the rule the scene shows
    (409, {"detail": "API key with name 'x' already exists in this group"}, copied_key.UNEXPECTED, None),
    (404, {"detail": "Agent identity 'ag-scr' not found"}, copied_key.UNEXPECTED, None),
    (422, {"detail": {"code": "key_expiry_required"}}, copied_key.UNEXPECTED, None),
])
def test_copied_key_judges_what_the_control_plane_answered(status, body, verdict, rule):
    got = copied_key.judge_mint(status, body)
    assert got[:2] == (verdict, rule)
    assert "SECRET" not in got[2]


ENV = {"DEMO_SYSTEM_GROUP_ID": "rg-demo", "FRAUD_SYSTEM_GROUP_ID": "rg-fraud", "ORG_GROUP_ID": "rg-org"}


class KeyCP(FakeCP):
    """Agent identities and the key mint, answering `answers[(group, agent)]`."""

    def __init__(self, answers, bindings=None):
        bindings = bindings or {"ag-scr": "pop", "ag-fr": "mtls"}
        super().__init__({
            ("GET", "/v1/admin/agent-identities"): {"agents": [
                {"id": "ag-scr", "name": setup.SCREENING_IDENTITY}, {"id": "ag-fr", "name": setup.FRAUD_IDENTITY}]},
            ("GET", "/v1/admin/agent-identities/ag-scr"): {"id": "ag-scr", "credential_binding": bindings["ag-scr"]},
            ("GET", "/v1/admin/agent-identities/ag-fr"): {"id": "ag-fr", "credential_binding": bindings["ag-fr"]},
        })
        self.answers = answers
        self.minted, self.revoked = [], []

    def post(self, path, body=None, params=None, tolerate=(), headers=None):
        self.calls.append(("POST", path, body))
        if path.endswith("/revoke"):
            self.revoked.append(path.split("/")[-2])
            return 200, {"message": "API key revoked successfully"}
        gid = path.split("/")[4]
        self.minted.append((gid, body["agent_id"], body["name"]))
        status, answer = self.answers[(gid, body["agent_id"])]
        if status >= 400 and status not in tolerate:
            raise setup.StepError("", f"HTTP {status}")
        return status, answer


def _all(answer):
    return {(g, a): answer for g in ("rg-demo", "rg-fraud", "rg-org") for a in ("ag-scr", "ag-fr")}


def test_every_key_refused_by_the_binding_is_the_scene(capsys):
    cp = KeyCP(_all((409, BINDING_409)))
    assert copied_key.run(cp, ENV) == 0
    # each agent asked for in its AI System and in the organisation group, bound to itself
    assert [(g, a) for g, a, _ in cp.minted] == [("rg-demo", "ag-scr"), ("rg-org", "ag-scr"),
                                                 ("rg-fraud", "ag-fr"), ("rg-org", "ag-fr")]
    assert len({n for _, _, n in cp.minted}) == 4 and all(n.startswith("copied-key-scene-") for _, _, n in cp.minted)
    out = capsys.readouterr().out
    assert out.count("REFUSED (HTTP 409 credential_binding_refuses_api_key)") == 4


def test_a_system_policy_refusing_first_is_a_refusal_when_the_binding_is_reached_too():
    answers = _all((409, BINDING_409))
    answers[("rg-demo", "ag-scr")] = (422, POLICY_422)
    assert copied_key.run(KeyCP(answers), ENV) == 0


def test_a_binding_never_reached_proves_nothing():
    assert copied_key.run(KeyCP(_all((422, POLICY_422))), ENV) == 2


def test_a_minted_key_is_revoked_at_once_and_fails_the_scene(capsys):
    answers = _all((409, BINDING_409))
    answers[("rg-org", "ag-fr")] = (201, {"id": "apikey-leak", "key_value": "sk_brutor_api_SECRET"})
    cp = KeyCP(answers)
    assert copied_key.run(cp, ENV) == 1
    assert cp.revoked == ["apikey-leak"]
    out = capsys.readouterr().out
    assert "SECRET" not in out and "revoked apikey-leak" in out


def test_an_identity_not_bound_to_its_form_is_not_judged(capsys):
    cp = KeyCP(_all((409, BINDING_409)), bindings={"ag-scr": "any", "ag-fr": "mtls"})
    assert copied_key.run(cp, ENV) == 2
    assert [a for _, a, _ in cp.minted] == ["ag-fr", "ag-fr"], "no key is asked for an agent that may hold one"
    assert "BRUTOR_DEMO_AUTH=api_key" in capsys.readouterr().out


def test_copied_key_needs_the_provisioned_demo(capsys):
    cp = KeyCP({})
    cp.routes[("GET", "/v1/admin/resource-groups")] = {"groups": []}
    assert copied_key.run(cp, {}) == 2
    assert "run ./demo.sh provision first" in capsys.readouterr().out


def test_verify_fails_an_idp_without_the_spiffe_preset():
    idp = {"id": "idp-1", "name": "x", "issuer": setup.SPIRE_OIDC_ISSUER, "enabled": True,
           "workload_audiences": ["brutor"], "jwks_uri": f"{setup.SPIRE_OIDC_ISSUER}/keys"}
    cp = FakeCP({
        ("GET", "/v1/admin/idps"): {"idps": {"idp-1": idp}},
        ("GET", "/v1/admin/agent-identities"): {"agents": []},
    })
    rep = _Rep()
    verify.check_workload_identity(cp, rep)
    assert rep.lines[0] == ("workload_idp", False)
