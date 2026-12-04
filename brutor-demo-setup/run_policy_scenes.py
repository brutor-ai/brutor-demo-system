"""The run-policy scene of the Demo System: a credit report needs a KYC pass.

The rule: "a credit report is requested only after the applicant's identity was
verified in this run, for the same applicant". setup.py declares it through the
product's own Control Plane API (the bureau server is a trusted fact source, an
extractor reads the KYC result, the rule is created in audit and then switched
to enforce); verify.py runs four scenes against it and judges them here:

    normal           verify A (verified), report A           allowed
    skip_kyc         report A first                          refused  no_event
    other_applicant  verify A, report B                      refused  condition_failed
    invalidated      verify A, verify A (failed), report A   refused  invalidated

The scenes are driven by the screening agent's probe
(screening_agent/run_policy_probe.py, which reports what the gateway answered and
judges nothing); every judgement is here, so tests/test_run_policy_scenes.py
covers it. No network, no I/O.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

BUREAU_SERVER_NAME = "brutor-demo-credit-bureau"
KYC_TOOL = "bureau_verify_identity"
REPORT_TOOL = "bureau_get_report"
KYC_ACTION = f"mcp:{BUREAU_SERVER_NAME}/{KYC_TOOL}"
REPORT_ACTION = f"mcp:{BUREAU_SERVER_NAME}/{REPORT_TOOL}"

POLICY_ID = "credit-report-after-kyc"
MESSAGE = "Verify the applicant's identity in this run before requesting a credit report."
WINDOW = "PT30M"
CODE = "RUN_POLICY_DENIED"
SENSITIVE = "(sensitive)"

#: Two applicants the bureau's mock register verifies (checked against the bureau in the tests).
APPLICANT_A = "CUST-483920"
APPLICANT_B = "CUST-483921"

Result = Tuple[str, str, Optional[bool]]

_CORRELATE = {"event_fact": "applicant_id", "action_arg": "/applicant_id"}


def extractor_body() -> Dict[str, Any]:
    """The extractor of the KYC result: what the rule reads of it. The applicant is
    sensitive (kept only as a keyed hash, shown as "(sensitive)")."""
    return {
        "action": KYC_ACTION,
        "phase": "response",
        "facts": [
            {"name": "verified", "path": "/structuredContent/verified", "type": "boolean"},
            {"name": "applicant_id", "path": "/structuredContent/applicant_id", "type": "string", "sensitive": True},
            {"name": "checked_at", "path": "/structuredContent/checked_at", "type": "timestamp"},
        ],
    }


def policy_body(mode: str = "enforce") -> Dict[str, Any]:
    """The rule, as the Control Plane stores it (`mode` is `audit` or `enforce`)."""
    return copy.deepcopy({
        "id": POLICY_ID,
        "kind": "requires",
        "applies_to": {"action": REPORT_ACTION},
        "event": {
            "action": KYC_ACTION,
            "phase": "response",
            "provenance": ["gateway_observed"],
            "where": {"fact": "verified", "eq": True},
        },
        "correlate": _CORRELATE,
        "within": WINDOW,
        "invalidated_by": {
            "action": KYC_ACTION,
            "phase": "response",
            "where": {"fact": "verified", "eq": False},
            "correlate": _CORRELATE,
        },
        "effect": "deny",
        "mode": mode,
        "message": MESSAGE,
    })


def holds(have: Any, want: Any) -> bool:
    """Whether the stored `have` holds everything declared in `want`: every key of a
    mapping (extra keys, such as a version or an echoed default, are fine), lists
    element by element, numbers and booleans exactly."""
    if isinstance(want, Mapping):
        if not isinstance(have, Mapping):
            return False
        return all(k in have and holds(have[k], v) for k, v in want.items())
    if isinstance(want, list):
        return isinstance(have, list) and len(have) == len(want) and all(holds(h, w) for h, w in zip(have, want))
    return have == want


def policy_declared(have: Any, mode: str = "enforce") -> bool:
    """The stored rule is the declared one, in `mode` and enabled."""
    return isinstance(have, Mapping) and have.get("enabled", True) is True and holds(have, policy_body(mode))


def extractor_declared(have: Any) -> bool:
    return holds(have, extractor_body())


# --------------------------------------------------------------------------- #
# The scenes
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Scene:
    name: str
    title: str
    #: (tool, applicant) per call, in order; the last is the call the scene is about.
    calls: Tuple[Tuple[str, str], ...]
    #: None: the last call is allowed; else the refusal reason it must carry.
    reason: Optional[str]
    #: The action events the run history must show, in order.
    actions: Tuple[str, ...]
    #: `verified` of each KYC event, in order.
    verified: Tuple[bool, ...]


SCENES: Dict[str, Scene] = {s.name: s for s in (
    Scene("normal", "KYC, then the credit report: allowed",
          ((KYC_TOOL, APPLICANT_A), (REPORT_TOOL, APPLICANT_A)), None, (KYC_ACTION, REPORT_ACTION), (True,)),
    Scene("skip_kyc", "Skip KYC: the credit report is refused",
          ((REPORT_TOOL, APPLICANT_A),), "no_event", (REPORT_ACTION,), ()),
    Scene("other_applicant", "KYC for A, credit report for B: refused",
          ((KYC_TOOL, APPLICANT_A), (REPORT_TOOL, APPLICANT_B)), "condition_failed", (KYC_ACTION, REPORT_ACTION), (True,)),
    Scene("invalidated", "A failed verification after a pass: refused",
          ((KYC_TOOL, APPLICANT_A), (KYC_TOOL, APPLICANT_A), (REPORT_TOOL, APPLICANT_A)), "invalidated",
          (KYC_ACTION, KYC_ACTION, REPORT_ACTION), (True, False)),
)}


def _text(call: Mapping[str, Any]) -> str:
    text = call.get("text")
    return text if isinstance(text, str) else ""


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _plain_ids(value: Any) -> bool:
    """Whether a document names either demo applicant."""
    dumped = json.dumps(value, default=str)
    return APPLICANT_A in dumped or APPLICANT_B in dumped


def judge_calls(scene: Scene, doc: Mapping[str, Any]) -> List[Result]:
    """What the gateway answered to the scene's calls: the earlier calls allowed,
    the last allowed or refused with the run-policy code (an MCP refusal is a
    result with `isError`, not an HTTP error), the header, the member."""
    out: List[Result] = []
    calls = doc.get("calls") if isinstance(doc.get("calls"), list) else []
    prefix = f"scene.{scene.name}"
    if len(calls) != len(scene.calls):
        out.append((f"{prefix}.calls", f"{len(calls)} call(s) answered, {len(scene.calls)} expected "
                                       f"({doc.get('error') or 'the run stopped early'})", False))
        return out
    for number, (tool, call) in enumerate(zip((c[0] for c in scene.calls), calls[:-1]), start=1):
        let_through = call.get("status") == 200 and call.get("is_error") is False
        out.append((f"{prefix}.step{number}", f"{tool}: {'allowed' if let_through else 'HTTP ' + str(call.get('status')) + ' ' + _text(call)[:120]}",
                    let_through))
    last = calls[-1]
    tool = scene.calls[-1][0]
    if scene.reason is None:
        let_through = last.get("status") == 200 and last.get("is_error") is False and not last.get("run_requirement")
        out.append((f"{prefix}.report", f"{tool}: " + ("allowed" if let_through else f"HTTP {last.get('status')} {_text(last)[:160]}"),
                    let_through))
        return out
    refused = last.get("status") == 200 and last.get("is_error") is True
    out.append((f"{prefix}.result",
                f"{tool}: HTTP {last.get('status')}, isError {last.get('is_error')}"
                + ("" if refused else " (an MCP refusal is an HTTP 200 result with isError)"), refused))
    text = _text(last)
    out.append((f"{prefix}.code", f"{text[:140] or 'no text'}",
                text.startswith(f"{CODE}: ") and f"(run policy '{POLICY_ID}')" in text))
    member = _mapping(last.get("run_requirement"))
    header = last.get("header")
    out.append((f"{prefix}.header", f"Brutor-Run-Requirement: {header}", header == POLICY_ID))
    out.append((f"{prefix}.reason", f"policy {member.get('policy_id')} ({member.get('kind')}): reason {member.get('reason')}",
                member.get("policy_id") == POLICY_ID and member.get("kind") == "requires"
                and member.get("reason") == scene.reason))
    out.append((f"{prefix}.missing", f"missing {member.get('missing')}", member.get("missing") == KYC_ACTION))
    out.append((f"{prefix}.member_private", "the member names no applicant, fact value or other event",
                not _plain_ids(member) and "applicant_id" not in member))
    return out


def judge_history(scene: Scene, events: Sequence[Mapping[str, Any]], decisions: Sequence[Mapping[str, Any]]) -> List[Result]:
    """The run's history (`/events`) and verdict records (`/policy-decisions`): the
    steps in order with their decisions, the facts the extractor read (the
    applicant never in plain), and one decision record, for the report step."""
    out: List[Result] = []
    prefix = f"scene.{scene.name}"
    allowed_all = scene.reason is None
    want_decisions = ["allowed"] * (len(scene.actions) - 1) + ["allowed" if allowed_all else "refused"]
    seen = [(e.get("action"), e.get("decision")) for e in events]
    verified = [_mapping(e.get("facts")).get("verified") for e in events if e.get("action") == KYC_ACTION]
    timeline_ok = seen == list(zip(scene.actions, want_decisions)) and verified == list(scene.verified)
    out.append((f"{prefix}.timeline", f"{len(events)} event(s): " + ", ".join(f"{str(a).rsplit('/', 1)[-1]}={d}" for a, d in seen)
                + f"; verified {verified}", timeline_ok))
    leaked = [e.get("seq") for e in events if e.get("action") == KYC_ACTION and (
        _mapping(e.get("facts")).get("applicant_id") != SENSITIVE or _plain_ids(e.get("facts")))]
    out.append((f"{prefix}.sensitive", "the applicant is shown as (sensitive)" if not leaked
                else f"event(s) {leaked} show the applicant", not leaked and (not scene.verified or bool(events))))
    last_seq = events[-1].get("seq") if events else None
    record = decisions[0] if len(decisions) == 1 else {}
    want_verdict = "pass" if allowed_all else "deny"
    decided = (len(decisions) == 1 and record.get("policy_id") == POLICY_ID and record.get("kind") == "requires"
               and record.get("verdict") == want_verdict and record.get("mode") == "enforce"
               and record.get("seq") == last_seq and (allowed_all or record.get("reason") == scene.reason))
    out.append((f"{prefix}.decision", f"{len(decisions)} record(s): "
                + (f"{record.get('verdict')} {record.get('reason') or ''} ({record.get('mode')})".strip() if record else "-"), decided))
    if record:
        relied = record.get("relied_on_seqs") or []
        earlier = {e.get("seq") for e in events if isinstance(e.get("seq"), int) and e.get("seq") != last_seq}
        ok = relied == [1] if allowed_all else set(relied) <= earlier
        out.append((f"{prefix}.relied", f"relied on event(s) {relied}", ok))
    return out


def judge_audit_calls(doc: Mapping[str, Any]) -> List[Result]:
    """Audit mode: the skip-KYC call is let through."""
    calls = doc.get("calls") if isinstance(doc.get("calls"), list) else []
    call = calls[-1] if len(calls) == 1 else {}
    let_through = call.get("status") == 200 and call.get("is_error") is False and not call.get("run_requirement")
    return [("audit.call", f"{REPORT_TOOL} without KYC: " + ("let through (audit mode)" if let_through
                                                              else f"HTTP {call.get('status')} {_text(call)[:120]}"), let_through)]


def judge_audit_history(events: Sequence[Mapping[str, Any]], decisions: Sequence[Mapping[str, Any]]) -> List[Result]:
    """Audit mode: the step ran and one `deny` verdict in mode `audit` records what
    enforcement would have done."""
    record = decisions[0] if len(decisions) == 1 else {}
    ok = (len(events) == 1 and events[0].get("decision") == "allowed" and record.get("verdict") == "deny"
          and record.get("mode") == "audit" and record.get("reason") == "no_event" and record.get("policy_id") == POLICY_ID)
    return [("audit.decision", f"{len(decisions)} record(s): " + (f"{record.get('verdict')} {record.get('reason')} ({record.get('mode')})"
                                                                  if record else "-"), ok)]


def judge_inbox(listing: Any, system_id: str) -> Tuple[Optional[bool], str]:
    """The audit hit as an Inbox item (one per policy per UTC day). It is raised by
    the assurance sweep on the scheduler's tick, so its absence is not a failure."""
    for item in (_mapping(listing).get("items") or []):
        if (isinstance(item, Mapping) and item.get("category") == "run_policy" and item.get("ai_system_id") == system_id
                and POLICY_ID in str(item.get("fingerprint"))):
            return True, f"{item.get('severity')}: {item.get('title')}"
    return None, "no Inbox item yet: the assurance sweep raises it on its next tick; look again in a minute"
