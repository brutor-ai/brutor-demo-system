"""setup.py re-binds the demo's argument policy on a re-run. The Control Plane takes a
change of a policy's groups only with the revision it was read at (`revision`, 422
without it, 409 `stale_revision` for an older one)."""

import setup
from test_release_identity import StrictCP, provisioner

PID = "argpol-1"
GROUPS = f"/v1/admin/argument-policies/{PID}/groups"


def _cp(row, answer=None):
    return StrictCP({
        ("GET", "/v1/admin/argument-policies"): {"policies": [row]},
        ("PATCH", GROUPS): answer or (lambda b: {**row, "group_ids": b["group_ids"], "revision": b["revision"] + 1}),
    })


def test_a_rerun_rebinds_with_the_revision_it_read():
    cp = _cp({"id": PID, "name": setup.ARG_POLICY_NAME, "revision": 3, "group_ids": ["rg-old"]})
    provisioner(cp)._argument_policy("rg-demo")
    assert cp.writes() == [("PATCH", GROUPS, {"group_ids": ["rg-demo"], "revision": 3})]


def test_a_policy_already_bound_is_not_written():
    cp = _cp({"id": PID, "name": setup.ARG_POLICY_NAME, "revision": 3, "group_ids": ["rg-demo"]})
    provisioner(cp)._argument_policy("rg-demo")
    assert cp.writes() == []
