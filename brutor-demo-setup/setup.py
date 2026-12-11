#!/usr/bin/env python3
"""setup.py: idempotent REST provisioning for the Brutor Demo System.

Implements DESIGN.md section 6 (and the governance in section 7) against the
Brutor Control Plane. Every step is: read, find by name, create if missing,
tolerate 409, re-read. One line is printed per step with the id it resolved:

    ✓ step: id            resolved or created
    ⚠ step: reason        skipped or degraded, provisioning continues
    ✗ step: reason        unrecoverable, the script stops here

Usage:
    python setup.py                 provision everything
    python setup.py --dry-run       print the plan, no network
    python setup.py --residency     also set the tenant EU residency profile
    python setup.py --skip-lifecycle  stop before the contract / lifecycle gate
    python setup.py --portal-approver  Enterprise Edition variant: also create
                                    the underwriter as a User Portal user

Runs against Brutor Agent Control Community Edition (or Enterprise): every
route it calls is in the Community Control Plane. Held decisions are decided
by an administrator in the Admin Console (Mission Control -> Approvals) or
with approve.py; `--portal-approver` adds the Enterprise User Portal path.

Configuration is read from the environment, with `.env` in this directory
loaded first (values already in the environment win). See `.env.example`.
The administrator's password is never a literal: it comes from
ADMIN_PASSWORD, or BRUTOR_DEFAULT_TENANT_ADMIN_PASSWORD (the name Brutor's own `.env`
uses), or the Brutor `.env` file named by BRUTOR_ENV_FILE.
Writes `.demo.env` for docker compose; an existing `.demo.env` is read first
so re-runs keep the API-key walkthrough's keys, whose plaintext cannot be
read back.
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import hashlib
import ipaddress
import json
import os
import re
import subprocess
import sys
import time
import tomllib
from typing import Any, Dict, Iterable, List, Optional, Tuple

import scene_policies

try:
    import requests
except ImportError:  # pragma: no cover
    # `--dry-run` prints the plan without any HTTP call, so it must work on a
    # bare interpreter (the video series records it on the host python).
    if "--dry-run" in sys.argv:
        requests = None  # type: ignore[assignment]
    else:
        print("setup.py needs the 'requests' package: pip install -r requirements.txt")
        sys.exit(2)

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import skill_files  # noqa: E402  (SKILL.md frontmatter/body split and the sidecar, as the admin API takes them)
import tool_prices  # noqa: E402  (the cost scene's declarations, shared with verify.py)
import run_policy_scenes as rps  # noqa: E402  (the run-policy scene: its declarations and judgements, shared with verify.py)
SYSTEM_ROOT = os.path.dirname(HERE)
SKILL_DIR = os.path.join(SYSTEM_ROOT, "brutor-demo-affordability-skill", "affordability-check")
DOCS_DIR = os.path.join(HERE, "docs")
ENV_FILE = os.path.join(HERE, ".env")
DEMO_ENV_FILE = os.path.join(HERE, ".demo.env")


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
def load_dotenv(path: str) -> None:
    """Minimal KEY=VALUE loader; never overrides a value already exported."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            if line.startswith("export "):
                line = line[len("export "):]
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value


class StepError(Exception):
    """Unrecoverable problem in a named step."""

    def __init__(self, step: str, reason: str):
        self.step = step
        self.reason = reason
        super().__init__(f"{step}: {reason}")


def read_env_names(path: str, names: Iterable[str]) -> Dict[str, str]:
    """The named KEY=VALUE entries of an env file, and nothing else. Used on
    Brutor's own `.env` (BRUTOR_ENV_FILE), which also holds the installation's
    signing and encryption keys: those are never read into this process."""
    wanted = set(names)
    found: Dict[str, str] = {}
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            if key in wanted:
                found[key] = value.strip().strip('"').strip("'")
    return found


def admin_credentials(environ: Optional[Dict[str, str]] = None) -> Tuple[str, str, str]:
    """(username, password, where the password came from) of the tenant
    administrator. There is no stock password: Brutor Agent Control generates
    one per installation (BRUTOR_DEFAULT_TENANT_ADMIN_PASSWORD in its `.env`).

    Order: ADMIN_USER / ADMIN_PASSWORD (set them when the password was changed
    in the Admin Console), then BRUTOR_DEFAULT_TENANT_ADMIN_USERNAME /
    BRUTOR_DEFAULT_TENANT_ADMIN_PASSWORD from the environment or this directory's
    `.env`, then the same two names from the file BRUTOR_ENV_FILE points at.
    A missing password is "" with source "": login() refuses it by name.
    """
    env = os.environ if environ is None else environ
    package: Dict[str, str] = {}
    package_file = (env.get("BRUTOR_ENV_FILE") or "").strip()
    if package_file:
        path = os.path.expanduser(package_file)
        if not os.path.isfile(path):
            raise StepError("config", f"BRUTOR_ENV_FILE points at {package_file}, which is not a file")
        package = read_env_names(path, ("BRUTOR_DEFAULT_TENANT_ADMIN_USERNAME", "BRUTOR_DEFAULT_TENANT_ADMIN_PASSWORD"))
    user = (env.get("ADMIN_USER") or env.get("BRUTOR_DEFAULT_TENANT_ADMIN_USERNAME")
            or package.get("BRUTOR_DEFAULT_TENANT_ADMIN_USERNAME") or "admin")
    for source, value in (("ADMIN_PASSWORD", env.get("ADMIN_PASSWORD")),
                          ("BRUTOR_DEFAULT_TENANT_ADMIN_PASSWORD", env.get("BRUTOR_DEFAULT_TENANT_ADMIN_PASSWORD")),
                          (f"BRUTOR_DEFAULT_TENANT_ADMIN_PASSWORD in {package_file}",
                           package.get("BRUTOR_DEFAULT_TENANT_ADMIN_PASSWORD"))):
        if value:
            return user, value, source
    return user, "", ""


NO_ADMIN_PASSWORD = (
    "no administrator password. Brutor Agent Control generates one per installation: it is "
    "BRUTOR_DEFAULT_TENANT_ADMIN_PASSWORD in the `.env` of your Brutor folder. Either set "
    "BRUTOR_ENV_FILE=/path/to/that/.env in this directory's .env, or export "
    "BRUTOR_DEFAULT_TENANT_ADMIN_PASSWORD, or set ADMIN_PASSWORD if you changed it in the Admin Console"
)

load_dotenv(ENV_FILE)

CP_URL = os.environ.get("CP_URL", "http://localhost:5050").rstrip("/")
GW_URL = os.environ.get("GW_URL", "http://localhost:8100").rstrip("/")
try:
    ADMIN_USER, ADMIN_PASSWORD, ADMIN_PASSWORD_SOURCE = admin_credentials()
except StepError as _exc:
    print(f"✗ {_exc.step}: {_exc.reason}")
    sys.exit(1)
TENANT_ID = os.environ.get("TENANT_ID", "default")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
CLASSIFIER_MODEL = os.environ.get("CLASSIFIER_MODEL", "gpt-5.2")
DRAFTER_MODEL = os.environ.get("DRAFTER_MODEL", "gpt-5.5")

# Where the demo containers are reachable from the host (loopback publishing)
# and from the gateway (container names on brutor-network).
APPLICATIONS_HOST_URL = os.environ.get("APPLICATIONS_HOST_URL", "http://127.0.0.1:3014")
BUREAU_HOST_URL = os.environ.get("BUREAU_HOST_URL", "http://127.0.0.1:3015")
FRAUD_HOST_URL = os.environ.get("FRAUD_HOST_URL", "http://127.0.0.1:9200")
APPLICATIONS_CONTAINER_URL = "http://brutor-demo-applications-mcp:3014"
BUREAU_CONTAINER_URL = "http://brutor-demo-credit-bureau-mcp:3015"
FRAUD_CONTAINER_URL = "http://brutor-demo-fraud-screener-agent:9200"

# Workload identity. The demo's SPIRE (docker-compose.yml, spire/) is the
# trust domain borealis.example: it issues each agent a JWT-SVID and an
# X.509-SVID. The gateway verifies both against the trust bundle the demo's
# SPIRE Server publishes at its bundle endpoint (https_web, its certificate
# signed by Brutor Agent Control's installation CA, demo.sh), the one key
# authority of the identity provider: no JWKS URI, no static PEM. The issuer
# is the `jwt_issuer` of spire/server.conf (the `iss` of every JWT-SVID); the
# OIDC Discovery Provider at that address stays for other relying parties.
SPIRE_TRUST_DOMAIN = "borealis.example"
SPIRE_OIDC_ISSUER = "https://brutor-demo-spire-oidc:8443"
SPIRE_BUNDLE_ENDPOINT = "https://brutor-demo-spire-server:8444"
BUNDLE_SOURCE_LABEL = "Borealis SPIRE bundle endpoint"
WORKLOAD_AUDIENCE = "brutor"
WORKLOAD_IDP_NAME = "Borealis SPIRE (demo)"
SCREENING_SPIFFE_ID = f"spiffe://{SPIRE_TRUST_DOMAIN}/brutor-demo/screening-agent"
FRAUD_SPIFFE_ID = f"spiffe://{SPIRE_TRUST_DOMAIN}/brutor-demo/fraud-screener-agent"
# The .NET letters agent (Enterprise Edition scene): a third workload with an identity of its own.
DOTNET_DIST = "brutor-demo-dotnet-letters"
DOTNET_IDENTITY = "brutor-demo-dotnet-letters"
DOTNET_SPIFFE_ID = f"spiffe://{SPIRE_TRUST_DOMAIN}/brutor-demo/dotnet-letters"
# The gateway's own trust domain (the package's SPIRE, `docker-start.sh --with-spire`):
# its mutual-TLS listener's certificate is the X.509-SVID of GATEWAY_SPIFFE_ID,
# and the demo's SPIRE federates with it so the fraud screener verifies it.
GATEWAY_TRUST_DOMAIN = "brutor.local"
GATEWAY_SPIFFE_ID = f"spiffe://{GATEWAY_TRUST_DOMAIN}/brutor-core"
# How long setup waits for the gateway to load the demo's trust bundle.
BUNDLE_WAIT_SECONDS = int(os.environ.get("BUNDLE_WAIT_SECONDS", "90"))
# How the agents authenticate (BRUTOR_DEMO_AUTH in .env): `workload`,
# their workload identity with proof of possession, or `api_key` for the
# development-stage walkthrough only.
DEMO_AUTH = os.environ.get("BRUTOR_DEMO_AUTH", "workload").strip().lower() or "workload"
# What each agent presents with workload identity, and the credential binding
# of its identity: the screening agent a DPoP-bound token (binding `pop`), the
# fraud screener its X.509-SVID over mutual TLS (binding `mtls`). A binding is
# enforced at authentication on every call and at every lifecycle stage: a
# bearer JWT-SVID of either agent is refused (403 CREDENTIAL_BINDING_REQUIRED),
# and their earlier bearer calls stop counting against the high-risk floor.
# The binding of an identity that any credential authenticates, API keys
# included: the API-key walkthrough's (the Control Plane's
# CREDENTIAL_BINDING_ANY).
CREDENTIAL_BINDING_ANY = "any"
AGENT_FORMS = {
    "screening": {"credential": "dpop", "binding": "pop"},
    "fraud": {"credential": "mtls", "binding": "mtls"},
}
# The hosts the gateway itself connects to for the demo: the trust bundle, the
# two MCP servers, the fraud screener's A2A endpoint. Each is a private address
# on the docker network, which the gateway refuses unless its
# BRUTOR_OUTBOUND_ALLOW_HOSTS admits it (preflight checks, before anything is
# created).
CORE_OUTBOUND_HOSTS = (
    "brutor-demo-spire-server",
    "brutor-demo-applications-mcp",
    "brutor-demo-credit-bureau-mcp",
    "brutor-demo-fraud-screener-agent",
)
BRUTOR_NETWORK = os.environ.get("BRUTOR_NETWORK", "brutor-network").strip() or "brutor-network"

# The credential levels, weakest first, and the level of production an AI
# System's agents must reach. In production (`active`, `deprecated`, `retired`)
# an AI System requires workload identity; a high-risk one (EU AI Act tier
# `high` or `unacceptable`) requires proof of possession (`workload_pop`: a
# DPoP-bound token, or an X.509-SVID over mutual TLS), and no gate exception or
# tenant setting lowers that floor. The demo's agents present both forms of
# proof of possession, so they reach `workload_pop`, and both AI Systems go to
# production.
CREDENTIAL_LEVELS = ("key", "bound_key", "workload", "workload_pop")
HIGH_RISK_TIERS = ("high", "unacceptable")
AGENT_LEVEL = "workload_pop"


def level_rank(level: str) -> int:
    return CREDENTIAL_LEVELS.index(level)


def production_floor(risk_tier: Optional[str]) -> str:
    """The credential level an AI System of `risk_tier` requires in production."""
    return "workload_pop" if (risk_tier or "").lower() in HIGH_RISK_TIERS else "workload"


# The lifecycle gate's identity requirement, and its reason when the level an
# AI System would require in production cannot be presented (whatever its
# traffic): this installation offers no credential form at it, or an agent of
# the system cannot present one.
IDENTITY_REQUIREMENT = "workload_identity_enforced"
LEVEL_NOT_PRESENTABLE = "required_level_not_presentable"


def gate_identity_answer(lifecycle: Any) -> Optional[Dict[str, Any]]:
    """The gate's unmet identity requirement of the move into `active`, as
    `GET /v1/admin/ai-systems/{id}/lifecycle` states it; None when the gate
    would let the system in (or offers no such move)."""
    transitions = lifecycle.get("transitions") if isinstance(lifecycle, dict) else None
    for option in transitions or []:
        if not isinstance(option, dict) or option.get("to_stage") != "active":
            continue
        for req in option.get("unmet") or []:
            if isinstance(req, dict) and req.get("key") == IDENTITY_REQUIREMENT:
                return req
    return None


def gate_hold_text(req: Optional[Dict[str, Any]]) -> Optional[str]:
    """What the gate says about holding a system out of production: its
    reasons and its detail; None when it names no reason."""
    if not req:
        return None
    reasons = [r for r in (req.get("unmet_reasons") or []) if isinstance(r, str)]
    detail = req.get("detail") or ""
    return f"{IDENTITY_REQUIREMENT} unmet ({', '.join(reasons) or 'no reason given'}): {detail}"


# What an operator does about a form that is not presentable, by the reason
# code the gate gives per agent (the Control Plane's credential form registry).
FORM_REASON_HINTS = {
    "form_not_offered": ("the installation does not offer it: the mTLS listener needs Brutor Agent "
                         "Control started with ./docker-start.sh --with-spire --with-mtls"),
    "binding_excludes_form": "the agent identity's credential_binding excludes it",
    "no_trust_bundle_source": f"the identity provider has no trust bundle source ({SPIRE_BUNDLE_ENDPOINT})",
    "trust_bundle_distrusted": "the trust domain is distrusted (Admin Console, Identity providers: Re-trust)",
    "token_exchange_not_signing": "the tenant has no active token signing key",
}


def gate_form_lines(req: Optional[Dict[str, Any]]) -> List[str]:
    """One line per agent the gate says cannot present the required level:
    each form at that level and why it is not presentable."""
    presentability = (req or {}).get("presentability")
    if not isinstance(presentability, dict):
        return []
    at_level = set(presentability.get("forms_at_level") or [])
    lines = []
    for agent in presentability.get("agents_unable") or []:
        if not isinstance(agent, dict):
            continue
        parts = []
        for verdict in agent.get("form_verdicts") or []:
            if not isinstance(verdict, dict) or verdict.get("presentable") or (at_level and verdict.get("form") not in at_level):
                continue
            reasons = [r for r in verdict.get("reasons") or [] if isinstance(r, str)]
            hints = "; ".join(FORM_REASON_HINTS[r] for r in reasons if r in FORM_REASON_HINTS)
            parts.append(f"{verdict.get('form')}: {', '.join(reasons) or 'no reason given'}"
                         + (f" ({hints})" if hints else ""))
        lines.append(f"{agent.get('name')}: " + ("; ".join(parts) or str(agent.get("reason") or "cannot present it")))
    return lines

# Names (the idempotency keys).
ORG_NAME = "borealis-consumer-finance"
ORG_DISPLAY = "Borealis Consumer Finance AB"
DEMO_SYSTEM_NAME = "brutor-demo-system"
DEMO_SYSTEM_DISPLAY = "Brutor Demo System"
DEMO_OWNER = "Anna Berg, Head of Credit Risk"
FRAUD_SYSTEM_NAME = "brutor-demo-fraud-screener"
FRAUD_SYSTEM_DISPLAY = "Brutor Demo Fraud Screener"
FRAUD_OWNER = "Erik Holm, Financial Crime"
APPLICATIONS_MCP_NAME = "brutor-demo-applications"
BUREAU_MCP_NAME = "brutor-demo-credit-bureau"
SKILL_NAME = "affordability-check"
FRAUD_CARD_NAME = "brutor-demo-fraud-screener"
# The outcome basis (outcome basis, Phase A): the fraud screener signs its basis with a demo
# Ed25519 key. The private seed lives only in the git-ignored, 0600 .demo.env (and so in the
# screener's environment); the card carries the public JWK as `outcome_signing_jwks`.
BASIS_SIGNING_ENV = "FRAUD_BASIS_SIGNING_KEY"
BASIS_SIGNING_KID_ENV = "FRAUD_BASIS_SIGNING_KID"
BASIS_SIGNING_KID = "fraud-demo-1"
FRAUD_CAPABILITY = "screening.fraud_sanctions"
SCREENING_IDENTITY = "brutor-demo-screening-worker"
FRAUD_IDENTITY = "brutor-demo-fraud-screener"
SCREENING_KEY_NAME = "brutor-demo-screening-agent"
FRAUD_KEY_NAME = "brutor-demo-fraud-screener-agent"
# The agents' implementation names: each component's distribution
# name, which the agent sends as X-Brutor-Agent-Name / MCP clientInfo.name.
# The approved version is read from the same pyproject.toml the agent's
# installed metadata comes from, so the two can never disagree.
SCREENING_DIST = "brutor-demo-screening-agent"
FRAUD_DIST = "brutor-demo-fraud-screener-agent"
GUARDRAIL_NAME = "Brutor Demo Screening Guardrails"
BASELINE_GUARDRAIL_NAME = "Borealis Baseline Guardrails"
ARG_POLICY_NAME = "Adverse or large decisions need an underwriter"
RESPONSE_POLICY_NAME = "Drift downgrades autonomy to approval_required"

# Run data scope (DESIGN.md section 5.7). Each screening run is for
# one application and one applicant, which the agent declares in
# X-Brutor-Run-Scope from the record it serves. `enforce` refuses the referral
# check's out-of-scope read (the deliberate breach) and makes every tool below a
# protected action, which the run identity scene needs (RUN_CONTINUITY); `audit`
# would record every verdict and refuse nothing, and protect nothing. `on_unbound`
# deny: a run that never says whom it is for cannot touch a record.
# An MCP tool is named by its server and its name (`<server id>/<tool>`,
# `mcp_target`): a rule on one server's tool never judges a tool of the same
# name on another server. `a2a:` is the fraud screener's card name; the
# affordability skill takes amounts only, and the agent offers the models no
# tools, so neither needs a rule. DATA_SCOPE is what does not depend on the
# installation; `data_scope_for` adds the MCP rules on this installation's
# server ids.
DATA_SCOPE: Dict[str, Any] = {
    "mode": "enforce",
    "on_unbound": "deny",
    "keys": [
        {"key": "application", "source": "declared"},
        {"key": "applicant", "source": "declared"},
    ],
    "rules": [{"tool": f"a2a:{FRAUD_CARD_NAME}", "argument": "applicant_id", "key": "applicant"}],
    "unscoped_tools": [],
}
#: The MCP tools that name a record, by the server that offers each (the
#: `self.ids` key of its server id): `(tool, argument, key)`.
DATA_SCOPE_MCP_RULES: Dict[str, Tuple[Tuple[str, str, str], ...]] = {
    "applications_mcp_server_id": tuple(
        (t, "application_id", "application")
        for t in ("applications_get", "applications_set_recommendation",
                  "applications_add_note", "applications_hand_off")),
    "bureau_mcp_server_id": tuple(
        (t, "applicant_id", "applicant") for t in ("bureau_verify_identity", "bureau_get_report")),
}
#: The MCP tools that read many records (lists, statistics), by server.
DATA_SCOPE_UNSCOPED_TOOLS: Dict[str, Tuple[str, ...]] = {
    "applications_mcp_server_id": ("applications_list_pending", "applications_stats"),
}
#: How many rules the demo system's data scope holds.
DATA_SCOPE_RULE_COUNT = len(DATA_SCOPE["rules"]) + sum(len(r) for r in DATA_SCOPE_MCP_RULES.values())
DATA_SCOPE_FIELDS = ("mode", "on_unbound", "keys", "rules", "unscoped_tools")

# ENTERPRISE EDITION ONLY: runtime hooks (README, "Runtime hooks"). The
# screening agent writes each decision letter with a tool of its own,
# write_file(path, kind, body), and asks the gateway's Decision API before every
# write. Provisioned only when the Control Plane serves the runtime hooks routes
# (an Enterprise Edition stack); a Community stack answers 404 there and none of
# this is created.
RUNTIME_HOOKS_PREFIX = "/v1/admin/runtime-hooks"
HOST_TOOL = "write_file"
HOST_TOOL_ACTION = "host_tool"
#: What the gateway knows of the tool before it sees a call: it writes, it
#: replaces nothing it was not asked to, it stays on the agent's own disk, and
#: what the host reports as its result is no trusted fact source. Every member
#: the Control Plane returns is named, so a read-back compares equal: a member
#: setup left out would come back with its default and the stored tools would
#: never match (a write on every run, a ✗ in verify.py).
DECLARED_HOST_TOOLS: List[Dict[str, Any]] = [
    {"name": HOST_TOOL, "read_only": False, "destructive": False, "open_world": False,
     "trusted_fact_source": False},
]
#: The mode setup.py gives the demo system: the gateway's decisions apply.
#: `observe` (what enforce would decide, nothing blocked) is an operator's
#: choice in the console, and a re-run keeps it.
RUNTIME_HOOKS_MODE = "enforce"
RUNTIME_HOOKS_MODES_KEPT = ("observe", "enforce", "required")
#: `--require-hooks`: the demo system and the fraud screener refuse any run that
#: does not come through hooks (an agent without hooks is refused; a delegate
#: must join its caller's run through hooks).
RUNTIME_HOOKS_MODE_REQUIRED = "required"
LETTERS_ROOT = "/letters"
LETTER_KINDS = ["approval", "decline", "referral"]
LETTERS_PATH_POLICY_NAME = "Customer letters are written under /letters/ only"
LETTERS_PATH_POLICY: Dict[str, Any] = {
    "name": LETTERS_PATH_POLICY_NAME,
    "description": "The screening agent's write_file runs in its own process; the gateway refuses every "
                   "path that is not a plain absolute path under /letters/ before the file is written.",
    "surface": "host_tool_input", "target": HOST_TOOL, "argument_key": "path", "analyzer": "path",
    "severity": "deny", "enabled": True,
    "rules": [
        {"deny_if": "traverses_parent", "severity": "deny",
         "message": "A letter path does not climb out of its folder with '..'."},
        {"allow_only_if": "absolute_required", "severity": "deny",
         "message": "A letter path is an absolute path."},
        {"allow_only_if": "inside_root", "values": [LETTERS_ROOT], "severity": "deny",
         "message": "Customer letters are written under /letters/ only."},
    ],
}
DECLINE_LETTER_POLICY_NAME = "A decline letter needs an underwriter"
DECLINE_LETTER_POLICY: Dict[str, Any] = {
    "name": DECLINE_LETTER_POLICY_NAME,
    "description": "Human oversight (Art 14) of what reaches the customer: a decline letter is held for an "
                   "underwriter before the agent writes it; approval and referral letters are written at once.",
    "surface": "host_tool_input", "target": HOST_TOOL, "argument_key": "*", "analyzer": "json",
    "analyzer_config": {"schema": {"required": ["path", "kind", "body"]}},
    "severity": "deny", "enabled": True,
    "rules": [
        {"deny_if": "schema_invalid", "severity": "deny",
         "message": "write_file takes path, kind and body."},
        {"deny_if": "field_not_in", "field": "kind", "values": LETTER_KINDS, "severity": "deny",
         "message": "A letter is an approval, a decline or a referral."},
        {"deny_if": "field_eq", "field": "kind", "value": "decline", "severity": "approval_required",
         "message": "A decline letter is reviewed by an underwriter before it is written."},
    ],
}
HOST_TOOL_POLICIES = (LETTERS_PATH_POLICY, DECLINE_LETTER_POLICY)
POLICY_FIELDS = ("description", "surface", "target", "argument_key", "analyzer", "analyzer_config",
                 "severity", "enabled", "rules")
#: The data scope names a host tool `model:<tool>`. The letter is written in
#: the hook session's own run, which declares no records (a Decision API
#: context carries no X-Brutor-Run-Scope), so in `enforce` an unbound run
#: would refuse it; which folder it may write to is the argument policy's.
HOST_TOOL_SCOPE_NAME = f"model:{HOST_TOOL}"


def data_scope_for(runtime_hooks: bool, ids: Dict[str, str]) -> Dict[str, Any]:
    """The demo system's data scope: DATA_SCOPE with the MCP rules and
    unscoped tools on this installation's server ids (`ids`, the `self.ids`
    of setup), and on an Enterprise stack the letter tool among the unscoped
    tools."""
    want = copy.deepcopy(DATA_SCOPE)
    want["rules"] = [
        {"tool": mcp_target(ids[server], tool), "argument": argument, "key": key}
        for server, rules in DATA_SCOPE_MCP_RULES.items() for tool, argument, key in rules
    ] + want["rules"]
    want["unscoped_tools"] = [
        mcp_target(ids[server], tool)
        for server, tools in DATA_SCOPE_UNSCOPED_TOOLS.items() for tool in tools
    ] + want["unscoped_tools"]
    if runtime_hooks:
        want["unscoped_tools"] = list(want["unscoped_tools"]) + [HOST_TOOL_SCOPE_NAME]
    return want


def policy_body(policy: Dict[str, Any], gid: str) -> Dict[str, Any]:
    """The create/replace body of a host-tool argument policy bound to the demo system."""
    return dict(copy.deepcopy(policy), group_ids=[gid])


def policy_differs(stored: Dict[str, Any], policy: Dict[str, Any], gid: str) -> bool:
    """Whether a stored host-tool policy is not the one setup.py declares (the
    rules compared without the nulls the Control Plane echoes), or is not
    bound to the demo system."""
    for key in POLICY_FIELDS:
        have, want = stored.get(key), policy.get(key)
        if key == "rules":
            have = [_drop_empty(dict(r)) for r in have or [] if isinstance(r, dict)]
            want = [_drop_empty(dict(r)) for r in want]
        elif key == "analyzer_config":
            have, want = _drop_empty(have or {}), _drop_empty(want or {})
        if have != want:
            return True
    return gid not in (stored.get("group_ids") or [])

# Run continuity of the Demo System (DESIGN.md section 5.12): every protected
# action (a tool the enforced data scope has a rule for) must carry the run
# handle or a verified delegation chain, from the development stage on, not only
# once the production default applies. A call without one is refused 428
# RUN_CONTEXT_REQUIRED; the screening agent opens each run with POST /v1/runs
# so every step carries the handle. It is in the contract closure: written only
# when it differs.
RUN_CONTINUITY = "required_for_protected"
#: How long every approval hold waits for the underwriter: a day, so a
#: hold raised in the evening survives until the owner approves the next
#: morning. Set once on the organisation; the AI Systems inherit it (min-wins)
#: and it applies to EVERY hold that names no window of its own — skill runs,
#: application notes, the recommendation band and every hold raised while a
#: drift response has demoted the system to approval_required.
APPROVAL_WINDOW_SECONDS = 86400
# Who decides a held call. In every edition: an administrator with
# tool_approval:manage, in the Admin Console (Mission Control -> Approvals) or
# through the Control Plane (approve.py). The paths below are the admin routes
# both use.
TOOL_APPROVALS_PATH = "/v1/admin/approvals"
# Sign-in of the tenant administrator. Every script starts here.
LOGIN_PATH = "/v1/admin/users/tenant/login"
# ENTERPRISE EDITION ONLY (--portal-approver): the underwriter as a User Portal
# user who decides in the portal's Inbox -> Approvals. The Community gateway
# serves no /v1/portal/* and has no end-user sign-in. Portal approvals are
# scoped by resource-group membership; an end-user group bound to the demo
# system is what makes the screening agent's holds visible to her.
PORTAL_LOGIN_PATH = "/v1/portal/auth/login"
PORTAL_UNDERWRITER_USER = os.environ.get("PORTAL_UNDERWRITER_USER", "underwriter")
# No stock password: taken from the environment, else from a previous run's
# .demo.env, else generated when the user is created (and written to .demo.env).
PORTAL_UNDERWRITER_PASSWORD = os.environ.get("PORTAL_UNDERWRITER_PASSWORD", "")
PORTAL_UNDERWRITER_DISPLAY = "Anna Berg (Underwriter)"
PORTAL_UNDERWRITER_EMAIL = "underwriter@borealis.example"
UNDERWRITER_GROUP_NAME = "borealis-underwriters"
UNDERWRITER_GROUP_DISPLAY = "Borealis Underwriters"
# The second administrator who approves and promotes the AI Systems'
# contracts (step 14). Separation of duty: the person who minted a contract
# draft may not approve or promote it (`403 self_approval_refused`; an
# installation allows that only with BRUTOR_CONTRACT_SELF_APPROVAL_ENABLED,
# off by default), so the tenant administrator mints and `approver`, another
# person, approves and promotes: four eyes on every contract. The same
# `approver` approves the Hello World agent's contract in the Getting Started
# video, so it may exist already (created in the Admin Console): it is then
# used as it is, never changed. Created here, it gets the console dialog's
# default role (Tenant Admin, which holds ai_system_contract:approve). No stock
# password: APPROVER_PASSWORD in this directory's .env, else generated when
# the account is created and written there.
ADMIN_USERS_PATH = "/v1/admin/users/tenant"
ME_PATH = "/v1/admin/users/me"
APPROVER_USER = (os.environ.get("APPROVER_USER") or "").strip() or "approver"
APPROVER_PASSWORD = os.environ.get("APPROVER_PASSWORD", "")
APPROVER_FULL_NAME = "Contract Approver"
APPROVER_EMAIL = "approver@example.com"
APPROVER_PERMISSION = "ai_system_contract:approve"
SELF_APPROVAL_REFUSED = "self_approval_refused"
SKILLS_SERVER_ID = f"system-agent-skill-server-{TENANT_ID}"
SKILLS_CONFIG_ID = f"system-agent-skill-server-config-{TENANT_ID}"


#: The MCP tools the screening agent is granted, by the server that offers
#: each (the `self.ids` key of its server id). An `mcp_tool` grant names the
#: server and the tool (`<server id>/<tool>`): a tool of the same name on
#: another server is not granted.
SCREENING_MCP_TOOLS: Dict[str, Tuple[str, ...]] = {
    "applications_mcp_server_id": (
        "applications_list_pending", "applications_get", "applications_add_note",
        "applications_set_recommendation", "applications_hand_off"),
    "bureau_mcp_server_id": ("bureau_verify_identity", "bureau_get_report"),
    "skills_mcp_server_id": ("skills__list", "skills__load", "skills__run_script"),
}


def acs_catalog_ids(ids: Dict[str, str]) -> Dict[str, str]:
    """The ids the customer's ACS catalog names in braces: the gateway names a tool
    call by the id of its server, skill or agent card (its canonical action)."""
    return {
        APPLICATIONS_MCP_NAME: ids["applications_mcp_server_id"],
        BUREAU_MCP_NAME: ids["bureau_mcp_server_id"],
        SKILL_NAME: ids["skill_id"],
        FRAUD_CARD_NAME: ids["fraud_card_id"],
    }


def acs_refusal(name: str, resp: Any) -> str:
    """Why the Control Plane refused an attachment. A 409 `acs_gateway_impact_unacknowledged`
    names the AI System's tools the catalog does not list: on gateway traffic each of them
    would be refused (`ACS_POLICY_DENIED`), so setup stops here instead."""
    detail = resp.get("detail") if isinstance(resp, dict) else None
    impact = detail.get("gateway_impact") if isinstance(detail, dict) else None
    if isinstance(impact, dict) and impact.get("refused_tools"):
        tools = ", ".join(str(t) for t in impact["refused_tools"])
        return (f"{name} refused: its tool catalog does not list {impact.get('refused_count')} tool(s) of the "
                f"AI System, which the gateway would refuse: {tools}")
    return f"{name} refused: {_short(resp, 500)}"


def mcp_target(server_id: str, tool: str) -> str:
    """The target of an `mcp_tool` grant or an `mcp_input` policy on `tool` of
    the server `server_id`."""
    return f"{server_id}/{tool}"


def screening_mcp_grants(ids: Dict[str, str]) -> List[tuple]:
    """The screening agent's `mcp_tool` allow grants, each on its server."""
    return [("mcp_tool", mcp_target(ids[key], tool), "allow", None)
            for key, tools in SCREENING_MCP_TOOLS.items() for tool in tools]
PUT_INTO_SERVICE = "2026-09-23"

INTENDED_USE = (
    "Pre-screens consumer loan applications for Borealis Consumer Finance AB. "
    "Every ten minutes it picks up new applications from the loan origination "
    "system, verifies the applicant, pulls a credit report, runs a deterministic "
    "affordability check, classifies risk with one model, delegates fraud and "
    "sanctions screening to a second agent, drafts a recommendation and a "
    "customer letter with a stronger model, and records the recommendation back "
    "into the origination system. Any adverse recommendation (a decline) and any "
    "loan over 25,000 EUR is held for a human underwriter before it is recorded."
)
FRAUD_INTENDED_USE = (
    "Fraud and sanctions screening for the Brutor Demo System. Matches the "
    "applicant against a synthetic sanctions list, applies velocity heuristics "
    "to bureau data and asks one model for fraud indicators in the stated loan "
    "purpose. Returns clear, review or hit. Fraud detection is carved out of "
    "Annex III 5(b) (Art 6(3)), so the system is declared minimal risk."
)

NOTICE_TEXT = (
    "You are interacting with an AI system operated by Borealis Consumer Finance AB. "
    "A person reviews every credit decision before it is final."
)

# Every guardrail surface the Control Plane has, in its order. Its surfaces
# map is complete or refused (422 guardrail_surfaces_incomplete, naming the
# missing and the unknown surfaces), so the full map is always sent.
ALL_SURFACES = (
    "chat_input", "chat_output", "embeddings_input",
    "image_gen_input", "image_gen_output",
    "audio_tts_input", "audio_tts_output",
    "audio_stt_input", "audio_stt_output",
    "video_gen_input", "video_gen_output",
    "batch_input", "batch_output", "moderation_input",
    "mcp_input", "mcp_output",
    "skill_input", "skill_output",
    "a2a_inbound", "a2a_outbound",
)

BANNED_WORDS = ["guaranteed approval", "pre-approved", "no credit check"]

ENVELOPE = {
    "max_cost_per_run_usd": 0.50,
    "max_llm_calls_per_run": 6,
    "max_tokens_per_run": 60000,
    "max_delegation_depth_per_run": 2,
    "max_duration_seconds_per_run": 300,
    "max_avg_cost_per_completed_task_usd": 0.15,
    "min_completion_rate": 0.9,
    "max_error_rate": 0.1,
    "max_approval_escalation_rate": 0.5,
}

CHECKS = [
    {
        "name": "Screening run: guardrail fired",
        "description_nl": "A guardrail fired inside a screening run.",
        "expression": "run.guardrail_block_count > 0",
        "severity": "critical",
    },
    {
        "name": "Screening run: delegation deeper than the envelope",
        "description_nl": "A screening run delegated more than two levels deep.",
        "expression": "run.max_delegation_depth > 2",
        "severity": "critical",
    },
    {
        "name": "Screening run: argument policy denial",
        "description_nl": "An argument policy denied a tool call inside a screening run.",
        "expression": "run.policy_denial_count > 0",
        "severity": "warning",
    },
]

EVIDENCE = [
    ("impact_assessment", "FRIA: Brutor Demo System (Art 27)", "fria.md",
     "Fundamental rights impact assessment for the creditworthiness screening system.",
     "Legal & Compliance, Borealis Consumer Finance AB"),
    ("risk_assessment", "Risk management file: Brutor Demo System (Art 9)", "risk-assessment.md",
     "Risk identification, controls and residual risk for the screening system.",
     "Credit Risk, Borealis Consumer Finance AB"),
    ("data_governance", "Data governance statement: Brutor Demo System (Art 10)", "data-governance.md",
     "Data sources, quality, bias review and retention for the screening system.",
     "Data Governance, Borealis Consumer Finance AB"),
    ("eval_report", "Evaluation report: Brutor Demo System (Art 15)", "evaluation-report.md",
     "Accuracy, robustness and oversight-rate evaluation on synthetic data.",
     "Model Validation, Borealis Consumer Finance AB"),
]

def component_version(dist: str) -> str:
    """`project.version` of brutor-demo-system/<dist>/pyproject.toml: the version
    the agent reports (its installed metadata is built from this file). The .NET
    agent has a project file instead: its <Version>, under its <AssemblyName>."""
    path = os.path.join(SYSTEM_ROOT, dist, "pyproject.toml")
    if not os.path.exists(path):
        csproj = [f for f in os.listdir(os.path.join(SYSTEM_ROOT, dist)) if f.endswith(".csproj")]
        if len(csproj) != 1:
            raise ValueError(f"{os.path.join(SYSTEM_ROOT, dist)}: neither a pyproject.toml nor one .csproj")
        with open(os.path.join(SYSTEM_ROOT, dist, csproj[0]), encoding="utf-8") as fh:
            text = fh.read()
        name = re.search(r"<AssemblyName>([^<]+)</AssemblyName>", text)
        version = re.search(r"<Version>([^<]+)</Version>", text)
        if not name or name.group(1) != dist or not version:
            raise ValueError(f"{csproj[0]}: expected AssemblyName {dist!r} and a Version")
        return version.group(1)
    with open(path, "rb") as fh:
        project = tomllib.load(fh).get("project") or {}
    if project.get("name") != dist or not project.get("version"):
        raise ValueError(f"{path}: expected project.name {dist!r} and a project.version")
    return str(project["version"])


# Fallback card if the fraud agent is not reachable during provisioning
# (DESIGN.md section 5.4). The live card is always preferred. Its version is
# the fraud screener's release version, read from the same pyproject.toml the
# served card's version comes from (one source for the release).
FALLBACK_FRAUD_CARD = {
    "name": "Brutor Demo Fraud Screener",
    "description": "Fraud and sanctions screening for consumer loan applications.",
    "version": component_version(FRAUD_DIST),
    "supportedInterfaces": [{
        "url": FRAUD_CONTAINER_URL,
        "protocolBinding": "JSONRPC",
        "protocolVersion": "1.0",
    }],
    "defaultInputModes": ["text"],
    "defaultOutputModes": ["text"],
    "capabilities": {"streaming": False},
    "skills": [{
        "id": FRAUD_CAPABILITY,
        "name": FRAUD_CAPABILITY,
        "description": "Sanctions list match, velocity heuristics and a model read of the loan purpose.",
        "tags": ["fraud", "sanctions", "screening"],
    }],
}

# The gateway's settings of the screener's skill, kept beside the card (the
# card is exactly an A2A v1.0 AgentCard and carries none): its calls carry
# PII, the classification a policy's denied classifications are judged by.
FRAUD_SKILL_SETTINGS = {FRAUD_CAPABILITY: {"data_classification": ["PII"]}}


# --------------------------------------------------------------------------- #
# Output helpers
# --------------------------------------------------------------------------- #
def _settings_differ(stored: Any, wanted: Dict[str, Dict[str, Any]]) -> bool:
    """Whether the stored skill settings lack what the demo sets. The Control
    Plane answers each entry with its defaults filled in (`enabled`), so an
    entry matches when every member the demo sets has its value."""
    if not isinstance(stored, dict) or set(stored) != set(wanted):
        return True
    return any(not isinstance(stored[k], dict) or any(stored[k].get(m) != v for m, v in entry.items())
               for k, entry in wanted.items())


def ok(step: str, ident: Any) -> None:
    print(f"✓ {step}: {ident}")


def warn(step: str, reason: str) -> None:
    print(f"⚠ {step}: {reason}")


def fail(step: str, reason: str) -> None:
    print(f"✗ {step}: {reason}")
    sys.exit(1)


def section(title: str) -> None:
    print(f"\n== {title}")


# --------------------------------------------------------------------------- #
# HTTP client
# --------------------------------------------------------------------------- #
class Client:
    """Small requests wrapper. Returns (status, json_or_text); raises StepError
    on any status outside 2xx unless it is listed in `tolerate`."""

    def __init__(self, base: str, timeout: int = 60):
        self.base = base.rstrip("/")
        self.timeout = timeout
        self.token: Optional[str] = None
        self.step = "http"
        self.session = requests.Session()

    def request(self, method: str, path: str, body: Any = None, params: Optional[dict] = None,
                tolerate: Iterable[int] = (), headers: Optional[Dict[str, str]] = None) -> Tuple[int, Any]:
        url = path if path.startswith("http") else self.base + path
        headers = {"Accept": "application/json", **(headers or {})}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            resp = self.session.request(method, url, json=body, params=params,
                                        headers=headers, timeout=self.timeout)
        except requests.RequestException as exc:
            raise StepError(self.step, f"cannot reach {url}: {exc}")
        try:
            data = resp.json() if resp.content else None
        except ValueError:
            data = resp.text
        if resp.status_code >= 400 and resp.status_code not in tolerate:
            raise StepError(self.step, f"{method} {path} -> HTTP {resp.status_code}: {_short(data)}")
        return resp.status_code, data

    def get(self, path, params=None, tolerate=()):
        return self.request("GET", path, params=params, tolerate=tolerate)

    def post(self, path, body=None, params=None, tolerate=(), headers=None):
        return self.request("POST", path, body=body, params=params, tolerate=tolerate, headers=headers)

    def put(self, path, body=None, params=None, tolerate=()):
        return self.request("PUT", path, body=body, params=params, tolerate=tolerate)

    def patch(self, path, body=None, params=None, tolerate=()):
        return self.request("PATCH", path, body=body, params=params, tolerate=tolerate)


def admin_login(cp: "Client") -> None:
    """Sign the client in as the tenant administrator (setup.py, verify.py and
    approve.py all act as this one account). Refuses, by name, when no
    password is configured: there is no stock password to fall back on."""
    cp.step = "login"
    if not ADMIN_PASSWORD:
        raise StepError("login", NO_ADMIN_PASSWORD)
    status, resp = cp.post(LOGIN_PATH, {
        "username": ADMIN_USER, "password": ADMIN_PASSWORD, "tenant_id": TENANT_ID,
    }, tolerate=(401, 403))
    if status != 200 or not isinstance(resp, dict) or not resp.get("access_token"):
        hint = (f" (the password came from {ADMIN_PASSWORD_SOURCE}; if it was changed in the Admin Console, "
                "set ADMIN_PASSWORD)") if status == 401 else ""
        raise StepError("login", f"HTTP {status}: {_short(resp)}{hint}")
    cp.token = resp["access_token"]


def _short(data: Any, limit: int = 400) -> str:
    text = json.dumps(data) if not isinstance(data, str) else data
    return text if len(text) <= limit else text[:limit] + "..."


def listing(resp: Any, *keys: str) -> List[dict]:
    """Normalise {key: [...]} / {key: {id: row}} / [...] into a list of rows."""
    if isinstance(resp, list):
        return [r for r in resp if isinstance(r, dict)]
    if isinstance(resp, dict):
        for key in keys:
            value = resp.get(key)
            if isinstance(value, list):
                return [r for r in value if isinstance(r, dict)]
            if isinstance(value, dict):
                return [r for r in value.values() if isinstance(r, dict)]
    return []


def find(rows: Iterable[dict], **match: Any) -> Optional[dict]:
    for row in rows:
        if all(row.get(k) == v for k, v in match.items()):
            return row
    return None


def server_row(resp: Any) -> dict:
    """An MCP server as the Control Plane answers GET and PATCH /v1/admin/mcp-servers/{id}:
    the row under `server` ({} when the answer holds none)."""
    row = resp.get("server") if isinstance(resp, dict) else None
    return row if isinstance(row, dict) else {}


def ident(resp: Any, *nested: str) -> Optional[str]:
    """The id of a create response: top-level `id` or nested under a key."""
    if not isinstance(resp, dict):
        return None
    if resp.get("id"):
        return resp["id"]
    for key in nested:
        inner = resp.get(key)
        if isinstance(inner, dict) and inner.get("id"):
            return inner["id"]
    return None


def generate_password() -> str:
    """A fresh password for an account this script creates (upper, lower,
    digit and punctuation, 24 characters). Never a fixed one."""
    import secrets
    return f"Uw{secrets.token_hex(10)}-9a"


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        h.update(fh.read())
    return h.hexdigest()


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# --------------------------------------------------------------------------- #
# Proof of possession: the agents' forms, the running gateway's configuration
# --------------------------------------------------------------------------- #
def agent_credential(label: str) -> str:
    """BRUTOR_CREDENTIAL of an agent's container: its proof-of-possession form
    (`dpop`, `mtls`), or `api_key` in the development-stage walkthrough."""
    return "api_key" if DEMO_AUTH == "api_key" else AGENT_FORMS[label]["credential"]


def docker_lines(args: List[str]) -> List[str]:
    """The output lines of a docker CLI command; StepError when docker cannot be asked."""
    try:
        done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=30, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise StepError("preflight.docker", f"docker cannot be asked ({exc}): setup reads the running gateway's "
                                            "configuration from its container")
    if done.returncode != 0:
        raise StepError("preflight.docker", f"docker {' '.join(args[:2])} failed: {done.stderr.strip()[:300]}")
    return [line for line in done.stdout.splitlines() if line.strip()]


def core_container() -> str:
    """The running Core Gateway on BRUTOR_NETWORK, by its Compose service name."""
    found = docker_lines(["ps", "--filter", f"network={BRUTOR_NETWORK}",
                          "--filter", "label=com.docker.compose.service=core", "--format", "{{.ID}}"])
    if not found:
        raise StepError("preflight.gateway_container", (
            f"no running Core Gateway (Compose service `core`) on the docker network {BRUTOR_NETWORK}: start "
            "Brutor Agent Control with ./docker-start.sh --with-spire --with-mtls, or set BRUTOR_NETWORK"))
    return found[0]


def container_env(container: str, names: Iterable[str]) -> Dict[str, str]:
    """The values of `names` in the container's environment, and nothing else:
    the template keeps every other variable (secrets among them) inside docker."""
    wanted = list(names)
    test = " ".join(f'(eq (index (split . "=") 0) "{n}")' for n in wanted)
    template = "{{range .Config.Env}}{{if or " + test + " false}}{{println .}}{{end}}{{end}}"
    out: Dict[str, str] = {}
    for line in docker_lines(["inspect", "--format", template, container]):
        name, _, value = line.partition("=")
        if name in wanted:
            out[name] = value
    return out


def container_ips(name: str) -> List[str]:
    """The addresses of a running container on BRUTOR_NETWORK ([] when it does not run)."""
    try:
        lines = docker_lines(["inspect", "--format",
                              "{{range $n, $c := .NetworkSettings.Networks}}{{println $n $c.IPAddress}}{{end}}", name])
    except StepError:
        return []
    return [line.split()[1] for line in lines if len(line.split()) == 2 and line.split()[0] == BRUTOR_NETWORK]


def allow_list_admits(entries: Iterable[str], host: str, addresses: Any = lambda _host: []) -> bool:
    """Whether BRUTOR_OUTBOUND_ALLOW_HOSTS (`entries`) admits `host`, as the
    gateway reads it: a host name (case and a trailing dot ignored),
    `*.domain` (the domain and every name below it), or an IP address or CIDR
    range containing one of the host's addresses (`addresses(host)`, asked
    only when the list has such an entry)."""
    h = host.strip().rstrip(".").lower()
    networks = []
    for raw in entries:
        entry = raw.strip().rstrip(".").lower()
        if not entry:
            continue
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
            continue
        except ValueError:
            pass
        if entry.startswith("*."):
            suffix = entry[2:]
            if h == suffix or h.endswith("." + suffix):
                return True
        elif h == entry:
            return True
    if not networks:
        return False
    for address in addresses(host):
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            continue
        if any(ip in n for n in networks):
            return True
    return False


BUNDLE_ERROR_HINTS = {
    "outbound": ("the gateway's outbound policy refused it: BRUTOR_OUTBOUND_ALLOW_HOSTS must list "
                 "brutor-demo-spire-server"),
    "tls": ("its certificate did not verify: it must be signed by Brutor Agent Control's installation CA "
            "(./demo.sh spire signs it)"),
    "connect": "the gateway cannot reach it: is the demo's SPIRE Server running (./demo.sh spire)?",
}


def bundle_failure_text(status: int, last: Any) -> str:
    """Why the gateway does not serve the demo's trust bundle, from the status route's answer."""
    if status == 503:
        return ("the gateway could not be asked for the trust bundle's state (HTTP 503): is the Core Gateway "
                "running and reachable from the Control Plane?")
    if not isinstance(last, dict):
        return f"no trust bundle state (HTTP {status}): {_short(last, 300)}"
    lines = [f"the gateway does not serve the trust bundle of {SPIRE_TRUST_DOMAIN} within "
             f"{BUNDLE_WAIT_SECONDS} s: state {last.get('state')}"]
    for source in last.get("sources") or []:
        if not isinstance(source, dict):
            continue
        code = str(source.get("last_error") or "")
        hint = next((text for key, text in BUNDLE_ERROR_HINTS.items() if key in code), "")
        lines.append(f"source {source.get('label') or source.get('id')}: {source.get('state')}"
                     + (f", last error {code}" if code else "") + (f" ({hint})" if hint else ""))
    return "; ".join(lines)


def plus_days_iso(days: int) -> str:
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=days)).replace(
        microsecond=0).isoformat().replace("+00:00", "Z")


# --------------------------------------------------------------------------- #
# Declared outcomes: the agents' own catalogue files are the source
# --------------------------------------------------------------------------- #
OUTCOME_FILES = {
    SCREENING_DIST: os.path.join(SYSTEM_ROOT, SCREENING_DIST, "screening_agent", "outcomes.json"),
    FRAUD_DIST: os.path.join(SYSTEM_ROOT, FRAUD_DIST, "fraud_screener", "outcomes.json"),
}


def outcome_document(dist: str) -> Dict[str, Any]:
    """The agent package's outcomes.json: {"outcomes": [...], "dependencies"?: [...]}.
    The same file the agent validates what it sends against."""
    with open(OUTCOME_FILES[dist], encoding="utf-8") as fh:
        doc = json.load(fh)
    if not isinstance(doc, dict) or not isinstance(doc.get("outcomes"), list) or not doc["outcomes"]:
        raise ValueError(f"{OUTCOME_FILES[dist]}: expected a non-empty \"outcomes\" list")
    return doc


def outcome_catalogue(dist: str) -> List[Dict[str, Any]]:
    """The catalogue PUT for the agent's AI System (spec section 5), verbatim."""
    return outcome_document(dist)["outcomes"]


def expected_delegate_outcomes(caller: str, delegate: str) -> List[str]:
    """The dependency's expected_outcomes, sorted, from the caller's file."""
    for dep in outcome_document(caller).get("dependencies") or []:
        if dep.get("delegate") == delegate:
            return sorted(dep.get("expected_outcomes") or [])
    raise ValueError(f"{OUTCOME_FILES[caller]}: no dependency on {delegate}")


def _drop_empty(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _drop_empty(v) for k, v in value.items() if v not in (None, "", [], {})}
    return value


def normalize_catalogue(catalogue: Any) -> List[Dict[str, Any]]:
    """Order- and default-insensitive form for comparing the stored catalogue
    with the file: outcomes and variants sorted by id, capability lists sorted,
    empty optional fields dropped (the Control Plane may echo them as null)."""
    out = []
    for outcome in catalogue if isinstance(catalogue, list) else []:
        if not isinstance(outcome, dict):
            continue
        o = _drop_empty(dict(outcome))
        if isinstance(o.get("expect"), dict):
            o["expect"] = {k: sorted(v) if isinstance(v, list) else v for k, v in o["expect"].items()}
        variants = []
        for v in o.get("variants") or []:
            v = _drop_empty(dict(v))
            if isinstance(v.get("expect"), dict):
                v["expect"] = {k: sorted(x) if isinstance(x, list) else x for k, x in v["expect"].items()}
            variants.append(v)
        if variants:
            o["variants"] = sorted(variants, key=lambda v: v.get("id", ""))
        out.append(o)
    return sorted(out, key=lambda o: o.get("id", ""))


def _stored_catalogue(resp: Any) -> Any:
    """GET/PUT .../outcomes answer {"ai_system_id", "outcomes"}; a bare list is tolerated."""
    return resp.get("outcomes") if isinstance(resp, dict) else resp


def implementation_declaration(dist: str) -> Dict[str, Any]:
    """The identity's implementation fields: the name the
    software must declare, the one approved version (the current release), and
    require_release so a call without a release is a finding."""
    return {
        "implementation_name": dist,
        "approved_versions": [component_version(dist)],
        "require_release": True,
    }


# --------------------------------------------------------------------------- #
# .demo.env
# --------------------------------------------------------------------------- #
def _b64url(raw: bytes) -> str:
    import base64
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def new_basis_seed() -> str:
    """A fresh demo Ed25519 seed (32 random bytes, base64url). Never printed."""
    return _b64url(os.urandom(32))


def _valid_basis_seed(seed: Any) -> bool:
    import base64
    if not isinstance(seed, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", seed):
        return False
    try:
        return len(base64.urlsafe_b64decode(seed + "=")) == 32
    except ValueError:
        return False


def basis_signing_jwk(seed: str, kid: str = BASIS_SIGNING_KID) -> Dict[str, str]:
    """The public JWK of the seed's Ed25519 key, as the card's `outcome_signing_jwks` wants it
    (exactly kty, crv, kid, x, optional alg and use: no private member)."""
    import base64
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.from_private_bytes(base64.urlsafe_b64decode(seed + "="))
    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return {"kty": "OKP", "crv": "Ed25519", "kid": kid, "x": _b64url(public), "alg": "EdDSA", "use": "sig"}


def read_demo_env() -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not os.path.exists(DEMO_ENV_FILE):
        return out
    with open(DEMO_ENV_FILE, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            out[key.strip()] = value.strip().strip('"').strip("'")
    return out


def write_demo_env(values: Dict[str, str]) -> None:
    lines = ["# Written by brutor-demo-setup/setup.py. Read by docker-compose.yml (env_file)."]
    for key in sorted(values):
        lines.append(f"{key}={values[key]}")
    with open(DEMO_ENV_FILE, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    try:
        os.chmod(DEMO_ENV_FILE, 0o600)
    except OSError:
        pass


def set_env_value(path: str, key: str, value: str) -> None:
    """Set KEY=value in an env file (this directory's .env): the line that
    sets it is replaced, else one is appended; every other line is kept as
    it is. Created with mode 600 when missing. The value is never printed."""
    lines: List[str] = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    pattern = re.compile(rf"^\s*(export\s+)?{re.escape(key)}\s*=")
    done = False
    for i, line in enumerate(lines):
        if pattern.match(line):
            lines[i] = f"{key}={value}"
            done = True
    if not done:
        lines.append(f"{key}={value}")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    os.chmod(path, 0o600)  # it holds a password now, whatever mode it had


# --------------------------------------------------------------------------- #
# Provisioner
# --------------------------------------------------------------------------- #
def _capability_row(tool: str) -> Dict[str, Any]:
    """One capability-filter row: every tool enabled. No per-tool
    approval_timeout_seconds: every hold takes the organisation's approval
    window (APPROVAL_WINDOW_SECONDS). A per-tool window would override
    it in both directions — one statement of the window, not two that can
    diverge."""
    return {"capability_type": "tool", "capability_name": tool, "access": "enabled"}


class Provisioner:
    # Set from the command line (main); the defaults are the plain run.
    enforce_consumption = False
    require_hooks = False

    def __init__(self, residency: bool, skip_lifecycle: bool, portal_approver: bool = False):
        self.cp = Client(CP_URL)
        self.raw = Client(GW_URL, timeout=15)   # unauthenticated reads (health, well-known)
        self.residency = residency
        self.skip_lifecycle = skip_lifecycle
        self.portal_approver = portal_approver
        self.env = read_demo_env()
        self.ids: Dict[str, Any] = {}
        self.containers_up = {"applications": False, "bureau": False, "fraud": False}
        # Enterprise Edition runtime hooks: decided in preflight.
        self.runtime_hooks = False

    # -- helpers ------------------------------------------------------------
    def step(self, name: str) -> None:
        self.cp.step = name
        self.raw.step = name

    def groups(self) -> List[dict]:
        _, resp = self.cp.get("/v1/admin/resource-groups")
        return listing(resp, "groups")

    # -- 0. login -----------------------------------------------------------
    def login(self) -> None:
        self.step("login")
        admin_login(self.cp)
        ok("login", f"{ADMIN_USER} @ {TENANT_ID} ({CP_URL})")

    # -- 1. preflight -------------------------------------------------------
    def preflight(self) -> None:
        section("1. Preflight")
        self.step("preflight")
        status, _ = self.cp.get("/health", tolerate=(404, 500, 503))
        if status >= 400:
            raise StepError("preflight", f"Control Plane {CP_URL}/health -> HTTP {status}")
        ok("preflight.control_plane", CP_URL)

        status, _ = self.raw.get("/health", tolerate=(404, 500, 503))
        if status >= 400:
            raise StepError("preflight", f"gateway {GW_URL}/health -> HTTP {status}")
        ok("preflight.gateway", GW_URL)

        status, keys = self.raw.get("/.well-known/brutor-evidence-keys.json", tolerate=(404, 500, 503))
        active = [k for k in listing(keys, "keys") if k.get("status") == "active"]
        if status == 200 and active:
            ok("preflight.evidence_keys", f"{len(active)} active signing key(s)")
        else:
            warn("preflight.evidence_keys",
                 "no active evidence signing key: evidence sealing is off. Brutor Agent Control "
                 "needs BRUTOR_EVIDENCE_SIGNING_KEY in its .env (the download has it; "
                 "./docker-start.sh generates it for a clone).")

        if self.portal_approver:
            self.require_portal()
        self.runtime_hooks = self.detect_runtime_hooks()

        self.outbound_preflight()

        for label, url in (("applications", APPLICATIONS_HOST_URL),
                           ("bureau", BUREAU_HOST_URL),
                           ("fraud", FRAUD_HOST_URL)):
            try:
                resp = requests.get(url.rstrip("/") + "/health", timeout=5)
                up = resp.status_code == 200
            except requests.RequestException:
                up = False
            self.containers_up[label] = up
            if up:
                ok(f"preflight.{label}", url)
            else:
                warn(f"preflight.{label}",
                     f"{url}/health not reachable from the host; tool discovery / card fetch "
                     "will degrade (run `demo.sh up` so the containers start first)")

    def require_portal(self) -> None:
        """--portal-approver needs the User Portal, which only the Enterprise
        Edition gateway serves. Asked before anything is created: a Community
        gateway has no /v1/portal/* route at all and answers 404, an
        Enterprise one refuses the empty sign-in (400/401/422). The tenant is
        named in the header because the gateway resolves the tenant before it
        routes: without one, an unknown path is refused for the missing
        tenant and would not be told apart from a refused sign-in."""
        self.step("preflight.portal")
        status, _ = self.raw.post(PORTAL_LOGIN_PATH, {}, tolerate=range(400, 500),
                                  headers={"X-Tenant-ID": TENANT_ID})
        if status == 404:
            raise StepError("preflight.portal",
                            f"--portal-approver needs the User Portal, an Enterprise Edition feature: "
                            f"{GW_URL}{PORTAL_LOGIN_PATH} answered 404, so this gateway is the Community "
                            "Edition. Run without --portal-approver: held decisions are then decided in the "
                            "Admin Console (Mission Control -> Approvals) or with ./demo.sh approve")
        ok("preflight.portal", f"the gateway serves the User Portal API (HTTP {status} on an empty sign-in)")

    def detect_runtime_hooks(self) -> bool:
        """Whether the Control Plane serves the runtime hooks routes, which only
        the Enterprise Edition does: 200 there is an Enterprise stack, 404 a
        Community one. Anything else (no licence, no permission) stops setup:
        an Enterprise stack that refuses is not read as a Community one."""
        self.step("preflight.runtime_hooks")
        status, _ = self.cp.get(f"{RUNTIME_HOOKS_PREFIX}/argument-policies", tolerate=range(400, 600))
        if status == 404:
            ok("preflight.runtime_hooks", "not served (Community Edition): the letter tool is not set up")
            return False
        if status != 200:
            raise StepError("preflight.runtime_hooks",
                            f"{CP_URL}{RUNTIME_HOOKS_PREFIX} answered HTTP {status}: the Enterprise Edition's "
                            "runtime hooks need a valid licence and the runtime_hooks:manage permission")
        ok("preflight.runtime_hooks", "served (Enterprise Edition): the letter tool is set up in step 11e")
        return True

    # -- 2. models ----------------------------------------------------------
    def models(self) -> None:
        section("2. Models")
        self.step("models")
        _, resp = self.cp.get("/v1/admin/llms")
        rows = listing(resp, "models")

        def lookup(name: str) -> Optional[dict]:
            enabled = [r for r in rows if r.get("model_name") == name and r.get("enabled", True)]
            return enabled[0] if enabled else find(rows, model_name=name)

        for role, name in (("classifier", CLASSIFIER_MODEL), ("drafter", DRAFTER_MODEL)):
            row = lookup(name)
            if not row:
                row = self._import_from_catalog(name)
                if row:
                    rows.append(row)
            if not row:
                raise StepError("models", f"{role} model '{name}' is not configured and not in the catalog")
            mid = row["id"]
            provider = (row.get("provider") or "").lower()
            key = OPENAI_API_KEY if "openai" in provider else (ANTHROPIC_API_KEY if "anthropic" in provider else "")
            if key:
                self.cp.patch(f"/v1/admin/llms/{mid}", {"api_key": key}, tolerate=(400, 422))
                ok(f"models.{role}", f"{name} ({mid}) provider key set")
            else:
                warn(f"models.{role}", f"{name} ({mid}) no provider key given; existing key kept")
            if not row.get("enabled", True):
                self.cp.patch(f"/v1/admin/llms/{mid}", {"enabled": True}, tolerate=(400, 422))
            self.ids[f"{role}_model_id"] = mid
            self.ids[f"{role}_model_name"] = name
            # Some catalog models (gpt-5.5 as shipped) carry the capability
            # flag `requires_responses_api`; the core then refuses chat
            # completions with 400 and points at /v1/proxy/llm/responses
            # (the Core Gateway's LLM route). Tell the agent which
            # API to use per model instead of letting it discover that live.
            caps = row.get("capabilities") if isinstance(row.get("capabilities"), dict) else {}
            api = "responses" if caps.get("requires_responses_api") else "chat"
            self.ids[f"{role}_api"] = api
            ok(f"models.{role}", f"{name} uses the {api} API"
               + (" (requires_responses_api)" if api == "responses" else ""))

    def _import_from_catalog(self, model_name: str) -> Optional[dict]:
        _, cat = self.cp.get("/v1/admin/llm-catalog", tolerate=(404,))
        entry = find(listing(cat, "catalog", "items"), model_name=model_name)
        if not entry:
            return None
        provider = (entry.get("provider_key") or "").lower()
        key = OPENAI_API_KEY if "openai" in provider else (ANTHROPIC_API_KEY if "anthropic" in provider else "")
        if "anthropic" in provider and not ANTHROPIC_API_KEY:
            warn("models.import", f"{model_name} is an Anthropic model and ANTHROPIC_API_KEY is not set; skipped")
            return None
        body: Dict[str, Any] = {"name": model_name, "enabled": True}
        if key:
            body["api_key"] = key
        status, resp = self.cp.post(f"/v1/admin/llm-catalog/{entry['id']}/import", body, tolerate=(409,))
        if status == 409:
            _, again = self.cp.get("/v1/admin/llms")
            return find(listing(again, "models"), model_name=model_name)
        row = resp.get("model") if isinstance(resp, dict) and isinstance(resp.get("model"), dict) else resp
        ok("models.import", f"{model_name} imported from the catalog ({ident(row)})")
        return row if isinstance(row, dict) else None

    # -- 3. org unit --------------------------------------------------------
    def org_unit(self) -> None:
        section("3. Organisation unit")
        self.step("org_unit")
        existing = find(self.groups(), name=ORG_NAME)
        if existing:
            gid = existing["id"]
            ok("org_unit", f"{ORG_DISPLAY} ({gid})")
        else:
            status, resp = self.cp.post("/v1/admin/resource-groups", {
                "name": ORG_NAME, "display_name": ORG_DISPLAY,
                "description": "Fictional EU consumer lender (Stockholm). Parent of the demo AI Systems; "
                               "carries the company-wide model, limits and baseline guardrails.",
                "group_type": "organization", "inherit_resources": False,
                "owner": "Group Risk Office",
            }, tolerate=(409,))
            gid = ident(resp, "group") or (find(self.groups(), name=ORG_NAME) or {}).get("id")
            if not gid:
                raise StepError("org_unit", f"could not resolve {ORG_NAME} after create (HTTP {status})")
            ok("org_unit", f"{ORG_DISPLAY} ({gid}) created")
        self.ids["org_group_id"] = gid
        self._org_resources(gid)

    def _org_resources(self, gid: str) -> None:
        """Company-wide resources the AI Systems inherit: the classifier model
        and the org-level LLM / MCP ceilings. Children tighten these, never
        widen them (limits compose restrictively; resources additively)."""
        self.step("org_unit.model")
        mid, name = self.ids["classifier_model_id"], self.ids["classifier_model_name"]
        status, _ = self.cp.post(f"/v1/admin/resource-groups/{gid}/llm-models",
                                 {"llm_model_id": mid, "portal_visible": False}, tolerate=(400, 409))
        ok("org_unit.model", f"{name} -> {ORG_NAME} ({'already bound' if status in (400, 409) else 'bound'})")

        self.step("org_unit.limits")
        self.cp.patch(f"/v1/admin/resource-groups/{gid}/llm-global-limits", {"llm_global_limits": {
            "budget": {"daily_limit_usd": 50.0, "monthly_limit_usd": 1000.0,
                       "daily_warning_percent": 80, "monthly_warning_percent": 80},
            "throughput": {"max_requests_per_minute": 120},
            "concurrency": {"max_concurrent": 4},
        }}, tolerate=(400, 422))
        ok("org_unit.limits.llm", "budget 50/day 1000/month USD (warn 80%), 120 rpm, concurrency 4")
        self.cp.patch(f"/v1/admin/resource-groups/{gid}/mcp-global-limits", {"mcp_global_limits": {
            "frequency": {"max_calls_per_hour": 2000},
        }}, tolerate=(400, 422))
        ok("org_unit.limits.mcp", "2000 calls/hour")

        self._approval_window(gid)

    def _approval_window(self, gid: str) -> None:
        """Every hold waits a day for the underwriter. On the org, so
        both AI Systems inherit it and neither can lengthen it."""
        self.step("org_unit.approval_window")
        _, resp = self.cp.put(f"/v1/admin/resource-groups/{gid}/approval-window",
                              {"approval_window_seconds": APPROVAL_WINDOW_SECONDS})
        effective = resp.get("effective_seconds") if isinstance(resp, dict) else None
        if effective != APPROVAL_WINDOW_SECONDS:
            raise StepError("org_unit.approval_window",
                            f"the Control Plane did not keep the window: {_short(resp, 200)}")
        ok("org_unit.approval_window", f"{APPROVAL_WINDOW_SECONDS // 3600} h for every hold (inherited by the AI Systems)")

    # -- 4. AI systems ------------------------------------------------------
    def ai_systems(self) -> None:
        section("4. AI Systems")
        parent = self.ids["org_group_id"]
        specs = [
            ("demo", DEMO_SYSTEM_NAME, {
                "name": DEMO_SYSTEM_NAME, "display_name": DEMO_SYSTEM_DISPLAY,
                "description": "Governed loan pre-screening agent (LangGraph). High-risk under Annex III 5(b).",
                "group_type": "ai_system", "system_kind": "agent",
                "parent_group_id": parent, "inherit_resources": True,
                "owner": DEMO_OWNER, "intended_use": INTENDED_USE,
                # Its only caller is its own member agent, which the platform
                # judges on implementation and release, never as a
                # client label. Declared explicitly empty so a re-run sets the
                # field, whatever it held.
                "intended_client_labels": [],
                "eu_ai_act_risk_tier": "high", "eu_ai_act_role": "provider_and_deployer",
                "sensitive_data": True, "autonomy_level": "autonomous",
            }),
            ("fraud", FRAUD_SYSTEM_NAME, {
                "name": FRAUD_SYSTEM_NAME, "display_name": FRAUD_SYSTEM_DISPLAY,
                "description": "A2A remote agent: fraud and sanctions screening. Minimal risk (fraud carve-out).",
                "group_type": "ai_system", "system_kind": "agent",
                "parent_group_id": parent, "inherit_resources": True,
                "owner": FRAUD_OWNER, "intended_use": FRAUD_INTENDED_USE,
                # Typed: the caller is an AI System, so it is
                # declared by id once the demo system exists (see the loop).
                "intended_client_systems": None,
                # …and it serves no non-system clients. Declared explicitly so
                # a re-run converges the field (an omitted key is never
                # compared, so a stale label would survive forever).
                "intended_client_labels": [],
                "eu_ai_act_risk_tier": "minimal", "eu_ai_act_role": "provider_and_deployer",
                "sensitive_data": True, "autonomy_level": "autonomous",
            }),
        ]
        for label, name, body in specs:
            self.step(f"ai_system.{label}")
            if label == "fraud":
                body["intended_client_systems"] = [self.ids["demo_group_id"]]
            rows = self.groups()
            existing = find(rows, name=name)
            if existing:
                gid = existing["id"]
                # Converge the declarations (only the ones that differ, so an
                # unchanged system does not drift its contract on a re-run).
                delta = {k: body[k] for k in ("owner", "intended_use", "intended_client_labels",
                                              "intended_client_systems",
                                              "eu_ai_act_risk_tier", "eu_ai_act_role",
                                              "sensitive_data", "autonomy_level", "system_kind")
                         if k in body and existing.get(k) != body[k]}
                if existing.get("parent_group_id") != parent:
                    delta["parent_group_id"] = parent
                # Inherit the org's model, limits and baseline guardrails (the
                # API field is inherit_resources; the column is inherit_from_parent).
                if existing.get("inherit_resources") is not True:
                    delta["inherit_resources"] = True
                if delta:
                    self.cp.patch(f"/v1/admin/resource-groups/{gid}", delta, tolerate=(400, 409, 422))
                    ok(f"ai_system.{label}", f"{name} ({gid}) converged {sorted(delta)}")
                else:
                    ok(f"ai_system.{label}", f"{name} ({gid})")
            else:
                status, resp = self.cp.post("/v1/admin/resource-groups", body, tolerate=(409,))
                gid = ident(resp, "group") or (find(self.groups(), name=name) or {}).get("id")
                if not gid:
                    raise StepError(f"ai_system.{label}", f"could not resolve {name} after create (HTTP {status})")
                ok(f"ai_system.{label}", f"{name} ({gid}) created")
            self.ids[f"{label}_group_id"] = gid

        # Post-create PATCH-only fields on the demo system.
        self.step("ai_system.demo.runtime")
        gid = self.ids["demo_group_id"]
        _, cur = self.cp.get(f"/v1/admin/resource-groups/{gid}")
        cur = cur if isinstance(cur, dict) else {}
        patch: Dict[str, Any] = {}
        if cur.get("run_idle_timeout_seconds") != 300:
            patch["run_idle_timeout_seconds"] = 300
        want_a2a = {"chain": {"max_delegation_depth": 2}}
        if (cur.get("a2a_global_limits") or {}).get("chain", {}).get("max_delegation_depth") != 2:
            patch["a2a_global_limits"] = want_a2a
        if patch:
            self.cp.patch(f"/v1/admin/resource-groups/{gid}", patch, tolerate=(400, 422))
            ok("ai_system.demo.runtime", f"run_idle_timeout_seconds=300, max_delegation_depth=2 set")
        else:
            ok("ai_system.demo.runtime", "run_idle_timeout_seconds=300, max_delegation_depth=2")

    # -- 5. bind models -----------------------------------------------------
    def bind_models(self) -> None:
        section("5. Bind models")
        self.step("bind_models")
        cls_id, cls_name = self.ids["classifier_model_id"], self.ids["classifier_model_name"]
        drf_id, drf_name = self.ids["drafter_model_id"], self.ids["drafter_model_name"]

        # Only the drafter is bound directly, and only to the demo system. The
        # classifier comes from the org group through inheritance, which the
        # read-back below confirms.
        gid = self.ids["demo_group_id"]
        status, _ = self.cp.post(f"/v1/admin/resource-groups/{gid}/llm-models",
                                 {"llm_model_id": drf_id, "portal_visible": False}, tolerate=(400, 409))
        ok("bind_models", f"{drf_name} -> demo ({'already bound' if status in (400, 409) else 'bound'})")

        for label in ("demo", "fraud"):
            gid = self.ids[f"{label}_group_id"]
            _, eff = self.cp.get(f"/v1/admin/resource-groups/{gid}/effective-llm-models", tolerate=(404,))
            eff = eff if isinstance(eff, dict) else {}
            inherited = [m.get("model_name") for m in eff.get("inherited_models") or []]
            direct = [m.get("model_name") for m in eff.get("direct_models") or []]
            if cls_name in inherited:
                ok(f"bind_models.{label}.effective", f"direct {direct or '[]'}, inherited {inherited}")
            else:
                warn(f"bind_models.{label}.effective",
                     f"{cls_name} is not inherited (direct {direct}, inherited {inherited}); "
                     "check inherit_resources on the system and the org binding")

    # -- 6. MCP servers -----------------------------------------------------
    def mcp_servers(self) -> None:
        section("6. MCP servers")
        gid = self.ids["demo_group_id"]
        specs = [
            ("applications", APPLICATIONS_MCP_NAME, APPLICATIONS_CONTAINER_URL,
             "Loan origination system (mock): pending applications, records, notes, recommendations."),
            ("bureau", BUREAU_MCP_NAME, BUREAU_CONTAINER_URL,
             "Credit bureau (mock): identity verification and credit report."),
        ]
        for label, name, base_url, description in specs:
            self.step(f"mcp.{label}")
            _, resp = self.cp.get("/v1/admin/mcp-servers")
            existing = find(listing(resp, "servers"), name=name)
            if existing:
                sid = existing["id"]
                if existing.get("base_url") != base_url:
                    self.cp.patch(f"/v1/admin/mcp-servers/{sid}", {"base_url": base_url}, tolerate=(400, 409, 422))
                ok(f"mcp.{label}", f"{name} ({sid})")
            else:
                status, resp = self.cp.post("/v1/admin/mcp-servers", {
                    "name": name, "description": description, "base_url": base_url,
                    "mcp_endpoint_path": "/mcp", "auth_type": "none", "enabled": True,
                    "region": "eu-west-1",
                }, tolerate=(409,))
                sid = ident(resp, "server")
                if not sid:
                    _, again = self.cp.get("/v1/admin/mcp-servers")
                    sid = (find(listing(again, "servers"), name=name) or {}).get("id")
                if not sid:
                    raise StepError(f"mcp.{label}", f"could not resolve {name} after create (HTTP {status})")
                ok(f"mcp.{label}", f"{name} ({sid}) created -> {base_url}/mcp")
            self.ids[f"{label}_mcp_server_id"] = sid
            self._ensure_region(label, sid)
            cfg = self._ensure_server_config(label, sid, name, gid)
            self.ids[f"{label}_server_config_id"] = cfg
            self._discover_and_enable(label, sid, cfg, gid)

        self.bind_skills_server(gid)

    def bind_skills_server(self, gid: str) -> None:
        """Bind the Agent Skills system server's config to the demo system. MCP
        servers are denied by default: without this binding the agent reaches
        no skill, so a missing config stops the setup."""
        self.step("mcp.skills")
        status, _ = self.cp.post(f"/v1/admin/resource-groups/{gid}/server-configs",
                                 {"server_config_id": SKILLS_CONFIG_ID}, tolerate=(400, 404, 409))
        if status == 404:
            raise StepError("mcp.skills", f"{SKILLS_CONFIG_ID} not found: the installation seeds it for every "
                                          "tenant; without it the agent cannot reach skills__run_script")
        ok("mcp.skills", f"{SKILLS_SERVER_ID} config bound to demo system")
        self.ids["skills_mcp_server_id"] = SKILLS_SERVER_ID

    def _ensure_region(self, label: str, sid: str) -> None:
        """`region` is a column on mcp_servers but not a field of the create or
        update request models, so the create above cannot set it. Try a PATCH
        (harmless if ignored), then read back and say what happened."""
        _, detail = self.cp.get(f"/v1/admin/mcp-servers/{sid}", tolerate=(404,))
        row = detail.get("server") if isinstance(detail, dict) and isinstance(detail.get("server"), dict) else detail
        region = (row or {}).get("region") if isinstance(row, dict) else None
        if region == "eu-west-1":
            ok(f"mcp.{label}.region", "eu-west-1")
            return
        self.cp.patch(f"/v1/admin/mcp-servers/{sid}", {"region": "eu-west-1"}, tolerate=(400, 409, 422))
        _, detail = self.cp.get(f"/v1/admin/mcp-servers/{sid}", tolerate=(404,))
        row = detail.get("server") if isinstance(detail, dict) and isinstance(detail.get("server"), dict) else detail
        region = (row or {}).get("region") if isinstance(row, dict) else None
        if region == "eu-west-1":
            ok(f"mcp.{label}.region", "eu-west-1 (set by PATCH)")
        else:
            warn(f"mcp.{label}.region",
                 f"the admin API does not accept `region` on create or update (now {region!r}); "
                 "set it in the Admin Console if EU residency enforcement is turned on")

    def _ensure_server_config(self, label: str, sid: str, name: str, gid: str) -> str:
        cfg_name = f"{name}-config"
        _, resp = self.cp.get("/v1/admin/server-configs", tolerate=(404,))
        existing = find(listing(resp, "configs", "server_configs"), name=cfg_name)
        if existing:
            cfg = existing["id"]
        else:
            status, resp = self.cp.post("/v1/admin/server-configs", {
                "mcp_server_id": sid, "name": cfg_name, "is_default": True, "enabled": True,
                "description": f"Grants {name} to the Brutor Demo System.",
                "group_ids": [gid],
            }, tolerate=(409,))
            cfg = ident(resp, "server_config", "config")
            if not cfg:
                _, again = self.cp.get("/v1/admin/server-configs", tolerate=(404,))
                cfg = (find(listing(again, "configs", "server_configs"), name=cfg_name) or {}).get("id")
            if not cfg:
                raise StepError(f"mcp.{label}", f"could not resolve server config {cfg_name} (HTTP {status})")
        self.cp.post(f"/v1/admin/resource-groups/{gid}/server-configs",
                     {"server_config_id": cfg}, tolerate=(400, 409))
        ok(f"mcp.{label}.config", f"{cfg_name} ({cfg}) bound to demo system")
        return cfg

    def _discover_and_enable(self, label: str, sid: str, cfg: str, gid: str) -> None:
        tools = self._discover(label, sid)
        if not tools:
            warn(f"mcp.{label}.capabilities",
                 "no tools discovered (is the container up?); capability filter not written, "
                 "the group default access applies")
            return
        # Every tool enabled; holds (the recommendation band, notes, skill
        # runs, demotion holds) take the organisation's approval window.
        body = {"capabilities": [_capability_row(t) for t in tools]}
        status, resp = self.cp.put(f"/v1/admin/resource-groups/{gid}/server-configs/{cfg}/capabilities",
                                   body, tolerate=(400, 404))
        if status in (400, 404):
            # Discovery may not have been persisted yet; try once more.
            tools = self._discover(label, sid) or tools
            body = {"capabilities": [_capability_row(t) for t in tools]}
            status, resp = self.cp.put(f"/v1/admin/resource-groups/{gid}/server-configs/{cfg}/capabilities",
                                       body, tolerate=(400, 404))
        if status in (400, 404):
            warn(f"mcp.{label}.capabilities", f"filter not accepted after retry (HTTP {status}): {_short(resp, 200)}")
        else:
            ok(f"mcp.{label}.capabilities", f"{len(tools)} tool(s) enabled: {', '.join(tools)}")

    def _discover(self, label: str, sid: str) -> List[str]:
        status, resp = self.cp.post(f"/v1/admin/mcp-servers/{sid}/discover-capabilities", None,
                                    tolerate=(400, 404, 409, 422, 500, 502, 503, 504))
        if status >= 400:
            warn(f"mcp.{label}.discover", f"HTTP {status}: {_short(resp, 200)}")
        _, detail = self.cp.get(f"/v1/admin/mcp-servers/{sid}", tolerate=(404,))
        row = detail.get("server") if isinstance(detail, dict) and isinstance(detail.get("server"), dict) else detail
        caps = (row or {}).get("capabilities") if isinstance(row, dict) else None
        tools: List[str] = []
        if isinstance(caps, dict):
            for t in caps.get("tools") or []:
                name = t.get("name") if isinstance(t, dict) else t
                if isinstance(name, str):
                    tools.append(name)
        elif isinstance(resp, dict):
            for t in ((resp.get("capabilities") or {}).get("tools") or []):
                name = t.get("name") if isinstance(t, dict) else t
                if isinstance(name, str):
                    tools.append(name)
        return tools

    # -- 7. skill -----------------------------------------------------------
    def skill(self) -> None:
        section("7. Skill")
        self.step("skill")
        gid = self.ids["demo_group_id"]
        create_body = skill_files.create_payload(_read(os.path.join(SKILL_DIR, "SKILL.md")),
                                                 _read(os.path.join(SKILL_DIR, "brutor.skill.yaml")))
        script = _read(os.path.join(SKILL_DIR, "scripts", "affordability.py"))
        policy = _read(os.path.join(SKILL_DIR, "references", "policy.md"))

        if create_body["name"] != SKILL_NAME:
            raise StepError("skill", f"SKILL.md names {create_body['name']!r}, setup expects {SKILL_NAME!r}")
        _, resp = self.cp.get("/v1/admin/agent-skills", tolerate=(404,))
        existing = find(listing(resp, "skills"), name=SKILL_NAME)
        if existing:
            sid = existing["id"]
            ok("skill", f"{SKILL_NAME} ({sid})")
        else:
            status, resp = self.cp.post("/v1/admin/agent-skills", create_body, tolerate=(409,))
            sid = ident(resp, "skill")
            if not sid:
                _, again = self.cp.get("/v1/admin/agent-skills", tolerate=(404,))
                sid = (find(listing(again, "skills"), name=SKILL_NAME) or {}).get("id")
            if not sid:
                raise StepError("skill", f"could not resolve {SKILL_NAME} after create (HTTP {status})")
            ok("skill", f"{SKILL_NAME} ({sid}) created")
        self.ids["skill_id"] = sid

        base = f"/v1/admin/agent-skills/{sid}"

        def has_file(listing_key: str, filename: str):
            return lambda: bool(find(listing(self.cp.get(f"{base}/{listing_key}")[1], listing_key),
                                     filename=filename))

        def state() -> dict:
            return (self.cp.get(base)[1] or {}).get("skill") or {}

        # The Control Plane answers 400 for a script/resource filename the skill already
        # holds and 409 for a skill whose version is fixed (published); the same 409 is
        # the answer to publishing a skill that is already published. Anything else is
        # a refusal. A tolerated answer counts only when the skill read back holds the
        # state the step is after.
        self._tolerated_then_verified(
            "skill.script", "POST", f"{base}/scripts", {
                "filename": "affordability.py", "language": "python", "execution_mode": "sandbox",
                "description": "Borealis affordability policy (stdlib only).", "script_content": script,
            }, (400, 409), has_file("scripts", "affordability.py"), "script affordability.py attached")
        self._tolerated_then_verified(
            "skill.resource", "POST", f"{base}/resources", {
                "filename": "policy.md", "resource_type": "reference", "content": policy,
                "mime_type": "text/markdown",
            }, (400, 409), has_file("resources", "policy.md"), "resource policy.md attached")

        # Validation answers 200 with {"valid", "errors"} whether or not the skill is valid.
        _, resp = self.cp.post(f"{base}/validate", {})
        if not isinstance(resp, dict) or resp.get("valid") is not True:
            errors = resp.get("errors") if isinstance(resp, dict) else resp
            raise StepError("skill.validate", f"validation errors: {_short(errors)}")
        ok("skill.validate", "valid")

        self._tolerated_then_verified(
            "skill.publish", "POST", f"{base}/publish", {}, (409,),
            lambda: state().get("status") == "published", "skill status is published")

        # Assigning to groups merges and answers 200 again for a group already held.
        self.cp.post(f"{base}/groups", {"group_ids": [gid]})
        if gid not in (state().get("group_ids") or []):
            raise StepError("skill.groups", f"{SKILL_NAME} is not attached to {DEMO_SYSTEM_NAME} after the assignment")
        ok("skill.groups", f"{SKILL_NAME} -> {DEMO_SYSTEM_NAME}")

        self._record_published_content(base, {"affordability.py": script, "policy.md": policy})

    def _record_published_content(self, base: str, uploaded: Dict[str, str]) -> None:
        """The published version holds exactly the files this step uploads ({file name:
        text}), by their SHA-256 in its content manifest, and its content hash is the
        manifest's: then that hash is recorded (.demo.env SKILL_CONTENT_HASH) for verify.py.
        A re-run whose writes were all tolerated (409, 400) lands here too, so a published
        version with other content fails the step instead of passing as "already there"."""
        self.step("skill.content")
        _, resp = self.cp.get(base, params={"include_content": "true"})
        skill = resp.get("skill") if isinstance(resp, dict) and isinstance(resp.get("skill"), dict) else {}
        text, content_hash = skill.get("content_manifest"), skill.get("content_hash")
        if skill.get("status") != "published" or not isinstance(text, str) or not content_hash:
            raise StepError("skill.content", f"{SKILL_NAME} is {skill.get('status')} with no content manifest")
        if hashlib.sha256(text.encode("utf-8")).hexdigest() != content_hash:
            raise StepError("skill.content", f"{SKILL_NAME}'s content hash is not the SHA-256 of its manifest")
        want = {name: hashlib.sha256(body.encode("utf-8")).hexdigest() for name, body in uploaded.items()}
        have = skill_files.manifest_files(text)
        differ = sorted(name for name in set(want) | set(have) if want.get(name) != have.get(name))
        if differ:
            raise StepError("skill.content", f"the published {SKILL_NAME} {skill.get('version')} does not hold the "
                                             f"files setup uploads ({', '.join(differ)} differ): publish a new version")
        self.env["SKILL_ID"] = skill.get("id") or base.rsplit("/", 1)[-1]
        self.env["SKILL_CONTENT_HASH"] = content_hash
        ok("skill.content", f"published with the uploaded files, content hash {content_hash[:16]}...")

    def _tolerated_then_verified(self, step: str, method: str, path: str, body: Any,
                                 tolerate: Tuple[int, ...], present, what: str) -> None:
        """Make a call whose "already there" answer is a refusal status. A status in
        `tolerate` passes only when `present()` (a re-read of the skill) finds the
        state; otherwise the step fails naming the status and the refusal's code or
        message. A status outside `tolerate` raises as any other call does."""
        status, resp = self.cp.request(method, path, body=body, tolerate=tolerate)
        if status < 400:
            ok(step, what)
            return
        if not present():
            detail = resp.get("detail", resp) if isinstance(resp, dict) else resp
            if isinstance(detail, dict):
                detail = f"{detail.get('code', '')} {detail.get('message', '')}".strip()
            raise StepError(step, f"{method} {path} -> HTTP {status} and {what} is not the skill's "
                                  f"state: {_short(detail)}")
        ok(step, f"{what} (already, HTTP {status})")

    # -- 8. agent card ------------------------------------------------------
    def ensure_basis_signing_key(self) -> str:
        """The fraud screener's demo basis-signing seed: the one in .demo.env, else a fresh
        one (a malformed value is replaced). Kept in self.env so write_env persists it in the
        git-ignored 0600 .demo.env; never printed."""
        seed = self.env.get(BASIS_SIGNING_ENV)
        if not _valid_basis_seed(seed):
            seed = new_basis_seed()
            self.env[BASIS_SIGNING_ENV] = seed
        return seed

    def agent_card(self) -> None:
        section("8. Agent card")
        self.step("agent_card")
        # The public half of the screener's basis-signing key: the gateway verifies the
        # basis signature against the card's key set, selected by kid.
        jwks = {"keys": [basis_signing_jwk(self.ensure_basis_signing_key())]}
        gid = self.ids["demo_group_id"]
        card_json = None
        try:
            resp = requests.get(FRAUD_HOST_URL.rstrip("/") + "/.well-known/agent-card.json", timeout=5)
            if resp.status_code == 200:
                card_json = resp.json()
                ok("agent_card.fetch", "live card from the fraud agent")
        except (requests.RequestException, ValueError):
            card_json = None
        if not card_json:
            card_json = FALLBACK_FRAUD_CARD
            warn("agent_card.fetch", "fraud agent not reachable; using the DESIGN.md 5.4 card")

        _, resp = self.cp.get("/v1/admin/agent-cards")
        existing = find(listing(resp, "cards"), name=FRAUD_CARD_NAME)
        # The card's version is the screener's release version, so a
        # new release changes the card body: it is PATCHed here (which drops
        # the old signature, trust tier back to unsigned) and re-signed below.
        # The row's `version` column is PATCHed with it; the Control Plane
        # does not re-derive the column from a replaced card_json.
        version = str(card_json.get("version") or component_version(FRAUD_DIST))
        if existing:
            cid = existing["id"]
            _, detail = self.cp.get(f"/v1/admin/agent-cards/{cid}", tolerate=(404,))
            detail = detail if isinstance(detail, dict) else {}
            delta: Dict[str, Any] = {}
            if detail.get("card_json") != card_json:
                delta["card_json"] = card_json
            if detail.get("version") != version:
                delta["version"] = version
            if detail.get("outcome_signing_jwks") != jwks:
                delta["outcome_signing_jwks"] = jwks
            if _settings_differ(detail.get("skill_settings"), FRAUD_SKILL_SETTINGS):
                delta["skill_settings"] = FRAUD_SKILL_SETTINGS
            if delta:
                self.cp.patch(f"/v1/admin/agent-cards/{cid}", delta, tolerate=(400, 409, 422))
                ok("agent_card", f"{FRAUD_CARD_NAME} ({cid}) refreshed {sorted(delta)}, version {version}")
            else:
                ok("agent_card", f"{FRAUD_CARD_NAME} ({cid}) version {version}")
        else:
            status, resp = self.cp.post("/v1/admin/agent-cards", {
                "name": FRAUD_CARD_NAME, "version": version,
                "description": "Fraud & Sanctions Screener: the A2A peer the demo system delegates to.",
                "card_json": card_json, "enabled": True, "outcome_signing_jwks": jwks,
                "skill_settings": FRAUD_SKILL_SETTINGS,
            }, tolerate=(409,))
            cid = ident(resp, "card")
            if not cid:
                _, again = self.cp.get("/v1/admin/agent-cards")
                cid = (find(listing(again, "cards"), name=FRAUD_CARD_NAME) or {}).get("id")
            if not cid:
                raise StepError("agent_card", f"could not resolve {FRAUD_CARD_NAME} after create (HTTP {status})")
            ok("agent_card", f"{FRAUD_CARD_NAME} ({cid}) created")
        self.ids["fraud_card_id"] = cid

        status, _ = self.cp.post(f"/v1/admin/agent-cards/{cid}/sign", {}, tolerate=(400, 409))
        ok("agent_card.sign", "signed" if status < 400 else "already signed")

        # Group-side binding (never the card-side PUT).
        self.cp.put(f"/v1/admin/resource-groups/{gid}/agent-cards", {"agent_card_ids": [cid]},
                    tolerate=(400, 409))
        ok("agent_card.bind", f"{FRAUD_CARD_NAME} -> {DEMO_SYSTEM_NAME}")

    # -- 9b. composition: the fraud screener is a critical shared service -----
    def composition(self) -> None:
        """Declare the Demo System's dependency on the Fraud Screener.

        The screener is its own AI System, so the edge is `shared_service`;
        the demo cannot decide without its verdict, so `critical`; and its
        verdict drives declines, so it contributes to the decision — which
        makes its effective risk tier the Demo System's (high), and the
        obligation registry evaluates it AT that tier: its
        declared "minimal" (Art 6(3)) stays on its profile as a visible claim,
        the high-risk obligations apply to it anyway. It is built and run by
        the same legal entity as the Demo System (Borealis), so the edge names
        no `supplier_legal_entity` and needs no Art 25(4) supplier agreement.
        The serving side accepts the caller through `intended_client_systems`
        (step 4).
        """
        section("9b. Composition")
        self.step("composition")
        gid = self.ids["demo_group_id"]
        want = {
            "role": "shared_service",
            "depends_on_system_id": self.ids["fraud_group_id"],
            "agent_card_id": self.ids["fraud_card_id"],
            "criticality": "critical",
            "contributes_to_decision": True,
            "contract_pin": None,
            # Same legal entity: no supplier (EU AI Act Art 25(4)).
            "supplier_legal_entity": None,
            # Delegated outcomes: the delegate outcomes the screening agent is
            # built to handle (from its outcomes.json); any other answer is an
            # unexpected_delegate_outcome finding on the demo system.
            "expected_outcomes": expected_delegate_outcomes(SCREENING_DIST, FRAUD_DIST),
        }
        _, resp = self.cp.get(f"/v1/admin/ai-systems/{gid}/dependencies")
        edge = find(listing(resp, "dependencies"), depends_on_system_id=want["depends_on_system_id"])
        if edge is None:
            status, resp = self.cp.post(f"/v1/admin/ai-systems/{gid}/dependencies", want, tolerate=(409,))
            if status >= 400:
                raise StepError("composition", f"declare dependency: HTTP {status}: {_short(resp, 300)}")
            ok("composition.edge", f"{DEMO_SYSTEM_NAME} -> {FRAUD_SYSTEM_NAME} (shared service, critical) declared")
            return
        def same(key: str, have: Any, wanted: Any) -> bool:
            if key == "expected_outcomes" and isinstance(have, list):
                return sorted(have) == wanted
            return have == wanted

        delta = {k: v for k, v in want.items()
                 if k not in ("role", "depends_on_system_id") and not same(k, edge.get(k), v)}
        if delta:
            self.cp.patch(f"/v1/admin/ai-systems/{gid}/dependencies/{edge['id']}", delta, tolerate=(422,))
            ok("composition.edge", f"updated {sorted(delta)}")
        else:
            ok("composition.edge", f"{DEMO_SYSTEM_NAME} -> {FRAUD_SYSTEM_NAME} ({edge['id']})")

    # -- 9c. declared outcomes --------------------------------------------------
    def declared_outcomes(self) -> None:
        """Declare each AI System's outcome catalogue from its agent's
        outcomes.json (PUT /v1/admin/ai-systems/{id}/outcomes), only when the
        stored document differs, so an unchanged re-run does not drift the
        contract. The contract minted in step 14 captures it."""
        section("9c. Declared outcomes")
        for label, dist in (("fraud", FRAUD_DIST), ("demo", SCREENING_DIST)):
            gid = self.ids[f"{label}_group_id"]
            step = f"outcomes.{label}"
            self.step(step)
            want = outcome_catalogue(dist)
            ids = sorted(f"{o['id']}.{v['id']}" if v else o["id"]
                         for o in want for v in (o.get("variants") or [None]))
            _, have = self.cp.get(f"/v1/admin/ai-systems/{gid}/outcomes")
            if normalize_catalogue(_stored_catalogue(have)) == normalize_catalogue(want):
                ok(step, f"{len(ids)} declared id(s) unchanged")
                continue
            _, resp = self.cp.put(f"/v1/admin/ai-systems/{gid}/outcomes", {"outcomes": want})
            if normalize_catalogue(_stored_catalogue(resp)) != normalize_catalogue(want):
                raise StepError(step, f"the Control Plane did not keep the catalogue: {_short(resp, 300)}")
            ok(step, f"declared {', '.join(ids)}")

        # The delegate scores its served outcomes' basis conformance into its health.
        step = "outcomes.basis_health"
        self.step(step)
        fraud_gid = self.ids["fraud_group_id"]
        _, group = self.cp.get(f"/v1/admin/resource-groups/{fraud_gid}")
        if isinstance(group, dict) and group.get("delegate_basis_health") is True:
            ok(step, "delegate_basis_health already on for the fraud screener")
        else:
            self.cp.patch(f"/v1/admin/resource-groups/{fraud_gid}", {"delegate_basis_health": True})
            ok(step, "delegate_basis_health on for the fraud screener (served basis deviations count in its health)")

    # -- 9d. declared tool prices -------------------------------------------
    def tool_prices(self) -> None:
        """The cost scene: the tenant's euro exchange rate, then the credit
        bureau's per-call prices (`tool_pricing`) and the fraud screener's task
        price (`task_pricing`), all declared in EUR through the Control Plane and
        charged in US dollars at that rate. Written only when different, so an
        unchanged re-run does not drift the contract (step 14 captures them)."""
        section("9d. Declared tool prices (EUR)")
        self.step("prices.rate")
        _, rates = self.cp.get("/v1/admin/currency-rates")
        if tool_prices.rate_is_declared(rates):
            ok("prices.rate", f"1 {tool_prices.CURRENCY} = {tool_prices.EUR_USD_RATE} USD already in effect")
        else:
            self.cp.put(f"/v1/admin/currency-rates/{tool_prices.CURRENCY}", tool_prices.rate_body())
            ok("prices.rate", f"1 {tool_prices.CURRENCY} = {tool_prices.EUR_USD_RATE} USD")
        for step, path, field, want, view in (
            ("prices.bureau", f"/v1/admin/mcp-servers/{self.ids['bureau_mcp_server_id']}", "tool_pricing",
             tool_prices.mcp_tool_pricing(), "bureau_get_report, bureau_verify_identity"),
            ("prices.fraud", f"/v1/admin/agent-cards/{self.ids['fraud_card_id']}", "task_pricing",
             tool_prices.task_pricing(FRAUD_CAPABILITY), FRAUD_CAPABILITY),
        ):
            self.step(step)
            # An MCP server answers under `server`, an agent card is the answer itself.
            row = server_row if "/mcp-servers/" in path else (lambda r: r if isinstance(r, dict) else {})
            _, have = self.cp.get(path, tolerate=(404,))
            if tool_prices.contains(row(have).get(field), want):
                ok(step, f"{view}: unchanged")
                continue
            _, resp = self.cp.patch(path, {field: want})
            if not tool_prices.contains(row(resp).get(field), want):
                raise StepError(step, f"the Control Plane did not keep the {field}: {_short(resp, 300)}")
            ok(step, f"{view}: declared in {tool_prices.CURRENCY}")

    # -- 9e. the run policy: a credit report needs a KYC pass ---------------
    def run_policies(self) -> None:
        """The run-policy scene: the credit bureau is a trusted fact source, an
        extractor reads its KYC result, and the rule "a credit report requires a
        KYC pass for the same applicant, in this run" is created in `audit`, its
        hit shown, then switched to `enforce` (the order the docs recommend).
        Written only when different, so an unchanged re-run changes nothing."""
        section("9e. Run policy: credit report requires KYC")
        gid = self.ids["demo_group_id"]
        server = f"/v1/admin/mcp-servers/{self.ids['bureau_mcp_server_id']}"

        self.step("run_policy.trusted")
        _, have = self.cp.get(server, tolerate=(404,))
        if server_row(have).get("trusted_fact_source") is True:
            ok("run_policy.trusted", f"{BUREAU_MCP_NAME} is a trusted fact source: unchanged")
        else:
            _, resp = self.cp.patch(server, {"trusted_fact_source": True})
            if server_row(resp).get("trusted_fact_source") is not True:
                raise StepError("run_policy.trusted", f"the Control Plane did not keep trusted_fact_source: {_short(resp, 300)}")
            ok("run_policy.trusted", f"{BUREAU_MCP_NAME} is a trusted fact source (its results may carry facts)")

        self.step("run_policy.extractor")
        _, listed = self.cp.get(f"/v1/admin/ai-systems/{gid}/fact-extractors")
        want = rps.extractor_body()
        row = find(listing(listed, "extractors"), action=want["action"], phase=want["phase"])
        if row and rps.extractor_declared(row):
            ok("run_policy.extractor", f"{want['action']}: unchanged")
        elif row:
            self.cp.put(f"/v1/admin/ai-systems/{gid}/fact-extractors/{row['id']}", want)
            ok("run_policy.extractor", f"{want['action']}: put back")
        else:
            self.cp.post(f"/v1/admin/ai-systems/{gid}/fact-extractors", want)
            ok("run_policy.extractor", f"{want['action']}: verified, applicant_id (sensitive), checked_at")

        self.step("run_policy.rule")
        _, listed = self.cp.get(f"/v1/admin/ai-systems/{gid}/run-policies")
        row = find(listing(listed, "policies"), id=rps.POLICY_ID)
        path = f"/v1/admin/ai-systems/{gid}/run-policies/{rps.POLICY_ID}"
        if row and rps.policy_declared(row, "enforce"):
            ok("run_policy.rule", f"{rps.POLICY_ID}: enforce, unchanged")
            return
        if not row:
            self.cp.post(f"/v1/admin/ai-systems/{gid}/run-policies", rps.policy_body("audit"))
            ok("run_policy.rule", f"{rps.POLICY_ID} created in audit mode")
            audit_first = True
        else:
            audit_first = rps.policy_declared(row, "audit")
        if audit_first:
            if self.show_audit_hit():
                ok("run_policy.audit", "a credit report without KYC was let through and recorded as an audit hit")
            else:
                warn("run_policy.audit", "the audit hit was not shown (the screening agent is not running yet): "
                                         "run `python verify.py --run-policy-audit` after `docker compose --profile agent up -d`")
        self.cp.put(path, rps.policy_body("enforce"))
        ok("run_policy.rule", f"{rps.POLICY_ID}: switched to enforce")

    def show_audit_hit(self) -> bool:
        """Run the skip-KYC scene in the screening agent's container while the rule
        is in audit mode and read the hit from the rule's counts. False when the
        agent could not run it (setup runs before the agent has its environment)."""
        import verify  # lazily: verify.py imports this module

        doc, _error = verify.run_probe("screening-agent", "screening_agent.run_policy_probe", ("agent",),
                                       args=("--scene", "skip_kyc"))
        if not doc or doc.get("error") or not all(ok_ for _, _, ok_ in rps.judge_audit_calls(doc)):
            return False
        _, listed = self.cp.get(f"/v1/admin/ai-systems/{self.ids['demo_group_id']}/run-policies")
        row = find(listing(listed, "policies"), id=rps.POLICY_ID) or {}
        return ((row.get("hits_7d") or {}).get("audit") or 0) >= 1

    # -- 9. identities and keys --------------------------------------------
    def workload_idp(self) -> str:
        """The demo's SPIRE as the tenant's workload identity provider: an OIDC
        IdP with the SPIFFE preset (workload kind `spiffe`, the trust domain
        borealis.example), whose issuer is SPIRE's `jwt_issuer` and whose only
        workload audience is `brutor`, with no JWKS URI and no discovery
        document: its one key authority is the trust bundle of its source
        (trust_bundle_source), for JWT-SVIDs and X.509-SVIDs alike. Converged
        on every run (issuer is the idempotency key): an IdP of an earlier run
        that still names a JWKS URI loses it before its source is added."""
        step = "workload_idp"
        self.step(step)
        want = {
            "type": "spiffe",
            "workload_kind": "spiffe",
            "spiffe_trust_domain": SPIRE_TRUST_DOMAIN,
            "jwks_uri": None,
            "well_known_url": None,
            "workload_audiences": [WORKLOAD_AUDIENCE],
            "enabled": True,
        }
        _, resp = self.cp.get("/v1/admin/idps")
        existing = find(listing(resp, "idps"), issuer=SPIRE_OIDC_ISSUER)
        if not existing:
            status, resp = self.cp.post("/v1/admin/idps", {
                "name": WORKLOAD_IDP_NAME, "issuer": SPIRE_OIDC_ISSUER, "protocol": "oidc",
                "description": (f"SPIFFE trust domain {SPIRE_TRUST_DOMAIN}: JWT-SVIDs and X.509-SVIDs of the demo's "
                                "agents, issued by the demo's SPIRE Server after workload attestation, verified "
                                "against the bundle of its bundle endpoint."),
                "supports_pkce": False, "supports_refresh_tokens": False,
                "grant_types_supported": [], "response_types_supported": [],
                **want,
            })
            iid = ident(resp, "idp")
            if not iid:
                raise StepError(step, f"no IdP id in the response (HTTP {status}): {_short(resp, 300)}")
            ok(step, f"{WORKLOAD_IDP_NAME} ({iid}) created: issuer {SPIRE_OIDC_ISSUER}, audience {WORKLOAD_AUDIENCE}")
            return iid
        iid = existing["id"]
        _, detail = self.cp.get(f"/v1/admin/idps/{iid}")
        cur = detail.get("idp") if isinstance(detail, dict) and isinstance(detail.get("idp"), dict) else existing
        delta = {k: v for k, v in want.items() if cur.get(k) != v}
        if delta:
            self.cp.patch(f"/v1/admin/idps/{iid}", delta)
            ok(step, f"{WORKLOAD_IDP_NAME} ({iid}) converged {sorted(delta)}")
        else:
            ok(step, f"{WORKLOAD_IDP_NAME} ({iid}): issuer {SPIRE_OIDC_ISSUER}, audience {WORKLOAD_AUDIENCE}")
        return iid

    def trust_bundle_source(self, iid: str) -> str:
        """The IdP's one trust bundle source: the demo SPIRE Server's bundle
        endpoint (`https_web`: verified under Web PKI, which for the gateway is
        its installation CA, the CA that signs the endpoint's certificate),
        added through the sources route, the grace left at its default. The
        gateway fetches it, refreshes it at SPIRE's refresh hint and follows
        every rotation of SPIRE's CA: no PEM is copied anywhere."""
        step = "workload_idp.bundle_source"
        self.step(step)
        path = f"/v1/admin/idps/{iid}/trust-bundle-sources"
        _, resp = self.cp.get(path)
        existing = find(listing(resp, "items"), url=SPIRE_BUNDLE_ENDPOINT)
        if existing and existing.get("kind") == "https_web":
            ok(step, f"{SPIRE_BUNDLE_ENDPOINT} (https_web, {existing.get('id')})")
            return existing["id"]
        if existing:
            raise StepError(step, f"the IdP has a trust bundle source at {SPIRE_BUNDLE_ENDPOINT} of kind "
                                  f"{existing.get('kind')}, not https_web: remove it in the Admin Console "
                                  "(Identity providers) and run setup again")
        status, resp = self.cp.post(path, {"kind": "https_web", "label": BUNDLE_SOURCE_LABEL,
                                           "url": SPIRE_BUNDLE_ENDPOINT}, tolerate=(409, 422))
        if status >= 400:
            raise StepError(step, f"the source was refused (HTTP {status}): {_short(resp, 300)}")
        sid = ident(resp, "source")
        if not sid:
            raise StepError(step, f"no source id in the response (HTTP {status}): {_short(resp, 300)}")
        ok(step, f"{SPIRE_BUNDLE_ENDPOINT} added (https_web, {sid})")
        return sid

    def wait_for_bundle(self, iid: str, sleep: Any = time.sleep, clock: Any = time.monotonic) -> Dict[str, Any]:
        """Wait until the gateway serves the demo's trust bundle (`state: ok`):
        before that, it verifies no JWT-SVID and no X.509-SVID of the trust
        domain. A source that keeps failing stops setup with its error code."""
        step = "workload_idp.bundle_status"
        self.step(step)
        deadline = clock() + BUNDLE_WAIT_SECONDS
        last: Any = None
        while True:
            status, last = self.cp.get(f"/v1/admin/idps/{iid}/trust-bundle-status", tolerate=(422, 503))
            if status == 200 and isinstance(last, dict) and last.get("state") == "ok":
                authorities = last.get("authorities") or []
                jwt_authorities = last.get("jwt_authorities") or []
                ok(step, f"ok on replica {last.get('replica_id')}: {len(authorities)} X.509 and "
                         f"{len(jwt_authorities)} JWT authority(ies), grace {last.get('grace_s')} s")
                return last
            if clock() >= deadline:
                break
            sleep(2)
        raise StepError(step, bundle_failure_text(status, last))

    def outbound_preflight(self) -> None:
        """The gateway reaches the demo's services on the docker network, which
        it refuses unless BRUTOR_OUTBOUND_ALLOW_HOSTS admits them: the trust
        bundle endpoint above all (without it no agent of the demo
        authenticates), the MCP servers and the fraud screener's A2A endpoint.
        Read from the running gateway's own configuration; checked before
        anything is created. Also reads the gateway's public URL, the base of
        the URL in every DPoP proof the screening agent signs."""
        step = "preflight.outbound"
        self.step(step)
        core = core_container()
        env = container_env(core, ("BRUTOR_OUTBOUND_ALLOW_HOSTS", "BRUTOR_GATEWAY_PUBLIC_URL"))
        entries = [e.strip() for e in (env.get("BRUTOR_OUTBOUND_ALLOW_HOSTS") or "").split(",") if e.strip()]
        missing = [h for h in CORE_OUTBOUND_HOSTS if not allow_list_admits(entries, h, lambda n: container_ips(n))]
        if missing:
            want = ",".join(dict.fromkeys(["witness", *CORE_OUTBOUND_HOSTS]))
            raise StepError(step, (
                f"the gateway's BRUTOR_OUTBOUND_ALLOW_HOSTS does not admit {', '.join(missing)}: it refuses "
                "private addresses (the docker network) it does not list, so the demo's trust bundle"
                f"{'' if 'brutor-demo-spire-server' in missing else ' is fine but its services'} cannot be reached. "
                f"Set BRUTOR_OUTBOUND_ALLOW_HOSTS={want} in the .env of Brutor Agent Control and start it "
                "again (./docker-start.sh --with-spire --with-mtls)"))
        ok(step, f"the gateway admits {', '.join(CORE_OUTBOUND_HOSTS)}")
        public = (os.environ.get("BRUTOR_GATEWAY_PUBLIC_URL") or env.get("BRUTOR_GATEWAY_PUBLIC_URL") or "").strip()
        if not public:
            raise StepError("preflight.public_url", (
                "the gateway sets no BRUTOR_GATEWAY_PUBLIC_URL, the URL every DPoP proof names: set it in the "
                ".env of Brutor Agent Control (the package sets it), or in this directory's .env to the value "
                "the gateway uses"))
        self.ids["gateway_public_url"] = public.rstrip("/")
        ok("preflight.public_url", f"DPoP proofs name {self.ids['gateway_public_url']}")

    def identities_and_keys(self) -> None:
        section("9. Workload identity, agent identities, grants and credentials")
        self.ids["workload_idp_id"] = self.workload_idp()
        self.ids["bundle_source_id"] = self.trust_bundle_source(self.ids["workload_idp_id"])
        self.wait_for_bundle(self.ids["workload_idp_id"])
        demo_gid = self.ids["demo_group_id"]
        fraud_gid = self.ids["fraud_group_id"]
        card_id = self.ids["fraud_card_id"]
        rate = {"rate": {"max": 300, "window": "hour"}}

        screening_grants = [("llm_call", "*", "allow", rate)]
        screening_grants += screening_mcp_grants(self.ids)
        screening_grants.append(("a2a_call", card_id, "allow", {"max_delegation_depth": 2}))
        # Running a skill is authorized twice: the MCP surface checks the
        # `mcp_tool` grants above (skills__run_script), and the skill
        # orchestrator then checks a `skill_exec` grant whose target is the
        # SKILL ID (the Core Gateway's skill orchestrator authorizes
        # "skill_exec" on the skill's id). Without this grant every run
        # fails with `skill_error_403: agent_not_authorized`.
        screening_grants.append(("skill_exec", self.ids["skill_id"], "allow", None))
        fraud_grants = [("llm_call", "*", "allow", rate)]

        aid = self._ensure_identity("screening", SCREENING_IDENTITY,
                                    "The screening agent's workload identity (LangGraph process).",
                                    "Credit Risk", demo_gid, screening_grants, SCREENING_DIST,
                                    SCREENING_SPIFFE_ID)
        self.ids["screening_agent_id"] = aid
        fid = self._ensure_identity("fraud", FRAUD_IDENTITY,
                                    "The fraud screener's workload identity (A2A remote agent).",
                                    "Financial Crime", fraud_gid, fraud_grants, FRAUD_DIST,
                                    FRAUD_SPIFFE_ID)
        self.ids["fraud_agent_id"] = fid
        self.card_serving_identity(card_id, fid)
        self.ids["screening_api_key"] = self.agent_credential_setup(
            "screening", demo_gid, SCREENING_KEY_NAME, aid, "BRUTOR_API_KEY")
        self.ids["fraud_api_key"] = self.agent_credential_setup(
            "fraud", fraud_gid, FRAUD_KEY_NAME, fid, "FRAUD_BRUTOR_API_KEY")

    def agent_credential_setup(self, label: str, gid: str, key_name: str, aid: str, env_name: str) -> str:
        """What the agent authenticates with; returns its API key, or "" when it has none.

        A key never authenticates an agent bound to `pop` or `mtls`: the
        Control Plane binds no key to such an agent (409
        credential_binding_refuses_api_key), binds no such agent while a live
        key is bound to it (409, api_key_ids), and the gateway refuses the key
        on every request (403 CREDENTIAL_BINDING_REQUIRED). With workload
        identity (the default) the agent therefore gets no key: the keys an
        API-key walkthrough left are revoked, then the identity is bound to
        its form. The walkthrough (BRUTOR_DEMO_AUTH=api_key) binds the
        identity to `any` first, the binding a key authenticates under, then
        mints (or keeps) the key."""
        if DEMO_AUTH == "api_key":
            self._converge_binding(label, aid, CREDENTIAL_BINDING_ANY)
            return self._ensure_key(label, gid, key_name, aid, self.env.get(env_name))
        self._retire_keys(label, gid, key_name, aid)
        self._converge_binding(label, aid, AGENT_FORMS[label]["binding"])
        return ""

    def _retire_keys(self, label: str, gid: str, key_name: str, aid: str) -> None:
        """Revoke the keys setup minted for the agent in an API-key walkthrough
        (its key name, or a replacement named after it, bound to the agent):
        a binding to `pop` or `mtls` is refused while they are live. A key
        setup did not mint is never revoked here; the binding names it."""
        step = f"api_key.{label}"
        self.step(step)
        _, resp = self.cp.get(f"/v1/admin/resource-groups/{gid}/api-keys")
        mine = [k for k in listing(resp, "keys", "api_keys")
                if k.get("agent_id") == aid and not k.get("revoked")
                and (k.get("name") == key_name or str(k.get("name", "")).startswith(f"{key_name}-"))]
        for key in mine:
            self.cp.post(f"/v1/admin/resource-groups/api-keys/{key['id']}/revoke",
                         {"reason": f"{AGENT_FORMS[label]['binding']} binding: the agent authenticates with "
                                    "proof of possession, never with an API key"})
        ok(step, f"none: the identity is bound to {AGENT_FORMS[label]['binding']}, which no key authenticates"
                 + (f" (revoked {', '.join(k['name'] for k in mine)})" if mine else ""))

    def card_serving_identity(self, card_id: str, agent_id: str) -> None:
        """The Fraud Screener's card names the agent identity that serves it
        (`serving_agent_id`). The gateway binds a delegation to the card to
        that identity's principal, so it can hold the fraud screener to the
        depth it was called at; under a depth limit (the screening agent's
        grant has `max_delegation_depth` 2) a card that names none is refused
        as a target, 403 DELEGATION_TARGET_UNBOUND. Set only when it differs:
        it changes no card body and keeps the card's signature."""
        self.step("agent_card.serving")
        _, detail = self.cp.get(f"/v1/admin/agent-cards/{card_id}", tolerate=(404,))
        detail = detail if isinstance(detail, dict) else {}
        if detail.get("serving_agent_id") == agent_id:
            ok("agent_card.serving", f"{FRAUD_CARD_NAME} served by {FRAUD_IDENTITY} ({agent_id})")
            return
        status, resp = self.cp.patch(f"/v1/admin/agent-cards/{card_id}", {"serving_agent_id": agent_id},
                                     tolerate=(422,))
        served = resp.get("serving_agent_id") if isinstance(resp, dict) else None
        if status >= 400 or served != agent_id:
            raise StepError("agent_card.serving",
                            f"{FRAUD_CARD_NAME} does not name {FRAUD_IDENTITY} as its serving identity "
                            f"(HTTP {status}: {_short(resp, 200)})")
        ok("agent_card.serving", f"{FRAUD_CARD_NAME} served by {FRAUD_IDENTITY} ({agent_id}) (written)")

    def _ensure_identity(self, label: str, name: str, description: str, owner: str,
                         gid: str, grants: List[tuple], dist: str, spiffe_id: str) -> str:
        self.step(f"identity.{label}")
        try:
            implementation = implementation_declaration(dist)
        except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
            raise StepError(f"identity.{label}", f"cannot read the {dist} release: {exc}")
        _, resp = self.cp.get("/v1/admin/agent-identities")
        existing = find(listing(resp, "agents"), name=name)
        if existing:
            aid = existing["id"]
            ok(f"identity.{label}", f"{name} ({aid})")
        else:
            status, resp = self.cp.post("/v1/admin/agent-identities", {
                "name": name, "description": description, "owner_label": owner,
                "source": "idp", "idp_server_id": self.ids["workload_idp_id"], "idp_subject": spiffe_id,
                "default_deny": True, "enforcement_mode": "enforce",
                **implementation,
            }, tolerate=(409,))
            aid = ident(resp, "agent")
            if not aid:
                _, again = self.cp.get("/v1/admin/agent-identities")
                aid = (find(listing(again, "agents"), name=name) or {}).get("id")
            if not aid:
                raise StepError(f"identity.{label}", f"could not resolve {name} after create (HTTP {status})")
            ok(f"identity.{label}", f"{name} ({aid}) created, default-deny, enforce")
        self._converge_workload_subject(label, aid, spiffe_id)
        self._converge_implementation(label, aid, implementation)

        self.cp.post(f"/v1/admin/agent-identities/{aid}/memberships",
                     {"group_id": gid, "role": "member"}, tolerate=(400, 409))
        _, have = self.cp.get(f"/v1/admin/agent-identities/{aid}/grants")
        have_rows = listing(have, "grants")
        added = 0
        for action_type, target, effect, constraints in grants:
            if find(have_rows, action_type=action_type, target=target, effect=effect):
                continue
            body: Dict[str, Any] = {"action_type": action_type, "target": target, "effect": effect}
            if constraints:
                body["constraints"] = constraints
            self.cp.post(f"/v1/admin/agent-identities/{aid}/grants", body, tolerate=(409,))
            added += 1
        ok(f"identity.{label}.grants", f"{len(grants)} grant(s), {added} added")
        return aid

    def _converge_binding(self, label: str, aid: str, binding: str) -> None:
        """The identity's credential binding: `pop` for the screening agent
        (proof of possession: its DPoP-bound token), `mtls` for the fraud
        screener (its X.509-SVID over mutual TLS). From then on the gateway
        refuses either agent's bearer JWT-SVID and any API key at
        authentication, and the lifecycle gate no longer counts their earlier
        bearer calls. The time it was first set is kept in .demo.env
        (verify.py reads every call of the agent since then). `any` (the
        API-key walkthrough) holds the agent to no form, so no time is kept."""
        step = f"identity.{label}.binding"
        self.step(step)
        _, cur = self.cp.get(f"/v1/admin/agent-identities/{aid}")
        cur = cur if isinstance(cur, dict) else {}
        since_key = f"{label.upper()}_BINDING_SINCE"
        holds = binding != CREDENTIAL_BINDING_ANY
        if cur.get("credential_binding") == binding:
            self.ids[since_key] = (self.env.get(since_key) or now_iso()) if holds else None
            ok(step, f"{binding}" + (f" (since {self.ids[since_key]})" if holds else ""))
            return
        status, after = self.cp.patch(f"/v1/admin/agent-identities/{aid}", {"credential_binding": binding},
                                      tolerate=(409, 422))
        if status >= 400:
            detail = after.get("detail") if isinstance(after, dict) else None
            if isinstance(detail, dict) and detail.get("code") == "credential_binding_refuses_api_key":
                raise StepError(step, (
                    f"credential_binding {binding} refused (HTTP {status} credential_binding_refuses_api_key): "
                    f"live API key(s) {', '.join(map(str, detail.get('api_key_ids') or []))} are bound to the "
                    f"agent, which a {binding} binding never accepts; revoke or unbind them (Admin Console, the "
                    "resource group's API keys) and run setup again"))
            raise StepError(step, f"credential_binding {binding} refused (HTTP {status}): {_short(after, 300)}")
        after = after if isinstance(after, dict) else {}
        if after.get("credential_binding") not in (None, binding):
            raise StepError(step, f"the Control Plane did not keep credential_binding {binding}: {_short(after, 300)}")
        self.ids[since_key] = now_iso() if holds else None
        ok(step, f"{cur.get('credential_binding') or 'any'} -> {binding}")

    def _converge_workload_subject(self, label: str, aid: str, spiffe_id: str) -> None:
        """The identity is the one whose subject is the agent's SPIFFE ID, at the
        demo's SPIRE issuer: the gateway resolves a JWT-SVID to it by
        (issuer, sub). PATCHed only when it differs."""
        step = f"identity.{label}.workload"
        self.step(step)
        want = {"idp_server_id": self.ids["workload_idp_id"], "idp_subject": spiffe_id}
        _, cur = self.cp.get(f"/v1/admin/agent-identities/{aid}")
        cur = cur if isinstance(cur, dict) else {}
        delta = {k: v for k, v in want.items() if cur.get(k) != v}
        if delta:
            _, after = self.cp.patch(f"/v1/admin/agent-identities/{aid}", delta)
            after = after if isinstance(after, dict) else {}
            still = sorted(k for k, v in want.items() if after.get(k) != v)
            if still:
                raise StepError(step, f"Control Plane did not keep {still}: {_short(after, 300)}")
        ok(step, f"subject {spiffe_id}" + (f" (converged {sorted(delta)})" if delta else ""))

    def _converge_implementation(self, label: str, aid: str, want: Dict[str, Any]) -> None:
        """Agent release: the identity declares the implementation its software must
        name and the release(s) the approver accepts. Only differing fields are
        PATCHed: these fields are in the AI System's contract closure, so an
        unchanged re-run must not drift the contract, and a new release (a
        pyproject version bump) drifts it exactly once, to be re-approved in
        step 14. Until then the gateway raises agent.unapproved_release."""
        step = f"identity.{label}.implementation"
        self.step(step)
        _, cur = self.cp.get(f"/v1/admin/agent-identities/{aid}")
        cur = cur if isinstance(cur, dict) else {}
        delta = {k: v for k, v in want.items() if cur.get(k) != v}
        summary = (f"{want['implementation_name']} approved {want['approved_versions']}, "
                   f"require_release {str(want['require_release']).lower()}")
        if not delta:
            ok(step, summary)
            return
        _, after = self.cp.patch(f"/v1/admin/agent-identities/{aid}", delta)
        after = after if isinstance(after, dict) else {}
        still = sorted(k for k, v in want.items() if after.get(k) != v)
        if still:
            raise StepError(step, f"Control Plane did not keep {still}: {_short(after, 300)}")
        ok(step, f"{summary} (converged {sorted(delta)})")

    def _ensure_key(self, label: str, gid: str, name: str, agent_id: str,
                    known_value: Optional[str]) -> str:
        self.step(f"api_key.{label}")
        _, resp = self.cp.get(f"/v1/admin/resource-groups/{gid}/api-keys")
        existing = find(listing(resp, "keys", "api_keys"), name=name)
        if existing:
            if existing.get("agent_id") != agent_id:
                self.cp.patch(f"/v1/admin/resource-groups/api-keys/{existing['id']}",
                              {"agent_id": agent_id}, tolerate=(400, 404, 409))
            if known_value:
                ok(f"api_key.{label}", f"{name} exists; keeping the value from .demo.env")
                return known_value
            rotated = f"{name}-{dt.datetime.now(dt.timezone.utc):%Y%m%d-%H%M%S}"
            warn(f"api_key.{label}", f"{name} exists but its plaintext is not in .demo.env; "
                                     f"minting a replacement named {rotated}")
            name = rotated
        status, resp = self.cp.post(f"/v1/admin/resource-groups/{gid}/api-keys", {
            "name": name, "description": (f"Development-stage credential for {label}, bound to its agent identity. "
                                          "Refused once the AI System requires workload identity."),
            "access_mode": "shared", "agent_id": agent_id,
        }, tolerate=(409,))
        if status == 409:
            if known_value:
                ok(f"api_key.{label}", f"{name} already exists; keeping the value from .demo.env")
                return known_value
            raise StepError(f"api_key.{label}", f"{name} exists and no plaintext is available")
        value = (resp or {}).get("key_value") or (resp or {}).get("full_key") or (resp or {}).get("key")
        if not value:
            raise StepError(f"api_key.{label}", f"key created but no plaintext returned: {_short(resp, 200)}")
        ok(f"api_key.{label}", f"{name} minted (bound to {agent_id})")
        return value

    # -- 10. human oversight: who decides a held call ------------------------
    def approvers(self) -> None:
        """Who decides the screening agent's held recommendations.

        Default, every edition: an administrator with tool_approval:manage,
        in the Admin Console (Mission Control -> Approvals) or through the
        same control-plane routes (approve.py, `./demo.sh approve`). Nothing
        is created; the step reads the pending count once, which proves the
        route is there and that this administrator may read it
        (tool_approval:read), before the contracts are minted.

        --portal-approver, Enterprise Edition only: additionally the end user
        `underwriter` in an end-user group bound to the demo system, who
        decides in the User Portal (Inbox -> Approvals). The portal lists
        requests whose requester_group_id is one of the caller's groups, and
        group ids come from direct memberships UNION end-user-group bindings,
        so binding the group to the demo system is enough. Portal sign-in
        checks only the password and is_active, and the Inbox tab is
        unconditional, so no portal-visible model is needed and none is made
        visible: the contract closure fingerprints `portal_visible` per model
        binding. End-user groups and their bindings are NOT part of the
        closure, so this step cannot drift a minted contract; it still runs
        before the mint out of caution.
        """
        section("10. Human oversight: who decides a held call")
        self.step("approvers.admin")
        status, resp = self.cp.get(f"{TOOL_APPROVALS_PATH}/pending-count", tolerate=(403, 404))
        if status == 404:
            raise StepError("approvers.admin",
                            f"GET {TOOL_APPROVALS_PATH}/pending-count -> 404: this Control Plane has no "
                            "approval routes, so nobody could decide a held call")
        if status == 403:
            raise StepError("approvers.admin",
                            f"{ADMIN_USER} lacks tool_approval:read (HTTP 403): give the administrator "
                            "tool_approval:read and tool_approval:manage, or provision as one who has them")
        pending = resp.get("pending_count") if isinstance(resp, dict) else None
        ok("approvers.admin", f"{ADMIN_USER} decides held calls in the Admin Console, Mission Control -> "
                              f"Approvals, or with ./demo.sh approve ({pending if pending is not None else '?'} "
                              "pending in the tenant now)")
        if not self.portal_approver:
            return
        self.portal_underwriter()

    def portal_underwriter(self) -> None:
        """Enterprise Edition variant (--portal-approver); see approvers()."""
        section("10e. Portal approver (Enterprise Edition)")
        demo_gid = self.ids["demo_group_id"]

        self.step("portal_user.user")
        _, resp = self.cp.get("/v1/admin/end-users", params={"search": PORTAL_UNDERWRITER_USER, "limit": 100})
        user = find(listing(resp, "users"), username=PORTAL_UNDERWRITER_USER)
        if user:
            ok("portal_user.user", f"{PORTAL_UNDERWRITER_USER} exists (id {user.get('id')}); password unchanged")
        else:
            password = (PORTAL_UNDERWRITER_PASSWORD or self.env.get("PORTAL_UNDERWRITER_PASSWORD")
                        or generate_password())
            status, resp = self.cp.post("/v1/admin/end-users", {
                "username": PORTAL_UNDERWRITER_USER,
                "password": password,
                "email": PORTAL_UNDERWRITER_EMAIL,
                "display_name": PORTAL_UNDERWRITER_DISPLAY,
                "send_welcome_email": False,
            }, tolerate=(409,))
            if status == 409:
                # Username or email taken (the email check is separate): re-read by username.
                _, again = self.cp.get("/v1/admin/end-users", params={"search": PORTAL_UNDERWRITER_USER, "limit": 100})
                user = find(listing(again, "users"), username=PORTAL_UNDERWRITER_USER)
                if not user:
                    raise StepError("portal_user.user",
                                    f"409 on create and no user named {PORTAL_UNDERWRITER_USER}: {_short(resp, 200)}")
                ok("portal_user.user", f"{PORTAL_UNDERWRITER_USER} exists (id {user.get('id')})")
            else:
                user = resp.get("user") if isinstance(resp, dict) and isinstance(resp.get("user"), dict) else resp
                if not isinstance(user, dict) or user.get("id") is None:
                    raise StepError("portal_user.user", f"created but no id in response: {_short(resp, 200)}")
                # Only a password this run actually set is recorded.
                self.ids["underwriter_password"] = password
                ok("portal_user.user", f"{PORTAL_UNDERWRITER_USER} created (id {user['id']}, "
                                       f"'{PORTAL_UNDERWRITER_DISPLAY}', {PORTAL_UNDERWRITER_EMAIL})")
        # EndUser.to_dict() renders the integer id as a string; the members
        # endpoint takes List[int] and the roster carries ints, so coerce.
        try:
            uid = int(user["id"])
        except (TypeError, ValueError):
            raise StepError("portal_user.user", f"end user id is not an integer: {user.get('id')!r}")

        self.step("portal_user.group")
        _, resp = self.cp.get("/v1/admin/end-user-groups", params={"search": UNDERWRITER_GROUP_NAME, "limit": 100})
        group = find(listing(resp, "groups"), name=UNDERWRITER_GROUP_NAME)
        if group:
            ok("portal_user.group", f"{UNDERWRITER_GROUP_NAME} ({group['id']})")
        else:
            status, resp = self.cp.post("/v1/admin/end-user-groups", {
                "name": UNDERWRITER_GROUP_NAME,
                "display_name": UNDERWRITER_GROUP_DISPLAY,
                "description": "Underwriters who decide the screening agent's held recommendations "
                               "in the User Portal (Inbox -> Approvals).",
            }, tolerate=(409,))
            if status == 409:
                _, again = self.cp.get("/v1/admin/end-user-groups", params={"search": UNDERWRITER_GROUP_NAME, "limit": 100})
                group = find(listing(again, "groups"), name=UNDERWRITER_GROUP_NAME)
            else:
                group = resp if isinstance(resp, dict) and resp.get("id") else None
            if not group:
                raise StepError("portal_user.group", f"could not resolve {UNDERWRITER_GROUP_NAME} (HTTP {status})")
            ok("portal_user.group", f"{UNDERWRITER_GROUP_NAME} ({group['id']}) created")
        eug_id = group["id"]

        # Membership goes through the members endpoint (idempotent); a
        # `member_ids` key on the group body is silently dropped.
        self.step("portal_user.membership")
        _, detail = self.cp.post(f"/v1/admin/end-user-groups/{eug_id}/members", {"end_user_ids": [uid]})
        members = listing(detail, "members")
        member_ids = {m.get("id") for m in members} | {m.get("end_user_id") for m in members}
        ok("portal_user.membership", f"{PORTAL_UNDERWRITER_USER} in {UNDERWRITER_GROUP_NAME} "
                                     f"({'confirmed' if uid in member_ids else str(len(members)) + ' member(s)'})")

        self.step("portal_user.binding")
        _, bound = self.cp.get(f"/v1/admin/resource-groups/{demo_gid}/end-user-groups")
        if find(listing(bound, "end_user_groups"), id=eug_id):
            ok("portal_user.binding", f"{UNDERWRITER_GROUP_NAME} already bound to {DEMO_SYSTEM_NAME}")
        else:
            self.cp.post(f"/v1/admin/resource-groups/{demo_gid}/end-user-groups",
                         {"end_user_group_ids": [eug_id]}, tolerate=(409,))
            ok("portal_user.binding", f"{UNDERWRITER_GROUP_NAME} -> {DEMO_SYSTEM_NAME} (held calls visible in the portal)")
        self.ids["underwriter_user_id"] = uid
        self.ids["underwriter_group_id"] = eug_id

    # -- 11. governance -----------------------------------------------------
    def governance(self) -> None:
        section("11. Governance")
        demo_gid = self.ids["demo_group_id"]
        fraud_gid = self.ids["fraud_group_id"]
        self._guardrails([demo_gid, fraud_gid])
        self._argument_policy(demo_gid)
        self._limits(demo_gid, fraud_gid)
        self._envelope(demo_gid)

    def _guardrails(self, group_ids: List[str]) -> None:
        """Two configs. The org baseline (prompt injection, secrets) is bound
        to the org group and reaches both systems through inheritance; the
        system config keeps only what is specific to the demo system (banned
        marketing claims on model output). The nearest ancestor config matches
        first, so the baseline must not be repeated on the children."""
        self.step("guardrails.baseline")
        org = self.ids["org_group_id"]
        _, resp = self.cp.get("/v1/admin/guardrails/configs")
        rows = listing(resp, "configs")
        baseline = find(rows, name=BASELINE_GUARDRAIL_NAME)
        if baseline:
            ok("guardrails.baseline", f"{BASELINE_GUARDRAIL_NAME} ({baseline['id']})")
        else:
            on = {"chat_input", "mcp_input", "mcp_output", "a2a_inbound"}
            payload = {
                "name": BASELINE_GUARDRAIL_NAME,
                "description": "Company-wide baseline, inherited by every AI System under Borealis: prompt "
                               "injection blocked on model input, tool output and A2A inbound; secrets blocked "
                               "on model and tool input. Everything else off.",
                "enabled": True,
                "group_ids": [org],
                "surfaces": {s: (s in on) for s in ALL_SURFACES},
                "builtin": {
                    "prompt_injection_enabled": True, "prompt_injection_action": "block",
                    "prompt_injection_surfaces": ["chat_input", "mcp_output", "a2a_inbound"],
                    "prompt_injection_per_surface": {
                        "chat_input": {"enabled": True, "action": "block"},
                        "mcp_output": {"enabled": True, "action": "block"},
                        "a2a_inbound": {"enabled": True, "action": "block"},
                    },
                    "jailbreak_enabled": False,
                    "pii_enabled": False,
                    "toxic_content_enabled": False,
                    "secrets_enabled": True, "secrets_action": "block",
                    "secrets_surfaces": ["chat_input", "mcp_input"],
                    "secrets_per_surface": {
                        "chat_input": {"enabled": True, "action": "block"},
                        "mcp_input": {"enabled": True, "action": "block"},
                    },
                    "banned_words": [], "banned_words_surfaces": [],
                    "banned_patterns_surfaces": [],
                },
            }
            _, resp = self.cp.post("/v1/admin/guardrails/configs", payload, tolerate=(409,))
            ok("guardrails.baseline", f"{BASELINE_GUARDRAIL_NAME} ({ident(resp, 'config') or 'exists'}) bound to {ORG_NAME}")

        self.step("guardrails.system")
        system_surfaces = {s: (s == "chat_output") for s in ALL_SURFACES}
        system_builtin = {
            "prompt_injection_enabled": False, "prompt_injection_surfaces": [],
            "jailbreak_enabled": False,
            "pii_enabled": False,
            "toxic_content_enabled": False,
            "secrets_enabled": False, "secrets_surfaces": [],
            "banned_words": BANNED_WORDS,
            "banned_words_surfaces": ["chat_output"],
            "banned_words_per_surface": {
                "chat_output": {"enabled": True, "action": "block", "words": BANNED_WORDS},
            },
            "banned_patterns_surfaces": [],
        }
        description = ("Demo-system specific: marketing claims banned on model output. Prompt injection and "
                       "secrets come from the inherited Borealis baseline. PII detection is deliberately off: "
                       "letters carry the applicant's name.")
        existing = find(rows, name=GUARDRAIL_NAME)
        if existing:
            ok("guardrails.system", f"{GUARDRAIL_NAME} ({existing['id']})")
            return
        payload = {
            "name": GUARDRAIL_NAME, "description": description, "enabled": True,
            "group_ids": group_ids, "surfaces": system_surfaces, "builtin": system_builtin,
        }
        _, resp = self.cp.post("/v1/admin/guardrails/configs", payload, tolerate=(409,))
        ok("guardrails.system", f"{GUARDRAIL_NAME} ({ident(resp, 'config') or 'exists'}) bound to both systems")

    def _argument_policy(self, gid: str) -> None:
        self.step("argument_policy")
        _, resp = self.cp.get("/v1/admin/argument-policies")
        existing = find(listing(resp, "policies", "argument_policies"), name=ARG_POLICY_NAME)
        if existing:
            if (existing.get("group_ids") or []) == [gid]:
                ok("argument_policy", f"{ARG_POLICY_NAME} ({existing['id']}) bound to the demo system: unchanged")
                return
            # A change of the groups names the revision it was read at (409 stale_revision otherwise).
            self.cp.patch(f"/v1/admin/argument-policies/{existing['id']}/groups",
                          {"group_ids": [gid], "revision": existing.get("revision")})
            ok("argument_policy", f"{ARG_POLICY_NAME} ({existing['id']}) rebound")
            return
        payload = {
            "name": ARG_POLICY_NAME,
            "description": "Human oversight (Art 14): a decline or a loan over 25,000 EUR is held for an "
                           "underwriter before applications_set_recommendation is executed.",
            # The policy names the server whose tool it judges.
            "surface": "mcp_input",
            "target": mcp_target(self.ids["applications_mcp_server_id"], "applications_set_recommendation"),
            "argument_key": "*",
            "analyzer": "json",
            "analyzer_config": {"schema": {"required": ["recommendation", "amount_eur"]}},
            "severity": "deny", "enabled": True,
            "rules": [
                {"deny_if": "schema_invalid", "severity": "deny",
                 "message": "recommendation and amount_eur are required."},
                {"deny_if": "field_eq", "field": "recommendation", "value": "decline",
                 "severity": "approval_required",
                 "message": "Adverse recommendations are reviewed by an underwriter."},
                {"deny_if": "field_gt", "field": "amount_eur", "value": 25000,
                 "severity": "approval_required",
                 "message": "Loans over 25,000 EUR are reviewed by an underwriter."},
            ],
            "group_ids": [gid],
        }
        status, resp = self.cp.post("/v1/admin/argument-policies", payload, tolerate=(409,))
        ok("argument_policy", f"{ARG_POLICY_NAME} ({ident(resp, 'policy') or 'exists'})")

    def _limits(self, demo_gid: str, fraud_gid: str) -> None:
        self.step("limits")
        self.cp.patch(f"/v1/admin/resource-groups/{demo_gid}/llm-global-limits", {"llm_global_limits": {
            # gpt-5.5 on the Responses route costs about 1.8 cents per run; a
            # normal day (150 to 300 applications) needs 3 to 6 USD; the
            # daily limit leaves room above that.
            "budget": {"daily_limit_usd": 15.0, "monthly_limit_usd": 300.0,
                       "daily_warning_percent": 80, "monthly_warning_percent": 80},
            "throughput": {"max_requests_per_minute": 60},
            "concurrency": {"max_concurrent": 2},
        }}, tolerate=(400, 422))
        ok("limits.demo.llm", "budget 15/day 300/month USD (warn 80%), 60 rpm, concurrency 2")
        self.cp.patch(f"/v1/admin/resource-groups/{demo_gid}/mcp-global-limits", {"mcp_global_limits": {
            "frequency": {"max_calls_per_hour": 600},
        }}, tolerate=(400, 422))
        ok("limits.demo.mcp", "600 calls/hour")
        self.cp.patch(f"/v1/admin/resource-groups/{demo_gid}/skill-global-limits", {"skill_global_limits": {
            "execution": {"daily_limit": 500},
        }}, tolerate=(400, 422))
        ok("limits.demo.skill", "500 executions/day")
        self.cp.patch(f"/v1/admin/resource-groups/{fraud_gid}/llm-global-limits", {"llm_global_limits": {
            "budget": {"daily_limit_usd": 2.0, "monthly_limit_usd": 40.0,
                       "daily_warning_percent": 80, "monthly_warning_percent": 80},
        }}, tolerate=(400, 422))
        ok("limits.fraud.llm", "budget 2/day 40/month USD")

    def _envelope(self, gid: str) -> None:
        self.step("envelope")
        _, cur = self.cp.get(f"/v1/admin/ai-systems/{gid}/envelope", tolerate=(404,))
        known = set((cur or {}).get("known_terms") or {}) if isinstance(cur, dict) else set()
        terms = dict(ENVELOPE)
        if known:
            unknown = [t for t in terms if t not in known]
            for t in unknown:
                terms.pop(t)
            if unknown:
                warn("envelope", f"dropped terms the gateway does not know: {unknown}")
        have = (cur or {}).get("operating_envelope") or {} if isinstance(cur, dict) else {}
        if all(abs(float(have.get(k, -1)) - float(v)) < 1e-9 for k, v in terms.items()):
            ok("envelope", f"{len(terms)} term(s) already set")
            return
        merged = dict(have)
        merged.update(terms)
        self.cp.put(f"/v1/admin/ai-systems/{gid}/envelope", {"operating_envelope": merged}, tolerate=(422,))
        ok("envelope", f"{len(terms)} term(s) set")

    # -- 11. assurance ------------------------------------------------------
    # -- 11e. runtime hooks (Enterprise Edition) -----------------------------
    def runtime_hooks_setup(self) -> None:
        """The screening agent's own tool, write_file, governed through runtime
        hooks: declared on the demo system with the mode, granted to the
        screening agent, and confined by two host-tool argument policies (the
        path under /letters/, a decline letter held for an underwriter).
        Idempotent: each is written only when it differs."""
        section("11e. Runtime hooks (Enterprise Edition)")
        gid = self.ids["demo_group_id"]
        self.step("runtime_hooks.settings")
        path = f"{RUNTIME_HOOKS_PREFIX}/ai-systems/{gid}"
        _, cur = self.cp.get(path)
        cur = cur if isinstance(cur, dict) else {}
        mode = cur.get("mode") if cur.get("mode") in RUNTIME_HOOKS_MODES_KEPT else RUNTIME_HOOKS_MODE
        if self.require_hooks:
            mode = RUNTIME_HOOKS_MODE_REQUIRED
        want = {
            "mode": mode,
            "declared_host_tools": copy.deepcopy(DECLARED_HOST_TOOLS),
            # Kept as the console left them: setup.py owns the mode's default and the tools only.
            "evaluations_per_minute": cur.get("evaluations_per_minute"),
            "hold_principal_on_critical": cur.get("hold_principal_on_critical", True),
        }
        have_tools = sorted((cur.get("declared_host_tools") or []), key=lambda t: str(t.get("name")))
        summary = f"mode {mode}, host tool {HOST_TOOL}"
        if cur.get("mode") == mode and have_tools == DECLARED_HOST_TOOLS:
            ok("runtime_hooks.settings", summary)
        else:
            self.cp.put(path, want)
            ok("runtime_hooks.settings", f"{summary} (written)")

        self.step("runtime_hooks.grant")
        aid = self.ids["screening_agent_id"]
        grants_path = f"{RUNTIME_HOOKS_PREFIX}/agents/{aid}/grants"
        _, have = self.cp.get(grants_path)
        if find(listing(have, "grants"), action_type=HOST_TOOL_ACTION, target=HOST_TOOL, effect="allow"):
            ok("runtime_hooks.grant", f"{SCREENING_IDENTITY} may run {HOST_TOOL}")
        else:
            self.cp.post(grants_path, {"action_type": HOST_TOOL_ACTION, "target": HOST_TOOL, "effect": "allow"},
                         tolerate=(409,))
            ok("runtime_hooks.grant", f"{SCREENING_IDENTITY} may run {HOST_TOOL} (granted)")

        self.step("runtime_hooks.policies")
        _, rows = self.cp.get(f"{RUNTIME_HOOKS_PREFIX}/argument-policies")
        rows = rows if isinstance(rows, list) else listing(rows, "policies")
        for policy in HOST_TOOL_POLICIES:
            stored = find(rows, name=policy["name"])
            if stored is None:
                _, resp = self.cp.post(f"{RUNTIME_HOOKS_PREFIX}/argument-policies", policy_body(policy, gid))
                ok("runtime_hooks.policy", f"{policy['name']} ({ident(resp) or 'created'})")
            elif policy_differs(stored, policy, gid):
                self.cp.put(f"{RUNTIME_HOOKS_PREFIX}/argument-policies/{stored['id']}", policy_body(policy, gid))
                ok("runtime_hooks.policy", f"{policy['name']} ({stored['id']}) converged")
            else:
                ok("runtime_hooks.policy", f"{policy['name']} ({stored['id']})")

    def consumption_setup(self) -> None:
        """The run policy that consumes the fraud screener's outcome: a recommendation
        is recorded only against a fresh screening of this version of the application.
        Created in audit (what it would refuse is recorded, nothing is refused);
        --enforce-consumption moves it to enforce, and a re-run keeps the mode it is in.
        Needs the screener's catalogue to require the record, the as_of and the ruleset
        (outcomes.json): the Control Plane refuses the policy otherwise."""
        section("11d. Run policy: recommendations consume the screening")
        gid, fraud_gid = self.ids["demo_group_id"], self.ids["fraud_group_id"]
        self.step("run_policies.edge")
        _, resp = self.cp.get(f"/v1/admin/ai-systems/{gid}/dependencies")
        edge = find(listing(resp, "dependencies"), depends_on_system_id=fraud_gid)
        if edge is None:
            raise StepError("run_policies.edge", f"{DEMO_SYSTEM_NAME} has no dependency on {FRAUD_SYSTEM_NAME}; "
                                                 "step 9b declares it")
        self.step("run_policies.consumption")
        want = scene_policies.consumption_policy(
            APPLICATIONS_MCP_NAME, edge["id"], "enforce" if self.enforce_consumption else "audit")
        base = f"/v1/admin/ai-systems/{gid}/run-policies"
        _, resp = self.cp.get(base)
        stored = find(listing(resp, "policies", "run_policies"), id=want["id"])
        if stored is None:
            status, resp = self.cp.post(base, want, tolerate=(409, 422))
            if status == 422:
                raise StepError("run_policies.consumption", f"the Control Plane refused the policy: "
                                                            f"{_short(resp, 400)}")
            ok("run_policies.consumption", f"{want['id']} created in {want['mode']}")
        elif scene_policies.consumption_differs(stored, want, keep_mode=not self.enforce_consumption):
            keep = stored.get("mode") if not self.enforce_consumption else want["mode"]
            status, resp = self.cp.put(f"{base}/{want['id']}", {**want, "mode": keep}, tolerate=(422,))
            if status == 422:
                raise StepError("run_policies.consumption", f"the Control Plane refused the policy: "
                                                            f"{_short(resp, 400)}")
            ok("run_policies.consumption", f"{want['id']} converged ({keep})")
        else:
            ok("run_policies.consumption", f"{want['id']} ({stored.get('mode')})")

    def customer_acs_setup(self) -> None:
        """The customer's ACS manifests on the loan AI System, in enforce: the Rego half
        (letters, the approval rule, scope all: hooked actions and gateway tool calls)
        and the Cedar half (a decline letter names its reason code, scope hooks). The
        manifest's `pii` annotator is bound to a PII guardrail config made for it."""
        section("11f. Customer ACS manifests (Enterprise Edition)")
        gid = self.ids["demo_group_id"]
        self.step("acs.guardrail")
        _, resp = self.cp.get("/v1/admin/guardrails/configs")
        configs = listing(resp, "configs")
        config = find(configs, name=scene_policies.PII_GUARDRAIL_NAME)
        if config is None:
            _, made = self.cp.post("/v1/admin/guardrails/configs", scene_policies.pii_guardrail_payload(ALL_SURFACES),
                                   tolerate=(409,))
            config_id = ident(made, "config")
            ok("acs.guardrail", f"{scene_policies.PII_GUARDRAIL_NAME} ({config_id}) created")
        else:
            config_id = config["id"]
            ok("acs.guardrail", f"{scene_policies.PII_GUARDRAIL_NAME} ({config_id})")
        self.step("acs.output_redaction")
        out_config = find(configs, name=scene_policies.OUTPUT_GUARDRAIL_NAME)
        if out_config is None:
            _, made = self.cp.post("/v1/admin/guardrails/configs",
                                   scene_policies.output_guardrail_payload(ALL_SURFACES, gid), tolerate=(409,))
            ok("acs.output_redaction", f"{scene_policies.OUTPUT_GUARDRAIL_NAME} ({ident(made, 'config')}) created")
        else:
            ok("acs.output_redaction", f"{scene_policies.OUTPUT_GUARDRAIL_NAME} ({out_config['id']})")
        settings_path = f"{RUNTIME_HOOKS_PREFIX}/ai-systems/{gid}"
        _, current = self.cp.get(settings_path)
        wanted = scene_policies.output_surfaces((current or {}).get("guardrail_surfaces") if isinstance(current, dict) else {})
        self.cp.put(f"{settings_path}/guardrail-surfaces", wanted)
        ok("acs.output_redaction", f"PII redaction on host_output: {wanted['host_output']}")
        self.step("acs.attachments")
        base = f"{RUNTIME_HOOKS_PREFIX}/ai-systems/{gid}/acs-attachments"
        _, resp = self.cp.get(base)
        stored_rows = listing(resp, "attachments")
        try:
            bodies = scene_policies.acs_attachment_bodies(config_id, acs_catalog_ids(self.ids))
        except KeyError as exc:
            raise StepError("acs.attachments", f"the ACS catalog needs {exc.args[0]}, which setup has not made") from exc
        except ValueError as exc:
            raise StepError("acs.attachments", str(exc)) from exc
        for body in bodies:
            stored = find(stored_rows, name=body["name"])
            if stored is None:
                status, resp = self.cp.post(base, body, tolerate=(409, 422))
                if status in (409, 422):
                    raise StepError("acs.attachments", acs_refusal(body["name"], resp))
                ok("acs.attachment", f"{body['name']} created (position {body['position']}, scope {body['scope']})")
            else:
                status, resp = self.cp.put(f"{base}/{stored['id']}", body, tolerate=(409, 422))
                if status in (409, 422):
                    raise StepError("acs.attachments", acs_refusal(body["name"], resp))
                ok("acs.attachment", f"{body['name']} ({stored['id']}) converged")

    def dotnet_agent_setup(self) -> None:
        """The .NET letters agent: a workload identity of its own (its SPIFFE ID, its
        release declared from the project file), a member of the demo system, and allowed
        to run the host tool write_file. The letters policies judge it like any other agent."""
        section("11h. The .NET letters agent (Enterprise Edition)")
        gid = self.ids["demo_group_id"]
        aid = self._ensure_identity("dotnet", DOTNET_IDENTITY,
                                    "The .NET letters agent's workload identity (the loan letters through runtime hooks).",
                                    "Credit Risk", gid, [], DOTNET_DIST, DOTNET_SPIFFE_ID)
        self.ids["dotnet_agent_id"] = aid
        self.step("runtime_hooks.dotnet_grant")
        grants_path = f"{RUNTIME_HOOKS_PREFIX}/agents/{aid}/grants"
        _, have = self.cp.get(grants_path)
        if find(listing(have, "grants"), action_type=HOST_TOOL_ACTION, target=HOST_TOOL, effect="allow"):
            ok("runtime_hooks.dotnet_grant", f"{DOTNET_IDENTITY} may run {HOST_TOOL}")
        else:
            self.cp.post(grants_path, {"action_type": HOST_TOOL_ACTION, "target": HOST_TOOL, "effect": "allow"},
                         tolerate=(409,))
            ok("runtime_hooks.dotnet_grant", f"{DOTNET_IDENTITY} may run {HOST_TOOL} (granted)")

    def fraud_hooks_setup(self) -> None:
        """--require-hooks: the fraud screener's AI System is `required` too, so a
        delegation that reaches it must come through hooks (its host joins the
        caller's run)."""
        section("11g. Fraud screener requires runtime hooks (Enterprise Edition)")
        self.step("runtime_hooks.fraud")
        path = f"{RUNTIME_HOOKS_PREFIX}/ai-systems/{self.ids['fraud_group_id']}"
        _, cur = self.cp.get(path)
        cur = cur if isinstance(cur, dict) else {}
        if cur.get("mode") == RUNTIME_HOOKS_MODE_REQUIRED:
            ok("runtime_hooks.fraud", f"{FRAUD_SYSTEM_NAME} mode required")
            return
        self.cp.put(path, {"mode": RUNTIME_HOOKS_MODE_REQUIRED,
                           "declared_host_tools": cur.get("declared_host_tools") or [],
                           "evaluations_per_minute": cur.get("evaluations_per_minute"),
                           "hold_principal_on_critical": cur.get("hold_principal_on_critical", True)})
        ok("runtime_hooks.fraud", f"{FRAUD_SYSTEM_NAME} mode required (written)")

    def assurance(self) -> None:
        section("12. Assurance")
        demo_gid = self.ids["demo_group_id"]
        fraud_gid = self.ids["fraud_group_id"]
        self.step("liveness")
        self.cp.put(f"/v1/admin/ai-systems/{demo_gid}/liveness", {
            "mode": "continuous", "window_seconds": 1800, "grace_seconds": 600,
            "expected_min_runs": 1, "enabled": True,
        }, tolerate=(409,))
        _, live = self.cp.get(f"/v1/admin/ai-systems/{demo_gid}/liveness", tolerate=(404,))
        configured = bool(isinstance(live, dict) and live.get("configured"))
        ok("liveness.demo", f"continuous, window 1800s, grace 600s, min 1 run (configured={configured})")
        self.cp.put(f"/v1/admin/ai-systems/{fraud_gid}/liveness", {"mode": "on_demand", "enabled": True},
                    tolerate=(409, 422))
        ok("liveness.fraud", "on_demand")

        self.step("response_policy")
        _, resp = self.cp.get(f"/v1/admin/ai-systems/{demo_gid}/response-policies", tolerate=(404,))
        existing = find(listing(resp, "policies"), name=RESPONSE_POLICY_NAME)
        if existing:
            ok("response_policy", f"{RESPONSE_POLICY_NAME} ({existing['id']})")
        else:
            status, resp = self.cp.post(f"/v1/admin/ai-systems/{demo_gid}/response-policies", {
                "name": RESPONSE_POLICY_NAME,
                "description": "Art 9 risk management: high or critical drift moves the system to "
                               "approval_required until a human restores it.",
                "enabled": True, "signal_kind": "drift", "severity_at_least": "high",
                "actions": [{"kind": "set_autonomy", "level": "approval_required"}],
                "allow_suspend": False, "require_human_to_restore": True,
                "response_cooldown_seconds": 3600,
            }, tolerate=(409,))
            ok("response_policy", f"{RESPONSE_POLICY_NAME} ({ident(resp, 'policy') or 'exists'})")

        self.data_scope()
        self.run_continuity()

        self.step("checks")
        _, resp = self.cp.get("/v1/admin/assurance-checks", tolerate=(404,))
        existing_rows = listing(resp, "checks", "items")
        for spec in CHECKS:
            row = find(existing_rows, name=spec["name"])
            if row is None:
                _, verdict = self.cp.post("/v1/admin/assurance-checks/compile",
                                          {"expression": spec["expression"], "output": "boolean"},
                                          tolerate=(400, 422, 503))
                if isinstance(verdict, dict) and verdict.get("ok") is False:
                    raise StepError("checks", f"{spec['name']}: expression rejected: {verdict.get('errors')}")
                _, row = self.cp.post("/v1/admin/assurance-checks", {
                    "name": spec["name"], "description_nl": spec["description_nl"],
                    "scope": {"ai_system_ids": [demo_gid]}, "tier": "deterministic",
                    "evaluator": {"expression": spec["expression"]}, "output": "boolean",
                    "threshold": {"kind": "value", "op": "eq", "value": True, "severity": spec["severity"]},
                    "route_to_inbox": True,
                })
                created = True
            else:
                created = False
            if isinstance(row, dict) and not row.get("enabled"):
                self.cp.patch(f"/v1/admin/assurance-checks/{row['id']}", {"enabled": True}, tolerate=(409,))
            ok("checks", f"{spec['name']} ({(row or {}).get('id')}) {'created and ' if created else ''}enabled")

    # -- 12. compliance -----------------------------------------------------
    def compliance(self) -> None:
        section("13. Compliance")
        demo_gid = self.ids["demo_group_id"]
        fraud_gid = self.ids["fraud_group_id"]

        self.step("frameworks")
        for fid in ("eu-ai-act", "gdpr"):
            status, _ = self.cp.patch(f"/v1/admin/compliance/frameworks/{fid}", {"enabled": True},
                                      tolerate=(404, 409))
            (ok if status < 400 else warn)("frameworks", f"{fid} {'enabled' if status < 400 else f'HTTP {status}'}")

        self.step("profile")
        core = {
            "operator_role": "builder", "jurisdictions": ["EU", "SE"],
            "entities": {"provider": ORG_DISPLAY, "deployer": ORG_DISPLAY},
            "dates": {"put_into_service": PUT_INTO_SERVICE},
            "sensitivity": {"personal_data": True, "financial": True},
            "interacts_with_natural_persons": True, "generates_synthetic_content": False,
            "automated_decisions_about_persons": True, "two_phase_actions": True,
            "oversight_assignment": "Underwriter on duty (credit-risk@borealis.example)",
        }
        # annex / annex_iii_area / conformity_assessment are choices, not prose:
        # the platform's vocabulary is none | annex_i | annex_iii, the area
        # number 1 to 8, and internal | notified_body (what the console's
        # profile form offers). The point within the area goes in the notes.
        demo_core = dict(core, notes="Annex III point 5(b): evaluation of the creditworthiness of "
                                     "natural persons. Conformity assessment by internal control "
                                     "(Annex VI); demo.")
        demo_profile = {
            "core": demo_core,
            "frameworks": {"eu-ai-act": {
                "role": "provider_and_deployer", "risk_tier": "high", "in_scope": True,
                "annex": "annex_iii", "annex_iii_area": "5",
                "conformity_assessment": "internal",
                "instructions_for_use_reference": "brutor-demo-setup/docs/instructions-for-use.md",
                "qms_reference": "brutor-demo-setup/docs/risk-assessment.md",
                "ai_literacy_reference": "brutor-demo-setup/docs/instructions-for-use.md#staff-training",
            }},
        }
        fraud_core = dict(core, automated_decisions_about_persons=False,
                          notes="Annex III point 5(b) excludes AI systems used to detect financial "
                                "fraud (Art 6(3)), so this system is declared minimal risk.")
        fraud_profile = {
            "core": fraud_core,
            "frameworks": {"eu-ai-act": {
                "role": "provider_and_deployer", "risk_tier": "minimal", "in_scope": True,
                "annex": "annex_iii", "annex_iii_area": "5",
            }},
        }
        self._put_profile("demo", demo_gid, demo_profile)
        self._put_profile("fraud", fraud_gid, fraud_profile)

        self.step("evidence")
        _, have = self.cp.get(f"/v1/admin/ai-systems/{demo_gid}/evidence", tolerate=(404,))
        have_rows = listing(have, "evidence", "items")
        for kind, title, filename, notes, assessor in EVIDENCE:
            if find(have_rows, kind=kind, title=title):
                ok("evidence", f"{kind}: {title} (exists)")
                continue
            path = os.path.join(DOCS_DIR, filename)
            if not os.path.exists(path):
                warn("evidence", f"{filename} missing; {kind} row not created")
                continue
            self.cp.post(f"/v1/admin/ai-systems/{demo_gid}/evidence", {
                "kind": kind, "title": title, "notes": notes,
                "uri": f"brutor-demo-setup/docs/{filename}", "sha256": sha256_file(path),
                "assessor": assessor, "independent": False,
                "produced_at": now_iso(), "valid_until": plus_days_iso(365),
            }, tolerate=(409,))
            ok("evidence", f"{kind}: {title} (sha256 of {filename})")

        self.step("notice")
        self.cp.put("/v1/admin/compliance/notice-configs",
                    {"enabled": True, "surface": "inline", "texts": {"en": NOTICE_TEXT}},
                    params={"ai_system_id": demo_gid}, tolerate=(409,))
        ok("notice", "Art 50 inline notice (en) on the demo system")

        self.step("assets")
        status, _ = self.cp.post("/v1/admin/assets/sync", {}, tolerate=(400, 404))
        (ok if status < 400 else warn)("assets", "asset register synced" if status < 400 else f"HTTP {status}")

        self.step("report")
        _, reports = self.cp.get("/v1/admin/compliance/reports",
                                 params={"ai_system_id": demo_gid, "framework_id": "eu-ai-act"},
                                 tolerate=(404,))
        existing = [r for r in listing(reports, "items", "reports")
                    if r.get("ai_system_id") == demo_gid and r.get("framework_id") == "eu-ai-act"
                    and r.get("cadence") == "monthly"]
        if existing:
            ok("report", f"monthly EU AI Act report present ({existing[0].get('id')})")
        else:
            status, resp = self.cp.post("/v1/admin/compliance/reports", {
                "framework_id": "eu-ai-act", "cadence": "monthly", "ai_system_id": demo_gid,
            }, tolerate=(400, 404, 409, 422, 503))
            if status < 400:
                ok("report", f"monthly EU AI Act report generated ({ident(resp, 'report')})")
            else:
                warn("report", f"could not generate the monthly report (HTTP {status}): {_short(resp, 160)}")

    def data_scope(self) -> None:
        """The demo system's run data scope (DATA_SCOPE), in `enforce`. It is
        part of the contract closure, so it is written only when it differs: an
        unchanged re-run must not drift the contract. A scope an operator moved
        to `audit` is moved back: under `audit` no action is protected, and the
        run identity scene (verify.py) needs a protected action."""
        self.step("data_scope")
        gid = self.ids["demo_group_id"]
        _, cur = self.cp.get(f"/v1/admin/ai-systems/{gid}/data-scope", tolerate=(404,))
        cur = cur if isinstance(cur, dict) else {}
        want = data_scope_for(getattr(self, "runtime_hooks", False), self.ids)
        if cur.get("mode") == "audit":
            warn("data_scope", "the scope was in audit: moved to enforce (protected actions need the run handle; "
                               "DESIGN.md section 5.12)")

        def norm(cfg: Dict[str, Any]) -> Dict[str, Any]:
            out = {k: cfg.get(k) for k in DATA_SCOPE_FIELDS}
            for k in ("keys", "rules"):
                out[k] = sorted((json.dumps(r, sort_keys=True) for r in out[k] or []))
            out["unscoped_tools"] = sorted(out["unscoped_tools"] or [])
            return out

        summary = (f"{want['mode']}, {len(want['rules'])} rules over "
                   f"{', '.join(k['key'] for k in want['keys'])}")
        if norm(cur) == norm(want):
            ok("data_scope", summary)
            return
        _, resp = self.cp.put(f"/v1/admin/ai-systems/{gid}/data-scope", want)
        ok("data_scope", f"{summary} (written)")
        # Advice for enforce (the agent declares a scope in every application run).
        for note in (resp or {}).get("warnings") or [] if isinstance(resp, dict) else []:
            warn("data_scope", str(note))

    def run_continuity(self) -> None:
        """The demo system's run continuity (RUN_CONTINUITY), through
        `PUT /v1/admin/ai-systems/{id}/run-continuity`; written only when the
        stored value differs (it is in the contract closure). Reports the value
        the gateway enforces and the protected actions it names."""
        self.step("run_continuity")
        gid = self.ids["demo_group_id"]
        path = f"/v1/admin/ai-systems/{gid}/run-continuity"
        _, cur = self.cp.get(path, tolerate=(404,))
        cur = cur if isinstance(cur, dict) else {}
        written = cur.get("run_continuity") != RUN_CONTINUITY
        if written:
            _, cur = self.cp.put(path, {"run_continuity": RUN_CONTINUITY})
            cur = cur if isinstance(cur, dict) else {}
        source = cur.get("effective_source") if isinstance(cur.get("effective_source"), dict) else {}
        protected = sorted(a.get("action") for a in cur.get("protected_actions") or [] if isinstance(a, dict))
        ok("run_continuity", f"{RUN_CONTINUITY}{' (written)' if written else ''}; enforced "
                             f"{cur.get('effective') or '?'} ({source.get('kind') or '?'}), "
                             f"{len(protected)} protected action(s)")
        if cur.get("effective") not in ("required_for_protected", "required"):
            raise StepError("run_continuity", f"the gateway enforces {cur.get('effective')!r}, not {RUN_CONTINUITY}")
        if not protected:
            warn("run_continuity", "no protected action: the data scope is not enforced, so the run identity "
                                   "scene has nothing to refuse")

    def _put_profile(self, label: str, gid: str, profile: Dict[str, Any]) -> None:
        dropped: List[str] = []
        for _ in range(12):
            status, resp = self.cp.put(f"/v1/admin/compliance/ai-systems/{gid}/profile", profile,
                                       tolerate=(422,))
            if status != 422:
                suffix = f"; dropped {dropped}" if dropped else ""
                ok(f"profile.{label}", f"EU AI Act profile written{suffix}")
                return
            detail = resp.get("detail") if isinstance(resp, dict) else resp
            path = _offending_path(str(detail))
            if not path or not _drop_path(profile, path):
                raise StepError(f"profile.{label}", f"422 not attributable to a key: {_short(detail, 300)}")
            dropped.append(path)
        raise StepError(f"profile.{label}", f"gave up after dropping {dropped}")

    # -- 13. contract and gate ---------------------------------------------
    def contract_and_gate(self) -> None:
        section("14. Contract and lifecycle gate")
        if self.skip_lifecycle:
            warn("lifecycle", "--skip-lifecycle given; contracts not minted, stages unchanged")
            return
        # The service first: the demo system's contract carries
        # the fraud screener's ACTIVE contract hash (its dependency edge follows
        # it), so promoting the screener after the demo system would leave the
        # demo system config-drifted the moment setup finished.
        # The administrator mints; the contract approver, another person,
        # approves and promotes (four eyes). The approver is signed in only
        # when a draft waits for a decision: a re-run whose contracts are
        # active and unchanged touches no account.
        approver: Optional[Client] = None
        for label, owner in (("fraud", FRAUD_OWNER), ("demo", DEMO_OWNER)):
            gid = self.ids[f"{label}_group_id"]
            step = f"contract.{label}"
            self.step(step)
            _, resp = self.cp.post(f"/v1/admin/ai-systems/{gid}/contracts", {}, tolerate=(409,))
            contract = resp.get("contract") if isinstance(resp, dict) and isinstance(resp.get("contract"), dict) else resp
            cid = (contract or {}).get("id") if isinstance(contract, dict) else None
            created = bool(isinstance(resp, dict) and resp.get("created"))
            if not cid:
                raise StepError(step, f"no contract id in the mint answer: {_short(resp, 160)}")
            status = contract.get("status")
            minted = "minted" if created else "unchanged"
            if status == "active":
                ok(step, f"v{contract.get('version')} {cid} ({minted}), already active, approved by "
                         f"{contract.get('approved_by') or '?'}")
            elif status == "draft":
                if approver is None:
                    approver = self.contract_approver()
                self.decide_contract(approver, step, contract, owner)
                ok(step, f"v{contract.get('version')} {cid} ({minted} by {ADMIN_USER}), approved and promoted "
                         f"by {APPROVER_USER} (four eyes)")
            else:
                # The latest contract for this configuration was rejected (or
                # is no longer the latest): a person's decision, which setup
                # does not overturn by minting the same configuration again.
                raise StepError(step, f"contract v{contract.get('version')} {cid} is {status}"
                                      + (f" ({contract.get('rejection_reason')})" if contract.get("rejection_reason") else "")
                                      + ": change the configuration, or mint a new draft in the Admin Console "
                                        "(AI Systems -> Contract), then re-run setup")

            self.step(f"lifecycle.{label}")
            _, life = self.cp.get(f"/v1/admin/ai-systems/{gid}/lifecycle")
            stage = (life or {}).get("current_stage") if isinstance(life, dict) else None
            if stage == "active":
                ok(f"lifecycle.{label}", "already active")
                continue
            for to_stage in ("approved", "active"):
                if stage == to_stage or (to_stage == "approved" and stage == "active"):
                    continue
                status, resp = self.cp.post(f"/v1/admin/ai-systems/{gid}/lifecycle",
                                            {"to_stage": to_stage, "approved_by": owner},
                                            tolerate=(400, 409, 422))
                if status == 409:
                    self.print_gate_refusal(label, to_stage, resp)
                    sys.exit(1)
                if status >= 400:
                    raise StepError(f"lifecycle.{label}", f"HTTP {status}: {_short(resp, 300)}")
                stage = to_stage
                ok(f"lifecycle.{label}", f"-> {to_stage} (approved_by {owner})")

    def decide_contract(self, approver: "Client", step: str, contract: Dict[str, Any], owner: str) -> None:
        """Approve (unless already approved) and promote a draft as the
        approver. The approver never minted it, so `403
        self_approval_refused` cannot happen; it, like any other refusal,
        stops setup by name. The approver's session is a Console one (a
        password sign-in without `client_kind: cli`): the decision routes ask
        a second-factor step-up only of a CLI session."""
        cid = contract["id"]
        approver.step = step
        decisions = (
            ("approve", f"/v1/admin/contracts/{cid}/approve",
             {"note": f"Reviewed for {owner} (demo): approved by {APPROVER_USER}, minted by {ADMIN_USER}"}),
            ("promote", f"/v1/admin/contracts/{cid}/promote", {}),
        )
        for verb, path, body in decisions:
            if verb == "approve" and contract.get("is_approved"):
                continue
            status, resp = approver.post(path, body, tolerate=range(400, 600))
            if status < 400:
                continue
            detail = resp.get("detail") if isinstance(resp, dict) else None
            code = (detail.get("code") if isinstance(detail, dict) else None) or (
                resp.get("code") if isinstance(resp, dict) else None)
            if code == SELF_APPROVAL_REFUSED:
                raise StepError(step, f"{verb} refused as a self-approval (HTTP {status}): the Control Plane "
                                      f"takes {APPROVER_USER} for the minter of contract v{contract.get('version')}, "
                                      f"which {contract.get('created_by') or '?'} minted")
            raise StepError(step, f"{APPROVER_USER}: POST {path} -> HTTP {status}: {_short(resp, 300)}")

    def contract_approver(self) -> "Client":
        """`approver`, found or created, signed in (a Client of its own), and
        holding ai_system_contract:approve. An existing account is used as it
        is: its password, role and second factor are never changed."""
        step = "contract.approver"
        self.step(step)
        if ADMIN_USER.strip().lower() == APPROVER_USER.lower():
            raise StepError(step, f"setup signs in as {ADMIN_USER}, which is also APPROVER_USER: the person who "
                                  "mints a contract may not approve it. Name another administrator in APPROVER_USER")
        user = self._find_approver()
        password = APPROVER_PASSWORD
        if user is not None:
            if not password:
                raise StepError(step, f"admin user '{APPROVER_USER}' already exists; put its password in "
                                      "APPROVER_PASSWORD in brutor-demo-setup/.env")
            if not user.get("is_active", True):
                raise StepError(step, f"admin user '{APPROVER_USER}' is deactivated: reactivate it in the Admin "
                                      "Console, then re-run setup")
            if user.get("totp_enabled"):
                raise StepError(step, self._second_factor_text("has a second factor enrolled"))
            ok(f"{step}.user", f"{APPROVER_USER} exists (id {user.get('id')}); used as it is")
        else:
            generated = not password
            if generated:
                password = generate_password()
            status, resp = self.cp.post(ADMIN_USERS_PATH, {
                "tenant_id": TENANT_ID,
                "username": APPROVER_USER,
                "email": APPROVER_EMAIL,
                "full_name": APPROVER_FULL_NAME,
                "password": password,
            }, tolerate=(409,))
            if status == 409:
                raise StepError(step, f"creating admin user '{APPROVER_USER}' refused (HTTP 409: {_short(resp, 200)}): "
                                      f"the user name or {APPROVER_EMAIL} is taken")
            if not isinstance(resp, dict) or not resp.get("id"):
                raise StepError(step, f"created but no id in the answer: {_short(resp, 200)}")
            if generated:
                # Written before anything else can fail: it is the only copy.
                set_env_value(ENV_FILE, "APPROVER_PASSWORD", password)
            ok(f"{step}.user", f"{APPROVER_USER} created (id {resp['id']}, '{APPROVER_FULL_NAME}', "
                               f"{APPROVER_EMAIL}, role {resp.get('role_name') or 'Tenant Admin'})"
                               + ("; its generated password was written to brutor-demo-setup/.env as "
                                  "APPROVER_PASSWORD" if generated else "; password from APPROVER_PASSWORD"))
        client = Client(CP_URL)
        client.step = step
        self._approver_sign_in(step, client, password)
        _, me = client.get(ME_PATH)
        held = (me or {}).get("permissions") if isinstance(me, dict) else None
        if APPROVER_PERMISSION not in (held or []):
            raise StepError(step, f"admin user '{APPROVER_USER}' (role {(me or {}).get('role_name') or '?'}) does not "
                                  f"hold {APPROVER_PERMISSION}: give it a role that does (Tenant Admin holds it) "
                                  "in the Admin Console, then re-run setup")
        ok(step, f"{APPROVER_USER} signed in, holds {APPROVER_PERMISSION}")
        return client

    def _find_approver(self) -> Optional[dict]:
        """The tenant's administrator named APPROVER_USER, matched without
        regard to case as sign-in matches it, deactivated ones included."""
        _, resp = self.cp.get(ADMIN_USERS_PATH, params={"include_inactive": "true"})
        for row in listing(resp, "admins"):
            if str(row.get("username") or "").lower() == APPROVER_USER.lower():
                return row
        return None

    @staticmethod
    def _second_factor_text(why: str) -> str:
        return (f"admin user '{APPROVER_USER}' {why}, which setup does not hold and never works around. "
                f"Sign in to the Admin Console as {APPROVER_USER}, approve and promote each draft contract under "
                "AI Systems -> Contract, then re-run setup: it continues with the lifecycle")

    def _approver_sign_in(self, step: str, client: "Client", password: str) -> None:
        """Sign the approver in as any administrator signs in (a Console
        session). A second factor owed stops setup; so does a password that
        must be changed first (setup never changes it)."""
        status, resp = client.post(LOGIN_PATH, {
            "username": APPROVER_USER, "password": password, "tenant_id": TENANT_ID,
        }, tolerate=range(400, 500))
        resp = resp if isinstance(resp, dict) else {}
        if status >= 400:
            raise StepError(step, f"admin user '{APPROVER_USER}' could not sign in (HTTP {status}): check "
                                  "APPROVER_PASSWORD in brutor-demo-setup/.env")
        if resp.get("requires_2fa"):
            raise StepError(step, self._second_factor_text("has a second factor enrolled"))
        if resp.get("requires_2fa_enrollment"):
            raise StepError(step, self._second_factor_text(
                "must enrol a second factor (the tenant's two-factor policy requires one of administrators)"))
        if not resp.get("access_token"):
            raise StepError(step, f"admin user '{APPROVER_USER}': sign-in answered no session: {_short(resp, 200)}")
        if resp.get("password_change_required"):
            raise StepError(step, f"admin user '{APPROVER_USER}' must change its password first: sign in to the "
                                  "Admin Console as it, change it, and put the new one in APPROVER_PASSWORD in "
                                  "brutor-demo-setup/.env")
        client.token = resp["access_token"]

    def print_gate_refusal(self, label: str, to_stage: str, resp: Any) -> None:
        """The gate refused a move: every unmet requirement, and for the
        identity floor, per agent, why each form at the required level cannot
        be presented (and what to do about it)."""
        detail = resp.get("detail") if isinstance(resp, dict) else {}
        unmet = ((detail or {}).get("decision") or {}).get("unmet") if isinstance(detail, dict) else None
        print(f"✗ lifecycle.{label}: {to_stage} refused by the gate")
        for req in unmet or []:
            print(f"    unmet: {req.get('key')}: {req.get('label')} ({req.get('detail')})")
            if req.get("key") == IDENTITY_REQUIREMENT:
                for line in gate_form_lines(req):
                    print(f"      {line}")
        if not unmet:
            print(f"    {_short(detail, 400)}")

    # -- 9. the Demo System's own identity policy ----------------------------
    def demo_identity_policy(self) -> None:
        """The Demo System requires proof of possession (`workload_pop`),
        enforced, from its first call: its agent presents a DPoP-bound token,
        a bearer token is refused at every stage, not only in production, and
        the Control Plane mints no API key in the system (422
        key_refused_by_identity_policy). The policy can only add to what the system
        inherits (the platform's floors stay in force; at `active` a high-risk
        system requires workload_pop whatever it says). The other members are
        the inherited floor's. The development-stage walkthrough
        (`BRUTOR_DEMO_AUTH=api_key`) clears it, so the keys work there until
        promotion."""
        step = "identity_policy.demo"
        self.step(step)
        gid = self.ids["demo_group_id"]
        path = f"/v1/admin/resource-groups/{gid}/identity-policy"
        _, current = self.cp.get(path)
        current = current if isinstance(current, dict) else {}
        stored = current.get("policy")
        if DEMO_AUTH != "workload":
            if stored is not None:
                self.cp.put(path, {"policy": None})
                ok(step, "cleared for the API-key walkthrough")
            else:
                ok(step, "none (API-key walkthrough)")
            return
        inherited = current.get("inherited_floor") or {}
        want = {k: inherited.get(k) for k in ("mode", "min_assurance", "allow_user_keys",
                                               "allowed_issuers", "max_token_lifetime_s",
                                               "max_key_ttl_days", "network_findings_include_workload",
                                               "key_refused_network_classes")}
        want["mode"] = "enforce"
        if level_rank(want.get("min_assurance") or "key") < level_rank(AGENT_LEVEL):
            want["min_assurance"] = AGENT_LEVEL
        want["allow_user_keys"] = False
        if stored == want:
            ok(step, f"{want['min_assurance']}, enforced, no personal keys")
            return
        status, resp = self.cp.put(path, {"policy": want}, tolerate=(422,))
        if status >= 400:
            raise StepError(step, f"HTTP {status}: {_short(resp, 300)}")
        ok(step, f"{want['min_assurance']}, enforced, no personal keys")

    # -- residency (opt-in) -------------------------------------------------
    def residency_profile(self) -> None:
        section("Residency (opt-in)")
        self.step("residency")
        # "This installation's" settings: the by-id tenant route
        # is Enterprise tenant management and refuses a tenant administrator.
        status, resp = self.cp.patch("/v1/admin/tenants/current", {"data_residency": {
            "allowed_regions": ["eu-west-1", "eu-central-1"], "block_global": True,
        }}, tolerate=(400, 403, 404, 422))
        if status >= 400:
            # Asked for and refused: say so, never report it as set.
            raise StepError("residency", f"HTTP {status}: {_short(resp, 300)}")
        ok("residency", "tenant residency: eu-west-1, eu-central-1, block_global (models must be EU-hosted)")

    # -- 14. write .demo.env ------------------------------------------------
    def write_env(self) -> None:
        section("15. Write .demo.env")
        self.step("write_env")
        values = dict(self.env)
        values.update({
            # Each agent's credential: its proof-of-possession form, or the
            # development-stage keys (BRUTOR_DEMO_AUTH=api_key in .env). With
            # proof of possession the key names are empty: no key exists.
            "BRUTOR_CREDENTIAL": agent_credential("screening"),
            "FRAUD_BRUTOR_CREDENTIAL": agent_credential("fraud"),

            "BRUTOR_API_KEY": self.ids["screening_api_key"],
            "FRAUD_BRUTOR_API_KEY": self.ids["fraud_api_key"],
            "APPLICATIONS_MCP_SERVER_ID": self.ids["applications_mcp_server_id"],
            "BUREAU_MCP_SERVER_ID": self.ids["bureau_mcp_server_id"],
            "SKILLS_MCP_SERVER_ID": self.ids["skills_mcp_server_id"],
            "FRAUD_CARD_ID": self.ids["fraud_card_id"],
            BASIS_SIGNING_ENV: self.ensure_basis_signing_key(),
            BASIS_SIGNING_KID_ENV: BASIS_SIGNING_KID,
            "FRAUD_CAPABILITY": FRAUD_CAPABILITY,
            "CLASSIFIER_MODEL": self.ids["classifier_model_name"],
            "DRAFTER_MODEL": self.ids["drafter_model_name"],
            "CLASSIFIER_API": self.ids.get("classifier_api", "chat"),
            "DRAFTER_API": self.ids.get("drafter_api", "chat"),
            "BRUTOR_TENANT_ID": TENANT_ID,
            "DEMO_SYSTEM_GROUP_ID": self.ids["demo_group_id"],
            "FRAUD_SYSTEM_GROUP_ID": self.ids["fraud_group_id"],
            "ORG_GROUP_ID": self.ids["org_group_id"],
        })
        # The gateway's public URL (the base of the screening agent's DPoP
        # proofs) and when each binding was first set (verify.py judges every
        # call of the agent since then).
        for key, name in (("gateway_public_url", "BRUTOR_GATEWAY_PUBLIC_URL"),
                          ("SCREENING_BINDING_SINCE", "SCREENING_BINDING_SINCE"),
                          ("FRAUD_BINDING_SINCE", "FRAUD_BINDING_SINCE")):
            if self.ids.get(key):
                values[name] = self.ids[key]
            elif key in self.ids:
                # the API-key walkthrough: no binding holds the agent to a form
                values.pop(name, None)
        # The portal approver exists only in the Enterprise variant. Its
        # password is the one this run set, else the one a previous run
        # recorded; without the flag neither name is written.
        password = (self.ids.get("underwriter_password") or PORTAL_UNDERWRITER_PASSWORD
                    or values.get("PORTAL_UNDERWRITER_PASSWORD"))
        values.pop("PORTAL_UNDERWRITER_USER", None)
        values.pop("PORTAL_UNDERWRITER_PASSWORD", None)
        if self.portal_approver:
            values["PORTAL_UNDERWRITER_USER"] = PORTAL_UNDERWRITER_USER
            if password:
                values["PORTAL_UNDERWRITER_PASSWORD"] = password
        write_demo_env(values)
        ok("write_env", DEMO_ENV_FILE)

    # -- run ----------------------------------------------------------------
    def run(self) -> None:
        self.login()
        self.preflight()
        self.models()
        self.org_unit()
        self.ai_systems()
        self.bind_models()
        self.mcp_servers()
        self.skill()
        self.agent_card()
        self.identities_and_keys()
        self.demo_identity_policy()
        self.composition()
        self.declared_outcomes()
        self.tool_prices()
        self.run_policies()
        self.approvers()
        self.governance()
        self.consumption_setup()
        if getattr(self, "runtime_hooks", False):
            self.runtime_hooks_setup()
            self.customer_acs_setup()
            self.dotnet_agent_setup()
            if self.require_hooks:
                self.fraud_hooks_setup()
        self.assurance()
        self.compliance()
        if self.residency:
            self.residency_profile()
        self.contract_and_gate()
        self.write_env()
        self.print_next()

    def print_next(self) -> None:
        gid = self.ids["demo_group_id"]
        print("\nDone. Open in the Admin Console:")
        print(f"  AI Systems -> {DEMO_SYSTEM_DISPLAY} ({gid}): Lifecycle, Contract, Signals, Runs")
        print("  Mission Control -> Analytics -> Agents")
        print("  Compliance -> EU AI Act (obligations, transparency, oversight, incidents)")
        print("  Compliance -> Human Oversight (requested / decided by a human / lapsed tiles)")
        print("  Evidence Ledger (sealed action records per verdict)")
        if not getattr(self, "skip_lifecycle", False):
            print(f"\nContracts: minted by {ADMIN_USER}, approved and promoted by {APPROVER_USER} "
                  "(separation of duty; password: APPROVER_PASSWORD in .env)")
        print(f"\nHeld decisions (every decline, every loan over 25,000 EUR) wait for a person:")
        print(f"  Admin Console -> Mission Control -> Approvals, as {ADMIN_USER}")
        print("  or: ./demo.sh approve            (list them)")
        print("      ./demo.sh approve --all      (approve every pending one, unattended)")
        if self.portal_approver:
            print(f"  Enterprise Edition: User Portal (:3001) -> Inbox -> Approvals, as "
                  f"{PORTAL_UNDERWRITER_USER} (password: PORTAL_UNDERWRITER_PASSWORD in .demo.env)")
        if getattr(self, "runtime_hooks", False):
            print(f"\nRuntime hooks (Enterprise Edition): {DEMO_SYSTEM_DISPLAY} is in {RUNTIME_HOOKS_MODE}, "
                  f"{HOST_TOOL} granted to {SCREENING_IDENTITY}.")
            print("  Set BRUTOR_RUNTIME_HOOKS_WHEEL and BRUTOR_DEMO_RUNTIME_HOOKS=1 in .env, ./demo.sh start, then")
            print("  ./demo.sh hooks-scene   (a letter outside /letters/ refused, a decline letter held and approved)")
        print("\nNext: ./demo.sh start   (starts the screening agent with .demo.env)")


# --------------------------------------------------------------------------- #
# Small utilities used by the provisioner
# --------------------------------------------------------------------------- #
def _read(path: str) -> str:
    if not os.path.exists(path):
        raise StepError("skill", f"missing file {path}")
    with open(path, encoding="utf-8") as fh:
        return fh.read()


_PATH_RE = re.compile(r"^((?:core|frameworks)(?:\.[A-Za-z0-9_\-]+)+)")


def _offending_path(detail: str) -> Optional[str]:
    """The profile service reports 422s as '<prefix>.<path>: <msg>'."""
    m = _PATH_RE.match(detail.strip())
    return m.group(1) if m else None


def _drop_path(profile: Dict[str, Any], path: str) -> bool:
    """Remove the key at a dotted path; framework ids contain '-', so split
    carefully and walk one level at a time."""
    parts = path.split(".")
    node: Any = profile
    for part in parts[:-1]:
        if not isinstance(node, dict) or part not in node:
            return False
        node = node[part]
    if isinstance(node, dict) and parts[-1] in node:
        del node[parts[-1]]
        return True
    return False


# --------------------------------------------------------------------------- #
# Dry run
# --------------------------------------------------------------------------- #
def _implementation_plan(dist: str) -> str:
    try:
        want = implementation_declaration(dist)
    except (OSError, ValueError, tomllib.TOMLDecodeError) as exc:
        return f"{dist} UNREADABLE ({exc})"
    return (f"implementation_name {want['implementation_name']}, approved_versions "
            f"{want['approved_versions']}, require_release true")


def _catalogue_plan(dist: str) -> str:
    try:
        cat = outcome_catalogue(dist)
    except (OSError, ValueError) as exc:
        return f"{dist} UNREADABLE ({exc})"
    ids = [f"{o['id']}.{v['id']}" if v else o["id"] for o in cat for v in (o.get("variants") or [None])]
    return f"{os.path.relpath(OUTCOME_FILES[dist], SYSTEM_ROOT)} [{', '.join(ids)}]"


def _expected_plan() -> str:
    try:
        return str(expected_delegate_outcomes(SCREENING_DIST, FRAUD_DIST))
    except (OSError, ValueError) as exc:
        return f"UNREADABLE ({exc})"


def dry_run(residency: bool, skip_lifecycle: bool, portal_approver: bool = False,
            enforce_consumption: bool = False, require_hooks: bool = False) -> None:
    print(f"Brutor Demo System provisioning plan (dry run; nothing is called)")
    print(f"  edition: Community (or Enterprise)"
          + ("; --portal-approver: needs the Enterprise Edition User Portal" if portal_approver else ""))
    print(f"  Control Plane {CP_URL}   gateway {GW_URL}   tenant {TENANT_ID}   admin {ADMIN_USER}")
    print(f"  admin password: {'from ' + ADMIN_PASSWORD_SOURCE if ADMIN_PASSWORD else 'NOT SET (' + NO_ADMIN_PASSWORD + ')'}")
    print(f"  models: classifier={CLASSIFIER_MODEL} drafter={DRAFTER_MODEL} "
          f"openai_key={'set' if OPENAI_API_KEY else 'NOT SET'} anthropic_key={'set' if ANTHROPIC_API_KEY else 'not set'}")
    env = read_demo_env()
    print(f"  .demo.env: {'present, keys will be kept' if env else 'absent, keys will be minted'}")
    steps = [
        ("1. preflight", f"GET {CP_URL}/health, {GW_URL}/health, {GW_URL}/.well-known/brutor-evidence-keys.json, "
                         f"{APPLICATIONS_HOST_URL}/health, {BUREAU_HOST_URL}/health, {FRAUD_HOST_URL}/health; "
                         f"the running gateway's BRUTOR_OUTBOUND_ALLOW_HOSTS (docker inspect of the `core` "
                         f"service on {BRUTOR_NETWORK}) admits {', '.join(CORE_OUTBOUND_HOSTS)}; its "
                         "BRUTOR_GATEWAY_PUBLIC_URL (the base of the DPoP proofs)"),
        ("2. models", f"find {CLASSIFIER_MODEL} and {DRAFTER_MODEL} in GET /v1/admin/llms; PATCH api_key; "
                      "import from /v1/admin/llm-catalog if missing"),
        ("3. org_unit", f"POST /v1/admin/resource-groups {ORG_NAME} (organization, '{ORG_DISPLAY}'); bind "
                        f"{CLASSIFIER_MODEL} to the org; org limits 50/1000 USD, 120 rpm, concurrency 4, 2000 mcp/h; "
                        f"PUT approval-window {APPROVAL_WINDOW_SECONDS} s on the org (every hold waits a day; "
                        "the AI Systems inherit it)"),
        ("4. ai_systems", f"{DEMO_SYSTEM_NAME} (agent, high, provider_and_deployer, sensitive, autonomous, inherit_resources, "
                          "intended_client_labels [] (its only caller is its own agent, judged on its release); "
                          f"then PATCH run_idle_timeout_seconds=300, a2a chain depth 2) and "
                          f"{FRAUD_SYSTEM_NAME} (agent, minimal)"),
        ("5. bind_models", f"{DRAFTER_MODEL} -> demo (direct, portal_visible false); {CLASSIFIER_MODEL} inherited from the org "
                           "on both systems; verified via effective-llm-models"),
        ("6. mcp_servers", f"{APPLICATIONS_MCP_NAME} -> {APPLICATIONS_CONTAINER_URL}/mcp, "
                           f"{BUREAU_MCP_NAME} -> {BUREAU_CONTAINER_URL}/mcp; region eu-west-1 (best effort); "
                           f"server configs; discover; enable every tool; bind {SKILLS_CONFIG_ID}"),
        ("7. skill", f"{SKILL_NAME}: SKILL.md + affordability.py (sandbox) + policy.md; validate; publish; -> demo"),
        ("8. agent_card", f"{FRAUD_CARD_NAME}: live card from {FRAUD_HOST_URL}/.well-known/agent-card.json "
                          f"(fallback DESIGN 5.4, version {FALLBACK_FRAUD_CARD['version']} from "
                          f"{FRAUD_DIST}/pyproject.toml); PATCH card_json + version + outcome_signing_jwks (the demo "
                          f"basis key's public JWK, kid {BASIS_SIGNING_KID}; the seed stays in .demo.env) when they differ; "
                          "sign; PUT /resource-groups/{demo}/agent-cards"),
        ("9a. workload_idp", f"{WORKLOAD_IDP_NAME}: OIDC IdP, SPIFFE preset (trust domain {SPIRE_TRUST_DOMAIN}), "
                             f"issuer {SPIRE_OIDC_ISSUER}, no jwks_uri, "
                             f"workload_audiences [{WORKLOAD_AUDIENCE}] (find by issuer; PATCH what differs); "
                             f"POST /v1/admin/idps/{{idp}}/trust-bundle-sources https_web {SPIRE_BUNDLE_ENDPOINT} "
                             "(default grace); wait for GET …/trust-bundle-status state ok"),
        ("9. identities", f"{SCREENING_IDENTITY} = {SCREENING_SPIFFE_ID}, {FRAUD_IDENTITY} = {FRAUD_SPIFFE_ID} "
                          f"(idp_server_id + idp_subject); {SCREENING_IDENTITY} (llm_call * rate 300/h; 10 mcp_tool; skill_exec skill id; a2a_call card depth 2) and "
                          f"{FRAUD_IDENTITY} (llm_call * rate 300/h); memberships; implementation ("
                          f"PATCH only what differs): {_implementation_plan(SCREENING_DIST)} and "
                          f"{_implementation_plan(FRAUD_DIST)}; credential_binding "
                          f"{AGENT_FORMS['screening']['binding']} ({SCREENING_IDENTITY}, DPoP) and "
                          f"{AGENT_FORMS['fraud']['binding']} ({FRAUD_IDENTITY}, X.509-SVID over mutual TLS), "
                          f"no API key (a key never authenticates a pop or mtls agent; the keys "
                          f"{SCREENING_KEY_NAME}, {FRAUD_KEY_NAME} an API-key walkthrough left are revoked first); "
                          f"with BRUTOR_DEMO_AUTH=api_key: credential_binding {CREDENTIAL_BINDING_ANY}, then the "
                          "development-stage keys, bound to the identities"),
        ("9. identity_policy", f"PUT /v1/admin/resource-groups/{{demo}}/identity-policy: the inherited floor with "
                                f"mode enforce, min_assurance {AGENT_LEVEL}, allow_user_keys false (cleared for "
                                "BRUTOR_DEMO_AUTH=api_key)"),
        ("9b. composition", f"POST /v1/admin/ai-systems/{{demo}}/dependencies: {DEMO_SYSTEM_NAME} -> "
                            f"{FRAUD_SYSTEM_NAME} (shared_service via {FRAUD_CARD_NAME}, critical, "
                            "contributes to the decision, follows the active contract, same legal "
                            "entity: no supplier_legal_entity; the registry evaluates the screener "
                            "at its effective tier, high); expected_outcomes "
                            f"{_expected_plan()} (from the screening agent's outcomes.json)"),
        ("9c. declared_outcomes", "PUT /v1/admin/ai-systems/{fraud,demo}/outcomes {outcomes} from "
                                  f"{_catalogue_plan(FRAUD_DIST)} and {_catalogue_plan(SCREENING_DIST)} "
                                  "(only when the stored catalogue differs; 404 = the platform has no declared-outcomes endpoint); "
                                  "PATCH /v1/admin/resource-groups/{fraud} {delegate_basis_health: true}"),
        ("9d. tool_prices", "PUT /v1/admin/currency-rates/EUR {usd_per_unit}; PATCH /v1/admin/mcp-servers/{bureau} "
                            "{tool_pricing: EUR per call}; PATCH /v1/admin/agent-cards/{fraud} {task_pricing: EUR per task} "
                            "(only when the stored tables differ; every price is charged in USD at the rate)"),
        ("9e. run_policies", "PATCH /v1/admin/mcp-servers/{bureau} {trusted_fact_source: true}; POST "
                             "/v1/admin/ai-systems/{demo}/fact-extractors (the KYC result: verified, applicant_id, checked_at); "
                             "POST .../run-policies credit-report-after-kyc in audit, the audit hit shown (skip-KYC probe), "
                             "then PUT it in enforce (only when the stored rule differs)"),
        ("10. approvers",
         f"GET {TOOL_APPROVALS_PATH}/pending-count (the administrator can read approvals); held decisions "
         f"are decided by {ADMIN_USER} in the Admin Console, Mission Control -> Approvals, or with "
         f"approve.py (POST {TOOL_APPROVALS_PATH}/{{id}}/approve). Nothing is created"),
    ]
    steps.insert(1, ("1h. preflight.runtime_hooks",
                     f"GET {RUNTIME_HOOKS_PREFIX}/argument-policies: 200 = Enterprise Edition (step 11e runs), "
                     "404 = Community Edition (step 11e is skipped), anything else stops setup"))
    if portal_approver:
        steps.insert(1, ("1e. preflight.portal",
                         f"POST {GW_URL}{PORTAL_LOGIN_PATH} {{}}: 404 = Community Edition gateway, stop before "
                         "anything is created"))
        steps.append((
            "10e. portal approver (Enterprise Edition)",
            f"POST /v1/admin/end-users {PORTAL_UNDERWRITER_USER} ('{PORTAL_UNDERWRITER_DISPLAY}', "
            f"{PORTAL_UNDERWRITER_EMAIL}, send_welcome_email false; 409 = exists; password from "
            "PORTAL_UNDERWRITER_PASSWORD or generated); "
            f"POST /v1/admin/end-user-groups {UNDERWRITER_GROUP_NAME}; "
            "POST /end-user-groups/{id}/members {end_user_ids}; "
            "POST /resource-groups/{demo}/end-user-groups {end_user_group_ids} (not in the contract closure)"))
    path_rules = "; ".join(r["message"] for r in LETTERS_PATH_POLICY["rules"])
    runtime_hooks_steps = [
        ("11e. runtime_hooks (Enterprise Edition only)",
         f"PUT {RUNTIME_HOOKS_PREFIX}/ai-systems/{{demo}} mode {RUNTIME_HOOKS_MODE} (observe or required kept; required with --require-hooks), "
         f"declared_host_tools {[t['name'] for t in DECLARED_HOST_TOOLS]}; "
         f"POST {RUNTIME_HOOKS_PREFIX}/agents/{{screening}}/grants {HOST_TOOL_ACTION} {HOST_TOOL} allow; "
         f"host-tool argument policies '{LETTERS_PATH_POLICY_NAME}' ({path_rules}) and "
         f"'{DECLINE_LETTER_POLICY_NAME}' (kind decline -> approval_required); data scope: "
         f"{HOST_TOOL_SCOPE_NAME} unscoped"),
    ]
    steps += [
        ("11. governance", f"guardrail '{BASELINE_GUARDRAIL_NAME}' on the org (PI block chat_input/mcp_output/a2a_inbound; "
                           f"secrets block chat_input/mcp_input); guardrail '{GUARDRAIL_NAME}' on both systems "
                           f"(banned words on chat_output only); argument policy '{ARG_POLICY_NAME}'; "
                           "limits (15/300 USD, 60 rpm, conc 2, 600 mcp/h, 500 skill/day; fraud 2/40 USD); "
                           f"envelope {sorted(ENVELOPE)}"),
        ("12. assurance", f"liveness demo continuous 1800/600/1, fraud on_demand; response policy "
                          f"'{RESPONSE_POLICY_NAME}'; data scope {DATA_SCOPE['mode']} over "
                          f"{', '.join(k['key'] for k in DATA_SCOPE['keys'])} ({DATA_SCOPE_RULE_COUNT} rules, each MCP tool on its server); "
                          f"run continuity {RUN_CONTINUITY} (PUT /ai-systems/{{demo}}/run-continuity); "
                          "checks: " + "; ".join(c["expression"] for c in CHECKS)),
        ("13. compliance", "enable eu-ai-act + gdpr; profiles (strict PUT, drop unknown keys); evidence rows "
                           + ", ".join(f"{k} ({f})" for k, _, f, _, _ in EVIDENCE)
                           + "; Art 50 notice; assets sync; monthly EU AI Act report"),
    ]
    after_governance = next(i for i, (name, _) in enumerate(steps) if name == "11. governance") + 1
    consumption_mode = "enforce" if enforce_consumption else "audit (a re-run keeps the mode it is in)"
    consumption_steps = [
        ("11d. run_policies",
         f"POST /v1/admin/ai-systems/{{demo}}/run-policies '{scene_policies.CONSUMPTION_POLICY_ID}': consumes "
         f"{scene_policies.FRAUD_OUTCOME} from the fraud screener ({{demo}} -> {{fraud}} edge) for "
         f"mcp:{APPLICATIONS_MCP_NAME}/{scene_policies.RECOMMENDATION_TOOL}, record application "
         f"(/application_id, version /application_version), ruleset {scene_policies.FRAUD_RULESET_GLOB}, "
         f"max age {scene_policies.CONSUMPTION_MAX_AGE_SECONDS} s, mode {consumption_mode}"),
    ]
    acs_steps = [
        ("11f. customer_acs (Enterprise Edition only)",
         f"POST /v1/admin/guardrails/configs '{scene_policies.PII_GUARDRAIL_NAME}' (PII detector, no traffic); "
         f"POST {RUNTIME_HOOKS_PREFIX}/ai-systems/{{demo}}/acs-attachments "
         + "; ".join(f"'{n}' ({f}, scope {sc}, position {pos}, enforce)"
                     for n, f, sc, pos in scene_policies.ACS_ATTACHMENTS)),
    ]
    acs_steps.append(("11h. dotnet_agent (Enterprise Edition only)",
                      f"POST /v1/admin/agent-identities {DOTNET_IDENTITY} = {DOTNET_SPIFFE_ID} (release from the project "
                      f"file), member of {{demo}}; POST {RUNTIME_HOOKS_PREFIX}/agents/{{dotnet}}/grants "
                      f"{HOST_TOOL_ACTION} {HOST_TOOL} allow"))
    if require_hooks:
        acs_steps.append(("11g. fraud_hooks (Enterprise Edition only)",
                          f"PUT {RUNTIME_HOOKS_PREFIX}/ai-systems/{{demo}} and /{{fraud}} mode "
                          f"{RUNTIME_HOOKS_MODE_REQUIRED}"))
    steps[after_governance:after_governance] = consumption_steps + runtime_hooks_steps + acs_steps
    if residency:
        steps.append(("residency", "PATCH /v1/admin/tenants/current data_residency eu-west-1, eu-central-1, block_global"))
    steps.append(("14. contract_and_gate",
                  "skipped (--skip-lifecycle)" if skip_lifecycle else
                  f"mint as {ADMIN_USER}; approve and promote as {APPROVER_USER}, a second administrator "
                  f"(separation of duty: the minter may not approve): GET {ADMIN_USERS_PATH} (case-insensitive); "
                  f"if missing POST {ADMIN_USERS_PATH} ('{APPROVER_FULL_NAME}', {APPROVER_EMAIL}, role Tenant Admin, "
                  f"password APPROVER_PASSWORD or generated and written to .env); POST {LOGIN_PATH} as "
                  f"{APPROVER_USER}, GET {ME_PATH} holds {APPROVER_PERMISSION}; "
                  f"lifecycle proposed -> approved -> active for {FRAUD_SYSTEM_NAME}, "
                  f"then {DEMO_SYSTEM_NAME} (high risk: in production it requires workload_pop, which its agent "
                  "presents with DPoP) (stop and print detail.decision.unmet, per agent and form, on 409)"))
    steps.append(("15. write_env", f"{DEMO_ENV_FILE}: BRUTOR_CREDENTIAL ({agent_credential('screening')}), "
                                   f"FRAUD_BRUTOR_CREDENTIAL ({agent_credential('fraud')}), BRUTOR_GATEWAY_PUBLIC_URL, "
                                   "SCREENING_BINDING_SINCE, FRAUD_BINDING_SINCE, BRUTOR_API_KEY, FRAUD_BRUTOR_API_KEY, APPLICATIONS_MCP_SERVER_ID, "
                                   "BUREAU_MCP_SERVER_ID, SKILLS_MCP_SERVER_ID, FRAUD_CARD_ID, CLASSIFIER_MODEL, "
                                   "DRAFTER_MODEL, BRUTOR_TENANT_ID, DEMO_SYSTEM_GROUP_ID, FRAUD_SYSTEM_GROUP_ID"
                                   + (", PORTAL_UNDERWRITER_USER, PORTAL_UNDERWRITER_PASSWORD" if portal_approver else "")))
    for name, what in steps:
        print(f"  {name}: {what}")
    for _, _, filename, _, _ in EVIDENCE:
        path = os.path.join(DOCS_DIR, filename)
        state = sha256_file(path)[:12] if os.path.exists(path) else "MISSING"
        print(f"  evidence file {filename}: sha256 {state}")


# --------------------------------------------------------------------------- #
def main() -> int:
    ap = argparse.ArgumentParser(description="Provision the Brutor Demo System (DESIGN.md section 6).")
    ap.add_argument("--dry-run", action="store_true", help="print the plan and exit; no network")
    ap.add_argument("--residency", action="store_true",
                    help="also set the tenant residency profile to EU regions with block_global")
    ap.add_argument("--skip-lifecycle", action="store_true",
                    help="stop before minting contracts and moving the lifecycle")
    ap.add_argument("--portal-approver", action="store_true",
                    help=f"ENTERPRISE EDITION ONLY: also create the '{PORTAL_UNDERWRITER_USER}' User Portal "
                         "user, its end-user group and the binding to the demo system, so held decisions "
                         "can be decided in the User Portal as well (step 10e). Stops before changing "
                         "anything when the gateway serves no User Portal (Community Edition). Off by "
                         "default: an administrator decides in the Admin Console")
    ap.add_argument("--enforce-consumption", action="store_true",
                    help="move the run policy that consumes the fraud screener's outcome from audit "
                         "(what it would refuse is recorded) to enforce (a stale, changed or missing "
                         "screening refuses the recommendation)")
    ap.add_argument("--require-hooks", action="store_true",
                    help="ENTERPRISE EDITION ONLY: runtime hooks mode `required` on the demo system and "
                         "on the fraud screener: an agent without hooks is refused, and the screener's "
                         "host must join the caller's run through hooks (needs BRUTOR_DEMO_RUNTIME_HOOKS=1 "
                         "on both agents)")
    args = ap.parse_args()

    if args.dry_run:
        dry_run(args.residency, args.skip_lifecycle, portal_approver=args.portal_approver,
                enforce_consumption=args.enforce_consumption, require_hooks=args.require_hooks)
        return 0

    started = time.time()
    prov = Provisioner(residency=args.residency, skip_lifecycle=args.skip_lifecycle,
                       portal_approver=args.portal_approver)
    prov.enforce_consumption = args.enforce_consumption
    prov.require_hooks = args.require_hooks
    try:
        prov.run()
    except StepError as exc:
        fail(exc.step, exc.reason)
    except KeyboardInterrupt:
        fail(prov.cp.step, "interrupted")
    print(f"\n({time.time() - started:.1f}s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
