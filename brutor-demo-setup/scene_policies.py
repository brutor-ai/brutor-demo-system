# Copyright 2026 Brutor AI Ltd.
# SPDX-License-Identifier: Apache-2.0

"""What setup.py declares for the three governance scenes, as plain data.

* the run policy that consumes the fraud screener's outcome (Community Edition),
* the two customer ACS manifests attached to the loan AI System (Enterprise
  Edition, read from `acs/lending-compliance/`),
* the PII guardrail config the manifest's `pii` annotator is bound to.

Pure functions, no network: setup.py sends what they return, verify.py reads
back what they declare, and the offline tests pin both.
"""

from __future__ import annotations

import copy
import os
from typing import Any, Dict, Iterable, List, Optional

HERE = os.path.dirname(os.path.abspath(__file__))
ACS_DIR = os.path.join(HERE, "acs", "lending-compliance")

# --------------------------------------------------------------------------- #
# The run policy that consumes the fraud screener's outcome
# --------------------------------------------------------------------------- #
CONSUMPTION_POLICY_ID = "recommend-on-fresh-screening"
CONSUMPTION_MODES = ("audit", "enforce")
CONSUMPTION_MESSAGE = "Screen the application again: a recommendation needs a fresh screening of this version."
#: The outcome the screener declares, in the shape of its catalogue (`outcomes.json`).
FRAUD_OUTCOME = "screening_completed"
FRAUD_RULESET_GLOB = "fc-rules@2026.11.*"
CONSUMPTION_MAX_AGE_SECONDS = 600
RECOMMENDATION_TOOL = "applications_set_recommendation"


def consumption_policy(applications_server: str, dependency_id: str, mode: str = "audit") -> Dict[str, Any]:
    """A recommendation is recorded only against a screening of this very version of
    the application, not older than 600 seconds, by the screener's current rules."""
    if mode not in CONSUMPTION_MODES:
        raise ValueError(f"mode must be one of {CONSUMPTION_MODES}, got {mode!r}")
    return {
        "id": CONSUMPTION_POLICY_ID,
        "kind": "consumes",
        "applies_to": {"action": f"mcp:{applications_server}/{RECOMMENDATION_TOOL}"},
        "outcome": {"dependency": dependency_id, "id": FRAUD_OUTCOME},
        "match": {
            "record": {"kind": "application", "action_arg": "/application_id", "version_arg": "/application_version"},
            "ruleset": [FRAUD_RULESET_GLOB],
        },
        "max_age_seconds": CONSUMPTION_MAX_AGE_SECONDS,
        "effect": "deny",
        "mode": mode,
        "message": CONSUMPTION_MESSAGE,
    }


def consumption_differs(stored: Dict[str, Any], want: Dict[str, Any], *, keep_mode: bool) -> bool:
    """True when the stored policy is not what setup declares. With `keep_mode` the
    stored mode stands (a policy moved to enforce stays there on the next setup)."""
    have = {k: v for k, v in stored.items() if k in want}
    if keep_mode and stored.get("mode") in CONSUMPTION_MODES:
        have["mode"] = want["mode"] = stored["mode"]
    return have != want


# --------------------------------------------------------------------------- #
# The customer's ACS manifests
# --------------------------------------------------------------------------- #
#: name, file, scope, position: one intervention point binds one policy, so the
#: Rego and the Cedar halves are two attachments (Rego first).
ACS_ATTACHMENTS = (
    ("lending-compliance", "manifest.yaml", "all", 0),
    ("lending-compliance-cedar", "manifest-cedar.yaml", "hooks", 1),
)
PII_ANNOTATOR = "pii"
PII_GUARDRAIL_NAME = "Brutor Demo Letter PII (ACS annotator)"
#: The guardrail config bound to the demo system whose PII check redacts the agent's final output
#: (the `host_output` surface, which only runtime hooks have).
OUTPUT_GUARDRAIL_NAME = "Brutor Demo Final Output PII (redact)"
#: The gateway tool the manifest refuses in the gateway scene: a recommendation
#: that approves without a clear fraud verdict.
ACS_GATEWAY_TOOL = RECOMMENDATION_TOOL


def _read(*parts: str) -> str:
    with open(os.path.join(ACS_DIR, *parts), encoding="utf-8") as fh:
        return fh.read()


def acs_attachment_bodies(pii_guardrail_id: Optional[str]) -> List[Dict[str, Any]]:
    """The POST bodies of the two attachments, in position order. `pii_guardrail_id`
    is the id of the PII guardrail config the `pii` annotator is bound to."""
    rego = {"letters_rego": {"modules": {"letters.rego": _read("policy", "letters.rego")}, "data": []}}
    bindings = {PII_ANNOTATOR: {"guardrail_config_id": pii_guardrail_id, "detectors": ["pii"], "input": "target"}}
    bodies: List[Dict[str, Any]] = []
    for name, filename, scope, position in ACS_ATTACHMENTS:
        body: Dict[str, Any] = {
            "name": name, "manifest_yaml": _read(filename), "mode": "enforce", "scope": scope,
            "enabled": True, "position": position,
        }
        if name == "lending-compliance":
            body["rego_bundles"] = copy.deepcopy(rego)
            body["annotator_bindings"] = bindings
            body["acknowledge_gateway_impact"] = True   # scope all: it judges gateway traffic too
        bodies.append(body)
    return bodies


def acs_differs(stored: Dict[str, Any], want: Dict[str, Any]) -> bool:
    """True when a stored attachment's content is not what setup would send. The
    list rows carry the manifest's sha, so a changed file shows up as a changed sha
    only on the full row; compare what the row has."""
    for key in ("name", "mode", "scope", "enabled", "position"):
        if key in stored and stored[key] != want[key]:
            return True
    return False


def pii_guardrail_payload(all_surfaces: Iterable[str]) -> Dict[str, Any]:
    """A guardrail config that only the annotator reads: PII detection on, bound to no
    AI System and no surface, so no gateway traffic is scanned by it."""
    return {
        "name": PII_GUARDRAIL_NAME,
        "description": "Read only by the lending-compliance ACS manifest's `pii` annotator: the policy "
                       "judges a letter on this config's PII detector. It scans no traffic itself.",
        "enabled": True,
        "group_ids": [],
        "surfaces": {s: False for s in all_surfaces},
        "builtin": {
            "prompt_injection_enabled": False, "prompt_injection_surfaces": [],
            "jailbreak_enabled": False,
            "pii_enabled": True,
            "toxic_content_enabled": False,
            "secrets_enabled": False, "secrets_surfaces": [],
            "banned_words": [], "banned_words_surfaces": [], "banned_words_per_surface": {},
            "banned_patterns_surfaces": [],
        },
    }


def output_guardrail_payload(all_surfaces: Iterable[str], group_id: str) -> Dict[str, Any]:
    """A guardrail config bound to the demo AI System that redacts PII, and only on the host's
    final output: no gateway surface is on and its PII check lists no surface, until
    `PUT .../guardrail-surfaces` names `host_output` for it (`output_surfaces`)."""
    payload = pii_guardrail_payload(all_surfaces)
    payload.update(
        name=OUTPUT_GUARDRAIL_NAME,
        description="Redacts personal data (phone numbers, e-mail addresses) the agent's final output carries: "
                    "at the output point the gateway answers a transform and the host delivers the redacted text.",
        group_ids=[group_id],
    )
    payload["builtin"] = {**payload["builtin"], "pii_action": "redact", "pii_surfaces": [], "pii_per_surface": {}}
    return payload


def output_surfaces(current: Dict[str, Any]) -> Dict[str, List[str]]:
    """The body of `PUT .../guardrail-surfaces` that adds PII redaction on `host_output` and keeps
    the checks the AI System already has on the other host surfaces."""
    out: Dict[str, List[str]] = {s: list((current or {}).get(s) or []) for s in
                                 ("host_input", "host_output", "host_tool_output")}
    if "pii" not in out["host_output"]:
        out["host_output"].append("pii")
    return out
