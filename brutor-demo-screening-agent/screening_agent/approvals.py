"""Pending approval store and resolution (DESIGN.md section 4, human oversight).

When applications_set_recommendation comes back HTTP 202 approval_required,
the record node stores {application_id, approval_id, tool_args, run_id,
run_handle, run_handle_received_at} here: the hold is bound to the run it was
raised in, and the store keeps that run's latest handle. On every tick
resolve_pending() polls each entry:

    approved  -> the held run is RE-JOINED: one step apply_approved_decision,
                 the identical tool call with X-Approval-Token, Run-End
                 completed / Outcome-Id
                 application_processed.underwriter_decision_applied. The call
                 echoes the held run's handle while it is fresh (it opens for
                 24 hours after it was issued); past that it sends no run
                 header and the approval token, bound to the held run, joins
                 it. A token presented in another run is refused.
    rejected  -> applications_hand_off in its own short run (Run-End
                 completed / Outcome-Id application_processed.sent_to_manual_review):
                 the application leaves the pending set as
                 needs_manual_review; entry dropped (a hand-off that fails
                 falls back to a note, Outcome-Id ...underwriter_hold_closed)
    expired   -> the hold is RE-RAISED: the identical tool call is re-issued
                 (no token) in run bds-<application_id>-rehold-<ulid>, step
                 reraise_approval, closed Run-End completed / Outcome-Id
                 application_processed.underwriter_hold_renewed; the gateway
                 answers 202 with a new approval id, bound to that run, which
                 replaces the old one with its run. The application is never
                 re-screened while it is held, so the Tool Approvals queue
                 always holds the current decision until a human acts.
    pending   -> kept for the next tick

Every short run of its own (notes, hand-offs, re-raised holds) is opened with
POST /v1/runs: its one call is a protected action once the data scope is
enforced, so it carries the run handle from the start.

The run handle is kept in the store's file (created 0600 in DATA_DIR) only so
the approved retry can echo it; it is never logged.

An approved decision that cannot be applied is retried on later ticks; only
application-class failures (failures.py) count toward MAX_APPLY_ATTEMPTS, so a
gateway outage never drops a human's approval.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

from .config import Settings
from .failures import classify_failure
from .gateway import ApprovalRequired, Gateway, GatewayError, HeldRun, ToolError, new_ulid, raise_for_version_conflict
from .outcomes import SENT_TO_MANUAL_REVIEW, UNDERWRITER_DECISION_APPLIED, UNDERWRITER_HOLD_CLOSED, UNDERWRITER_HOLD_RENEWED

log = logging.getLogger("screening_agent.approvals")

PENDING_FILE = "pending_approvals.json"
MAX_APPLY_ATTEMPTS = 3
HAND_OFF_TOOL = "applications_hand_off"
# Tool answers that mean "this application is no longer pending anyway".
HAND_OFF_SETTLED_ERRORS = frozenset({"already_screened", "not_found"})


def _atomic_write(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class PendingApprovals:
    """JSON-file backed list of approvals waiting on a human."""

    def __init__(self, data_dir: Path | str):
        self.path = Path(data_dir) / PENDING_FILE

    def load(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            log.error("pending approvals file %s unreadable (%s); starting empty", self.path, exc)
            return []
        return data if isinstance(data, list) else []

    def save(self, entries: list[dict[str, Any]]) -> None:
        _atomic_write(self.path, entries)

    def add(self, application_id: str, approval_id: str, tool_args: dict[str, Any], run: HeldRun) -> dict[str, Any]:
        """One hold per application: a new hold replaces any earlier entry for
        the same application id (the earlier approval expires on its own).
        `run` is the run the hold was raised in."""
        entries = [e for e in self.load() if e.get("approval_id") != approval_id and e.get("application_id") != application_id]
        entry = {
            "application_id": application_id,
            "approval_id": approval_id,
            "tool_args": tool_args,
            **run_fields(run),
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "apply_attempts": 0,
            "reraise_count": 0,
        }
        entries.append(entry)
        self.save(entries)
        return entry

    def remove(self, approval_id: str) -> None:
        entries = [e for e in self.load() if e.get("approval_id") != approval_id]
        self.save(entries)

    def update(self, entry: dict[str, Any]) -> None:
        entries = [e for e in self.load() if e.get("approval_id") != entry.get("approval_id")]
        entries.append(entry)
        self.save(entries)

    def all(self) -> list[dict[str, Any]]:
        return self.load()

    def count(self) -> int:
        return len(self.load())

    def application_ids(self) -> set[str]:
        return {str(e.get("application_id")) for e in self.load()}


def run_fields(run: HeldRun) -> dict[str, Any]:
    """The run of a hold, as a store entry keeps it."""
    return {"run_id": run.run_id, "run_handle": run.handle, "run_handle_received_at": run.handle_received_at}


def held_run(entry: dict[str, Any]) -> HeldRun:
    """The run a stored hold was raised in."""
    at = entry.get("run_handle_received_at")
    handle = entry.get("run_handle")
    return HeldRun(
        str(entry.get("run_id") or f"bds-{entry.get('application_id')}-held"),
        handle if isinstance(handle, str) else None,
        float(at) if isinstance(at, (int, float)) else None,
    )


def note_run(
    gw: Gateway,
    settings: Settings,
    application_id: str,
    note: str,
    *,
    suffix: str,
    step_id: str,
    step_name: str,
    outcome_id: str = UNDERWRITER_HOLD_CLOSED,
) -> str:
    """Add a note to an application inside its own short run that is closed
    on the same call with `outcome_id`. Returns the run id."""
    run_id = f"bds-{application_id}-{suffix}-{new_ulid()}"
    with gw.run(run_id, scope={"application": application_id}):
        gw.open_run()
        gw.mcp_call(
            settings.applications_mcp_server_id,
            "applications_add_note",
            {"application_id": application_id, "note": note},
            step_id=step_id,
            step_name=step_name,
            run_end="completed",
            outcome_id=outcome_id,
        )
    log.info("run=%s state=completed outcome=%s application=%s note=%s", run_id, outcome_id, application_id, note[:80])
    return run_id


def hand_off_run(
    gw: Gateway,
    settings: Settings,
    application_id: str,
    reason: str,
    *,
    suffix: str,
    step_id: str,
    step_name: str,
) -> str:
    """Hand an application off to manual underwriting: applications_hand_off
    moves it to the terminal status `needs_manual_review` (so it leaves the
    pending set) and records the reason as a note, in its own short run closed
    on that call (Outcome-Id application_processed.sent_to_manual_review).
    Returns the run id; raises when the application could not be handed off."""
    run_id = f"bds-{application_id}-{suffix}-{new_ulid()}"
    with gw.run(run_id, scope={"application": application_id}):
        gw.open_run()
        out = gw.mcp_call(
            settings.applications_mcp_server_id,
            HAND_OFF_TOOL,
            {"application_id": application_id, "reason": reason},
            step_id=step_id,
            step_name=step_name,
            run_end="completed",
            outcome_id=SENT_TO_MANUAL_REVIEW,
        )
    if isinstance(out, dict) and out.get("ok") is False and out.get("error") not in HAND_OFF_SETTLED_ERRORS:
        raise ToolError(f"{HAND_OFF_TOOL}: {out.get('error')}", body=out)
    log.info("run=%s state=completed outcome=%s application=%s status=needs_manual_review", run_id, SENT_TO_MANUAL_REVIEW, application_id)
    return run_id


def apply_approved(gw: Gateway, settings: Settings, entry: dict[str, Any], token: str) -> str:
    """Re-issue the identical applications_set_recommendation with the token,
    as a step of the held run (the approval is bound to it). Returns the run
    id. Raises on failure; a re-hold raises ApprovalRequired with `run` set to
    the held run as it now stands."""
    application_id = str(entry["application_id"])
    held = held_run(entry)
    with gw.run(held.run_id, scope={"application": application_id}, resume=held) as ctx:
        try:
            result = gw.mcp_call(
                settings.applications_mcp_server_id,
                "applications_set_recommendation",
                dict(entry["tool_args"]),
                step_id="apply_approved_decision",
                step_name="Apply underwriter-approved decision",
                run_end="completed",
                outcome_id=UNDERWRITER_DECISION_APPLIED,
                approval_token=token,
            )
            raise_for_version_conflict(result, "applications_set_recommendation")
        except ApprovalRequired as again:
            again.run = ctx.held()
            raise
        except Exception:
            gw.end_run("errored")
            raise
    log.info("run=%s state=completed outcome=%s application=%s approval=%s (the held run, %s)",
             ctx.label(), UNDERWRITER_DECISION_APPLIED, application_id, entry["approval_id"],
             "its handle echoed" if held.fresh_handle() else "joined by the approval token")
    return held.run_id


def reraise_hold(gw: Gateway, settings: Settings, entry: dict[str, Any]) -> ApprovalRequired | None:
    """Re-issue the identical applications_set_recommendation call (no token)
    in a run of its own so the gateway opens a fresh approval. Returns the
    new hold (its `run` the re-hold run), or None when the call went through
    without a hold (the policy changed): the caller then treats the decision
    as applied. Raises on other errors."""
    application_id = str(entry["application_id"])
    run_id = f"bds-{application_id}-rehold-{new_ulid()}"
    with gw.run(run_id, scope={"application": application_id}) as ctx:
        try:
            gw.open_run()
            gw.mcp_call(
                settings.applications_mcp_server_id,
                "applications_set_recommendation",
                dict(entry["tool_args"]),
                step_id="reraise_approval",
                step_name="Re-raise underwriter approval",
                run_end="completed",
                outcome_id=UNDERWRITER_HOLD_RENEWED,
            )
        except ApprovalRequired as held:
            held.run = ctx.held()
            log.info("run=%s state=completed outcome=%s application=%s approval=%s (re-raised from %s)", ctx.label(), UNDERWRITER_HOLD_RENEWED, application_id, held.approval_id, entry.get("approval_id"))
            return held
        except Exception:
            gw.end_run("errored")
            raise
    # No 202: the call was recorded outright, and the run closed on the header
    # as underwriter_hold_renewed because a hold was expected.
    log.warning("run=%s re-raise for application=%s was recorded without a hold; treating as applied", ctx.label(), application_id)
    return None


def resolve_pending(
    gw: Gateway,
    settings: Settings,
    store: PendingApprovals,
    *,
    on_event: Callable[[str, dict[str, Any]], None] | None = None,
) -> dict[str, int]:
    """Poll every pending approval and act on the answer. Never raises for a
    single entry; counts what happened."""
    counts = {"approved": 0, "rejected": 0, "reraised": 0, "applied_without_hold": 0, "handed_off": 0, "pending": 0, "errored": 0}
    for entry in store.all():
        approval_id = str(entry.get("approval_id"))
        application_id = str(entry.get("application_id"))
        try:
            poll = gw.poll_approval(approval_id)
        except GatewayError as exc:
            log.warning("approval=%s poll failed: %s", approval_id, exc)
            counts["errored"] += 1
            continue
        # The gateway's poll contract: `decision` is what a person decided
        # (pending | approved | rejected | expired | unknown); `status` is the
        # row state, where `consumed` also means approved (token redeemed).
        # Branch on `decision`, never on `status`.
        status = str(poll.get("status", "")).lower()
        decision = str(poll.get("decision", "")).lower()
        if decision == "pending":
            counts["pending"] += 1
            continue
        if decision == "approved":
            token = poll.get("approval_token")
            if not token and status == "consumed":
                # Approved and the token already redeemed, but this agent never
                # recorded the answer. The hold was decided: never open another.
                # Hand the application to a person to confirm what was applied.
                try:
                    _safe_hand_off(
                        gw,
                        settings,
                        application_id,
                        f"Underwriter approved the hold (approval id {approval_id}) and its token was already "
                        f"redeemed, but the outcome was not recorded here; handed off to manual underwriting to confirm.",
                        suffix="approval",
                    )
                finally:
                    store.remove(approval_id)
                counts["handed_off"] += 1
                if on_event:
                    on_event("consumed", {"application_id": application_id, "approval_id": approval_id})
                continue
            if not token:
                log.warning("approval=%s approved but no token returned yet; retrying next tick", approval_id)
                counts["pending"] += 1
                continue
            try:
                run_id = apply_approved(gw, settings, entry, str(token))
            except ApprovalRequired as exc:
                # The token was not honoured; a fresh hold was opened in the
                # held run. Track it instead.
                log.warning("approval=%s re-held as %s", approval_id, exc.approval_id)
                _replace_approval(store, entry, exc)
                counts["pending"] += 1
                continue
            except Exception as exc:
                failure = classify_failure(exc)
                if failure.is_system:
                    log.warning("approval=%s apply failed on a system condition (%s); keeping it for the next tick, not counted: %s", approval_id, failure.label(), exc)
                    counts["errored"] += 1
                    continue
                entry["apply_attempts"] = int(entry.get("apply_attempts", 0)) + 1
                if entry["apply_attempts"] >= MAX_APPLY_ATTEMPTS:
                    log.error("approval=%s apply failed %d times, dropping: %s", approval_id, entry["apply_attempts"], exc)
                    store.remove(approval_id)
                    _safe_note(gw, settings, application_id, f"Approved decision could not be recorded after {entry['apply_attempts']} attempts (approval id {approval_id}): {exc}", suffix="approval")
                else:
                    log.error("approval=%s apply failed (attempt %d): %s", approval_id, entry["apply_attempts"], exc)
                    store.update(entry)
                counts["errored"] += 1
                continue
            store.remove(approval_id)
            counts["approved"] += 1
            if on_event:
                on_event("approved", {"application_id": application_id, "approval_id": approval_id, "run_id": run_id})
            continue
        if decision == "rejected":
            try:
                _safe_hand_off(
                    gw,
                    settings,
                    application_id,
                    f"Underwriter rejected the automated recommendation "
                    f"'{entry.get('tool_args', {}).get('recommendation')}' (approval id {approval_id}); "
                    f"handed off to manual underwriting.",
                    suffix="approval",
                )
            finally:
                store.remove(approval_id)
            counts["rejected"] += 1
            if on_event:
                on_event("rejected", {"application_id": application_id, "approval_id": approval_id})
            continue
        if decision not in ("expired", "not_found"):
            # Any value the contract does not list fails closed: change nothing
            # and never open a hold for a decision this agent cannot read.
            log.error("approval=%s unrecognised poll answer (decision=%r status=%r); leaving it untouched", approval_id, decision, status)
            counts["errored"] += 1
            continue
        # expired (or gone, the gateway answers 404): the human never decided.
        # Keep the application held by re-raising the identical call, never
        # re-screen it.
        reraise_count = int(entry.get("reraise_count", 0))
        if settings.reraise_max and reraise_count >= settings.reraise_max:
            log.warning("approval=%s expired %d times (RERAISE_MAX=%d); handing off application=%s", approval_id, reraise_count, settings.reraise_max, application_id)
            try:
                _safe_hand_off(
                    gw,
                    settings,
                    application_id,
                    f"Underwriter hold expired {reraise_count + 1} times without a decision (last approval id {approval_id}); "
                    f"recommendation '{entry.get('tool_args', {}).get('recommendation')}' was not recorded; handed off to manual underwriting.",
                    suffix="approval",
                )
            finally:
                store.remove(approval_id)
            counts["handed_off"] += 1
            if on_event:
                on_event("expired", {"application_id": application_id, "approval_id": approval_id})
            continue
        try:
            rehold = reraise_hold(gw, settings, entry)
        except Exception as exc:
            log.error("approval=%s expired (%s) and re-raise failed; will retry next tick: %s", approval_id, status, exc)
            counts["errored"] += 1
            continue
        if rehold is None:
            store.remove(approval_id)
            counts["applied_without_hold"] += 1
            if on_event:
                on_event("approved", {"application_id": application_id, "approval_id": approval_id, "run_id": None})
            continue
        _replace_approval(store, entry, rehold, reraised=True)
        counts["reraised"] += 1
        if on_event:
            on_event("reraised", {"application_id": application_id, "approval_id": rehold.approval_id, "previous_approval_id": approval_id})
    return counts


def _replace_approval(store: PendingApprovals, entry: dict[str, Any], held: ApprovalRequired, *, reraised: bool = False) -> None:
    """Swap the approval on a stored entry for the new hold, keeping the
    identical tool args. The new hold is bound to the run it was raised in
    (`held.run`), which the entry now names."""
    old_id = str(entry.get("approval_id"))
    updated = dict(entry)
    updated["approval_id"] = held.approval_id
    if held.run is not None:
        updated.update(run_fields(held.run))
    updated["previous_approval_id"] = old_id
    updated["reraised_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    if reraised:
        updated["reraise_count"] = int(entry.get("reraise_count", 0)) + 1
    store.remove(old_id)
    store.update(updated)


def _safe_note(gw: Gateway, settings: Settings, application_id: str, note: str, *, suffix: str) -> None:
    try:
        note_run(
            gw,
            settings,
            application_id,
            note,
            suffix=suffix,
            step_id="approval_closed",
            step_name="Approval hold closed",
            outcome_id=UNDERWRITER_HOLD_CLOSED,
        )
    except Exception as exc:  # the note is best effort; the entry is dropped either way
        log.error("application=%s could not add note: %s", application_id, exc)


def _safe_hand_off(gw: Gateway, settings: Settings, application_id: str, reason: str, *, suffix: str) -> None:
    """Hand off after an underwriter closed the hold; fall back to a plain note
    (the pre-hand-off behaviour) when the hand-off itself fails."""
    try:
        hand_off_run(
            gw,
            settings,
            application_id,
            reason,
            suffix=suffix,
            step_id="approval_closed",
            step_name="Approval hold closed",
        )
    except Exception as exc:
        log.error("application=%s could not be handed off (%s); adding a note instead", application_id, exc)
        _safe_note(gw, settings, application_id, reason, suffix=suffix)
