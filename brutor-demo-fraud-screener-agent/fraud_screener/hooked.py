"""Runtime hooks, the Enterprise Edition variant (BRUTOR_DEMO_RUNTIME_HOOKS=1).

When the fraud screener's AI System requires runtime hooks, a delegation that
reaches it is admitted only on a hooked segment of the caller's run: the host
starts a hook session with the delegation it received (the signed
`x-brutor-delegation-*` headers of the inbound request). The gateway checks
the chain, names the screener's own agent identity as the target, and answers
with a run handle for the caller's run; the screener's model call then carries
that handle and never the delegation headers.

Without hooks, the same call presents only the chain and is refused
(`DELEGATE_NOT_HOOKED`): the screening fails, and the loan run's delegation is
recorded as failed.
"""

from __future__ import annotations

import os
from typing import Any, Mapping

from .config import Settings
from .credential import Credential
from .identity import AgentRelease

FRAMEWORK = "brutor-demo-fraud-screener"


class RuntimeHooksUnavailable(RuntimeError):
    """BRUTOR_DEMO_RUNTIME_HOOKS=1 but the brutor-runtime-hooks package is not installed."""


class JoinRefused(RuntimeError):
    """The gateway refused the hooked join (`reason` is the Decision API's)."""

    def __init__(self, reason: str):
        super().__init__(f"runtime hooks refused the delegation join: {reason}")
        self.reason = reason


def hooks_requested(environ: Mapping[str, str] | None = None) -> bool:
    environ = os.environ if environ is None else environ
    return str(environ.get("BRUTOR_DEMO_RUNTIME_HOOKS", "")).strip().lower() in ("1", "true", "yes", "on")


def load_sdk() -> Any:
    try:
        import brutor.runtime_hooks as sdk
    except ImportError as exc:  # pragma: no cover - depends on the image
        raise RuntimeHooksUnavailable(
            "BRUTOR_DEMO_RUNTIME_HOOKS=1 needs the brutor-runtime-hooks package in the image "
            "(BRUTOR_RUNTIME_HOOKS_WHEEL, see the demo's README)") from exc
    return sdk


class HookAuth:
    """The screener's credential as the SDK's auth object: a fresh bearer on every call."""

    def __init__(self, credential: Credential):
        self._credential = credential

    def headers(self) -> dict[str, str]:
        # Empty over mutual TLS: the hook session's own calls then carry no credential
        # (the hooked delegate runs with BRUTOR_CREDENTIAL=workload).
        return dict(self._credential.authorization())

    def invalidate(self) -> None:
        return None

    def __repr__(self) -> str:
        return "HookAuth(<credential>)"


class DelegateJoin:
    """`async with DelegateJoin(...) as join:` sends `agent_startup` with the
    received delegation and leaves with `agent_shutdown`. `join.outbound_headers(h)`
    is `h` with the delegation headers out and the run handle in."""

    def __init__(self, settings: Settings, credential: Credential, release: AgentRelease,
                 inbound_headers: Mapping[str, str], *, session_id: str, sdk: Any = None):
        self._sdk = sdk or load_sdk()
        delegation = self._sdk.delegation_from_headers(dict(inbound_headers))
        interceptor = self._sdk.BrutorInterceptor(
            gateway_url=settings.gateway_url, auth=HookAuth(credential), tenant_id=settings.tenant_id)
        self._interceptor = interceptor
        self.session = self._sdk.HookSession(
            interceptor, agent_id=release.name, framework=FRAMEWORK, tools=[], session_id=session_id,
            agent_name=release.name, agent_version=release.version, delegation=delegation or None)

    async def __aenter__(self) -> "DelegateJoin":
        try:
            await self.session.__aenter__()
        except self._sdk.HookDenied as denied:
            await self._close()
            raise JoinRefused(str(denied.verdict.get("reason") or "denied")) from denied
        except BaseException:
            await self._close()
            raise
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        try:
            await self.session.__aexit__(exc_type, exc, tb)
        finally:
            await self._close()

    async def _close(self) -> None:
        aclose = getattr(self._interceptor, "aclose", None)
        if callable(aclose):
            await aclose()

    @property
    def joined(self) -> dict[str, Any] | None:
        return self.session.joined

    def outbound_headers(self, headers: Mapping[str, str]) -> dict[str, str]:
        return self.session.outbound_headers(headers)
