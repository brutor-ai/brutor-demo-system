"""The two proof-of-possession scenes, from the setup side: the DPoP scene
(the screening agent, bound to `pop`) and the mutual-TLS scene (the fraud
screener, bound to `mtls`, its X.509-SVID verified against the demo's trust
bundle, the gateway's certificate against the federated brutor.local).

setup.py: the gateway's outbound allow-list and public URL read from the
running gateway (preflight), the IdP's trust bundle source through the sources
route and its state, the bindings, .demo.env. The compose file, SPIRE's
server.conf and demo.sh: the bundle endpoint, the federation, the mTLS
listener preflight (run here against real TLS servers). verify.py: the
probes run in the agents' containers and the read-back of what the Control
Plane recorded."""

from __future__ import annotations

import datetime as dt
import json
import re
import ssl
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import setup
import verify
from test_release_identity import FakeCP, provisioner

HERE = Path(setup.HERE)
COMPOSE = (HERE / "docker-compose.yml").read_text(encoding="utf-8")
DEMO_SH = (HERE / "demo.sh").read_text(encoding="utf-8")
SERVER_CONF = (HERE / "spire" / "server.conf").read_text(encoding="utf-8")
ENV_EXAMPLE = (HERE / ".env.example").read_text(encoding="utf-8")
ALL_HOSTS = "witness," + ",".join(setup.CORE_OUTBOUND_HOSTS)


def _service(name):
    m = re.search(rf"^  {re.escape(name)}:\n(.*?)(?=^  [a-z][a-z0-9-]*:\n|^[a-z]+:)", COMPOSE, re.M | re.S)
    assert m, name
    return m.group(1)


def _code(text):
    """Text without its comment lines."""
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


# --------------------------------------------------------------------------- #
# setup.py: the gateway's allow-list, as the gateway reads it
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("entries,host,admitted", [
    (["brutor-demo-spire-server"], "brutor-demo-spire-server", True),
    ([" Brutor-Demo-Spire-Server. "], "brutor-demo-spire-server", True),
    (["witness", "spire-oidc"], "brutor-demo-spire-server", False),
    (["*.svc.local"], "svc.local", True),
    (["*.svc.local"], "a.b.svc.local", True),
    (["*.svc.local"], "xsvc.local", False),
    (["brutor-demo"], "brutor-demo-spire-server", False),
    ([], "brutor-demo-spire-server", False),
    (["172.18.0.0/16"], "brutor-demo-spire-server", True),
    (["172.18.0.5"], "brutor-demo-spire-server", True),
    (["10.0.0.0/8"], "brutor-demo-spire-server", False),
])
def test_the_allow_list_is_read_as_the_gateway_reads_it(entries, host, admitted):
    assert setup.allow_list_admits(entries, host, lambda _h: ["172.18.0.5"]) is admitted


def test_the_container_environment_never_leaves_docker_but_the_names_asked_for(monkeypatch):
    seen = []

    def docker(args):
        seen.append(args)
        # What a template that filtered nothing would give: a name not asked for is dropped anyway.
        return ["BRUTOR_OUTBOUND_ALLOW_HOSTS=witness,spire-oidc", "DATABASE_URL=postgres://secret"]

    monkeypatch.setattr(setup, "docker_lines", docker)
    assert setup.container_env("c1", ["BRUTOR_OUTBOUND_ALLOW_HOSTS"]) == {
        "BRUTOR_OUTBOUND_ALLOW_HOSTS": "witness,spire-oidc"}
    [args] = seen
    template = args[args.index("--format") + 1]
    assert '(eq (index (split . "=") 0) "BRUTOR_OUTBOUND_ALLOW_HOSTS")' in template
    assert "println" in template and args[-1] == "c1"


def _preflight(monkeypatch, allow, public="http://localhost:8100", env_public=""):
    monkeypatch.setattr(setup, "core_container", lambda: "core-1")
    monkeypatch.setattr(setup, "container_env", lambda c, names: {
        k: v for k, v in {"BRUTOR_OUTBOUND_ALLOW_HOSTS": allow, "BRUTOR_GATEWAY_PUBLIC_URL": public}.items() if v})
    monkeypatch.setattr(setup, "container_ips", lambda name: [])
    if env_public:
        monkeypatch.setenv("BRUTOR_GATEWAY_PUBLIC_URL", env_public)
    else:
        monkeypatch.delenv("BRUTOR_GATEWAY_PUBLIC_URL", raising=False)
    prov = provisioner(FakeCP({}))
    prov.outbound_preflight()
    return prov


def test_preflight_passes_when_the_gateway_admits_every_demo_host(monkeypatch, capsys):
    prov = _preflight(monkeypatch, ALL_HOSTS)
    assert prov.ids["gateway_public_url"] == "http://localhost:8100"
    assert "✓ preflight.outbound" in capsys.readouterr().out


def test_preflight_names_the_missing_hosts_and_the_value_to_set(monkeypatch):
    with pytest.raises(setup.StepError) as err:
        _preflight(monkeypatch, "witness,spire-oidc,spire-server,brutor-demo-applications-mcp")
    reason = err.value.reason
    assert "brutor-demo-spire-server" in reason and "brutor-demo-fraud-screener-agent" in reason
    assert f"BRUTOR_OUTBOUND_ALLOW_HOSTS={ALL_HOSTS}" in reason
    assert "./docker-start.sh --with-spire --with-mtls" in reason


def test_the_public_url_of_this_directory_wins_and_none_is_refused(monkeypatch):
    assert _preflight(monkeypatch, ALL_HOSTS, env_public="https://gw.example.com/").ids["gateway_public_url"] \
        == "https://gw.example.com"
    with pytest.raises(setup.StepError, match="BRUTOR_GATEWAY_PUBLIC_URL"):
        _preflight(monkeypatch, ALL_HOSTS, public="")


def test_no_gateway_container_stops_with_the_command(monkeypatch):
    monkeypatch.setattr(setup, "docker_lines", lambda args: [])
    with pytest.raises(setup.StepError, match=r"--with-spire --with-mtls"):
        setup.core_container()


def test_docker_that_cannot_be_asked_is_an_error_not_a_pass(monkeypatch):
    def broken(*a, **k):
        raise FileNotFoundError("docker")

    monkeypatch.setattr(setup.subprocess, "run", broken)
    with pytest.raises(setup.StepError, match="docker cannot be asked"):
        setup.docker_lines(["ps"])


def test_preflight_runs_before_anything_is_created():
    body = setup.Provisioner.preflight.__code__.co_names
    assert "outbound_preflight" in body


# --------------------------------------------------------------------------- #
# setup.py: the trust bundle source and its state
# --------------------------------------------------------------------------- #
def _sources_cp(items=(), refuse=None):
    state = {"items": list(items)}

    def post(body):
        if refuse:
            return refuse
        row = dict(body, id="tbsrc-1", endpoint_spiffe_id=None, bootstrap_summary=None, pem_summary=None)
        state["items"].append(row)
        return row

    return FakeCP({
        ("GET", "/v1/admin/idps/idp-1/trust-bundle-sources"): lambda _b: {"items": list(state["items"]),
                                                                        "total": len(state["items"])},
        ("POST", "/v1/admin/idps/idp-1/trust-bundle-sources"): post,
    }), state


def test_the_source_is_the_demo_bundle_endpoint_through_the_sources_route():
    cp, _ = _sources_cp()
    assert provisioner(cp).trust_bundle_source("idp-1") == "tbsrc-1"
    [(method, path, body)] = cp.writes()
    assert (method, path) == ("POST", "/v1/admin/idps/idp-1/trust-bundle-sources")
    # https_web, the default grace (not sent), no PEM anywhere.
    assert body == {"kind": "https_web", "label": setup.BUNDLE_SOURCE_LABEL,
                    "url": "https://brutor-demo-spire-server:8444"}
    provisioner(cp).trust_bundle_source("idp-1")
    assert len(cp.writes()) == 1


def test_a_source_of_another_kind_at_that_url_is_not_replaced_silently():
    cp, _ = _sources_cp([{"id": "s0", "kind": "https_spiffe", "url": setup.SPIRE_BUNDLE_ENDPOINT}])
    with pytest.raises(setup.StepError, match="https_spiffe"):
        provisioner(cp).trust_bundle_source("idp-1")
    assert not cp.writes()


def _status_cp(answers):
    seq = iter(answers)
    last = {}

    def status(_b):
        last["v"] = next(seq, last.get("v"))
        return last["v"]

    return FakeCP({("GET", "/v1/admin/idps/idp-1/trust-bundle-status"): status})


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, s):
        self.now += s


OK_STATUS = {"state": "ok", "replica_id": "r1", "grace_s": 14400, "authorities": [{"sha256": "a"}],
             "jwt_authorities": [{"kid": "k"}], "sources": [{"id": "tbsrc-1", "state": "ok"}]}


def test_setup_waits_until_the_gateway_serves_the_bundle(capsys):
    clock = Clock()
    cp = _status_cp([{"state": "not_loaded", "sources": []}, {"state": "not_loaded"}, OK_STATUS])
    assert provisioner(cp).wait_for_bundle("idp-1", sleep=clock.sleep, clock=clock)["state"] == "ok"
    assert "1 X.509 and 1 JWT authority(ies)" in capsys.readouterr().out


@pytest.mark.parametrize("last_error,hint", [
    ("outbound_refused", "BRUTOR_OUTBOUND_ALLOW_HOSTS"),
    ("tls_untrusted", "installation CA"),
    ("connect_failed", "./demo.sh spire"),
])
def test_a_source_that_keeps_failing_stops_setup_with_its_error(last_error, hint):
    clock = Clock()
    failing = {"state": "error", "sources": [{"id": "tbsrc-1", "label": "Borealis", "state": "error",
                                              "last_error": last_error}]}
    cp = _status_cp([failing])
    with pytest.raises(setup.StepError) as err:
        provisioner(cp).wait_for_bundle("idp-1", sleep=clock.sleep, clock=clock)
    assert last_error in err.value.reason and hint in err.value.reason
    assert clock.now >= setup.BUNDLE_WAIT_SECONDS


def test_a_gateway_that_cannot_be_asked_is_said_so():
    assert "HTTP 503" in setup.bundle_failure_text(503, {"error": "x"})


# --------------------------------------------------------------------------- #
# setup.py: the bindings and .demo.env
# --------------------------------------------------------------------------- #
def _binding_cp(binding="any", status=200):
    state = {"credential_binding": binding}

    class CP(FakeCP):
        def patch(self, path, body=None, params=None, tolerate=()):
            self.calls.append(("PATCH", path, dict(body)))
            if status >= 400:
                return status, {"detail": {"code": "credential_binding_unavailable", "reason": "no_trust_bundle"}}
            state.update(body)
            return 200, dict(state)

    return CP({("GET", "/v1/admin/agent-identities/a1"): lambda _b: dict(state)}), state


@pytest.mark.parametrize("label,binding", [("screening", "pop"), ("fraud", "mtls")])
def test_each_identity_is_bound_to_its_form_once(label, binding):
    cp, state = _binding_cp()
    prov = provisioner(cp)
    prov.env = {}
    prov._converge_binding(label, "a1", setup.AGENT_FORMS[label]["binding"])
    assert state["credential_binding"] == binding
    since = prov.ids[f"{label.upper()}_BINDING_SINCE"]
    assert dt.datetime.fromisoformat(since.replace("Z", "+00:00"))
    # A second run writes nothing and keeps the first time the binding was set.
    prov2 = provisioner(cp)
    prov2.env = {f"{label.upper()}_BINDING_SINCE": "2026-11-01T00:00:00Z"}
    prov2._converge_binding(label, "a1", binding)
    assert len(cp.writes()) == 1
    assert prov2.ids[f"{label.upper()}_BINDING_SINCE"] == "2026-11-01T00:00:00Z"


def test_a_binding_the_control_plane_refuses_stops_setup_with_its_reason():
    cp, _ = _binding_cp(status=422)
    prov = provisioner(cp)
    prov.env = {}
    with pytest.raises(setup.StepError, match="no_trust_bundle"):
        prov._converge_binding("fraud", "a1", "mtls")


def _env_prov(monkeypatch, credential):
    written = {}
    monkeypatch.setattr(setup, "write_demo_env", written.update)
    monkeypatch.setattr(setup, "DEMO_AUTH", credential)
    prov = provisioner(FakeCP({}))
    prov.env, prov.portal_approver = {}, False
    prov.ids.update({
        "screening_api_key": "k1", "fraud_api_key": "k2", "applications_mcp_server_id": "a",
        "bureau_mcp_server_id": "b", "skills_mcp_server_id": "s", "fraud_card_id": "c",
        "classifier_model_name": "gpt-5.2", "drafter_model_name": "gpt-5.5", "fraud_group_id": "rg-f",
        "org_group_id": "rg-o", "gateway_public_url": "http://localhost:8100",
        "SCREENING_BINDING_SINCE": "2026-11-23T09:00:00Z", "FRAUD_BINDING_SINCE": "2026-11-23T09:00:01Z"})
    prov.write_env()
    return written


def test_demo_env_names_each_agents_form_the_public_url_and_the_binding_times(monkeypatch):
    written = _env_prov(monkeypatch, "workload")
    assert written["BRUTOR_CREDENTIAL"] == "dpop" and written["FRAUD_BRUTOR_CREDENTIAL"] == "mtls"
    assert written["BRUTOR_GATEWAY_PUBLIC_URL"] == "http://localhost:8100"
    assert written["SCREENING_BINDING_SINCE"] == "2026-11-23T09:00:00Z"
    assert written["FRAUD_BINDING_SINCE"] == "2026-11-23T09:00:01Z"


def test_the_api_key_walkthrough_gives_both_agents_their_keys(monkeypatch):
    written = _env_prov(monkeypatch, "api_key")
    assert written["BRUTOR_CREDENTIAL"] == written["FRAUD_BRUTOR_CREDENTIAL"] == "api_key"


def test_bindings_are_set_after_the_bundle_source_and_before_the_gate():
    src = Path(setup.__file__).read_text(encoding="utf-8")
    body = src[src.index("    def identities_and_keys(self) -> None:"):src.index("    def _ensure_identity(")]
    assert body.index("self.trust_bundle_source(") < body.index("self.wait_for_bundle(") \
        < body.index("self._converge_binding(")
    run = src[src.index("    def run(self) -> None:"):src.index("    def print_next(self)")]
    assert run.index("self.identities_and_keys()") < run.index("self.contract_and_gate()")


# --------------------------------------------------------------------------- #
# Compose, SPIRE and the package CA
# --------------------------------------------------------------------------- #
def test_every_spire_service_has_a_name_of_its_own_on_the_shared_network():
    """A service called spire-server would answer for the package's on
    brutor-network: the federation and the gateway's bundle fetch would reach
    either server."""
    services = re.findall(r"^  ([a-z][a-z0-9-]*):\n", COMPOSE.split("\nvolumes:\n")[0], re.M)
    for plain in ("spire-server", "spire-oidc", "spire-agent", "spire-oidc-cert"):
        assert plain not in services
    for name in ("brutor-demo-spire-server", "brutor-demo-spire-oidc", "brutor-demo-spire-agent",
                 "brutor-demo-spire-certs"):
        assert name in services
    unix = (HERE / "spire" / "docker-compose.unix-attestor.yml").read_text(encoding="utf-8")
    assert "\n  brutor-demo-spire-agent:\n" in unix


def test_the_spire_server_trusts_the_packages_endpoint_by_the_package_ca_alone():
    server = _service("brutor-demo-spire-server")
    assert "SSL_CERT_FILE: /run/spire-server/package-ca/ca.crt" in server
    assert "source: ${BRUTOR_PACKAGE_CA_FILE:-./spire/runtime/install-ca/ca.crt}" in server
    assert "target: /run/spire-server/package-ca/ca.crt" in server
    assert "read_only: true" in server and "create_host_path: false" in server
    assert "- brutor-demo-spire-server-tls:/run/spire-server/tls:ro" in server
    assert "ports:" not in server  # the bundle endpoint is reached on the docker network only
    assert re.search(r"^BRUTOR_PACKAGE_CA_FILE=\./spire/runtime/install-ca/ca\.crt$", ENV_EXAMPLE, re.M)


def test_the_bundle_endpoint_and_the_federation_are_configured():
    code = _code(SERVER_CONF)
    endpoint = re.search(r"bundle_endpoint \{(.*?)\n        \}", code, re.S).group(1)
    assert 'address = "0.0.0.0"' in endpoint and "port = 8444" in endpoint
    assert 'profile "https_web"' in endpoint
    assert 'cert_file_path = "/run/spire-server/tls/server.crt"' in endpoint
    assert 'key_file_path = "/run/spire-server/tls/server.key"' in endpoint
    assert 'file_sync_interval = "1m"' in endpoint  # required by this SPIRE release
    fed = re.search(r'federates_with "([^"]+)" \{(.*?)\}', code, re.S)
    assert fed.group(1) == setup.GATEWAY_TRUST_DOMAIN == "brutor.local"
    assert 'bundle_endpoint_url = "https://spire-server:8444"' in fed.group(2)
    assert 'bundle_endpoint_profile "https_web"' in fed.group(2)
    assert setup.SPIRE_BUNDLE_ENDPOINT == "https://brutor-demo-spire-server:8444"


def test_the_fraud_screener_presents_its_svid_to_the_mtls_listener():
    fraud = _service("fraud-screener-agent")
    assert 'BRUTOR_CREDENTIAL: "${FRAUD_BRUTOR_CREDENTIAL:-mtls}"' in fraud
    assert "BRUTOR_GATEWAY_MTLS_URL: https://core:8443" in fraud
    assert f"BRUTOR_GATEWAY_SPIFFE_ID: {setup.GATEWAY_SPIFFE_ID}" in fraud
    assert "TMPDIR: /run/fraud-screener" in fraud
    assert "- /run/fraud-screener:size=4m,mode=0700,uid=10102,gid=10102" in fraud
    # Nothing new on the host for the scene: only its A2A port, as before.
    assert re.findall(r'^\s+- "127\.0\.0\.1:[^"]+"$', fraud, re.M) == ['      - "127.0.0.1:${FRAUD_HOST_PORT:-9200}:9200"']
    for service in ("fraud-screener-agent", "screening-agent"):
        assert "brutor-agent-auth-wheels: ${BRUTOR_AGENT_AUTH_WHEELS:-./sdk-wheels}" in _service(service)


@pytest.mark.parametrize("component,extras", [
    ("brutor-demo-screening-agent", "spiffe,pop"),
    ("brutor-demo-fraud-screener-agent", "spiffe"),
])
def test_the_agents_need_the_sdk_with_proof_of_possession(component, extras):
    import tomllib

    project = tomllib.loads((Path(setup.SYSTEM_ROOT) / component / "pyproject.toml").read_text())["project"]
    assert f"brutor-agent-auth[{extras}]>=0.2.0,<0.3" in project["dependencies"]
    assert project["requires-python"] == ">=3.11"
    dockerfile = (Path(setup.SYSTEM_ROOT) / component / "Dockerfile").read_text(encoding="utf-8")
    assert "FROM scratch AS brutor-agent-auth-wheels" in dockerfile
    assert "--find-links /tmp/brutor-agent-auth-wheels" in dockerfile


# --------------------------------------------------------------------------- #
# demo.sh: the mTLS listener preflight, the federation, the entries
# --------------------------------------------------------------------------- #
def test_spire_starts_only_after_the_mtls_listener_answers():
    spire = DEMO_SH[DEMO_SH.index("cmd_spire() {"):DEMO_SH.index("cmd_up() {")]
    assert spire.index("need_mtls_listener") < spire.index("spire_certificates") < spire.index("up -d --wait")
    pre = DEMO_SH[DEMO_SH.index("need_mtls_listener() {"):DEMO_SH.index("MTLS_PREFLIGHT='")]
    assert "die " in pre and "./docker-start.sh --with-spire --with-mtls" in pre
    assert "skip" not in pre.lower() and "warn " not in pre
    for flag in ('--network "$NETWORK"', "--read-only", "--cap-drop ALL", "no-new-privileges:true", "--user 65534:65534"):
        assert flag in pre
    assert re.search(r'^GATEWAY_MTLS_ADDRESS="core:8443"$', DEMO_SH, re.M)
    assert re.search(rf'^GATEWAY_SPIFFE_ID="spiffe://\$GATEWAY_TRUST_DOMAIN/brutor-core"$', DEMO_SH, re.M)


def test_the_fraud_screener_entry_federates_after_the_bundle_arrived():
    assert re.search(r'^SPIRE_FEDERATED_WORKLOADS=\("fraud-screener-agent"\)$', DEMO_SH, re.M)
    spire = DEMO_SH[DEMO_SH.index("cmd_spire() {"):DEMO_SH.index("cmd_up() {")]
    assert spire.index("wait_federated_bundle") < spire.index("entry create")
    assert '-federatesWith "$federates"' in spire and 'federates="spiffe://$GATEWAY_TRUST_DOMAIN"' in spire
    assert "entry update -entryID" in spire  # an entry of an earlier run gains the federation
    wait = DEMO_SH[DEMO_SH.index("wait_federated_bundle() {"):DEMO_SH.index("cmd_spire() {")]
    assert 'bundle list -id "spiffe://$GATEWAY_TRUST_DOMAIN"' in wait and "die " in wait


def test_a_new_installation_ca_restarts_the_spire_server():
    spire = DEMO_SH[DEMO_SH.index("cmd_spire() {"):DEMO_SH.index("cmd_up() {")]
    assert 'if [[ "$CA_CHANGED" == "1" ]]' in spire
    assert "up -d --wait --force-recreate brutor-demo-spire-server" in spire


def _preflight_script():
    return re.search(r"^MTLS_PREFLIGHT='\n(.*?)^'$", DEMO_SH, re.M | re.S).group(1)


def test_bash_reads_the_preflight_as_one_single_quoted_string():
    """The script is a single-quoted shell string: a ' inside it ends the string, and
    bash then runs the rest as a command (`./demo.sh up` died with `SPIFFE: command
    not found`). What bash assigns must be the whole script, and nothing may run."""
    block = re.search(r"^MTLS_PREFLIGHT='\n.*?^'$", DEMO_SH, re.M | re.S).group(0)
    assert "'" not in _preflight_script()
    out = subprocess.run(["bash", "-c", block + '\nprintf %s "$MTLS_PREFLIGHT"'],
                         capture_output=True, text=True, timeout=10)
    assert out.returncode == 0 and out.stderr == ""
    assert out.stdout == "\n" + _preflight_script()


class _Pki:
    """A CA and a server certificate for localhost with a URI SAN."""

    def __init__(self, tmp, uri):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID

        now = dt.datetime.now(dt.timezone.utc)
        name = lambda cn: x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])  # noqa: E731
        ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
        ca = (x509.CertificateBuilder().subject_name(name("ca")).issuer_name(name("ca")).public_key(ca_key.public_key())
              .serial_number(1).not_valid_before(now - dt.timedelta(minutes=1)).not_valid_after(now + dt.timedelta(hours=1))
              .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(ca_key, hashes.SHA256()))
        sans = [x509.DNSName("localhost")] + ([x509.UniformResourceIdentifier(uri)] if uri else [])
        cert = (x509.CertificateBuilder().subject_name(name("core")).issuer_name(ca.subject).public_key(key.public_key())
                .serial_number(2).not_valid_before(now - dt.timedelta(minutes=1)).not_valid_after(now + dt.timedelta(hours=1))
                .add_extension(x509.SubjectAlternativeName(sans), critical=False).sign(ca_key, hashes.SHA256()))
        self.cert, self.key = tmp / "s.crt", tmp / "s.key"
        self.cert.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        self.key.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                               serialization.NoEncryption()))


def _tls_server(pki):
    """A TLS 1.3 listener that requires a client certificate, as the gateway's."""
    import socket

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.load_cert_chain(str(pki.cert), str(pki.key))
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_verify_locations(cafile=str(pki.cert))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(4)
    stop = threading.Event()

    def serve():
        sock.settimeout(0.2)
        while not stop.is_set():
            try:
                conn, _ = sock.accept()
            except OSError:
                continue
            try:
                context.wrap_socket(conn, server_side=True).close()
            except (ssl.SSLError, OSError):
                conn.close()

    threading.Thread(target=serve, daemon=True).start()
    return sock.getsockname()[1], lambda: (stop.set(), sock.close())


def _run_preflight(address, want):
    return subprocess.run([sys.executable, "-I", "-c", _preflight_script(), address, want],
                          capture_output=True, text=True, timeout=30)


def test_the_preflight_passes_on_a_listener_that_proves_the_gateways_spiffe_id(tmp_path):
    port, stop = _tls_server(_Pki(tmp_path, setup.GATEWAY_SPIFFE_ID))
    try:
        done = _run_preflight(f"localhost:{port}", setup.GATEWAY_SPIFFE_ID)
    finally:
        stop()
    assert done.returncode == 0, done.stderr
    assert f"as {setup.GATEWAY_SPIFFE_ID}" in done.stdout


def test_the_preflight_stops_on_another_identity_or_no_listener(tmp_path):
    port, stop = _tls_server(_Pki(tmp_path, "spiffe://elsewhere.example/x"))
    try:
        other = _run_preflight(f"localhost:{port}", setup.GATEWAY_SPIFFE_ID)
    finally:
        stop()
    assert other.returncode != 0 and "spiffe://elsewhere.example/x" in other.stderr
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        free = s.getsockname()[1]
    absent = _run_preflight(f"localhost:{free}", setup.GATEWAY_SPIFFE_ID)
    assert absent.returncode != 0 and "ConnectionRefusedError" in absent.stderr


# --------------------------------------------------------------------------- #
# verify.py
# --------------------------------------------------------------------------- #
class _Rep:
    def __init__(self):
        self.lines, self.payloads = [], {}

    def line(self, label, text, good=None):
        self.lines.append((label, text, good))

    def detail(self, text):
        pass

    def bad(self):
        return [(label, text) for label, text, good in self.lines if good is False]


SINCE = "2026-11-23T09:00:00Z"
AGENTS = {"agents": [{"id": "a-scr", "name": setup.SCREENING_IDENTITY}, {"id": "a-fr", "name": setup.FRAUD_IDENTITY}]}


def _item(ref, kind, level, calls, refused=0, agent="a-fr", first="2026-11-23T09:05:00Z",
          last="2026-11-23T09:30:00Z", certs=None):
    return {"credential_ref": ref, "credential_kind": kind, "credential_assurance": level, "calls": calls,
            "refused_calls": refused, "agent_id": agent, "first_seen": first, "last_seen": last,
            "certificate_count": certs}


GOOD_FRAUD = [
    _item(f"x509:{setup.FRAUD_SPIFFE_ID}", "x509_svid", "workload_pop", 12, certs=2),
    # the probe's JWT-SVID on the plain listener: refused, and never counted
    _item(f"workload:{setup.FRAUD_SPIFFE_ID}", "workload_token", "workload", 1, refused=1),
]
GOOD_DEMO = [
    _item("brutor_token:j←workload:x", "brutor_token", "workload_pop", 30, agent="a-scr"),
    _item("workload:x", "workload_token", "workload", 1, refused=1, agent="a-scr"),
]


def _verify_cp(fraud_items=GOOD_FRAUD, demo_items=GOOD_DEMO):
    routes = {
        ("GET", "/v1/admin/agent-identities"): AGENTS,
        ("GET", "/v1/admin/ai-systems/rg-demo/identity/summary"): {"calls_by_level": {"workload_pop": 30, "workload": 1}},
        ("GET", "/v1/admin/ai-systems/rg-fraud/identity/summary"): {"calls_by_level": {"workload_pop": 12}},
        ("GET", "/v1/admin/ai-systems/rg-demo/identity/credentials"): {"items": demo_items, "total": len(demo_items)},
        ("GET", "/v1/admin/ai-systems/rg-fraud/identity/credentials"): {"items": fraud_items, "total": len(fraud_items)},
    }
    return FakeCP(routes)


def _doc(probe, checks):
    return json.dumps({"probe": probe, "met": all(c["met"] for c in checks), "checks": checks})


DPOP_DOC = _doc("screening_agent.dpop", [
    {"name": "dpop_call", "expected": "200", "met": True, "observed": "HTTP 200, 1 model(s) listed", "run_id": None},
    {"name": "replayed_proof", "expected": "401", "met": True, "observed": "HTTP 401", "run_id": None},
    {"name": "token_as_bearer", "expected": "401", "met": True, "observed": "HTTP 401", "run_id": None},
    {"name": "jwt_svid", "expected": "403", "met": True, "observed": "HTTP 403", "run_id": None},
])
MTLS_DOC = _doc("fraud_screener.mtls", [
    {"name": "certificate_call", "expected": "200", "met": True, "observed": "HTTP 200, 1 model(s) listed", "run_id": None},
    {"name": "bearer_on_plain_listener", "expected": "403", "met": True, "observed": "HTTP 403", "run_id": None},
    {"name": "handshake_without_certificate", "expected": "refused", "met": True, "observed": "refused", "run_id": None},
    {"name": "trust_bundles_ready", "expected": "ok", "met": True, "observed": "ok=2", "run_id": None},
])


def _runner(answers, seen=None):
    def run(cmd):
        if seen is not None:
            seen.append(cmd)
        module = cmd[cmd.index("-m") + 1]
        return SimpleNamespace(returncode=0, stdout=answers[module], stderr="")

    return run


def test_both_scenes_pass_when_the_gateway_and_the_records_agree():
    seen = []
    rep = _Rep()
    verify.check_pop_scenes(_verify_cp(), rep, "rg-demo", "rg-fraud",
                            {"SCREENING_BINDING_SINCE": SINCE, "FRAUD_BINDING_SINCE": SINCE}, probes=True,
                            runner=_runner({"screening_agent.probe": DPOP_DOC, "fraud_screener.mtls_probe": MTLS_DOC},
                                           seen))
    assert rep.bad() == []
    labels = [label for label, _, _ in rep.lines]
    for want in ("probe.dpop.dpop_call", "probe.dpop.replayed_proof", "probe.mtls.certificate_call",
                 "probe.mtls.handshake_without_certificate", "identity.demo.workload_pop", "identity.fraud.workload_pop",
                 "identity.demo.below_pop", "identity.fraud.below_pop", "identity.fraud.x509"):
        assert want in labels
    # docker compose exec, in the agents' own containers, the screening agent's profile named.
    screening, fraud = seen
    assert screening[:4] == ["docker", "compose", "-f", verify.COMPOSE_FILE]
    assert ["--profile", "agent"] == screening[screening.index("--profile"):screening.index("--profile") + 2]
    assert screening[screening.index("exec"):] == ["exec", "-T", "screening-agent", "python", "-m",
                                                   "screening_agent.probe", "--json"]
    assert fraud[fraud.index("exec"):] == ["exec", "-T", "fraud-screener-agent", "python", "-m",
                                           "fraud_screener.mtls_probe", "--json"]
    assert "--profile" not in fraud


def test_a_probe_check_that_failed_fails_verify():
    bad = MTLS_DOC.replace('"name": "handshake_without_certificate", "expected": "refused", "met": true',
                           '"name": "handshake_without_certificate", "expected": "refused", "met": false')
    rep = _Rep()
    verify.check_pop_scenes(_verify_cp(), rep, "rg-demo", "rg-fraud",
                            {"SCREENING_BINDING_SINCE": SINCE, "FRAUD_BINDING_SINCE": SINCE}, probes=True,
                            runner=_runner({"screening_agent.probe": DPOP_DOC, "fraud_screener.mtls_probe": bad}))
    assert [label for label, _ in rep.bad()] == ["probe.mtls.handshake_without_certificate"]


def test_a_probe_that_judged_nothing_fails_verify():
    rep = _Rep()
    verify.check_pop_scenes(_verify_cp(), rep, "rg-demo", "rg-fraud",
                            {"SCREENING_BINDING_SINCE": SINCE, "FRAUD_BINDING_SINCE": SINCE}, probes=True,
                            runner=_runner({"screening_agent.probe": _doc("screening_agent.dpop", []),
                                            "fraud_screener.mtls_probe": MTLS_DOC}))
    assert [label for label, _ in rep.bad()] == ["probe.dpop"]


def test_a_probe_that_could_not_run_fails_verify_and_says_why():
    def run(cmd):
        return SimpleNamespace(returncode=1, stdout="", stderr="service \"screening-agent\" is not running")

    rep = _Rep()
    verify.check_pop_scenes(_verify_cp(), rep, "rg-demo", "rg-fraud",
                            {"SCREENING_BINDING_SINCE": SINCE, "FRAUD_BINDING_SINCE": SINCE}, probes=True, runner=run)
    bad = dict(rep.bad())
    assert "is not running" in bad["probe.dpop"] and "probe.mtls" in bad


def test_brief_never_runs_the_probes_and_says_so():
    rep = _Rep()

    def run(cmd):
        raise AssertionError("a probe ran")

    verify.check_pop_scenes(_verify_cp(), rep, "rg-demo", "rg-fraud",
                            {"SCREENING_BINDING_SINCE": SINCE, "FRAUD_BINDING_SINCE": SINCE}, probes=False, runner=run)
    assert ("probes", None) in [(label, good) for label, _, good in rep.lines]


@pytest.mark.parametrize("items,found", [
    (GOOD_FRAUD, False),
    # a bearer JWT-SVID admitted after the binding: the binding did not hold
    ([_item("workload:x", "workload_token", "workload", 3)], True),
    # admitted bearer calls from before the binding, refused ones after: judged by the times
    ([_item("workload:x", "workload_token", "workload", 5, refused=1, first="2026-11-22T10:00:00Z")], False),
    ([_item("workload:x", "workload_token", "workload", 5, refused=0, first="2026-11-22T10:00:00Z")], True),
    ([_item("workload:x", "workload_token", "workload", 5, refused=0, first="2026-11-22T10:00:00Z",
            last="2026-11-22T11:00:00Z")], False),
    # another agent's calls are not this agent's
    ([_item("workload:y", "workload_token", "workload", 3, agent="a-other")], False),
])
def test_calls_admitted_below_workload_pop_since_the_binding(items, found):
    since = verify._since(SINCE)
    assert bool(verify.admitted_below_since(items, "a-fr", since)) is found


def test_no_binding_time_is_a_failure_not_a_pass():
    rep = _Rep()
    verify.check_pop_scenes(_verify_cp(), rep, "rg-demo", "rg-fraud", {}, probes=False)
    assert {"identity.demo.below_pop", "identity.fraud.below_pop"} <= {label for label, _ in rep.bad()}


@pytest.mark.parametrize("items,good", [
    (GOOD_FRAUD, True),
    ([], False),
    ([_item(f"x509:{setup.FRAUD_SPIFFE_ID}", "x509_svid", "workload", 2, certs=1)], False),
    ([_item(f"x509:{setup.FRAUD_SPIFFE_ID}", "x509_svid", "workload_pop", 2, certs=1),
      _item("x509:spiffe://elsewhere.example/x", "x509_svid", "workload_pop", 1, certs=1, agent="a-other")], False),
    ([_item("x509:abc123", "x509_svid", "workload_pop", 2, certs=1)], False),  # not grouped by SPIFFE ID
])
def test_the_certificate_calls_are_grouped_by_the_spiffe_id(items, good):
    rep = _Rep()
    verify.check_certificate_grouping(rep, items, "a-fr")
    assert rep.lines[0][2] is good
