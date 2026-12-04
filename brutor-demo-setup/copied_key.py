#!/usr/bin/env python3
"""copied_key.py: no API key can stand in for the agents.

A copied API key works anywhere it is copied to, which is why the demo's
agents hold none. Each identity is bound to its proof-of-possession form: the
screening agent to `pop` (a DPoP-bound token, a proof per request), the fraud
screener to `mtls` (its X.509-SVID over mutual TLS). A key never authenticates
an agent so bound, and the rule is kept where a key would come from: the
Control Plane, which issues every key. This script asks it, as the
administrator, for the key someone would want to copy, one bound to each
agent's identity, in two places:

    the agent's AI System    the Demo System (screening agent), the Fraud
                             Screener (fraud screener)
    the organisation group   outside both AI Systems, where their identity
                             policies do not apply: the binding stands in the way

and reports what the Control Plane answered, request by request:

    409 credential_binding_refuses_api_key   refused by the binding: the agent
                                             authenticates only with a certificate
                                             or proof of possession
    422 key_refused_by_identity_policy       refused by the AI System's identity
                                             policy (it needs a level no key reaches)
                                             before the binding was asked

Each agent must be refused by its binding at least once. A key the Control
Plane does mint is revoked at once, and the script says so. The gateway holds
the same rule on every request (403 CREDENTIAL_BINDING_REQUIRED), and refuses
the agents' bearer JWT-SVIDs alike: `python verify.py` presents those from
inside the agents' containers (probe.dpop.jwt_svid, probe.mtls.jwt_svid).

    python copied_key.py     exit 0 when every request was refused as above,
                             1 when the Control Plane minted a key, 2 when an
                             answer was neither (or the demo is not provisioned)

No key is printed. The administrator's credentials come from the environment
as for setup.py.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from setup import (  # noqa: E402  (shares the client and config with setup.py)
    AGENT_FORMS, CP_URL, DEMO_SYSTEM_NAME, FRAUD_IDENTITY, FRAUD_SYSTEM_NAME, ORG_NAME, SCREENING_IDENTITY,
    Client, StepError, _short, admin_login, find, listing, read_demo_env,
)

BINDING_REFUSAL = "credential_binding_refuses_api_key"
POLICY_REFUSAL = "key_refused_by_identity_policy"
REFUSED, ACCEPTED, UNEXPECTED = "refused", "accepted", "unexpected"
KEY_NAME_PREFIX = "copied-key-scene"


@dataclass
class Agent:
    label: str
    identity: str        # the agent identity's name
    system: str          # its AI System's resource group name
    system_env: str      # the .demo.env entry holding that group's id


AGENTS = (
    Agent("screening", SCREENING_IDENTITY, DEMO_SYSTEM_NAME, "DEMO_SYSTEM_GROUP_ID"),
    Agent("fraud", FRAUD_IDENTITY, FRAUD_SYSTEM_NAME, "FRAUD_SYSTEM_GROUP_ID"),
)


def code_of(body: Any) -> Optional[str]:
    """The Control Plane's refusal code (`detail.code`)."""
    detail = body.get("detail") if isinstance(body, dict) else None
    code = detail.get("code") if isinstance(detail, dict) else None
    return code if isinstance(code, str) else None


def judge_mint(status: int, body: Any) -> Tuple[str, Optional[str], str]:
    """(refused | accepted | unexpected, the rule that refused, what the Control Plane said)."""
    code = code_of(body)
    if status == 409 and code == BINDING_REFUSAL:
        return REFUSED, "binding", f"HTTP 409 {BINDING_REFUSAL}"
    if status == 422 and code == POLICY_REFUSAL:
        return REFUSED, "identity_policy", f"HTTP 422 {POLICY_REFUSAL}"
    if 200 <= status < 300:
        return ACCEPTED, None, f"HTTP {status}: a key was minted"
    return UNEXPECTED, None, f"HTTP {status}: {_short(body, 300)}"


def group_id(cp: Client, env: Mapping[str, str], key: str, name: str) -> Optional[str]:
    if env.get(key):
        return env[key]
    _, resp = cp.get("/v1/admin/resource-groups")
    row = find(listing(resp, "groups"), name=name)
    return row.get("id") if row else None


def identity_of(cp: Client, name: str) -> Optional[Dict[str, Any]]:
    _, resp = cp.get("/v1/admin/agent-identities")
    row = find(listing(resp, "agents"), name=name)
    if not row:
        return None
    _, detail = cp.get(f"/v1/admin/agent-identities/{row['id']}", tolerate=(404,))
    return detail if isinstance(detail, dict) else row


def ask_for_key(cp: Client, gid: str, agent: Agent, agent_id: str, where: str) -> Tuple[int, Any]:
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d-%H%M%S")
    return cp.post(f"/v1/admin/resource-groups/{gid}/api-keys", {
        "name": f"{KEY_NAME_PREFIX}-{agent.label}-{where}-{stamp}",
        "description": "copied_key.py: a key the Control Plane must refuse (bound to a pop or mtls agent).",
        "access_mode": "shared", "agent_id": agent_id,
    }, tolerate=tuple(range(400, 500)))


def revoke(cp: Client, body: Any) -> str:
    kid = body.get("id") if isinstance(body, dict) else None
    if not kid:
        return "and its id was not returned: revoke it in the Admin Console"
    status, _ = cp.post(f"/v1/admin/resource-groups/api-keys/{kid}/revoke",
                        {"reason": "copied_key.py: minted for an agent no key may authenticate"},
                        tolerate=tuple(range(400, 600)))
    return f"revoked {kid}" if 200 <= status < 300 else f"NOT revoked ({kid}: HTTP {status}): revoke it now"


def run(cp: Client, env: Mapping[str, str]) -> int:
    org = group_id(cp, env, "ORG_GROUP_ID", ORG_NAME)
    if not org:
        print(f"✗ no resource group {ORG_NAME}: run ./demo.sh provision first")
        return 2
    results: List[str] = []
    for agent in AGENTS:
        identity = identity_of(cp, agent.identity)
        system = group_id(cp, env, agent.system_env, agent.system)
        if not identity or not system:
            print(f"✗ {agent.identity} or {agent.system} not found: run ./demo.sh provision first")
            return 2
        binding, want = identity.get("credential_binding"), AGENT_FORMS[agent.label]["binding"]
        print(f"  {agent.identity}: credential_binding {binding}")
        if binding != want:
            print(f"  ? {agent.identity} is bound to {binding}, not {want} (BRUTOR_DEMO_AUTH=api_key?): "
                  "the scene needs the workload identity setup")
            results.append(UNEXPECTED)
            continue
        rules: List[Optional[str]] = []
        for where, gid, name in (("system", system, agent.system), ("org", org, ORG_NAME)):
            status, body = ask_for_key(cp, gid, agent, identity["id"], where)
            verdict, rule, said = judge_mint(status, body)
            if verdict == ACCEPTED:
                said += f", {revoke(cp, body)}"
            rules.append(rule)
            mark = {REFUSED: "✓", ACCEPTED: "✗", UNEXPECTED: "?"}[verdict]
            print(f"  {mark} a key for {agent.identity} in {name}: {verdict.upper()} ({said})")
            results.append(verdict)
        if all(r == "identity_policy" for r in rules):
            print(f"  ? no request for {agent.identity} reached its binding: an identity policy refused each first")
            results.append(UNEXPECTED)
    if ACCEPTED in results:
        print("The Control Plane MINTED a key for an agent bound to proof of possession. It must refuse "
              f"({BINDING_REFUSAL}); every such key was revoked above.")
        return 1
    if all(v == REFUSED for v in results):
        print("No key can stand in for the agents: the Control Plane refuses one for each, by its binding. "
              "Their bearer JWT-SVIDs are refused at the gateway: python verify.py (probe.*.jwt_svid).")
        return 0
    return 2


def main(argv: Optional[List[str]] = None) -> int:
    argparse.ArgumentParser(description=__doc__.split("\n\n")[0]).parse_args(argv)
    env = read_demo_env()
    print(f"Asking {CP_URL} for an API key bound to each agent (an agent bound to pop or mtls takes none)")
    try:
        cp = Client(CP_URL, timeout=30)
        admin_login(cp)
        return run(cp, env)
    except (StepError, requests.RequestException) as exc:
        print(f"✗ the Control Plane could not be asked: {exc}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
