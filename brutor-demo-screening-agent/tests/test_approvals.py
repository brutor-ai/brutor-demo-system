import json
import time

from screening_agent.approvals import PendingApprovals, held_run, resolve_pending
from screening_agent.gateway import HANDLE_TTL_SECONDS, HeldRun


def _run(run_id):
    """A held run the store keeps (no handle: the hold was seeded, not raised)."""
    return HeldRun(run_id)


def _opened(fake, call):
    """The call is in a run the agent opened with POST /v1/runs and echoed its handle."""
    return call.sent_handle and call.continuity == "handle" and fake.name_of(call).startswith("opened-")


def test_store_roundtrip(tmp_path):
    store = PendingApprovals(tmp_path)
    assert store.all() == [] and store.count() == 0
    args = {"application_id": "APP-1", "recommendation": "decline", "amount_eur": 9000}
    entry = store.add("APP-1", "apr-1", args, _run("bds-APP-1-X"))
    assert entry["apply_attempts"] == 0
    store.add("APP-2", "apr-2", {"application_id": "APP-2"}, _run("bds-APP-2-X"))
    assert store.count() == 2
    assert store.application_ids() == {"APP-1", "APP-2"}
    on_disk = json.loads((tmp_path / "pending_approvals.json").read_text())
    assert on_disk[0]["tool_args"] == args
    # re-adding the same approval id replaces, never duplicates
    store.add("APP-1", "apr-1", args, _run("bds-APP-1-Y"))
    assert store.count() == 2
    # one hold per application: a new approval id for APP-1 replaces the old entry
    store.add("APP-1", "apr-1b", args, _run("bds-APP-1-Z"))
    assert store.count() == 2 and [e["approval_id"] for e in store.all() if e["application_id"] == "APP-1"] == ["apr-1b"]
    store.add("APP-1", "apr-1", args, _run("bds-APP-1-X"))
    store.remove("apr-1")
    assert [e["approval_id"] for e in store.all()] == ["apr-2"]
    store.remove("missing")
    assert store.count() == 1


def test_store_survives_corrupt_file(tmp_path):
    (tmp_path / "pending_approvals.json").write_text("{not json")
    store = PendingApprovals(tmp_path)
    assert store.all() == []
    store.add("APP-1", "apr-1", {}, _run("r"))
    assert store.count() == 1


ARGS = {"application_id": "APP-20260923-001", "recommendation": "decline", "amount_eur": 12000, "rationale": "r", "risk_band": "low", "affordability_class": "comfortable", "fraud_verdict": "clear", "customer_letter": "l", "application_version": 1}


def _args(app_id):
    return dict(ARGS, application_id=app_id)


def _hold_on_decline(args):
    return args["recommendation"] == "decline" or args["amount_eur"] > 25000


def test_approved_applies_and_rejected_drops(settings, fake, tmp_path):
    store = PendingApprovals(tmp_path)
    store.add("APP-20260923-001", "apr-approved", ARGS, _run("bds-a"))
    store.add("APP-20260923-002", "apr-rejected", _args("APP-20260923-002"), _run("bds-b"))
    store.add("APP-20260923-003", "apr-pending", _args("APP-20260923-003"), _run("bds-d"))
    fake.approval_rule = _hold_on_decline
    fake.approval_statuses = {
        "apr-approved": {"status": "approved", "approval_token": "tok-abc"},
        "apr-rejected": {"status": "rejected"},
        "apr-pending": {"status": "pending"},
    }
    gw = fake.gateway(settings)
    counts = resolve_pending(gw, settings, store)
    assert counts == {"approved": 1, "rejected": 1, "reraised": 0, "applied_without_hold": 0, "handed_off": 0, "pending": 1, "errored": 0}
    assert [e["approval_id"] for e in store.all()] == ["apr-pending"]

    # approved -> identical call re-issued with the token in its own run, closed
    # with the declared underwriter_decision_applied
    assert len(fake.recorded) == 1
    assert fake.recorded[0]["args"] == ARGS and fake.recorded[0]["token"] == "tok-abc"
    apply_calls = [c for c in fake.calls if c.tool == "applications_set_recommendation"]
    assert len(apply_calls) == 1
    h = apply_calls[0].headers
    # the hold was seeded without a handle: no run header, the token names the held run
    assert "x-brutor-run-id" not in h
    assert h["x-brutor-step-id"] == "apply_approved_decision"
    assert h["x-brutor-run-end"] == "completed"
    assert h["x-brutor-outcome-id"] == "application_processed.underwriter_decision_applied"
    assert h["x-approval-token"] == "tok-abc"

    # rejected -> hand-off in a short run (needs_manual_review, so it is never
    # re-screened into a fresh hold), sent_to_manual_review, dropped
    hand_offs = [c for c in fake.calls if c.tool == "applications_hand_off"]
    assert len(hand_offs) == 1
    assert hand_offs[0].headers["x-brutor-run-end"] == "completed"
    assert hand_offs[0].headers["x-brutor-outcome-id"] == "application_processed.sent_to_manual_review"
    assert _opened(fake, hand_offs[0])
    assert "rejected" in fake.handed_off[0]["reason"]
    assert fake.status_of("APP-20260923-002") == "needs_manual_review"
    assert fake.notes == []
    assert gw.ctx is None


def test_expired_hold_is_reraised_not_dropped(settings, fake, tmp_path):
    store = PendingApprovals(tmp_path)
    store.add("APP-20260923-001", "apr-expired", ARGS, _run("bds-c"))
    store.add("APP-20260923-002", "apr-gone", _args("APP-20260923-002"), _run("bds-e"))  # 404 on poll
    fake.approval_rule = _hold_on_decline
    fake.approval_statuses = {"apr-expired": {"status": "expired"}}
    gw = fake.gateway(settings)
    counts = resolve_pending(gw, settings, store)
    assert counts["reraised"] == 2 and counts["handed_off"] == 0 and counts["applied_without_hold"] == 0
    entries = sorted(store.all(), key=lambda e: e["previous_approval_id"])
    assert [e["previous_approval_id"] for e in entries] == ["apr-expired", "apr-gone"]
    assert {e["approval_id"] for e in entries} == {"apr-0001", "apr-0002"}  # fresh ids from the gateway
    for e in entries:
        assert e["tool_args"] == _args(e["application_id"]) and e["reraise_count"] == 1
    # nothing recorded, no notes, both applications are still held
    assert fake.recorded == [] and fake.notes == []
    assert store.application_ids() == {"APP-20260923-001", "APP-20260923-002"}
    # the rehold runs: identical args, own run id, step, closed on that one
    # call as underwriter_hold_renewed
    rehold = [c for c in fake.calls if c.tool == "applications_set_recommendation"]
    assert len(rehold) == 2
    for c in rehold:
        app = c.body["params"]["arguments"]["application_id"]
        assert c.body["params"]["arguments"] == _args(app)
        assert "x-approval-token" not in c.headers
        assert _opened(fake, c)  # a run of its own, opened: its one call is a protected action
        assert c.headers["x-brutor-step-id"] == "reraise_approval"
        assert c.headers["x-brutor-step-name"] == "Re-raise underwriter approval"
        assert c.headers["x-brutor-turn-seq"] == "1"
        assert c.headers["x-brutor-run-end"] == "completed"
        assert c.headers["x-brutor-outcome-id"] == "application_processed.underwriter_hold_renewed"
    assert len({c.root for c in rehold}) == 2
    assert fake.run_ends == []
    # each new hold is bound to its re-hold run: the entry names it with its latest handle
    for e in entries:
        [call] = [c for c in rehold if c.body["params"]["arguments"]["application_id"] == e["application_id"]]
        assert e["run_id"].startswith(f"bds-{e['application_id']}-rehold-")
        assert e["run_handle"] == fake.issued[call.root][-1]

    # the human approves the re-raised hold: it applies with the token as usual
    fake.approval_statuses["apr-0001"] = {"status": "approved", "approval_token": "tok-new"}
    fake.approval_statuses["apr-0002"] = {"status": "pending"}
    counts = resolve_pending(gw, settings, store)
    assert counts["approved"] == 1 and counts["pending"] == 1
    assert fake.recorded[0]["args"] == ARGS and fake.recorded[0]["token"] == "tok-new"
    assert [e["approval_id"] for e in store.all()] == ["apr-0002"]
    # the approved retry re-joined the re-hold run by its handle
    [applied] = [c for c in fake.calls if c.headers.get("x-approval-token") == "tok-new"]
    assert applied.continuity == "handle" and applied.root == fake.approval_runs["apr-0001"]

    # a second expiry re-raises again and counts up
    fake.approval_statuses["apr-0002"] = {"status": "expired"}
    counts = resolve_pending(gw, settings, store)
    assert counts["reraised"] == 1
    assert store.all()[0]["reraise_count"] == 2 and store.all()[0]["approval_id"] == "apr-0003"


def test_reraise_recorded_without_hold_is_applied(settings, fake, tmp_path):
    store = PendingApprovals(tmp_path)
    store.add("APP-20260923-001", "apr-expired", ARGS, _run("bds-c"))
    fake.approval_rule = None  # the policy no longer holds declines
    fake.approval_statuses = {"apr-expired": {"status": "expired"}}
    gw = fake.gateway(settings)
    counts = resolve_pending(gw, settings, store)
    assert counts["applied_without_hold"] == 1 and counts["reraised"] == 0
    assert store.all() == []
    assert fake.recorded[0]["args"] == ARGS and fake.recorded[0]["token"] is None
    # the header had already declared the renewal; MCP-only runs cannot be
    # re-closed (no derived root), so nothing else is sent
    [rehold] = [c for c in fake.calls if c.tool == "applications_set_recommendation"]
    assert rehold.outcome_id == "application_processed.underwriter_hold_renewed"
    assert fake.run_ends == []


def test_reraise_max_hands_off(settings, fake, tmp_path):
    settings.reraise_max = 1
    store = PendingApprovals(tmp_path)
    store.add("APP-20260923-001", "apr-expired", ARGS, _run("bds-c"))
    fake.approval_rule = _hold_on_decline
    fake.approval_statuses = {"apr-expired": {"status": "expired"}}
    gw = fake.gateway(settings)
    assert resolve_pending(gw, settings, store)["reraised"] == 1
    fake.approval_statuses["apr-0001"] = {"status": "expired"}
    counts = resolve_pending(gw, settings, store)
    assert counts["handed_off"] == 1 and counts["reraised"] == 0
    assert store.all() == []
    assert len(fake.handed_off) == 1 and "expired 2 times" in fake.handed_off[0]["reason"]
    hand_off = [c for c in fake.calls if c.tool == "applications_hand_off"][0]
    assert hand_off.headers["x-brutor-outcome-id"] == "application_processed.sent_to_manual_review"


def test_rejected_falls_back_to_a_note_when_hand_off_fails(settings, fake, tmp_path):
    """An applications MCP without applications_hand_off (or a refused call):
    the pre-hand-off behaviour, a note, still records what happened."""
    import httpx

    store = PendingApprovals(tmp_path)
    store.add("APP-20260923-001", "apr-rejected", ARGS, _run("bds-a"))
    fake.approval_statuses = {"apr-rejected": {"status": "rejected"}}
    fake.intercept = lambda tool, args, call: (
        httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": "Unknown tool: applications_hand_off"}], "isError": True}})
        if tool == "applications_hand_off" else None
    )
    gw = fake.gateway(settings)
    counts = resolve_pending(gw, settings, store)
    assert counts["rejected"] == 1 and store.all() == []
    assert len(fake.notes) == 1 and "rejected" in fake.notes[0]["note"]
    # the hand-off run failed (no outcome); the note run is the hold closed with a note
    hand_off = [c for c in fake.calls if c.tool == "applications_hand_off"][0]
    note = [c for c in fake.calls if c.tool == "applications_add_note"][0]
    assert hand_off.headers["x-brutor-outcome-id"] == "application_processed.sent_to_manual_review"  # sent on the attempt
    assert note.headers["x-brutor-run-end"] == "completed"
    assert note.headers["x-brutor-outcome-id"] == "application_processed.underwriter_hold_closed"
    assert note.headers["x-brutor-step-id"] == "approval_closed" and note.root != hand_off.root


def test_approved_apply_is_not_dropped_by_a_system_outage(settings, fake, tmp_path):
    """A human approval survives any number of system-class apply failures;
    only application-class failures count toward MAX_APPLY_ATTEMPTS."""
    import httpx

    from screening_agent.approvals import MAX_APPLY_ATTEMPTS

    store = PendingApprovals(tmp_path)
    store.add("APP-20260923-001", "apr-approved", ARGS, _run("bds-a"))
    fake.approval_statuses = {"apr-approved": {"status": "approved", "approval_token": "tok-abc"}}
    fake.intercept = lambda tool, args, call: (
        httpx.Response(503, json={"error": {"message": "primary gated by resilience layer", "type": "gateway_resilience_gated"}})
        if tool == "applications_set_recommendation" else None
    )
    gw = fake.gateway(settings)
    for _ in range(MAX_APPLY_ATTEMPTS + 2):
        assert resolve_pending(gw, settings, store)["errored"] == 1
    [entry] = store.all()
    assert entry["approval_id"] == "apr-approved" and entry["apply_attempts"] == 0
    fake.intercept = None
    assert resolve_pending(gw, settings, store)["approved"] == 1
    assert store.all() == [] and fake.recorded[0]["token"] == "tok-abc"
    # every failed attempt carried the outcome it would have closed with; none
    # was answered, so none closed (the gateway records the failed call)
    attempts = [c for c in fake.calls if c.tool == "applications_set_recommendation"]
    assert len(attempts) == MAX_APPLY_ATTEMPTS + 3
    assert {c.outcome_id for c in attempts} == {"application_processed.underwriter_decision_applied"}


def test_apply_that_fails_three_times_closes_the_hold_with_a_note(settings, fake, tmp_path):
    """Application-class apply failures: after MAX_APPLY_ATTEMPTS the entry is
    dropped and a note says so, closed as underwriter_hold_closed."""
    import httpx

    from screening_agent.approvals import MAX_APPLY_ATTEMPTS

    store = PendingApprovals(tmp_path)
    store.add("APP-20260923-001", "apr-approved", ARGS, _run("bds-a"))
    fake.approval_statuses = {"apr-approved": {"status": "approved", "approval_token": "tok-abc"}}
    fake.intercept = lambda tool, args, call: (
        httpx.Response(422, json={"error": "invalid recommendation record"}) if tool == "applications_set_recommendation" else None
    )
    gw = fake.gateway(settings)
    for _ in range(MAX_APPLY_ATTEMPTS):
        resolve_pending(gw, settings, store)
    assert store.all() == []
    [note] = [c for c in fake.calls if c.tool == "applications_add_note"]
    assert "could not be recorded after 3 attempts" in note.body["params"]["arguments"]["note"]
    assert note.headers["x-brutor-run-end"] == "completed"
    assert note.outcome_id == "application_processed.underwriter_hold_closed"
    assert _opened(fake, note)


def test_reraise_failure_keeps_entry(settings, fake, tmp_path):
    store = PendingApprovals(tmp_path)
    store.add("APP-20260923-001", "apr-expired", ARGS, _run("bds-c"))
    fake.fail_tool = "applications_set_recommendation"
    fake.approval_statuses = {"apr-expired": {"status": "expired"}}
    gw = fake.gateway(settings)
    counts = resolve_pending(gw, settings, store)
    assert counts["errored"] == 1
    assert [e["approval_id"] for e in store.all()] == ["apr-expired"]
    assert store.application_ids() == {"APP-20260923-001"}


# --------------------------------------------------------------------------- #
# The approved retry re-joins the held run
# --------------------------------------------------------------------------- #
def _hold(settings, fake, tmp_path):
    """Raise a real hold through the graph's record path: a run opened with
    POST /v1/runs, the decline held, the store keeping the run's handle."""
    from screening_agent.graph import process_application

    fake.approval_rule = _hold_on_decline
    fake.drafter_recommendation = "decline"
    store = PendingApprovals(tmp_path)
    gw = fake.gateway(settings)
    result = process_application(gw, settings, store, "APP-20260923-001")
    [entry] = store.all()
    return gw, store, result, entry


def test_a_hold_keeps_its_run_and_the_latest_handle(settings, fake, tmp_path):
    _, _, result, entry = _hold(settings, fake, tmp_path)
    assert entry["run_id"] == result.run_id
    # the latest handle of the held run: the one the hold's note returned
    assert entry["run_handle"] == fake.issued[result.root][-1]
    assert abs(entry["run_handle_received_at"] - time.time()) < 60
    assert fake.approval_runs[entry["approval_id"]] == result.root
    # the file holding it is the agent's own
    assert (tmp_path / "pending_approvals.json").stat().st_mode & 0o077 == 0


def test_the_approved_retry_echoes_the_held_runs_handle(settings, fake, tmp_path):
    gw, store, result, entry = _hold(settings, fake, tmp_path)
    fake.approval_statuses[entry["approval_id"]] = {"status": "approved", "approval_token": "tok-held"}
    assert resolve_pending(gw, settings, store)["approved"] == 1
    [retry] = [c for c in fake.calls if c.headers.get("x-approval-token") == "tok-held"]
    assert retry.run_id == entry["run_handle"] and retry.continuity == "handle"
    assert retry.root == result.root  # the held run, not a new one
    assert retry.headers["x-brutor-step-id"] == "apply_approved_decision"
    assert not [c for c in fake.calls if c.kind == "run_open" and c.root not in (result.root,)][1:]
    assert fake.recorded[-1]["token"] == "tok-held"


def test_past_its_handle_the_approval_token_alone_joins_the_held_run(settings, fake, tmp_path):
    gw, store, result, entry = _hold(settings, fake, tmp_path)
    entry["run_handle_received_at"] = time.time() - HANDLE_TTL_SECONDS  # the handle no longer opens
    store.update(entry)
    fake.approval_statuses[entry["approval_id"]] = {"status": "approved", "approval_token": "tok-late"}
    assert resolve_pending(gw, settings, store)["approved"] == 1
    [retry] = [c for c in fake.calls if c.headers.get("x-approval-token") == "tok-late"]
    # neither the stale handle nor an asserted id: the token is bound to the held run
    assert "x-brutor-run-id" not in retry.headers
    assert retry.root == result.root and retry.continuity == "handle"


def test_an_approval_token_in_another_run_is_refused(settings, fake, tmp_path):
    """Adversarial: a retry that would land in another run (here: a store
    entry naming the wrong run's handle) is refused by the gateway, and the
    approval is kept, not applied."""
    gw, store, _, entry = _hold(settings, fake, tmp_path)
    other = fake.issue(fake._new_root("bds-other-run"))
    entry["run_handle"] = other
    store.update(entry)
    fake.approval_statuses[entry["approval_id"]] = {"status": "approved", "approval_token": "tok-x"}
    counts = resolve_pending(gw, settings, store)
    assert counts["approved"] == 0 and counts["errored"] == 1
    assert [e["approval_id"] for e in store.all()] == [entry["approval_id"]]
    assert all(r["token"] != "tok-x" for r in fake.recorded)


def test_a_fresh_handle_is_reused_and_a_stale_one_is_not():
    now = 1_800_000_000.0
    handle = "brr_v1.k1.AAAA"
    assert HeldRun("r", handle, now - 60).fresh_handle(now) == handle
    assert HeldRun("r", handle, now - HANDLE_TTL_SECONDS + 1).fresh_handle(now) is None
    assert HeldRun("r", handle, None).fresh_handle(now) is None
    assert HeldRun("r", "bds-not-a-handle", now).fresh_handle(now) is None
    assert HeldRun("r", handle, now + 3600).fresh_handle(now) is None  # a clock that went backwards
    assert held_run({"application_id": "A", "run_id": "bds-A-1", "run_handle": handle,
                     "run_handle_received_at": now}) == HeldRun("bds-A-1", handle, now)
    assert held_run({"application_id": "A"}).handle is None


def test_a_held_run_never_shows_its_handle():
    held = HeldRun("bds-A-1", "brr_v1.k1.SECRETISH", 1.0)
    assert "SECRETISH" not in repr(held) and "SECRETISH" not in str(held)


def test_the_reissue_carries_the_version_and_a_changed_record_refuses_it(settings, fake, tmp_path):
    """The hold adds a note (no version bump) and the identical re-issue succeeds; if the
    application changed meanwhile the system of record answers version_conflict and the
    recommendation is not recorded (the entry stays for the operator, errored)."""
    store = PendingApprovals(tmp_path)
    store.add("APP-20260923-001", "apr-ok", ARGS, _run("bds-a"))
    fake.approval_statuses = {"apr-ok": {"status": "approved", "approval_token": "tok"}}
    resolve_pending(fake.gateway(settings), settings, store)
    assert fake.recorded[0]["args"]["application_version"] == 1

    fake2 = type(fake)()
    store2 = PendingApprovals(tmp_path / "two")
    store2.add("APP-20260923-001", "apr-stale", ARGS, _run("bds-b"))
    fake2.approval_statuses = {"apr-stale": {"status": "approved", "approval_token": "tok"}}
    fake2.current_versions["APP-20260923-001"] = 2
    counts = resolve_pending(fake2.gateway(settings), settings, store2)
    assert counts["errored"] == 1 and counts["approved"] == 0
    assert fake2.recorded == []


def _poll_one(settings, fake, tmp_path, poll):
    store = PendingApprovals(tmp_path)
    store.add("APP-20260923-001", "apr-x", ARGS, _run("bds-c"))
    fake.approval_rule = _hold_on_decline
    fake.approval_statuses = {"apr-x": poll}
    counts = resolve_pending(fake.gateway(settings), settings, store)
    return counts, store


def _opened_holds(fake):
    return [c for c in fake.calls if c.tool == "applications_set_recommendation" and "x-approval-token" not in c.headers]


def test_poll_decision_pending_waits(settings, fake, tmp_path):
    counts, store = _poll_one(settings, fake, tmp_path, {"status": "pending", "decision": "pending"})
    assert counts["pending"] == 1 and store.count() == 1 and _opened_holds(fake) == []


def test_poll_decision_approved_applies(settings, fake, tmp_path):
    counts, store = _poll_one(settings, fake, tmp_path, {"status": "approved", "approval_token": "tok-1"})
    assert counts["approved"] == 1 and store.count() == 0 and _opened_holds(fake) == []


def test_poll_decision_rejected_hands_off(settings, fake, tmp_path):
    counts, store = _poll_one(settings, fake, tmp_path, {"status": "rejected"})
    assert counts["rejected"] == 1 and store.count() == 0 and _opened_holds(fake) == []


def test_poll_decision_expired_reraises(settings, fake, tmp_path):
    counts, store = _poll_one(settings, fake, tmp_path, {"status": "expired"})
    assert counts["reraised"] == 1 and store.count() == 1


def test_poll_consumed_never_opens_a_second_hold(settings, fake, tmp_path):
    # approved, token redeemed, answer lost: no token is returned
    counts, store = _poll_one(settings, fake, tmp_path, {"status": "consumed"})
    assert counts["reraised"] == 0 and counts["handed_off"] == 1
    assert store.count() == 0 and _opened_holds(fake) == []
    assert len(fake.handed_off) == 1 and "already redeemed" in fake.handed_off[0]["reason"]


def test_poll_unknown_decision_fails_closed(settings, fake, tmp_path):
    for poll in ({"status": "weird", "decision": "unknown"}, {"status": "weird", "decision": "bananas"}):
        counts, store = _poll_one(settings, fake, tmp_path, poll)
        assert counts["errored"] == 1 and counts["reraised"] == 0
        assert store.count() == 1 and _opened_holds(fake) == [] and fake.handed_off == []
