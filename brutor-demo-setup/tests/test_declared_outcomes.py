"""Declared outcomes in provisioning: setup.py declares both AI Systems' outcome
catalogues from the agents' own outcomes.json files and the screening agent's
expected delegate outcomes on its dependency edge, idempotently, before the
contracts are minted; verify.py reads them back."""

import copy
import json
from pathlib import Path

import pytest

import setup
import verify
from test_release_identity import FakeCP, StrictCP, provisioner

SYSTEM_ROOT = Path(setup.SYSTEM_ROOT)
SCREENING_FILE = SYSTEM_ROOT / "brutor-demo-screening-agent" / "screening_agent" / "outcomes.json"
FRAUD_FILE = SYSTEM_ROOT / "brutor-demo-fraud-screener-agent" / "fraud_screener" / "outcomes.json"
SCREENING_IDS = {
    "application_processed.loan_approved", "application_processed.loan_rejected",
    "application_processed.loan_referred", "application_processed.held_for_underwriter",
    "application_processed.underwriter_decision_applied", "application_processed.underwriter_hold_renewed",
    "application_processed.underwriter_hold_closed", "application_processed.sent_to_manual_review",
    "no_applications_available", "applications_dispatched",
}
FRAUD_IDS = ["screening_completed.clear", "screening_completed.hit", "screening_completed.review"]
STARTER = [
    {"id": "nothing_to_do", "label": "Nothing to do", "counts_toward_baseline": False,
     "expect": {"max_actions": 2, "max_model_calls": 0, "max_cost_usd": 0}},
    {"id": "task_completed", "label": "Task completed", "counts_toward_baseline": True},
]


def _ids(catalogue):
    return {f"{o['id']}.{v['id']}" if v else o["id"] for o in catalogue for v in (o.get("variants") or [None])}


# --------------------------------------------------------------------------- #
# One source: the agents' files
# --------------------------------------------------------------------------- #
def test_the_catalogues_are_the_agents_files_verbatim():
    assert setup.outcome_catalogue(setup.SCREENING_DIST) == json.loads(SCREENING_FILE.read_text())["outcomes"]
    assert setup.outcome_catalogue(setup.FRAUD_DIST) == json.loads(FRAUD_FILE.read_text())["outcomes"]
    assert _ids(setup.outcome_catalogue(setup.SCREENING_DIST)) == SCREENING_IDS
    assert _ids(setup.outcome_catalogue(setup.FRAUD_DIST)) == set(FRAUD_IDS)


def test_the_screening_agent_expects_exactly_what_the_fraud_screener_declares():
    """Cross-component: the dependency's expected_outcomes (screening agent's
    file) are the fraud screener's declared ids (its own file)."""
    expected = setup.expected_delegate_outcomes(setup.SCREENING_DIST, setup.FRAUD_DIST)
    assert expected == FRAUD_IDS == sorted(_ids(setup.outcome_catalogue(setup.FRAUD_DIST)))


def test_normalize_ignores_order_and_echoed_defaults():
    want = setup.outcome_catalogue(setup.SCREENING_DIST)
    echoed = copy.deepcopy(list(reversed(want)))
    for o in echoed:
        o.setdefault("description", None)
        o["variants"] = list(reversed(o.get("variants") or []))
        for v in o["variants"]:
            v.setdefault("expect", None)
            v.setdefault("description", None)
        if isinstance(o.get("expect"), dict) and "forbids_capabilities" in o["expect"]:
            o["expect"]["forbids_capabilities"] = list(reversed(o["expect"]["forbids_capabilities"]))
    assert setup.normalize_catalogue(echoed) == setup.normalize_catalogue(want)
    changed = copy.deepcopy(want)
    changed[0]["variants"][0]["label"] = "Recommended: yes"
    assert setup.normalize_catalogue(changed) != setup.normalize_catalogue(want)
    flipped = copy.deepcopy(want)
    flipped[1]["counts_toward_baseline"] = True
    assert setup.normalize_catalogue(flipped) != setup.normalize_catalogue(want)


# --------------------------------------------------------------------------- #
# Step 9c: PUT the catalogues, only when they differ
# --------------------------------------------------------------------------- #
def _outcomes_cp(stored, *, keep=True, envelope=True):
    """A Control Plane holding one catalogue per AI System (rg-demo, rg-fraud)."""
    state = {gid: copy.deepcopy(cat) for gid, cat in stored.items()}

    def get(gid):
        return lambda _b: ({"ai_system_id": gid, "outcomes": copy.deepcopy(state[gid])} if envelope
                           else copy.deepcopy(state[gid]))

    def put(gid):
        def answer(body):
            if keep:
                state[gid] = copy.deepcopy(body["outcomes"])
            return {"ai_system_id": gid, "outcomes": copy.deepcopy(state[gid])}
        return answer

    routes = {}
    for gid in stored:
        routes[("GET", f"/v1/admin/ai-systems/{gid}/outcomes")] = get(gid)
        routes[("PUT", f"/v1/admin/ai-systems/{gid}/outcomes")] = put(gid)
    routes[("GET", "/v1/admin/resource-groups/rg-fraud")] = lambda _b: {"delegate_basis_health": True}
    cp = FakeCP(routes)
    cp.state = state
    return cp


def _prov(cp):
    prov = provisioner(cp)
    prov.ids["fraud_group_id"] = "rg-fraud"
    return prov


def test_a_fresh_system_gets_both_catalogues_declared_once(capsys):
    cp = _outcomes_cp({"rg-demo": STARTER, "rg-fraud": STARTER})
    _prov(cp).declared_outcomes()
    assert cp.writes() == [
        ("PUT", "/v1/admin/ai-systems/rg-fraud/outcomes", {"outcomes": setup.outcome_catalogue(setup.FRAUD_DIST)}),
        ("PUT", "/v1/admin/ai-systems/rg-demo/outcomes", {"outcomes": setup.outcome_catalogue(setup.SCREENING_DIST)}),
    ]
    out = capsys.readouterr().out
    assert "✓ outcomes.fraud: declared screening_completed.clear, screening_completed.hit, screening_completed.review" in out
    assert "✓ outcomes.demo: declared application_processed.held_for_underwriter" in out
    # a re-run finds them stored and writes nothing (the contract does not drift)
    _prov(cp).declared_outcomes()
    assert len(cp.writes()) == 2
    assert "10 declared id(s) unchanged" in capsys.readouterr().out


def test_a_stored_catalogue_echoed_with_defaults_and_another_order_is_not_rewritten():
    demo = setup.outcome_catalogue(setup.SCREENING_DIST)
    echoed = [dict(o, description=o.get("description")) for o in reversed(demo)]
    cp = _outcomes_cp({"rg-demo": echoed, "rg-fraud": setup.outcome_catalogue(setup.FRAUD_DIST)})
    _prov(cp).declared_outcomes()
    assert cp.writes() == []


def test_a_bare_list_answer_is_tolerated():
    cp = _outcomes_cp({"rg-demo": setup.outcome_catalogue(setup.SCREENING_DIST),
                       "rg-fraud": setup.outcome_catalogue(setup.FRAUD_DIST)}, envelope=False)
    _prov(cp).declared_outcomes()
    assert cp.writes() == []


def test_only_the_system_whose_catalogue_differs_is_written():
    cp = _outcomes_cp({"rg-demo": STARTER, "rg-fraud": setup.outcome_catalogue(setup.FRAUD_DIST)})
    _prov(cp).declared_outcomes()
    assert [w[1] for w in cp.writes()] == ["/v1/admin/ai-systems/rg-demo/outcomes"]


def test_a_catalogue_the_control_plane_did_not_keep_is_an_error():
    cp = _outcomes_cp({"rg-demo": STARTER, "rg-fraud": STARTER}, keep=False)
    with pytest.raises(setup.StepError, match="did not keep"):
        _prov(cp).declared_outcomes()


def test_a_catalogue_that_cannot_be_read_stops_the_script():
    with pytest.raises(setup.StepError, match="GET /v1/admin/ai-systems/rg-fraud/outcomes -> HTTP 404"):
        _prov(StrictCP({})).declared_outcomes()


def test_the_outcomes_are_declared_before_the_contracts_are_minted(monkeypatch):
    order = []
    names = ("login", "preflight", "models", "org_unit", "ai_systems", "bind_models", "mcp_servers", "skill",
             "agent_card", "identities_and_keys", "demo_identity_policy", "composition",
             "declared_outcomes", "tool_prices", "run_policies", "approvers",
             "governance", "consumption_setup", "assurance", "compliance", "contract_and_gate", "write_env",
             "print_next")
    for name in names:
        monkeypatch.setattr(setup.Provisioner, name, lambda self, n=name: order.append(n))
    prov = provisioner(FakeCP({}))
    prov.residency = False
    prov.run()
    assert order.index("composition") < order.index("declared_outcomes") < order.index("contract_and_gate")
    assert order.index("mcp_servers") < order.index("run_policies") < order.index("contract_and_gate")  # the rule is in the contract


# --------------------------------------------------------------------------- #
# Step 9b: the dependency carries expected_outcomes
# --------------------------------------------------------------------------- #
DEPS = "/v1/admin/ai-systems/rg-demo/dependencies"


def _composition_cp(edges):
    state = {"edges": copy.deepcopy(edges)}

    def post(body):
        state["edges"].append(dict(body, id="dep-1"))
        return {"id": "dep-1"}

    def patch(body):
        state["edges"][0].update(body)
        return dict(state["edges"][0])

    cp = FakeCP({("GET", DEPS): lambda _b: {"dependencies": copy.deepcopy(state["edges"])},
                 ("POST", DEPS): post, ("PATCH", f"{DEPS}/dep-1"): patch})
    return cp


def _comp_prov(cp):
    prov = _prov(cp)
    prov.ids["fraud_card_id"] = "card-1"
    return prov


def _edge(**over):
    edge = {"id": "dep-1", "role": "shared_service", "depends_on_system_id": "rg-fraud", "agent_card_id": "card-1",
            "criticality": "critical", "contributes_to_decision": True, "contract_pin": None,
            "supplier_legal_entity": None, "expected_outcomes": FRAUD_IDS}
    edge.update(over)
    return edge


def test_a_new_edge_is_declared_with_the_expected_outcomes():
    cp = _composition_cp([])
    _comp_prov(cp).composition()
    [(method, path, body)] = cp.writes()
    assert (method, path) == ("POST", DEPS)
    assert body["expected_outcomes"] == FRAUD_IDS
    # re-run: nothing differs
    _comp_prov(cp).composition()
    assert len(cp.writes()) == 1


def test_an_edge_without_expected_outcomes_gets_only_that_patched():
    cp = _composition_cp([_edge(expected_outcomes=None)])
    _comp_prov(cp).composition()
    assert cp.writes() == [("PATCH", f"{DEPS}/dep-1", {"expected_outcomes": FRAUD_IDS})]
    _comp_prov(cp).composition()
    assert len(cp.writes()) == 1


def test_expected_outcomes_in_another_order_are_not_rewritten():
    cp = _composition_cp([_edge(expected_outcomes=list(reversed(FRAUD_IDS)))])
    _comp_prov(cp).composition()
    assert cp.writes() == []


def test_a_narrower_stored_list_is_converged():
    cp = _composition_cp([_edge(expected_outcomes=["screening_completed.clear"])])
    _comp_prov(cp).composition()
    assert cp.writes() == [("PATCH", f"{DEPS}/dep-1", {"expected_outcomes": FRAUD_IDS})]


# --------------------------------------------------------------------------- #
# Dry run and verify.py
# --------------------------------------------------------------------------- #
def test_the_dry_run_plan_names_both_catalogues_and_the_expected_outcomes(capsys):
    setup.dry_run(residency=False, skip_lifecycle=False)
    out = capsys.readouterr().out
    assert "9c. declared_outcomes: PUT /v1/admin/ai-systems/{fraud,demo}/outcomes" in out
    assert "screening_agent/outcomes.json" in out and "fraud_screener/outcomes.json" in out
    assert f"expected_outcomes {FRAUD_IDS}" in out


def _verify_cp(demo, fraud, expected):
    cp = _outcomes_cp({"rg-demo": demo, "rg-fraud": fraud})
    cp.routes[("GET", DEPS)] = {"dependencies": [_edge(expected_outcomes=expected)]}
    return cp


def _run_verify(cp, capsys):
    rep = verify.Report(brief=True)
    verify.check_declared_outcomes(cp, rep, "rg-demo", "rg-fraud")
    return rep, capsys.readouterr().out


def test_verify_reads_back_what_setup_declares(capsys):
    cp = _verify_cp(setup.outcome_catalogue(setup.SCREENING_DIST), setup.outcome_catalogue(setup.FRAUD_DIST),
                    list(reversed(FRAUD_IDS)))
    rep, out = _run_verify(cp, capsys)
    assert rep.failures == []
    assert "✓ outcomes.demo: 3 outcome(s) declared" in out and "✓ outcomes.fraud: 1 outcome(s) declared" in out
    assert "✓ outcomes.dependency:" in out


@pytest.mark.parametrize("which", ["demo", "fraud", "dependency"])
def test_verify_flags_a_catalogue_or_edge_that_differs(capsys, which):
    demo = STARTER if which == "demo" else setup.outcome_catalogue(setup.SCREENING_DIST)
    fraud = STARTER if which == "fraud" else setup.outcome_catalogue(setup.FRAUD_DIST)
    expected = None if which == "dependency" else FRAUD_IDS
    rep, _ = _run_verify(_verify_cp(demo, fraud, expected), capsys)
    assert rep.failures, which


# --------------------------------------------------------------------------- #
# The outcome basis (outcome basis, Phase A): catalogue basis, the card's signing key,
# delegate_basis_health
# --------------------------------------------------------------------------- #
def _b64d(text):
    import base64
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def test_the_fraud_catalogue_declares_the_basis():
    [outcome] = setup.outcome_catalogue(setup.FRAUD_DIST)
    assert outcome["basis"] == {"require": ["record", "as_of", "ruleset"], "max_validity_seconds": 900}
    assert "basis" not in json.dumps(setup.outcome_catalogue(setup.SCREENING_DIST))
    # the comparison sees a changed basis
    changed = copy.deepcopy(setup.outcome_catalogue(setup.FRAUD_DIST))
    changed[0]["basis"]["max_validity_seconds"] = 60
    assert setup.normalize_catalogue(changed) != setup.normalize_catalogue(setup.outcome_catalogue(setup.FRAUD_DIST))


def test_the_public_jwk_is_the_keys_public_half_only():
    seed = setup.new_basis_seed()
    jwk = setup.basis_signing_jwk(seed)
    assert set(jwk) == {"kty", "crv", "kid", "x", "alg", "use"}
    assert (jwk["kty"], jwk["crv"], jwk["kid"], jwk["alg"], jwk["use"]) == (
        "OKP", "Ed25519", setup.BASIS_SIGNING_KID, "EdDSA", "sig")
    assert len(_b64d(jwk["x"])) == 32 and "=" not in jwk["x"]
    assert len(_b64d(seed)) == 32 and seed not in json.dumps(jwk)
    # it verifies what the seed signs
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
    sig = Ed25519PrivateKey.from_private_bytes(_b64d(seed)).sign(b"basis")
    Ed25519PublicKey.from_public_bytes(_b64d(jwk["x"])).verify(sig, b"basis")


def test_the_signing_key_is_generated_once_and_kept_in_the_env_file(capsys):
    prov = provisioner(FakeCP({}))
    prov.env = {}
    seed = prov.ensure_basis_signing_key()
    assert prov.env[setup.BASIS_SIGNING_ENV] == seed and prov.ensure_basis_signing_key() == seed
    prov.env = {setup.BASIS_SIGNING_ENV: seed}
    assert prov.ensure_basis_signing_key() == seed
    prov.env = {setup.BASIS_SIGNING_ENV: "garbage"}
    assert prov.ensure_basis_signing_key() != "garbage"  # a malformed value is replaced
    out = capsys.readouterr()
    assert seed not in out.out + out.err


def test_the_key_file_is_git_ignored_and_never_a_tracked_name():
    ignore = (SYSTEM_ROOT / ".gitignore").read_text()
    assert ".demo.env" in ignore  # where the seed is written (0600)


def _card_cp(existing=None):
    state = {"card": copy.deepcopy(existing)}

    def listing(_b):
        return {"cards": [{"id": "card-1", "name": setup.FRAUD_CARD_NAME}] if state["card"] else []}

    def post(body):
        state["card"] = dict(body, id="card-1")
        return {"id": "card-1"}

    def patch(body):
        state["card"].update(body)
        return dict(state["card"])

    cp = FakeCP({("GET", "/v1/admin/agent-cards"): listing, ("POST", "/v1/admin/agent-cards"): post,
                 ("GET", "/v1/admin/agent-cards/card-1"): lambda _b: copy.deepcopy(state["card"]),
                 ("PATCH", "/v1/admin/agent-cards/card-1"): patch,
                 ("POST", "/v1/admin/agent-cards/card-1/sign"): lambda _b: {},
                 ("PUT", "/v1/admin/resource-groups/rg-demo/agent-cards"): lambda _b: {}})
    cp.state = state
    return cp


def _card_prov(cp, monkeypatch):
    import requests
    monkeypatch.setattr(setup.requests, "get", lambda *a, **k: (_ for _ in ()).throw(requests.ConnectionError()))
    prov = _prov(cp)
    prov.env = {}
    return prov


def test_a_new_card_is_created_with_the_signing_jwks(monkeypatch):
    cp = _card_cp()
    prov = _card_prov(cp, monkeypatch)
    prov.agent_card()
    jwks = cp.state["card"]["outcome_signing_jwks"]
    assert jwks == {"keys": [setup.basis_signing_jwk(prov.env[setup.BASIS_SIGNING_ENV])]}
    assert "d" not in jwks["keys"][0]


def test_an_existing_card_gets_the_jwks_once(monkeypatch):
    cp = _card_cp({"card_json": setup.FALLBACK_FRAUD_CARD, "version": setup.component_version(setup.FRAUD_DIST)})
    prov = _card_prov(cp, monkeypatch)
    prov.agent_card()
    patched = [w for w in cp.writes("PATCH") if w[1] == "/v1/admin/agent-cards/card-1"]
    assert patched and "outcome_signing_jwks" in patched[0][2]
    before = len(cp.writes("PATCH"))
    prov.agent_card()  # the same key: nothing to change
    assert len(cp.writes("PATCH")) == before


# The members an A2A v1.0 AgentCard and AgentSkill define: the card the
# gateway publishes is exactly that type, so the card registered is too.
A2A_CARD_MEMBERS = {"name", "description", "supportedInterfaces", "provider", "version",
                    "documentationUrl", "capabilities", "securitySchemes", "securityRequirements",
                    "defaultInputModes", "defaultOutputModes", "skills", "signatures", "iconUrl"}
A2A_SKILL_MEMBERS = {"id", "name", "description", "tags", "examples", "inputModes", "outputModes",
                     "securityRequirements"}
FRAUD_SKILL_SETTINGS = {setup.FRAUD_CAPABILITY: {"data_classification": ["PII"]}}


def test_the_fallback_card_is_exactly_an_a2a_card():
    card = setup.FALLBACK_FRAUD_CARD
    assert set(card) <= A2A_CARD_MEMBERS, sorted(set(card) - A2A_CARD_MEMBERS)
    for skill in card["skills"]:
        assert set(skill) <= A2A_SKILL_MEMBERS, sorted(set(skill) - A2A_SKILL_MEMBERS)


def test_a_new_card_keeps_the_skill_classification_beside_the_card(monkeypatch):
    cp = _card_cp()
    prov = _card_prov(cp, monkeypatch)
    prov.agent_card()
    assert cp.state["card"]["skill_settings"] == FRAUD_SKILL_SETTINGS
    assert "data_classification" not in json.dumps(cp.state["card"]["card_json"])


def test_an_existing_card_gets_the_skill_settings_once(monkeypatch):
    cp = _card_cp({"card_json": setup.FALLBACK_FRAUD_CARD, "version": setup.component_version(setup.FRAUD_DIST)})
    prov = _card_prov(cp, monkeypatch)
    prov.agent_card()
    patched = [w for w in cp.writes("PATCH") if w[1] == "/v1/admin/agent-cards/card-1"]
    assert patched and patched[0][2]["skill_settings"] == FRAUD_SKILL_SETTINGS
    before = len(cp.writes("PATCH"))
    prov.agent_card()  # the same settings: nothing to change
    assert len(cp.writes("PATCH")) == before


def test_delegate_basis_health_is_switched_on_for_the_delegate_once():
    stored = {"rg-demo": STARTER, "rg-fraud": setup.outcome_catalogue(setup.FRAUD_DIST)}
    cp = _outcomes_cp(stored)
    group = {"delegate_basis_health": False}
    cp.routes[("GET", "/v1/admin/resource-groups/rg-fraud")] = lambda _b: dict(group)

    def patch(body):
        group.update(body)
        return dict(group)

    cp.routes[("PATCH", "/v1/admin/resource-groups/rg-fraud")] = patch
    _prov(cp).declared_outcomes()
    assert ("PATCH", "/v1/admin/resource-groups/rg-fraud", {"delegate_basis_health": True}) in cp.writes()
    n = len(cp.writes())
    _prov(cp).declared_outcomes()
    assert not [w for w in cp.writes()[n:] if w[0] == "PATCH"]
    assert group["delegate_basis_health"] is True


# --------------------------------------------------------------------------- #
# verify.py: the basis line
# --------------------------------------------------------------------------- #
APP = "APP-20261124-0007"
RUN_ID = f"bds-{APP}-01HZX3K9Q4R5T6V7W8Y9Z0ABCD"
ROOT = "01HZX3K9Q4R5T6V7W8Y9Z0ROOT"
# The gateway seals a record id under its keyring version: the bootstrap
# version `boot-<11 hex>` of a fresh installation, `kr-<12 hex>` after a rotation.
HMAC = "rid1:boot-4f112d0d1e5:" + "ab" * 32
# The gateway's record of the run's applications_get: the application the run read.
# A run the agent opened with POST /v1/runs carries no agent run id at the Control Plane.
READ_BODY = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                        "params": {"name": "applications_get", "arguments": {"application_id": APP}}})


class _Rep:
    def __init__(self):
        self.lines, self.failures, self.payloads = [], [], {}

    def line(self, label, text, good=None):
        self.lines.append((label, text, good))
        if good is False:
            self.failures.append(label)

    def detail(self, text):
        pass

    def by(self, label):
        return next(g for lab, _t, g in self.lines if lab == label)


def _basis_cp(*, conformance="ok", sealed=None, clear_version="3", leak=False, signature="verified",
              asserted=True, read_body=READ_BODY, body_state="available"):
    sealed = sealed if sealed is not None else {
        "carrier": "header", "received_at": "2026-11-24T10:00:01Z",
        "basis_signature": {"verdict": signature, "kid": "fraud-demo-1"},
        "records": [{"kind": "application", "id_hmac": HMAC, "version": "3"}],
        "as_of": "2026-11-24T10:00:00Z", "ruleset": "fc-rules@2026.11.3",
        "expires": "2026-11-24T10:10:00Z", "expires_effective": "2026-11-24T10:10:00Z",
    }
    call = {"segment_id": "s1", "run_id": "run-1", "outcome_basis": sealed, "outcome_basis_conformance": conformance}
    if leak:
        call["note"] = APP
    row = dict(id="run-1", root_task_id=ROOT, step_count=verify.EXPECT_STEPS)
    if asserted:
        row["run_id"] = RUN_ID
    detail = {"root_task_id": ROOT, "actions": [
        {"id": "log-get", "target_kind": "mcp", "capability": "applications_get", "correlation_id": "corr-get"},
        {"target_kind": "a2a", "outcome_basis_conformance": "ok",
         "outcome_basis_clear": {"raw": "x", "records": [{"kind": "application", "id": APP, "version": clear_version}]}}]}
    return FakeCP({
        ("GET", "/v1/admin/ai-systems/rg-demo/runs"): lambda _b: {"runs": [row]},
        ("GET", "/v1/admin/runs/run-1"): lambda _b: detail,
        ("GET", "/v1/admin/runs/run-1/trajectory"): {"steps": [{"step_id": s} for s in ("gather", "assess", "decide")], "turns": [{"tools": sorted(verify.SCREENING_GATHER_TOOLS)}]},
        ("GET", "/v1/admin/ai-systems/rg-fraud/served-calls"): lambda _b: {"calls": [call], "total": 1},
        ("GET", "/v1/admin/proxy-logs/thread/corr-get"): {"logs": [
            {"id": "log-get", "request": {"body_state": body_state, "body_preview": read_body}}]},
    })


def _probe_runner(tampered="invalid"):
    doc = {"checks": [{"name": "signed", "observed": "basis ok", "expected": "ok", "met": True},
                      {"name": "tampered", "observed": f"basis {tampered}", "expected": "invalid", "met": tampered == "invalid"}]}

    def run(cmd, data=None):
        assert cmd[-3:-1] == ["-m", "screening_agent.basis_probe"] or "screening_agent.basis_probe" in cmd
        return type("R", (), {"stdout": json.dumps(doc) + "\n", "stderr": "", "returncode": 0})()
    return run


def test_the_basis_line_is_ok_for_a_conforming_signed_served_call():
    rep = _Rep()
    verify.check_outcome_basis(_basis_cp(), rep, "rg-demo", "rg-fraud", probes=True, runner=_probe_runner())
    assert rep.failures == []
    for label in ("basis.served", "basis.record", "basis.signature", "basis.expires", "basis.no_clear_id", "basis.outbound",
                  "probe.basis.signed", "probe.basis.tampered"):
        assert rep.by(label) is True, label


@pytest.mark.parametrize("kwargs, failing", [
    (dict(conformance="invalid"), "basis.served"),
    (dict(conformance="missing"), "basis.served"),
    (dict(signature="invalid"), "basis.signature"),
    (dict(signature="absent"), "basis.signature"),
    (dict(leak=True), "basis.no_clear_id"),
    (dict(clear_version="4"), "basis.outbound"),
    (dict(sealed={"records": [{"kind": "application", "id_hmac": APP, "version": "3"}]}), "basis.record"),
])
def test_the_basis_line_fails_on_each_deviation(kwargs, failing):
    rep = _Rep()
    verify.check_outcome_basis(_basis_cp(**kwargs), rep, "rg-demo", "rg-fraud")
    assert failing in rep.failures


def test_a_run_opened_by_handle_is_matched_to_the_application_it_read():
    """A run the agent opened with POST /v1/runs carries no agent run id at the
    Control Plane: its application is the one its applications_get asked for."""
    rep = _Rep()
    verify.check_outcome_basis(_basis_cp(asserted=False), rep, "rg-demo", "rg-fraud")
    assert rep.failures == []
    assert rep.by("basis.no_clear_id") is True and rep.by("basis.outbound") is True


@pytest.mark.parametrize("kwargs", [
    dict(body_state="pruned"),
    dict(read_body="not json"),
    dict(read_body=READ_BODY.replace("applications_get", "applications_list_pending")),
    dict(read_body=READ_BODY.replace(APP, "APP-20261124-0099")),
])
def test_a_run_whose_application_is_not_known_fails_the_id_lines(kwargs):
    rep = _Rep()
    verify.check_outcome_basis(_basis_cp(asserted=False, **kwargs), rep, "rg-demo", "rg-fraud")
    assert "basis.outbound" in rep.failures


@pytest.mark.parametrize("id_hmac, ok", [
    ("rid1:boot-4f112d0d1e5:" + "ab" * 32, True),
    ("rid1:kr-000000000001:" + "ab" * 32, True),
    ("rid1:k1:" + "ab" * 32, False),
    ("rid1:KR-1:" + "ab" * 32, False),
    ("rid1:kr-000000000001:" + "AB" * 32, False),
    ("rid1:kr-000000000001:" + "ab" * 31, False),
    ("rid2:kr-000000000001:" + "ab" * 32, False),
    ("rid1::" + "ab" * 32, False),
    (APP, False),
])
def test_the_sealed_record_is_in_the_gateways_form(id_hmac, ok):
    sealed = {"basis_signature": {"verdict": "verified", "kid": "fraud-demo-1"}, "expires_effective": "x",
              "records": [{"kind": "application", "id_hmac": id_hmac, "version": "3"}]}
    rep = _Rep()
    verify.check_outcome_basis(_basis_cp(sealed=sealed), rep, "rg-demo", "rg-fraud")
    assert rep.by("basis.record") is ok


def test_a_tampered_signature_that_the_gateway_accepts_is_a_failure():
    rep = _Rep()
    verify.check_outcome_basis(_basis_cp(), rep, "rg-demo", "rg-fraud", probes=True, runner=_probe_runner(tampered="ok"))
    assert "probe.basis.tampered" in rep.failures


def test_no_full_run_yet_is_not_a_failure():
    rep = _Rep()
    cp = FakeCP({("GET", "/v1/admin/ai-systems/rg-demo/runs"): lambda _b: {"runs": []}})
    verify.check_outcome_basis(cp, rep, "rg-demo", "rg-fraud")
    assert rep.failures == [] and rep.by("basis") is None
