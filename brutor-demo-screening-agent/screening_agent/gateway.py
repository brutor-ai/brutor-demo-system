"""The one gateway client the screening agent uses.

Everything the agent does that is governed goes through here: model calls,
MCP tool calls, skill runs, A2A delegation, run close and approval polling.
The client owns the run context and builds the correlation headers described
in ../DESIGN.md section 8, so a node never assembles a header by hand.

Header contract (every call inside a run):

    Authorization        DPoP <token bound to the agent's key>, with a DPoP proof
                         header per request (the default, credential.py: the SDK's
                         httpx adapter signs every request of the client); Bearer
                         <JWT-SVID>; or the API key in the development stage
    X-Tenant-ID          tenant id (the key resolves the tenant; sent anyway)
    x-brutor-run-id      the run handle: the latest `brr_` value the gateway returned
                         in this response header, echoed on the run's next call. Before
                         the run has one, the agent's own run id (bds-tick-<ulid> for
                         the scheduler's tick run) names it on the first call only;
                         the other runs are opened with POST /v1/runs and carry a
                         handle from their first call on (see "Runs" below)
    X-Brutor-Turn-Id     one turn per node that calls the gateway
    X-Brutor-Turn-Seq    turn ordinal within the run (1, 2, 3, ...)
    X-Brutor-Step-Id     the node name (intake, verify_identity, ...)
    X-Brutor-Step-Name   human label for the step
    traceparent          00-<trace id per run>-<span id per call>-01
    X-Brutor-Run-Scope   the records the run is for (its data scope), `key=value; key=value`:
                         application=<id> from the first call of every application run,
                         plus applicant=<id> once intake has read the record. Values come
                         from the record the run serves, never from a model's output.

Agent release headers (identity.py), on EVERY call, in a run or not:

    X-Brutor-Agent-Name     brutor-demo-screening-agent
    X-Brutor-Agent-Version  installed distribution version (pyproject.toml)
    X-Brutor-Agent-Build    BRUTOR_AGENT_BUILD, only when set

MCP calls (tools, skills) also carry params._meta["io.modelcontextprotocol/clientInfo"]
= {name, version}, the standard MCP carrier the gateway ranks above the headers.

Closing headers, only on the last call of the run:

    X-Brutor-Run-End     a literal terminal state, never "true"
    X-Brutor-Outcome-Id  the declared outcome, `<outcome>[.<variant>]`, validated
                         here against the agent's own catalogue (outcomes.json) before
                         the call is sent; completed runs only, errors are not outcomes

The fallback close is POST /v1/runs/{handle}/end with {"state", "outcome_id"}: the
run's latest handle in the path.

Runs. Every governed response carries a fresh run handle in x-brutor-run-id; the
client keeps the latest one (RunContext.handle) and sends it on the run's next call,
so the gateway joins that call to the run with continuity `handle`: the strongest a
client can give, and the one an AI System that requires run continuity for its
protected actions (428 RUN_CONTEXT_REQUIRED) accepts. A handle is opaque: never
parsed, never logged (RunContext keeps it out of its repr; the log names the run by
the agent's own id and, once known, its root). A run whose first call is a protected
action (every application run, its notes, hand-offs and re-raised holds) is opened
first with POST /v1/runs, which returns the handle before any step. A call of a run
that holds no handle yet and is refused 428 RUN_CONTEXT_REQUIRED (the tick run under
`required`) opens the run the same way and is sent once more. The retry of a call an
underwriter approved re-joins the held run: it echoes the held run's handle while
that is fresh, else sends no run header and the approval token, bound to the held
run, joins it. A handle the gateway refuses as another principal's is
403 RUN_PRINCIPAL_MISMATCH (RunContextRefused).

A2A delegation: the gateway checks the delegate's
reported outcome against the delegate's contract and returns the checked pair
as the response headers X-Brutor-Outcome-Id / X-Brutor-Outcome-Conformance
and in the final Task's metadata (brutor.outcome.id / brutor.outcome.conformance).
a2a_delegate() accepts only `declared` and, when given, an id from the
dependency's expected outcomes; anything else raises DelegateDeviated.

LLM calls use one of two OpenAI-shaped routes, chosen per model:

    chat       POST {gw}/v1/proxy/llm/chat/completions  (messages, response_format)
    responses  POST {gw}/v1/proxy/llm/responses         (input, text.format)

Both carry the same headers and both return the run handle. A
model the gateway flags requires_responses_api answers the chat route with
HTTP 400 "only supports the Responses endpoint"; the client retries that
call once on the responses route and remembers the model as responses-only.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Collection, Iterator, TypeVar

import httpx

from . import outcomes
from .config import Settings
from .credential import Credential, CredentialError, from_settings
from .identity import MCP_CLIENT_INFO_META_KEY, AgentRelease, current_release

log = logging.getLogger("screening_agent.gateway")

T = TypeVar("T")

RUN_ID_HEADER = "x-brutor-run-id"
TURN_ID_HEADER = "X-Brutor-Turn-Id"
TURN_SEQ_HEADER = "X-Brutor-Turn-Seq"
STEP_ID_HEADER = "X-Brutor-Step-Id"
STEP_NAME_HEADER = "X-Brutor-Step-Name"
RUN_END_HEADER = "X-Brutor-Run-End"
OUTCOME_ID_HEADER = "X-Brutor-Outcome-Id"
OUTCOME_CONFORMANCE_HEADER = "X-Brutor-Outcome-Conformance"
OUTCOME_ID_META = "brutor.outcome.id"
OUTCOME_CONFORMANCE_META = "brutor.outcome.conformance"
OUTCOME_BASIS_HEADER = "X-Brutor-Outcome-Basis"
OUTCOME_BASIS_META = "brutor.outcome.basis"
OUTCOME_BASIS_CONFORMANCE_HEADER = "X-Brutor-Outcome-Basis-Conformance"
OUTCOME_BASIS_CONFORMANCE_META = "brutor.outcome.basis_conformance"
APPROVAL_TOKEN_HEADER = "X-Approval-Token"
TRACEPARENT_HEADER = "traceparent"
RUN_SCOPE_HEADER = "X-Brutor-Run-Scope"
RUN_CONTEXT_HEADER = "Brutor-Run-Context"
RUNS_PATH = "/v1/runs"
# A run handle: `brr_v1.<kid>.<sealed>`, opaque, at most 2048 bytes.
HANDLE_PREFIX = "brr_"
HANDLE_MAX = 2048
# A handle opens for 24 hours after it was issued. The held run's handle is
# echoed by an approved retry only while it is younger than this, less a margin
# for the clocks and the request in flight; past it the approval token alone
# joins the held run.
HANDLE_TTL_SECONDS = 86400
HANDLE_REUSE_MARGIN_SECONDS = 600
# The run refusals: their code starts the sentence and names the case.
RUN_CONTEXT_REQUIRED = "RUN_CONTEXT_REQUIRED"
RUN_PRINCIPAL_MISMATCH = "RUN_PRINCIPAL_MISMATCH"
RUN_PRINCIPAL_REQUIRED = "RUN_PRINCIPAL_REQUIRED"
RUN_CONTEXT_CODES = (RUN_CONTEXT_REQUIRED, RUN_PRINCIPAL_MISMATCH, RUN_PRINCIPAL_REQUIRED)
# A scope key or value must not contain the header's separators.
_SCOPE_FORBIDDEN = frozenset(";,= \t\r\n")

TERMINAL_STATES = frozenset(
    {
        "completed",
        "completed_degraded",
        "errored",
        "cancelled",
        "exhausted",
        "abandoned",
    }
)
# The conformance values the gateway returns for a delegate's outcome.
CONFORMANCE_VALUES = frozenset({"declared", "undeclared", "unreported"})
# The basis conformance values (the outcome basis): only ok and capped let the caller rely on the basis.
BASIS_CONFORMANCE_VALUES = frozenset({"none", "ok", "capped", "missing", "invalid"})
BASIS_CONFORMANCE_RELIABLE = frozenset({"ok", "capped"})
# A declared outcome names what a run produced; a run that failed reports none
# (errors are execution, not outcomes).
OUTCOME_STATES = frozenset({"completed", "completed_degraded"})

LLM_APIS = ("chat", "responses")
RESPONSES_ONLY_MARKER = "only supports the responses endpoint"

RUN_ID_MAX = 128
TURN_ID_MAX = 64
STEP_ID_MAX = 64
STEP_NAME_MAX = 128

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def new_ulid() -> str:
    """A 26-character Crockford base32 ULID (48-bit ms timestamp + 80 random bits)."""
    value = (int(time.time() * 1000) << 80) | int.from_bytes(os.urandom(10), "big")
    out = []
    for _ in range(26):
        out.append(_CROCKFORD[value & 31])
        value >>= 5
    return "".join(reversed(out))


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #
class GatewayError(RuntimeError):
    """Any non-success answer from the gateway that is not one of the typed cases."""

    def __init__(self, message: str, *, status: int | None = None, body: Any = None):
        super().__init__(message)
        self.status = status
        self.body = body


class ApprovalRequired(GatewayError):
    """HTTP 202 with approval_required: the action is held for a human."""

    def __init__(self, approval_id: str, poll_url: str | None, body: Any):
        super().__init__(f"approval required: {approval_id}", status=202, body=body)
        self.approval_id = approval_id
        self.poll_url = poll_url
        # The run the hold is bound to, set by whoever made the call inside one
        # (the approval store keeps it for the approved retry).
        self.run: HeldRun | None = None


class PolicyBlocked(GatewayError):
    """HTTP 403 with a guardrail or policy body: the run ends errored (the
    gateway records the error cause blocked_by_policy)."""

    def __init__(self, body: Any, *, status: int = 403):
        super().__init__(f"blocked by policy: {_short(body)}", status=status, body=body)


RUN_POLICY_DENIED = "RUN_POLICY_DENIED"


def _run_requirement(body: Any) -> dict[str, Any] | None:
    """The refusal's `run_requirement` member (policy_id, kind, missing, reason,
    message), wherever the gateway's error envelope carries it; None when the
    body is not a run policy refusal."""
    if isinstance(body, dict):
        member = body.get("run_requirement")
        if isinstance(member, dict):
            return member
        # A google.rpc envelope (Gemini, A2A v1) flattens the member into a
        # `details` entry typed type.brutor.ai/RunRequirement.
        details = body.get("details")
        if isinstance(details, list):
            for item in details:
                if isinstance(item, dict) and str(item.get("@type", "")).endswith("/RunRequirement"):
                    return item
        for value in body.values():
            found = _run_requirement(value) if isinstance(value, dict) else None
            if found:
                return found
    return None


def _mentions_run_policy_denied(body: Any) -> bool:
    return RUN_POLICY_DENIED in json.dumps(body, default=str)[:4000] if body is not None else False


def _run_policy_sentence(body: Any) -> str | None:
    """`RUN_POLICY_DENIED: ...`, the refusal's sentence: an MCP tool result's
    text, or the envelope's message."""
    if isinstance(body, dict):
        result = body.get("result")
        if isinstance(result, dict):
            for part in result.get("content") or []:
                text = part.get("text") if isinstance(part, dict) else None
                if isinstance(text, str) and text.startswith(f"{RUN_POLICY_DENIED}: "):
                    return text
        sentence = _refusal_sentence(body)
        if isinstance(sentence, str) and sentence.startswith(f"{RUN_POLICY_DENIED}: "):
            return sentence
    return None


def _mcp_run_policy_refusal(payload: Any) -> dict[str, Any] | None:
    """The `run_requirement` member of a run policy's refusal on an MCP route,
    else None.

    On MCP the gateway answers a `RUN_POLICY_DENIED` as a tool result the
    model reads, not as an HTTP error: HTTP 200, a JSON-RPC `result` with
    `isError: true`, the sentence (`RUN_POLICY_DENIED: ...`) as its text and
    the member in `structuredContent.run_requirement`, plus the
    `Brutor-Run-Requirement` header. All three parts of the body are required:
    a tool's own error, or one that only mentions the code, stays a tool error."""
    if not isinstance(payload, dict):
        return None
    result = payload.get("result")
    if not isinstance(result, dict) or result.get("isError") is not True:
        return None
    structured = result.get("structuredContent")
    member = structured.get("run_requirement") if isinstance(structured, dict) else None
    if not isinstance(member, dict):
        return None
    texts = [part.get("text") for part in result.get("content") or [] if isinstance(part, dict)]
    if not any(isinstance(t, str) and t.startswith(f"{RUN_POLICY_DENIED}: ") for t in texts):
        return None
    return member


class RunPolicyDenied(PolicyBlocked):
    """`RUN_POLICY_DENIED`: an enforced run policy refused the step. On an MCP
    route it arrives as a tool result (HTTP 200, `isError: true`; `status` is
    200), on every other surface as HTTP 403 in the surface's envelope.
    `kind`, `missing` and `reason` are the refusal's `run_requirement` member
    (a `consumes` policy: kind `consumes`, missing `outcome`, reason `expired`,
    `version_mismatch` or `no_outcome`); the sentence after `RUN_POLICY_DENIED: `
    is `message`."""

    def __init__(self, body: Any, *, status: int = 403, requirement: dict[str, Any] | None = None,
                 header: str | None = None):
        super().__init__(body, status=status)
        sentence = _run_policy_sentence(body)
        if sentence:
            # The gateway's own sentence, in the log and the failure detail.
            self.args = (sentence,)
        member = requirement or {}
        #: The `Brutor-Run-Requirement` response header: the policy id.
        self.header = header
        self.policy_id = member.get("policy_id")
        self.kind = member.get("kind")
        self.missing = member.get("missing")
        self.reason = member.get("reason")
        self.message = member.get("message")

    @property
    def needs_fresh_outcome(self) -> bool:
        """True when the refusal says the delegate's outcome is missing, stale
        or of another record version: screening again can satisfy it."""
        return self.kind == "consumes" and self.missing == "outcome"
class RunContextRefused(GatewayError):
    """A run refusal: 428 RUN_CONTEXT_REQUIRED (the AI System requires a run
    handle for this call), 403 RUN_PRINCIPAL_MISMATCH (the handle is another
    caller's, or another AI System's) or 403 RUN_PRINCIPAL_REQUIRED (POST
    /v1/runs without a principal). `reason` is the body's run_context.reason."""

    def __init__(self, code: str, body: Any, *, status: int, reason: str | None = None):
        sentence = _refusal_sentence(body) or _short(body)
        super().__init__(sentence if sentence.startswith(f"{code}:") else f"{code}: {sentence}", status=status, body=body)
        self.code = code
        self.reason = reason


class RunContextRequired(RunContextRefused):
    """428 RUN_CONTEXT_REQUIRED."""


class ToolError(GatewayError):
    """The tool ran and reported an error (JSON-RPC error or result.isError)."""


class GatewayUnreachable(GatewayError):
    """No HTTP answer at all: DNS failure, connection refused or reset, timeout.

    The gateway (or the network to it) is not there; nothing was decided about
    the request. failures.py classifies it as a system condition."""


class DelegateFailed(ToolError):
    """The A2A delegate answered, but its task ended FAILED / REJECTED / CANCELED."""


class DelegateDeviated(DelegateFailed):
    """The A2A delegate answered with an outcome the gateway did not judge
    `declared` against the delegate's contract, reported none, or reported one
    outside the outcomes this agent is built to handle.
    The fraud check failed: the run errors, as with an unreachable delegate.
    `basis_conformance` is set when the deviation is the basis's (missing, invalid, none)."""

    basis_conformance: str | None = None


def raise_for_version_conflict(result: Any, tool: str) -> None:
    """applications_set_recommendation answers HTTP 200 with {"ok": false, "error":
    "version_conflict"} when the application changed since the version the
    recommendation was decided against: that is a failed run (`tool_failed`), the
    recommendation is not recorded."""
    if isinstance(result, dict) and result.get("ok") is False and result.get("error") == "version_conflict":
        raise ToolError(
            f"{tool}: version_conflict: decided against version {result.get('expected_version')}, "
            f"the application is at version {result.get('current_version')}",
            body=result,
        )


@dataclass(frozen=True)
class DelegateAnswer:
    """A delegate's answer as the gateway checked it: the verdict JSON from
    the task's message, and the outcome id and its conformance."""

    verdict: dict[str, Any]
    outcome_id: str
    conformance: str
    # How the gateway judged the delegate's basis (ok, capped; anything else raised
    # DelegateDeviated), and the caller basis text it returned (header, else metadata).
    basis_conformance: str = ""
    basis: str | None = None

    @property
    def variant(self) -> str:
        return self.outcome_id.split(".", 1)[1] if "." in self.outcome_id else ""


def _short(value: Any, limit: int = 200) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def is_handle(value: Any) -> bool:
    """Whether `value` is a run handle the client may keep and echo: starts
    `brr_`, at most HANDLE_MAX bytes of visible ASCII. Nothing else about it
    is read: a handle is opaque."""
    return (isinstance(value, str) and value.startswith(HANDLE_PREFIX) and len(value) <= HANDLE_MAX
            and all("!" <= c <= "~" for c in value))


def redact_handle(text: str, handle: str | None) -> str:
    """`text` with the handle replaced, for a log line that quotes an error."""
    return text.replace(handle, "<run handle>") if handle else text


# Any run handle inside a text: `brr_<version>.<kid>.<sealed>`.
HANDLE_IN_TEXT = re.compile(r"brr_[A-Za-z0-9]+\.[A-Za-z0-9-]{1,16}\.[A-Za-z0-9_-]+")


class HandleRedactor(logging.Filter):
    """A log filter that replaces every run handle in a record with `<run handle>`.

    The agent's own lines never carry a handle, but the libraries it uses do
    when their logs are on: httpx names the request URL at INFO (the end route
    has the handle in its path) and the OpenAI SDK the request headers at
    DEBUG. Installed on every handler of the root logger (install_handle_redactor),
    so no line of any logger reaches an output with a handle in it."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        if "brr_" in message:
            record.msg = HANDLE_IN_TEXT.sub("<run handle>", message)
            record.args = None
        return True


def install_handle_redactor(logger: logging.Logger | None = None) -> HandleRedactor:
    """Put one HandleRedactor on every handler of `logger` (the root logger by default)."""
    target = logger or logging.getLogger()
    redactor = HandleRedactor()
    for handler in target.handlers:
        if not any(isinstance(f, HandleRedactor) for f in handler.filters):
            handler.addFilter(redactor)
    return redactor


def _error_member(body: Any) -> dict[str, Any]:
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            return err
        return body
    return {}


def _refusal_sentence(body: Any) -> str | None:
    """The human sentence of a refusal (`error.message`, or `message`)."""
    err = _error_member(body)
    message = err.get("message")
    return message if isinstance(message, str) else None


def refusal_code(body: Any) -> str | None:
    """The run refusal code a body carries: its `code` member, or the code its
    sentence starts with (`RUN_CONTEXT_REQUIRED: ...`). None for any other answer."""
    err = _error_member(body)
    code = err.get("code")
    if isinstance(code, str) and code in RUN_CONTEXT_CODES:
        return code
    sentence = _refusal_sentence(body) or ""
    for known in RUN_CONTEXT_CODES:
        if sentence.startswith(f"{known}:"):
            return known
    return None


def run_context_member(body: Any) -> dict[str, Any]:
    """The refusal's `run_context` member (its reason, the AI System, what was presented)."""
    err = _error_member(body)
    member = err.get("run_context")
    if isinstance(member, dict):
        return member
    for detail in err.get("details") or []:  # google.rpc shape (A2A v1, Gemini)
        if isinstance(detail, dict) and str(detail.get("@type", "")).endswith("/RunContext"):
            return detail
    return {}


def run_context_refusal(status: int, body: Any) -> RunContextRefused | None:
    """The typed run refusal for a 428 or 403 answer that carries a run code."""
    if status not in (403, 428):
        return None
    code = refusal_code(body)
    if code is None:
        return None
    reason = run_context_member(body).get("reason")
    cls = RunContextRequired if code == RUN_CONTEXT_REQUIRED else RunContextRefused
    return cls(code, body, status=status, reason=reason if isinstance(reason, str) else None)


# --------------------------------------------------------------------------- #
# Run context
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class HeldRun:
    """The run a held call was made in, as the approval store keeps it: the
    agent's own id for it, and its latest handle with when it was received
    (epoch seconds), or None when the run had none."""

    run_id: str
    handle: str | None = field(default=None, repr=False)
    handle_received_at: float | None = None

    def fresh_handle(self, now: float | None = None) -> str | None:
        """The handle while it still opens (issued under HANDLE_TTL_SECONDS ago,
        less HANDLE_REUSE_MARGIN_SECONDS), else None."""
        if not is_handle(self.handle) or self.handle_received_at is None:
            return None
        age = (time.time() if now is None else now) - self.handle_received_at
        return self.handle if 0 <= age < HANDLE_TTL_SECONDS - HANDLE_REUSE_MARGIN_SECONDS else None


@dataclass
class RunContext:
    """Correlation state for one run: the agent's own run id, the run handle,
    the trace, and the current turn/step. One turn per node; the turn seq
    increments per node.

    `run_id` is the agent's name for the run: in its log lines, its results
    and its approval store, and on the wire only as the asserted id of a run
    that has no handle yet (`asserted`; never once a handle is held). `handle`
    is the latest run handle the gateway returned; it is excluded from the
    repr so no log line can carry it. `root` is the run's root task id once the
    gateway named it (POST /v1/runs). A context with `asserted` false sends no
    run header until it holds a handle: an approved retry whose approval token
    names the held run."""

    run_id: str
    trace_id: str = field(default_factory=lambda: secrets.token_hex(16))
    turn_seq: int = 0
    turn_id: str | None = None
    step: str | None = None
    handle: str | None = field(default=None, repr=False)
    handle_received_at: float | None = None
    root: str | None = None
    opened: bool = False
    asserted: bool = True
    closed: bool = False
    calls: int = 0
    # The run's declared data scope: key -> value, first value binds.
    scope: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.run_id or len(self.run_id) > RUN_ID_MAX:
            raise ValueError(f"run id must be 1..{RUN_ID_MAX} characters: {self.run_id!r}")
        if self.run_id.startswith(HANDLE_PREFIX):
            raise ValueError(f"an own run id must not start {HANDLE_PREFIX!r}: the gateway reads that as a handle")
        if len(self.trace_id) != 32:
            raise ValueError("trace id must be 32 hex characters")
        if self.handle is not None and not is_handle(self.handle):
            raise ValueError("not a run handle")

    def run_header(self) -> str | None:
        """What x-brutor-run-id carries on the next call: the latest handle,
        else the own run id when the run asserts it, else nothing."""
        if self.handle is not None:
            return self.handle
        return self.run_id if self.asserted else None

    def keep(self, value: Any, now: float | None = None) -> bool:
        """Keep `value` as the run's latest handle when it is one."""
        if not is_handle(value):
            return False
        self.handle = value
        self.handle_received_at = time.time() if now is None else now
        return True

    def held(self) -> HeldRun:
        """This run as a held call's approval keeps it."""
        return HeldRun(self.run_id, self.handle, self.handle_received_at)

    def label(self) -> str:
        """The run in a log line: the own id, and the root once known. Never the handle."""
        return f"{self.run_id} root={self.root}" if self.root else self.run_id

    def enter(self, step_id: str, turn: tuple[str, int] | None = None) -> None:
        """Record the step and turn of the next call. An explicit `turn`
        (id, seq) wins; otherwise a new turn starts whenever the step changes."""
        if turn is not None:
            turn_id, turn_seq = turn
            if not turn_id or len(turn_id) > TURN_ID_MAX:
                raise ValueError(f"turn id must be 1..{TURN_ID_MAX} characters: {turn_id!r}")
            if int(turn_seq) < 1:
                raise ValueError("turn seq starts at 1")
            self.turn_id, self.turn_seq = turn_id, int(turn_seq)
        elif step_id != self.step or self.turn_id is None:
            self.turn_seq += 1
            self.turn_id = f"t{self.turn_seq}"
        self.step = step_id

    def declare(self, key: str, value: str) -> None:
        """Bind `key` to `value` for the rest of the run. The gateway keeps the
        first value of a key, so a different later value is an agent bug and
        raises here rather than being sent."""
        for what, text in (("key", key), ("value", value)):
            if not text or any(c in _SCOPE_FORBIDDEN for c in text):
                raise ValueError(f"scope {what} must be non-empty without ; , = or whitespace: {text!r}")
        bound = self.scope.get(key)
        if bound is not None and bound != value:
            raise ValueError(f"run {self.run_id} already declared {key}={bound}, not {value}")
        self.scope[key] = value

    def scope_header(self) -> str | None:
        return "; ".join(f"{k}={v}" for k, v in self.scope.items()) or None

    def new_traceparent(self) -> str:
        return f"00-{self.trace_id}-{secrets.token_hex(8)}-01"


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #
class Gateway:
    """Synchronous client for the Brutor Core Gateway.

    `http` may be injected (tests use an httpx.MockTransport); the OpenAI SDK
    client shares it so the LLM path is exercised the same way. `release` is
    the agent's implementation identity; by default the installed
    distribution's name and version plus settings.agent_build.
    """

    def __init__(
        self,
        settings: Settings,
        http: httpx.Client | None = None,
        release: AgentRelease | None = None,
        credential: Credential | None = None,
    ):
        self.settings = settings
        self.credential = credential or from_settings(
            settings.credential, settings.api_key, settings.workload_audience,
            gateway_url=settings.gateway_url, public_url=settings.gateway_public_url)
        self.release = release or current_release(settings.agent_build)
        self.base = settings.gateway_url.rstrip("/")
        # With proof of possession the client itself signs every request (the
        # SDK's adapter: the token, a proof for this method and URL, the
        # gateway's nonce), the OpenAI SDK's requests included, as they share it.
        signer = self.credential.httpx_auth()
        self.http = http or httpx.Client(timeout=settings.http_timeout_seconds, auth=signer)
        if signer is not None and http is not None:
            self.http.auth = signer
        self.ctx: RunContext | None = None
        # The run handle of a hooked session (runtime_hooks `required`): when set,
        # its X-Brutor-Run-Id replaces the agent's own run id on every call, so the
        # call is a step of the hooked run. None = the agent's own run id.
        self.run_headers: Callable[[], dict[str, str]] | None = None
        self._rpc_id = 0
        self._openai = None
        # Models the gateway told us are Responses-only; learned once per process.
        self.responses_only: set[str] = set()

    # -- run lifecycle ------------------------------------------------------
    def begin_run(self, run_id: str, scope: dict[str, str] | None = None, *, resume: HeldRun | None = None) -> RunContext:
        """Start the agent's context for a run (no request is made: open_run()
        opens it at the gateway). `scope` is declared from the run's first call
        on. `resume` re-joins a held run for the approved retry: its handle
        while it is fresh, else no run header (the approval token joins it)."""
        if self.ctx is not None and not self.ctx.closed:
            log.warning("run=%s replaced an open run %s", run_id, self.ctx.label())
        if resume is not None:
            handle = resume.fresh_handle()
            ctx = RunContext(run_id=run_id, handle=handle,
                             handle_received_at=resume.handle_received_at if handle else None, asserted=False)
        else:
            ctx = RunContext(run_id=run_id)
        for key, value in (scope or {}).items():
            ctx.declare(key, value)
        self.ctx = ctx
        return ctx

    def declare_scope(self, key: str, value: str) -> None:
        """Add a record to the open run's data scope (from the next call on)."""
        if self.ctx is None:
            raise ValueError("a data scope requires an open run")
        self.ctx.declare(key, value)

    @contextmanager
    def run(self, run_id: str, scope: dict[str, str] | None = None, *, resume: HeldRun | None = None) -> Iterator[RunContext]:
        ctx = self.begin_run(run_id, scope, resume=resume)
        try:
            yield ctx
        finally:
            self.ctx = None

    def open_run(self) -> RunContext:
        """POST /v1/runs: open the current run at the gateway before its first
        call, so every step carries a handle (continuity `handle`), which an
        AI System requires for its protected actions. The run lapses if it
        takes no step within ten minutes.

        201 -> the handle (X-Brutor-Run-Id, the same as the body's `run`) is
        kept and the root recorded. A refusal raises: RunContextRefused
        (403 RUN_PRINCIPAL_REQUIRED), PolicyBlocked (another 403),
        GatewayError (429 principal ceilings, 503), GatewayUnreachable."""
        ctx = self.ctx
        if ctx is None:
            raise ValueError("open_run() needs a run context: call it inside gw.run(...)")
        if ctx.handle is not None or ctx.calls:
            raise ValueError(f"run {ctx.run_id} is already under way; a run is opened before its first call")
        hdr = self._plain_headers()
        hdr["Accept"] = "application/json"
        started = time.monotonic()
        try:
            response = self.http.post(f"{self.base}{RUNS_PATH}", headers=hdr)
        except httpx.HTTPError as exc:
            self._log_call("run_open", "api", "error", None, (time.monotonic() - started) * 1000)
            raise GatewayUnreachable(f"opening run {ctx.run_id} failed: {exc}") from exc
        self._log_call("run_open", "api", response.status_code, None, (time.monotonic() - started) * 1000)
        payload = self._parse_body(response)
        if response.status_code != 201:
            self._raise_for_status(response, payload)
            raise GatewayError(f"POST {RUNS_PATH} answered {response.status_code}, not 201: {_short(payload)}",
                               status=response.status_code, body=payload)
        handle = response.headers.get(RUN_ID_HEADER)
        body = payload if isinstance(payload, dict) else {}
        if not is_handle(handle) or body.get("run") != handle:
            raise GatewayError(f"POST {RUNS_PATH} returned no run handle (or a body that disagrees with its header)",
                               status=response.status_code)
        ctx.keep(handle)
        root = body.get("root_task_id")
        ctx.root = root if isinstance(root, str) and root else None
        ctx.opened = True
        log.info("run=%s opened by the agent (POST %s), AI System %s, lapses unused at %s", ctx.label(), RUNS_PATH,
                 body.get("ai_system_id") or "-", body.get("expires_at") or "-")
        return ctx

    def _send_in_run(self, send: Callable[[], T]) -> T:
        """Make a governed call; when the AI System requires a run handle for it
        (428 RUN_CONTEXT_REQUIRED) and the run is the agent's own and holds
        none yet, open the run (POST /v1/runs) and send the call once more."""
        try:
            return send()
        except RunContextRequired:
            ctx = self.ctx
            if ctx is None or ctx.handle is not None or ctx.opened or not ctx.asserted or ctx.calls:
                raise
            log.info("run=%s the AI System requires a run handle for this call; opening the run", ctx.label())
            self.open_run()
            return send()

    # -- headers ------------------------------------------------------------
    def headers(
        self,
        step_id: str | None = None,
        step_name: str | None = None,
        *,
        turn: tuple[str, int] | None = None,
        run_end: str | None = None,
        outcome_id: str | None = None,
        approval_token: str | None = None,
    ) -> dict[str, str]:
        """Build the per-call header set. Outside a run (ctx is None) only the
        auth and agent release headers are produced (approval polls are not
        proxied actions). The release headers are on every call."""
        h = self._plain_headers()
        ctx = self.ctx
        if ctx is not None:
            run_header = ctx.run_header()
            if run_header is not None:
                h[RUN_ID_HEADER] = run_header
            if self.run_headers is not None:
                handle = self.run_headers()
                # The hooked session's handle replaces the run's own (the same header,
                # whatever its case).
                for name in [k for k in h if k.lower() in {n.lower() for n in handle}]:
                    del h[name]
                h.update(handle)
            h[TRACEPARENT_HEADER] = ctx.new_traceparent()
            scope = ctx.scope_header()
            if scope:
                h[RUN_SCOPE_HEADER] = scope
            if step_id:
                if len(step_id) > STEP_ID_MAX:
                    raise ValueError(f"step id longer than {STEP_ID_MAX}: {step_id!r}")
                ctx.enter(step_id, turn)
                h[TURN_ID_HEADER] = ctx.turn_id or ""
                h[TURN_SEQ_HEADER] = str(ctx.turn_seq)
                h[STEP_ID_HEADER] = step_id
                h[STEP_NAME_HEADER] = (step_name or step_id)[:STEP_NAME_MAX]
        elif step_id:
            raise ValueError("step headers require an open run")

        if run_end is not None:
            if ctx is None:
                raise ValueError("a run-end header requires an open run")
            if run_end not in TERMINAL_STATES:
                raise ValueError(
                    f"X-Brutor-Run-End must be a literal terminal state, got {run_end!r}"
                )
            h[RUN_END_HEADER] = run_end
            if outcome_id is not None:
                if run_end not in OUTCOME_STATES:
                    raise ValueError(f"an outcome is reported on a completed run only, not {run_end!r}")
                h[OUTCOME_ID_HEADER] = outcomes.validate(outcome_id)
        elif outcome_id is not None:
            raise ValueError("X-Brutor-Outcome-Id is only sent on the run-closing call, beside X-Brutor-Run-End")

        if approval_token:
            h[APPROVAL_TOKEN_HEADER] = approval_token
        return h

    def _plain_headers(self) -> dict[str, str]:
        """The credential, the tenant and the release: every request has them."""
        return {
            # Asked for on every call: a workload token is fetched again
            # once half its lifetime has passed. Empty with DPoP: the client's
            # signer adds the token and a proof to each request.
            **self.credential.authorization(),
            "X-Tenant-ID": self.settings.tenant_id,
            **self.release.headers(),
        }

    # -- helpers --------------------------------------------------------------
    def _keep_handle(self, headers: Any, status: int, body: Any = None) -> None:
        """Keep the run handle a response returns (every governed response
        carries a fresh one, holds and refusals included), except a run
        refusal's: the run it would name is not this run."""
        ctx = self.ctx
        if ctx is None or headers is None:
            return
        if run_context_refusal(int(status or 0), body) is not None:
            return
        ctx.keep(headers.get(RUN_ID_HEADER))

    def _note_response(self, response: httpx.Response | Any, *, run_end: str | None) -> None:
        """Count the call and remember whether the run has been closed by a
        header (the handle was kept before the status was judged)."""
        ctx = self.ctx
        if ctx is None:
            return
        ctx.calls += 1
        status = getattr(response, "status_code", 0)
        if run_end is not None and 200 <= int(status) < 300 and int(status) != 202:
            ctx.closed = True

    def _log_call(self, kind: str, target: str, status: int | str, step: str | None, ms: float, node: str | None = None) -> None:
        ctx = self.ctx
        log.info(
            "gateway kind=%s target=%s status=%s node=%s step=%s turn=%s run=%s ms=%.0f",
            kind,
            target,
            status,
            node or "-",
            step or "-",
            ctx.turn_id if ctx and step else "-",
            ctx.label() if ctx else "-",
            ms,
        )

    @staticmethod
    def _parse_body(response: httpx.Response) -> Any:
        ctype = response.headers.get("content-type", "")
        text = response.text
        if "text/event-stream" in ctype:
            last: Any = None
            for line in text.splitlines():
                if line.startswith("data:"):
                    chunk = line[5:].strip()
                    if not chunk:
                        continue
                    try:
                        last = json.loads(chunk)
                    except json.JSONDecodeError:
                        continue
            return last if last is not None else text
        try:
            return response.json()
        except (json.JSONDecodeError, ValueError):
            return text

    @staticmethod
    def _approval_info(payload: Any) -> tuple[str, str | None] | None:
        candidates = []
        if isinstance(payload, dict):
            candidates.append(payload)
            err = payload.get("error")
            if isinstance(err, dict) and isinstance(err.get("data"), dict):
                candidates.append(err["data"])
        for cand in candidates:
            if cand.get("approval_required"):
                approval_id = (
                    cand.get("approval_request_id")
                    or cand.get("approval_id")
                    or cand.get("request_id")
                    or cand.get("id")
                )
                if approval_id:
                    return str(approval_id), cand.get("poll_url")
        return None

    def _raise_for_status(self, response: httpx.Response, payload: Any) -> None:
        status = response.status_code
        refused = run_context_refusal(status, payload)
        if refused is not None:
            raise refused
        if status == 202:
            info = self._approval_info(payload)
            if info:
                raise ApprovalRequired(info[0], info[1], payload)
        if status == 403:
            if _mentions_run_policy_denied(payload):
                raise RunPolicyDenied(payload, status=status, requirement=_run_requirement(payload),
                                      header=response.headers.get("brutor-run-requirement"))
            raise PolicyBlocked(payload, status=status)
        if status == 428:
            info = self._approval_info(payload)
            if info:
                raise ApprovalRequired(info[0], info[1], payload)
        if status >= 400:
            raise GatewayError(f"gateway returned {status}: {_short(payload)}", status=status, body=payload)

    @staticmethod
    def _loads_tolerant(text: str) -> Any:
        """Parse JSON out of a model or tool text; tolerate code fences."""
        stripped = text.strip()
        if stripped.startswith("```"):
            stripped = stripped.strip("`")
            if stripped.lower().startswith("json"):
                stripped = stripped[4:]
        try:
            return json.loads(stripped)
        except (json.JSONDecodeError, TypeError):
            start, end = stripped.find("{"), stripped.rfind("}")
            if start != -1 and end > start:
                try:
                    return json.loads(stripped[start : end + 1])
                except json.JSONDecodeError:
                    return None
            return None

    # -- LLM -----------------------------------------------------------------
    @property
    def openai(self):
        if self._openai is None:
            from openai import OpenAI

            self._openai = OpenAI(
                base_url=f"{self.base}/v1/proxy/llm",
                # Not a credential: every call's Authorization comes from
                # headers() or, with DPoP, from the client's signer, and
                # replaces the one the OpenAI SDK builds.
                api_key="per-call",
                http_client=self.http,
                max_retries=0,
                timeout=self.settings.http_timeout_seconds,
            )
        return self._openai

    def llm(
        self,
        model: str,
        messages: list[dict[str, Any]],
        *,
        json: bool = True,
        api: str | None = None,
        step_id: str | None = None,
        step_name: str | None = None,
        turn: tuple[str, int] | None = None,
        node: str | None = None,
        run_end: str | None = None,
        outcome_id: str | None = None,
    ) -> Any:
        """Model call through the gateway on the chat or the responses route.

        `api` is "chat" or "responses" (None = chat unless the model is known
        to be responses-only). Returns the parsed JSON object when `json` is
        true (raises GatewayError if the model returned none), else the raw
        text. No temperature or top_p is ever sent on either route."""
        if api is None:
            api = "responses" if model in self.responses_only else "chat"
        if api not in LLM_APIS:
            raise ValueError(f"unknown LLM api {api!r}; expected one of {LLM_APIS}")
        if api == "chat" and model in self.responses_only:
            api = "responses"

        def send(route: str) -> str:
            # Built per attempt: each one carries the run's latest handle.
            hdr = self.headers(step_id, step_name, turn=turn, run_end=run_end, outcome_id=outcome_id)
            if route == "chat":
                return self._chat(model, messages, json, hdr, step_id, node)
            return self._responses(model, messages, json, hdr, step_id, node)

        def call() -> str:
            if api != "chat":
                return send("responses")
            try:
                return send("chat")
            except GatewayError as exc:
                if exc.status == 400 and RESPONSES_ONLY_MARKER in _short(exc.body, 2000).lower():
                    log.warning(
                        "model=%s is Responses-only per the gateway; retrying on /responses and remembering it "
                        "(set DRAFTER_API/CLASSIFIER_API=responses to skip this round trip)",
                        model,
                    )
                    self.responses_only.add(model)
                    return send("responses")
                raise

        content = self._send_in_run(call)
        if not json:
            return content
        parsed = self._loads_tolerant(content)
        if not isinstance(parsed, dict):
            raise GatewayError(f"model {model} did not return a JSON object: {_short(content)}")
        return parsed

    def _chat(self, model: str, messages: list[dict[str, Any]], json: bool, hdr: dict[str, str], step_id: str | None, node: str | None = None) -> str:
        """POST /v1/proxy/llm/chat/completions via the OpenAI SDK."""
        import openai as openai_sdk

        kwargs: dict[str, Any] = {"model": model, "messages": messages, "extra_headers": hdr}
        if json:
            kwargs["response_format"] = {"type": "json_object"}
        started = time.monotonic()
        try:
            raw = self.openai.chat.completions.with_raw_response.create(**kwargs)
        except openai_sdk.APIStatusError as exc:
            self._log_call("llm", model, exc.status_code, step_id, (time.monotonic() - started) * 1000, node)
            raise self._llm_status_error(exc) from exc
        except openai_sdk.APIError as exc:
            self._log_call("llm", model, "error", step_id, (time.monotonic() - started) * 1000, node)
            raise self._llm_transport_error("llm call failed", exc) from exc
        self._log_call("llm", model, raw.status_code, step_id, (time.monotonic() - started) * 1000, node)
        self._keep_handle(raw.headers, raw.status_code)
        self._note_response(raw, run_end=hdr.get(RUN_END_HEADER))
        completion = raw.parse()
        return completion.choices[0].message.content or ""

    def _responses(self, model: str, messages: list[dict[str, Any]], json: bool, hdr: dict[str, str], step_id: str | None, node: str | None = None) -> str:
        """POST /v1/proxy/llm/responses via the OpenAI SDK.

        The gateway accepts `model`, `input` (a string or a list of {role,
        content} items), `instructions`, `max_output_tokens`, `stream` and
        passes other fields (such as `text.format`) through to the upstream.
        Messages are sent as `input` items so the system prompt stays a system
        role on the governed chat view. The text is read from `output_text`
        when present, else from output[].content[] items of type output_text."""
        import openai as openai_sdk

        kwargs: dict[str, Any] = {"model": model, "input": messages, "extra_headers": hdr}
        if json:
            kwargs["text"] = {"format": {"type": "json_object"}}
        started = time.monotonic()
        try:
            raw = self.openai.responses.with_raw_response.create(**kwargs)
        except openai_sdk.APIStatusError as exc:
            self._log_call("llm_responses", model, exc.status_code, step_id, (time.monotonic() - started) * 1000, node)
            raise self._llm_status_error(exc) from exc
        except openai_sdk.APIError as exc:
            self._log_call("llm_responses", model, "error", step_id, (time.monotonic() - started) * 1000, node)
            raise self._llm_transport_error("llm responses call failed", exc) from exc
        self._log_call("llm_responses", model, raw.status_code, step_id, (time.monotonic() - started) * 1000, node)
        self._keep_handle(raw.headers, raw.status_code)
        self._note_response(raw, run_end=hdr.get(RUN_END_HEADER))
        try:
            data = raw.http_response.json()
        except ValueError as exc:
            raise GatewayError(f"responses route returned non-JSON: {_short(raw.http_response.text)}") from exc
        return self._responses_text(data)

    @staticmethod
    def _responses_text(data: Any) -> str:
        if not isinstance(data, dict):
            return ""
        text = data.get("output_text")
        if isinstance(text, str) and text:
            return text
        chunks: list[str] = []
        for item in data.get("output") or []:
            if not isinstance(item, dict) or item.get("type") not in (None, "message"):
                continue
            for part in item.get("content") or []:
                if isinstance(part, dict) and part.get("type") in ("output_text", "text") and isinstance(part.get("text"), str):
                    chunks.append(part["text"])
        return "".join(chunks)

    @staticmethod
    def _llm_transport_error(what: str, exc: Any) -> GatewayError:
        """An SDK error without an HTTP status: a connection error or timeout is
        GatewayUnreachable; anything else (a response the SDK could not
        validate) stays a plain GatewayError."""
        import openai as openai_sdk

        if isinstance(exc.__cause__, CredentialError):
            # The request was never sent: the credential could not be had (the
            # token exchange refused it). Not the gateway being unreachable.
            raise exc.__cause__
        if isinstance(exc, openai_sdk.APIConnectionError):  # includes APITimeoutError
            return GatewayUnreachable(f"{what}: {exc}")
        return GatewayError(f"{what}: {exc}")

    def _llm_status_error(self, exc: Any) -> GatewayError:
        # The SDK keeps only body["error"] when that key exists, which for the
        # gateway's {"error": "<code>", "message": "..."} drops the message.
        # Prefer the full response JSON.
        body: Any = None
        response = getattr(exc, "response", None)
        if response is not None:
            try:
                body = response.json()
            except ValueError:
                body = None
        if body is None:
            body = exc.body if exc.body is not None else str(exc)
        if response is not None:
            self._keep_handle(response.headers, exc.status_code, body)
        refused = run_context_refusal(exc.status_code, body)
        if refused is not None:
            return refused
        if exc.status_code == 403:
            return PolicyBlocked(body)
        return GatewayError(f"llm call failed ({exc.status_code}): {_short(body)}", status=exc.status_code, body=body)

    # -- MCP -----------------------------------------------------------------
    def mcp_call(
        self,
        server_id: str,
        tool: str,
        arguments: dict[str, Any],
        *,
        step_id: str | None = None,
        step_name: str | None = None,
        turn: tuple[str, int] | None = None,
        node: str | None = None,
        run_end: str | None = None,
        outcome_id: str | None = None,
        approval_token: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> Any:
        """Raw JSON-RPC tools/call. `extra_headers` are sent as they are (the
        forged-verdict scene sends outcome headers a caller must not be believed on). Returns the parsed JSON from
        result.content[0].text when it parses, else the raw text."""
        self._rpc_id += 1
        body = {
            "jsonrpc": "2.0",
            "id": self._rpc_id,
            "method": "tools/call",
            "params": {
                "name": tool,
                "arguments": arguments,
                # MCP 2026-07-28 per-request client identity; the agent sends no
                # initialize (the servers are stateless, and a handshake would
                # be an extra governed action in every run), so this is the
                # only clientInfo the gateway sees.
                "_meta": {MCP_CLIENT_INFO_META_KEY: self.release.client_info()},
            },
        }

        def send() -> tuple[httpx.Response, Any]:
            hdr = self.headers(step_id, step_name, turn=turn, run_end=run_end, outcome_id=outcome_id,
                               approval_token=approval_token)
            hdr["Content-Type"] = "application/json"
            hdr["Accept"] = "application/json, text/event-stream"
            hdr.update(extra_headers or {})
            started = time.monotonic()
            try:
                response = self.http.post(f"{self.base}/v1/proxy/mcp/{server_id}", json=body, headers=hdr)
            except httpx.HTTPError as exc:
                self._log_call("mcp", tool, "error", step_id, (time.monotonic() - started) * 1000, node)
                raise GatewayUnreachable(f"mcp call {tool} failed: {exc}") from exc
            self._log_call("mcp", tool, response.status_code, step_id, (time.monotonic() - started) * 1000, node)
            payload = self._parse_body(response)
            self._keep_handle(response.headers, response.status_code, payload)
            self._raise_for_status(response, payload)
            refused = _mcp_run_policy_refusal(payload)
            if refused is not None:
                raise RunPolicyDenied(payload, status=response.status_code, requirement=refused,
                                      header=response.headers.get("brutor-run-requirement"))
            return response, payload

        response, payload = self._send_in_run(send)
        self._note_response(response, run_end=run_end)
        if not isinstance(payload, dict):
            raise GatewayError(f"mcp call {tool}: non-JSON response: {_short(payload)}", body=payload)
        if payload.get("error"):
            err = payload["error"]
            msg = err.get("message", err) if isinstance(err, dict) else err
            raise ToolError(f"{tool}: {msg}", status=response.status_code, body=payload)
        result = payload.get("result") or {}
        content = result.get("content") or []
        text = ""
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                text = part["text"]
                break
        if result.get("isError"):
            raise ToolError(f"{tool}: {_short(text or result)}", status=response.status_code, body=payload)
        parsed = self._loads_tolerant(text) if text else None
        return parsed if parsed is not None else text

    def skill_run(
        self,
        skill_name: str,
        script: str,
        args: dict[str, Any],
        **hdr: Any,
    ) -> Any:
        """Run one skill script on the skills MCP server (tool skills__run_script)."""
        return self.mcp_call(
            self.settings.skills_mcp_server_id,
            "skills__run_script",
            {"skill_name": skill_name, "script": script, "args": args},
            **hdr,
        )

    # -- A2A -----------------------------------------------------------------
    def a2a_delegate(
        self,
        card_id: str,
        capability: str,
        payload: dict[str, Any],
        *,
        subject: dict[str, Any] | None = None,
        expected_outcomes: Collection[str] | None = None,
        step_id: str | None = None,
        step_name: str | None = None,
        turn: tuple[str, int] | None = None,
        node: str | None = None,
    ) -> DelegateAnswer:
        """Delegate to a remote agent via the gateway's outbound A2A route.

        Returns the verdict JSON found in task.status.message.parts[0].text with
        the delegate's outcome as the gateway checked it. Raises DelegateFailed
        when the task ended FAILED / REJECTED / CANCELED, and DelegateDeviated
        when the checked outcome is not `declared`, is missing, or (with
        `expected_outcomes`) is not one this agent is built to handle. Never
        closes the run: a delegation is not the last action of a run.

        `payload` travels as one text part (the screener reads it, and the
        gateway's A2A guardrails scan text parts only). `subject`, when given,
        adds a data part naming the record the message is about, which is what
        the AI System's `a2a:<card>` data-scope rule reads."""
        import uuid

        body = {
            "target_card_id": card_id,
            "capability": capability,
            "message": {
                "messageId": str(uuid.uuid4()),
                "role": "user",
                "parts": [{"kind": "text", "text": json.dumps(payload)}]
                + ([{"kind": "data", "data": subject}] if subject else []),
            },
        }

        def send() -> tuple[httpx.Response, Any]:
            hdr = self.headers(step_id, step_name, turn=turn)
            hdr["Content-Type"] = "application/json"
            started = time.monotonic()
            try:
                response = self.http.post(f"{self.base}/v1/proxy/a2a/outbound", json=body, headers=hdr)
            except httpx.HTTPError as exc:
                self._log_call("a2a", capability, "error", step_id, (time.monotonic() - started) * 1000, node)
                raise GatewayUnreachable(f"a2a delegation failed: {exc}") from exc
            self._log_call("a2a", capability, response.status_code, step_id, (time.monotonic() - started) * 1000, node)
            out = self._parse_body(response)
            self._keep_handle(response.headers, response.status_code, out)
            self._raise_for_status(response, out)
            return response, out

        response, out = self._send_in_run(send)
        self._note_response(response, run_end=None)
        if not isinstance(out, dict):
            raise GatewayError(f"a2a: non-JSON response: {_short(out)}", body=out)
        task = out.get("task") or out.get("result") or {}
        if not isinstance(task, dict):
            raise GatewayError(f"a2a: unexpected response shape: {_short(out)}", body=out)
        status = task.get("status") or {}
        state = str(status.get("state", "")).upper()
        if "FAILED" in state or "REJECTED" in state or "CANCELED" in state or "CANCELLED" in state:
            raise DelegateFailed(f"a2a task ended {state}: {_short(status)}", body=out)
        outcome_id, conformance = self._delegate_outcome(response, task, out)
        basis_conformance, basis = self._delegate_basis(response, task, out)
        if conformance != "declared":
            raise DelegateDeviated(
                f"a2a: the delegate's outcome {outcome_id!r} is {conformance or 'not judged by the gateway'} "
                f"(X-Brutor-Outcome-Conformance), not declared",
                body=out,
            )
        if outcome_id is None:
            raise DelegateDeviated("a2a: the gateway judged the outcome declared but returned no outcome id", body=out)
        if expected_outcomes is not None and outcome_id not in expected_outcomes:
            raise DelegateDeviated(
                f"a2a: the delegate answered {outcome_id!r}, not one of the outcomes this agent handles {sorted(expected_outcomes)}",
                body=out,
            )
        if basis_conformance not in BASIS_CONFORMANCE_RELIABLE:
            deviated = DelegateDeviated(
                f"a2a: the delegate's outcome basis is {basis_conformance or 'not judged by the gateway'} "
                f"(X-Brutor-Outcome-Basis-Conformance), not ok or capped",
                body=out,
            )
            deviated.basis_conformance = basis_conformance
            raise deviated
        parts = (status.get("message") or {}).get("parts") or []
        text = ""
        for part in parts:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                text = part["text"]
                break
        verdict = self._loads_tolerant(text) if text else None
        if not isinstance(verdict, dict):
            raise GatewayError(f"a2a: remote agent returned no JSON verdict: {_short(text or out)}", body=out)
        return DelegateAnswer(
            verdict=verdict, outcome_id=outcome_id, conformance=conformance,
            basis_conformance=basis_conformance, basis=basis,
        )

    @staticmethod
    def _delegate_basis(response: httpx.Response, task: dict[str, Any], out: Any) -> tuple[str | None, str | None]:
        """The gateway's basis conformance and the caller basis text, from the
        response headers (sync) or the final Task's metadata. Both carriers, when
        both carry a value, must agree."""
        meta = task.get("metadata")
        meta = meta if isinstance(meta, dict) else {}

        def pick(header: str, key: str) -> str | None:
            h = (response.headers.get(header) or "").strip() or None
            m = meta.get(key)
            m = m.strip() if isinstance(m, str) and m.strip() else None
            if h is not None and m is not None and h != m:
                raise DelegateDeviated(f"a2a: {header} {h[:64]!r} disagrees with the task metadata {key} {m[:64]!r}", body=out)
            return h if h is not None else m

        conformance = pick(OUTCOME_BASIS_CONFORMANCE_HEADER, OUTCOME_BASIS_CONFORMANCE_META)
        if conformance is not None and conformance not in BASIS_CONFORMANCE_VALUES:
            raise DelegateDeviated(f"a2a: unknown outcome basis conformance {conformance[:32]!r}", body=out)
        return conformance, pick(OUTCOME_BASIS_HEADER, OUTCOME_BASIS_META)

    @staticmethod
    def _delegate_outcome(response: httpx.Response, task: dict[str, Any], out: Any) -> tuple[str | None, str | None]:
        """The checked outcome (id, conformance) from the gateway's response
        headers (sync) or the final Task's metadata (streamed / async). When
        both carry a value they must agree; a disagreement is a deviation."""
        meta = task.get("metadata")
        meta = meta if isinstance(meta, dict) else {}

        def pick(header: str, key: str) -> str | None:
            h = (response.headers.get(header) or "").strip() or None
            m = meta.get(key)
            m = m.strip() if isinstance(m, str) and m.strip() else None
            if h is not None and m is not None and h != m:
                raise DelegateDeviated(f"a2a: {header} {h!r} disagrees with the task metadata {key} {m!r}", body=out)
            return h if h is not None else m

        outcome_id = pick(OUTCOME_ID_HEADER, OUTCOME_ID_META)
        conformance = pick(OUTCOME_CONFORMANCE_HEADER, OUTCOME_CONFORMANCE_META)
        if outcome_id is not None and not outcomes.OUTCOME_ID_RE.fullmatch(outcome_id):
            raise DelegateDeviated(f"a2a: malformed delegate outcome id {outcome_id[:128]!r}", body=out)
        if conformance is not None and conformance not in CONFORMANCE_VALUES:
            raise DelegateDeviated(f"a2a: unknown outcome conformance {conformance[:32]!r}", body=out)
        return outcome_id, conformance

    # -- run close and approvals -------------------------------------------------
    def end_run(self, state: str, outcome_id: str | None = None) -> bool:
        """Close the run via POST /v1/runs/{handle}/end with {"state", "outcome_id"},
        the run's latest handle in the path. Without a handle (no call of the
        run was answered) a warning and no-op: the gateway sweeps the run after
        its idle window. `outcome_id` is validated like the header."""
        if state not in TERMINAL_STATES:
            raise ValueError(f"unknown terminal state {state!r}")
        if outcome_id is not None:
            if state not in OUTCOME_STATES:
                raise ValueError(f"an outcome is reported on a completed run only, not {state!r}")
            outcomes.validate(outcome_id)
        ctx = self.ctx
        if ctx is None:
            log.warning("end_run(%s) called outside a run", state)
            return False
        if ctx.closed:
            log.info("run=%s already closed by header; end_run(%s) skipped", ctx.label(), state)
            return False
        if ctx.handle is None:
            log.warning(
                "run=%s cannot be closed as %s: it holds no run handle yet "
                "(no call of it was answered); the gateway will sweep it after the idle window",
                ctx.label(),
                state,
            )
            return False
        body: dict[str, Any] = {"state": state}
        if outcome_id is not None:
            body["outcome_id"] = outcome_id
        hdr = self._plain_headers()
        hdr["Content-Type"] = "application/json"
        started = time.monotonic()
        try:
            response = self.http.post(f"{self.base}{RUNS_PATH}/{ctx.handle}/end", json=body, headers=hdr)
        except httpx.HTTPError as exc:
            self._log_call("run_end", state, "error", None, (time.monotonic() - started) * 1000)
            log.error("run=%s end_run(%s) failed: %s", ctx.label(), state, redact_handle(str(exc), ctx.handle))
            return False
        self._log_call("run_end", state, response.status_code, None, (time.monotonic() - started) * 1000)
        if response.status_code >= 400:
            log.error("run=%s end_run(%s) rejected: %s %s", ctx.label(), state, response.status_code,
                      redact_handle(_short(response.text), ctx.handle))
            return False
        answered = self._parse_body(response)
        if isinstance(answered, dict) and isinstance(answered.get("root_task_id"), str) and ctx.root is None:
            ctx.root = answered["root_task_id"]
        ctx.closed = True
        return True

    def poll_approval(self, approval_id: str) -> dict[str, Any]:
        """GET /v1/approvals/{id}/poll -> {status, decision, token_used, approval_token?}. Not a step
        of any run: no run header."""
        hdr = self._plain_headers()
        hdr["Accept"] = "application/json"
        started = time.monotonic()
        try:
            response = self.http.get(f"{self.base}/v1/approvals/{approval_id}/poll", headers=hdr)
        except httpx.HTTPError as exc:
            self._log_call("approval_poll", approval_id, "error", None, (time.monotonic() - started) * 1000)
            raise GatewayUnreachable(f"approval poll failed: {exc}") from exc
        self._log_call("approval_poll", approval_id, response.status_code, None, (time.monotonic() - started) * 1000)
        if response.status_code == 404:
            return {"id": approval_id, "status": "not_found", "decision": "not_found"}
        payload = self._parse_body(response)
        if response.status_code >= 400:
            raise GatewayError(f"approval poll returned {response.status_code}: {_short(payload)}", status=response.status_code, body=payload)
        if not isinstance(payload, dict):
            raise GatewayError(f"approval poll: non-JSON response: {_short(payload)}", body=payload)
        return payload

    def close(self) -> None:
        self.http.close()
