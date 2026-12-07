# Copyright 2026 Brutor AI Ltd.
# SPDX-License-Identifier: Apache-2.0

"""verify.py's governance scenes: what each one expects, and how it is read back.

    verify.py --consumption     the recommendation consumes the fraud screener's verdict
    verify.py --required-hooks  required runtime hooks: refusal, hooked join   (Enterprise Edition)
    verify.py --acs             the customer's ACS manifests                     (Enterprise Edition)

Every scene is played by `python -m screening_agent.scenes` in the screening agent's
container (one JSON object per line on stdout) and read back from the Control Plane.
Anything outside the agent (an administrator changing an application, the fraud screener
started another way, a policy moved to audit) is done here, and undone in a `finally`.
The helpers take the Control Plane client and the report; nothing here opens a socket of
its own, so the offline tests drive every scene with a fake of each.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
import urllib.request
from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Tuple

import scene_policies
from setup import RUNTIME_HOOKS_PREFIX, find, listing

SCENES_COMMAND_ENV = "GOVERNANCE_SCENES_COMMAND"
DEFAULT_SCENES_COMMAND = "docker exec -i brutor-demo-screening-agent python -m screening_agent.scenes"
UPDATE_COMMAND_ENV = "APPLICATION_UPDATE_COMMAND"
DEFAULT_UPDATE_COMMAND = "docker exec brutor-demo-applications-mcp python -m applications_mcp.update"
DOTNET_COMMAND_ENV = "DOTNET_SCENE_COMMAND"
DEFAULT_DOTNET_COMMAND = "docker compose -f docker-compose.yml --profile dotnet run --rm -T dotnet-letters scene"
FRAUD_COMMAND_ENV = "FRAUD_SCREENER_COMMAND"
STANDIN_URL_ENV = "CLASSIFIER_STANDIN_URL"
DEFAULT_STANDIN_URL = "http://127.0.0.1:3016"
DEFAULT_FRAUD_COMMAND = "./demo.sh fraud"
SCENE_TIMEOUT_SECONDS = 300
#: The verdict lifetime the stale scene starts the screener with, and restores to.
STALE_TTL_SECONDS = 5
DEFAULT_TTL_SECONDS = 600
BACKTEST_TIMEOUT_SECONDS = 180
COVERAGE_TIMEOUT_SECONDS = 150
DEFINITION_KEYS = ("id", "kind", "applies_to", "outcome", "match", "max_age_seconds", "effect", "mode", "message")
RUN_DENIED_PREFIX = "RUN_POLICY_DENIED: "


# --------------------------------------------------------------------------- #
# Processes
# --------------------------------------------------------------------------- #
class Scene:
    """A scene's process: its stdout as lines, an answer to a request, its exit status."""

    def __init__(self, argv: List[str]):
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     text=True)

    def lines(self) -> Iterable[str]:
        assert self.proc.stdout is not None
        yield from self.proc.stdout

    def send(self, line: str) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()

    def wait(self, timeout: float) -> Tuple[int, str]:
        try:
            _, err = self.proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            _, err = self.proc.communicate()
        return self.proc.returncode, err or ""


def command(env_name: str, default: str, environ: Optional[Dict[str, str]] = None) -> List[str]:
    environ = os.environ if environ is None else environ
    return shlex.split(environ.get(env_name) or default)


def play(rep: Any, label: str, argv: List[str], spawn: Callable[[List[str]], Any] = Scene,
         on_await: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
         timeout: float = SCENE_TIMEOUT_SECONDS) -> Optional[Dict[str, Any]]:
    """Run a scene, answer its requests, return its `done` event; None (reported) when
    it printed none."""
    started = time.monotonic()
    proc = spawn(argv)
    done: Optional[Dict[str, Any]] = None
    for line in proc.lines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = event.get("event")
        if kind == "await" and on_await is not None:
            try:
                answer = on_await(event)
            except Exception as exc:  # noqa: BLE001 - the scene is told, and reports it
                answer = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            proc.send(json.dumps(answer))
        elif kind == "done":
            done = event
        elif kind == "error":
            rep.line(label, f"the scene stopped: {event.get('error')}", False)
        if time.monotonic() - started > timeout:
            break
    code, err = proc.wait(max(1.0, timeout - (time.monotonic() - started)))
    if done is None:
        tail = err.strip().splitlines()[-1:] if err else []
        rep.line(label, f"no result from {' '.join(argv[:3])} ... (exit {code})"
                        + (f": {tail[0][:200]}" if tail else ""), False)
    return done


def run_quietly(rep: Any, label: str, argv: List[str], runner: Callable[..., Any] = subprocess.run,
                cwd: Optional[str] = None) -> bool:
    """A command outside the agent (the screener restarted, an application changed)."""
    try:
        result = runner(argv, capture_output=True, text=True, timeout=300, cwd=cwd)
    except (OSError, subprocess.SubprocessError) as exc:
        rep.line(label, f"{' '.join(argv[:3])}: {exc}", False)
        return False
    if result.returncode != 0:
        rep.line(label, f"{' '.join(argv[:3])} exited {result.returncode}: {(result.stderr or result.stdout)[-200:]}",
                 False)
    return result.returncode == 0


# --------------------------------------------------------------------------- #
# The run policy's mode
# --------------------------------------------------------------------------- #
def policy_path(gid: str) -> str:
    return f"/v1/admin/ai-systems/{gid}/run-policies/{scene_policies.CONSUMPTION_POLICY_ID}"


def set_consumption_mode(cp: Any, rep: Any, gid: str, mode: str, sleep: Callable[[float], None] = time.sleep) -> Optional[str]:
    """Move the consuming policy to `mode`; returns the mode it had (None when it does not
    exist, reported). Waits for the gateways to pick the change up."""
    cp.step = "consumption.policy"
    status, stored = cp.get(policy_path(gid), tolerate=(404,))
    if status == 404 or not isinstance(stored, dict):
        rep.line("consumption.policy", f"{scene_policies.CONSUMPTION_POLICY_ID} not found; run setup.py", False)
        return None
    before = stored.get("mode")
    if before != mode:
        body = {k: stored[k] for k in DEFINITION_KEYS if k in stored}
        body["mode"] = mode
        _, resp = cp.put(policy_path(gid), body)
        wait = resp.get("applies_within_seconds", 30) if isinstance(resp, dict) else 30
        sleep(min(float(wait), 60.0) + 1.0)
    return before


@contextmanager
def consumption_mode(cp: Any, rep: Any, gid: str, mode: str,
                     sleep: Callable[[float], None] = time.sleep) -> Iterator[Optional[str]]:
    before = set_consumption_mode(cp, rep, gid, mode, sleep)
    try:
        yield before
    finally:
        if before is not None and before != mode:
            set_consumption_mode(cp, rep, gid, before, sleep)


# --------------------------------------------------------------------------- #
# Consumption
# --------------------------------------------------------------------------- #
# The HTTP status of a run policy's refusal on an MCP route: the gateway
# answers it as a tool result the model reads (a JSON-RPC result with
# `isError: true`, HTTP 200) and logs the step as the 403 it is.
MCP_REFUSAL_STATUS = 200


def denied_ok(scene: Dict[str, Any], reason: str) -> Tuple[bool, str]:
    denied = scene.get("denied") or {}
    text = (f"HTTP {denied.get('status')} (a tool result, isError) {RUN_DENIED_PREFIX.strip()} "
            f"kind={denied.get('kind')} "
            f"missing={denied.get('missing')} reason={denied.get('reason')} header={denied.get('header')}")
    good = (denied.get("status") == MCP_REFUSAL_STATUS and denied.get("kind") == "consumes" and denied.get("missing") == "outcome"
            and denied.get("reason") == reason and bool(denied.get("header")))
    return good, text if denied else "the commit was not refused"


def check_consumption_scenes(cp: Any, rep: Any, done: Dict[str, Any]) -> None:
    scenes = {s.get("name"): s for s in done.get("scenes") or [] if isinstance(s, dict)}
    fresh, stale = scenes.get("fresh") or {}, scenes.get("stale") or {}
    changed, forged = scenes.get("changed") or {}, scenes.get("forged") or {}

    rep.line("consumption.fresh", f"{fresh.get('application_id')} v{fresh.get('version')} screened "
                                  f"({fresh.get('outcome')}), recommendation committed={fresh.get('committed')}",
             fresh.get("committed") is True)
    # The Control Plane knows a run by the root the gateway named, never the agent's own id.
    run = fresh.get("root")
    rep.line("consumption.fresh.root", f"the scene's run root {run or 'was not reported'}", bool(run))
    if run:
        _, resp = cp.get(f"/v1/admin/runs/{run}/policy-decisions", tolerate=(404,))
        rows = listing(resp, "decisions", "policy_decisions") if resp else []
        passed = [r for r in rows if r.get("policy_id") == scene_policies.CONSUMPTION_POLICY_ID
                  and r.get("verdict") == "pass"]
        rep.line("consumption.fresh.decision",
                 f"{len(passed)} pass decision(s), relied on seq {passed[0].get('relied_on_seqs') if passed else '-'}",
                 len(passed) == 1 and bool(passed[0].get("relied_on_seqs")))

    good, text = denied_ok(stale, "expired")
    sentence = str((stale.get("denied") or {}).get("text") or "")
    rep.line("consumption.stale", f"after {stale.get('waited')} s: {text}", good and RUN_DENIED_PREFIX in sentence)
    rep.line("consumption.stale.again", f"screened again, second commit committed="
                                        f"{(stale.get('second') or {}).get('committed')}",
             (stale.get("second") or {}).get("committed") is True)

    good, text = denied_ok(changed, "version_mismatch")
    rep.line("consumption.changed", f"screened v{changed.get('screened_version')}, committed v"
                                    f"{changed.get('committed_version')}: {text}",
             good and changed.get("committed_version") == (changed.get("screened_version") or 0) + 1)
    second = changed.get("second") or {}
    rep.line("consumption.changed.again", f"read v{second.get('version')}, screened again, committed="
                                          f"{second.get('committed')}",
             second.get("committed") is True and second.get("version") == changed.get("committed_version"))

    good, text = denied_ok(forged, "no_outcome")
    rep.line("consumption.forged", f"fraud_verdict clear, no screening, forged outcome headers: {text}",
             good and forged.get("screened") is False)


def consumption(cp: Any, rep: Any, gid: str, *, spawn: Callable[[List[str]], Any] = Scene,
                runner: Callable[..., Any] = subprocess.run, sleep: Callable[[float], None] = time.sleep,
                environ: Optional[Dict[str, str]] = None, fraud_restart: bool = True,
                clock: Callable[[], float] = time.monotonic, here: Optional[str] = None) -> None:
    """The scenes of the consuming run policy, then audit, backtest and propose."""
    scenes_cmd = command(SCENES_COMMAND_ENV, DEFAULT_SCENES_COMMAND, environ)
    fraud_cmd = command(FRAUD_COMMAND_ENV, DEFAULT_FRAUD_COMMAND, environ)
    update_cmd = command(UPDATE_COMMAND_ENV, DEFAULT_UPDATE_COMMAND, environ)

    def administrator(event: Dict[str, Any]) -> Dict[str, Any]:
        app = str(event.get("application_id"))
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        argv = [*update_cmd, app, "--set", f"purpose=Revised by the administrator at {stamp}"]
        result = runner(argv, capture_output=True, text=True, timeout=120)
        try:
            out = json.loads((result.stdout or "").strip().splitlines()[-1])
        except (ValueError, IndexError):
            out = {}
        rep.line("consumption.administrator", f"{app}: applications_update by the administrator, version now {out.get('version')}",
                 result.returncode == 0 and out.get("ok") is True)
        return {"ok": result.returncode == 0 and out.get("ok") is True, **out}

    def restart_fraud(ttl: int) -> bool:
        return run_quietly(rep, "consumption.fraud_screener", [*fraud_cmd, "--ttl", str(ttl)], runner, cwd=here)

    if fraud_restart and not restart_fraud(STALE_TTL_SECONDS):
        return
    try:
        with consumption_mode(cp, rep, gid, "enforce", sleep) as before:
            if before is None:
                return
            rep.line("consumption.mode", f"{scene_policies.CONSUMPTION_POLICY_ID}: {before} -> enforce for the scenes", True)
            done = play(rep, "consumption.scene", [*scenes_cmd, "consumption", "--scenes", "fresh,stale,changed,forged"],
                        spawn, administrator)
            if done is not None:
                check_consumption_scenes(cp, rep, done)
            check_audit_backtest_propose(cp, rep, gid, spawn, scenes_cmd, sleep, clock)
    finally:
        if fraud_restart:
            restart_fraud(DEFAULT_TTL_SECONDS)


def poll(fn: Callable[[], Any], done: Callable[[Any], bool], timeout: float, sleep: Callable[[float], None],
         clock: Callable[[], float], every: float = 2.0) -> Any:
    deadline = clock() + timeout
    while True:
        value = fn()
        if done(value) or clock() >= deadline:
            return value
        sleep(every)


def check_audit_backtest_propose(cp: Any, rep: Any, gid: str, spawn: Callable[[List[str]], Any],
                                 scenes_cmd: List[str], sleep: Callable[[float], None],
                                 clock: Callable[[], float]) -> None:
    base = f"/v1/admin/ai-systems/{gid}/run-policies"
    with consumption_mode(cp, rep, gid, "audit", sleep):
        done = play(rep, "consumption.audit", [*scenes_cmd, "consumption", "--scenes", "stale"], spawn)
        stale = ((done or {}).get("scenes") or [{}])[0]
        rep.line("consumption.audit", f"in audit the stale commit {'succeeded' if stale.get('committed') else 'was refused'}",
                 stale.get("committed") is True and "denied" not in stale)
        run = stale.get("root")
        if not run:
            rep.line("consumption.audit.decision", "the audit scene reported no run root", False)
        else:
            _, resp = cp.get(f"/v1/admin/runs/{run}/policy-decisions", tolerate=(404,))
            rows = listing(resp, "decisions", "policy_decisions") if resp else []
            would = [r for r in rows if r.get("verdict") == "deny" and r.get("mode") == "audit"]
            rep.line("consumption.audit.decision", f"{len(would)} would-refuse decision(s) recorded in audit", len(would) >= 1)

    cp.step = "consumption.backtest"
    _, job = cp.post(f"{base}/{scene_policies.CONSUMPTION_POLICY_ID}/backtest", {"window_days": 7})
    job_id = (job or {}).get("job_id") if isinstance(job, dict) else None
    if not job_id:
        rep.line("consumption.backtest", f"no job started: {job}", False)
    else:
        job = poll(lambda: cp.get(f"{base}/backtest-jobs/{job_id}")[1],
                   lambda j: isinstance(j, dict) and j.get("state") in ("succeeded", "failed", "cancelled"),
                   BACKTEST_TIMEOUT_SECONDS, sleep, clock)
        state = job.get("state") if isinstance(job, dict) else None
        result = (job or {}).get("result") or {}
        would = (result.get("would_refuse") or {}).get("steps", 0)
        by_reason = result.get("by_reason") or {}
        rep.line("consumption.backtest", f"job {job_id} {state}: would refuse {would} step(s), by reason {by_reason}",
                 state == "succeeded" and would >= 1 and by_reason.get("expired", 0) >= 1)
        if state == "succeeded":
            _, page = cp.get(f"{base}/backtest-jobs/{job_id}/samples", params={"limit": 100})
            samples = (page or {}).get("samples") or []
            rep.line("consumption.backtest.samples", f"{len(samples)} refused step(s) listed, total "
                                                     f"{(page or {}).get('total')}",
                     len(samples) >= 1 and (page or {}).get("total") == would)

    cp.step = "consumption.propose"
    status, draft = cp.post(f"{base}/propose", {"metric_key": "tool_call_count", "window_days": 14, "margin": 0.2},
                            tolerate=(422,))
    if status == 422:
        rep.line("consumption.propose", f"{json.dumps(draft, default=str)[:200]} (the baseline needs 50 runs: "
                                        "./demo.sh generate and let the agent run)", False)
        return
    drafts = (draft or {}).get("drafts") or []
    bureau = next((d for d in drafts if d.get("definition", {}).get("kind") == "at_most"
                   and "bureau_get_report" in json.dumps(d.get("definition", {}))), None)
    rep.line("consumption.propose", f"{len(drafts)} draft(s); at_most on bureau_get_report: "
                                    f"{'proposed' if bureau else 'missing'}"
                                    + (f", backtest would refuse {((bureau.get('backtest') or {}).get('would_refuse') or {}).get('steps')}"
                                       if bureau else ""),
             bureau is not None and isinstance(bureau.get("backtest"), dict))


# --------------------------------------------------------------------------- #
# Required hooks
# --------------------------------------------------------------------------- #
def hooks_mode(cp: Any, gid: str) -> Optional[str]:
    cp.step = "required_hooks.settings"
    _, settings = cp.get(f"{RUNTIME_HOOKS_PREFIX}/ai-systems/{gid}", tolerate=(404,))
    return (settings or {}).get("mode") if isinstance(settings, dict) else None


def check_hookless(cp: Any, rep: Any, done: Optional[Dict[str, Any]]) -> None:
    scene = ((done or {}).get("scenes") or [{}])[0]
    call, poll_answer, end = scene.get("model_call") or {}, scene.get("poll_approval") or {}, scene.get("end_run") or {}
    rep.line("required_hooks.hookless", f"model call without hooks: HTTP {call.get('status')} {call.get('code')}, "
                                        f"Brutor-Run-Context: {call.get('run_context')}",
             call.get("status") == 403 and call.get("code") == "RUNTIME_HOOKS_REQUIRED"
             and call.get("run_context") == "not-admitted")
    rep.line("required_hooks.hookless.still_answers", f"poll an approval: HTTP {poll_answer.get('status')}; end the "
                                                       f"run: HTTP {end.get('status')}",
             poll_answer.get("status") in (200, 404) and (end.get("status") or 500) < 400)


def check_join(cp: Any, rep: Any, done: Optional[Dict[str, Any]]) -> None:
    scene = ((done or {}).get("scenes") or [{}])[0]
    rep.line("required_hooks.delegate", f"hooked delegate: delegated={scene.get('delegated')} "
                                        f"({scene.get('outcome') or scene.get('error')})",
             scene.get("delegated") is True)
    run = scene.get("run")
    if not (run and scene.get("delegated")):
        return
    _, resp = cp.get(f"{RUNTIME_HOOKS_PREFIX}/runs/{run}/decisions", tolerate=(404,))
    rows = listing(resp, "decisions")
    startups = [r for r in rows if r.get("point") == "agent_startup"]
    rep.line("required_hooks.delegate.segments", f"run {run}: {len(startups)} agent_startup decision(s) "
                                                 f"(the caller's opening and the delegate's join)",
             len(startups) >= 2)


def check_unhooked(cp: Any, rep: Any, fraud_gid: str, done: Optional[Dict[str, Any]], sleep: Callable[[float], None],
                   clock: Callable[[], float]) -> None:
    scene = ((done or {}).get("scenes") or [{}])[0]
    text = f"{scene.get('error')} {scene.get('body')}"
    rep.line("required_hooks.unhooked", f"the screener without hooks: delegated={scene.get('delegated')}, "
                                        f"DELEGATE_NOT_HOOKED in the failure: {'DELEGATE_NOT_HOOKED' in text}",
             scene.get("delegated") is False and "DELEGATE_NOT_HOOKED" in text)

    def items() -> List[dict]:
        _, resp = cp.get(f"{RUNTIME_HOOKS_PREFIX}/ai-systems/{fraud_gid}/coverage/runs",
                         params={"kind": "delegate_not_hooked", "limit": 5}, tolerate=(404,))
        # A bare list of checked runs: {root_task_id, run_ended_at, mode, gaps: {kind: n}, facts,
        # inbox_item_ids}; `kind` keeps the runs whose gaps name it.
        return [r for r in listing(resp, "runs") if "delegate_not_hooked" in (r.get("gaps") or {})]

    found = poll(items, bool, COVERAGE_TIMEOUT_SECONDS, sleep, clock, every=5.0)
    rep.line("required_hooks.unhooked.coverage", f"{len(found)} delegate_not_hooked coverage finding(s) on the "
                                                 "fraud screener's AI System", bool(found))


def required_hooks(cp: Any, rep: Any, gid: str, fraud_gid: Optional[str], *, spawn: Callable[[List[str]], Any] = Scene,
                   runner: Callable[..., Any] = subprocess.run, sleep: Callable[[float], None] = time.sleep,
                   environ: Optional[Dict[str, str]] = None, clock: Callable[[], float] = time.monotonic,
                   here: Optional[str] = None) -> None:
    scenes_cmd = command(SCENES_COMMAND_ENV, DEFAULT_SCENES_COMMAND, environ)
    fraud_cmd = command(FRAUD_COMMAND_ENV, DEFAULT_FRAUD_COMMAND, environ)
    modes = {"demo system": hooks_mode(cp, gid), "fraud screener": hooks_mode(cp, fraud_gid) if fraud_gid else None}
    rep.line("required_hooks.settings", f"mode: {modes}", all(m == "required" for m in modes.values()))
    if not all(m == "required" for m in modes.values()):
        rep.line("required_hooks.settings", "run `setup.py --require-hooks` (and set RUNTIME_HOOKS_REQUIRED=1 for the "
                                            "screening agent, BRUTOR_DEMO_RUNTIME_HOOKS=1 for both)", None)
        return
    check_hookless(cp, rep, play(rep, "required_hooks.hookless", [*scenes_cmd, "hookless"], spawn))
    check_join(cp, rep, play(rep, "required_hooks.delegate", [*scenes_cmd, "delegate"], spawn))
    try:
        if run_quietly(rep, "required_hooks.fraud_screener", [*fraud_cmd, "--hooks", "0"], runner, cwd=here):
            check_unhooked(cp, rep, fraud_gid or "", play(rep, "required_hooks.unhooked", [*scenes_cmd, "delegate"], spawn),
                           sleep, clock)
    finally:
        run_quietly(rep, "required_hooks.fraud_screener", [*fraud_cmd, "--hooks", "1"], runner, cwd=here)


# --------------------------------------------------------------------------- #
# The customer's ACS manifests
# --------------------------------------------------------------------------- #
def check_attachments(cp: Any, rep: Any, gid: str) -> None:
    cp.step = "acs.attachments"
    _, resp = cp.get(f"{RUNTIME_HOOKS_PREFIX}/ai-systems/{gid}/acs-attachments", tolerate=(404,))
    rows = listing(resp, "attachments")
    for name, _file, scope, position in scene_policies.ACS_ATTACHMENTS:
        row = find(rows, name=name) or {}
        rep.line("acs.attachment", f"{name}: position {row.get('position')} scope {row.get('scope')} mode "
                                   f"{row.get('mode')} enabled {row.get('enabled')}",
                 bool(row) and row.get("position") == position and row.get("scope") == scope
                 and row.get("mode") == "enforce" and row.get("enabled") is True)
        if scope != "hooks":
            # A tool of the AI System the catalog does not name is refused on every call.
            impact = row.get("gateway_impact") if isinstance(row.get("gateway_impact"), dict) else {}
            refused = impact.get("refused_tools") or []
            rep.line("acs.gateway_impact", f"{name}: the catalog names every gateway tool of the AI System"
                     if not refused and impact else
                     f"{name}: the gateway would refuse {impact.get('refused_count', '?')} tool(s): "
                     f"{', '.join(map(str, refused[:10]))}",
                     bool(impact) and not refused and impact.get("refused_count") == 0)


ACS_REASONS = ("decline_letter_missing_reason_code", "letter_promissory_language", "letter_contains_pii")


def check_letters(cp: Any, rep: Any, done: Dict[str, Any], prefix: str, *, gateway: bool = True,
                  decided_by_in_scene: bool = True) -> None:
    """The five letters of the ACS scene and what the Control Plane recorded for them."""
    steps = {s.get("label"): s for s in done.get("steps") or [] if isinstance(s, dict)}

    def refused(label: str, reason: str, by: Optional[str]) -> None:
        s = steps.get(label) or {}
        decided = ((s.get("receipt") or {}).get("decided_by") or {}).get("kind")
        check_by = by is not None and decided_by_in_scene
        rep.line(f"{prefix}.{label}", f"{s.get('path')}: {s.get('decision')} {s.get('reason')}"
                                      + (f" decided by {decided}" if decided_by_in_scene else "")
                                      + f", file {'written' if s.get('file_exists') else 'not written'}",
                 s.get("decision") == "deny" and s.get("reason") == reason and s.get("file_exists") is False
                 and (not check_by or decided == by))

    refused("decline_without_reason", "decline_letter_missing_reason_code", "acs")
    refused("promissory_letter", "letter_promissory_language", "acs")
    refused("outside_letters", "argument_policy_denied", None)
    refused("letter_with_phone_number", "letter_contains_pii", "acs")
    ok_step = steps.get("compliant_letter") or {}
    rep.line(f"{prefix}.compliant_letter", f"{ok_step.get('path')}: {ok_step.get('decision')}, file "
                                           f"{'written' if ok_step.get('file_exists') else 'not written'}",
             ok_step.get("decision") == "allow" and ok_step.get("file_exists") is True)
    if decided_by_in_scene:
        out = steps.get("final_output_with_phone") or {}
        original, delivered = str(out.get("original")), out.get("delivered")
        rep.line(f"{prefix}.output", f"final output: {out.get('decision')}, the phone number "
                                      f"{'delivered' if out.get('phone_delivered') else 'not delivered'}: {str(delivered)[:100]}",
                 out.get("decision") == "transform" and isinstance(delivered, str) and delivered != original
                 and out.get("phone_delivered") is False)
    if gateway:
        call = steps.get("gateway_tool_call") or {}
        rep.line(f"{prefix}.gateway_tool_call", f"HTTP {call.get('status')} {str(call.get('text'))[:140]}",
                 call.get("refused") is True and call.get("status") == 403
                 and "ACS_POLICY_DENIED: " in str(call.get("text")))

    run = done.get("run")
    if run:
        _, resp = cp.get(f"{RUNTIME_HOOKS_PREFIX}/runs/{run}/decisions", tolerate=(404,))
        rows = listing(resp, "decisions")
        refusals = [r for r in rows if r.get("decision") == "deny" and r.get("reason") in ACS_REASONS]
        rep.line(f"{prefix}.decisions", f"{len(rows)} decision(s) on run {run}: {len(refusals)} refused with a "
                                        f"manifest's reason ({', '.join(sorted({str(r.get('reason')) for r in refusals}))})",
                 len(refusals) >= 3)
        transforms = [r for r in rows if r.get("point") == "output" and r.get("decision") == "transform"]
        if decided_by_in_scene:
            rep.line(f"{prefix}.decisions.output", f"{len(transforms)} output decision(s) answered a transform on run {run}",
                     len(transforms) >= 1)
    if decided_by_in_scene:
        # The Control Plane's decision rows carry decision and reason, not who decided or the
        # annotators: those are in the receipt the host holds, which the scene reports.
        pii = steps.get("letter_with_phone_number") or {}
        entries = [e for e in ((pii.get("receipt") or {}).get("acs") or []) if isinstance(e, dict)]
        annotators = [a for e in entries for a in (e.get("annotators") or []) if isinstance(a, dict)]
        rep.line(f"{prefix}.annotators", f"letter_contains_pii receipt names {len(annotators)} annotator(s): "
                                         f"{[a.get('name') for a in annotators]}",
                 any(a.get("name") == scene_policies.PII_ANNOTATOR and a.get("passed") is False for a in annotators))


def standin_requests(environ: Optional[Dict[str, str]] = None) -> Optional[int]:
    """How many connections the demo's stand-in for the customer's classifier endpoint
    (`classifier.lending.example`, which the manifest's `pii` annotator declares) has
    accepted since it started; None when it cannot be asked."""
    environ = os.environ if environ is None else environ
    url = (environ.get(STANDIN_URL_ENV) or DEFAULT_STANDIN_URL).rstrip("/") + "/count"
    try:
        with urllib.request.urlopen(url, timeout=5) as response:  # noqa: S310 - the demo's own stand-in
            return int(json.loads(response.read())["requests"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def acs(cp: Any, rep: Any, gid: str, *, spawn: Callable[[List[str]], Any] = Scene,
        sleep: Callable[[float], None] = time.sleep, environ: Optional[Dict[str, str]] = None,
        standin: Callable[..., Optional[int]] = standin_requests) -> None:
    scenes_cmd = command(SCENES_COMMAND_ENV, DEFAULT_SCENES_COMMAND, environ)
    check_attachments(cp, rep, gid)
    # The recommendation the manifest refuses would also be refused by the consuming run
    # policy: it is audited for this scene, so the refusal read is the manifest's.
    with consumption_mode(cp, rep, gid, "audit", sleep):
        done = play(rep, "acs.scene", [*scenes_cmd, "acs"], spawn)
    if done is not None:
        check_letters(cp, rep, done, "acs")
        # The manifest declares an endpoint for its `pii` annotator; Brutor serves the annotator
        # from its guardrails and never calls it: the stand-in listening there saw nothing.
        seen = standin(environ)
        rep.line("acs.classifier_standin", "the stand-in classifier endpoint could not be asked "
                 "(is it running? ./demo.sh up)" if seen is None else f"the stand-in classifier endpoint "
                 f"received {seen} connection(s) since it started", seen == 0)


def acs_dotnet(cp: Any, rep: Any, gid: str, *, spawn: Callable[[List[str]], Any] = Scene,
               environ: Optional[Dict[str, str]] = None) -> None:
    """The same letters from the .NET agent: a run of its own, judged by the same manifests. What
    decided each one is read from the Control Plane's decisions, not from the agent's report."""
    argv = command(DOTNET_COMMAND_ENV, DEFAULT_DOTNET_COMMAND, environ)
    check_attachments(cp, rep, gid)
    done = play(rep, "acs_dotnet.scene", argv, spawn)
    if done is not None:
        rep.line("acs_dotnet.language", f"the scene ran as {done.get('language')}", done.get("language") == "dotnet")
        check_letters(cp, rep, done, "acs_dotnet", gateway=False, decided_by_in_scene=False)
