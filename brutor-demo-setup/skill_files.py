"""Reads the affordability skill's files the way the admin API takes them.

The skill is an Agent Skills directory: `SKILL.md` carries the six fields of the
specification (name, description, license, compatibility, metadata,
allowed-tools) and the instructions; the product's own settings (version,
disclosure mode, risk classes, gateway tags) sit in `brutor.skill.yaml`. The
admin API takes the SKILL.md BODY (no frontmatter) as `skill_md_content` and
refuses a body that starts with frontmatter, so setup.py splits the file here.

Only the small YAML subset these two files use is read (flat scalars, one level
of nested mapping, block or inline lists); anything else raises, so a file edited
beyond that subset fails loudly instead of being half-read. The product's own
parser (control-plane `agent_skill_format`) is the authority; the test in
tests/test_skill_files.py keeps this reader and the files in step.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Tuple

SPEC_FIELDS = ("name", "description", "license", "compatibility", "metadata", "allowed-tools")
SIDECAR_FORMAT = "brutor.skill/1"


class SkillFileError(ValueError):
    pass


def split_frontmatter(text: str) -> Tuple[str, str]:
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != "---":
        raise SkillFileError("SKILL.md does not start with a frontmatter line '---'")
    offset = len(lines[0])
    for line in lines[1:]:
        if line.rstrip("\r\n") == "---":
            return text[len(lines[0]):offset], text[offset + len(line):]
        offset += len(line)
    raise SkillFileError("SKILL.md's frontmatter is not closed by a line '---'")


def _scalar(raw: str) -> Any:
    raw = raw.strip()
    if raw.startswith("["):
        if not raw.endswith("]"):
            raise SkillFileError(f"unclosed inline list: {raw}")
        inner = raw[1:-1].strip()
        return [_scalar(p) for p in inner.split(",")] if inner else []
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        return raw[1:-1]
    if raw[:1] in "&*!|>{%@`" or ": " in raw or " #" in raw:
        raise SkillFileError(f"outside the subset this reader takes: {raw}")
    return raw


def parse_yaml_subset(text: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    parent = None  # the key a nested block belongs to
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        body = line.strip()
        if indent == 0:
            m = re.fullmatch(r"([A-Za-z0-9_-]+):(?:\s+(.*))?", body)
            if not m:
                raise SkillFileError(f"line {number}: not 'key: value'")
            key, value = m.group(1), m.group(2)
            if key in out:
                raise SkillFileError(f"line {number}: duplicate key {key}")
            if value is None or value == "":
                out[key] = None
                parent = key
            else:
                out[key] = _scalar(value)
                parent = None
        else:
            if parent is None:
                raise SkillFileError(f"line {number}: indented line with no parent key")
            if body.startswith("- "):
                if out[parent] is None:
                    out[parent] = []
                if not isinstance(out[parent], list):
                    raise SkillFileError(f"line {number}: list item in a mapping")
                out[parent].append(_scalar(body[2:]))
            else:
                m = re.fullmatch(r"([A-Za-z0-9_-]+):\s+(.*)", body)
                if not m:
                    raise SkillFileError(f"line {number}: not 'key: value'")
                if out[parent] is None:
                    out[parent] = {}
                if not isinstance(out[parent], dict):
                    raise SkillFileError(f"line {number}: mapping entry in a list")
                out[parent][m.group(1)] = _scalar(m.group(2))
    return out


def read_skill_md(text: str) -> Tuple[Dict[str, Any], str]:
    """(the frontmatter fields, the body) of a SKILL.md."""
    front, body = split_frontmatter(text)
    fields = parse_yaml_subset(front)
    unknown = sorted(set(fields) - set(SPEC_FIELDS))
    if unknown:
        raise SkillFileError(f"frontmatter keys outside the specification: {unknown}")
    return fields, body


def read_sidecar(text: str) -> Dict[str, Any]:
    data = parse_yaml_subset(text)
    if next(iter(data), None) != "format" or data["format"] != SIDECAR_FORMAT:
        raise SkillFileError(f"brutor.skill.yaml must begin with 'format: {SIDECAR_FORMAT}'")
    return data


def create_payload(skill_md: str, sidecar: str) -> Dict[str, Any]:
    """The body of POST /v1/admin/agent-skills for this skill."""
    fields, body = read_skill_md(skill_md)
    settings = read_sidecar(sidecar)
    payload: Dict[str, Any] = {
        "name": fields["name"],
        "description": fields["description"],
        "skill_md_content": body,
        "version": settings["version"],
        "disclosure_mode": settings.get("disclosure_mode", "progressive"),
    }
    for field in ("license", "compatibility", "metadata"):
        if field in fields:
            payload[field] = fields[field]
    if "allowed-tools" in fields:
        payload["allowed_tools"] = fields["allowed-tools"]
    if settings.get("risk_classes") is not None:
        payload["risk_classes"] = settings["risk_classes"]
    if settings.get("gateway"):
        payload["gateway_config"] = settings["gateway"]
    return payload


#: A file line of the content manifest (format 2): kind, then this many fields, then the path
#: (last on its line, so it may hold spaces): `script <sha256> <length> <LANGUAGE> <MODE> <attrs>
#: <path>`, `resource <sha256> <length> <attrs> <path>`, `asset <sha256> <length> <ENCODING>
#: <attrs> <path>`.
_MANIFEST_FILE_FIELDS = {"script": 4, "resource": 2, "asset": 3}


def manifest_files(manifest: str) -> Dict[str, str]:
    """{path: SHA-256 of the file's bytes} of every script, resource and asset a stored
    version's content manifest lists (GET /v1/admin/agent-skills/{id}?include_content=true,
    `content_manifest`). Raises SkillFileError for a file line it cannot read."""
    files: Dict[str, str] = {}
    for line in manifest.splitlines():
        kind, _, rest = line.partition(" ")
        if kind not in _MANIFEST_FILE_FIELDS:
            continue
        parts = rest.split(" ", _MANIFEST_FILE_FIELDS[kind] + 1)
        if len(parts) != _MANIFEST_FILE_FIELDS[kind] + 2 or not re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            raise SkillFileError(f"a {kind} line of the content manifest is not readable: {line[:120]}")
        files[parts[-1]] = parts[0]
    return files
