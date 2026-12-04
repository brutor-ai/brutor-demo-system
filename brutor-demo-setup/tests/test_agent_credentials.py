"""What each agent identity authenticates with, as setup.py leaves it.

A key never authenticates an agent bound to `pop` or `mtls`: the Control
Plane refuses to bind a key to such an agent (409
`credential_binding_refuses_api_key`, at the mint), refuses to bind the agent
while a live key is bound to it (409, `api_key_ids`), and the gateway refuses
such a key on every request (403 `CREDENTIAL_BINDING_REQUIRED`). So with
workload identity (the default) setup mints no key and retires the keys an
API-key walkthrough left; the walkthrough (`BRUTOR_DEMO_AUTH=api_key`) binds
the identities to `any`, the binding a key authenticates under, before it
mints them."""

import pytest

import setup
from test_runtime_hooks import FakeCP

GID, AID = "rg-demo", "ag-scr"
KEYS = f"/v1/admin/resource-groups/{GID}/api-keys"
IDENTITY = f"/v1/admin/agent-identities/{AID}"


class CredentialCP(FakeCP):
    """The Control Plane's rules for keys and bindings, in miniature."""

    def __init__(self, binding="any", keys=(), refuse_binding_for=()):
        self.state = {"credential_binding": binding}
        self.keys = [dict(k) for k in keys]
        self.refuse_binding_for = list(refuse_binding_for)  # live keys bound elsewhere (other groups)
        super().__init__({})

    def _live(self):
        return [k for k in self.keys if not k.get("revoked") and k.get("agent_id") == AID]

    def get(self, path, params=None, tolerate=()):
        self.calls.append(("GET", path, None))
        if path == IDENTITY:
            return 200, dict(self.state)
        if path == KEYS:
            return 200, {"keys": [dict(k) for k in self.keys if not k.get("revoked")]}
        return 404, None

    def post(self, path, body=None, params=None, tolerate=(), headers=None):
        self.calls.append(("POST", path, body))
        if path == KEYS:
            if self.state["credential_binding"] in ("pop", "mtls"):
                status = 409
                if status not in tolerate:
                    raise setup.StepError(self.step, f"POST {path} -> HTTP 409 credential_binding_refuses_api_key")
                return 409, {"detail": {"code": "credential_binding_refuses_api_key"}}
            key = {"id": f"apikey-{len(self.keys) + 1}", "name": body["name"], "agent_id": body["agent_id"]}
            self.keys.append(key)
            return 201, {**key, "key_value": f"sk_brutor_api_FAKE_{key['id']}"}
        if path.startswith("/v1/admin/resource-groups/api-keys/") and path.endswith("/revoke"):
            kid = path.split("/")[-2]
            for k in self.keys:
                if k["id"] == kid:
                    k["revoked"] = True
                    return 200, {"message": "API key revoked successfully", "key_id": kid}
            return 404, None
        return 404, None

    def patch(self, path, body=None, params=None, tolerate=()):
        self.calls.append(("PATCH", path, dict(body)))
        if path == IDENTITY and "credential_binding" in body:
            live = [k["id"] for k in self._live()] + self.refuse_binding_for
            if body["credential_binding"] in ("pop", "mtls") and live:
                return 409, {"detail": {"code": "credential_binding_refuses_api_key", "api_key_ids": live}}
            self.state.update(body)
            return 200, dict(self.state)
        return 404, None


def provisioner(cp, env=None):
    prov = setup.Provisioner.__new__(setup.Provisioner)
    prov.cp = prov.raw = cp
    prov.ids = {}
    prov.env = dict(env or {})
    return prov


def writes(cp):
    return [(m, p) for m, p, _ in cp.calls if m != "GET"]


# --------------------------------------------------------------------------- #
# Workload identity (the default)
# --------------------------------------------------------------------------- #
def test_a_bound_agent_gets_no_key(monkeypatch):
    monkeypatch.setattr(setup, "DEMO_AUTH", "workload")
    cp = CredentialCP()
    key = provisioner(cp).agent_credential_setup("screening", GID, setup.SCREENING_KEY_NAME, AID, "BRUTOR_API_KEY")
    assert key == ""
    assert cp.state["credential_binding"] == "pop"
    assert writes(cp) == [("PATCH", IDENTITY)]
    assert not [c for c in cp.calls if c[0] == "POST" and c[1] == KEYS], "no key is minted"


def test_the_keys_a_walkthrough_left_are_revoked_before_the_binding(monkeypatch):
    monkeypatch.setattr(setup, "DEMO_AUTH", "workload")
    cp = CredentialCP(keys=[
        {"id": "k-demo", "name": setup.SCREENING_KEY_NAME, "agent_id": AID},
        {"id": "k-rotated", "name": f"{setup.SCREENING_KEY_NAME}-20261101-090000", "agent_id": AID},
        {"id": "k-other-agent", "name": setup.SCREENING_KEY_NAME, "agent_id": "ag-other"},
        {"id": "k-unrelated", "name": "someone-elses-key", "agent_id": None},
    ])
    provisioner(cp, {"BRUTOR_API_KEY": "sk_brutor_api_FAKE_old"}).agent_credential_setup(
        "screening", GID, setup.SCREENING_KEY_NAME, AID, "BRUTOR_API_KEY")
    revoked = [p.split("/")[-2] for m, p in writes(cp) if p.endswith("/revoke")]
    assert sorted(revoked) == ["k-demo", "k-rotated"]
    assert writes(cp)[-1] == ("PATCH", IDENTITY), "the binding comes after the revocations"
    assert cp.state["credential_binding"] == "pop"


def test_a_key_setup_did_not_mint_is_named_not_revoked(monkeypatch):
    monkeypatch.setattr(setup, "DEMO_AUTH", "workload")
    cp = CredentialCP(refuse_binding_for=["apikey-elsewhere"])
    with pytest.raises(setup.StepError) as raised:
        provisioner(cp).agent_credential_setup("screening", GID, setup.SCREENING_KEY_NAME, AID, "BRUTOR_API_KEY")
    text = str(raised.value)
    assert "apikey-elsewhere" in text and "credential_binding_refuses_api_key" in text
    assert "revoke or unbind" in text
    assert not [p for _, p in writes(cp) if p.endswith("/revoke")]


def test_an_identity_already_bound_is_left_alone(monkeypatch):
    monkeypatch.setattr(setup, "DEMO_AUTH", "workload")
    cp = CredentialCP(binding="mtls")
    prov = provisioner(cp, {"FRAUD_BINDING_SINCE": "2026-11-01T00:00:00Z"})
    assert prov.agent_credential_setup("fraud", GID, setup.FRAUD_KEY_NAME, AID, "FRAUD_BRUTOR_API_KEY") == ""
    assert writes(cp) == []
    assert prov.ids["FRAUD_BINDING_SINCE"] == "2026-11-01T00:00:00Z"


# --------------------------------------------------------------------------- #
# The API-key walkthrough
# --------------------------------------------------------------------------- #
def test_the_walkthrough_binds_any_before_it_mints_the_key(monkeypatch):
    monkeypatch.setattr(setup, "DEMO_AUTH", "api_key")
    cp = CredentialCP(binding="pop")
    prov = provisioner(cp, {"SCREENING_BINDING_SINCE": "2026-11-01T00:00:00Z"})
    key = prov.agent_credential_setup("screening", GID, setup.SCREENING_KEY_NAME, AID, "BRUTOR_API_KEY")
    assert key.startswith("sk_brutor_api_FAKE_")
    assert writes(cp) == [("PATCH", IDENTITY), ("POST", KEYS)]
    assert cp.state["credential_binding"] == "any"
    assert cp.keys[0]["agent_id"] == AID
    # `any` is no binding the gateway holds calls to: no time is kept for it
    assert prov.ids["SCREENING_BINDING_SINCE"] is None


def test_the_walkthrough_keeps_a_key_it_knows(monkeypatch):
    monkeypatch.setattr(setup, "DEMO_AUTH", "api_key")
    cp = CredentialCP(keys=[{"id": "k-demo", "name": setup.SCREENING_KEY_NAME, "agent_id": AID}])
    key = provisioner(cp, {"BRUTOR_API_KEY": "sk_brutor_api_FAKE_known"}).agent_credential_setup(
        "screening", GID, setup.SCREENING_KEY_NAME, AID, "BRUTOR_API_KEY")
    assert key == "sk_brutor_api_FAKE_known"
    assert writes(cp) == []


# --------------------------------------------------------------------------- #
# .demo.env
# --------------------------------------------------------------------------- #
def _written(monkeypatch, credential, keys, since):
    written = {}
    monkeypatch.setattr(setup, "write_demo_env", written.update)
    monkeypatch.setattr(setup, "DEMO_AUTH", credential)
    prov = provisioner(FakeCP({}), {"BRUTOR_API_KEY": "sk_brutor_api_FAKE_stale",
                                    "SCREENING_BINDING_SINCE": "2026-11-01T00:00:00Z"})
    prov.portal_approver = False
    prov.ids.update({
        "screening_api_key": keys[0], "fraud_api_key": keys[1], "applications_mcp_server_id": "a",
        "bureau_mcp_server_id": "b", "skills_mcp_server_id": "s", "fraud_card_id": "c",
        "classifier_model_name": "gpt-5.2", "drafter_model_name": "gpt-5.5", "demo_group_id": GID,
        "fraud_group_id": "rg-f", "org_group_id": "rg-o",
        "SCREENING_BINDING_SINCE": since, "FRAUD_BINDING_SINCE": since})
    prov.write_env()
    return written


def test_with_workload_identity_demo_env_holds_no_key(monkeypatch):
    written = _written(monkeypatch, "workload", ("", ""), "2026-11-23T09:00:00Z")
    assert written["BRUTOR_API_KEY"] == "" and written["FRAUD_BRUTOR_API_KEY"] == ""
    assert written["SCREENING_BINDING_SINCE"] == "2026-11-23T09:00:00Z"


def test_the_walkthrough_writes_the_keys_and_no_binding_time(monkeypatch):
    written = _written(monkeypatch, "api_key", ("sk_brutor_api_FAKE_1", "sk_brutor_api_FAKE_2"), None)
    assert (written["BRUTOR_API_KEY"], written["FRAUD_BRUTOR_API_KEY"]) == ("sk_brutor_api_FAKE_1",
                                                                            "sk_brutor_api_FAKE_2")
    assert "SCREENING_BINDING_SINCE" not in written and "FRAUD_BINDING_SINCE" not in written


def test_setup_and_the_agents_use_different_variables():
    """setup.py is steered by BRUTOR_DEMO_AUTH (workload | api_key); BRUTOR_CREDENTIAL
    (dpop | mtls | workload | api_key) is the agents' own, written to .demo.env."""
    import pathlib
    root = pathlib.Path(setup.__file__).parent
    src = (root / "setup.py").read_text()
    assert 'os.environ.get("BRUTOR_DEMO_AUTH"' in src
    assert 'os.environ.get("BRUTOR_CREDENTIAL"' not in src
    env_example = (root / ".env.example").read_text()
    assert "\nBRUTOR_DEMO_AUTH=workload\n" in env_example
    assert "\nBRUTOR_CREDENTIAL=" not in env_example
    verify_cmd = (root / "copied_key.py").read_text()
    assert "demo.sh verify" not in verify_cmd
