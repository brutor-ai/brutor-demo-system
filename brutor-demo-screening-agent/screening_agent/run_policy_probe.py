"""The run-policy scenes, observed at the running gateway.

    docker compose --profile agent exec screening-agent \
        python -m screening_agent.run_policy_probe --scene skip_kyc --json

Run inside the screening agent's container (verify.py does it), with the agent's
own credential. One scene is one run (opened, stepped by handle, ended
`cancelled`) of scripted calls to the credit bureau MCP server:

    normal           verify A, report A
    skip_kyc         report A (no verification first)
    other_applicant  verify A, report B
    invalidated      verify A (verified), verify A (a failed check), report A

The run declares both applicants in its data scope (`applicant=A,B`) in every
scene, so a refusal of the report for B comes from the run policy, not from the
data scope. The probe judges nothing: it reports each call's status, whether the
MCP result is an error, its text, the `Brutor-Run-Requirement` header and the
`run_requirement` member, and verify.py judges them against the rule setup.py
declared. The calls are the bureau's mock lookups on two demo applicants. No
token, proof or handle is printed. Exit status: 0 observed, 2 the probe could not run.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Any, Callable

import httpx

from .config import Settings
from .credential import CredentialError
from .gateway import RUN_ID_HEADER, RUNS_PATH, install_handle_redactor, is_handle
from .probe import parse_body
from .run_probe import SignedClient, _headers, _tools_call

KYC_TOOL = "bureau_verify_identity"
REPORT_TOOL = "bureau_get_report"
APPLICANT_A = "CUST-483920"
APPLICANT_B = "CUST-483921"
END_STATE = "cancelled"
REQUIREMENT_HEADER = "brutor-run-requirement"
SCOPE_HEADER = "X-Brutor-Run-Scope"

#: (tool, applicant, valid): `valid` False is a verification the bureau fails (invalid input).
SCENES: dict[str, list[tuple[str, str, bool]]] = {
    "normal": [(KYC_TOOL, APPLICANT_A, True), (REPORT_TOOL, APPLICANT_A, True)],
    "skip_kyc": [(REPORT_TOOL, APPLICANT_A, True)],
    "other_applicant": [(KYC_TOOL, APPLICANT_A, True), (REPORT_TOOL, APPLICANT_B, True)],
    "invalidated": [(KYC_TOOL, APPLICANT_A, True), (KYC_TOOL, APPLICANT_A, False), (REPORT_TOOL, APPLICANT_A, True)],
}


def kyc_arguments(applicant: str, valid: bool) -> dict[str, str]:
    return {"applicant_id": applicant, "full_name": "Pat Example",
            "date_of_birth": "1985-04-12" if valid else "not-a-date"}


def _arguments(tool: str, applicant: str, valid: bool) -> dict[str, str]:
    return kyc_arguments(applicant, valid) if tool == KYC_TOOL else {"applicant_id": applicant}


def _rpc(raw: bytes) -> Any:
    """The JSON-RPC message of an answer: plain JSON or the last `data:` event."""
    body = parse_body(raw)
    if isinstance(body, str):
        for line in reversed(body.splitlines()):
            if line.startswith("data:"):
                try:
                    return json.loads(line[5:].strip())
                except ValueError:
                    return None
    return body


def _record(tool: str, applicant: str, answer: httpx.Response) -> dict[str, Any]:
    message = _rpc(answer.content)
    message = message if isinstance(message, dict) else {}
    result = message.get("result") if isinstance(message.get("result"), dict) else {}
    error = message.get("error") if isinstance(message.get("error"), dict) else {}
    content = result.get("content") if isinstance(result.get("content"), list) else []
    text = next((c.get("text") for c in content if isinstance(c, dict) and isinstance(c.get("text"), str)), None)
    if text is None:
        text = " ".join(str(v) for v in (error.get("code"), error.get("message")) if v) or None
    structured = result.get("structuredContent") if isinstance(result.get("structuredContent"), dict) else {}
    member = structured.get("run_requirement") or error.get("run_requirement")
    return {"tool": tool, "applicant": applicant, "status": answer.status_code,
            "is_error": result.get("isError") is True, "text": text,
            "header": answer.headers.get(REQUIREMENT_HEADER),
            "run_requirement": member if isinstance(member, dict) else None}


def observe(settings: Settings, scene: str, signed: Any = None,
            signed_factory: Callable[[Settings], Any] | None = None) -> dict[str, Any]:
    if scene not in SCENES:
        raise ValueError(f"unknown scene {scene!r}: one of {', '.join(SCENES)}")
    base = settings.gateway_url.rstrip("/")
    url = f"{base}/v1/proxy/mcp/{settings.bureau_mcp_server_id}"
    out: dict[str, Any] = {"probe": "screening_agent.run_policy_probe", "scene": scene, "root": None, "calls": []}
    try:
        signed = signed or (signed_factory or SignedClient)(settings)
    except (CredentialError, ValueError) as exc:
        out["error"] = f"no credential: {type(exc).__name__}: {exc}"
        return out
    client: httpx.Client = signed.client
    scope = f"applicant={APPLICANT_A},{APPLICANT_B}"
    handle: str | None = None
    try:
        try:
            opened = client.post(f"{base}{RUNS_PATH}", headers=_headers(settings))
            handle = opened.headers.get(RUN_ID_HEADER)
            body = parse_body(opened.content)
            if opened.status_code != 201 or not is_handle(handle):
                out["error"] = f"the run did not open (HTTP {opened.status_code})"
                return out
            root = body.get("root_task_id") if isinstance(body, dict) else None
            out["root"] = root if isinstance(root, str) else None
            for number, (tool, applicant, valid) in enumerate(SCENES[scene], start=1):
                answer = client.post(
                    url, json=_tools_call(settings, tool, _arguments(tool, applicant, valid)),
                    headers=_headers(settings, **{RUN_ID_HEADER: handle, SCOPE_HEADER: scope,
                                                  "X-Brutor-Step-Id": f"run_policy_{scene}_{number}",
                                                  "X-Brutor-Step-Name": f"Run policy scene: {scene}"}))
                record = _record(tool, applicant, answer)
                out["calls"].append(record)
                fresh = answer.headers.get(RUN_ID_HEADER)
                handle = fresh if is_handle(fresh) else handle
                if (answer.status_code != 200 or record["is_error"]) and number < len(SCENES[scene]):
                    break  # an earlier step refused: the scene never got going
            client.post(f"{base}{RUNS_PATH}/{handle}/end", json={"state": END_STATE}, headers=_headers(settings))
        except (CredentialError, httpx.HTTPError) as exc:
            out["error"] = f"{scene}: {type(exc).__name__}: {exc}"
    finally:
        signed.close()
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="screening_agent.run_policy_probe", description=__doc__.split("\n\n")[0])
    parser.add_argument("--scene", required=True, choices=sorted(SCENES), help="the scene to run")
    parser.add_argument("--json", action="store_true", help="print one JSON document")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s %(message)s")
    install_handle_redactor()
    try:
        settings = Settings.from_env()
    except ValueError as exc:
        print(f"run_policy_probe: {exc}", file=sys.stderr)
        return 2
    if not settings.spiffe_endpoint_socket or not settings.bureau_mcp_server_id:
        print("run_policy_probe: needs the agent's Workload API and BUREAU_MCP_SERVER_ID (run setup.py)", file=sys.stderr)
        return 2
    doc = observe(settings, args.scene)
    print(json.dumps(doc) if args.json else json.dumps(doc, indent=2))
    return 2 if doc.get("error") else 0


if __name__ == "__main__":
    sys.exit(main())
