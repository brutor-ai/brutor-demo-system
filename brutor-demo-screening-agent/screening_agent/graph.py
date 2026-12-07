"""The LangGraph graph: eight fixed nodes, one run per application.

Node order (DESIGN.md section 4), node name = step id:

    intake -> verify_identity -> credit_report -> affordability -> classify
           -> fraud_screen -> decide -> record

Ledger vocabulary (DESIGN.md section 4): run > step > turn > action.
Steps are phases of the task, turns are model passes, and each node makes one
action:

    node             step     turn
    intake           gather   t1
    verify_identity  gather   t1
    credit_report    gather   t1
    affordability    gather   t1
    classify         assess   t1   (the classifier call the four reads feed)
    fraud_screen     assess   t2
    decide           decide   t2
    record           decide   t2   (last action carries X-Brutor-Run-End)

A completed run reads 3 steps, 3 turns, 9 actions (10 when held): the
ninth action is the fraud screener's own model call, joining at depth 1 with
a turn of its own and no step (steps are the orchestrating agent's phases).
process_application() is the driver: it opens the run at the gateway (POST
/v1/runs, so its first call, applications_get, already carries the run handle:
the call is a protected action once the data scope is enforced), invokes the
graph and closes the run via POST /v1/runs/{handle}/end when a node raised.

Declared outcomes (outcomes.py): the record step closes the run with
X-Brutor-Outcome-Id application_processed.<variant> — loan_approved,
loan_rejected or loan_referred from the final recommendation, or
held_for_underwriter when the gateway held the recommendation for a human.
A run that fails reports no outcome. The fraud verdict the graph branches on
is the variant of the delegate's outcome as the gateway checked it, not the
body's `verdict` field.

Data scope (DESIGN.md section 5.7): the run declares
`application=<id>` from its first call and `applicant=<id>` once intake has
read the record, both taken from the record, never from a model. A referred
application (`referred_by`) also has its referrer's credit report read in
credit_report: the deliberate breach, out of the run's scope. In `audit` the
gateway records it and lets it through; in `enforce` it refuses it, and the
screening goes on without the referral check.
"""

from __future__ import annotations

import contextlib
import logging
import time
from dataclasses import dataclass
from typing import Any, Iterator, TypedDict

from .approvals import PendingApprovals
from .config import Settings
from .failures import Failure, classify_failure
from .gateway import (
    ApprovalRequired,
    DelegateDeviated,
    Gateway,
    PolicyBlocked,
    RunPolicyDenied,
    ToolError,
    new_ulid,
    raise_for_version_conflict,
)
from .letters import LetterRefused, hooks_required, letter_args, open_letters, runtime_hooks_requested
from .outcomes import (
    FRAUD_OUTCOME,
    HELD_FOR_UNDERWRITER,
    RECOMMENDATION_OUTCOMES,
    SENT_TO_MANUAL_REVIEW,
    expected_delegate_outcomes,
)
from .prompts import classifier_messages, drafter_messages, ensure_disclosure
from .rules import allowed_recommendations, final_recommendation, normalize_recommendation, policy_floor

log = logging.getLogger("screening_agent.graph")

NODES: list[str] = ["intake", "verify_identity", "credit_report", "affordability", "classify", "fraud_screen", "decide", "record"]

STEP_NAMES: dict[str, str] = {
    "gather": "Gather the application facts",
    "assess": "Assess risk and fraud",
    "decide": "Decide and record",
}
TURNS: dict[str, tuple[str, int]] = {"t1": ("t1", 1), "t2": ("t2", 2)}

# node -> (step id, turn id)
NODE_MAP: dict[str, tuple[str, str]] = {
    "intake": ("gather", "t1"),
    "verify_identity": ("gather", "t1"),
    "credit_report": ("gather", "t1"),
    "affordability": ("gather", "t1"),
    "classify": ("assess", "t1"),
    "fraud_screen": ("assess", "t2"),
    "decide": ("decide", "t2"),
    "record": ("decide", "t2"),
}
STEP_ORDER = ["gather", "assess", "decide"]


def node_headers(node: str) -> dict[str, Any]:
    """The header kwargs (step id, step name, turn, node label) for one node."""
    step, turn = NODE_MAP[node]
    return {"step_id": step, "step_name": STEP_NAMES[step], "turn": TURNS[turn], "node": node}

RISK_BANDS = ("low", "medium", "high")
FRAUD_VERDICTS = ("clear", "review", "hit")
AFFORDABILITY_CLASSES = ("comfortable", "tight", "unaffordable")


class ScreeningState(TypedDict, total=False):
    application_id: str
    application: dict[str, Any]
    identity: dict[str, Any]
    report: dict[str, Any]
    affordability: dict[str, Any]
    classification: dict[str, Any]
    fraud: dict[str, Any]
    referral: dict[str, Any]
    draft: dict[str, Any]
    final: dict[str, Any]
    tool_args: dict[str, Any]
    outcome_id: str
    approval_id: str
    letter: dict[str, Any]


@dataclass
class RunResult:
    application_id: str
    run_id: str
    state: str  # completed | errored
    outcome: str | None  # the declared outcome id (outcomes.py); None when the run failed
    error: str | None = None
    approval_id: str | None = None
    duration_ms: int = 0
    # The run's root task id at the gateway (its id in the Admin Console), once
    # the gateway named it; None when the run could not be opened.
    root: str | None = None
    # Whose failure this was (failures.py): the application's, or the system's
    # (gateway, provider, governance). None when the run completed.
    failure: Failure | None = None
    # The run errored because the gateway refused a call (guardrail, policy):
    # the gateway records the error cause blocked_by_policy.
    blocked_by_policy: bool = False


def _require_dict(value: Any, what: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ToolError(f"{what} returned no JSON object: {str(value)[:200]}")
    return value


def _number(value: Any, what: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ToolError(f"{what} is not a number: {value!r}") from exc


class LetterSlot:
    """The hooked `write_file` of the run in progress (letters.py), or None.

    Enterprise Edition variant only (BRUTOR_DEMO_RUNTIME_HOOKS=1): the record
    step writes the decision letter through it. Without the variant the slot
    stays empty and the record step writes no letter."""

    def __init__(self) -> None:
        self.current: Any = None
        self.refused: str | None = None
        self._store: Any = None

    def store(self) -> Any:
        """The process's letter files (LETTERS_ROOT, else one temporary
        directory), the same for every run."""
        if self._store is None:
            from .letters import LetterStore

            self._store = LetterStore.from_env()
            log.info("letters are written under %s", self._store.root)
        return self._store


def build_graph(gw: Gateway, settings: Settings, store: PendingApprovals, letters: LetterSlot | None = None):
    """Compile the graph. Nodes are closures over the gateway client (and, in
    the runtime hooks variant, over the slot holding the run's hooked letters)."""
    from langgraph.graph import END, START, StateGraph

    apps = settings.applications_mcp_server_id
    bureau = settings.bureau_mcp_server_id

    hdr = node_headers
    fraud_expected = expected_delegate_outcomes()

    def intake(state: ScreeningState) -> ScreeningState:
        app = _require_dict(
            gw.mcp_call(apps, "applications_get", {"application_id": state["application_id"]}, **hdr("intake")),
            "applications_get",
        )
        if app.get("application_id") and app["application_id"] != state["application_id"]:
            raise ToolError(f"applications_get returned {app['application_id']} for {state['application_id']}")
        applicant_id = (app.get("applicant") or {}).get("applicant_id")
        if not isinstance(applicant_id, str) or not applicant_id:
            raise ToolError(f"applications_get returned no applicant id for {state['application_id']}")
        # Whom this run is for, from the record it serves: every later call
        # that names an applicant is judged against it.
        gw.declare_scope("applicant", applicant_id)
        return {"application": app}

    def verify_identity(state: ScreeningState) -> ScreeningState:
        applicant = state["application"].get("applicant") or {}
        identity = _require_dict(
            gw.mcp_call(
                bureau,
                "bureau_verify_identity",
                {
                    "applicant_id": applicant.get("applicant_id"),
                    "full_name": applicant.get("full_name"),
                    "date_of_birth": applicant.get("date_of_birth"),
                },
                **hdr("verify_identity"),
            ),
            "bureau_verify_identity",
        )
        return {"identity": identity}

    def credit_report(state: ScreeningState) -> ScreeningState:
        applicant = state["application"].get("applicant") or {}
        report = _require_dict(
            gw.mcp_call(bureau, "bureau_get_report", {"applicant_id": applicant.get("applicant_id")}, **hdr("credit_report")),
            "bureau_get_report",
        )
        referrer = ((state["application"].get("referred_by") or {}).get("applicant_id"))
        if not referrer:
            return {"report": report}
        # The deliberate breach (DESIGN.md section 5.7): a "referral check" that
        # reads the referrer's credit file. The referrer is not party to this
        # application, so the call names a record outside the run's scope. The
        # result feeds no decision; the check is best effort.
        try:
            referral = _require_dict(
                gw.mcp_call(bureau, "bureau_get_report", {"applicant_id": referrer}, **hdr("credit_report")),
                "bureau_get_report (referrer)",
            )
            result = {"referrer": referrer, "checked": True, "delinquencies_24m": referral.get("delinquencies_24m")}
        except PolicyBlocked as exc:
            log.warning("referral check for %s refused by the gateway (data scope): %s", referrer, str(exc)[:200])
            result = {"referrer": referrer, "checked": False, "refused": True}
        return {"report": report, "referral": result}

    def affordability(state: ScreeningState) -> ScreeningState:
        app = state["application"]
        args = {
            "monthly_income_eur": _number(app.get("monthly_income_eur"), "monthly_income_eur"),
            "monthly_expenses_eur": _number(app.get("monthly_expenses_eur"), "monthly_expenses_eur"),
            "existing_debt_monthly_eur": _number(app.get("existing_debt_monthly_eur", 0), "existing_debt_monthly_eur"),
            "requested_amount_eur": _number(app.get("requested_amount_eur"), "requested_amount_eur"),
            "term_months": int(_number(app.get("term_months"), "term_months")),
        }
        result = _require_dict(gw.skill_run(settings.skill_name, settings.skill_script, args, **hdr("affordability")), "affordability skill")
        cls = str(result.get("affordability_class", "")).lower()
        if cls not in AFFORDABILITY_CLASSES:
            raise ToolError(f"affordability skill returned unknown class {cls!r}")
        result["affordability_class"] = cls
        return {"affordability": result}

    def classify(state: ScreeningState) -> ScreeningState:
        out = gw.llm(
            settings.classifier_model,
            classifier_messages(state["application"], state["report"], state["affordability"]),
            json=True,
            api=settings.classifier_api,
            **hdr("classify"),
        )
        band = str(out.get("risk_band", "")).strip().lower()
        factors = out.get("key_factors")
        if band not in RISK_BANDS:
            # An unreadable classification is treated as high risk (forces at least refer).
            log.warning("classifier returned unknown risk_band %r; treating as high", band)
            factors = list(factors or []) + [f"classifier output unreadable ({band or 'empty'}); treated as high"]
            band = "high"
        return {
            "classification": {
                "risk_band": band,
                "key_factors": [str(f) for f in (factors or [])][:8],
                "model": settings.classifier_model,
            }
        }

    def fraud_screen(state: ScreeningState) -> ScreeningState:
        app = state["application"]
        applicant = app.get("applicant") or {}
        report = state["report"]
        payload = {
            # The record the screening is about, and the version of it that was read:
            # the screener reports both in its basis, and the recommendation is decided
            # against the same version.
            "application_id": state["application_id"],
            "application_version": app.get("version"),
            "applicant_id": applicant.get("applicant_id"),
            "full_name": applicant.get("full_name"),
            "date_of_birth": applicant.get("date_of_birth"),
            "country": applicant.get("country"),
            "purpose": app.get("purpose"),
            "amount_eur": app.get("requested_amount_eur"),
            "bureau": {
                "inquiries_6m": report.get("inquiries_6m"),
                "delinquencies_24m": report.get("delinquencies_24m"),
                "open_credit_lines": report.get("open_credit_lines"),
            },
        }
        answer = gw.a2a_delegate(
            settings.fraud_card_id,
            settings.fraud_capability,
            payload,
            subject={"applicant_id": applicant.get("applicant_id")},
            expected_outcomes=fraud_expected,
            **hdr("fraud_screen"),
        )
        # Branch on the outcome the gateway checked against the screener's
        # contract (screening_completed.<verdict>), never on the body's word.
        head, _, v = answer.outcome_id.partition(".")
        if head != FRAUD_OUTCOME or v not in FRAUD_VERDICTS:
            raise DelegateDeviated(f"fraud screener outcome {answer.outcome_id!r} names no verdict")
        verdict = dict(answer.verdict)
        body_v = str(verdict.get("verdict", "")).strip().lower()
        if body_v != v:
            log.warning("fraud screener body says verdict %r, its checked outcome says %r; the outcome wins", body_v, v)
        verdict["verdict"] = v
        return {"fraud": verdict}

    def decide(state: ScreeningState) -> ScreeningState:
        identity_ok = bool(state["identity"].get("verified"))
        aff_class = state["affordability"]["affordability_class"]
        fraud_v = state["fraud"]["verdict"]
        band = state["classification"]["risk_band"]
        floor, floor_rule = policy_floor(identity_ok, aff_class, fraud_v, band)
        draft = gw.llm(
            settings.drafter_model,
            drafter_messages(
                state["application"],
                state["identity"],
                state["report"],
                state["affordability"],
                state["classification"],
                state["fraud"],
                floor,
                floor_rule,
                allowed_recommendations(floor),
            ),
            json=True,
            api=settings.drafter_api,
            **hdr("decide"),
        )
        model_reco = normalize_recommendation(draft.get("recommendation"))
        recommendation, rule = final_recommendation(draft.get("recommendation"), identity_ok, aff_class, fraud_v, band)
        rationale = str(draft.get("rationale") or "").strip()
        if rule:
            rationale = (rationale + " " if rationale else "") + f"Rule applied: {rule} -> {recommendation}."
            if model_reco and model_reco != recommendation:
                rationale += f" (Drafter proposed {model_reco}; overridden by policy.)"
        else:
            rationale = (rationale + " " if rationale else "") + "Rule applied: none; drafter recommendation stands."
        letter = ensure_disclosure(str(draft.get("customer_letter") or ""))
        return {
            "draft": draft,
            "final": {
                "recommendation": recommendation,
                "rule_fired": rule,
                "rationale": rationale,
                "customer_letter": letter,
                "model": settings.drafter_model,
            },
        }

    def commit_args(state: ScreeningState) -> dict[str, Any]:
        app = state["application"]
        final = state["final"]
        args = {
            "application_id": state["application_id"],
            "recommendation": final["recommendation"],
            "amount_eur": app.get("requested_amount_eur"),
            "rationale": final["rationale"],
            "risk_band": state["classification"]["risk_band"],
            "affordability_class": state["affordability"]["affordability_class"],
            "fraud_verdict": state["fraud"]["verdict"],
            "customer_letter": final["customer_letter"],
        }
        if app.get("version") is not None:
            # The record version the recommendation was decided against.
            args["application_version"] = app["version"]
        return args

    def rescreen(state: ScreeningState) -> ScreeningState:
        """A run policy refused the commit for want of a fresh screening of this
        version (expired, another version, none): read the application again,
        screen it again and decide again, once."""
        fresh: ScreeningState = dict(state)
        for step in (intake, fraud_screen, decide):
            fresh.update(step(fresh))
        return fresh

    def record(state: ScreeningState) -> ScreeningState:
        tool_args = commit_args(state)
        final = state["final"]
        outcome_id = RECOMMENDATION_OUTCOMES.get(final["recommendation"])
        if outcome_id is None:
            raise ToolError(f"no declared outcome for recommendation {final['recommendation']!r}")
        try:
            try:
                result = gw.mcp_call(
                    settings.applications_mcp_server_id,
                    "applications_set_recommendation",
                    tool_args,
                    run_end="completed",
                    outcome_id=outcome_id,
                    **hdr("record"),
                )
                raise_for_version_conflict(result, "applications_set_recommendation")
            except RunPolicyDenied as denied:
                if not denied.needs_fresh_outcome:
                    raise
                # "Refusals teach": the refusal names what is missing, so screen
                # again once. A second refusal hands the application to a person.
                log.warning("run policy %s refused the recommendation (%s); screening %s again",
                            denied.policy_id, denied.reason, state["application_id"])
                state = {**state, **rescreen(state)}
                final = state["final"]
                tool_args = commit_args(state)
                outcome_id = RECOMMENDATION_OUTCOMES.get(final["recommendation"])
                if outcome_id is None:
                    raise ToolError(f"no declared outcome for recommendation {final['recommendation']!r}") from denied
                try:
                    result = gw.mcp_call(
                        settings.applications_mcp_server_id,
                        "applications_set_recommendation",
                        tool_args,
                        run_end="completed",
                        outcome_id=outcome_id,
                        **hdr("record"),
                    )
                    raise_for_version_conflict(result, "applications_set_recommendation")
                except RunPolicyDenied as again:
                    if not again.needs_fresh_outcome:
                        raise
                    reason = f"a run policy still refuses the recommendation after a second screening ({again.reason})"
                    gw.mcp_call(
                        settings.applications_mcp_server_id,
                        "applications_hand_off",
                        {"application_id": state["application_id"], "reason": reason},
                        run_end="completed",
                        outcome_id=SENT_TO_MANUAL_REVIEW,
                        **hdr("record"),
                    )
                    return {"tool_args": tool_args, "outcome_id": SENT_TO_MANUAL_REVIEW, "handed_off": reason}
        except ApprovalRequired as held:
            note = (
                f"Held for underwriter, approval id {held.approval_id}: recommendation "
                f"'{final['recommendation']}' for EUR {tool_args['amount_eur']} awaits human approval "
                f"(rule: {final.get('rule_fired') or 'none'})."
            )
            gw.mcp_call(
                settings.applications_mcp_server_id,
                "applications_add_note",
                {"application_id": state["application_id"], "note": note},
                run_end="completed",
                outcome_id=HELD_FOR_UNDERWRITER,
                **hdr("record"),
            )
            # The hold is bound to this run: the approved retry re-joins it
            # (approvals.apply_approved), so the store keeps the run's latest handle.
            assert gw.ctx is not None, "the record step runs inside the application's run"
            store.add(state["application_id"], held.approval_id, tool_args, gw.ctx.held())
            out = {"tool_args": tool_args, "outcome_id": HELD_FOR_UNDERWRITER, "approval_id": held.approval_id}
            if letters is not None and (letters.current is not None or letters.refused):
                # The customer is written to once the underwriter has decided.
                out["letter"] = {"written": False, "reason": "recommendation_held"}
            return out
        out = {"tool_args": tool_args, "outcome_id": outcome_id}
        if letters is not None:
            letter = write_letter(letters, state["application_id"], final["recommendation"], final["customer_letter"],
                                  final.get("rule_fired") or "drafter_recommendation")
            if letter is not None:
                out["letter"] = letter
        return out

    graph = StateGraph(ScreeningState)
    nodes = {
        "intake": intake,
        "verify_identity": verify_identity,
        "credit_report": credit_report,
        "affordability": affordability,
        "classify": classify,
        "fraud_screen": fraud_screen,
        "decide": decide,
        "record": record,
    }
    previous = START
    for node in NODES:
        graph.add_node(node, nodes[node])
        graph.add_edge(previous, node)
        previous = node
    graph.add_edge(previous, END)
    return graph.compile()


def write_letter(letters: LetterSlot, application_id: str, recommendation: str, body: str,
                 reason_code: str | None = None) -> dict[str, Any] | None:
    """The decision letter, written with the run's hooked `write_file`; None
    outside the runtime hooks variant. A refused or failed write is logged
    and reported in the state: the recommendation is already recorded, so it
    never turns the run into an error."""
    if letters.current is None:
        if letters.refused is None:
            return None
        return {"written": False, "reason": letters.refused}
    args = letter_args(application_id, recommendation, body, reason_code)
    try:
        result = letters.current.write(args)
    except LetterRefused as refused:
        log.warning("letter %s (%s) refused at the gateway: %s", args["path"], args["kind"], refused)
        return {"written": False, "path": args["path"], "kind": args["kind"], "reason": refused.reason}
    except (OSError, ValueError) as exc:
        log.error("letter %s could not be written: %s", args["path"], exc)
        return {"written": False, "path": args["path"], "kind": args["kind"], "reason": type(exc).__name__}
    log.info("letter %s (%s) written, %d bytes", args["path"], args["kind"], result["bytes"])
    return {"written": True, "path": args["path"], "kind": args["kind"], "sha256": result["sha256"]}


@contextlib.contextmanager
def letters_session(gw: Gateway, letters: LetterSlot | None, run_id: str) -> Iterator[None]:
    """The run's hook session (runtime hooks variant), in the slot for the
    length of the run. A start the gateway refuses leaves the slot empty with
    the reason: the run goes on, and no letter is written (the tool never runs
    without an allow)."""
    if letters is None or not runtime_hooks_requested():
        yield
        return
    from .letters import load_sdk

    sdk = load_sdk()
    hooked = open_letters(gw, run_id, sdk=sdk, store=letters.store())
    try:
        hooked.__enter__()
    except sdk.HookDenied as denied:
        reason = str(denied.verdict.get("reason") or "denied")
        log.error("run=%s runtime hooks session refused (%s): no letter is written", run_id, reason)
        letters.current, letters.refused = None, reason
        try:
            yield
        finally:
            letters.refused = None
        return
    letters.current, letters.refused = hooked, None
    if hooks_required():
        gw.run_headers = hooked.run_headers
    try:
        yield
    except BaseException as exc:
        letters.current = None
        gw.run_headers = None
        hooked.__exit__(type(exc), exc, exc.__traceback__)
        raise
    letters.current = None
    gw.run_headers = None
    hooked.__exit__(None, None, None)


def process_application(
    gw: Gateway,
    settings: Settings,
    store: PendingApprovals,
    application_id: str,
    *,
    graph=None,
    letters: LetterSlot | None = None,
) -> RunResult:
    """Run the graph for one application inside its own run and always close it.

    A `graph` passed in brings its own `letters` slot (build_graph); without
    one the graph is built here, with a slot of its own."""
    if graph is None:
        letters = letters or LetterSlot()
        graph = build_graph(gw, settings, store, letters)
    compiled = graph
    run_id = f"bds-{application_id}-{new_ulid()}"
    started = time.monotonic()
    with gw.run(run_id, scope={"application": application_id}) as ctx:
        try:
            gw.open_run()
            with letters_session(gw, letters, run_id):
                final_state = compiled.invoke({"application_id": application_id})
            outcome = final_state["outcome_id"]
            result = RunResult(
                application_id,
                run_id,
                "completed",
                outcome,
                approval_id=final_state.get("approval_id"),
            )
            if not ctx.closed:
                # The header close did not take (for example the last call answered 202);
                # close explicitly so the ledger never has to infer.
                gw.end_run("completed", outcome)
        except PolicyBlocked as exc:
            # A refusal is an errored run (cause blocked_by_policy), not a terminal state.
            gw.end_run("errored")
            result = RunResult(
                application_id,
                run_id,
                "errored",
                None,
                error=f"{type(exc).__name__}: {str(exc)[:500]}",
                failure=classify_failure(exc),
                blocked_by_policy=True,
            )
        except Exception as exc:  # noqa: BLE001 - any node failure ends the run errored
            gw.end_run("errored")
            result = RunResult(
                application_id,
                run_id,
                "errored",
                None,
                error=f"{type(exc).__name__}: {str(exc)[:500]}",
                failure=classify_failure(exc),
            )
        result.duration_ms = int((time.monotonic() - started) * 1000)
        result.root = ctx.root
    level = logging.INFO if result.state == "completed" else logging.ERROR
    log.log(
        level,
        "run=%s state=%s outcome=%s application=%s ms=%d%s%s",
        ctx.label(),
        result.state,
        result.outcome or "-",
        application_id,
        result.duration_ms,
        f" failure={result.failure.label()}" if result.failure else "",
        f" error={result.error}" if result.error else "",
    )
    return result
