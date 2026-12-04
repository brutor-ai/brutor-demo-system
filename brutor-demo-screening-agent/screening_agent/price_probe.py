"""The cost scene, observed at the running gateway.

    docker compose --profile agent exec screening-agent python -m screening_agent.price_probe --json

Run inside the screening agent's container (verify.py does it), with the agent's
own credential. It judges nothing: it reports what the gateway answered, and
verify.py judges it against the prices setup.py declared (one place for the
arithmetic). Two observations:

    advertised   `tools/list` of the credit bureau MCP server through the gateway:
                 each tool's `_meta["brutor/price"]`
    ceiling      one run (opened, stepped by handle, ended `cancelled`) that verifies
                 the probe applicant once (`bureau_verify_identity`: the run policy
                 refuses a credit report without a KYC pass in the run), then calls
                 `bureau_get_report` until the gateway stops it or `--max-calls`
                 calls have answered: the status of every report call and the
                 stopping answer (429, recorded `run_cap_reached`, when the run ceiling is
                 reached). Every call declares the applicant in the run's data scope
                 (`X-Brutor-Run-Scope`), which the demo system enforces.

The calls are the bureau's mock lookups on a probe applicant: they cost the demo
about the run ceiling in declared prices and nothing else. No token, proof or
handle is printed. Exit status: 0 observed, 2 the probe could not run.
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
from .run_policy_probe import KYC_TOOL, SCOPE_HEADER, _record, kyc_arguments
from .run_probe import SignedClient, _headers, _tools_call

TOOL = "bureau_get_report"
PROBE_APPLICANT = "CUST-483920"
END_STATE = "cancelled"
STEP_ID = "price_probe"


def _result_tools(body: Any) -> list[Any]:
    result = body.get("result") if isinstance(body, dict) else None
    tools = result.get("tools") if isinstance(result, dict) else None
    return tools if isinstance(tools, list) else []


def observe(settings: Settings, max_calls: int, signed: Any = None,
            signed_factory: Callable[[Settings], Any] | None = None) -> dict[str, Any]:
    base = settings.gateway_url.rstrip("/")
    url = f"{base}/v1/proxy/mcp/{settings.bureau_mcp_server_id}"
    out: dict[str, Any] = {"probe": "screening_agent.price_probe", "tools": [], "statuses": [], "refusal": None}
    try:
        signed = signed or (signed_factory or SignedClient)(settings)
    except (CredentialError, ValueError) as exc:
        out["error"] = f"no credential: {type(exc).__name__}: {exc}"
        return out
    client: httpx.Client = signed.client
    try:
        try:
            listed = client.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                                 headers=_headers(settings))
            out["tools"] = _result_tools(parse_body(listed.content))
            out["tools_status"] = listed.status_code
        except (CredentialError, httpx.HTTPError) as exc:
            out["error"] = f"tools/list: {type(exc).__name__}: {exc}"
            return out
        try:
            opened = client.post(f"{base}{RUNS_PATH}", headers=_headers(settings))
            handle = opened.headers.get(RUN_ID_HEADER)
            if opened.status_code != 201 or not is_handle(handle):
                out["error"] = f"the run did not open (HTTP {opened.status_code})"
                return out
            scope = f"applicant={PROBE_APPLICANT}"
            kyc = client.post(
                url, json=_tools_call(settings, KYC_TOOL, kyc_arguments(PROBE_APPLICANT, True)),
                headers=_headers(settings, **{RUN_ID_HEADER: handle, SCOPE_HEADER: scope,
                                              "X-Brutor-Step-Id": f"{STEP_ID}_kyc",
                                              "X-Brutor-Step-Name": "Price probe: KYC"}))
            record = _record(KYC_TOOL, PROBE_APPLICANT, kyc)
            out["kyc"] = {"status": record["status"], "is_error": record["is_error"]}
            fresh = kyc.headers.get(RUN_ID_HEADER)
            handle = fresh if is_handle(fresh) else handle
            if kyc.status_code != 200 or record["is_error"]:
                out["error"] = f"the KYC check did not pass (HTTP {kyc.status_code}): {(record['text'] or '')[:200]}"
                client.post(f"{base}{RUNS_PATH}/{handle}/end", json={"state": END_STATE}, headers=_headers(settings))
                return out
            for _ in range(max_calls):
                answer = client.post(
                    url, json=_tools_call(settings, TOOL, {"applicant_id": PROBE_APPLICANT}),
                    headers=_headers(settings, **{RUN_ID_HEADER: handle, SCOPE_HEADER: scope,
                                                  "X-Brutor-Step-Id": STEP_ID,
                                                  "X-Brutor-Step-Name": "Price probe"}))
                out["statuses"].append(answer.status_code)
                if answer.status_code != 200:
                    out["refusal"] = parse_body(answer.content)
                    break
                fresh = answer.headers.get(RUN_ID_HEADER)
                handle = fresh if is_handle(fresh) else handle
            client.post(f"{base}{RUNS_PATH}/{handle}/end", json={"state": END_STATE}, headers=_headers(settings))
        except (CredentialError, httpx.HTTPError) as exc:
            out["error"] = f"ceiling run: {type(exc).__name__}: {exc}"
    finally:
        signed.close()
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="screening_agent.price_probe", description=__doc__.split("\n\n")[0])
    parser.add_argument("--json", action="store_true", help="print one JSON document")
    parser.add_argument("--max-calls", type=int, default=30, help="stop after this many calls")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s %(message)s")
    install_handle_redactor()
    try:
        settings = Settings.from_env()
    except ValueError as exc:
        print(f"price_probe: {exc}", file=sys.stderr)
        return 2
    if not settings.spiffe_endpoint_socket or not settings.bureau_mcp_server_id:
        print("price_probe: needs the agent's Workload API and BUREAU_MCP_SERVER_ID (run setup.py)", file=sys.stderr)
        return 2
    doc = observe(settings, args.max_calls)
    print(json.dumps(doc) if args.json else json.dumps(doc, indent=2))
    return 2 if doc.get("error") else 0


if __name__ == "__main__":
    sys.exit(main())
