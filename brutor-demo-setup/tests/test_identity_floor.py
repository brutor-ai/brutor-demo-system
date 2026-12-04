"""The high-risk Demo System and the production identity floor.

A high-risk AI System in production (`active`, `deprecated`, `retired`)
requires the credential level `workload_pop`: proof of possession, a
DPoP-bound token or an X.509-SVID over mTLS. The demo's agents present both
(the screening agent DPoP, the fraud screener its X.509-SVID over mutual
TLS), and their identities are bound to them (`pop`, `mtls`), so their
earlier bearer calls no longer count: setup promotes both AI Systems to
`active` through the lifecycle gate. When the gate refuses, setup prints
every unmet requirement and, per agent, why each form at the required level
cannot be presented. The Demo System's own identity policy requires
`workload_pop`, enforced, from its first call, so a bearer token is refused
at every stage and no API key is minted in the system.
"""

import pytest

import setup
import verify
from test_release_identity import FakeCP


# --------------------------------------------------------------------------- #
# The rule
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("tier,floor", [
    ("high", "workload_pop"),
    ("unacceptable", "workload_pop"),
    ("limited", "workload"),
    ("minimal", "workload"),
    (None, "workload"),
])
def test_the_production_floor_follows_the_risk_tier(tier, floor):
    assert setup.production_floor(tier) == floor


def test_the_agents_present_proof_of_possession():
    assert setup.AGENT_LEVEL == "workload_pop"
    assert setup.level_rank(setup.AGENT_LEVEL) >= setup.level_rank(setup.production_floor("high"))
    assert setup.AGENT_FORMS == {"screening": {"credential": "dpop", "binding": "pop"},
                                 "fraud": {"credential": "mtls", "binding": "mtls"}}


# --------------------------------------------------------------------------- #
# setup.py step 14: the lifecycle
# --------------------------------------------------------------------------- #
GATE_DETAIL = ("In active this system requires workload_pop, and it cannot be presented: 1 of the system's 1 "
               "agent(s) cannot present it: brutor-demo-fraud-screener (configured for x509_svid, which this "
               "installation does not offer)")


def _held(reasons=("required_level_not_presentable",)):
    """The gate's answer for the move into active of a system it holds."""
    return {"to_stage": "active", "allowed": False, "unmet": [{
        "key": "workload_identity_enforced", "satisfied": False, "detail": GATE_DETAIL,
        "unmet_reasons": list(reasons),
        "presentability": {"required": "workload_pop", "installation_offers_level": True},
    }]}


REFUSAL = {"detail": {"decision": {"unmet": [{
    "key": "workload_identity_enforced", "label": "Workload identity enforced", "detail": GATE_DETAIL,
    "unmet_reasons": ["required_level_not_presentable"],
    "presentability": {
        "required": "workload_pop", "forms_at_level": ["dpop_brutor_token", "x509_svid"],
        "agents_unable": [{"name": "brutor-demo-fraud-screener", "reason": "form_not_offered",
                           "form_verdicts": [
                               {"form": "dpop_brutor_token", "presentable": False, "reasons": ["binding_excludes_form"]},
                               {"form": "x509_svid", "presentable": False, "reasons": ["form_not_offered"]},
                               {"form": "workload_token", "presentable": False, "reasons": ["binding_excludes_form"]},
                           ]}],
    }}]}}}


def _lifecycle_cp(stages, refuse=None):
    """A Control Plane with two AI Systems at `stages` whose gate allows every
    transition (but the moves into active of the systems in `refuse`) and
    which records each."""
    state = dict(stages)
    refuse = refuse or set()

    def move(gid):
        def answer(body):
            if body["to_stage"] == "active" and gid in refuse:
                return REFUSAL
            state[gid] = body["to_stage"]
            return {"current_stage": body["to_stage"]}
        return answer

    routes = {}
    for gid in stages:
        routes[("GET", f"/v1/admin/ai-systems/{gid}/lifecycle")] = (
            lambda _b, gid=gid: {"current_stage": state[gid], "transitions": []})
        routes[("POST", f"/v1/admin/ai-systems/{gid}/lifecycle")] = move(gid)
        routes[("POST", f"/v1/admin/ai-systems/{gid}/contracts")] = (
            lambda _b, gid=gid: {"contract": {"id": f"c-{gid}", "status": "active", "version": 1}})
        routes[("POST", f"/v1/admin/contracts/c-{gid}/promote")] = lambda _b: {}
    return FakeCP(routes), state


class RefusingCP(FakeCP):
    """As the Control Plane: a refused move answers 409 with the gate's decision."""

    def post(self, path, body=None, params=None, tolerate=()):
        status, data = super().post(path, body, params, tolerate)
        if isinstance(data, dict) and "decision" in (data.get("detail") or {}):
            return 409, data
        return status, data


def _prov(cp):
    prov = setup.Provisioner.__new__(setup.Provisioner)
    prov.cp = prov.raw = cp
    prov.skip_lifecycle = False
    prov.ids = {"demo_group_id": "rg-demo", "fraud_group_id": "rg-fraud"}
    return prov


def test_setup_promotes_both_systems_the_screener_first(capsys):
    cp, state = _lifecycle_cp({"rg-demo": "proposed", "rg-fraud": "proposed"})
    _prov(cp).contract_and_gate()
    assert state == {"rg-demo": "active", "rg-fraud": "active"}
    moves = [(p, b["to_stage"]) for m, p, b in cp.writes("POST") if p.endswith("/lifecycle")]
    assert moves == [("/v1/admin/ai-systems/rg-fraud/lifecycle", "approved"),
                     ("/v1/admin/ai-systems/rg-fraud/lifecycle", "active"),
                     ("/v1/admin/ai-systems/rg-demo/lifecycle", "approved"),
                     ("/v1/admin/ai-systems/rg-demo/lifecycle", "active")]


def test_a_system_already_active_is_left_alone(capsys):
    cp, state = _lifecycle_cp({"rg-demo": "active", "rg-fraud": "active"})
    _prov(cp).contract_and_gate()
    assert not [w for w in cp.writes("POST") if w[1].endswith("/lifecycle")]
    assert "already active" in capsys.readouterr().out


def test_a_refusal_names_each_agents_forms_and_what_to_do(capsys):
    cp, state = _lifecycle_cp({"rg-demo": "proposed", "rg-fraud": "proposed"}, refuse={"rg-fraud"})
    cp.__class__ = RefusingCP
    with pytest.raises(SystemExit) as exit_:
        _prov(cp).contract_and_gate()
    assert exit_.value.code == 1
    out = capsys.readouterr().out
    assert "✗ lifecycle.fraud: active refused by the gate" in out
    assert "unmet: workload_identity_enforced" in out
    line = next(l for l in out.splitlines() if l.strip().startswith("brutor-demo-fraud-screener:"))
    assert "x509_svid: form_not_offered" in line and "./docker-start.sh --with-spire --with-mtls" in line
    assert "dpop_brutor_token: binding_excludes_form" in line
    assert "workload_token" not in line  # below the required level: not one that would meet it
    assert state["rg-demo"] == "proposed"  # stopped before the demo system


@pytest.mark.parametrize("lifecycle,expected", [
    ({"transitions": [_held()]}, "required_level_not_presentable"),
    ({"transitions": [{"to_stage": "active", "unmet": []}]}, None),
    ({"transitions": [{"to_stage": "proposed", "unmet": [{"key": "workload_identity_enforced"}]}]}, None),
    (None, None),
])
def test_the_gates_identity_answer_is_read_from_the_move_into_active(lifecycle, expected):
    req = setup.gate_identity_answer(lifecycle)
    assert (req["unmet_reasons"][0] if req else None) == expected


# --------------------------------------------------------------------------- #
# setup.py: the Demo System's own identity policy
# --------------------------------------------------------------------------- #
INHERITED = {"mode": "audit", "min_assurance": "key", "allow_user_keys": True,
             "allowed_issuers": None, "max_token_lifetime_s": 3600, "max_key_ttl_days": None,
             "network_findings_include_workload": False, "key_refused_network_classes": []}


def _policy_cp(stored=None, inherited=INHERITED):
    state = {"policy": stored}

    def put(body):
        state["policy"] = body["policy"]
        return {"group_id": "rg-demo", "policy": state["policy"]}

    return FakeCP({
        ("GET", "/v1/admin/resource-groups/rg-demo/identity-policy"): lambda _b: {
            "group_id": "rg-demo", "policy": state["policy"], "inherited_floor": dict(inherited),
            "eu_ai_act_risk_tier": "high"},
        ("PUT", "/v1/admin/resource-groups/rg-demo/identity-policy"): put,
    }), state


def test_the_demo_system_requires_proof_of_possession_enforced_from_its_first_call(monkeypatch):
    monkeypatch.setattr(setup, "DEMO_AUTH", "workload")
    cp, state = _policy_cp()
    _prov(cp).demo_identity_policy()
    assert state["policy"] == dict(INHERITED, mode="enforce", min_assurance="workload_pop",
                                   allow_user_keys=False)
    # Converged: a second run writes nothing.
    before = len(cp.writes())
    _prov(cp).demo_identity_policy()
    assert len(cp.writes()) == before


def test_a_stricter_inherited_floor_is_kept(monkeypatch):
    monkeypatch.setattr(setup, "DEMO_AUTH", "workload")
    inherited = dict(INHERITED, min_assurance="workload_pop", max_token_lifetime_s=600)
    cp, state = _policy_cp(inherited=inherited)
    _prov(cp).demo_identity_policy()
    assert state["policy"]["min_assurance"] == "workload_pop"
    assert state["policy"]["max_token_lifetime_s"] == 600


def test_the_api_key_walkthrough_clears_the_policy(monkeypatch):
    monkeypatch.setattr(setup, "DEMO_AUTH", "api_key")
    cp, state = _policy_cp(stored=dict(INHERITED, mode="enforce", min_assurance="workload",
                                       allow_user_keys=False))
    _prov(cp).demo_identity_policy()
    assert state["policy"] is None


# --------------------------------------------------------------------------- #
# verify.py
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("tier,stage,met", [
    ("high", "approved", False),
    ("high", "active", True),
    ("minimal", "active", True),
    ("minimal", "approved", False),
])
def test_verify_expects_the_stage_the_floor_allows(tier, stage, met):
    assert verify.stage_expected(tier, stage) is met


def test_the_policy_is_set_before_the_lifecycle_moves(monkeypatch):
    order = []
    names = [n for n in vars(setup.Provisioner) if n in (
        "login", "preflight", "models", "org_unit", "ai_systems", "bind_models", "mcp_servers", "skill",
        "agent_card", "identities_and_keys", "demo_identity_policy", "composition", "declared_outcomes",
        "tool_prices", "run_policies", "approvers", "governance", "consumption_setup", "assurance", "compliance", "contract_and_gate", "write_env",
        "print_next")]
    for name in names:
        monkeypatch.setattr(setup.Provisioner, name, lambda self, n=name: order.append(n))
    prov = _prov(FakeCP({}))
    prov.residency = False
    prov.run()
    assert order.index("identities_and_keys") < order.index("demo_identity_policy") \
        < order.index("contract_and_gate")
