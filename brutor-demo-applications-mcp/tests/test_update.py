"""The administrator's change to an application (applications_mcp.update)."""

import json

import pytest

from applications_mcp import server
from applications_mcp.update import UpdateRefused, main, update


def _put(store, status="received"):
    def apply(state):
        state["applications"]["APP-T-1"] = {"application_id": "APP-T-1", "status": status, "purpose": "car",
                                            "monthly_income_eur": 3000, "requested_amount_eur": 9000,
                                            "term_months": 36}
    store.mutate(apply)
    return "APP-T-1"


def test_a_change_applies_and_bumps_the_version(store):
    app_id = _put(store)
    out = update(store, app_id, {"monthly_income_eur": "1800"})
    assert out == {"application_id": app_id, "version": 2, "changed": ["monthly_income_eur"]}
    record = store.get(app_id)
    assert record["monthly_income_eur"] == 1800.0 and record["version"] == 2
    assert update(store, app_id, {"purpose": "boat"})["version"] == 3


def test_only_the_judged_facts_change(store):
    app_id = _put(store)
    with pytest.raises(UpdateRefused) as raised:
        update(store, app_id, {"status": "screened"})
    assert raised.value.code == "invalid_change"
    assert store.get(app_id)["status"] == "received" and "version" not in store.get(app_id)


@pytest.mark.parametrize("status", ["screened", "needs_manual_review"])
def test_a_closed_application_is_left_alone(store, status):
    app_id = _put(store, status)
    with pytest.raises(UpdateRefused) as raised:
        update(store, app_id, {"purpose": "boat"})
    assert raised.value.code == "not_updatable"


def test_an_unknown_application_is_refused(store):
    with pytest.raises(UpdateRefused) as raised:
        update(store, "APP-NOPE", {"purpose": "boat"})
    assert raised.value.code == "not_found"


def test_the_tool_changes_and_refuses_with_a_result_not_an_exception(store):
    app_id = _put(store)
    out = server.applications_update(app_id, {"monthly_income_eur": 1800, "purpose": "boat"})
    assert out == {"ok": True, "application_id": app_id, "version": 2,
                   "changed": ["monthly_income_eur", "purpose"]}
    assert server.applications_get(app_id)["version"] == 2
    bad = server.applications_update(app_id, {"status": "screened"})
    assert bad["ok"] is False and bad["error"] == "invalid_change" and "purpose" in bad["changeable"]
    assert server.applications_update(app_id, {})["error"] == "invalid_change"
    assert server.applications_update(app_id, {"term_months": "many"})["error"] == "invalid_change"
    assert server.applications_update("APP-NOPE", {"purpose": "x"})["error"] == "not_found"
    assert store.get(app_id)["version"] == 2 and store.get(app_id)["status"] == "received"


def test_a_screened_application_is_not_updatable_through_the_tool(store):
    app_id = _put(store, "screened")
    assert server.applications_update(app_id, {"purpose": "boat"})["error"] == "not_updatable"


def test_the_cli_calls_the_tool_over_mcp(store, capsys, monkeypatch):
    from applications_mcp import update as module

    app_id = _put(store)
    seen = {}

    def fake(url, application_id, changes, timeout=15.0):
        seen.update(url=url, application_id=application_id, changes=changes)
        return server.applications_update(application_id, changes)

    monkeypatch.setattr(module, "call_tool", fake)
    assert main([app_id, "--set", "term_months=48", "--url", "http://x/mcp"]) == 0
    assert seen == {"url": "http://x/mcp", "application_id": app_id, "changes": {"term_months": "48"}}
    assert json.loads(capsys.readouterr().out)["version"] == 2


def test_the_cli_prints_one_json_line(store, capsys, tmp_path):
    app_id = _put(store)
    assert main([app_id, "--set", "term_months=48", "--direct", "--data-dir", str(store.path.parent)]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "application_id": app_id, "version": 2,
                                                   "changed": ["term_months"]}
    assert main([app_id, "--set", "status=screened", "--direct", "--data-dir", str(store.path.parent)]) == 1
    assert json.loads(capsys.readouterr().out)["ok"] is False
