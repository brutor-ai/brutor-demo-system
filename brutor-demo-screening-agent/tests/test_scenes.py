"""The consumption scenes (screening_agent.scenes), against a fake gateway that decides
like the run policy does: a commit is refused unless this run screened this version of
the application, not longer ago than the verdict lives. The scenes' expectations are
what verify.py --consumption checks against a real stack."""

import io
import json

import pytest

from screening_agent import scenes
from screening_agent.gateway import GatewayError
from tests.test_run_policy import denial

TTL = 5.0


class Clock:
    """A clock the scenes' sleep advances, so a six second wait costs nothing."""

    def __init__(self):
        self.now = 0.0

    def sleep(self, seconds):
        self.now += seconds


class ConsumingPolicy:
    """recommend-on-fresh-screening on the fake gateway: a commit is refused unless this run
    screened this version of the application, not longer ago than the verdict lives."""

    def __init__(self, fake, clock, mode="enforce"):
        self.fake, self.clock, self.mode = fake, clock, mode
        self.screenings = {}   # run id -> (application_version, time) of its last screening
        self.decisions = []    # (application id, "pass" | reason, mode)
        original = fake._a2a

        def screened(body):
            payload = json.loads(body["message"]["parts"][0]["text"])
            self.last = (payload.get("application_version"), self.clock.now)
            return original(body)

        fake._a2a = screened
        self.last = None
        fake.intercept = self

    def __call__(self, tool, args, call):
        if tool != "applications_set_recommendation":
            return None
        reason = self.reason(args, call)
        self.decisions.append((args["application_id"], reason or "pass", self.mode))
        return denial(reason) if reason and self.mode == "enforce" else None

    def reason(self, args, call):
        mine = [c for c in self.fake.calls if c.kind == "a2a" and c.root == call.root]
        if not mine:
            return "no_outcome"
        version, at = self.screenings[call.root]
        if args.get("application_version") != version:
            return "version_mismatch"
        return "expired" if self.clock.now - at > TTL else None


@pytest.fixture
def world(settings, fake, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(scenes.time, "sleep", clock.sleep)
    for n in (2, 3, 4):
        fake.add_application(f"APP-20260923-00{n}", f"2026-09-23T08:0{n}:00Z")
    for record in [fake.application, *fake.applications.values()]:
        record["version"] = 1
    policy = ConsumingPolicy(fake, clock)
    # the policy remembers which screening each run holds
    original = fake._a2a

    def remember(body):
        response = original(body)
        run = fake.calls[-1].root
        policy.screenings[run] = policy.last
        return response

    fake._a2a = remember
    return fake.gateway(settings), clock, policy


def administrator_answers(monkeypatch, fake):
    """Make every `await` the scene emits be answered by an administrator who bumps the version."""
    requests = []

    def emit(event):
        if event.get("event") == "await":
            requests.append(dict(event))

    class Stdin:
        def readline(self):
            target = requests[-1]["application_id"]
            for record in [fake.application, *fake.applications.values()]:
                if record["application_id"] == target:
                    record["version"] += 1
            return '{"ok": true}\n'

    monkeypatch.setattr(scenes, "emit", emit)
    return requests, Stdin()


def play(world, settings, names, stdin=None):
    gw, clock, policy = world
    done = scenes.run_consumption(gw, settings, names, stale_wait=6.0, stdin=stdin)
    return {s["name"]: s for s in done["scenes"]}, policy


def test_a_fresh_screening_passes(world, settings, capsys):
    out, policy = play(world, settings, ["fresh"])
    fresh = out["fresh"]
    assert fresh["committed"] is True and fresh["outcome"] == "screening_completed.clear" and fresh["version"] == 1
    assert policy.decisions[-1][1] == "pass"


def test_a_stale_verdict_is_refused_then_the_agent_screens_again(world, settings, capsys):
    out, policy = play(world, settings, ["stale"])
    stale = out["stale"]
    denied = stale["denied"]
    assert stale["committed"] is False and stale["waited"] == 6.0
    # on MCP the refusal is a tool result: HTTP 200, isError
    assert (denied["status"], denied["kind"], denied["missing"], denied["reason"]) == (200, "consumes", "outcome", "expired")
    assert denied["text"].startswith("RUN_POLICY_DENIED: Screen the application again")
    assert denied["header"] == "recommend-on-fresh-screening"
    assert denied["sentence"].startswith("Screen the application again")
    assert stale["second"]["committed"] is True
    assert [d[1] for d in policy.decisions] == ["expired", "pass"]


def test_an_application_changed_during_screening_is_refused_on_version(world, settings, capsys, fake, monkeypatch):
    requests, stdin = administrator_answers(monkeypatch, fake)
    out, policy = play(world, settings, ["changed"], stdin)
    scene = out["changed"]
    assert requests == [{"event": "await", "what": "application_update",
                         "application_id": scene["application_id"], "version": 1}]
    assert scene["screened_version"] == 1 and scene["committed_version"] == 2
    assert scene["denied"]["reason"] == "version_mismatch"
    assert scene["second"]["committed"] is True and scene["second"]["version"] == 2


def test_a_forged_verdict_without_a_screening_is_refused(world, settings, capsys, fake):
    out, policy = play(world, settings, ["forged"])
    forged = out["forged"]
    assert forged["committed"] is False and forged["screened"] is False and forged["denied"]["reason"] == "no_outcome"
    commit = [c for c in fake.calls if c.tool == "applications_set_recommendation"][-1]
    assert commit.headers["x-brutor-outcome-id"] == "application_processed.loan_referred"
    assert not [c for c in fake.calls if c.kind == "a2a"], "nothing was screened"


def test_the_forged_headers_claim_a_clear_screening_of_this_version():
    headers = scenes.forged_headers({"application_id": "APP-1", "version": 3})
    assert "X-Brutor-Outcome-Id" not in headers, "that header is the agent's own run outcome"
    assert headers["X-Brutor-Outcome-Basis"].startswith("record=application:APP-1@3; as_of=")
    assert "ruleset=fc-rules@" in headers["X-Brutor-Outcome-Basis"]


def test_the_forged_headers_reach_the_gateway(world, settings, capsys, fake):
    play(world, settings, ["forged"])
    commit = [c for c in fake.calls if c.tool == "applications_set_recommendation"][-1]
    assert commit.headers["x-brutor-outcome-basis"].startswith("record=application:")
    assert commit.headers["x-brutor-outcome-conformance"] == "declared"


def test_in_audit_the_stale_commit_goes_through(world, settings, capsys):
    gw, clock, policy = world
    policy.mode = "audit"
    out, _ = play(world, settings, ["stale"])
    assert out["stale"]["committed"] is True and "denied" not in out["stale"]
    assert policy.decisions == [(out["stale"]["application_id"], "expired", "audit")]


def test_all_four_scenes_use_four_applications(world, settings, capsys, fake, monkeypatch):
    requests, stdin = administrator_answers(monkeypatch, fake)
    out, _ = play(world, settings, list(scenes.SCENES), stdin)
    assert [out[n]["application_id"] for n in scenes.SCENES] == [
        "APP-20260923-001", "APP-20260923-002", "APP-20260923-003", "APP-20260923-004"]
    assert [out[n]["committed"] for n in scenes.SCENES] == [True, False, False, False]
    assert all(out[n]["second"]["committed"] for n in ("stale", "changed"))


def test_too_few_pending_applications_say_how_to_get_more(settings, fake, capsys):
    with pytest.raises(scenes.SceneError, match="demo.sh generate"):
        scenes.run_consumption(fake.gateway(settings), settings, ["fresh", "stale"])


def test_large_applications_are_not_used(settings, fake, capsys):
    fake.application["requested_amount_eur"] = 60000
    with pytest.raises(scenes.SceneError, match="at most 25000"):
        scenes.run_consumption(fake.gateway(settings), settings, ["fresh"])


def test_a_scene_that_cannot_ask_for_the_update_says_so(world, settings, capsys):
    gw, clock, policy = world
    with pytest.raises(scenes.SceneError, match="nothing answered"):
        scenes.run_consumption(gw, settings, ["changed"], stdin=io.StringIO(""))


def test_an_unknown_scene_is_refused(world, settings):
    with pytest.raises(scenes.SceneError, match="unknown scene"):
        scenes.run_consumption(world[0], settings, ["fresh", "sideways"])


def test_a_gateway_error_is_not_a_scene_result(world, settings, fake):
    fake.fail_tool = "applications_set_recommendation"
    with pytest.raises(GatewayError):
        scenes.run_consumption(world[0], settings, ["fresh"])


def test_the_stale_wait_is_longer_than_the_demo_verdict_lifetime():
    assert scenes.STALE_WAIT_SECONDS > 5  # the screener runs the scene with 5 seconds


@pytest.mark.parametrize("name", ["fresh", "stale", "changed", "forged"])
def test_each_scene_opens_its_run_and_reports_the_root(world, settings, capsys, fake, monkeypatch, name):
    """As the screening run does (POST /v1/runs before its first call): every call of
    the scene carries the run's handle, and the scene reports the root the gateway
    named, which is how the Control Plane finds the run's policy decisions (it knows
    nothing of the agent's own `bds-` run id)."""
    requests, stdin = administrator_answers(monkeypatch, fake)
    out, _ = play(world, settings, [name], stdin=stdin)
    scene = out[name]
    mine = [c for c in fake.calls if c.kind in ("mcp", "a2a") and scene["application_id"] in json.dumps(c.body)]
    assert mine and scene["root"], scene
    assert {c.root for c in mine} == {scene["root"]}
    assert {c.continuity for c in mine} == {"handle"}
    assert scene["run"].startswith("bds-")
