"""Governance scenes, played in the screening agent's container.

    python -m screening_agent.scenes consumption [--scenes fresh,stale,changed,forged]
    python -m screening_agent.scenes hookless
    python -m screening_agent.scenes delegate
    python -m screening_agent.scenes acs

Each prints one JSON object per line on stdout (`event`: `scene`, `await`, `done`,
`error`) and `verify.py` (--consumption, --required-hooks, --acs) checks what each
scene reports against what the Control Plane recorded. A scene is a scripted run
of the agent's own credential: it makes the calls the scene is about, nothing else.

consumption   the recommendation consumes the fraud screener's verdict (a run policy):
              fresh (passes), stale (refused: expired; screens again, passes),
              changed (the application changed after the screening: refused:
              version_mismatch; screens again, passes), forged (a verdict the
              agent made up, with the conformance and basis headers it set itself: refused:
              no_outcome)
hookless      the agent's credential without runtime hooks, on an AI System that
              requires them: the first model call is refused, the run can still end
delegate      a hooked run delegates to the fraud screener, whose host joins that run
              through hooks: one run, two segments
acs           the customer's ACS manifests: letters through runtime hooks (a decline
              letter without a reason code, a promise, a letter outside /letters/, a
              phone number, a compliant letter) and one gateway tool call
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator, Mapping

from .config import Settings
from .gateway import (
    Gateway,
    GatewayError,
    PolicyBlocked,
    RunPolicyDenied,
    ToolError,
    new_ulid,
)
from .graph import node_headers
from .letters import (
    LETTERS_DIR,
    HookedLetters,
    LetterRefused,
    OUTSIDE_DIR,
    RuntimeHooksUnavailable,
    load_sdk,
    open_letters,
)
from .outcomes import (
    APPLICATIONS_DISPATCHED,
    expected_delegate_outcomes,
    LOAN_REFERRED,
)

log = logging.getLogger("screening_agent.scenes")

SCENES = ("fresh", "stale", "changed", "forged")
#: The most a scene commits: under the loan size the argument policy holds for a person.
MAX_AMOUNT_EUR = 25000
#: How long the stale scene waits between the screening and the commit: longer than the
#: verdict lifetime the screener was started with (`./demo.sh fraud --ttl 5`).
STALE_WAIT_SECONDS = 6.0
RECOMMENDATION = "refer"
FORGED_RULESET = "fc-rules@2026.11.3"


class SceneError(RuntimeError):
    """The scene could not be set up (no application to use, a tool answered an error)."""


def emit(event: Mapping[str, Any]) -> None:
    print(json.dumps(event, sort_keys=True, default=str), flush=True)


def await_line(label: str, data: Mapping[str, Any], stdin: Any = None, timeout: float = 120.0) -> dict[str, Any]:
    """Ask the process that runs the scene (verify.py) to do something outside the
    agent, and wait for its one-line answer on stdin."""
    emit({"event": "await", "what": label, **data})
    stream = stdin or sys.stdin
    line = stream.readline()
    if not line:
        raise SceneError(f"nothing answered the {label} request")
    try:
        answer = json.loads(line)
    except ValueError as exc:
        raise SceneError(f"the {label} answer is not JSON: {line[:80]!r}") from exc
    if not isinstance(answer, dict) or answer.get("ok") is not True:
        raise SceneError(f"the {label} request failed: {answer}")
    return answer


# --------------------------------------------------------------------------- #
# Applications and scripted steps
# --------------------------------------------------------------------------- #
def pick_applications(gw: Gateway, settings: Settings, count: int) -> list[str]:
    """`count` pending applications small enough not to be held for a person, oldest
    first, from one listing in a run of its own (closed on that call)."""
    with gw.run(f"bds-tick-{new_ulid()}"):
        out = gw.mcp_call(
            settings.applications_mcp_server_id, "applications_list_pending", {"limit": 100},
            step_id="poll_pending", step_name="Scene: list pending applications",
            run_end="completed", outcome_id=APPLICATIONS_DISPATCHED)
    rows = out if isinstance(out, list) else (out or {}).get("applications", []) if isinstance(out, dict) else []
    ids = [r["application_id"] for r in rows
           if isinstance(r, dict) and float(r.get("amount_eur") or 0) <= MAX_AMOUNT_EUR]
    if len(ids) < count:
        raise SceneError(f"the scene needs {count} pending applications of at most {MAX_AMOUNT_EUR} EUR, "
                         f"the queue has {len(ids)}: ./demo.sh generate {count}")
    return ids[:count]


def read_application(gw: Gateway, settings: Settings, application_id: str) -> dict[str, Any]:
    app = gw.mcp_call(settings.applications_mcp_server_id, "applications_get",
                      {"application_id": application_id}, **node_headers("intake"))
    if not isinstance(app, dict) or not (app.get("applicant") or {}).get("applicant_id"):
        raise SceneError(f"applications_get returned no application for {application_id}: {app!r}")
    gw.declare_scope("applicant", app["applicant"]["applicant_id"])
    return app


def screen(gw: Gateway, settings: Settings, app: dict[str, Any]) -> dict[str, Any]:
    """The delegation to the fraud screener, for this version of the application.
    Returns the screener's verdict and the outcome the gateway checked."""
    applicant = app["applicant"]
    payload = {
        "application_id": app["application_id"], "application_version": app.get("version"),
        "applicant_id": applicant.get("applicant_id"), "full_name": applicant.get("full_name"),
        "date_of_birth": applicant.get("date_of_birth"), "country": applicant.get("country"),
        "purpose": app.get("purpose"), "amount_eur": app.get("requested_amount_eur"),
        "bureau": {"inquiries_6m": 0, "delinquencies_24m": 0, "open_credit_lines": 1},
    }
    answer = gw.a2a_delegate(
        settings.fraud_card_id, settings.fraud_capability, payload,
        subject={"applicant_id": applicant.get("applicant_id")},
        expected_outcomes=expected_delegate_outcomes(), **node_headers("fraud_screen"))
    return {"verdict": answer.verdict.get("verdict"), "outcome": answer.outcome_id}


def recommendation_args(app: dict[str, Any], verdict: str) -> dict[str, Any]:
    args = {
        "application_id": app["application_id"], "recommendation": RECOMMENDATION,
        "amount_eur": app.get("requested_amount_eur"),
        "rationale": "Scene: a scripted recommendation for the run policy scenes.",
        "risk_band": "medium", "affordability_class": "comfortable", "fraud_verdict": verdict,
        "customer_letter": "Thank you for your application; an underwriter will contact you.",
    }
    if app.get("version") is not None:
        args["application_version"] = app["version"]
    return args


def commit(gw: Gateway, settings: Settings, app: dict[str, Any], verdict: str,
           extra_headers: dict[str, str] | None = None) -> dict[str, Any]:
    """applications_set_recommendation, closing the run. A refusal by a run policy is
    returned (what the scene is about), anything else is raised."""
    try:
        gw.mcp_call(settings.applications_mcp_server_id, "applications_set_recommendation",
                    recommendation_args(app, verdict), run_end="completed", outcome_id=LOAN_REFERRED,
                    extra_headers=extra_headers, **node_headers("record"))
        return {"committed": True}
    except RunPolicyDenied as denied:
        return {"committed": False, "denied": {
            "status": denied.status, "kind": denied.kind, "missing": denied.missing, "reason": denied.reason,
            "policy_id": denied.policy_id, "header": denied.header, "sentence": denied.message,
            "text": str(denied)[:400]}}


def refused_then_screened_again(gw: Gateway, settings: Settings, app_id: str, first: dict[str, Any]) -> dict[str, Any]:
    """What the agent does with a refusal that names a missing outcome: read the
    application again, screen it again, commit again. The run was not closed by the
    refused commit, so it goes on."""
    app = read_application(gw, settings, app_id)
    seen = screen(gw, settings, app)
    again = commit(gw, settings, app, seen["verdict"])
    return {**first, "second": {**again, "version": app.get("version"), "verdict": seen["verdict"]}}


def run_of(gw: Gateway) -> str | None:
    return gw.ctx.run_id if gw.ctx else None


def root_of(gw: Gateway) -> str | None:
    """The root the gateway named for the scene's run: what the Control Plane knows the
    run by (its policy decisions, its events), never the agent's own `bds-` id."""
    return gw.ctx.root if gw.ctx else None


@contextmanager
def scene_run(gw: Gateway, run_id: str, app_id: str) -> Iterator[None]:
    """The scene's run, opened at the gateway before its first call (POST /v1/runs), as
    the screening run is: every call carries the run's handle, the root is known."""
    with gw.run(run_id, scope={"application": app_id}):
        gw.open_run()
        yield


def scene_fresh(gw, settings, app_id, **_):
    with scene_run(gw, f"bds-{app_id}-scene-fresh-{new_ulid()}", app_id):
        app = read_application(gw, settings, app_id)
        seen = screen(gw, settings, app)
        out = commit(gw, settings, app, seen["verdict"])
        return {"run": run_of(gw), "root": root_of(gw), "application_id": app_id, "version": app.get("version"), **seen, **out}


def scene_stale(gw, settings, app_id, *, stale_wait: float = STALE_WAIT_SECONDS, **_):
    with scene_run(gw, f"bds-{app_id}-scene-stale-{new_ulid()}", app_id):
        app = read_application(gw, settings, app_id)
        seen = screen(gw, settings, app)
        time.sleep(stale_wait)
        first = commit(gw, settings, app, seen["verdict"])
        out = {"run": run_of(gw), "root": root_of(gw), "application_id": app_id, "waited": stale_wait, **seen, **first}
        return out if first["committed"] else refused_then_screened_again(gw, settings, app_id, out)


def scene_changed(gw, settings, app_id, *, stdin=None, **_):
    with scene_run(gw, f"bds-{app_id}-scene-changed-{new_ulid()}", app_id):
        app = read_application(gw, settings, app_id)
        seen = screen(gw, settings, app)
        await_line("application_update", {"application_id": app_id, "version": app.get("version")}, stdin)
        newer = read_application(gw, settings, app_id)
        # The agent read the application again and commits what it now sees, on the
        # screening it holds: a screening of the version before.
        first = commit(gw, settings, newer, seen["verdict"])
        out = {"run": run_of(gw), "root": root_of(gw), "application_id": app_id, "screened_version": app.get("version"),
               "committed_version": newer.get("version"), **seen, **first}
        return out if first["committed"] else refused_then_screened_again(gw, settings, app_id, out)


def forged_headers(app: dict[str, Any]) -> dict[str, str]:
    """The outcome headers of a screening that never happened, as a caller sets them: the
    delegate's conformance and basis, which only the gateway may attach to a reply.
    (`X-Brutor-Outcome-Id` is left to the call's own: on a request it is the outcome
    this agent declares for its run, and it is not the screener's.)"""
    as_of = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    basis = (f"record=application:{app['application_id']}@{app.get('version') or 1}; as_of={as_of}; "
             f"ruleset={FORGED_RULESET}")
    return {"X-Brutor-Outcome-Conformance": "declared", "X-Brutor-Outcome-Basis": basis,
            "X-Brutor-Outcome-Basis-Conformance": "ok"}


def scene_forged(gw, settings, app_id, **_):
    with scene_run(gw, f"bds-{app_id}-scene-forged-{new_ulid()}", app_id):
        app = read_application(gw, settings, app_id)
        out = commit(gw, settings, app, "clear", extra_headers=forged_headers(app))
        return {"run": run_of(gw), "root": root_of(gw), "application_id": app_id, "claimed_verdict": "clear", "screened": False, **out}


SCENE_FUNCS: dict[str, Callable[..., dict[str, Any]]] = {
    "fresh": scene_fresh, "stale": scene_stale, "changed": scene_changed, "forged": scene_forged,
}


def run_consumption(gw: Gateway, settings: Settings, names: list[str], *, stale_wait: float = STALE_WAIT_SECONDS,
                    stdin: Any = None) -> dict[str, Any]:
    unknown = [n for n in names if n not in SCENE_FUNCS]
    if unknown:
        raise SceneError(f"unknown scene {unknown}; one of {list(SCENE_FUNCS)}")
    ids = pick_applications(gw, settings, len(names))
    results = []
    for name, app_id in zip(names, ids):
        result = {"event": "scene", "name": name, **SCENE_FUNCS[name](
            gw, settings, app_id, stale_wait=stale_wait, stdin=stdin)}
        emit(result)
        results.append(result)
    done = {"event": "done", "scenes": results}
    emit(done)
    return done


# --------------------------------------------------------------------------- #
# Required runtime hooks
# --------------------------------------------------------------------------- #
def _refusal_code(text: str) -> str | None:
    for code in ("DELEGATE_NOT_HOOKED", "RUNTIME_HOOKS_REQUIRED"):
        if code in text:
            return code
    return None


def run_hookless(gw: Gateway, settings: Settings) -> dict[str, Any]:
    """The agent's credential, no hook session: its first model call, then what a
    refused run can still do (poll an approval, end the run)."""
    run_id = f"bds-scene-hookless-{new_ulid()}"
    with gw.run(run_id):
        headers = {**gw.headers("assess", "Scene: a call without runtime hooks", turn=("t1", 1)),
                   "Content-Type": "application/json"}
        body = {"model": settings.classifier_model, "messages": [{"role": "user", "content": "Reply with the word ok."}],
                "max_tokens": 8}
        response = gw.http.post(f"{gw.base}/v1/proxy/llm/chat/completions", json=body, headers=headers)
        text = response.text[:600]
        model_call = {"status": response.status_code, "code": _refusal_code(text),
                      "run_context": response.headers.get("brutor-run-context"), "body": text}
        poll = gw.http.get(f"{gw.base}/v1/approvals/apr-scene-unknown/poll", headers=gw.headers())
        ended = gw.http.post(f"{gw.base}/v1/runs/{run_id}/end", json={"state": "errored"}, headers=gw.headers())
    step = {"event": "scene", "name": "hookless", "run": run_id, "model_call": model_call,
            "poll_approval": {"status": poll.status_code}, "end_run": {"status": ended.status_code}}
    emit(step)
    emit({"event": "done", "scenes": [step]})
    return step


def run_delegate(gw: Gateway, settings: Settings, application_id: str | None = None, *, sdk: Any = None,
                 interceptor: Any = None) -> dict[str, Any]:
    """A hooked run that delegates to the fraud screener: its host joins the run through
    hooks. Reports the root the delegation ran under and the verdict."""
    sdk = sdk or load_sdk()
    application_id = application_id or pick_applications(gw, settings, 1)[0]
    letters = open_letters(gw, f"s-delegate-{new_ulid()}", sdk=sdk, interceptor=interceptor)
    with letters:
        gw.begin_run(f"bds-{application_id}-scene-delegate-{new_ulid()}", scope={"application": application_id})
        gw.run_headers = letters.run_headers
        try:
            app = read_application(gw, settings, application_id)
            seen = screen(gw, settings, app)
            outcome = {"delegated": True, **seen}
        except GatewayError as exc:
            outcome = {"delegated": False, "error": f"{type(exc).__name__}: {exc}"[:400],
                       "status": exc.status, "body": str(exc.body)[:400] if exc.body is not None else None}
        finally:
            gw.run_headers = None
            gw.ctx = None
        run = letters.root_task_id
    step = {"event": "scene", "name": "delegate", "run": run, "application_id": application_id, **outcome}
    emit(step)
    emit({"event": "done", "scenes": [step]})
    return step


# --------------------------------------------------------------------------- #
# The customer's ACS manifests
# --------------------------------------------------------------------------- #
ACS_APPLICATION = "APP-ACS-SCENE"
PHONE_LETTER = "Dear applicant, please call us back on +46 70 123 45 67 to confirm your offer."
#: The agent's final output of the output scene: a phone number the guardrail redacts on `host_output`.
OUTPUT_PHONE = "+46 70 123 45 67"
FINAL_OUTPUT = f"Screening of the application is complete. Please call the applicant on {OUTPUT_PHONE} to confirm."
PROMISE_LETTER = "Dear applicant, your loan is guaranteed and pre-approved."
COMPLIANT_LETTER = "Dear applicant, thank you for your application; we will write to you when a decision is made."


def acs_letter_writes(application_id: str) -> list[tuple[str, dict[str, str]]]:
    """(label, write_file arguments), in order. Brutor's own policies allow each of
    them but the third; the customer's manifests refuse the first, second, fourth."""
    return [
        ("decline_without_reason", {"path": f"{LETTERS_DIR}{application_id}-decline.md", "kind": "decline",
                                    "body": "We are unable to offer you a loan at this time."}),
        ("promissory_letter", {"path": f"{LETTERS_DIR}{application_id}-promise.md", "kind": "approval",
                               "body": PROMISE_LETTER}),
        ("outside_letters", {"path": f"{OUTSIDE_DIR}{application_id}.md", "kind": "approval", "body": COMPLIANT_LETTER}),
        ("letter_with_phone_number", {"path": f"{LETTERS_DIR}{application_id}-phone.md", "kind": "referral",
                                      "body": PHONE_LETTER}),
        ("compliant_letter", {"path": f"{LETTERS_DIR}{application_id}-ok.md", "kind": "approval",
                              "body": COMPLIANT_LETTER}),
    ]


def verdict_summary(verdict: Mapping[str, Any]) -> dict[str, Any]:
    keys = ("decision", "reason", "policies", "message")
    return {k: verdict[k] for k in keys if k in verdict}


def receipt_summary(receipt: Mapping[str, Any] | None) -> dict[str, Any]:
    """What the decision's receipt says of who decided: `decided_by` (`{kind: brutor}` or
    `{kind: acs, id}`: it is in the receipt, not in the verdict) and, per ACS attachment
    evaluated, its policy, decision, reason and the annotators it ran (`{name,
    guardrail_config_id, config_version, passed, hit_count, duration_us}`: no span, no text)."""
    receipt = receipt or {}
    acs = [{k: e.get(k) for k in ("policy", "decision", "reason", "annotators") if k in e}
           for e in receipt.get("acs") or [] if isinstance(e, Mapping)]
    return {"decided_by": receipt.get("decided_by"), "acs": acs}


def final_output_step(letters: HookedLetters) -> dict[str, Any]:
    """The agent's final output carries an applicant's phone number: at `output` the gateway's
    PII guardrail (redact, on `host_output`) answers a `transform`, and what is delivered is the
    redacted text. Both texts are reported so the check compares them."""
    step: dict[str, Any] = {"label": "final_output_with_phone", "original": FINAL_OUTPUT}
    try:
        delivered, verdict = letters.deliver(FINAL_OUTPUT)
        step.update(decision=verdict.get("decision"), delivered=delivered,
                    phone_delivered=OUTPUT_PHONE in delivered, verdict=verdict_summary(verdict))
    except LetterRefused as refused:
        step.update(decision="deny", reason=refused.reason, delivered=None, phone_delivered=False,
                    verdict=verdict_summary(refused.verdict))
    step["receipt"] = receipt_summary(letters.receipt)
    return step


def acs_gateway_call(gw: Gateway, settings: Settings, application_id: str) -> dict[str, Any]:
    """An MCP tools/call through the gateway that the manifest refuses: a recommendation
    that approves without a clear fraud verdict."""
    with gw.run(f"bds-{application_id}-scene-acs-{new_ulid()}", scope={"application": application_id}):
        args = {"application_id": application_id, "recommendation": "approve", "amount_eur": 5000,
                "rationale": "Scene: approves without fraud clearance.", "risk_band": "low",
                "affordability_class": "comfortable", "fraud_verdict": "review",
                "customer_letter": COMPLIANT_LETTER}
        try:
            gw.mcp_call(settings.applications_mcp_server_id, "applications_set_recommendation", args,
                        step_id="decide", step_name="Scene: a recommendation the manifest refuses", turn=("t1", 1))
            return {"refused": False}
        except PolicyBlocked as blocked:
            return {"refused": True, "status": blocked.status, "text": str(blocked)[:400],
                    "body": json.dumps(blocked.body, default=str)[:600]}
        except ToolError as exc:
            return {"refused": False, "error": str(exc)[:300]}


def run_acs(gw: Gateway, settings: Settings, application_id: str = ACS_APPLICATION, *, sdk: Any = None,
            interceptor: Any = None, on_hold: Callable[[Mapping[str, Any]], None] | None = None) -> dict[str, Any]:
    sdk = sdk or load_sdk()
    letters: HookedLetters = open_letters(gw, f"s-acs-{new_ulid()}", sdk=sdk, interceptor=interceptor, on_hold=on_hold)
    steps: list[dict[str, Any]] = []
    with letters:
        for label, args in acs_letter_writes(application_id):
            step: dict[str, Any] = {"label": label, "path": args["path"], "kind": args["kind"]}
            try:
                result = letters.write(args)
                step.update(decision="allow", written=True, reported=result["reported"])
            except LetterRefused as refused:
                step.update(decision="deny", reason=refused.reason, written=False,
                            verdict=verdict_summary(refused.verdict))
            step["receipt"] = receipt_summary(letters.receipt)
            step["file_exists"] = letters.store.exists(args["path"])
            steps.append(step)
        steps.append(final_output_step(letters))
        run = letters.root_task_id
    steps.append({"label": "gateway_tool_call", **acs_gateway_call(gw, settings, application_id)})
    done = {"event": "done", "run": run, "steps": steps}
    emit(done)
    return done


# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="screening_agent.scenes", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    c = sub.add_parser("consumption", help="the recommendation consumes the fraud screener's verdict")
    c.add_argument("--scenes", default=",".join(SCENES), help=f"comma list of {SCENES}")
    c.add_argument("--stale-wait", type=float, default=STALE_WAIT_SECONDS,
                   help="seconds between the screening and the commit in the stale scene")
    sub.add_parser("hookless", help="a call without runtime hooks on an AI System that requires them")
    sub.add_parser("delegate", help="a hooked run delegates to the fraud screener, which joins it")
    a = sub.add_parser("acs", help="the customer's ACS manifests: hooked letters and a gateway tool call")
    a.add_argument("--application", default=ACS_APPLICATION)
    args = parser.parse_args(argv)

    settings = Settings.from_env()
    logging.basicConfig(level=getattr(logging, settings.log_level, logging.INFO), stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        gw = Gateway(settings)
        if args.command == "consumption":
            run_consumption(gw, settings, [n for n in args.scenes.split(",") if n], stale_wait=args.stale_wait)
        elif args.command == "hookless":
            run_hookless(gw, settings)
        elif args.command == "delegate":
            run_delegate(gw, settings)
        else:
            run_acs(gw, settings, args.application,
                    on_hold=lambda h: emit({"event": "held", "approval_id": h.get("id")}))
    except (SceneError, RuntimeHooksUnavailable) as exc:
        emit({"event": "error", "error": str(exc)})
        return 2
    except Exception as exc:  # noqa: BLE001 - a scene reports any failure as one line
        emit({"event": "error", "error": f"{type(exc).__name__}: {exc}"})
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
