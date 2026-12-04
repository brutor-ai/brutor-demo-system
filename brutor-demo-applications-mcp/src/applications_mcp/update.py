"""An administrator changes what an application says, outside the agent.

The change is the `applications_update` tool (`server.py`), which calls `update()` here.
The record's `version` goes up by one, so a screening done against the old version is a
screening of something else (the run policy scene "application changed during screening"
uses this). The screening agent is not granted the tool.

This module's command line is the administrator's client of that tool: it sends a
`tools/call` to the server's own `/mcp` (stateless, plain JSON) and prints the result
line, so the scene exercises the tool and not a back door into the store:

    python -m applications_mcp.update APP-20260927-0042 --set monthly_income_eur=1800

Inside the container:
`docker exec brutor-demo-applications-mcp python -m applications_mcp.update APP-... --set purpose=car`.
`--direct` changes the data file without the server (a store the server is not serving).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import UTC, datetime
from typing import Any

from applications_mcp.store import Store, resolve_data_dir

#: The facts a screening judges, and the only ones an update may change.
CHANGEABLE: dict[str, type] = {
    "requested_amount_eur": float,
    "term_months": int,
    "purpose": str,
    "monthly_income_eur": float,
    "monthly_expenses_eur": float,
    "existing_debt_monthly_eur": float,
}
CLOSED = ("screened", "needs_manual_review")


class UpdateRefused(ValueError):
    """The change is not allowed; `code` names why."""

    def __init__(self, code: str, detail: str):
        super().__init__(f"{code}: {detail}")
        self.code = code


def update(store: Store, application_id: str, changes: dict[str, Any]) -> dict[str, Any]:
    """Apply `changes` and bump the version. Returns {application_id, version, changed}."""
    unknown = sorted(set(changes) - set(CHANGEABLE))
    if unknown or not changes:
        raise UpdateRefused("invalid_change", f"changeable: {', '.join(CHANGEABLE)}; got {unknown or 'nothing'}")
    now = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")

    def _apply(state: dict[str, Any]) -> dict[str, Any]:
        record = state["applications"].get(application_id)
        if record is None:
            raise UpdateRefused("not_found", application_id)
        if record.get("status") in CLOSED:
            raise UpdateRefused("not_updatable", f"{application_id} is {record.get('status')}")
        for key, value in changes.items():
            record[key] = CHANGEABLE[key](value)
        record["version"] = int(record.get("version", 1)) + 1
        record["updated_at"] = now
        return {"application_id": application_id, "version": record["version"], "changed": sorted(changes)}

    return store.mutate(_apply)


def call_tool(url: str, application_id: str, changes: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
    """`tools/call applications_update` on the server's `/mcp`; the tool's result object."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": "applications_update",
                                  "arguments": {"application_id": application_id, "changes": changes}}}).encode()
    request = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json", "Accept": "application/json, text/event-stream"})
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - the server's own URL
        reply = json.loads(response.read())
    if "error" in reply:
        raise ValueError(f"mcp error: {reply['error']}")
    result = reply.get("result") or {}
    content = result.get("structuredContent")
    if not isinstance(content, dict):
        content = json.loads((result.get("content") or [{"text": "{}"}])[0].get("text") or "{}")
    return content


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Change an application's facts and bump its version.")
    parser.add_argument("application_id", metavar="APP_ID")
    parser.add_argument("--set", action="append", default=[], metavar="FIELD=VALUE", required=True,
                        help=f"one of {', '.join(CHANGEABLE)}")
    parser.add_argument("--data-dir", default=None, help="override DATA_DIR (with --direct)")
    parser.add_argument("--url", default=os.environ.get("APPLICATIONS_MCP_URL", "http://127.0.0.1:3014/mcp"),
                        help="the server's /mcp (default APPLICATIONS_MCP_URL or http://127.0.0.1:3014/mcp)")
    parser.add_argument("--direct", action="store_true", help="change the data file, not through the server")
    args = parser.parse_args(argv)
    changes: dict[str, str] = {}
    for item in args.set:
        key, sep, value = item.partition("=")
        if not sep:
            parser.error(f"--set wants FIELD=VALUE, got {item!r}")
        changes[key] = value
    try:
        if args.direct:
            out = {"ok": True, **update(Store(resolve_data_dir(args.data_dir)), args.application_id, changes)}
        else:
            out = call_tool(args.url, args.application_id, changes)
    except (UpdateRefused, ValueError, OSError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1
    print(json.dumps(out))
    return 0 if out.get("ok") is True else 1


if __name__ == "__main__":
    sys.exit(main())
