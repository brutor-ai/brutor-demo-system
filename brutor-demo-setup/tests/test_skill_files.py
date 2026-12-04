"""The affordability skill is a conforming Agent Skills directory and setup.py
posts it the way the admin API takes it (body without frontmatter, string
compatibility, sidecar settings as API fields)."""

import os

import pytest

import skill_files

SKILL_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                         "brutor-demo-affordability-skill", "affordability-check")


def _read(name):
    with open(os.path.join(SKILL_DIR, name), encoding="utf-8") as fh:
        return fh.read()


def test_directory_name_is_the_skill_name():
    fields, _ = skill_files.read_skill_md(_read("SKILL.md"))
    assert fields["name"] == os.path.basename(SKILL_DIR) == "affordability-check"


def test_frontmatter_holds_only_specification_fields():
    fields, body = skill_files.read_skill_md(_read("SKILL.md"))
    assert set(fields) <= set(skill_files.SPEC_FIELDS)
    assert isinstance(fields["compatibility"], str) and len(fields["compatibility"]) <= 500
    assert all(isinstance(k, str) and isinstance(v, str) for k, v in fields["metadata"].items())
    assert not body.lstrip().startswith("---")


def test_create_payload_sends_the_body_and_the_sidecar_settings():
    payload = skill_files.create_payload(_read("SKILL.md"), _read("brutor.skill.yaml"))
    assert not payload["skill_md_content"].lstrip().startswith("---")
    assert payload["skill_md_content"].lstrip().startswith("# Affordability Check")
    assert payload["version"] == "1.0.0"
    assert payload["gateway_config"]["tags"]
    assert isinstance(payload["compatibility"], str)
    assert "allowed_tools" not in payload or isinstance(payload["allowed_tools"], str)


def test_sidecar_must_begin_with_its_format():
    with pytest.raises(skill_files.SkillFileError):
        skill_files.read_sidecar('version: "1.0.0"\nformat: brutor.skill/1\n')


@pytest.mark.parametrize("extra", ["version: 1.0.0", "tags: [a]"])
def test_unknown_top_level_key_refused(extra):
    text = _read("SKILL.md").replace("license:", extra + "\nlicense:", 1)
    with pytest.raises(skill_files.SkillFileError):
        skill_files.read_skill_md(text)
