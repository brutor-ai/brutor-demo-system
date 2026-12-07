"""setup.py step 7: a tolerated "already there" answer passes only when the skill
read back holds the state; a real refusal fails the step with its status and code."""

import hashlib
import os

import pytest

import setup
import skill_files

SID = "skill-1"
GID = "rg-demo"
BASE = f"/v1/admin/agent-skills/{SID}"


def _sha(rel):
    with open(os.path.join(setup.SKILL_DIR, rel), "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


#: What setup.py uploads, by the file name it gives each file: the files of the skill directory.
UPLOADED = {"affordability.py": _sha("scripts/affordability.py"), "policy.md": _sha("references/policy.md")}


def manifest(files):
    """A content manifest (format 2) holding `files` ({path: sha256}): a script for a .py, else a resource."""
    lines = ["brutor-skill-manifest 2", "field name 00 1", "risk_classes none", "skill_md 11 3", "sidecar 22 3"]
    lines += [f"script {sha} 10 PYTHON SANDBOX 33 {path}" for path, sha in sorted(files.items()) if path.endswith(".py")]
    lines += [f"resource {sha} 10 44 {path}" for path, sha in sorted(files.items()) if not path.endswith(".py")]
    return "\n".join(lines + ["bundle sha256:" + "5" * 64]) + "\n"


class FakeCP:
    """Routes are (method, path) -> (status, body); `skill` is the stored state. `files` is
    what the stored version's manifest lists (default: what setup uploads)."""

    def __init__(self, scripts=(), resources=(), status="draft", groups=(), answers=None, files=None, content_hash=None):
        self.scripts, self.resources, self.status, self.groups = list(scripts), list(resources), status, list(groups)
        self.answers = answers or {}
        self.manifest = manifest(UPLOADED if files is None else files)
        self.content_hash = content_hash or hashlib.sha256(self.manifest.encode("utf-8")).hexdigest()
        self.step = ""
        self.calls = []

    def request(self, method, path, body=None, params=None, tolerate=(), headers=None):
        self.calls.append((method, path))
        status, data = self.answers.get((method, path)) or self._default(method, path, body)
        if status >= 400 and status not in tolerate:
            raise setup.StepError(self.step, f"{method} {path} -> HTTP {status}")
        return status, data

    def get(self, path, params=None, tolerate=()):
        return self.request("GET", path, tolerate=tolerate)

    def post(self, path, body=None, params=None, tolerate=(), headers=None):
        return self.request("POST", path, body=body, tolerate=tolerate)

    def _default(self, method, path, body):
        if (method, path) == ("GET", "/v1/admin/agent-skills"):
            return 200, {"skills": [{"id": SID, "name": setup.SKILL_NAME}]}
        if (method, path) == ("GET", BASE):
            fixed = self.status != "draft"
            return 200, {"skill": {"id": SID, "status": self.status, "group_ids": self.groups,
                                   "content_hash": self.content_hash if fixed else None,
                                   "content_manifest": self.manifest if fixed else None}}
        if (method, path) == ("GET", f"{BASE}/scripts"):
            return 200, {"scripts": [{"filename": f} for f in self.scripts], "total": len(self.scripts)}
        if (method, path) == ("GET", f"{BASE}/resources"):
            return 200, {"resources": [{"filename": f} for f in self.resources], "total": len(self.resources)}
        if (method, path) == ("POST", f"{BASE}/scripts"):
            self.scripts.append(body["filename"])
            return 201, {"id": "s"}
        if (method, path) == ("POST", f"{BASE}/resources"):
            self.resources.append(body["filename"])
            return 201, {"id": "r"}
        if (method, path) == ("POST", f"{BASE}/validate"):
            return 200, {"valid": True, "errors": []}
        if (method, path) == ("POST", f"{BASE}/publish"):
            self.status = "published"
            return 200, {"skill": {}}
        if (method, path) == ("POST", f"{BASE}/groups"):
            self.groups = [GID]
            return 200, {"skill": {}}
        raise AssertionError((method, path))


def run(cp):
    prov = setup.Provisioner.__new__(setup.Provisioner)
    prov.cp = prov.raw = cp
    prov.ids = {"demo_group_id": GID}
    prov.env = {}
    cp.step = "skill"
    prov.skill()
    return prov


def test_a_fresh_skill_is_attached_validated_published_and_bound():
    cp = FakeCP()
    run(cp)
    assert cp.scripts == ["affordability.py"] and cp.resources == ["policy.md"]
    assert cp.status == "published" and cp.groups == [GID]


def test_rerun_on_a_published_skill_passes_on_409_and_400():
    cp = FakeCP(scripts=["affordability.py"], resources=["policy.md"], status="published", groups=[GID], answers={
        ("POST", f"{BASE}/scripts"): (409, {"detail": {"code": "agent_skill_version_locked", "message": "fixed"}}),
        ("POST", f"{BASE}/resources"): (400, {"detail": "Resource 'policy.md' already exists for this skill"}),
        ("POST", f"{BASE}/publish"): (409, {"detail": "Cannot publish skill in 'published' status."}),
    })
    run(cp)


def test_a_422_publish_refusal_with_the_skill_not_published_fails():
    cp = FakeCP(answers={("POST", f"{BASE}/publish"): (422, {"detail": {"code": "skill_invalid", "message": "bad"}})})
    with pytest.raises(setup.StepError) as exc:
        run(cp)
    assert "422" in str(exc.value) and "publish" in str(exc.value)


def test_a_409_publish_with_the_skill_still_a_draft_fails_with_the_refusal_text():
    cp = FakeCP(answers={("POST", f"{BASE}/publish"): (409, {"detail": "Cannot publish: description missing"})})
    with pytest.raises(setup.StepError) as exc:
        run(cp)
    assert "409" in str(exc.value) and "description missing" in str(exc.value)


def test_a_400_on_scripts_with_the_script_absent_fails():
    cp = FakeCP(answers={("POST", f"{BASE}/scripts"): (400, {"detail": "invalid script"})})
    with pytest.raises(setup.StepError) as exc:
        run(cp)
    assert "skill.script" in str(exc.value) and "400" in str(exc.value) and "invalid script" in str(exc.value)


def test_a_409_on_resources_with_the_resource_absent_fails_with_the_code():
    cp = FakeCP(scripts=["affordability.py"], answers={
        ("POST", f"{BASE}/resources"): (409, {"detail": {"code": "agent_skill_version_locked", "message": "fixed"}})})
    with pytest.raises(setup.StepError) as exc:
        run(cp)
    assert "skill.resource" in str(exc.value) and "agent_skill_version_locked" in str(exc.value)


def test_a_validation_that_finds_errors_fails():
    cp = FakeCP(answers={("POST", f"{BASE}/validate"): (200, {"valid": False, "errors": ["no description"]})})
    with pytest.raises(setup.StepError, match="no description"):
        run(cp)


def test_a_group_assignment_the_skill_does_not_show_fails():
    cp = FakeCP()
    cp._default_groups = cp._default

    def default(method, path, body):
        if (method, path) == ("POST", f"{BASE}/groups"):
            return 200, {"skill": {}}
        return cp._default_groups(method, path, body)
    cp._default = default
    with pytest.raises(setup.StepError, match="skill.groups"):
        run(cp)


def test_setup_records_the_content_hash_of_what_it_published():
    prov = run(FakeCP())
    cp_hash = hashlib.sha256(manifest(UPLOADED).encode("utf-8")).hexdigest()
    assert prov.env["SKILL_ID"] == SID and prov.env["SKILL_CONTENT_HASH"] == cp_hash


def test_a_409_rerun_on_a_published_version_with_other_content_fails():
    """Every write answered 409/400 and the skill is published, but not with the files setup
    uploads (an earlier version of the script): the step fails and records no hash."""
    cp = FakeCP(scripts=["affordability.py"], resources=["policy.md"], status="published", groups=[GID],
                files={**UPLOADED, "affordability.py": "f" * 64}, answers={
                    ("POST", f"{BASE}/scripts"): (409, {"detail": {"code": "agent_skill_version_locked"}}),
                    ("POST", f"{BASE}/resources"): (400, {"detail": "Resource 'policy.md' already exists"}),
                    ("POST", f"{BASE}/publish"): (409, {"detail": "Cannot publish skill in 'published' status."}),
                })
    prov = setup.Provisioner.__new__(setup.Provisioner)
    prov.cp = prov.raw = cp
    prov.ids, prov.env = {"demo_group_id": GID}, {}
    cp.step = "skill"
    with pytest.raises(setup.StepError) as exc:
        prov.skill()
    assert "skill.content" in str(exc.value) and "affordability.py" in str(exc.value)
    assert "SKILL_CONTENT_HASH" not in prov.env


def test_a_published_version_with_a_file_setup_does_not_upload_fails():
    with pytest.raises(setup.StepError, match="extra.md"):
        run(FakeCP(files={**UPLOADED, "extra.md": "e" * 64}))


def test_a_content_hash_that_is_not_the_manifest_s_fails():
    with pytest.raises(setup.StepError, match="skill.content"):
        run(FakeCP(content_hash="0" * 64))


def test_manifest_files_reads_scripts_resources_and_assets_by_path():
    text = manifest({"a.py": "1" * 64, "dir/b c.md": "2" * 64}) .replace(
        "bundle", "asset " + "3" * 64 + " 5 base64 66 img/x.png\nbundle")
    assert skill_files.manifest_files(text) == {"a.py": "1" * 64, "dir/b c.md": "2" * 64, "img/x.png": "3" * 64}
