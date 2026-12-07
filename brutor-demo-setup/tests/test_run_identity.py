"""verify.py's run-identity scene (DESIGN.md section 5.12): the Demo System's
run continuity, the probes in the agents' containers (the screening agent's
run across a token refresh; the fraud screener with that run's handle on its
standard input; a protected action without a handle), and the run read back
from the Control Plane. The handle passes from one probe to the other through
a pipe only: never an argument, never printed, never in the payloads."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
import setup
import verify
from test_release_identity import FakeCP

HANDLE = "brr_v1.k1.SGFuZGxlT2ZUaGVTY3JlZW5pbmdBZ2VudA"
ROOT = "01JDQ7Z3K9M2N4P6R8T0V2X4YB"
CONT_PATH = "/v1/admin/ai-systems/rg-demo/run-continuity"
RUN_PATH = f"/v1/admin/runs/{ROOT}"


class _Rep:
    def __init__(self):
        self.lines, self.payloads = [], {}

    def line(self, label, text, good=None):
        self.lines.append((label, text, good))

    def detail(self, text):
        pass

    def bad(self):
        return [(label, text) for label, text, good in self.lines if good is False]

    def good(self, label):
        return [g for lbl, _, g in self.lines if lbl == label]


def _check(name, met=True):
    return {"name": name, "expected": "x", "met": met, "observed": "seen", "run_id": None}


SCREENING_CHECKS = ["run_opened", "first_step", "token_refreshed", "same_run_after_refresh", "run_ended",
                    "protected_without_handle", "ungranted_system_tool"]
STOLEN_CHECKS = ["stolen_handle_on_a_call", "stolen_handle_on_the_run"]


def _screening(met=True, handle=HANDLE, root=ROOT):
    doc = {"probe": "screening_agent.run_identity", "met": met, "root": root,
           "checks": [_check(n, met) for n in SCREENING_CHECKS]}
    if handle:
        doc["handle"] = handle
    return json.dumps(doc)


def _stolen(met=True):
    return json.dumps({"probe": "fraud_screener.run_identity", "met": met, "checks": [_check(n, met) for n in STOLEN_CHECKS]})


def _runner(answers, seen):
    def run(cmd, data=None):
        seen.append((cmd, data))
        module = cmd[cmd.index("-m") + 1]
        return SimpleNamespace(returncode=0, stdout=answers[module], stderr="")

    return run


def _continuity(stored="required_for_protected", effective="required_for_protected", protected=("applications_get",)):
    return {"ai_system_id": "rg-demo", "run_continuity": stored, "effective": effective,
            "effective_source": {"kind": "setting", "group_id": "rg-demo"},
            "protected_actions": [{"action": a, "source": "data_scope"} for a in protected]}


def _run_detail(**overrides):
    detail = {"id": "run-1", "root_task_id": ROOT, "terminal_state": "cancelled", "credential_mixed": False,
              "credential_refs": [f"workload:{setup.SCREENING_SPIFFE_ID}"],
              "continuity": {"handle": 2, "chain": 0, "asserted": 0, "minted": 0}}
    detail.update(overrides)
    return detail


def _cp(detail=None, continuity=None):
    return FakeCP({("GET", CONT_PATH): continuity if continuity is not None else _continuity(),
                   ("GET", RUN_PATH): detail if detail is not None else _run_detail()})


def _verify(cp=None, answers=None, probes=True, sleep=None, wait=0.0):
    seen, rep = [], _Rep()
    answers = answers or {"screening_agent.run_probe": _screening(), "fraud_screener.run_probe": _stolen()}
    verify.check_run_identity(cp or _cp(), rep, "rg-demo", probes=probes, runner=_runner(answers, seen),
                              wait_seconds=wait, sleep=sleep or (lambda s: None))
    return rep, seen


def test_the_scene_passes_when_the_gateway_and_the_records_agree():
    rep, seen = _verify()
    assert rep.bad() == []
    labels = [label for label, _, _ in rep.lines]
    for want in ["run_continuity", "run_identity.run"] + [f"probe.run_identity.{n}" for n in SCREENING_CHECKS] \
            + [f"probe.stolen_handle.{n}" for n in STOLEN_CHECKS]:
        assert want in labels, want
    (screening, no_input), (fraud, piped) = seen
    assert screening[screening.index("exec"):] == ["exec", "-T", "screening-agent", "python", "-m",
                                                   "screening_agent.run_probe", "--json", "--emit-handle"]
    assert ["--profile", "agent"] == screening[screening.index("--profile"):screening.index("--profile") + 2]
    assert no_input is None
    # the fraud screener gets the handle on its standard input, never as an argument
    assert fraud[fraud.index("exec"):] == ["exec", "-T", "fraud-screener-agent", "python", "-m",
                                           "fraud_screener.run_probe", "--json"]
    assert piped == HANDLE + "\n" and HANDLE not in " ".join(fraud)


def test_the_handle_is_never_reported_nor_kept_in_the_payloads():
    rep, _ = _verify()
    assert HANDLE not in json.dumps(rep.payloads) and HANDLE not in json.dumps(rep.lines)
    assert rep.payloads["probe.run_identity"]["root"] == ROOT


@pytest.mark.parametrize("overrides, why", [
    ({"continuity": {"handle": 1, "chain": 0, "asserted": 0, "minted": 0}}, "handle"),  # a step joined another run
    ({"continuity": {"handle": 1, "chain": 0, "asserted": 1, "minted": 0}}, "asserted"),
    ({"credential_mixed": True}, "credential_mixed=True"),  # the refresh split the principal
    ({"credential_mixed": None}, "credential_mixed=None"),
    ({"terminal_state": "abandoned"}, "state=abandoned"),
    ({"continuity": None}, "handle"),
])
def test_a_run_that_is_not_one_run_of_one_principal_fails(overrides, why):
    rep, _ = _verify(_cp(_run_detail(**overrides)))
    [(label, text)] = rep.bad()
    assert label == "run_identity.run" and why in text


def test_a_run_not_yet_finalized_is_waited_for():
    answers = iter([None, None, _run_detail()])
    cp = FakeCP({("GET", CONT_PATH): _continuity(), ("GET", RUN_PATH): lambda body: next(answers)})
    naps = []
    rep, _ = _verify(cp, sleep=naps.append, wait=60.0)
    assert rep.bad() == [] and len(naps) == 2


def test_a_probe_check_that_failed_fails_verify():
    rep, _ = _verify(answers={"screening_agent.run_probe": _screening(),
                              "fraud_screener.run_probe": _stolen(met=False)})
    assert {label for label, _ in rep.bad()} == {f"probe.stolen_handle.{n}" for n in STOLEN_CHECKS}


def test_no_handle_from_the_screening_probe_means_no_stolen_handle_scene():
    rep, seen = _verify(answers={"screening_agent.run_probe": _screening(handle=None, met=False)})
    assert len(seen) == 1
    assert ("probe.stolen_handle", "not run: the screening agent's run holds no handle to present") in rep.bad()


def test_no_run_opened_is_not_judged_as_a_run():
    rep, _ = _verify(answers={"screening_agent.run_probe": _screening(root=None, handle=None, met=False)})
    assert ("run_identity.run", "not judged: the probe opened no run") in rep.bad()


@pytest.mark.parametrize("continuity, ok", [
    (_continuity(), True),
    (_continuity(stored="optional", effective="required_for_protected"), False),  # not what setup declares
    (_continuity(effective="optional"), False),
    (_continuity(protected=()), False),  # the data scope is not enforced: nothing is protected
])
def test_the_run_continuity_line(continuity, ok):
    rep, _ = _verify(_cp(continuity=continuity), probes=False)
    assert rep.good("run_continuity") == [ok]


def test_without_probes_nothing_runs_and_nothing_fails():
    rep, seen = _verify(probes=False)
    assert seen == [] and rep.bad() == []
    assert rep.good("run_identity") == [None]


def test_verify_runs_the_scene_unless_told_not_to():
    import inspect

    main = inspect.getsource(verify.main)
    assert "check_run_identity(cp, rep, gid, probes=not (args.brief or args.no_probes))" in main
