"""The DPoP scene, checked against the running gateway.

    docker compose --profile agent exec screening-agent python -m screening_agent.probe

Run inside the screening agent's container (verify.py does it), with the
container's own SPIRE Workload API, so every credential below is the agent's
real one. Four checks, each judged from what the gateway actually answered:

    dpop_call       one request (the model list) through a client signed by the
                    SDK's adapter, as the agent's is (a DPoP-bound token and a
                    proof): 200
    replayed_proof  the identical request sent again, the same token, proof and
                    nonce: 401 invalid_dpop_proof, dpop_replayed (a proof is good
                    for one request)
    token_as_bearer the bound token without its proof, as `Bearer`: 401
                    invalid_token, dpop_bound_token_as_bearer (no downgrade)
    jwt_svid        the agent's JWT-SVID itself as `Bearer`: 403
                    CREDENTIAL_BINDING_REQUIRED, the identity requires proof of
                    possession (binding `pop`) and the request presented a bearer
                    token

The agent holds no API key to present: the Control Plane binds none to an
identity bound to `pop` (copied_key.py, `./demo.sh copied-key`, shows it).

Prints one line per check, or with `--json` one JSON document. Exit status:
0 every check met, 1 a check not met, 2 the probe could not run (settings).
No token, proof or key is printed.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass, field
from typing import Any, Mapping

import httpx

from .config import Settings
from .credential import CredentialError, DpopToken, WorkloadToken
from .identity import current_release

BINDING_CODE = "CREDENTIAL_BINDING_REQUIRED"


@dataclass
class Check:
    name: str
    expected: str
    met: bool
    observed: str
    run_id: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# Reading the gateway's answers
# --------------------------------------------------------------------------- #
def parse_body(raw: bytes) -> Any:
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return raw.decode("utf-8", "replace")[:500]


def contains_code(body: Any, code: str) -> bool:
    """Whether `code` is one of the body's string values (or starts one: the
    gateway's sentences begin with their reason code), at any depth."""
    if isinstance(body, str):
        return body == code or body.startswith(f"{code}:") or body.startswith(f"{code} ")
    if isinstance(body, Mapping):
        return any(contains_code(v, code) for v in body.values())
    if isinstance(body, (list, tuple)):
        return any(contains_code(v, code) for v in body)
    return False


def find_member(body: Any, name: str) -> Any:
    if isinstance(body, Mapping):
        if name in body:
            return body[name]
        for value in body.values():
            found = find_member(value, name)
            if found is not None:
                return found
    elif isinstance(body, (list, tuple)):
        for value in body:
            found = find_member(value, name)
            if found is not None:
                return found
    return None


def challenge(headers: Mapping[str, str]) -> dict[str, str]:
    """The parameters of a `WWW-Authenticate: DPoP|Bearer error="…",
    error_description="…"` challenge (lower-case names)."""
    value = headers.get("www-authenticate") or ""
    out: dict[str, str] = {}
    scheme, _, params = value.partition(" ")
    out["scheme"] = scheme.strip()
    for part in params.split(","):
        name, _, raw = part.strip().partition("=")
        if name:
            out[name.strip().lower()] = raw.strip().strip('"')
    return out


def judge_refusal(status: int, headers: Mapping[str, str], body: Any, *, want_status: int,
                  error: str, reason: str) -> tuple[bool, str]:
    """`want_status` with `error` and `reason` named by the answer: in the
    WWW-Authenticate challenge (RFC 6750 / RFC 9449) or in the body (the
    gateway's sentences start with their reason code)."""
    ch = challenge(headers)
    named_error = ch.get("error") == error or contains_code(body, error)
    named_reason = (ch.get("error_description", "").split(":")[0].strip() == reason
                    or contains_code(body, reason))
    met = status == want_status and named_error and named_reason
    seen = f"HTTP {status}"
    if ch.get("error"):
        seen += f", {ch.get('scheme')} error={ch.get('error')}"
        if ch.get("error_description"):
            seen += f" ({ch['error_description'].split(':')[0]})"
    elif status >= 400:
        seen += f", {reason if named_reason else 'reason ' + reason + ' not named'}"
    return met, seen


def judge_binding(status: int, body: Any, required: str) -> tuple[bool, str]:
    binding = find_member(body, "credential_binding")
    binding = binding if isinstance(binding, Mapping) else {}
    met = (status == 403 and contains_code(body, BINDING_CODE)
           and binding.get("required") == required and binding.get("presented") == "bearer")
    return met, f"HTTP {status}, credential_binding required={binding.get('required')} presented={binding.get('presented')}"


# --------------------------------------------------------------------------- #
# The checks
# --------------------------------------------------------------------------- #
MODELS_PATH = "/v1/proxy/llm/models"


def base_headers(settings: Settings) -> dict[str, str]:
    return {"Accept": "application/json", "X-Tenant-ID": settings.tenant_id,
            **current_release(settings.agent_build).headers()}


def listed_models(body: Any) -> int | None:
    rows = body.get("data") if isinstance(body, Mapping) else None
    return len(rows) if isinstance(rows, list) else None


def run(settings: Settings, *, dpop: DpopToken | None = None, svid: WorkloadToken | None = None,
        transport: httpx.BaseTransport | None = None) -> list[Check]:
    """The five checks. The authenticated requests are the model list (`GET
    /v1/proxy/llm/models`): authenticated like every governed route, with no
    model call and no run of the AI System, so the probe neither costs tokens
    nor adds a run to the system it checks. The calls at `workload_pop` that
    verify.py reads back are the agent's own."""
    base = settings.gateway_url.rstrip("/")
    url = f"{base}{MODELS_PATH}"
    headers = base_headers(settings)
    checks: list[Check] = []

    dpop = dpop or DpopToken(base, public_url=settings.gateway_public_url, audience=settings.workload_audience)
    plain = httpx.Client(timeout=settings.http_timeout_seconds, transport=transport, follow_redirects=False)
    try:
        # 1. Through the agent's own kind of client: the SDK's adapter signs,
        # answers the nonce challenge itself, and `response.request` is the
        # request it last sent.
        sent = None
        try:
            signer = dpop.httpx_auth()
            with httpx.Client(timeout=settings.http_timeout_seconds, auth=signer, transport=transport,
                              follow_redirects=False) as signed:
                response = signed.get(url, headers=headers)
            sent = response.request
            count = listed_models(parse_body(response.content))
            met = response.status_code == 200 and count is not None
            observed = f"HTTP {response.status_code}" + (f", {count} model(s) listed" if count is not None else "")
            scheme = (sent.headers.get("authorization") or "").split(" ", 1)[0]
            if scheme != "DPoP" or "dpop" not in {k.lower() for k in sent.headers}:
                met, observed = False, observed + f"; the request was not signed with DPoP ({scheme or 'no scheme'})"
            checks.append(Check("dpop_call", "HTTP 200 with a DPoP-bound token and a proof", met, observed,
                                detail={"url": url, "public_url": dpop.public_url or base}))
        except (CredentialError, httpx.HTTPError, ValueError) as exc:
            checks.append(Check("dpop_call", "HTTP 200 with a DPoP-bound token and a proof", False,
                                f"no call: {type(exc).__name__}: {exc}"))
            sent = None

        if sent is not None:
            # 2. The identical request again: the same token, proof and nonce.
            replayed = plain.get(url, headers=dict(sent.headers))
            met, observed = judge_refusal(replayed.status_code, replayed.headers, parse_body(replayed.content),
                                          want_status=401, error="invalid_dpop_proof", reason="dpop_replayed")
            checks.append(Check("replayed_proof", "HTTP 401 invalid_dpop_proof (dpop_replayed)", met, observed))

            # 3. The bound token without its proof.
            token = (sent.headers.get("authorization") or "").split(" ", 1)[-1]
            bare = {k: v for k, v in sent.headers.items() if k.lower() not in ("authorization", "dpop")}
            bearer = plain.get(url, headers={**bare, "Authorization": f"Bearer {token}"})
            met, observed = judge_refusal(bearer.status_code, bearer.headers, parse_body(bearer.content),
                                          want_status=401, error="invalid_token", reason="dpop_bound_token_as_bearer")
            checks.append(Check("token_as_bearer", "HTTP 401 invalid_token (dpop_bound_token_as_bearer)", met, observed))
        else:
            for name in ("replayed_proof", "token_as_bearer"):
                checks.append(Check(name, "a refusal of the first request's credential", False,
                                    "not judged: the first request was not made"))

        # 4. The JWT-SVID itself: refused at authentication by the binding.
        try:
            jwt_svid = (svid or WorkloadToken(settings.workload_audience)).bearer()
            answer = plain.get(url, headers={**headers, "Authorization": f"Bearer {jwt_svid}"})
            met, observed = judge_binding(answer.status_code, parse_body(answer.content), "pop")
            checks.append(Check("jwt_svid", f"HTTP 403 {BINDING_CODE} (required pop, presented bearer)", met, observed))
        except (CredentialError, httpx.HTTPError) as exc:
            checks.append(Check("jwt_svid", f"HTTP 403 {BINDING_CODE}", False, f"no call: {type(exc).__name__}: {exc}"))
    finally:
        plain.close()
    return checks


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="screening_agent.probe", description=__doc__.split("\n\n")[0])
    parser.add_argument("--json", action="store_true", help="print one JSON document")
    args = parser.parse_args(argv)
    try:
        settings = Settings.from_env()
    except ValueError as exc:
        print(f"probe: {exc}", file=sys.stderr)
        return 2
    if not settings.spiffe_endpoint_socket:
        print("probe: SPIFFE_ENDPOINT_SOCKET is empty: the probe needs the agent's Workload API", file=sys.stderr)
        return 2
    checks = run(settings)
    met = all(c.met for c in checks)
    if args.json:
        print(json.dumps({"probe": "screening_agent.dpop", "met": met, "checks": [asdict(c) for c in checks]}))
    else:
        for c in checks:
            print(f"{'✓' if c.met else '✗'} {c.name}: {c.observed}" + (f" (run {c.run_id})" if c.run_id else ""))
    return 0 if met else 1


if __name__ == "__main__":
    sys.exit(main())
