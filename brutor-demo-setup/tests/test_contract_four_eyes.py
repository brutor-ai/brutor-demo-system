"""Four eyes on the AI Systems' contracts (setup.py step 14, verify.py).

The person who mints a contract draft may not approve or promote it: the
Control Plane answers `403 self_approval_refused` (self-approval is off by
default since 0.11.34). So the tenant administrator mints and a second
administrator, `approver`, approves and promotes. `approver` is shared with
the Getting Started video and may exist already: it is then used as it is
(its password from APPROVER_PASSWORD in .env; never reset, never re-roled).
Missing, it is created as the console dialog creates one (role Tenant Admin),
with APPROVER_PASSWORD or a generated password written to .env.

The fake Control Plane below keeps state across clients (each sign-in is its
own token) and enforces separation of duty as the real one does.
"""

import copy
import os
import stat

import pytest

import setup
import verify

ADMIN = "admin"
APPROVE = "ai_system_contract:approve"
SYSTEMS = ("rg-fraud", "rg-demo")


class ControlPlane:
    """Admin users, sign-in, contracts and the lifecycle, shared by every
    client. A contract records who minted, approved and promoted it."""

    def __init__(self, approver=None, admin_password="admin-pw", self_approval=False):
        self.users = {ADMIN: {"id": "a-1", "username": ADMIN, "password": admin_password, "is_active": True,
                              "totp_enabled": False, "permissions": [APPROVE, "admin:user:create"],
                              "role_name": "Tenant Admin"}}
        if approver:
            self.users[approver["username"].lower()] = {"id": "a-2", "is_active": True, "totp_enabled": False,
                                                       "permissions": [APPROVE], "role_name": "Tenant Admin",
                                                       **approver}
        self.tokens = {}
        self.contracts = {}
        self.stages = {gid: "proposed" for gid in SYSTEMS}
        self.self_approval = self_approval
        self.calls = []
        self.login_policy = {}

    # -- sign-in ------------------------------------------------------------
    def login(self, body):
        user = self.users.get(body["username"].lower())
        if not user or user["password"] != body["password"] or not user["is_active"]:
            return 401, {"detail": "Invalid credentials"}
        if user.get("totp_enabled"):
            return 200, {"requires_2fa": True, "temp_token": "tmp"}
        if self.login_policy.get("enrol"):
            return 200, {"requires_2fa_enrollment": True, "temp_token": "tmp"}
        token = f"tok-{user['username']}-{len(self.tokens)}"
        self.tokens[token] = user["username"]
        return 200, {"access_token": token, "password_change_required": False}

    # -- routes -------------------------------------------------------------
    def answer(self, who, method, path, body, params):
        self.calls.append((who, method, path, copy.deepcopy(body)))
        if (method, path) == ("POST", setup.LOGIN_PATH):
            return self.login(body)
        if who is None:
            return 401, {"detail": "Authentication token required"}
        me = self.users[who.lower()]
        if (method, path) == ("GET", setup.ME_PATH):
            return 200, {k: v for k, v in me.items() if k != "password"}
        if (method, path) == ("GET", setup.ADMIN_USERS_PATH):
            rows = [{k: v for k, v in u.items() if k != "password"} for u in self.users.values()]
            return 200, {"admins": rows, "total": len(rows)}
        if (method, path) == ("POST", setup.ADMIN_USERS_PATH):
            if body["username"].lower() in self.users:
                return 409, {"detail": "exists"}
            assert set(body) == {"tenant_id", "username", "email", "full_name", "password"}
            assert len(body["password"]) >= 8 and body["password"].strip()
            self.users[body["username"].lower()] = {
                "id": "a-new", "username": body["username"], "password": body["password"], "is_active": True,
                "totp_enabled": False, "permissions": [APPROVE], "role_name": "Tenant Admin",
                "email": body["email"], "full_name": body["full_name"]}
            return 201, {"id": "a-new", "username": body["username"], "role_name": "Tenant Admin"}
        for gid in SYSTEMS:
            if (method, path) == ("POST", f"/v1/admin/ai-systems/{gid}/contracts"):
                return 200, self.mint(gid, who)
            if (method, path) == ("GET", f"/v1/admin/ai-systems/{gid}/lifecycle"):
                return 200, {"current_stage": self.stages[gid], "transitions": []}
            if (method, path) == ("POST", f"/v1/admin/ai-systems/{gid}/lifecycle"):
                self.stages[gid] = body["to_stage"]
                return 200, {"current_stage": body["to_stage"]}
            if (method, path) == ("GET", f"/v1/admin/ai-systems/{gid}/contracts"):
                return 200, {"contracts": [c for c in self.contracts.values() if c["gid"] == gid]}
        for cid, c in self.contracts.items():
            if path in (f"/v1/admin/contracts/{cid}/approve", f"/v1/admin/contracts/{cid}/promote"):
                verb = path.rsplit("/", 1)[1]
                if APPROVE not in me["permissions"]:
                    return 403, {"detail": "Permission denied"}
                if c["created_by"] == who and not self.self_approval:
                    return 403, {"detail": {"code": "self_approval_refused",
                                            "message": f"You minted contract v{c['version']}"}}
                if c["status"] != "draft":
                    return 409, {"detail": f"only a draft contract can be {verb}d"}
                if verb == "approve":
                    c.update(is_approved=True, approved_by=who, self_approved=c["created_by"] == who)
                else:
                    if not c["is_approved"]:
                        return 409, {"detail": "not approved"}
                    c.update(status="active", promoted_by=who)
                return 200, copy.deepcopy(c)
        return 404, None

    def mint(self, gid, who):
        latest = [c for c in self.contracts.values() if c["gid"] == gid]
        if latest and not self.changed.get(gid):
            return {"contract": copy.deepcopy(latest[-1]), "created": False}
        self.changed[gid] = False
        cid = f"c-{gid}-{len(latest) + 1}"
        self.contracts[cid] = {"id": cid, "gid": gid, "version": len(latest) + 1, "status": "draft",
                               "created_by": who, "approved_by": None, "is_approved": False,
                               "self_approved": False}
        return {"contract": copy.deepcopy(self.contracts[cid]), "created": True}

    changed = {}

    def client(self, base=None, timeout=60):
        return FakeClient(self)

    def writes(self, who=None):
        return [c for c in self.calls if c[1] != "GET" and c[2] != setup.LOGIN_PATH
                and (who is None or c[0] == who)]


class FakeClient:
    """setup.Client's surface over the shared ControlPlane: a status of 400
    or more that the caller did not tolerate raises StepError."""

    def __init__(self, plane):
        self.plane = plane
        self.token = None
        self.step = "http"

    def request(self, method, path, body=None, params=None, tolerate=(), headers=None):
        who = self.plane.tokens.get(self.token)
        status, data = self.plane.answer(who, method, path, body, params)
        if status >= 400 and status not in tolerate:
            raise setup.StepError(self.step, f"{method} {path} -> HTTP {status}: {setup._short(data)}")
        return status, copy.deepcopy(data)

    def get(self, path, params=None, tolerate=()):
        return self.request("GET", path, params=params, tolerate=tolerate)

    def post(self, path, body=None, params=None, tolerate=(), headers=None):
        return self.request("POST", path, body=body, params=params, tolerate=tolerate)

    def patch(self, path, body=None, params=None, tolerate=()):
        return self.request("PATCH", path, body=body, params=params, tolerate=tolerate)

    def put(self, path, body=None, params=None, tolerate=()):
        return self.request("PUT", path, body=body, params=params, tolerate=tolerate)


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    path.write_text("OPENAI_API_KEY=sk-keep\nAPPROVER_USER=\nAPPROVER_PASSWORD=\n")
    monkeypatch.setattr(setup, "ENV_FILE", str(path))
    monkeypatch.setattr(setup, "ADMIN_USER", ADMIN)
    monkeypatch.setattr(setup, "APPROVER_USER", "approver")
    monkeypatch.setattr(setup, "APPROVER_PASSWORD", "")
    return path


def _run(plane, monkeypatch, skip_lifecycle=False):
    monkeypatch.setattr(setup, "Client", plane.client)
    admin = plane.client()
    _, resp = admin.post(setup.LOGIN_PATH, {"username": ADMIN, "password": "admin-pw", "tenant_id": "default"})
    admin.token = resp["access_token"]
    prov = setup.Provisioner.__new__(setup.Provisioner)
    prov.cp = prov.raw = admin
    prov.skip_lifecycle = skip_lifecycle
    prov.ids = {"demo_group_id": "rg-demo", "fraud_group_id": "rg-fraud"}
    prov.env = {}
    prov.contract_and_gate()
    return prov


def _decided_by_approver(plane):
    assert len(plane.contracts) == 2
    for c in plane.contracts.values():
        assert c["created_by"] == ADMIN
        assert c["approved_by"].lower() == "approver" and c["promoted_by"].lower() == "approver"
        assert c["status"] == "active" and c["self_approved"] is False


# --------------------------------------------------------------------------- #
# Why: the minter may not approve
# --------------------------------------------------------------------------- #
def test_minting_and_approving_as_the_same_person_is_refused(monkeypatch):
    """What setup did before 0.11.35's demo: the administrator approves its
    own draft. The Control Plane refuses it (403 self_approval_refused) and
    setup stops by name."""
    plane = ControlPlane()
    admin = plane.client()
    admin.token = plane.login({"username": ADMIN, "password": "admin-pw"})[1]["access_token"]
    _, minted = admin.post("/v1/admin/ai-systems/rg-fraud/contracts", {})
    prov = setup.Provisioner.__new__(setup.Provisioner)
    with pytest.raises(setup.StepError, match="refused as a self-approval .*HTTP 403"):
        prov.decide_contract(admin, "contract.fraud", minted["contract"], setup.FRAUD_OWNER)
    assert plane.contracts["c-rg-fraud-1"]["is_approved"] is False


# --------------------------------------------------------------------------- #
# The approver: missing, created
# --------------------------------------------------------------------------- #
def test_a_missing_approver_is_created_its_password_written_to_env_and_it_decides(env_file, monkeypatch, capsys):
    plane = ControlPlane()
    _run(plane, monkeypatch)
    created = [c for c in plane.calls if c[1:3] == ("POST", setup.ADMIN_USERS_PATH)]
    assert len(created) == 1
    body = created[0][3]
    assert body["username"] == "approver" and body["full_name"] == "Contract Approver"
    assert body["email"] == "approver@example.com" and body["tenant_id"] == setup.TENANT_ID
    assert "role_id" not in body  # the default role: Tenant Admin
    password = body["password"]
    assert len(password) >= 24
    text = env_file.read_text()
    assert f"APPROVER_PASSWORD={password}\n" in text and "OPENAI_API_KEY=sk-keep" in text
    assert text.count("APPROVER_PASSWORD=") == 1
    assert stat.S_IMODE(os.stat(env_file).st_mode) == 0o600
    _decided_by_approver(plane)
    assert plane.stages == {"rg-fraud": "active", "rg-demo": "active"}
    out = capsys.readouterr().out
    assert password not in out
    assert "written to brutor-demo-setup/.env as APPROVER_PASSWORD" in out


def test_a_missing_approver_takes_the_configured_password_and_env_is_not_rewritten(env_file, monkeypatch):
    monkeypatch.setattr(setup, "APPROVER_PASSWORD", "chosen-by-the-owner")
    before = env_file.read_text()
    plane = ControlPlane()
    _run(plane, monkeypatch)
    assert plane.users["approver"]["password"] == "chosen-by-the-owner"
    assert env_file.read_text() == before
    _decided_by_approver(plane)


# --------------------------------------------------------------------------- #
# The approver: exists (created in the console, as in the video)
# --------------------------------------------------------------------------- #
def test_an_existing_approver_with_its_password_is_used_as_it_is(env_file, monkeypatch):
    monkeypatch.setattr(setup, "APPROVER_PASSWORD", "video-pw")
    plane = ControlPlane(approver={"username": "Approver", "password": "video-pw"})  # case differs
    _run(plane, monkeypatch)
    assert [c for c in plane.writes(ADMIN) if c[2].startswith("/v1/admin/users")] == []
    _decided_by_approver(plane)


def test_an_existing_approver_without_a_password_stops_setup(env_file, monkeypatch):
    plane = ControlPlane(approver={"username": "approver", "password": "video-pw"})
    with pytest.raises(setup.StepError) as err:
        _run(plane, monkeypatch)
    assert err.value.step == "contract.approver"
    assert err.value.reason == ("admin user 'approver' already exists; put its password in APPROVER_PASSWORD "
                                "in brutor-demo-setup/.env")
    assert [c for c in plane.writes() if "/contracts/" in c[2]] == []
    assert "APPROVER_PASSWORD=\n" in env_file.read_text()


def test_an_existing_approver_with_a_wrong_password_stops_setup_and_is_not_reset(env_file, monkeypatch):
    monkeypatch.setattr(setup, "APPROVER_PASSWORD", "stale")
    plane = ControlPlane(approver={"username": "approver", "password": "video-pw"})
    with pytest.raises(setup.StepError, match="'approver' could not sign in .*APPROVER_PASSWORD") as err:
        _run(plane, monkeypatch)
    assert "stale" not in str(err.value)
    assert plane.users["approver"]["password"] == "video-pw"
    assert [c for c in plane.writes(ADMIN) if c[2].startswith("/v1/admin/users")] == []


def test_an_approver_without_the_permission_stops_setup_and_its_role_is_left(env_file, monkeypatch):
    monkeypatch.setattr(setup, "APPROVER_PASSWORD", "video-pw")
    plane = ControlPlane(approver={"username": "approver", "password": "video-pw",
                                   "permissions": ["resourcegroup:read"], "role_name": "Tenant Read-Only"})
    with pytest.raises(setup.StepError, match=f"does not hold {APPROVE}"):
        _run(plane, monkeypatch)
    assert [c for c in plane.writes() if c[1] == "PATCH" or "/approve" in c[2]] == []


def test_an_approver_with_a_second_factor_stops_setup(env_file, monkeypatch):
    monkeypatch.setattr(setup, "APPROVER_PASSWORD", "video-pw")
    plane = ControlPlane(approver={"username": "approver", "password": "video-pw", "totp_enabled": True})
    with pytest.raises(setup.StepError, match="has a second factor enrolled.*never works around"):
        _run(plane, monkeypatch)
    assert [c for c in plane.calls if c[0] is None and c[3].get("username") == "approver"] == []


def test_a_second_factor_asked_at_sign_in_stops_setup(env_file, monkeypatch):
    monkeypatch.setattr(setup, "APPROVER_PASSWORD", "video-pw")
    plane = ControlPlane(approver={"username": "approver", "password": "video-pw"})
    _real_login = plane.login
    plane.login = lambda body: ((200, {"requires_2fa": True, "temp_token": "t"})
                                if body["username"] == "approver" else _real_login(body))
    with pytest.raises(setup.StepError, match="has a second factor enrolled"):
        _run(plane, monkeypatch)


def test_a_tenant_that_requires_a_second_factor_stops_setup(env_file, monkeypatch):
    monkeypatch.setattr(setup, "APPROVER_PASSWORD", "video-pw")
    plane = ControlPlane(approver={"username": "approver", "password": "video-pw"})
    _real_login = plane.login
    plane.login = lambda body: ((200, {"requires_2fa_enrollment": True, "temp_token": "t"})
                                if body["username"] == "approver" else _real_login(body))
    with pytest.raises(setup.StepError, match="must enrol a second factor"):
        _run(plane, monkeypatch)


def test_the_administrator_cannot_be_the_approver(env_file, monkeypatch):
    monkeypatch.setattr(setup, "APPROVER_USER", "Admin")
    with pytest.raises(setup.StepError, match="also APPROVER_USER"):
        _run(ControlPlane(), monkeypatch)


def test_any_other_refusal_of_a_decision_is_named(env_file, monkeypatch):
    monkeypatch.setattr(setup, "APPROVER_PASSWORD", "video-pw")
    plane = ControlPlane(approver={"username": "approver", "password": "video-pw"})
    real = plane.answer

    def refuse_promote(who, method, path, body, params):
        if path.endswith("/promote"):
            plane.calls.append((who, method, path, body))
            return 409, {"detail": "replay required"}
        return real(who, method, path, body, params)

    plane.answer = refuse_promote
    with pytest.raises(setup.StepError, match=r"approver: POST /v1/admin/contracts/c-rg-fraud-1/promote -> HTTP 409"):
        _run(plane, monkeypatch)


# --------------------------------------------------------------------------- #
# Idempotency and --skip-lifecycle
# --------------------------------------------------------------------------- #
def test_a_second_run_reuses_the_approver(env_file, monkeypatch):
    plane = ControlPlane()
    _run(plane, monkeypatch)
    password = plane.users["approver"]["password"]
    # The next run reads the written .env (demo.sh exports it; setup loads it).
    assert f"APPROVER_PASSWORD={password}" in env_file.read_text()
    monkeypatch.setattr(setup, "APPROVER_PASSWORD", password)
    plane.calls.clear()
    _run(plane, monkeypatch)  # unchanged: contracts active, nobody signs in as the approver
    assert [c for c in plane.calls if c[2] == setup.ADMIN_USERS_PATH] == []
    assert len(plane.contracts) == 2
    # A configuration change: a new draft, decided by the same approver, never re-created.
    plane.changed = {"rg-demo": True}
    plane.calls.clear()
    _run(plane, monkeypatch)
    assert [c for c in plane.calls if c[1:3] == ("POST", setup.ADMIN_USERS_PATH)] == []
    assert plane.contracts["c-rg-demo-2"]["approved_by"] == "approver"
    assert plane.contracts["c-rg-demo-2"]["status"] == "active"
    assert len([u for u in plane.users if u == "approver"]) == 1


def test_skip_lifecycle_touches_no_account_and_no_contract(env_file, monkeypatch):
    plane = ControlPlane()
    _run(plane, monkeypatch, skip_lifecycle=True)
    assert [c for c in plane.calls if c[2] != setup.LOGIN_PATH] == []


def test_the_plan_names_the_approver(capsys):
    setup.dry_run(residency=False, skip_lifecycle=False)
    plan = capsys.readouterr().out
    assert "approve and promote as approver" in plan and "self" not in plan.split("14. contract_and_gate")[0][-10:]
    setup.dry_run(residency=False, skip_lifecycle=True)
    assert "14. contract_and_gate: skipped (--skip-lifecycle)" in capsys.readouterr().out


# --------------------------------------------------------------------------- #
# .env writing
# --------------------------------------------------------------------------- #
def test_set_env_value_replaces_the_line_and_keeps_the_rest(tmp_path):
    path = tmp_path / ".env"
    path.write_text("# comment\nA=1\nexport APPROVER_PASSWORD=old\nB=2\n")
    setup.set_env_value(str(path), "APPROVER_PASSWORD", "new")
    assert path.read_text() == "# comment\nA=1\nAPPROVER_PASSWORD=new\nB=2\n"
    fresh = tmp_path / "none" / ".env"
    fresh.parent.mkdir()
    setup.set_env_value(str(fresh), "APPROVER_PASSWORD", "x")
    assert fresh.read_text() == "APPROVER_PASSWORD=x\n"
    assert stat.S_IMODE(os.stat(fresh).st_mode) == 0o600


def test_the_example_env_names_the_approver_with_no_password():
    values = dict(line.split("=", 1) for line in open(os.path.join(setup.HERE, ".env.example")).read().splitlines()
                  if line[:1].isupper() and "=" in line)
    assert values["APPROVER_USER"] == "" and values["APPROVER_PASSWORD"] == ""


# --------------------------------------------------------------------------- #
# verify.py: the active contract was approved by a second person
# --------------------------------------------------------------------------- #
def _listing(**active):
    return {"contracts": [{"version": 1, "status": "superseded", "created_by": "admin", "approved_by": "admin",
                           "self_approved": True},
                          {"version": 2, "status": "active", "created_by": "admin", **active}]}


@pytest.mark.parametrize("active,good,words", [
    ({"approved_by": "approver", "self_approved": False}, True, "approved by approver (four eyes)"),
    ({"approved_by": "admin", "self_approved": True}, False, "(self-approved)"),
    ({"approved_by": "admin", "self_approved": False}, False, "(no second person)"),
    ({"approved_by": "anna", "self_approved": False}, True, "approved outside setup"),
])
def test_verify_judges_the_active_contracts_approval(active, good, words):
    ok, text = verify.judge_contract_approval(_listing(**active))
    assert ok is good and words in text and text.startswith("v2 minted by admin")


def test_verify_reads_both_systems_from_a_real_setup_run(env_file, monkeypatch):
    plane = ControlPlane()
    _run(plane, monkeypatch)
    for gid in SYSTEMS:
        _, listed = plane.client().plane.answer(ADMIN, "GET", f"/v1/admin/ai-systems/{gid}/contracts", None, None)
        assert verify.judge_contract_approval(listed)[0] is True
