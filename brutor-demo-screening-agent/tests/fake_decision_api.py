"""A local HTTP server standing in for the gateway's runtime hooks routes.

It decides like the gateway does under the policies setup.py declares for the
host tool `write_file` (the Enterprise Edition variant):

    agent_startup       allow; opens the run (`brr-…` handle, root task id)
    pre_tool_call       a path outside /letters/ (or with ..)   deny argument_policy_denied
                        kind == decline, no approval token      deny approval_required + approval block
                        kind == decline, the issued token       allow (the hold lifted)
                        anything else                           allow
    post_tool_call      allow
    agent_shutdown      allow; the run is closed

and serves the approvals poll route the SDK's resolver reads. Every request
is recorded with its headers and parsed body.
"""

from __future__ import annotations

import contextlib
import json
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

EVALUATE = "/v1/runtime-hooks/evaluate"
PROFILE = "/v1/runtime-hooks/profile"
RUN = "brr-fake-run-handle"
ROOT_TASK_ID = "rt-fake-0001"


@dataclass
class Seen:
    method: str
    path: str
    headers: dict[str, str]
    body: Any


@dataclass
class FakeDecisionApi:
    # agent_startup answers: None = allow, else the deny reason.
    startup_refusal: str | None = None
    # What a person does with a hold: "approved", "rejected", or None (pending until decide()).
    auto_decision: str | None = None
    seen: list[Seen] = field(default_factory=list)
    approvals: dict[str, dict[str, Any]] = field(default_factory=dict)
    held: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._lock = threading.Lock()
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _serve(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                body = json.loads(raw) if raw else None
                path = self.path.split("?", 1)[0]
                seen = Seen(method, path, {k.lower(): v for k, v in self.headers.items()}, body)
                with api._lock:
                    api.seen.append(seen)
                    status, headers, answer = api.answer(seen)
                data = json.dumps(answer).encode() if answer is not None else b""
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    self.wfile.write(data)

            def do_GET(self) -> None:
                self._serve("GET")

            def do_POST(self) -> None:
                self._serve("POST")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    # -- lifecycle -------------------------------------------------------------
    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> "FakeDecisionApi":
        self.thread.start()
        return self

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    # -- what the tests read -----------------------------------------------------
    def contexts(self, point: str | None = None) -> list[Seen]:
        return [s for s in self.seen if s.path == EVALUATE and (point is None or s.body["interception_point"] == point)]

    def decide(self, approval_id: str, decision: str) -> None:
        with self._lock:
            self.approvals[approval_id]["decision"] = decision

    # -- the routes --------------------------------------------------------------
    def answer(self, seen: Seen) -> tuple[int, dict[str, str], Any]:
        if seen.method == "GET" and seen.path == PROFILE:
            profile = {
                "spec": ["agent-hooks/0.1"], "ai_system_id": "rg-demo", "mode": "enforce",
                "max_request_bytes": 262144,
                "content": {"input": False, "output": False, "tool_results": [], "messages": False},
                "declared_host_tools": [{"name": "write_file", "read_only": False, "destructive": False,
                                         "open_world": False}],
            }
            return 200, {"Cache-Control": "max-age=60"}, profile
        if seen.method == "GET" and seen.path.startswith("/v1/approvals/") and seen.path.endswith("/poll"):
            approval_id = seen.path.split("/")[3]
            row = self.approvals.get(approval_id)
            if row is None:
                return 404, {}, {"detail": "not found"}
            if row["decision"] == "pending" and self.auto_decision:
                row["decision"] = self.auto_decision
            out = {"id": approval_id, "decision": row["decision"]}
            if row["decision"] == "approved":
                out["approval_token"] = row["token"]
            return 200, {}, out
        if seen.method == "POST" and seen.path == EVALUATE:
            return 200, {}, self.evaluate(seen)
        return 404, {}, {"detail": "not found"}

    def evaluate(self, seen: Seen) -> dict[str, Any]:
        ctx = seen.body
        point = ctx["interception_point"]
        brutor = (ctx.get("extensions") or {}).get("brutor") or {}
        receipt: dict[str, Any] = {
            "decision_id": f"hd-{len(self.seen)}", "point": point, "session_id": ctx["session"]["id"],
            "seq": ctx["sequence"], "root_task_id": ROOT_TASK_ID, "mode": "enforce", "evaluated": True,
            "effect": "enforce", "would_be": None, "replay": False, "action": None, "args_hash": None,
            "policies": [], "contract_hash": None, "implementation_match": True, "undeclared_host_tools": [],
        }
        if point == "agent_startup":
            assert "run" not in brutor
            if self.startup_refusal:
                receipt["root_task_id"] = None
                return self._envelope({"decision": "deny", "reason": self.startup_refusal,
                                       "message": "Runtime hooks are not enabled for this AI System"},
                                      receipt, run=None)
            return self._envelope({"decision": "allow"}, receipt)
        assert brutor.get("run") == RUN, "every point after agent_startup carries the run handle"
        if point == "pre_tool_call":
            call = ctx["tool_call"]
            receipt.update(action=f"host:{call['name']}", tool_call_id=call["id"])
            return self._envelope(self._pre_tool_call(call, seen.headers.get("x-approval-token")), receipt)
        return self._envelope({"decision": "allow"}, receipt)

    def _pre_tool_call(self, call: dict[str, Any], token: str | None) -> dict[str, Any]:
        args = call["args"]
        path = str(args.get("path", ""))
        if not path.startswith("/letters/") or ".." in path.split("/"):
            return {"decision": "deny", "reason": "argument_policy_denied",
                    "message": "Customer letters are written under /letters/ only"}
        if args.get("kind") != "decline":
            return {"decision": "allow"}
        if token is not None:
            row = next((r for r in self.approvals.values() if r["token"] == token), None)
            if row is None or row["decision"] != "approved" or row["redeemed"]:
                return {"decision": "deny", "reason": "approval_token_invalid", "message": "The approval token is not valid"}
            row["redeemed"] = True
            return {"decision": "allow"}
        approval_id = f"apr-{len(self.approvals) + 1}"
        self.approvals[approval_id] = {"decision": "pending", "token": f"apt-{approval_id}", "redeemed": False}
        self.held.append(approval_id)
        return {"decision": "deny", "reason": "approval_required",
                "message": "A decline letter needs an underwriter's approval",
                "approval": {"id": approval_id, "poll": f"/v1/approvals/{approval_id}/poll",
                             "expires_at": "2099-01-01T00:00:00Z"}}

    @staticmethod
    def _envelope(verdict: dict[str, Any], receipt: dict[str, Any], run: str | None = RUN) -> dict[str, Any]:
        brutor: dict[str, Any] = {"receipt": receipt}
        if run is not None:
            brutor["run"] = run
        return {"verdict": verdict, "extensions": {"brutor": brutor}}
