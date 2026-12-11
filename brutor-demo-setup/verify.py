#!/usr/bin/env python3
"""verify.py: read back what the Brutor Demo System has produced.

Reads health, runs, assurance, contract, lifecycle gate, obligations, evidence,
transparency, oversight, pending approvals and the Annex IV documentation
export for the demo AI System, and checks the expectations in DESIGN.md
section 9 against the most recent runs. It also reads back the agents'
implementation identity: each identity's declared implementation
name, approved versions and require_release as setup.py declares them, the
demo system's empty intended_client_labels, and the latest release the
gateway observed per identity with its trust. And the declared outcomes:
each AI System's stored catalogue against its agent's
outcomes.json, and the dependency's expected_outcomes. And workload identity:
the demo's SPIRE as an identity provider with the audience `brutor` and the
trust bundle of its bundle endpoint (served `ok`), each agent identity's
subject the agent's SPIFFE ID and its credential binding. And the two
proof-of-possession scenes, run inside the agents' containers (probe.py,
mtls_probe.py through `docker compose exec`) and read back from the Control
Plane: calls at `workload_pop` in both AI Systems, the fraud screener's
certificate calls grouped by its SPIFFE ID, and no call of either agent
admitted below `workload_pop` since its binding was set. And run identity: the
Demo System's run continuity (`required_for_protected`, with its protected
actions), and the run-identity scene, run inside the agents' containers
(screening_agent.run_probe, then fraud_screener.run_probe with the screening
agent's handle on its standard input) and read back from the Control Plane: a
run opened with POST /v1/runs that spans a refresh of the agent's workload token
is one run (one root, both steps joined by handle, `credential_mixed` false); the
fraud screener presenting the screening agent's handle is refused 403
RUN_PRINCIPAL_MISMATCH; a protected action without a handle is refused 428
RUN_CONTEXT_REQUIRED. The handle passes from one probe to the other through a
pipe only: it is never printed, nor kept in the --json payloads. And the
delegation: the Fraud Screener's card names the fraud screener's agent identity
as its serving identity, and a full run's delegation to it is at depth 1 (the
screener's action entered by the A2A call, on a verified chain). And, on an Enterprise Edition
stack, runtime hooks: the demo system's mode and declared host tool, the
screening agent's grant for it and the two host-tool argument policies.

Usage:
    python verify.py                 full report, exit 1 if an expectation fails
    python verify.py --brief         one line per surface (used by demo.sh status)
    python verify.py --period-hours 72
    python verify.py --open-incident open a demo Art 73 serious incident linked
                                     to the latest run (never done automatically)
    python verify.py --json          print the raw payloads as one JSON document
    python verify.py --runtime-hooks ENTERPRISE EDITION ONLY: play the runtime
                                     hooks scene in the screening agent's container
                                     and check it (./demo.sh hooks-scene): a letter
                                     outside /letters/ refused with no file, a decline
                                     letter held, approved here as the administrator
                                     and then written, the run timeline with its host
                                     steps and the hold, the run's hook decisions
    python verify.py --no-probes     read back only; do not run the agents' probes
                                     (--brief never runs them: they make calls of
                                     their own, the run-identity scene a run)
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shlex
import subprocess
import re
import sys
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from setup import (  # noqa: E402  (shares the client and config with setup.py)
    AGENT_FORMS, CP_URL, DEMO_SYSTEM_NAME, FRAUD_DIST, FRAUD_IDENTITY, FRAUD_SPIFFE_ID,
    FRAUD_SYSTEM_NAME, GW_URL, SCREENING_DIST, SCREENING_IDENTITY, SCREENING_SPIFFE_ID,
    SPIRE_BUNDLE_ENDPOINT, SPIRE_OIDC_ISSUER, SPIRE_TRUST_DOMAIN, TENANT_ID, WORKLOAD_AUDIENCE, Client,
    APPLICATIONS_MCP_NAME, BUREAU_MCP_NAME, SKILL_NAME, SKILLS_SERVER_ID,
    AGENT_LEVEL, FRAUD_CAPABILITY, FRAUD_CARD_NAME, RUN_CONTINUITY, StepError, _stored_catalogue, expected_delegate_outcomes, find, implementation_declaration,
    level_rank, listing, admin_login, normalize_catalogue, outcome_catalogue,
    read_demo_env, server_row, APPROVER_USER,
    DECLARED_HOST_TOOLS, HOST_TOOL, HOST_TOOL_ACTION, HOST_TOOL_POLICIES, RUNTIME_HOOKS_MODES_KEPT,
    RUNTIME_HOOKS_PREFIX, TOOL_APPROVALS_PATH, policy_differs,
)
import scene_checks  # noqa: E402  (the governance scenes)

# (label, identity name, component distribution) per agent.
AGENT_RELEASES = (
    ("screening", SCREENING_IDENTITY, SCREENING_DIST),
    ("fraud", FRAUD_IDENTITY, FRAUD_DIST),
)

# A full run declares 3 steps (gather, assess, decide) and 3 turns (t1 and t2
# of the screening agent plus the fraud screener's own turn at depth 1, which
# declares no step) over 9 actions (10 when held for an underwriter: the note): llm 3, a2a 1,
# skill 1, tools 4 (DESIGN.md section 4).
EXPECT_STEPS = 3
EXPECT_TURNS = 3
EXPECT_ACTIONS = 9
EXPECT_LLM_CALLS = 3
GOOD_CHAIN = ("intact", "client_asserted")


def is_full_run(row: Dict[str, Any]) -> bool:
    """A row of the runs list that declared the three steps of a screening.
    The agent's housekeeping runs (tick poll, hand-off, approval follow-up)
    declare one."""
    return row.get("step_count") == EXPECT_STEPS


#: The steps a screening declares (screening_agent/graph.py, STEP_NAMES): what tells a full run
#: from a probe's run that happens to declare three steps of its own.
SCREENING_STEPS = frozenset({"gather", "assess", "decide"})
#: The calls of a screening's gather step (intake, identity, credit report, affordability):
#: what tells a full run from a consumption scene's run, which reuses the screening's nodes
#: (and so its three steps) but reads the application and delegates only.
SCREENING_GATHER_TOOLS = frozenset({"applications_get", "bureau_verify_identity", "bureau_get_report",
                                    "skills__run_script"})


def full_screening_runs(cp: Client, rows: Iterable[Dict[str, Any]]) -> Iterable[Dict[str, Any]]:
    """The rows of `rows` that are full screenings: three steps (`is_full_run`), those
    steps the screening's own, and every call of its gather step made, read from the
    run's trajectory."""
    for row in rows:
        if not is_full_run(row):
            continue
        _, trajectory = cp.get(f"/v1/admin/runs/{row['id']}/trajectory", tolerate=(404,))
        if not isinstance(trajectory, dict):
            continue
        steps = trajectory.get("steps")
        tools = {t for turn in trajectory.get("turns") or [] if isinstance(turn, dict)
                 for t in turn.get("tools") or [] if isinstance(t, str)}
        if isinstance(steps, list) and {s.get("step_id") for s in steps if isinstance(s, dict)} == SCREENING_STEPS \
                and SCREENING_GATHER_TOOLS <= tools:
            yield row


def run_counts_met(row: Dict[str, Any], detail: Dict[str, Any]) -> bool:
    """A full run's counts, from its row in the runs list and its detail:
    intact chain, three model calls, one skill call, one A2A call, three
    turns, nine actions (ten when held: the note). A count that was not
    answered is not met."""
    turns, actions = row.get("turn_count"), row.get("action_count")
    return (row.get("chain_integrity") in GOOD_CHAIN
            and (row.get("llm_call_count") or 0) >= EXPECT_LLM_CALLS
            and detail.get("skill_call_count") == 1
            and detail.get("a2a_call_count") == 1
            and turns is not None and turns >= EXPECT_TURNS
            and actions is not None and actions >= EXPECT_ACTIONS)


def stage_expected(risk_tier: Optional[str], stage: Optional[str]) -> bool:
    """Whether `stage` is the one setup moves an AI System to: `active`, the
    high-risk one too (its agent presents proof of possession, the level its
    floor requires there)."""
    return stage == "active"


def check_identity_policy(cp: Client, rep: "Report", label: str, gid: str) -> Optional[str]:
    """The AI System's effective identity policy requires, enforced, the level
    its agent presents (so a bearer token is refused, and no key is minted in
    it); returns its risk tier."""
    _, policy = cp.get(f"/v1/admin/resource-groups/{gid}/identity-policy", tolerate=(404,))
    rep.payloads[f"identity_policy.{label}"] = policy
    if not isinstance(policy, dict):
        rep.line(f"identity_policy.{label}", "not readable", False)
        return None
    eff = policy.get("effective") or {}
    level = eff.get("min_assurance")
    met = (eff.get("mode") == "enforce" and level in ("key", "bound_key", "workload", "workload_pop")
           and level_rank(level) >= level_rank(AGENT_LEVEL))
    rep.line(f"identity_policy.{label}",
             f"{level}, {eff.get('mode')}, personal keys {'allowed' if eff.get('allow_user_keys') else 'refused'}"
             f" (risk tier {policy.get('eu_ai_act_risk_tier')})", met)
    return policy.get("eu_ai_act_risk_tier")


def judge_contract_approval(contracts: Any) -> Tuple[Optional[bool], str]:
    """Separation of duty on the active contract: approved by a person other
    than the one who minted it (`self_approved` false, approver != minter).
    (None, text) when there is no active contract to judge."""
    rows = contracts.get("contracts") if isinstance(contracts, dict) else None
    active = next((c for c in rows or [] if isinstance(c, dict) and c.get("status") == "active"), None)
    if active is None:
        return None, "no active contract"
    minter, approver = active.get("created_by"), active.get("approved_by")
    text = f"v{active.get('version')} minted by {minter or '?'}, approved by {approver or '?'}"
    if active.get("self_approved"):
        return False, text + " (self-approved)"
    if not approver or approver == minter:
        return False, text + " (no second person)"
    if approver.lower() != APPROVER_USER.lower():
        return True, text + f" (four eyes; not {APPROVER_USER}: approved outside setup)"
    return True, text + " (four eyes)"


def check_contract_approval(cp: Client, rep: "Report", label: str, gid: Optional[str],
                            contracts: Any = None) -> None:
    if not gid:
        return
    if contracts is None:
        cp.step = f"contracts.{label}"
        _, contracts = cp.get(f"/v1/admin/ai-systems/{gid}/contracts", tolerate=(404,))
    good, text = judge_contract_approval(contracts)
    rep.line(f"contract.approval.{label}", text, bool(good))


def login() -> Client:
    cp = Client(CP_URL)
    admin_login(cp)
    return cp


def resolve_group(cp: Client, env: Dict[str, str], key: str, name: str) -> Optional[str]:
    if env.get(key):
        return env[key]
    _, resp = cp.get("/v1/admin/resource-groups")
    row = find(listing(resp, "groups"), name=name)
    return row["id"] if row else None


class Report:
    def __init__(self, brief: bool):
        self.brief = brief
        self.failures: List[str] = []
        self.payloads: Dict[str, Any] = {}

    def line(self, label: str, text: str, good: Optional[bool] = None) -> None:
        mark = "✓" if good else ("⚠" if good is None else "✗")
        print(f"{mark} {label}: {text}")
        if good is False:
            self.failures.append(f"{label}: {text}")

    def detail(self, text: str) -> None:
        if not self.brief:
            print(f"    {text}")


def health_summary(health: Dict[str, Any]) -> Tuple[str, str]:
    """(state, per-signal summary) of GET /v1/admin/ai-systems/{id}/health.

    The Control Plane answers `health_state` (learning, healthy, ...) with a
    `health_score` and `signal_levels` = {signal: {"score", "level"}}. A
    payload without a state says so; the line never prints `None`."""
    state = health.get("health_state") or "state not reported"
    score = health.get("health_score")
    status = f"{state}" + (f" score={score}" if score is not None else "")
    signals = health.get("signal_levels")
    signals = signals if isinstance(signals, dict) else {}

    def one(value: Any) -> str:
        score = value.get("score") if isinstance(value, dict) else None
        return "unmeasured" if score is None else f"{score}"

    summary = ", ".join(f"{k}={one(v)}" for k, v in signals.items())
    return status, summary


def check_agent_releases(cp: Client, rep: "Report", gid: str) -> None:
    """Agent release read-back. Declarations must be exactly what setup.py declares
    (✗ otherwise). The latest observed release is ⚠ while none has been seen
    (no run yet), ✓ when approved under the
    declared name, ✗ when it is unapproved or names other software."""
    cp.step = "client_labels"
    _, group = cp.get(f"/v1/admin/resource-groups/{gid}", tolerate=(404,))
    group = group if isinstance(group, dict) else {}
    labels = group.get("intended_client_labels")
    rep.line("client_labels", f"{DEMO_SYSTEM_NAME} intended_client_labels={labels} "
                              "(its own agent is judged on its release)", labels == [])

    cp.step = "agent_release"
    _, resp = cp.get("/v1/admin/agent-identities")
    agents = listing(resp, "agents")
    for label, name, dist in AGENT_RELEASES:
        want = implementation_declaration(dist)
        row = find(agents, name=name)
        if not row:
            rep.line(f"identity.{label}", f"{name} not found; run setup.py", False)
            continue
        aid = row["id"]
        _, detail = cp.get(f"/v1/admin/agent-identities/{aid}", tolerate=(404,))
        detail = detail if isinstance(detail, dict) else {}
        have = {k: detail.get(k) for k in want}
        rep.line(f"identity.{label}", f"{name} implementation={have['implementation_name']} "
                                      f"approved={have['approved_versions']} "
                                      f"require_release={have['require_release']}", have == want)
        if have != want:
            rep.detail(f"setup.py declares {want}")

        _, rel = cp.get(f"/v1/admin/agent-identities/{aid}/releases", tolerate=(404,))
        rel = rel if isinstance(rel, dict) else {}
        releases = listing(rel, "releases")
        current = next((r for r in releases if r.get("current")), releases[0] if releases else None)
        if current is None:
            rep.line(f"release.{label}", "none observed yet (no run yet)", None)
            continue
        approved = current.get("approved")
        name_ok = current.get("name_matches")
        good = None if approved is None else (approved is True and name_ok is not False)
        rep.line(f"release.{label}", f"{current.get('label')} trust={current.get('trust')} "
                                     f"approved={approved} runs={current.get('run_count')} "
                                     f"last_seen={current.get('last_seen_at')}", good)
        for r in releases[1:5]:
            rep.detail(f"earlier {r.get('label')} trust={r.get('trust')} approved={r.get('approved')} "
                       f"runs={r.get('run_count')} first_seen={r.get('first_seen_at')}")


def check_workload_identity(cp: Client, rep: "Report") -> None:
    """The IdP the gateway verifies the agents against, its trust bundle
    source and state, and each identity's subject and binding: ✗ when any is
    not what setup.py registers."""
    cp.step = "workload_idp"
    _, resp = cp.get("/v1/admin/idps")
    idp = find(listing(resp, "idps"), issuer=SPIRE_OIDC_ISSUER)
    if not idp:
        rep.line("workload_idp", f"no identity provider with issuer {SPIRE_OIDC_ISSUER}; run setup.py", False)
        return
    audiences = idp.get("workload_audiences") or []
    preset = (idp.get("workload_kind"), idp.get("spiffe_trust_domain"))
    good = (bool(idp.get("enabled")) and WORKLOAD_AUDIENCE in audiences and not idp.get("jwks_uri")
            and preset == ("spiffe", SPIRE_TRUST_DOMAIN))
    rep.line("workload_idp", f"{idp.get('name')} issuer={SPIRE_OIDC_ISSUER} enabled={idp.get('enabled')} "
                             f"preset={preset[0]} trust_domain={preset[1]} "
                             f"audiences={audiences} jwks_uri={idp.get('jwks_uri')}", good)
    check_trust_bundle(cp, rep, idp["id"])
    cp.step = "workload_subject"
    _, resp = cp.get("/v1/admin/agent-identities")
    agents = listing(resp, "agents")
    for label, name, spiffe_id in (("screening", SCREENING_IDENTITY, SCREENING_SPIFFE_ID),
                                   ("fraud", FRAUD_IDENTITY, FRAUD_SPIFFE_ID)):
        row = find(agents, name=name) or {}
        _, detail = cp.get(f"/v1/admin/agent-identities/{row['id']}", tolerate=(404,)) if row else (404, {})
        detail = detail if isinstance(detail, dict) else {}
        have = (detail.get("idp_server_id"), detail.get("idp_subject"))
        rep.line(f"workload.{label}", f"{name} subject={have[1]}", have == (idp.get("id"), spiffe_id))
        binding = detail.get("credential_binding")
        want = AGENT_FORMS[label]["binding"]
        rep.line(f"binding.{label}", f"{name} credential_binding={binding}", binding == want)


def check_trust_bundle(cp: Client, rep: "Report", idp_id: str) -> None:
    """The IdP's one source is the demo SPIRE Server's bundle endpoint
    (https_web), and the gateway serves it: state ok, verified under Web PKI
    (the installation CA), with X.509 and JWT authorities."""
    cp.step = "trust_bundle"
    _, resp = cp.get(f"/v1/admin/idps/{idp_id}/trust-bundle-sources", tolerate=(404,))
    sources = listing(resp, "items")
    source = find(sources, url=SPIRE_BUNDLE_ENDPOINT)
    rep.line("trust_bundle.source", f"{len(sources)} source(s); "
                                    + (f"{source.get('kind')} {SPIRE_BUNDLE_ENDPOINT}" if source
                                       else f"none at {SPIRE_BUNDLE_ENDPOINT}"),
             bool(source) and source.get("kind") == "https_web" and len(sources) == 1)
    status, st = cp.get(f"/v1/admin/idps/{idp_id}/trust-bundle-status", tolerate=(422, 503))
    rep.payloads["trust_bundle_status"] = st
    if status != 200 or not isinstance(st, dict):
        rep.line("trust_bundle.status", f"not readable (HTTP {status})", False)
        return
    mine = [x for x in st.get("sources") or [] if isinstance(x, dict) and (not source or x.get("id") == source.get("id"))]
    verified = {x.get("verified_with") for x in mine}
    good = (st.get("state") == "ok" and bool(st.get("authorities")) and bool(st.get("jwt_authorities"))
            and bool(mine) and all(x.get("state") == "ok" for x in mine) and verified == {"webpki"})
    rep.line("trust_bundle.status", f"state={st.get('state')} replica={st.get('replica_id')} "
                                    f"authorities={len(st.get('authorities') or [])} "
                                    f"jwt_authorities={len(st.get('jwt_authorities') or [])} "
                                    f"verified_with={sorted(v for v in verified if v)} grace_s={st.get('grace_s')}",
             good)


# --------------------------------------------------------------------------- #
# The proof-of-possession scenes
# --------------------------------------------------------------------------- #
COMPOSE_FILE = os.path.join(HERE, "docker-compose.yml")
PROBES = (
    # (label, compose service, module, compose profiles)
    ("dpop", "screening-agent", "screening_agent.probe", ("agent",)),
    ("mtls", "fraud-screener-agent", "fraud_screener.mtls_probe", ()),
)


def run_probe(service: str, module: str, profiles: Tuple[str, ...] = (), runner: Any = None,
              args: Tuple[str, ...] = (), stdin: Optional[str] = None) -> Tuple[Optional[Dict[str, Any]], str]:
    """Run a probe inside an agent's container (`docker compose exec`, its own
    Workload API and credentials) and parse its JSON. Returns (document, error).
    `stdin` is piped to the probe (never an argument: the process list shows those)."""
    import subprocess

    command = ["docker", "compose", "-f", COMPOSE_FILE]
    for profile in profiles:
        command += ["--profile", profile]
    command += ["exec", "-T", service, "python", "-m", module, "--json", *args]
    run = runner or (lambda cmd, data=None: subprocess.run(cmd, capture_output=True, text=True, timeout=180,
                                                           check=False, input=data))
    try:
        done = run(command) if stdin is None else run(command, stdin)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"could not run: {exc}"
    lines = [line for line in (done.stdout or "").splitlines() if line.strip().startswith("{")]
    if not lines:
        err = (done.stderr or "").strip().splitlines()
        return None, f"exit {done.returncode}: {err[-1] if err else 'no output'}"
    try:
        return json.loads(lines[-1]), ""
    except ValueError as exc:
        return None, f"unreadable output: {exc}"


def report_probe(rep: "Report", label: str, doc: Optional[Dict[str, Any]], error: str) -> None:
    if doc is None:
        rep.line(f"probe.{label}", f"not run: {error}", False)
        return
    rep.payloads[f"probe.{label}"] = doc
    checks = doc.get("checks") or []
    if not checks:
        rep.line(f"probe.{label}", "the probe judged nothing", False)
    for check in checks:
        rep.line(f"probe.{label}.{check.get('name')}", f"{check.get('observed')} (expected: {check.get('expected')})",
                 bool(check.get("met")))


def _since(value: Optional[str]) -> Optional[dt.datetime]:
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def admitted_below_since(items: List[Dict[str, Any]], agent_id: Optional[str],
                         since: Optional[dt.datetime]) -> List[str]:
    """The credentials of `agent_id` that made calls admitted below
    workload_pop since `since` (when its binding was set). A refused call is
    the probes' own (a JWT-SVID, the bound token without its proof) and never
    counts. An item is judged only where its timestamps decide: all of its
    calls after `since`, or none of them refused."""
    found = []
    for item in items:
        if item.get("agent_id") != agent_id:
            continue
        level = item.get("credential_assurance")
        if level == "workload_pop" or level not in ("key", "bound_key", "workload"):
            continue
        admitted = int(item.get("calls") or 0) - int(item.get("refused_calls") or 0)
        if admitted <= 0 or since is None:
            continue
        first, last = _since(item.get("first_seen")), _since(item.get("last_seen"))
        if (first and first >= since) or (last and last >= since and not item.get("refused_calls")):
            found.append(f"{item.get('credential_ref')} ({item.get('credential_kind')}, {level}, {admitted} admitted)")
    return found


def check_pop_scenes(cp: Client, rep: "Report", gid: str, fraud_gid: Optional[str], env: Dict[str, str],
                     probes: bool, runner: Any = None) -> None:
    """Both scenes. The probes (when run) judge the gateway's answers inside
    the agents' containers; the Control Plane then says what was recorded."""
    if probes:
        for label, service, module, profiles in PROBES:
            doc, error = run_probe(service, module, profiles, runner)
            report_probe(rep, label, doc, error)
    else:
        rep.line("probes", "not run (--brief or --no-probes): run python verify.py for the proof-of-possession probes",
                 None)

    cp.step = "identity.summary"
    agents = {label: (find(listing(cp.get("/v1/admin/agent-identities")[1], "agents"), name=name) or {}).get("id")
              for label, name in (("screening", SCREENING_IDENTITY), ("fraud", FRAUD_IDENTITY))}
    for label, system, sys_gid in (("screening", "demo", gid), ("fraud", "fraud", fraud_gid)):
        if not sys_gid:
            continue
        _, summary = cp.get(f"/v1/admin/ai-systems/{sys_gid}/identity/summary", params={"days": 1}, tolerate=(404,))
        rep.payloads[f"identity_summary.{system}"] = summary
        by_level = (summary or {}).get("calls_by_level") if isinstance(summary, dict) else None
        pop_calls = (by_level or {}).get("workload_pop") or 0
        rep.line(f"identity.{system}.workload_pop", f"{pop_calls} call(s) at workload_pop in 24 h "
                                                    f"(by level: {_brief(by_level)})", pop_calls > 0)
        _, creds = cp.get(f"/v1/admin/ai-systems/{sys_gid}/identity/credentials", params={"days": 1, "limit": 500},
                          tolerate=(404,))
        items = listing(creds, "items")
        rep.payloads[f"identity_credentials.{system}"] = creds
        since_key = f"{label.upper()}_BINDING_SINCE"
        since = _since(env.get(since_key))
        below = admitted_below_since(items, agents[label], since)
        if since is None:
            rep.line(f"identity.{system}.below_pop", f"{since_key} missing from .demo.env: run setup.py", False)
        else:
            rep.line(f"identity.{system}.below_pop",
                     f"no call of {label} admitted below workload_pop since its binding ({env.get(since_key)})"
                     if not below else f"admitted below workload_pop since {env.get(since_key)}: {', '.join(below)}",
                     not below)
        if label == "fraud":
            check_certificate_grouping(rep, items, agents["fraud"])


# --------------------------------------------------------------------------- #
# Run identity
# --------------------------------------------------------------------------- #
RUN_PROBES = (
    # (label, compose service, module, compose profiles)
    ("run_identity", "screening-agent", "screening_agent.run_probe", ("agent",)),
    ("stolen_handle", "fraud-screener-agent", "fraud_screener.run_probe", ()),
)
# The probe's run: opened, two steps by handle across the token refresh, ended.
RUN_PROBE_STEPS = 2
RUN_PROBE_STATE = "cancelled"


def judge_probe_run(detail: Any, root: str) -> Tuple[bool, str]:
    """The probe's run as the Control Plane reads it back: one run (the root
    the opening named), both steps joined by handle and nothing else, one
    principal across the refresh, ended as the probe ended it."""
    if not isinstance(detail, dict):
        return False, f"run {root} not readable"
    counts = detail.get("continuity") if isinstance(detail.get("continuity"), dict) else {}
    want = {"handle": RUN_PROBE_STEPS, "chain": 0, "asserted": 0, "minted": 0}
    got = {k: int(counts.get(k) or 0) for k in want}
    mixed = detail.get("credential_mixed")
    state = detail.get("terminal_state")
    met = got == want and mixed is False and state == RUN_PROBE_STATE
    refs = detail.get("credential_refs") or []
    return met, (f"run {root}: steps by continuity {got}, credential_mixed={mixed} "
                 f"({len(refs)} credential reference(s)), state={state}")


def check_run_identity(cp: Client, rep: "Report", gid: str, probes: bool, runner: Any = None,
                       wait_seconds: float = 30.0, sleep: Any = None) -> None:
    """The Demo System's run continuity, and the run-identity scene: the
    screening agent's run across a token refresh, the fraud screener with that
    run's handle, a protected action without one; then the run read back."""
    import time

    cp.step = "run_continuity"
    _, cont = cp.get(f"/v1/admin/ai-systems/{gid}/run-continuity", tolerate=(404,))
    rep.payloads["run_continuity"] = cont
    if isinstance(cont, dict):
        protected = [a.get("action") for a in cont.get("protected_actions") or [] if isinstance(a, dict)]
        source = cont.get("effective_source") if isinstance(cont.get("effective_source"), dict) else {}
        rep.line("run_continuity", f"declared {cont.get('run_continuity')}, enforced {cont.get('effective')} "
                                   f"({source.get('kind')}); protected: {', '.join(protected) or 'none'}",
                 cont.get("run_continuity") == RUN_CONTINUITY
                 and cont.get("effective") in ("required_for_protected", "required") and bool(protected))
    else:
        rep.line("run_continuity", "not readable", False)

    if not probes:
        rep.line("run_identity", "not run (--brief or --no-probes): run python verify.py for the run-identity scene",
                 None)
        return
    (label, service, module, profiles), (stolen_label, stolen_service, stolen_module, stolen_profiles) = RUN_PROBES
    doc, error = run_probe(service, module, profiles, runner, args=("--emit-handle",))
    handle = doc.pop("handle", None) if isinstance(doc, dict) else None  # never printed, never in the payloads
    report_probe(rep, label, doc, error)
    if handle:
        stolen, stolen_error = run_probe(stolen_service, stolen_module, stolen_profiles, runner, stdin=handle + "\n")
        report_probe(rep, stolen_label, stolen, stolen_error)
    else:
        rep.line(f"probe.{stolen_label}", "not run: the screening agent's run holds no handle to present", False)
    handle = None

    root = doc.get("root") if isinstance(doc, dict) else None
    if not root:
        rep.line("run_identity.run", "not judged: the probe opened no run", False)
        return
    cp.step = "run_identity.run"
    pause = sleep or time.sleep
    deadline = time.monotonic() + wait_seconds
    met, observed, detail = False, f"run {root} not finalized", None
    while True:
        status, detail = cp.get(f"/v1/admin/runs/{root}", tolerate=(404,))
        if status < 400:
            met, observed = judge_probe_run(detail, root)
            if met:
                break
        if time.monotonic() >= deadline:
            break
        pause(2.0)
    rep.payloads["run_identity.run"] = detail
    rep.line("run_identity.run", observed + ("" if met else " (expected: one run, 2 steps by handle, one principal, "
                                                            f"state {RUN_PROBE_STATE})"), met)


# --------------------------------------------------------------------------- #
# The delegation to the fraud screener
# --------------------------------------------------------------------------- #
def check_card_serving(cp: Client, rep: "Report") -> None:
    """The Fraud Screener's card names the fraud screener's agent identity
    (`serving_agent_id`): without it, a delegation under a depth limit is
    refused 403 DELEGATION_TARGET_UNBOUND."""
    cp.step = "agent_card.serving"
    cards = listing(cp.get("/v1/admin/agent-cards")[1], "cards")
    card = find(cards, name=FRAUD_CARD_NAME)
    agent = find(listing(cp.get("/v1/admin/agent-identities")[1], "agents"), name=FRAUD_IDENTITY)
    if not card:
        rep.line("agent_card.serving", f"{FRAUD_CARD_NAME} not found; run setup.py", False)
        return
    _, detail = cp.get(f"/v1/admin/agent-cards/{card['id']}", tolerate=(404,))
    served = (detail if isinstance(detail, dict) else card).get("serving_agent_id")
    want = (agent or {}).get("id")
    rep.line("agent_card.serving", f"{FRAUD_CARD_NAME} served by {served or 'no agent identity'}"
                                   + ("" if served == want else f" (expected {FRAUD_IDENTITY}, {want})"),
             bool(want) and served == want)


def judge_delegation(row: Dict[str, Any], detail: Dict[str, Any]) -> Tuple[bool, str]:
    """A full run's delegation to the fraud screener: the A2A call at the top
    level, the screener's own action(s) entered by it at depth 1 on a verified
    chain, and the run's deepest delegation 1."""
    actions = [a for a in detail.get("actions") or [] if isinstance(a, dict)]
    a2a = [a for a in actions if a.get("target_kind") == "a2a" and not a.get("entered_by")]
    numbers = {a.get("number") for a in a2a}
    inside = [a for a in actions if a.get("entered_by") in numbers and a.get("entered_by")]
    depths = sorted({a.get("delegation_depth") for a in inside}, key=str)
    chains = sorted({a.get("trace_continuity") for a in inside}, key=str)
    deepest = row.get("max_delegation_depth")
    met = (len(a2a) == 1 and bool(inside) and depths == [1] and chains == ["verified"] and deepest == 1)
    return met, (f"{len(a2a)} A2A call(s), {len(inside)} action(s) of the screener inside at depth "
                 f"{', '.join(map(str, depths)) or '-'} ({', '.join(map(str, chains)) or '-'}), "
                 f"deepest delegation {deepest}")


def check_certificate_grouping(rep: "Report", items: List[Dict[str, Any]], agent_id: Optional[str]) -> None:
    """The fraud screener's certificate calls: one credential per SPIFFE ID
    (`x509:<SPIFFE ID>`), at workload_pop, with the number of certificates
    (SPIRE rotates the X.509-SVID hourly, so there may be several)."""
    certs = [i for i in items if i.get("credential_kind") == "x509_svid"]
    mine = [i for i in certs if i.get("agent_id") == agent_id]
    want_ref = f"x509:{FRAUD_SPIFFE_ID}"
    refs = sorted({i.get("credential_ref") for i in mine})
    good = (refs == [want_ref] and all(i.get("credential_assurance") == "workload_pop" for i in mine)
            and all((i.get("certificate_count") or 0) >= 1 for i in mine)
            and all(str(i.get("credential_ref")).startswith(f"x509:spiffe://{SPIRE_TRUST_DOMAIN}/") for i in certs))
    rep.line("identity.fraud.x509", ", ".join(f"{i.get('credential_ref')} {i.get('credential_assurance')} "
                                              f"calls={i.get('calls')} certificates={i.get('certificate_count')}"
                                              for i in mine) or f"no x509_svid call of {FRAUD_IDENTITY} in 24 h",
             good)


def check_mcp_grants(cp: Client, rep: "Report", gid: str) -> None:
    """MCP servers are denied by default: the demo system reaches only the
    servers bound to it. ✗ when the applications, the credit bureau or the
    Agent Skills server is not among its enabled server configurations."""
    cp.step = "mcp_grants"
    status, resp = cp.get(f"/v1/admin/resource-groups/{gid}/effective-server-configs", tolerate=(404,))
    configs = (resp or {}).get("effective_configs") if isinstance(resp, dict) else None
    if status == 404 or not isinstance(configs, list):
        rep.line("mcp_grants", f"not readable (HTTP {status})", False)
        return
    granted = {}
    for c in configs:
        server = c.get("mcp_server") or {}
        if c.get("enabled"):
            granted[server.get("id")] = server.get("name")
    want = {"applications": lambda: APPLICATIONS_MCP_NAME in granted.values(),
            "bureau": lambda: BUREAU_MCP_NAME in granted.values(),
            "skills": lambda: SKILLS_SERVER_ID in granted}
    missing = [label for label, held in want.items() if not held()]
    rep.line("mcp_grants", f"{len(granted)} MCP server(s) granted to the demo system"
                           + (f"; missing {missing}, re-run setup.py" if missing else ""), not missing)


def check_skill_published(cp: Client, rep: "Report", env: Dict[str, str]) -> None:
    """The affordability skill is really published, read back from the Control Plane:
    status `published`, its content hash the one setup.py recorded for the files it
    uploaded (SKILL_CONTENT_HASH in .demo.env), and no diagnostic in its conformance
    report. setup.py tolerates 409 on a re-run, so its success alone proves none of it."""
    cp.step = "skill"
    sid = env.get("SKILL_ID")
    if not sid:
        _, listed = cp.get("/v1/admin/agent-skills", tolerate=(404,))
        sid = (find(listing(listed, "skills"), name=SKILL_NAME) or {}).get("id")
    if not sid:
        rep.line("skill", f"{SKILL_NAME} not found; run setup.py", False)
        return
    status, resp = cp.get(f"/v1/admin/agent-skills/{sid}", tolerate=(404,))
    skill = resp.get("skill") if isinstance(resp, dict) and isinstance(resp.get("skill"), dict) else None
    if status == 404 or skill is None:
        rep.line("skill", f"{SKILL_NAME} ({sid}) not readable (HTTP {status}); run setup.py", False)
        return
    state = skill.get("status")
    rep.line("skill.status", f"{SKILL_NAME} {skill.get('version')} status={state}", state == "published")
    want, have = env.get("SKILL_CONTENT_HASH"), skill.get("content_hash")
    if not want:
        rep.line("skill.content_hash", "setup.py recorded no content hash (SKILL_CONTENT_HASH); run setup.py", False)
    else:
        rep.line("skill.content_hash", f"content hash {str(have)[:16]}..." if have == want else
                 f"content hash {str(have)[:16]}... is not the one setup.py uploaded ({want[:16]}...)", have == want)
    status, report = cp.get(f"/v1/admin/agent-skills/{sid}/conformance", tolerate=(404, 422))
    if status >= 400 or not isinstance(report, dict) or not isinstance(report.get("conforms"), bool):
        rep.line("skill.conformance", f"conformance report not readable (HTTP {status})", False)
        return
    rules = ", ".join(f"{d.get('rule')}: {d.get('message')}" for d in report.get("diagnostics") or [] if isinstance(d, dict))
    rep.line("skill.conformance", "conforms" if report["conforms"] else f"does not conform ({rules or 'no diagnostic given'})",
             report["conforms"] is True)


def check_declared_outcomes(cp: Client, rep: "Report", gid: str, fraud_gid: Optional[str]) -> None:
    """Declared outcomes read-back: the stored catalogues are the agents' outcomes.json
    files, and the demo system's dependency on the fraud screener expects
    exactly the screener's three verdicts."""
    cp.step = "outcomes"
    for label, sys_gid, dist in (("demo", gid, SCREENING_DIST), ("fraud", fraud_gid, FRAUD_DIST)):
        if not sys_gid:
            rep.line(f"outcomes.{label}", "AI System not found; run setup.py", False)
            continue
        status, resp = cp.get(f"/v1/admin/ai-systems/{sys_gid}/outcomes", tolerate=(404,))
        if status == 404:
            rep.line(f"outcomes.{label}", "not readable (HTTP 404)", False)
            continue
        have = normalize_catalogue(_stored_catalogue(resp))
        same = have == normalize_catalogue(outcome_catalogue(dist))
        rep.line(f"outcomes.{label}", f"{len(have)} outcome(s) declared"
                                      + ("" if same else f"; differs from {dist}'s outcomes.json, re-run setup.py"), same)
    _, deps = cp.get(f"/v1/admin/ai-systems/{gid}/dependencies", tolerate=(404,))
    edge = find(listing(deps, "dependencies"), depends_on_system_id=fraud_gid) if fraud_gid else None
    want = expected_delegate_outcomes(SCREENING_DIST, FRAUD_DIST)
    have_expected = sorted((edge or {}).get("expected_outcomes") or [])
    rep.line("outcomes.dependency", f"expected_outcomes={have_expected}", bool(edge) and have_expected == want)


# --------------------------------------------------------------------------- #
# Runtime hooks (Enterprise Edition)
# --------------------------------------------------------------------------- #
#: The scene runs in the screening agent's container: its workload identity
#: (the JWT-SVID SPIRE issues there) is the principal the host-tool grant names.
SCENE_COMMAND_ENV = "RUNTIME_HOOKS_SCENE_COMMAND"
DEFAULT_SCENE_COMMAND = "docker exec -i brutor-demo-screening-agent python -m screening_agent.letters scene"
SCENE_TIMEOUT_SECONDS = 600
SCENE_APPROVAL_NOTE = "Approved by verify.py --runtime-hooks (Brutor Demo System runtime hooks scene)"


def runtime_hooks_served(cp: Client) -> bool:
    """True on an Enterprise Edition Control Plane (the runtime hooks routes answer)."""
    cp.step = "runtime_hooks"
    status, _ = cp.get(f"{RUNTIME_HOOKS_PREFIX}/argument-policies", tolerate=range(400, 600))
    return status == 200


def check_runtime_hooks(cp: Client, rep: "Report", gid: str, env: Dict[str, str]) -> None:
    """Read back what setup.py step 11e declares: ✗ when any of it is missing or differs."""
    cp.step = "runtime_hooks"
    _, settings = cp.get(f"{RUNTIME_HOOKS_PREFIX}/ai-systems/{gid}", tolerate=(404,))
    settings = settings if isinstance(settings, dict) else {}
    mode = settings.get("mode")
    tools = sorted(settings.get("declared_host_tools") or [], key=lambda t: str(t.get("name")))
    rep.line("runtime_hooks", f"mode={mode} host tools={[t.get('name') for t in tools]}",
             mode in RUNTIME_HOOKS_MODES_KEPT and tools == DECLARED_HOST_TOOLS)
    rep.payloads["runtime_hooks"] = settings

    _, agents = cp.get("/v1/admin/agent-identities")
    aid = (find(listing(agents, "agents"), name=SCREENING_IDENTITY) or {}).get("id")
    grants: List[dict] = []
    if aid:
        _, resp = cp.get(f"{RUNTIME_HOOKS_PREFIX}/agents/{aid}/grants", tolerate=(404,))
        grants = listing(resp, "grants")
    granted = find(grants, action_type=HOST_TOOL_ACTION, target=HOST_TOOL, effect="allow")
    rep.line("runtime_hooks.grant", f"{SCREENING_IDENTITY} {HOST_TOOL_ACTION} {HOST_TOOL}: "
                                    f"{'granted' if granted else 'not granted; run setup.py'}", bool(granted))

    _, rows = cp.get(f"{RUNTIME_HOOKS_PREFIX}/argument-policies")
    rows = rows if isinstance(rows, list) else listing(rows, "policies")
    for policy in HOST_TOOL_POLICIES:
        stored = find(rows, name=policy["name"])
        state = ("missing" if stored is None else
                 "differs from setup.py" if policy_differs(stored, policy, gid) else "as declared")
        rep.line("runtime_hooks.policy", f"{policy['name']}: {state}", state == "as declared")


class SceneProcess:
    """The scene's process: its stdout as lines, and its exit status."""

    def __init__(self, argv: List[str]):
        self.proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def lines(self) -> Iterable[str]:
        assert self.proc.stdout is not None
        yield from self.proc.stdout

    def wait(self, timeout: float) -> Tuple[int, str]:
        try:
            _, err = self.proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            _, err = self.proc.communicate()
        return self.proc.returncode, err or ""


def scene_command(environ: Optional[Dict[str, str]] = None) -> List[str]:
    environ = os.environ if environ is None else environ
    return shlex.split(environ.get(SCENE_COMMAND_ENV) or DEFAULT_SCENE_COMMAND)


def play_scene(cp: Client, rep: "Report", spawn: Callable[[List[str]], Any],
               command: List[str], timeout: float = SCENE_TIMEOUT_SECONDS) -> Optional[Dict[str, Any]]:
    """Run the scene, approve its hold as the administrator, return its result
    (the `done` line), or None after reporting why there is none."""
    cp.step = "runtime_hooks.scene"
    started = time.monotonic()
    proc = spawn(command)
    done: Optional[Dict[str, Any]] = None
    approved: List[str] = []
    for line in proc.lines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        if event.get("event") == "held" and isinstance(event.get("approval_id"), str):
            approval_id = event["approval_id"]
            status, resp = cp.post(f"{TOOL_APPROVALS_PATH}/{approval_id}/approve", {"note": SCENE_APPROVAL_NOTE},
                                   tolerate=range(400, 500))
            rep.line("hooks.hold", f"decline letter held as approval {approval_id}; approved as the administrator "
                                   f"(HTTP {status})", status < 400)
            if status < 400:
                approved.append(approval_id)
            else:
                rep.detail(json.dumps(resp, default=str)[:300])
        elif event.get("event") == "done":
            done = event
        elif event.get("event") == "error":
            rep.line("hooks.scene", f"the scene stopped: {event.get('error')}", False)
        if time.monotonic() - started > timeout:
            break
    code, err = proc.wait(max(1.0, timeout - (time.monotonic() - started)))
    if done is None:
        tail = err.strip().splitlines()[-1:] if err else []
        rep.line("hooks.scene", f"no result from {' '.join(command[:3])} ... (exit {code})"
                                + (f": {tail[0][:200]}" if tail else ""), False)
        return None
    done["approved"] = approved
    return done


def check_scene(cp: Client, rep: "Report", done: Dict[str, Any]) -> None:
    """The scene's four expectations: the outside write refused with no file,
    the decline letter held then written, the run timeline's host steps and
    hold, and the run's hook decisions at both points."""
    steps = {s.get("label"): s for s in done.get("steps") or [] if isinstance(s, dict)}
    outside, decline = steps.get("outside_letters") or {}, steps.get("decline_letter") or {}
    rep.line("hooks.outside_letters",
             f"{outside.get('path')}: {outside.get('decision')} {outside.get('reason') or ''}".rstrip()
             + f", file {'written' if outside.get('file_exists') else 'not written'}",
             outside.get("decision") == "deny" and outside.get("reason") == "argument_policy_denied"
             and outside.get("file_exists") is False)
    rep.line("hooks.decline_letter",
             f"{decline.get('path')}: held, approved ({', '.join(done.get('approved') or []) or 'no approval'}), "
             f"{decline.get('decision')}, file {'written' if decline.get('file_exists') else 'not written'}",
             bool(done.get("approved")) and decline.get("decision") == "allow" and decline.get("file_exists") is True)

    run = done.get("run")
    if not isinstance(run, str) or not run:
        rep.line("hooks.run", "the scene named no run", False)
        return
    cp.step = "runtime_hooks.run"
    _, detail = cp.get(f"/v1/admin/runs/{run}", tolerate=(404,))
    detail = detail if isinstance(detail, dict) else {}
    rep.payloads["hooks_run"] = detail
    host = [a for a in detail.get("actions") or [] if a.get("proxy_type") == "host" and a.get("capability") == HOST_TOOL]
    outcomes = sorted({str(a.get("outcome")) for a in host})
    rep.line("hooks.run", f"{run} source={detail.get('source')} host steps={len(host)} outcomes={outcomes}",
             detail.get("source") == "hooks" and {"blocked", "held", "answered"} <= set(outcomes))

    _, decisions = cp.get(f"{RUNTIME_HOOKS_PREFIX}/runs/{run}/decisions", tolerate=(404,))
    rows = listing(decisions, "decisions")
    rep.payloads["hooks_decisions"] = decisions
    pre = [r for r in rows if r.get("point") == "pre_tool_call"]
    post = [r for r in rows if r.get("point") == "post_tool_call"]
    reasons = sorted({str(r.get("reason")) for r in pre if r.get("reason")})
    rep.line("hooks.decisions", f"{len(rows)} decision(s): pre_tool_call {len(pre)} ({', '.join(reasons)}), "
                                f"post_tool_call {len(post)}",
             any(r.get("decision") == "deny" and r.get("reason") == "argument_policy_denied" for r in pre)
             and len(pre) >= 2 and any(r.get("action") == f"host:{HOST_TOOL}" for r in post))
    for r in rows:
        rep.detail(f"{r.get('sequence')} {r.get('point')} {r.get('decision')} {r.get('reason') or ''} "
                   f"{r.get('action') or ''}")
BASIS_PROBE = ("screening-agent", "screening_agent.basis_probe", ("agent",))
APPLICATION_IN_RUN_ID = re.compile(r"bds-(APP-[A-Za-z0-9._~-]+?)-[0-9A-Z]{26}\b")
# A sealed record id: `rid1:<key version>:<64 hex>`, the key version the gateway's
# keyring sealed it under (a fresh installation's `boot-<11 hex>`, `kr-<12 hex>` after
# a rotation): 3 to 16 of a-z, 0-9 and -, starting with a letter.
RID_FORM = re.compile(r"^rid1:[a-z][a-z0-9-]{2,15}:[0-9a-f]{64}$")


def _find_application(*docs: Any) -> Optional[str]:
    """The application id a screening run was for, when the run's documents carry
    the agent's run id `bds-<application>-<ulid>` (a run the agent asserted)."""
    for doc in docs:
        match = APPLICATION_IN_RUN_ID.search(json.dumps(doc, default=str))
        if match:
            return match.group(1)
    return None


def _application_read_by(cp: "Client", detail: Dict[str, Any]) -> Optional[str]:
    """The application a run read, from the gateway's own record of its calls: the
    arguments of the run's `applications_get` (its proxy log, by the action's
    correlation id). A run the agent opened with POST /v1/runs carries no agent run
    id at the Control Plane, and the clear basis is what is being checked, so the
    application comes from what the run itself asked for. None when the record is
    gone (retention) or names more than one application."""
    found = set()
    for action in detail.get("actions") or []:
        if not isinstance(action, dict) or action.get("capability") != "applications_get":
            continue
        correlation = action.get("correlation_id")
        if not correlation:
            continue
        _, thread = cp.get(f"/v1/admin/proxy-logs/thread/{correlation}", tolerate=(404,))
        for row in (thread.get("logs") if isinstance(thread, dict) else None) or []:
            request = row.get("request") if isinstance(row, dict) else None
            if row.get("id") != action.get("id") or not isinstance(request, dict) \
                    or request.get("body_state") != "available":
                continue
            try:
                body = json.loads(request.get("body_preview") or "")
            except ValueError:
                continue
            params = body.get("params") if isinstance(body, dict) else None
            if isinstance(params, dict) and params.get("name") == "applications_get":
                app = (params.get("arguments") or {}).get("application_id")
                if isinstance(app, str) and app:
                    found.add(app)
    return found.pop() if len(found) == 1 else None


def check_outcome_basis(cp: "Client", rep: "Report", gid: str, fraud_gid: Optional[str], probes: bool = False,
                        runner: Any = None, runs_limit: int = 50, period_hours: int = 24) -> None:
    """The outcome basis (outcome basis, Phase A): for the latest full screening run, the fraud
    screener's served call was judged basis `ok` against a sealed record of kind `application`
    at the run's version (its id only as `rid1:<key version>:<hmac>`), the screening run's outbound
    action names `application:<id>@<n>` in the clear basis, and no sealed form holds the
    application id. With probes, a delegation whose signature is tampered is non-conforming."""
    cp.step = "basis"
    if not fraud_gid:
        rep.line("basis", "fraud screener AI System not found; run setup.py", False)
        return
    _, runs = cp.get(f"/v1/admin/ai-systems/{gid}/runs", params={"period_hours": period_hours, "limit": runs_limit},
                     tolerate=(404,))
    full = next(iter(full_screening_runs(cp, listing(runs, "runs"))), None)
    if full is None:
        rep.line("basis", "no full screening run yet: run the agent, then verify.py", None)
    else:
        _, detail = cp.get(f"/v1/admin/runs/{full['id']}", tolerate=(404,))
        detail = detail if isinstance(detail, dict) else {}
        app_id = _find_application(full, detail) or _application_read_by(cp, detail)
        _, served = cp.get(f"/v1/admin/ai-systems/{fraud_gid}/served-calls", params={"limit": 200}, tolerate=(404,))
        run_keys = {full.get("id"), full.get("run_id"), detail.get("run_id")} - {None}
        call = next((c for c in listing(served, "calls", "served_calls")
                     if run_keys & {c.get("run_id"), c.get("root_task_id")}), None)
        if call is None:
            rep.line("basis.served", "the fraud screener's served call for the latest run was not found", False)
        else:
            sealed = call.get("outcome_basis") if isinstance(call.get("outcome_basis"), dict) else {}
            records = sealed.get("records") or []
            record = records[0] if records and isinstance(records[0], dict) else {}
            conformance = call.get("outcome_basis_conformance")
            rep.line("basis.served", f"conformance={conformance}", conformance == "ok")
            sealed_ok = (record.get("kind") == "application" and bool(re.fullmatch(r"[0-9]+", str(record.get("version", ""))))
                         and bool(RID_FORM.match(str(record.get("id_hmac", "")))))
            rep.line("basis.record", f"sealed record kind={record.get('kind')} version={record.get('version')} "
                                     f"id_hmac={'rid1 form' if sealed_ok else 'not in rid1:<key version>: form'}", sealed_ok)
            signature = (sealed.get("basis_signature") or {}).get("verdict")
            rep.line("basis.signature", f"basis_signature={signature}"
                                        + (f" kid={sealed['basis_signature'].get('kid')}" if signature == "verified" else ""),
                     signature == "verified")
            effective = sealed.get("expires_effective")
            rep.line("basis.expires", f"effective expiry {effective}", bool(effective))
            leaked = bool(app_id) and app_id in json.dumps([call, sealed], default=str)
            rep.line("basis.no_clear_id", "the served call and its sealed basis hold no application id"
                     if not leaked else "the application id appears in a sealed basis", not leaked and bool(app_id))
            version = record.get("version")
            outbound = [a for a in detail.get("actions") or []
                        if isinstance(a, dict) and a.get("target_kind") == "a2a" and not a.get("entered_by")]
            clear = [(a.get("outcome_basis_clear") or {}).get("records") or [] for a in outbound]
            want = {"kind": "application", "id": app_id, "version": str(version)}
            named = any(want in [{k: r.get(k) for k in ("kind", "id", "version")} for r in recs if isinstance(r, dict)]
                        for recs in clear)
            rep.line("basis.outbound", f"the run's outbound action names application:{app_id}@{version}"
                     if named else "the run's outbound action does not name the run's application and version",
                     named and bool(app_id))
    if probes:
        doc, error = run_probe(*BASIS_PROBE[:1], BASIS_PROBE[1], BASIS_PROBE[2], runner)
        report_probe(rep, "basis", doc, error)
    else:
        rep.line("basis.probe", "not run (--brief or --no-probes): the tampered-signature scene is in the probe", None)


PRICE_PROBE = ("screening-agent", "screening_agent.price_probe", ("agent",))


#: The largest page of runs the Control Plane serves (GET .../runs, limit le=500): the cost
#: ledger is read in one page, a day of screenings and verify.py's own runs included.
RUNS_PAGE_MAX = 500


def check_tool_prices(cp: Client, rep: "Report", gid: str, bureau_id: Optional[str], card_id: Optional[str],
                      runs_limit: int = RUNS_PAGE_MAX, period_hours: int = 24, probes: bool = False,
                      runner: Any = None) -> None:
    """The cost scene: the declared EUR prices read back (rate, bureau table and its
    resolve preview, fraud task table), a run's cost as model tokens plus those
    prices, Mission Control's breakdown against the run ledger, the FOCUS export,
    and with probes the prices `tools/list` advertises and the run ceiling that
    stops a run when tool costs push it over (429, recorded as run_cap_reached)."""
    import tool_prices as tp

    cp.step = "prices"
    _, rates = cp.get("/v1/admin/currency-rates", tolerate=(404,))
    rate = tp.rate_in_effect(rates)
    rep.line("prices.rate", f"1 {tp.CURRENCY} = {rate} USD" if rate is not None else f"no {tp.CURRENCY} rate: run setup.py",
             tp.rate_is_declared(rates))
    live = tp.effective_rate(rates)
    if bureau_id:
        _, server = cp.get(f"/v1/admin/mcp-servers/{bureau_id}", tolerate=(404,))
        good, text = tp.judge_mcp_table(server_row(server).get("tool_pricing"))
        rep.line("prices.bureau", text, good)
        for tool in tp.BUREAU_TOOL_PRICES:
            _, answer = cp.post(f"/v1/admin/mcp-servers/{bureau_id}/tool-pricing/resolve",
                                {"kind": "tool", "item": tool}, tolerate=(400, 404, 422))
            good, text = tp.judge_resolve(answer, tool)
            rep.line(f"prices.resolve.{tool}", text, good)
    else:
        rep.line("prices.bureau", f"{BUREAU_MCP_NAME} not found; run setup.py", False)
    if card_id:
        _, card = cp.get(f"/v1/admin/agent-cards/{card_id}", tolerate=(404,))
        good, text = tp.judge_task_table(card.get("task_pricing") if isinstance(card, dict) else None, FRAUD_CAPABILITY)
        rep.line("prices.fraud", text, good)
    else:
        rep.line("prices.fraud", f"{FRAUD_CARD_NAME} not found; run setup.py", False)

    cp.step = "prices.runs"
    _, runs = cp.get(f"/v1/admin/ai-systems/{gid}/runs", params={"period_hours": period_hours, "limit": runs_limit},
                     tolerate=(404,))
    rows = listing(runs, "runs")
    priced = None
    for r in full_screening_runs(cp, rows):
        _, detail = cp.get(f"/v1/admin/runs/{r['id']}", tolerate=(404,))
        if isinstance(detail, dict) and (detail.get("tool_cost_usd") or 0) > 0:
            priced = (r, detail)
            break
    if priced:
        good, text = tp.judge_run_cost(priced[1])
        rep.line("prices.run_cost", f"{priced[0]['id']}: {text}", good)
    else:
        rep.line("prices.run_cost", f"no full run with tool cost in {period_hours}h: run the screening agent "
                                    "(docker compose --profile agent up) and verify again", None)

    cp.step = "prices.breakdown"
    _, breakdown = cp.get("/v1/admin/metrics/cost/breakdown",
                          params={"period_hours": period_hours, "plane": "governed", "group_id": gid}, tolerate=(404,))
    rep.payloads["cost_breakdown"] = breakdown
    if len(rows) >= runs_limit:
        rep.line("prices.breakdown", f"not compared: more than {runs_limit} runs in {period_hours}h "
                                     "(narrow it with --period-hours)", None)
    else:
        # A run's cost covers its delegates' segments; each delegate's are in its served calls.
        run_ids = {r.get("id") for r in rows if isinstance(r, dict)} - {None}
        delegates = sorted({d for r in rows if isinstance(r, dict) for d in r.get("via_system_ids") or []} - {gid})
        served, complete = [], True
        for delegate in delegates:
            _, page = cp.get(f"/v1/admin/ai-systems/{delegate}/served-calls",
                             params={"period_hours": period_hours, "limit": 500}, tolerate=(404,))
            calls = listing(page, "calls", "served_calls")
            total = page.get("total") if isinstance(page, dict) else None
            if isinstance(total, int) and total > len(calls):
                complete = False
            served.extend(calls)
        if not complete:
            rep.line("prices.breakdown", f"not compared: a delegate served more calls in {period_hours}h than one "
                                         "page holds (narrow it with --period-hours)", None)
        else:
            good, text = tp.judge_breakdown(breakdown, rows, tp.delegated_sums(served, run_ids))
            rep.line("prices.breakdown", text, good)

    cp.step = "prices.focus"
    _, focus = cp.get("/v1/admin/metrics/cost/export/focus",
                      params={"period_hours": period_hours, "plane": "governed", "group_id": gid}, tolerate=(404,))
    good, text = tp.judge_focus(focus, live)
    rep.line("prices.focus", text, good if isinstance(focus, str) and focus.strip() else None)

    if not probes:
        rep.line("prices.advertised", "not run (--brief or --no-probes): run python verify.py for the cost scene's probes", None)
        return
    from setup import ENVELOPE
    ceiling = ENVELOPE["max_cost_per_run_usd"]
    doc, error = run_probe(*PRICE_PROBE[:1], PRICE_PROBE[1], PRICE_PROBE[2], runner,
                           args=("--max-calls", str(tp.calls_to_reach(ceiling) + 3)))
    if doc is None or doc.get("error"):
        rep.line("prices.probe", f"not run: {error or doc.get('error')}", False)
        return
    good, text = tp.judge_advertised(doc.get("tools"), live)
    rep.line("prices.advertised", text, good)
    good, text = tp.judge_ceiling(doc.get("statuses") or [], doc.get("refusal"), ceiling)
    rep.line("prices.ceiling", f"run ceiling {ceiling} USD: {text}", good)
    good, text = tp.judge_ceiling_names_price(doc.get("refusal"))
    rep.line("prices.ceiling.names_price", text, good)


RUN_POLICY_PROBE = ("screening-agent", "screening_agent.run_policy_probe", ("agent",))


def _report(rep: "Report", results: Any) -> None:
    for label, text, good in results:
        rep.line(label, text, good)


def _read_history(cp: Client, root: Optional[str]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """The run's events and verdict records, by the run's root."""
    if not root:
        return [], []
    _, events = cp.get(f"/v1/admin/runs/{root}/events", tolerate=(404,))
    _, decisions = cp.get(f"/v1/admin/runs/{root}/policy-decisions", tolerate=(404,))
    return (listing(events, "events"), listing(decisions, "decisions"))


def check_run_policies(cp: Client, rep: "Report", gid: str, bureau_id: Optional[str], probes: bool = False,
                       runner: Any = None) -> None:
    """The run-policy scene: the bureau is a trusted fact source, the KYC extractor
    and the rule (enforce) read back, then with probes the four scenes of
    run_policy_scenes.py, each run by the screening agent's probe in its own run
    and judged against the response, the run's timeline and its verdict record."""
    import run_policy_scenes as rps

    cp.step = "run_policy"
    if bureau_id:
        _, server = cp.get(f"/v1/admin/mcp-servers/{bureau_id}", tolerate=(404,))
        trusted = server_row(server).get("trusted_fact_source") is True
        rep.line("run_policy.trusted", f"{BUREAU_MCP_NAME} is a trusted fact source" if trusted
                 else f"{BUREAU_MCP_NAME} is not a trusted fact source: run setup.py", trusted)
    else:
        rep.line("run_policy.trusted", f"{BUREAU_MCP_NAME} not found; run setup.py", False)
    _, extractors = cp.get(f"/v1/admin/ai-systems/{gid}/fact-extractors", tolerate=(404,))
    want = rps.extractor_body()
    row = find(listing(extractors, "extractors"), action=want["action"], phase=want["phase"])
    rep.line("run_policy.extractor", f"{want['action']}: facts verified, applicant_id (sensitive), checked_at" if row
             and rps.extractor_declared(row) else "the KYC extractor is missing or differs: run setup.py",
             bool(row) and rps.extractor_declared(row))
    _, policies = cp.get(f"/v1/admin/ai-systems/{gid}/run-policies", tolerate=(404,))
    rule = find(listing(policies, "policies"), id=rps.POLICY_ID)
    enforced = bool(rule) and rps.policy_declared(rule, "enforce")
    rep.line("run_policy.rule", f"{rps.POLICY_ID}: requires a KYC pass for the same applicant, enforce" if enforced
             else f"{rps.POLICY_ID} is missing, disabled, differs or is not in enforce mode: run setup.py", enforced)
    if not probes:
        rep.line("run_policy.scenes", "not run (--brief or --no-probes): run python verify.py for the four scenes", None)
        return
    for name, scene in rps.SCENES.items():
        cp.step = f"run_policy.{name}"
        doc, error = run_probe(*RUN_POLICY_PROBE[:1], RUN_POLICY_PROBE[1], RUN_POLICY_PROBE[2], runner,
                               args=("--scene", name))
        if doc is None or doc.get("error"):
            rep.line(f"scene.{name}", f"not run: {error or doc.get('error')}", False)
            continue
        rep.payloads[f"run_policy.{name}"] = doc
        rep.detail(scene.title)
        _report(rep, rps.judge_calls(scene, doc))
        events, decisions = _read_history(cp, doc.get("root"))
        _report(rep, rps.judge_history(scene, events, decisions))


def check_run_policy_audit(cp: Client, rep: "Report", gid: str, runner: Any = None) -> None:
    """The audit scene (`--run-policy-audit`): put the rule in audit mode, run the
    skip-KYC scene (the call is let through, one `deny` verdict in mode audit is
    recorded, the Inbox gets one item per policy per day), and put it back in
    enforce, whatever happens."""
    import run_policy_scenes as rps

    cp.step = "run_policy.audit"
    path = f"/v1/admin/ai-systems/{gid}/run-policies/{rps.POLICY_ID}"
    cp.put(path, rps.policy_body("audit"))
    try:
        doc, error = run_probe(*RUN_POLICY_PROBE[:1], RUN_POLICY_PROBE[1], RUN_POLICY_PROBE[2], runner,
                               args=("--scene", "skip_kyc"))
        if doc is None or doc.get("error"):
            rep.line("audit.call", f"not run: {error or doc.get('error')}", False)
            return
        _report(rep, rps.judge_audit_calls(doc))
        events, decisions = _read_history(cp, doc.get("root"))
        _report(rep, rps.judge_audit_history(events, decisions))
        _, inbox = cp.get("/v1/admin/assurance-inbox", params={"category": "run_policy", "ai_system_id": gid},
                          tolerate=(404,))
        good, text = rps.judge_inbox(inbox, gid)
        rep.line("audit.inbox", text, good)
    finally:
        cp.put(path, rps.policy_body("enforce"))
        rep.line("audit.restored", f"{rps.POLICY_ID} is back in enforce mode", True)


def main() -> int:
    ap = argparse.ArgumentParser(description="Read back the Brutor Demo System's surfaces.")
    ap.add_argument("--brief", action="store_true", help="one line per surface")
    ap.add_argument("--period-hours", type=int, default=24)
    ap.add_argument("--open-incident", action="store_true",
                    help="open a demo serious incident (Art 73) linked to the latest run")
    ap.add_argument("--json", action="store_true", help="dump the raw payloads as JSON")
    ap.add_argument("--consumption", action="store_true",
                    help="play the scenes of the run policy that consumes the fraud screener's verdict "
                         "(fresh, stale, changed, forged; then audit, backtest, propose) and check them")
    ap.add_argument("--keep-fraud", action="store_true",
                    help="--consumption: do not restart the fraud screener with a 5 s verdict lifetime "
                         "(you started it so already)")
    ap.add_argument("--required-hooks", action="store_true",
                    help="ENTERPRISE EDITION ONLY: an agent without hooks refused when the AI System requires "
                         "them; a delegate that joins its caller's run through hooks admitted, one without refused")
    ap.add_argument("--acs", action="store_true",
                    help="ENTERPRISE EDITION ONLY: the customer's ACS manifests on hooked letters and on a "
                         "gateway tool call")
    ap.add_argument("--acs-dotnet", action="store_true",
                    help="ENTERPRISE EDITION ONLY: the same letters from the .NET agent (its own run, its own "
                         "workload identity), judged by the same manifests")
    ap.add_argument("--runtime-hooks", action="store_true",
                    help="ENTERPRISE EDITION ONLY: play the runtime hooks scene in the screening agent's "
                         f"container ({SCENE_COMMAND_ENV} overrides the command) and check it")
    ap.add_argument("--no-probes", action="store_true",
                    help="do not run the agents' proof-of-possession probes (docker compose exec)")
    ap.add_argument("--run-policy-audit", action="store_true",
                    help="also run the run-policy audit scene (the rule is put in audit mode and back to enforce)")
    args = ap.parse_args()

    rep = Report(args.brief)
    env = read_demo_env()
    try:
        cp = login()
        gid = resolve_group(cp, env, "DEMO_SYSTEM_GROUP_ID", DEMO_SYSTEM_NAME)
        fraud_gid = resolve_group(cp, env, "FRAUD_SYSTEM_GROUP_ID", FRAUD_SYSTEM_NAME)
    except StepError as exc:
        print(f"✗ {exc.step}: {exc.reason}")
        return 1
    if not gid:
        print(f"✗ ai_system: {DEMO_SYSTEM_NAME} not found; run setup.py first")
        return 1
    if args.runtime_hooks:
        return runtime_hooks_scene(cp, rep, gid, env, args.json)
    if args.consumption or args.required_hooks or args.acs or args.acs_dotnet:
        return governance_scene(cp, rep, gid, fraud_gid, args)
    ph = args.period_hours
    hours = {"period_hours": ph}

    # Gateway health (unauthenticated).
    try:
        gw = requests.get(GW_URL + "/health", timeout=5)
        rep.line("gateway", f"{GW_URL} HTTP {gw.status_code}", gw.status_code == 200)
    except requests.RequestException as exc:
        rep.line("gateway", f"{GW_URL} unreachable: {exc}", False)

    cp.step = "health"
    _, health = cp.get(f"/v1/admin/ai-systems/{gid}/health", params={"refresh": "true"}, tolerate=(404, 500))
    rep.payloads["health"] = health
    if isinstance(health, dict):
        status, summary = health_summary(health)
        rep.line("health", status + (f" ({summary})" if summary and not args.brief else ""), True)
    else:
        rep.line("health", "not readable", False)

    cp.step = "lifecycle"
    _, life = cp.get(f"/v1/admin/ai-systems/{gid}/lifecycle", tolerate=(404,))
    rep.payloads["lifecycle"] = life
    stage = (life or {}).get("current_stage") if isinstance(life, dict) else None
    tier = check_identity_policy(cp, rep, "demo", gid)
    rep.line("lifecycle", f"stage={stage} (risk tier {tier})", stage_expected(tier, stage))
    if isinstance(life, dict) and not args.brief:
        for t in life.get("transitions") or []:
            unmet = ", ".join(u.get("key", "?") for u in t.get("unmet") or [])
            rep.detail(f"-> {t.get('to_stage')}: {'allowed' if t.get('allowed') else 'blocked'}"
                       + (f" (unmet: {unmet})" if unmet else ""))

    cp.step = "contracts"
    _, contracts = cp.get(f"/v1/admin/ai-systems/{gid}/contracts", tolerate=(404,))
    rep.payloads["contracts"] = contracts
    if isinstance(contracts, dict):
        active_v = contracts.get("active_version")
        drifted = contracts.get("config_drifted")
        rep.line("contract", f"active v{active_v}, {len(contracts.get('contracts') or [])} version(s), "
                             f"drifted={drifted}", active_v is not None and not drifted)
    else:
        rep.line("contract", "not readable", False)
    check_contract_approval(cp, rep, "demo", gid, contracts)
    check_contract_approval(cp, rep, "fraud", fraud_gid)

    cp.step = "runs"
    _, runs = cp.get(f"/v1/admin/ai-systems/{gid}/runs", params=dict(hours, limit=50), tolerate=(404,))
    rep.payloads["runs"] = runs
    rows = listing(runs, "runs")
    complete = list(full_screening_runs(cp, rows))
    rep.line("runs", f"{len(rows)} in {ph}h, {len(complete)} with {EXPECT_STEPS} steps", len(rows) >= 1)
    checked = False
    for r in complete:
        _, detail = cp.get(f"/v1/admin/runs/{r['id']}", tolerate=(404,))
        d = detail if isinstance(detail, dict) else {}
        chain = r.get("chain_integrity")
        llm = r.get("llm_call_count") or 0
        skill = d.get("skill_call_count")
        a2a = d.get("a2a_call_count")
        tools = r.get("tool_call_count") or 0
        turns = r.get("turn_count")
        actions = r.get("action_count")
        good = run_counts_met(r, d)
        met, seen = judge_delegation(r, d)
        rep.line("delegation", seen, met)
        rep.line("run", f"{r['id']} state={r.get('terminal_state')} outcome={r.get('outcome_id')} "
                        f"conformance={r.get('outcome_conformance')} "
                        f"steps={r.get('step_count')} turns={turns} actions={actions} llm={llm} skill={skill} tools={tools} a2a={a2a} "
                        f"chain={chain} cost={r.get('total_cost_usd')}", good)
        checked = True
        break
    if rows and not checked:
        latest = rows[0]
        rep.line("run", f"latest {latest['id']} has {latest.get('step_count')} steps "
                        f"(state={latest.get('terminal_state')}); no run with {EXPECT_STEPS} steps in {ph}h", None)

    cp.step = "assurance"
    _, assurance = cp.get(f"/v1/admin/ai-systems/{gid}/assurance", params=hours, tolerate=(404,))
    rep.payloads["assurance"] = assurance
    if isinstance(assurance, dict):
        keys = [k for k in ("status", "coverage", "checks", "inbox", "findings") if k in assurance]
        rep.line("assurance", ", ".join(f"{k}={_brief(assurance[k])}" for k in keys) or "readable", True)
    else:
        rep.line("assurance", "not readable", None)

    cp.step = "approvals"
    _, approvals = cp.get("/v1/admin/approvals",
                          params={"status_filter": "pending", "group_id": gid, "page_size": 20}, tolerate=(404,))
    rep.payloads["approvals"] = approvals
    pending = listing(approvals, "items")
    rep.line("approvals", f"{len(pending)} pending for an underwriter"
                          + (": " + ", ".join(p.get("capability_name", "?") for p in pending[:5]) if pending else ""),
             True)
    for p in pending[:5]:
        rep.detail(f"{p['id']} {p.get('capability_name')} requested {p.get('created_at')} expires {p.get('expires_at')}")
    if pending:
        rep.detail("decide them in the Admin Console (Mission Control -> Approvals) or with ./demo.sh approve")

    cp.step = "obligations"
    _, obligations = cp.get(f"/v1/admin/ai-systems/{gid}/obligations", tolerate=(404,))
    rep.payloads["obligations"] = obligations
    obl_rows = listing(obligations, "items", "obligations")
    if obl_rows:
        by_status: Dict[str, int] = {}
        for o in obl_rows:
            s = str(o.get("status") or o.get("state") or "?")
            by_status[s] = by_status.get(s, 0) + 1
        rep.line("obligations", f"{len(obl_rows)} ({', '.join(f'{k}={v}' for k, v in sorted(by_status.items()))})", True)
    else:
        rep.line("obligations", "none listed (is eu-ai-act enabled?)", None)

    cp.step = "evidence"
    _, records = cp.get("/v1/admin/evidence/records", params={"ai_system_id": gid, "limit": 20}, tolerate=(404,))
    _, summary = cp.get("/v1/admin/evidence/summary", params={"ai_system_id": gid}, tolerate=(404,))
    rep.payloads["evidence_records"] = records
    rep.payloads["evidence_summary"] = summary
    rec_rows = listing(records, "items", "records")
    total = (records or {}).get("total") if isinstance(records, dict) else None
    rep.line("evidence", f"{total if total is not None else len(rec_rows)} sealed record(s)"
                         + (f"; summary {_brief(summary)}" if isinstance(summary, dict) and not args.brief else ""),
             None if not rec_rows else True)
    _, files = cp.get(f"/v1/admin/ai-systems/{gid}/evidence", tolerate=(404,))
    file_rows = listing(files, "evidence")
    rep.line("evidence_files", ", ".join(f"{e.get('kind')}{' (expired)' if e.get('is_expired') else ''}"
                                         for e in file_rows) or "none",
             any(e.get("kind") == "impact_assessment" and not e.get("is_expired") for e in file_rows))

    cp.step = "transparency"
    _, transparency = cp.get("/v1/admin/compliance/transparency", params={"ai_system_id": gid}, tolerate=(404,))
    rep.payloads["transparency"] = transparency
    if isinstance(transparency, dict):
        cfg = transparency.get("config") or {}
        nt = transparency.get("notice_text") or {}
        rep.line("transparency", f"notice enabled={cfg.get('enabled')} surface={cfg.get('surface')} "
                                 f"status={nt.get('status')}", bool(cfg.get("enabled")))
    else:
        rep.line("transparency", "not readable", None)

    cp.step = "oversight"
    _, oversight = cp.get("/v1/admin/compliance/oversight", params={"ai_system_id": gid}, tolerate=(404,))
    rep.payloads["oversight"] = oversight
    if isinstance(oversight, dict):
        rep.line("oversight", f"approvals {_brief(oversight.get('approvals'))}; "
                              f"review queue {_brief(oversight.get('review_queue'))}", True)
    else:
        rep.line("oversight", "not readable", None)

    cp.step = "documentation"
    _, doc = cp.get(f"/v1/admin/ai-systems/{gid}/documentation",
                    params={"framework": "eu-ai-act", "format": "json"}, tolerate=(404, 422))
    rep.payloads["documentation"] = doc
    if isinstance(doc, dict):
        sections = doc.get("sections") or doc.get("annex_iv") or doc
        n = len(sections) if isinstance(sections, (list, dict)) else 0
        rep.line("documentation", f"Annex IV export readable ({n} section(s))", True)
    else:
        rep.line("documentation", "not readable", None)

    check_agent_releases(cp, rep, gid)
    check_workload_identity(cp, rep)
    check_pop_scenes(cp, rep, gid, fraud_gid, env, probes=not (args.brief or args.no_probes))
    check_run_identity(cp, rep, gid, probes=not (args.brief or args.no_probes))
    check_card_serving(cp, rep)
    check_mcp_grants(cp, rep, gid)
    check_skill_published(cp, rep, env)
    check_declared_outcomes(cp, rep, gid, fraud_gid)
    check_outcome_basis(cp, rep, gid, fraud_gid, probes=not (args.brief or args.no_probes), period_hours=ph)
    bureau_id = env.get("BUREAU_MCP_SERVER_ID") or (find(listing(cp.get("/v1/admin/mcp-servers")[1], "servers"), name=BUREAU_MCP_NAME) or {}).get("id")
    check_tool_prices(cp, rep, gid, bureau_id, env.get("FRAUD_CARD_ID") or (find(listing(cp.get("/v1/admin/agent-cards")[1], "cards"), name=FRAUD_CARD_NAME) or {}).get("id"),
                      period_hours=ph, probes=not (args.brief or args.no_probes))
    check_run_policies(cp, rep, gid, bureau_id, probes=not (args.brief or args.no_probes))
    if args.run_policy_audit:
        check_run_policy_audit(cp, rep, gid)

    if runtime_hooks_served(cp):
        check_runtime_hooks(cp, rep, gid, env)

    if fraud_gid:
        _, fl = cp.get(f"/v1/admin/ai-systems/{fraud_gid}/lifecycle", tolerate=(404,))
        fs = (fl or {}).get("current_stage") if isinstance(fl, dict) else None
        rep.line("fraud_screener", f"stage={fs}", fs == "active")

    if args.open_incident:
        cp.step = "incident"
        run_ids = [rows[0]["id"]] if rows else []
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        status, inc = cp.post("/v1/admin/compliance/incidents", {
            "title": "Demo: adverse recommendation recorded without underwriter review",
            "description": "Demonstration serious incident (Art 73). Synthetic scenario: a decline was recorded "
                           "while the approval hold was bypassed. Opened by verify.py --open-incident; not real.",
            "classification": "serious_incident", "severity": "high",
            "became_aware_at": now, "frameworks": ["eu-ai-act"],
            "ai_system_id": gid, "linked_run_ids": run_ids,
        }, tolerate=(400, 404, 409, 422))
        rep.payloads["incident"] = inc
        if status < 400:
            incident = inc.get("incident") if isinstance(inc, dict) and isinstance(inc.get("incident"), dict) else inc
            deadlines = (incident or {}).get("deadline_status") or []
            rep.line("incident", f"opened {(incident or {}).get('id')} with {len(deadlines)} deadline(s)", True)
            for d in deadlines:
                rep.detail(f"{d.get('framework_id')} {d.get('rule')} due {d.get('due_at')} ({d.get('status')})")
        else:
            rep.line("incident", f"HTTP {status}: {json.dumps(inc)[:200]}", False)

    if args.json:
        print(json.dumps(rep.payloads, indent=2, default=str))

    if rep.failures and not args.brief:
        print(f"\n{len(rep.failures)} expectation(s) not met:")
        for f in rep.failures:
            print(f"  - {f}")
        return 1
    return 0


def runtime_hooks_scene(cp: Client, rep: "Report", gid: str, env: Dict[str, str], as_json: bool,
                        spawn: Callable[[List[str]], Any] = SceneProcess) -> int:
    """verify.py --runtime-hooks: the settings, then the scene and its read-back."""
    if not runtime_hooks_served(cp):
        rep.line("runtime_hooks", f"{CP_URL}{RUNTIME_HOOKS_PREFIX} is not served: runtime hooks are an "
                                  "Enterprise Edition feature", False)
        return 1
    try:
        check_runtime_hooks(cp, rep, gid, env)
        done = play_scene(cp, rep, spawn, scene_command())
        if done is not None:
            check_scene(cp, rep, done)
    except StepError as exc:
        rep.line(exc.step, exc.reason, False)
    if as_json:
        print(json.dumps(rep.payloads, indent=2, default=str))
    if rep.failures:
        print(f"\n{len(rep.failures)} expectation(s) not met:")
        for f in rep.failures:
            print(f"  - {f}")
        return 1
    return 0


def governance_scene(cp: Client, rep: "Report", gid: str, fraud_gid: Optional[str], args: Any) -> int:
    """verify.py --consumption / --required-hooks / --acs: the scenes of scene_checks.py."""
    wanted = [name for name, on in (("consumption", args.consumption), ("required hooks", args.required_hooks),
                                    ("acs", args.acs), ("acs dotnet", args.acs_dotnet)) if on]
    if (args.required_hooks or args.acs or args.acs_dotnet) and not runtime_hooks_served(cp):
        rep.line("runtime_hooks", f"{CP_URL}{RUNTIME_HOOKS_PREFIX} is not served: {' and '.join(wanted)} is an "
                                  "Enterprise Edition scene", False)
        return 1
    here = os.path.dirname(os.path.abspath(__file__))
    try:
        if args.consumption:
            scene_checks.consumption(cp, rep, gid, fraud_restart=not args.keep_fraud, here=here)
        if args.required_hooks:
            scene_checks.required_hooks(cp, rep, gid, fraud_gid, here=here)
        if args.acs:
            scene_checks.acs(cp, rep, gid)
        if args.acs_dotnet:
            scene_checks.acs_dotnet(cp, rep, gid)
    except StepError as exc:
        rep.line(exc.step, exc.reason, False)
    if args.json:
        print(json.dumps(rep.payloads, indent=2, default=str))
    if rep.failures:
        print(f"\n{len(rep.failures)} expectation(s) not met:")
        for f in rep.failures:
            print(f"  - {f}")
        return 1
    return 0


def _brief(value: Any, limit: int = 120) -> str:
    text = json.dumps(value, default=str) if not isinstance(value, str) else value
    return text if len(text) <= limit else text[:limit] + "..."


if __name__ == "__main__":
    sys.exit(main())
