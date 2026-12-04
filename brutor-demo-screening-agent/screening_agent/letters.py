"""The decision letter, written by a tool the agent runs in its own process.

Enterprise Edition variant only. Every other action of the agent goes through
the gateway; `write_file(path, kind, body)` does not: it writes a file on the
agent's own disk, out of the gateway's sight. With runtime hooks the gateway
decides it anyway. Each write is sent to the gateway's Decision API first
(`pre_tool_call`), runs only on an `allow`, and is reported afterwards
(`post_tool_call`), under the grants and argument policies `setup.py` declares
for the host tool `write_file`:

    a path outside /letters/       refused (argument_policy_denied); no file
    a decline letter               held for an underwriter (approval_required);
                                   the agent waits, the approved write runs
    any other letter in /letters/  allowed

The variant is opt-in. `BRUTOR_DEMO_RUNTIME_HOOKS=1` turns it on and needs the
optional extra `runtime-hooks` (the `brutor-runtime-hooks` package, licensed
for the Enterprise Edition); without the variable the agent writes no letter
file and never imports that package, so the Community Edition demo is
unchanged. The variable set without the package installed stops the agent at
start: a host that cannot ask the gateway must not run the tool.

One hook session per application run (`process_application`): `agent_startup`
opens the session's own run at the gateway, which the Admin Console lists with
source `hooks`; the session id is the agent's run id, so the two runs of one
application are found from each other. Files go under a root directory
(`LETTERS_ROOT`, default a fresh temporary directory per process): the letter
path `/letters/APP-1.md` is the file `<root>/letters/APP-1.md`.

`python -m screening_agent.letters scene` plays the scene `verify.py
--runtime-hooks` checks: a letter outside /letters/ (refused, no file), then a
decline letter (held; an underwriter approves it; the file is written). It
prints one JSON object per line: `held` with the approval id while it waits,
then `done` with the run and what each write did.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import importlib
import json
import logging
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Mapping

from .credential import DPOP

log = logging.getLogger("screening_agent.letters")

ENV_FLAG = "BRUTOR_DEMO_RUNTIME_HOOKS"
ROOT_ENV = "LETTERS_ROOT"
APPROVAL_WAIT_ENV = "RUNTIME_HOOKS_APPROVAL_WAIT_SECONDS"
DEFAULT_APPROVAL_WAIT = 300.0

TOOL = "write_file"
LETTERS_DIR = "/letters/"
FRAMEWORK = "langgraph"
SDK_MODULE = "brutor.runtime_hooks"
EXTRA_HINT = (
    "install the agent with the optional extra: pip install './brutor-demo-screening-agent[runtime-hooks]' "
    "--find-links <directory of the brutor-runtime-hooks wheel> (see README, Runtime hooks)"
)

# recommendation -> letter kind
KINDS: dict[str, str] = {"approve": "approval", "decline": "decline", "refer": "referral"}
LETTER_KINDS = frozenset(KINDS.values())
MAX_BODY_BYTES = 65536


class RuntimeHooksUnavailable(RuntimeError):
    """The variant was asked for, but the runtime hooks package is not installed."""


class LetterRefused(Exception):
    """The gateway (or the host's fail-closed rule) did not allow the write: nothing was written."""

    def __init__(self, verdict: Mapping[str, Any]):
        self.verdict = dict(verdict)
        reason = self.verdict.get("reason") or "denied"
        message = self.verdict.get("message")
        super().__init__(f"{reason}: {message}" if message else str(reason))

    @property
    def reason(self) -> str:
        return str(self.verdict.get("reason") or "denied")


# --------------------------------------------------------------------------- #
# The variant switch
# --------------------------------------------------------------------------- #
def hooks_required(environ: Mapping[str, str] | None = None) -> bool:
    """True when the AI System is in runtime hooks mode `required` (set
    RUNTIME_HOOKS_REQUIRED=1 after `setup.py --require-hooks`): every gateway call
    of a run then carries the hooked session's run handle."""
    environ = os.environ if environ is None else environ
    return str(environ.get("RUNTIME_HOOKS_REQUIRED", "")).strip().lower() in ("1", "true", "yes", "on")


def runtime_hooks_requested(environ: Mapping[str, str] | None = None) -> bool:
    """True for `BRUTOR_DEMO_RUNTIME_HOOKS=1`; False when unset, empty or `0`.
    Any other value is refused rather than guessed."""
    value = (os.environ if environ is None else environ).get(ENV_FLAG, "").strip()
    if value in ("", "0"):
        return False
    if value == "1":
        return True
    raise ValueError(f"{ENV_FLAG} must be 1 (on) or 0 (off), got {value!r}")


def load_sdk() -> Any:
    """The runtime hooks package, imported only here, or RuntimeHooksUnavailable."""
    try:
        return importlib.import_module(SDK_MODULE)
    except ImportError as exc:
        raise RuntimeHooksUnavailable(f"{ENV_FLAG}=1 needs the brutor-runtime-hooks package: {EXTRA_HINT}") from exc


def approval_wait(environ: Mapping[str, str] | None = None) -> float:
    """How long a held letter waits for the underwriter, in seconds."""
    raw = (os.environ if environ is None else environ).get(APPROVAL_WAIT_ENV, "").strip()
    if not raw:
        return DEFAULT_APPROVAL_WAIT
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{APPROVAL_WAIT_ENV} must be a number of seconds, got {raw!r}") from exc
    if not value > 0 or value != value or value == float("inf"):
        raise ValueError(f"{APPROVAL_WAIT_ENV} must be a positive number of seconds, got {raw!r}")
    return value


# --------------------------------------------------------------------------- #
# The tool
# --------------------------------------------------------------------------- #
def letter_args(application_id: str, recommendation: str, body: str, reason_code: str | None = None) -> dict[str, str]:
    """The `write_file` arguments of an application's decision letter. A decline
    letter names the reason it was decided for (`reason_code`): the lender's
    compliance policy refuses a decline letter without one."""
    kind = KINDS.get(recommendation)
    if kind is None:
        raise ValueError(f"no letter kind for recommendation {recommendation!r}")
    if not application_id or "/" in application_id or application_id in (".", ".."):
        raise ValueError(f"an application id cannot name a file: {application_id!r}")
    args = {"path": f"{LETTERS_DIR}{application_id}.md", "kind": kind, "body": body}
    if kind == "decline" and reason_code:
        args["reason_code"] = reason_code
    return args


class LetterStore:
    """`write_file(path, kind, body)` over a root directory.

    The path is an absolute POSIX path inside the root (`/letters/x.md` is
    `<root>/letters/x.md`). Which directories the agent may write to is the
    gateway's decision, not this class's; this class only refuses what cannot
    be a file of its root at all (a relative path, `..`, a NUL), so no answer
    of the gateway can make it write outside the root."""

    def __init__(self, root: Path):
        self.root = Path(root).resolve()

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> "LetterStore":
        configured = (os.environ if environ is None else environ).get(ROOT_ENV, "").strip()
        if configured:
            root = Path(configured)
            root.mkdir(parents=True, exist_ok=True)
        else:
            root = Path(tempfile.mkdtemp(prefix="brutor-demo-letters-"))
        return cls(root)

    def file_of(self, path: str) -> Path:
        if not isinstance(path, str) or not path.startswith("/") or "\x00" in path:
            raise ValueError(f"a letter path is an absolute path: {path!r}")
        parts = path.split("/")[1:]
        # The canonical form only: no empty, `.` or `..` segment, no trailing slash.
        if not parts or any(p in ("", ".", "..") for p in parts):
            raise ValueError(f"a letter path is a canonical absolute path to a file: {path!r}")
        target = self.root.joinpath(*parts)
        if self.root not in target.resolve().parents:
            raise ValueError(f"{path!r} is outside the letters root")
        return target

    def exists(self, path: str) -> bool:
        try:
            return self.file_of(path).is_file()
        except ValueError:
            return False

    def write_file(self, path: str, kind: str, body: str, reason_code: str | None = None) -> dict[str, Any]:
        # `reason_code` is what the gateway judged; the file is the letter alone.
        if kind not in LETTER_KINDS:
            raise ValueError(f"unknown letter kind {kind!r}; one of {sorted(LETTER_KINDS)}")
        if not isinstance(body, str):
            raise ValueError("a letter body is text")
        data = body.encode("utf-8")
        if len(data) > MAX_BODY_BYTES:
            raise ValueError(f"a letter body is at most {MAX_BODY_BYTES} bytes")
        target = self.file_of(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        # Written whole or not at all: a reader never sees half a letter.
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".write-")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.replace(tmp, target)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        return {"path": path, "kind": kind, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


# --------------------------------------------------------------------------- #
# The tool, through runtime hooks
# --------------------------------------------------------------------------- #
class HookAuth:
    """A bearer credential of the agent (its JWT-SVID with BRUTOR_CREDENTIAL
    `workload`, the development-stage key with `api_key`), in the shape the
    runtime hooks SDK asks for (`headers()`, `invalidate()`): the headers the
    agent's own gateway calls carry."""

    def __init__(self, credential: Any):
        self._credential = credential

    def headers(self) -> dict[str, str]:
        return dict(self._credential.authorization())

    def invalidate(self) -> None:
        invalidate = getattr(self._credential, "invalidate", None)
        if callable(invalidate):
            invalidate()

    def __repr__(self) -> str:
        return f"HookAuth({getattr(self._credential, 'kind', '?')})"


def hook_auth(credential: Any) -> Any:
    """What the runtime hooks SDK authenticates the Decision API calls with:
    the agent's own credential, in the form its identity's binding admits.

    With proof of possession (`dpop`, the default; the identity's binding is
    `pop`, which refuses any bearer token) it is the agent's `WorkloadAuth`
    itself, the one key pair and the token bound to it that sign the gateway
    client: the SDK's client then puts `Authorization: DPoP <token>` and a
    fresh proof for each request's method and URL on every Decision API call,
    and keeps the gateway's nonce. (A `WorkloadAuth` with `mtls=True` takes
    the same path: the SDK's client presents its X.509-SVID in the handshake.)
    A bearer credential is a `HookAuth`."""
    workload = getattr(credential, "auth", None)
    if getattr(credential, "kind", None) == DPOP and callable(workload):
        return workload()
    return HookAuth(credential)


class HookedLetters:
    """A hook session around `LetterStore.write_file`, for a synchronous caller.

    `with HookedLetters(...) as letters:` sends `agent_startup` (a refused start
    raises the SDK's `HookDenied`); `letters.write(args)` asks `pre_tool_call`,
    writes on `allow`, reports `post_tool_call`, and raises `LetterRefused` on
    anything else (a deny, a rejected or unresolved hold, no answer from the
    gateway); leaving the block sends `agent_shutdown`. The session's event
    loop lives as long as the block, in the caller's thread."""

    def __init__(
        self,
        store: LetterStore,
        interceptor: Any,
        *,
        agent_id: str,
        session_id: str,
        resolver: Any = None,
        agent_name: str | None = None,
        agent_version: str | None = None,
        sdk: Any = None,
    ):
        self.store = store
        self.interceptor = interceptor
        self.session_id = session_id
        self._sdk = sdk or load_sdk()
        self._session = self._sdk.HookSession(
            interceptor,
            agent_id=agent_id,
            framework=FRAMEWORK,
            tools=[TOOL],
            resolver=resolver,
            session_id=session_id,
            agent_name=agent_name,
            agent_version=agent_version,
        )
        self._runner: asyncio.Runner | None = None
        self._calls = 0
        self.root_task_id: str | None = None
        #: The receipt (`extensions.brutor.receipt`) of the session's last decision.
        self.receipt: Mapping[str, Any] | None = None

    # -- the session ----------------------------------------------------------
    def __enter__(self) -> "HookedLetters":
        self._runner = asyncio.Runner()
        try:
            self._runner.run(self._session.__aenter__())
        except BaseException:
            self._close_runner()
            raise
        self._note_receipt()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        try:
            if self._runner is not None:
                self._runner.run(self._session.__aexit__(exc_type, exc, tb))
        finally:
            self._close_runner()

    def _close_runner(self) -> None:
        runner, self._runner = self._runner, None
        if runner is None:
            return
        try:
            aclose = getattr(self.interceptor, "aclose", None)
            if callable(aclose):
                runner.run(aclose())
        finally:
            runner.close()

    def _run(self, coro: Any) -> Any:
        if self._runner is None:
            raise RuntimeError("use HookedLetters inside `with`")
        return self._runner.run(coro)

    def _note_receipt(self) -> None:
        receipt_of = getattr(self.interceptor, "receipt", None)
        receipt = receipt_of(self.session_id) if callable(receipt_of) else None
        if isinstance(receipt, Mapping):
            self.receipt = receipt
            if isinstance(receipt.get("root_task_id"), str):
                self.root_task_id = receipt["root_task_id"]

    def run_headers(self) -> dict[str, str]:
        """The session's run handle as the header the agent's gateway calls send."""
        return self._session.run_headers()

    # -- the agent's final output ---------------------------------------------
    def deliver(self, text: str) -> tuple[str, dict[str, Any]]:
        """The agent's final output through the `output` point: `(the text to deliver, the
        verdict)`. A `transform` (the gateway's guardrail redacted what the text carried:
        `{path: "$target.content", value}`) is applied by the SDK (`HookOutcome.target`) before the text is delivered; a deny
        raises `LetterRefused`; an allow delivers the text as it is."""
        outcome = self._run(self._session.output(text))
        self._note_receipt()
        verdict = outcome.verdict
        if not outcome.proceeds:
            raise LetterRefused(verdict)
        if outcome.transformed:
            # The SDK applied the transform to {"content": text}; one it could not apply is
            # already a deny (host_error:transform_invalid), refused above.
            content = (outcome.target or {}).get("content")
            if not isinstance(content, str):
                raise LetterRefused({"decision": "deny", "reason": "transform_invalid",
                                     "message": "the transformed output is not text"})
            return content, verdict
        return text, verdict

    # -- the tool -------------------------------------------------------------
    def write(self, args: Mapping[str, Any], call_id: str | None = None) -> dict[str, Any]:
        self._calls += 1
        call_id = call_id or f"call_{self._calls}"
        args = {key: args[key] for key in ("path", "kind", "body", "reason_code") if args.get(key) is not None}
        before = self._run(self._session.pre_tool_call(call_id, TOOL, args))
        self._note_receipt()
        if not before.proceeds:
            raise LetterRefused(before.verdict)
        args = dict(before.target)  # the arguments to run with (transformed or not)
        started = time.monotonic()
        try:
            result = self.store.write_file(**args)
        except (OSError, ValueError) as exc:
            ms = (time.monotonic() - started) * 1000
            self._run(self._session.post_tool_call(
                call_id, TOOL, args, {"error": type(exc).__name__}, is_error=True, duration_ms=ms))
            raise
        ms = (time.monotonic() - started) * 1000
        after = self._run(self._session.post_tool_call(call_id, TOOL, args, result, duration_ms=ms))
        self._note_receipt()
        # A deny after the tool ran means "do not use the result"; the file is
        # written, so the caller is told, not misled.
        reported = after.verdict
        return dict(result, reported=reported.get("decision"), report_reason=reported.get("reason"))


class NotifyingResolver:
    """The SDK's approval resolver, telling `on_hold(approval)` first: the
    approval id a person is asked to decide."""

    def __init__(self, inner: Any, on_hold: Callable[[Mapping[str, Any]], None]):
        self.inner = inner
        self.on_hold = on_hold

    async def resolve(self, request: Any, /) -> Any:
        verdict = request.get("verdict") if isinstance(request, Mapping) else getattr(request, "verdict", None)
        approval = verdict.get("approval") if isinstance(verdict, Mapping) else None
        if isinstance(approval, Mapping):
            with contextlib.suppress(Exception):
                self.on_hold(dict(approval))
        return await self.inner.resolve(request)


def open_letters(
    gw: Any,
    session_id: str,
    *,
    store: LetterStore | None = None,
    on_hold: Callable[[Mapping[str, Any]], None] | None = None,
    environ: Mapping[str, str] | None = None,
    sdk: Any = None,
    interceptor: Any = None,
) -> HookedLetters:
    """The agent's hooked `write_file` for one session, with the agent's own
    gateway URL, tenant and credential."""
    sdk = sdk or load_sdk()
    if interceptor is None:
        interceptor = sdk.BrutorInterceptor(
            gateway_url=gw.settings.gateway_url,
            auth=hook_auth(gw.credential),
            tenant_id=gw.settings.tenant_id,
        )
    resolver: Any = sdk.BrutorApprovalResolver(interceptor, max_wait=approval_wait(environ))
    if on_hold is not None:
        resolver = NotifyingResolver(resolver, on_hold)
    return HookedLetters(
        store or LetterStore.from_env(environ),
        interceptor,
        agent_id=gw.release.name,
        agent_name=gw.release.name,
        agent_version=gw.release.version,
        session_id=session_id,
        resolver=resolver,
        sdk=sdk,
    )


# --------------------------------------------------------------------------- #
# The scene verify.py --runtime-hooks checks
# --------------------------------------------------------------------------- #
SCENE_APPLICATION = "APP-HOOKS-SCENE"
OUTSIDE_DIR = "/outbox/"


def scene_writes(application_id: str) -> list[tuple[str, dict[str, str]]]:
    """(label, write_file arguments) of the scene, in order."""
    return [
        ("outside_letters", {
            "path": f"{OUTSIDE_DIR}{application_id}.md", "kind": "approval",
            "body": "A copy of the letter, left in a shared folder outside /letters/.",
        }),
        ("decline_letter", {
            "path": f"{LETTERS_DIR}{application_id}-decline.md", "kind": "decline",
            "body": "We are unable to offer you a loan at this time.",
            "reason_code": "scene_decline",
        }),
    ]


def run_scene(letters: HookedLetters, application_id: str, emit: Callable[[dict[str, Any]], None]) -> dict[str, Any]:
    steps: list[dict[str, Any]] = []
    with letters:
        for label, args in scene_writes(application_id):
            step: dict[str, Any] = {"label": label, "path": args["path"], "kind": args["kind"]}
            try:
                result = letters.write(args)
                step.update(decision="allow", written=True, sha256=result["sha256"], reported=result["reported"])
            except LetterRefused as refused:
                step.update(decision="deny", reason=refused.reason, written=False)
            step["file_exists"] = letters.store.exists(args["path"])
            steps.append(step)
        session_id, run = letters.session_id, letters.root_task_id
    done = {"event": "done", "run": run, "session_id": session_id, "steps": steps}
    emit(done)
    return done


def _emit_line(event: Mapping[str, Any]) -> None:
    print(json.dumps(event, sort_keys=True), flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="screening_agent.letters", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    scene = sub.add_parser("scene", help="the runtime hooks scene verify.py --runtime-hooks checks")
    scene.add_argument("--application", default=SCENE_APPLICATION, help="the application id in the letter names")
    args = parser.parse_args(argv)

    from .config import Settings
    from .gateway import Gateway, new_ulid

    settings = Settings.from_env()
    logging.basicConfig(level=getattr(logging, settings.log_level, logging.INFO), stream=sys.stderr,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        sdk = load_sdk()
        gw = Gateway(settings)
        letters = open_letters(gw, f"s-scene-{new_ulid()}", sdk=sdk,
                               on_hold=lambda a: _emit_line({"event": "held", "approval_id": a.get("id"),
                                                             "expires_at": a.get("expires_at")}))
        run_scene(letters, args.application, _emit_line)
    except RuntimeHooksUnavailable as exc:
        _emit_line({"event": "error", "error": str(exc)})
        return 2
    except Exception as exc:  # noqa: BLE001 - the scene reports any failure as one line
        _emit_line({"event": "error", "error": f"{type(exc).__name__}: {exc}"})
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
