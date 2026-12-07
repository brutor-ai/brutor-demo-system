"""verify.py asserts that the affordability-check skill is really published: read
back from the Control Plane, its status is `published`, its content hash is the one
setup.py recorded for the content it uploaded, and its conformance report is clean.
setup.py tolerates 409 on a re-run, so a setup that passed is not proof on its own.
setup.py records the hash only from a published version whose files are the skill
directory's."""

import pytest

import setup
import verify
from test_release_identity import FakeCP

SID = "skill-1"
BASE = f"/v1/admin/agent-skills/{SID}"
HASH = "a" * 64


def _routes(status="published", content_hash=HASH, conforms=True, diagnostics=()):
    return {
        ("GET", "/v1/admin/agent-skills"): {"skills": [{"id": SID, "name": setup.SKILL_NAME}]},
        ("GET", BASE): {"skill": {"id": SID, "name": setup.SKILL_NAME, "status": status,
                                  "content_hash": content_hash}},
        ("GET", f"{BASE}/conformance"): {"skill_id": SID, "conforms": conforms,
                                         "diagnostics": list(diagnostics)},
    }


def _check(routes, env=None):
    rep = verify.Report(brief=True)
    verify.check_skill_published(FakeCP(routes), rep,
                                 {"SKILL_ID": SID, "SKILL_CONTENT_HASH": HASH} if env is None else env)
    return rep


def test_a_published_skill_with_the_recorded_hash_and_no_diagnostic_holds():
    assert _check(_routes()).failures == []


@pytest.mark.parametrize("status", ["draft", "validated", "deprecated", "archived", "revoked"])
def test_a_skill_that_is_not_published_fails(status):
    rep = _check(_routes(status=status))
    assert len(rep.failures) == 1 and f"status={status}" in rep.failures[0]


def test_a_content_hash_other_than_the_recorded_one_fails():
    rep = _check(_routes(content_hash="b" * 64))
    assert len(rep.failures) == 1 and "content hash" in rep.failures[0]


def test_no_recorded_hash_fails_and_names_setup():
    rep = _check(_routes(), env={"SKILL_ID": SID})
    assert len(rep.failures) == 1 and "setup.py" in rep.failures[0]


def test_a_nonconforming_skill_fails_with_its_rule():
    rep = _check(_routes(conforms=False, diagnostics=[{"rule": "skill_md.body", "message": "empty"}]))
    assert len(rep.failures) == 1 and "skill_md.body" in rep.failures[0]


def test_an_unreadable_conformance_report_fails():
    routes = _routes()
    del routes[("GET", f"{BASE}/conformance")]
    rep = _check(routes)
    assert len(rep.failures) == 1 and "conformance" in rep.failures[0]


def test_the_skill_is_found_by_name_without_an_id_in_demo_env():
    assert _check(_routes(), env={"SKILL_CONTENT_HASH": HASH}).failures == []


def test_a_missing_skill_fails():
    rep = _check({("GET", "/v1/admin/agent-skills"): {"skills": []}}, env={"SKILL_CONTENT_HASH": HASH})
    assert len(rep.failures) == 1 and "not found" in rep.failures[0]
