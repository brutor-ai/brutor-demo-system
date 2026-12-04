"""The decision letter tool and the runtime hooks variant (letters.py).

The first half needs nothing but the agent: the variant switch, the tool and
its root, and the Community path, which must never import the Enterprise
package. The second half runs the agent's hooked `write_file` against a fake
Decision API (tests/fake_decision_api.py) with the real `brutor-runtime-hooks`
SDK, and is skipped when that package is not installed (it is not on PyPI
yet; README, Runtime hooks).
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from screening_agent import letters as L
from screening_agent.approvals import PendingApprovals
from screening_agent.credential import ApiKey, DpopToken, Svid, WorkloadToken
from screening_agent.gateway import Gateway
from screening_agent.graph import LetterSlot, process_application

HAVE_SDK = importlib.util.find_spec("brutor") is not None and importlib.util.find_spec(L.SDK_MODULE) is not None
needs_sdk = pytest.mark.skipif(not HAVE_SDK, reason="brutor-runtime-hooks is not installed (Enterprise extra)")


# --------------------------------------------------------------------------- #
# The variant switch
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("value, on", [(None, False), ("", False), ("0", False), (" 1 ", True), ("1", True)])
def test_the_variant_is_on_only_for_1(value, on):
    env = {} if value is None else {L.ENV_FLAG: value}
    assert L.runtime_hooks_requested(env) is on


@pytest.mark.parametrize("value", ["true", "yes", "2", "on"])
def test_any_other_value_is_refused_not_guessed(value):
    with pytest.raises(ValueError, match=L.ENV_FLAG):
        L.runtime_hooks_requested({L.ENV_FLAG: value})


@pytest.mark.parametrize("raw, seconds", [("", L.DEFAULT_APPROVAL_WAIT), ("900", 900.0), ("0.5", 0.5)])
def test_the_approval_wait(raw, seconds):
    assert L.approval_wait({L.APPROVAL_WAIT_ENV: raw}) == seconds


@pytest.mark.parametrize("raw", ["0", "-3", "soon", "nan", "inf"])
def test_an_approval_wait_that_is_not_a_positive_time_is_refused(raw):
    with pytest.raises(ValueError, match=L.APPROVAL_WAIT_ENV):
        L.approval_wait({L.APPROVAL_WAIT_ENV: raw})


def test_a_missing_package_is_named_with_the_way_to_install_it(monkeypatch):
    def missing(name):
        raise ImportError(name)

    monkeypatch.setattr(L.importlib, "import_module", missing)
    with pytest.raises(L.RuntimeHooksUnavailable, match=r"runtime-hooks"):
        L.load_sdk()


# --------------------------------------------------------------------------- #
# The tool
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("recommendation, kind", [("approve", "approval"), ("decline", "decline"), ("refer", "referral")])
def test_letter_arguments(recommendation, kind):
    assert L.letter_args("APP-1", recommendation, "Dear applicant") == {
        "path": "/letters/APP-1.md", "kind": kind, "body": "Dear applicant"}


@pytest.mark.parametrize("app", ["", "..", ".", "APP/../x"])
def test_an_application_id_cannot_name_another_file(app):
    with pytest.raises(ValueError):
        L.letter_args(app, "approve", "x")


def test_an_unknown_recommendation_has_no_letter():
    with pytest.raises(ValueError):
        L.letter_args("APP-1", "maybe", "x")


def test_the_store_writes_under_its_root(tmp_path):
    store = L.LetterStore(tmp_path)
    result = store.write_file("/letters/APP-1.md", "approval", "Dear applicant")
    assert (tmp_path / "letters" / "APP-1.md").read_text() == "Dear applicant"
    assert result["path"] == "/letters/APP-1.md" and result["bytes"] == 14 and len(result["sha256"]) == 64
    assert store.exists("/letters/APP-1.md") and not store.exists("/letters/APP-2.md")
    assert [p.name for p in (tmp_path / "letters").iterdir()] == ["APP-1.md"]  # no temporary file left


@pytest.mark.parametrize("path", ["letters/x.md", "/letters/../../etc/x", "/letters/./../x", "/", "/a\x00b",
                                  "//letters//x.md", "/letters/x.md/"])
def test_the_store_refuses_what_is_no_file_of_its_root(tmp_path, path):
    with pytest.raises(ValueError):
        L.LetterStore(tmp_path).write_file(path, "approval", "x")
    assert not any(tmp_path.rglob("*.md"))


def test_the_store_refuses_a_symlink_out_of_its_root(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    (root / "letters").symlink_to(outside)
    with pytest.raises(ValueError, match="outside"):
        L.LetterStore(root).write_file("/letters/x.md", "approval", "x")
    assert list(outside.iterdir()) == []


def test_the_store_refuses_an_unknown_kind_and_an_oversized_body(tmp_path):
    store = L.LetterStore(tmp_path)
    with pytest.raises(ValueError, match="kind"):
        store.write_file("/letters/x.md", "memo", "x")
    with pytest.raises(ValueError, match="bytes"):
        store.write_file("/letters/x.md", "approval", "x" * (L.MAX_BODY_BYTES + 1))


def test_the_root_comes_from_letters_root_or_is_a_fresh_temporary_directory(tmp_path):
    assert L.LetterStore.from_env({L.ROOT_ENV: str(tmp_path / "r")}).root == (tmp_path / "r").resolve()
    one, two = L.LetterStore.from_env({}), L.LetterStore.from_env({})
    assert one.root != two.root and one.root.is_dir() and "brutor-demo-letters-" in one.root.name


def test_hook_auth_is_the_agents_own_bearer_credential_and_invalidates_it():
    fetched = []

    def fetch(audience):
        fetched.append(audience)
        return Svid(f"svid-{len(fetched)}", 4_102_444_800.0, "spiffe://borealis.example/brutor-demo/screening-agent")

    token = WorkloadToken(fetch=fetch, clock=lambda: 1_000.0)
    auth = L.hook_auth(token)
    assert isinstance(auth, L.HookAuth)
    assert auth.headers() == {"Authorization": "Bearer svid-1"}
    assert auth.headers() == {"Authorization": "Bearer svid-1"}  # cached
    auth.invalidate()
    assert auth.headers() == {"Authorization": "Bearer svid-2"}
    assert "svid" not in repr(auth)


def test_hook_auth_of_the_development_key_is_its_header():
    auth = L.hook_auth(ApiKey("sk_brutor_api_FAKE_test_key_screening"))
    assert auth.headers() == {"Authorization": "Bearer sk_brutor_api_FAKE_test_key_screening"}
    auth.invalidate()  # a key has nothing to fetch again


def test_with_dpop_the_hooks_get_the_agents_workload_auth_which_signs_each_request(tmp_path):
    """No header to copy: the runtime hooks SDK takes the agent's own
    WorkloadAuth (the key pair and the token bound to it) and its client signs
    every Decision API request with a fresh proof, as the gateway client does."""
    made = []

    class Workload:
        public_url = "http://localhost:8100"

    workload = Workload()

    def factory(**kwargs):
        made.append(kwargs)
        return workload

    cred = DpopToken("http://core:8100", public_url="http://localhost:8100", auth_factory=factory)
    assert L.hook_auth(cred) is workload
    assert L.hook_auth(cred) is workload and len(made) == 1  # one key pair for the process


# --------------------------------------------------------------------------- #
# The Community path: unchanged, and the Enterprise package never imported
# --------------------------------------------------------------------------- #
def test_the_community_path_never_imports_the_runtime_hooks_package(settings, fake, tmp_path):
    code = (
        "import sys\n"
        "import screening_agent.__main__, screening_agent.graph, screening_agent.scheduler, screening_agent.letters\n"
        f"assert {L.SDK_MODULE!r} not in sys.modules, sorted(m for m in sys.modules if m.startswith('brutor'))\n"
    )
    env = {k: v for k, v in os.environ.items() if k != L.ENV_FLAG}
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr


def test_without_the_variable_a_run_writes_no_letter_and_asks_nothing(settings, fake, tmp_path, monkeypatch):
    monkeypatch.delenv(L.ENV_FLAG, raising=False)
    monkeypatch.setenv(L.ROOT_ENV, str(tmp_path / "letters-root"))
    slot = LetterSlot()
    result = process_application(fake.gateway(settings), settings, PendingApprovals(tmp_path), "APP-20260923-001",
                                 letters=slot)
    assert result.state == "completed"
    assert not (tmp_path / "letters-root").exists() and slot._store is None
    assert all("runtime-hooks" not in c.path for c in fake.calls)


def test_the_cli_refuses_the_variable_without_the_package(monkeypatch, settings, capsys):
    monkeypatch.setenv(L.ENV_FLAG, "1")
    monkeypatch.setenv("BRUTOR_CREDENTIAL", "api_key")
    monkeypatch.setenv("BRUTOR_API_KEY", "sk_brutor_api_FAKE_test_key_screening")
    for name in ("APPLICATIONS_MCP_SERVER_ID", "BUREAU_MCP_SERVER_ID", "FRAUD_CARD_ID"):
        monkeypatch.setenv(name, "x")

    def missing(name):
        raise ImportError(name)

    monkeypatch.setattr(L.importlib, "import_module", missing)
    from screening_agent.__main__ import main

    assert main(["--once"]) == 2


def test_the_cli_refuses_a_variable_it_cannot_read(monkeypatch):
    monkeypatch.setenv(L.ENV_FLAG, "yes")
    monkeypatch.setenv("BRUTOR_CREDENTIAL", "api_key")
    monkeypatch.setenv("BRUTOR_API_KEY", "sk_brutor_api_FAKE_test_key_screening")
    for name in ("APPLICATIONS_MCP_SERVER_ID", "BUREAU_MCP_SERVER_ID", "FRAUD_CARD_ID"):
        monkeypatch.setenv(name, "x")
    from screening_agent.__main__ import main

    assert main(["--once"]) == 2


# --------------------------------------------------------------------------- #
# Through the runtime hooks SDK, against a fake Decision API
# --------------------------------------------------------------------------- #
@pytest.fixture
def api():
    from tests.fake_decision_api import FakeDecisionApi

    server = FakeDecisionApi().start()
    yield server
    server.stop()


@pytest.fixture
def hooks_settings(settings, api, monkeypatch, tmp_path):
    settings.gateway_url = api.url  # the mock transport answers the other routes by path
    monkeypatch.setenv(L.ENV_FLAG, "1")
    monkeypatch.setenv(L.ROOT_ENV, str(tmp_path / "letters-root"))
    monkeypatch.setenv(L.APPROVAL_WAIT_ENV, "20")
    return settings


def _points(api):
    return [s.body["interception_point"] for s in api.contexts()]


def _scene(fake, settings, api, tmp_path, on_hold=None):
    gw = fake.gateway(settings)
    store = L.LetterStore(tmp_path / "scene-root")
    letters = L.open_letters(gw, "s-scene-test", store=store, on_hold=on_hold)
    events = []
    L.run_scene(letters, "APP-TEST", events.append)
    return store, events


@needs_sdk
def test_the_scene_refuses_the_outside_path_and_writes_the_decline_letter_once_approved(
        fake, hooks_settings, api, tmp_path):
    holds = []

    def underwriter(approval):
        holds.append(approval)
        api.decide(approval["id"], "approved")

    store, (done,) = _scene(fake, hooks_settings, api, tmp_path, on_hold=underwriter)
    outside, decline = done["steps"]
    assert outside == {"label": "outside_letters", "path": "/outbox/APP-TEST.md", "kind": "approval",
                       "decision": "deny", "reason": "argument_policy_denied", "written": False,
                       "file_exists": False}
    assert decline["decision"] == "allow" and decline["written"] and decline["file_exists"]
    assert decline["reported"] == "allow"
    assert (store.root / "letters" / "APP-TEST-decline.md").read_text().startswith("We are unable")
    assert not (store.root / "outbox").exists()
    assert [h["id"] for h in holds] == api.held == ["apr-1"]
    assert done["run"] == "rt-fake-0001" and done["session_id"] == "s-scene-test"

    # startup, the refused write (no post: it never ran), the held write, its
    # lifted re-evaluation (the same context with the token), the report, shutdown
    assert _points(api) == ["agent_startup", "pre_tool_call", "pre_tool_call", "pre_tool_call",
                            "post_tool_call", "agent_shutdown"]
    held, lifted = api.contexts("pre_tool_call")[1:]
    assert held.body == lifted.body and lifted.headers["x-approval-token"] == "apt-apr-1"
    assert "x-approval-token" not in held.headers
    report = api.contexts("post_tool_call")[0].body
    assert report["tool_call"] == held.body["tool_call"]
    assert report["tool_result"]["is_error"] is False
    assert api.contexts("agent_shutdown")[0].body["summary"] == {"reason": "completed"}


@needs_sdk
def test_every_context_names_the_agent_its_tool_and_the_session(fake, hooks_settings, api, tmp_path):
    api.auto_decision = "approved"
    _scene(fake, hooks_settings, api, tmp_path)
    startup = api.contexts("agent_startup")[0]
    assert startup.body["agent_init"] == {"tools_registered": ["write_file"]}
    for seen in api.contexts():
        agent = seen.body["agent"]
        assert agent["framework"] == "langgraph" and agent["id"] == agent["name"] == "brutor-demo-screening-agent"
        assert agent["version"]
        assert seen.body["session"]["id"] == "s-scene-test"
        assert seen.headers["authorization"] == "Bearer sk_brutor_api_FAKE_test_key_screening"
        assert seen.headers["x-tenant-id"] == "default"
    assert [s.body["sequence"] for s in api.contexts()] == [0, 1, 2, 2, 3, 4]


@needs_sdk
def test_a_rejected_decline_letter_is_not_written(fake, hooks_settings, api, tmp_path):
    api.auto_decision = "rejected"
    store, (done,) = _scene(fake, hooks_settings, api, tmp_path)
    decline = done["steps"][1]
    assert decline["decision"] == "deny" and decline["reason"] == "approval_rejected"
    assert not decline["file_exists"] and not (store.root / "letters").exists()
    assert "post_tool_call" not in _points(api)


@needs_sdk
def test_a_hold_nobody_decides_in_time_is_not_written(fake, hooks_settings, api, tmp_path, monkeypatch):
    monkeypatch.setenv(L.APPROVAL_WAIT_ENV, "1.5")
    store, (done,) = _scene(fake, hooks_settings, api, tmp_path)
    decline = done["steps"][1]
    assert decline["decision"] == "deny" and decline["reason"].startswith("host_error:")
    assert not decline["file_exists"]


@needs_sdk
def test_the_scene_cli_prints_the_hold_then_the_result(fake, hooks_settings, api, monkeypatch, capsys, tmp_path):
    api.auto_decision = "approved"
    for name, value in (("BRUTOR_GATEWAY_URL", api.url), ("BRUTOR_CREDENTIAL", "api_key"),
                        ("BRUTOR_API_KEY", "sk_brutor_api_FAKE_test_key_screening"), ("BRUTOR_TENANT_ID", "default")):
        monkeypatch.setenv(name, value)
    assert L.main(["scene", "--application", "APP-CLI"]) == 0
    held, done = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert held["event"] == "held" and held["approval_id"] == "apr-1"
    assert done["event"] == "done" and done["run"] == "rt-fake-0001" and done["session_id"].startswith("s-scene-")
    assert [(s["label"], s["decision"], s["file_exists"]) for s in done["steps"]] == [
        ("outside_letters", "deny", False), ("decline_letter", "allow", True)]
    assert (tmp_path / "letters-root" / "letters" / "APP-CLI-decline.md").is_file()


@needs_sdk
def test_the_scene_cli_reports_a_gateway_that_does_not_answer(monkeypatch, capsys):
    for name, value in (("BRUTOR_GATEWAY_URL", "http://127.0.0.1:9"), ("BRUTOR_CREDENTIAL", "api_key"),
                        ("BRUTOR_API_KEY", "sk_brutor_api_FAKE_test_key_screening")):
        monkeypatch.setenv(name, value)
    assert L.main(["scene"]) == 1
    (line,) = capsys.readouterr().out.splitlines()
    assert json.loads(line)["event"] == "error" and "HookDenied" in json.loads(line)["error"]


# -- the agent's own runs ------------------------------------------------------
def _process(fake, settings, tmp_path, slot=None):
    slot = slot or LetterSlot()
    result = process_application(fake.gateway(settings), settings, PendingApprovals(tmp_path), "APP-20260923-001",
                                 letters=slot)
    return result, slot


@needs_sdk
def test_a_run_writes_its_letter_through_the_hooks(fake, hooks_settings, api, tmp_path):
    result, slot = _process(fake, hooks_settings, tmp_path)
    assert result.state == "completed" and result.outcome == "application_processed.loan_approved"
    assert (tmp_path / "letters-root" / "letters" / "APP-20260923-001.md").read_text() == fake.recorded[-1]["args"]["customer_letter"]
    assert _points(api) == ["agent_startup", "pre_tool_call", "post_tool_call", "agent_shutdown"]
    pre = api.contexts("pre_tool_call")[0].body
    assert pre["tool_call"]["name"] == "write_file"
    assert pre["tool_call"]["args"]["path"] == "/letters/APP-20260923-001.md"
    assert pre["tool_call"]["args"]["kind"] == "approval"
    # the hook session is named after the agent's run: the two runs of one application find each other
    assert {s.body["session"]["id"] for s in api.contexts()} == {result.run_id}
    assert slot.current is None
    # the gateway calls are the Community run's, unchanged
    assert [c.kind for c in fake.calls if c.kind in ("llm", "mcp", "a2a")] == [
        "mcp", "mcp", "mcp", "mcp", "llm", "a2a", "llm", "mcp"]


@needs_sdk
def test_one_letters_root_serves_every_run_of_the_process(fake, hooks_settings, api, tmp_path, monkeypatch):
    monkeypatch.delenv(L.ROOT_ENV)
    slot = LetterSlot()
    _process(fake, hooks_settings, tmp_path, slot)
    root = slot.store().root
    _process(fake, hooks_settings, tmp_path, slot)
    assert slot.store().root == root and (root / "letters" / "APP-20260923-001.md").is_file()


@needs_sdk
def test_a_held_recommendation_writes_no_letter_yet(fake, hooks_settings, api, tmp_path):
    fake.drafter_recommendation = "decline"
    fake.affordability_class = "unaffordable"
    fake.approval_rule = lambda args: args.get("recommendation") == "decline"
    result, _ = _process(fake, hooks_settings, tmp_path)
    assert result.outcome == "application_processed.held_for_underwriter"
    assert _points(api) == ["agent_startup", "agent_shutdown"]
    assert not (tmp_path / "letters-root" / "letters").exists()


@needs_sdk
def test_a_decline_recorded_without_a_gateway_hold_waits_for_the_letters_approval(fake, hooks_settings, api, tmp_path):
    fake.drafter_recommendation = "decline"
    fake.affordability_class = "unaffordable"
    api.auto_decision = "approved"
    result, _ = _process(fake, hooks_settings, tmp_path)
    assert result.outcome == "application_processed.loan_rejected"
    assert api.held == ["apr-1"]
    assert (tmp_path / "letters-root" / "letters" / "APP-20260923-001.md").is_file()


@needs_sdk
def test_a_refused_letter_never_fails_the_recorded_run(fake, hooks_settings, api, tmp_path):
    fake.drafter_recommendation = "decline"
    fake.affordability_class = "unaffordable"
    api.auto_decision = "rejected"
    result, _ = _process(fake, hooks_settings, tmp_path)
    assert result.state == "completed" and result.outcome == "application_processed.loan_rejected"
    assert not (tmp_path / "letters-root" / "letters").exists()
    assert _points(api)[-1] == "agent_shutdown"


@needs_sdk
def test_a_refused_session_start_runs_the_screening_without_a_letter(fake, hooks_settings, api, tmp_path):
    api.startup_refusal = "runtime_hooks_not_enabled"
    result, slot = _process(fake, hooks_settings, tmp_path)
    assert result.state == "completed"
    # nothing else is asked: a refused start opened no run, so there is no session to close
    assert _points(api) == ["agent_startup"]
    assert slot.current is None and slot.refused is None
    assert not (tmp_path / "letters-root" / "letters").exists()


@needs_sdk
def test_no_decision_api_means_no_letter(fake, hooks_settings, tmp_path):
    hooks_settings.gateway_url = "http://127.0.0.1:9"  # nothing listens: the host fails closed
    result, _ = _process(fake, hooks_settings, tmp_path)
    assert result.state == "completed"
    assert not (tmp_path / "letters-root" / "letters").exists()


@needs_sdk
def test_a_run_that_errors_closes_its_session_with_error(fake, hooks_settings, api, tmp_path):
    fake.fail_tool = "bureau_get_report"
    result, slot = _process(fake, hooks_settings, tmp_path)
    assert result.state == "errored"
    assert _points(api) == ["agent_startup", "agent_shutdown"]
    assert api.contexts("agent_shutdown")[0].body["summary"] == {"reason": "error"}
    assert slot.current is None


@needs_sdk
def test_the_scheduler_writes_letters_through_its_slot(fake, hooks_settings, api, tmp_path):
    from screening_agent.scheduler import Scheduler

    scheduler = Scheduler(hooks_settings, fake.gateway(hooks_settings), PendingApprovals(tmp_path))
    scheduler.tick()
    assert (tmp_path / "letters-root" / "letters" / "APP-20260923-001.md").is_file()
    assert "pre_tool_call" in _points(api)


@needs_sdk
def test_the_interceptor_never_reaches_the_letter_tool_without_an_allow(tmp_path):
    """A verdict the host cannot use is a deny: the tool does not run."""
    sdk = L.load_sdk()

    class Broken:
        async def intercept(self, context):
            if context["interception_point"] in ("agent_startup", "agent_shutdown"):
                return {"decision": "allow"}
            return {"decision": "maybe"}

        def receipt(self, session_id):
            return None

    store = L.LetterStore(tmp_path)
    with L.HookedLetters(store, Broken(), agent_id="a", session_id="s-1", sdk=sdk) as letters:
        with pytest.raises(L.LetterRefused) as refused:
            letters.write({"path": "/letters/x.md", "kind": "approval", "body": "x"})
    assert refused.value.reason == "host_error:verdict_invalid"
    assert not store.exists("/letters/x.md")


# --------------------------------------------------------------------------- #
# Proof of possession on the Decision API
# --------------------------------------------------------------------------- #
@needs_sdk
def test_the_hooked_letters_prove_possession_on_every_decision_request(fake, api, tmp_path, monkeypatch):
    """The screening agent's identity is bound to `pop`: a bearer credential is
    refused. Through a fake gateway that verifies each DPoP proof as the gateway
    does, then passes the request to the fake Decision API, the whole scene runs
    on the agent's DPoP credential, a fresh proof per request."""
    from tests.fake_pop_gateway import FakePopGateway
    from tests.test_dpop import dpop_settings, sdk_factory

    token_file = tmp_path / "svid.jwt"
    from tests.fake_pop_gateway import jwt_svid
    token_file.write_text(jwt_svid())
    pop = FakePopGateway(upstream=api.url)
    pop.start()
    try:
        monkeypatch.setenv(L.ENV_FLAG, "1")
        monkeypatch.setenv(L.APPROVAL_WAIT_ENV, "20")
        settings = dpop_settings(tmp_path, pop.url)
        gw = Gateway(settings, credential=DpopToken(pop.url, auth_factory=sdk_factory(token_file)))
        api.auto_decision = "approved"
        store = L.LetterStore(tmp_path / "scene-root")
        events = []
        L.run_scene(L.open_letters(gw, "s-dpop", store=store), "APP-TEST", events.append)
        done = events[-1]
        outside, decline = done["steps"]
        assert outside["reason"] == "argument_policy_denied" and not outside["written"]
        assert decline["decision"] == "allow" and decline["written"]
        # every Decision API request reached it only through a verified proof, each its own
        assert {path for _, path, _ in pop.forwarded} >= {"/v1/runtime-hooks/evaluate"}
        assert len(pop.forwarded) == len(api.seen)
        jtis = [jti for _, _, jti in pop.forwarded]
        assert len(set(jtis)) == len(jtis)
        hooks = [c for c in pop.calls if c["path"].startswith(("/v1/runtime-hooks/", "/v1/approvals/"))]
        assert hooks and all(c["headers"]["authorization"].startswith("DPoP ") and c["headers"].get("dpop")
                             for c in hooks)
    finally:
        pop.stop()
