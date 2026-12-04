"""The stolen-handle scene, checked against the running gateway.

    ... | docker compose exec -T fraud-screener-agent python -m fraud_screener.run_probe --json

Run inside the fraud screener's container by verify.py, which pipes the
screening agent's run handle (from screening_agent.run_probe) to its standard
input: a handle the gateway issued to another principal. The fraud screener
presents it with its own credential (its X.509-SVID over mutual TLS), as anyone
who copied it from a log or a proxy would. Two checks:

    stolen_handle_on_a_call   a model call with the handle as X-Brutor-Run-Id:
                              403 RUN_PRINCIPAL_MISMATCH (the sentence starts with
                              the code), `Brutor-Run-Context: mismatch`, reason
                              `principal_mismatch`, and no model is called
    stolen_handle_on_the_run  GET /v1/runs/{handle}: 403 RUN_PRINCIPAL_MISMATCH
                              (the run cannot be read, or ended, by another caller)

The handle is read from standard input only (never an argument: the process
list would show it) and never printed. Prints one line per check, or with
`--json` one JSON document. Exit status: 0 every check met, 1 a check not met,
2 the probe could not run (settings, no handle on standard input).
"""

from __future__ import annotations

import argparse
import json
import logging
import ssl
import sys
from dataclasses import asdict
from typing import Any, Mapping

import httpx

from .config import Settings
from .credential import CredentialError, MutualTls
from .identity import current_release
from .logs import install_handle_redactor
from .mtls_probe import Check, contains_code, find_member, parse_body

MISMATCH = "RUN_PRINCIPAL_MISMATCH"
RUN_ID_HEADER = "x-brutor-run-id"
RUN_CONTEXT_HEADER = "brutor-run-context"
HANDLE_MAX = 2048
PROMPT = "Reply with one word: ready."


def read_handle(text: str) -> str | None:
    """The handle on standard input: one line, `brr_`, visible ASCII, at most 2048 bytes."""
    value = text.strip()
    if (not value.startswith("brr_") or len(value) > HANDLE_MAX or "\n" in value
            or not all("!" <= c <= "~" for c in value)):
        return None
    return value


def judge_mismatch(status: int, headers: Mapping[str, str], body: Any, *, member: bool = True) -> tuple[bool, str]:
    """403 RUN_PRINCIPAL_MISMATCH with its sentence; with `member`, also the
    header and the run_context reason the governed routes carry."""
    message = find_member(body, "message")
    sentence_ok = isinstance(message, str) and message.startswith(f"{MISMATCH}: ")
    context = find_member(body, "run_context")
    reason = context.get("reason") if isinstance(context, Mapping) else None
    header = headers.get(RUN_CONTEXT_HEADER)
    met = status == 403 and contains_code(body, MISMATCH) and sentence_ok
    if member:
        met = met and header == "mismatch" and reason == "principal_mismatch"
    observed = f"HTTP {status}"
    if status == 403:
        observed += f", {MISMATCH if sentence_ok else 'sentence not starting ' + MISMATCH + ': '}"
        if member:
            observed += f", Brutor-Run-Context: {header or '-'}, reason {reason or '-'}"
    elif status == 200:
        observed += " (the handle of another principal was accepted)"
    return met, observed


def run(settings: Settings, handle: str, *, client: httpx.Client | None = None,
        mtls: MutualTls | None = None) -> list[Check]:
    base = settings.gateway_mtls_url.rstrip("/")
    headers = {"Accept": "application/json", "Content-Type": "application/json",
               "X-Tenant-ID": settings.tenant_id, **current_release(settings.agent_build).headers()}
    own = client is None
    checks: list[Check] = []
    try:
        if client is None:
            auth = (mtls or MutualTls(settings.gateway_mtls_url, gateway_spiffe_id=settings.gateway_spiffe_id)).auth()
            client = httpx.Client(verify=auth.ssl_context(), auth=auth.httpx_auth(),
                                  timeout=settings.llm_timeout_seconds, follow_redirects=False)
    except (CredentialError, ssl.SSLError) as exc:
        return [Check(name, f"HTTP 403 {MISMATCH}", False, f"no credential: {type(exc).__name__}: {exc}")
                for name in ("stolen_handle_on_a_call", "stolen_handle_on_the_run")]
    try:
        try:
            answer = client.post(f"{base}/v1/proxy/llm/chat/completions",
                                 json={"model": settings.classifier_model,
                                       "messages": [{"role": "user", "content": PROMPT}]},
                                 headers={**headers, RUN_ID_HEADER: handle})
            met, observed = judge_mismatch(answer.status_code, answer.headers, parse_body(answer.content))
        except (httpx.HTTPError, ssl.SSLError) as exc:
            met, observed = False, f"no answer: {type(exc).__name__}"
        checks.append(Check("stolen_handle_on_a_call",
                            f"HTTP 403 {MISMATCH}, Brutor-Run-Context: mismatch, reason principal_mismatch",
                            met, observed))
        try:
            answer = client.get(f"{base}/v1/runs/{handle}", headers=headers)
            met, observed = judge_mismatch(answer.status_code, answer.headers, parse_body(answer.content), member=False)
        except (httpx.HTTPError, ssl.SSLError) as exc:
            met, observed = False, f"no answer: {type(exc).__name__}"
        checks.append(Check("stolen_handle_on_the_run", f"HTTP 403 {MISMATCH} for GET /v1/runs/{{handle}}",
                            met, observed))
    finally:
        if own:
            client.close()
    return checks


def main(argv: list[str] | None = None, stdin: Any = None) -> int:
    parser = argparse.ArgumentParser(prog="fraud_screener.run_probe", description=__doc__.split("\n\n")[0])
    parser.add_argument("--json", action="store_true", help="print one JSON document")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s %(message)s")
    install_handle_redactor()
    handle = read_handle((stdin or sys.stdin).read(HANDLE_MAX + 2))
    if handle is None:
        print("run_probe: no run handle on standard input (verify.py pipes the screening agent's)", file=sys.stderr)
        return 2
    try:
        settings = Settings.from_env()
    except ValueError as exc:
        print(f"run_probe: {exc}", file=sys.stderr)
        return 2
    if not settings.gateway_mtls_url.lower().startswith("https://"):
        print(f"run_probe: BRUTOR_GATEWAY_MTLS_URL must be the mTLS listener's https URL, "
              f"not {settings.gateway_mtls_url!r}", file=sys.stderr)
        return 2
    checks = run(settings, handle)
    met = all(c.met for c in checks)
    if args.json:
        print(json.dumps({"probe": "fraud_screener.run_identity", "met": met, "checks": [asdict(c) for c in checks]}))
    else:
        for c in checks:
            print(f"{'✓' if c.met else '✗'} {c.name}: {c.observed}")
    return 0 if met else 1


if __name__ == "__main__":
    sys.exit(main())
