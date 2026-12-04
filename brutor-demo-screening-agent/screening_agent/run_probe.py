"""The run-identity scene, checked against the running gateway.

    docker compose --profile agent exec screening-agent python -m screening_agent.run_probe

Run inside the screening agent's container (verify.py does it), with the
container's own SPIRE Workload API and the agent's own DPoP credential. One run
of the Demo System, opened, stepped across a credential refresh and ended, and
one protected action without a handle, and one system tool the agent holds no
grant for. Seven checks, each judged from what the gateway answered:

    run_opened              POST /v1/runs: 201, Cache-Control no-store, the handle
                            in X-Brutor-Run-Id and as the body's `run`, opened_by
                            `api`, a 26-character root
    first_step              a read-only call of the run (applications_list_pending,
                            limit 1, an unscoped tool) echoing the opening's
                            handle: 200, and a fresh handle back
    token_refreshed         the agent's credential is dropped and made again: a
                            fresh JWT-SVID from the Workload API, exchanged for a
                            new DPoP-bound token with a new key (the token the next
                            request carries differs from the first one; compared
                            by digest, never printed)
    same_run_after_refresh  the same read echoing the latest handle under the new
                            token: 200 (the principal is the agent, not the token)
    run_ended               POST /v1/runs/{handle}/end, state `cancelled` (a probe
                            run is no task): 200 and the root of the opening, so
                            both steps and the refresh are one run
    protected_without_handle applications_get with no run header: 428
                            RUN_CONTEXT_REQUIRED, `Brutor-Run-Context: required`,
                            reason `protected_action` (the Demo System enforces its
                            data scope and requires run continuity for protected
                            actions; setup.py sets both)
    ungranted_system_tool   skills__read_resource on the Agent Skills system server,
                            which setup.py grants the agent no mcp_tool grant for:
                            403 agent_not_authorized (a system server's tools are
                            granted like any MCP tool; default deny)

verify.py then reads the run back from the Control Plane: one run, both steps
joined by handle, one principal (`credential_mixed` false).

Prints one line per check, or with `--json` one JSON document with the run's
`root`. `--emit-handle` adds the run's last handle to the JSON, for verify.py
to hand to the fraud screener's run_probe on its standard input (the
stolen-handle check); never use it at a terminal. Exit status: 0 every check
met, 1 a check not met, 2 the probe could not run (settings). No token, proof
or handle is printed otherwise, and the handle redactor is on the log.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import sys
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Mapping

import httpx

from .config import Settings
from .credential import CredentialError, DpopToken
from .gateway import (
    RUN_CONTEXT_HEADER,
    RUN_ID_HEADER,
    RUNS_PATH,
    install_handle_redactor,
    is_handle,
)
from .identity import MCP_CLIENT_INFO_META_KEY, current_release
from .probe import contains_code, find_member, parse_body

STEP_ID = "run_identity_probe"
PROTECTED_TOOL = "applications_get"
READ_TOOL = "applications_list_pending"
PROBE_APPLICATION = "APP-RUN-PROBE"
PROBE_END_STATE = "cancelled"
ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
CONTEXT_REQUIRED = "RUN_CONTEXT_REQUIRED"


@dataclass
class Check:
    name: str
    expected: str
    met: bool
    observed: str
    run_id: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)


class SignedClient:
    """The agent's credential as the probe drives it: an httpx client signed by
    it, and a refresh that drops the credential so the next request is made with
    a new one. Tests pass their own."""

    def __init__(self, settings: Settings, dpop: DpopToken | None = None):
        self.settings = settings
        self.dpop = dpop or DpopToken(settings.gateway_url, public_url=settings.gateway_public_url,
                                      audience=settings.workload_audience)
        self.client = httpx.Client(timeout=settings.http_timeout_seconds, auth=self.dpop.httpx_auth(),
                                   follow_redirects=False)

    def refresh(self) -> None:
        """A fresh JWT-SVID, a new token exchange and a new key: what the agent
        does when its token nears expiry, forced now."""
        self.dpop.auth().invalidate()

    def close(self) -> None:
        self.client.close()


def token_digest(request: httpx.Request | None) -> str | None:
    """A digest of the credential a request carried (its Authorization value)."""
    value = request.headers.get("authorization") if request is not None else None
    return hashlib.sha256(value.encode()).hexdigest() if value else None


# --------------------------------------------------------------------------- #
# Judging the answers
# --------------------------------------------------------------------------- #
def judge_opened(status: int, headers: Mapping[str, str], body: Any) -> tuple[bool, str, str | None, str | None]:
    """(met, observed, handle, root) for the answer to POST /v1/runs."""
    handle = headers.get(RUN_ID_HEADER)
    body = body if isinstance(body, Mapping) else {}
    root = body.get("root_task_id") if isinstance(body.get("root_task_id"), str) else None
    problems = []
    if status != 201:
        problems.append(f"HTTP {status}")
    if not is_handle(handle):
        problems.append("no run handle in X-Brutor-Run-Id")
    elif body.get("run") != handle:
        problems.append("the body's run is not the header's handle")
    if body.get("opened_by") != "api":
        problems.append(f"opened_by {body.get('opened_by')!r}")
    if not (root and ULID_RE.fullmatch(root)):
        problems.append("no 26-character root")
    if "no-store" not in (headers.get("cache-control") or ""):
        problems.append("not Cache-Control: no-store")
    met = not problems
    observed = (f"HTTP 201, a run handle, root {root}, opened_by api, AI System {body.get('ai_system_id') or '-'}"
                if met else "; ".join(problems))
    return met, observed, handle if is_handle(handle) else None, root


def judge_step(status: int, headers: Mapping[str, str], sent: str | None) -> tuple[bool, str, str | None]:
    """(met, observed, the new handle) for a step that echoed `sent`."""
    handle = headers.get(RUN_ID_HEADER)
    problems = []
    if status != 200:
        problems.append(f"HTTP {status}")
    if not is_handle(handle):
        problems.append("no run handle back")
    elif handle == sent:
        problems.append("the same handle back (every answer issues a fresh one)")
    met = not problems
    return met, ("HTTP 200 with a fresh handle" if met else "; ".join(problems)), handle if is_handle(handle) else None


def judge_refresh(before: str | None, after: str | None) -> tuple[bool, str]:
    if not before or not after:
        return False, "the requests carried no credential to compare"
    if before == after:
        return False, "the token after the refresh is the same token"
    return True, "a new DPoP-bound token (a fresh JWT-SVID exchanged again, a new key)"


def judge_end(status: int, body: Any, root: str | None) -> tuple[bool, str]:
    body = body if isinstance(body, Mapping) else {}
    ended = body.get("root_task_id")
    if status != 200:
        return False, f"HTTP {status}: {str(body)[:160]}"
    if ended != root:
        return False, f"ended root {ended}, opened {root}: not one run"
    return True, f"HTTP 200, root {ended} (the opening's): one run across the refresh"


def _names_tool(action: Any) -> bool:
    """The refusal names the tool: bare, or as the gateway's data-scope name `<server id>/<tool>`."""
    return isinstance(action, str) and (action == PROTECTED_TOOL or action.endswith("/" + PROTECTED_TOOL))


def judge_protected(status: int, headers: Mapping[str, str], body: Any) -> tuple[bool, str]:
    context = find_member(body, "run_context")
    context = context if isinstance(context, Mapping) else {}
    header = headers.get(RUN_CONTEXT_HEADER.lower()) or headers.get(RUN_CONTEXT_HEADER)
    met = (status == 428 and contains_code(body, CONTEXT_REQUIRED) and header == "required"
           and context.get("reason") == "protected_action" and _names_tool(context.get("action")))
    observed = (f"HTTP {status}, Brutor-Run-Context: {header or '-'}, reason {context.get('reason') or '-'}, "
                f"action {context.get('action') or '-'}, run_continuity {context.get('run_continuity') or '-'}")
    if status == 200:
        observed += " (the call was let through: is the data scope enforced and run continuity set? run setup.py)"
    return met, observed


#: A system tool setup.py grants the screening agent no `mcp_tool` grant for.
UNGRANTED_SYSTEM_TOOL = "skills__read_resource"


def judge_ungranted(status: int, body: Any) -> tuple[bool, str]:
    text = body if isinstance(body, str) else str(body)
    met = status == 403 and "agent_not_authorized" in text
    observed = f"HTTP {status}" + (", agent_not_authorized" if "agent_not_authorized" in text else "")
    if status == 200:
        observed += " (the tool answered: does the gateway ask the grants for system tools?)"
    return met, observed


# --------------------------------------------------------------------------- #
# The scene
# --------------------------------------------------------------------------- #
def _headers(settings: Settings, **extra: str) -> dict[str, str]:
    return {"Accept": "application/json, text/event-stream", "Content-Type": "application/json",
            "X-Tenant-ID": settings.tenant_id, **current_release(settings.agent_build).headers(), **extra}


def _tools_call(settings: Settings, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments,
                       "_meta": {MCP_CLIENT_INFO_META_KEY: current_release(settings.agent_build).client_info()}}}


@dataclass
class Scene:
    checks: list[Check]
    root: str | None
    handle: str | None = field(default=None, repr=False)


def run(settings: Settings, signed: Any = None, *,
        signed_factory: Callable[[Settings], Any] | None = None) -> Scene:
    base = settings.gateway_url.rstrip("/")
    mcp_url = f"{base}/v1/proxy/mcp/{settings.applications_mcp_server_id}"
    checks: list[Check] = []
    handle: str | None = None
    root: str | None = None
    try:
        signed = signed or (signed_factory or SignedClient)(settings)
    except (CredentialError, ValueError) as exc:
        return Scene([Check("run_opened", "a credential to open the run with", False,
                            f"no credential: {type(exc).__name__}: {exc}")], None)
    client: httpx.Client = signed.client
    try:
        # 1. Open the run.
        try:
            opened = client.post(f"{base}{RUNS_PATH}", headers=_headers(settings))
            met, observed, handle, root = judge_opened(opened.status_code, opened.headers, parse_body(opened.content))
        except (CredentialError, httpx.HTTPError) as exc:
            met, observed = False, f"no answer: {type(exc).__name__}: {exc}"
        checks.append(Check("run_opened", "HTTP 201 with a run handle, opened_by api", met, observed, run_id=root))

        def step() -> tuple[bool, str, httpx.Request | None]:
            nonlocal handle
            if handle is None:
                return False, "not judged: the run holds no handle", None
            answer = client.post(mcp_url, json=_tools_call(settings, READ_TOOL, {"limit": 1}),
                                 headers=_headers(settings, **{RUN_ID_HEADER: handle, "X-Brutor-Step-Id": STEP_ID,
                                                               "X-Brutor-Step-Name": "Run identity probe"}))
            ok, seen, fresh = judge_step(answer.status_code, answer.headers, handle)
            if fresh:
                handle = fresh
            return ok, seen, answer.request

        # 2. A first step echoing the opening's handle.
        try:
            met, observed, first_request = step()
        except (CredentialError, httpx.HTTPError) as exc:
            met, observed, first_request = False, f"no answer: {type(exc).__name__}: {exc}", None
        checks.append(Check("first_step", "HTTP 200 echoing the handle, a fresh one back", met, observed, run_id=root))

        # 3. The credential refreshed; 4. the next step under the new token.
        try:
            signed.refresh()
            met, observed, second_request = step()
            refreshed, refresh_seen = judge_refresh(token_digest(first_request), token_digest(second_request))
        except (CredentialError, httpx.HTTPError) as exc:
            met, observed = False, f"no answer: {type(exc).__name__}: {exc}"
            refreshed, refresh_seen = False, observed
        checks.append(Check("token_refreshed", "a new token after the refresh", refreshed, refresh_seen))
        checks.append(Check("same_run_after_refresh", "HTTP 200 in the same run under the new token", met, observed,
                            run_id=root))

        # 5. End the run by its handle.
        if handle is not None:
            try:
                ended = client.post(f"{base}{RUNS_PATH}/{handle}/end", json={"state": PROBE_END_STATE},
                                    headers=_headers(settings))
                met, observed = judge_end(ended.status_code, parse_body(ended.content), root)
            except (CredentialError, httpx.HTTPError) as exc:
                met, observed = False, f"no answer: {type(exc).__name__}"
        else:
            met, observed = False, "not judged: the run holds no handle"
        checks.append(Check("run_ended", "HTTP 200, the opening's root", met, observed, run_id=root))

        # 6. A protected action with no handle.
        try:
            refused = client.post(mcp_url, json=_tools_call(settings, PROTECTED_TOOL, {"application_id": PROBE_APPLICATION}),
                                  headers=_headers(settings, **{"X-Brutor-Run-Scope": f"application={PROBE_APPLICATION}"}))
            met, observed = judge_protected(refused.status_code, refused.headers, parse_body(refused.content))
        except (CredentialError, httpx.HTTPError) as exc:
            met, observed = False, f"no answer: {type(exc).__name__}: {exc}"
        checks.append(Check("protected_without_handle",
                            f"HTTP 428 {CONTEXT_REQUIRED}, Brutor-Run-Context: required, reason protected_action",
                            met, observed))
        # 7. A system tool the agent holds no grant for.
        skills_url = f"{base}/v1/proxy/mcp/{settings.skills_mcp_server_id}"
        try:
            denied = client.post(skills_url,
                                 json=_tools_call(settings, UNGRANTED_SYSTEM_TOOL,
                                                  {"skill_name": settings.skill_name, "path": "SKILL.md"}),
                                 headers=_headers(settings))
            met, observed = judge_ungranted(denied.status_code, parse_body(denied.content))
        except (CredentialError, httpx.HTTPError) as exc:
            met, observed = False, f"no answer: {type(exc).__name__}: {exc}"
        checks.append(Check("ungranted_system_tool", "HTTP 403 agent_not_authorized", met, observed))
    finally:
        signed.close()
    return Scene(checks, root, handle)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="screening_agent.run_probe", description=__doc__.split("\n\n")[0])
    parser.add_argument("--json", action="store_true", help="print one JSON document")
    parser.add_argument("--emit-handle", action="store_true",
                        help="add the run's last handle to the JSON (verify.py only: the stolen-handle check)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s %(message)s")
    install_handle_redactor()
    try:
        settings = Settings.from_env()
    except ValueError as exc:
        print(f"run_probe: {exc}", file=sys.stderr)
        return 2
    if not settings.spiffe_endpoint_socket:
        print("run_probe: SPIFFE_ENDPOINT_SOCKET is empty: the probe needs the agent's Workload API", file=sys.stderr)
        return 2
    if not settings.applications_mcp_server_id:
        print("run_probe: APPLICATIONS_MCP_SERVER_ID is empty (run setup.py: it writes .demo.env)", file=sys.stderr)
        return 2
    scene = run(settings)
    met = all(c.met for c in scene.checks)
    if args.json:
        doc: dict[str, Any] = {"probe": "screening_agent.run_identity", "met": met, "root": scene.root,
                               "checks": [asdict(c) for c in scene.checks]}
        if args.emit_handle and scene.handle:
            doc["handle"] = scene.handle
        print(json.dumps(doc))
    else:
        for c in scene.checks:
            print(f"{'✓' if c.met else '✗'} {c.name}: {c.observed}" + (f" (run {c.run_id})" if c.run_id else ""))
    return 0 if met else 1


if __name__ == "__main__":
    sys.exit(main())
