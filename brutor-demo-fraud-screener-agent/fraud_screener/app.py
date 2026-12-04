"""Starlette app: health, agent card, message:send (both spellings)."""

from __future__ import annotations

import contextlib
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, AsyncIterator

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from .config import Settings
from .credential import Credential, from_settings
from .identity import AgentRelease, current_release
from .hooked import DelegateJoin, JoinRefused, hooks_requested
from .llm import DELEGATION_PREFIX, HooksRefused, fraud_indicators
from .outcomes import (
    OUTCOME_BASIS_HEADER,
    OUTCOME_BASIS_META,
    OUTCOME_BASIS_SIG_HEADER,
    OUTCOME_BASIS_SIG_META,
    OUTCOME_ID_HEADER,
    OUTCOME_ID_META,
    build_basis,
    load_signing_key,
    outcome_for,
    record_ref,
    sign_basis,
    tamper,
)
from .screening import verdict_for

log = logging.getLogger("fraud_screener.app")

SKILL_ID = "screening.fraud_sanctions"
AGENT_NAME = "Brutor Demo Fraud Screener"


def build_agent_card(public_url: str, version: str) -> dict[str, Any]:
    """The A2A card, exactly an A2A v1.0 AgentCard: the skill's PII classification
    is the gateway's setting, which the demo setup keeps beside the card
    (`skill_settings`), never a member of it. `version` is the release version (identity.py: the installed
    distribution's, i.e. pyproject.toml), so the card, the X-Brutor-Agent-Version
    header and the identity's approved_versions all name the same release."""
    return {
        "name": AGENT_NAME,
        "description": (
            "Mock fraud and sanctions screening for consumer loan applications: "
            "synthetic sanctions list match, velocity heuristics and one model "
            "call for fraud indicators in the stated purpose. Part of the Brutor "
            "Demo System; not a real fraud detector."
        ),
        "version": version,
        "supportedInterfaces": [
            {"url": public_url, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
        ],
        "defaultInputModes": ["text"],
        "defaultOutputModes": ["text"],
        "capabilities": {"streaming": False},
        "skills": [
            {
                "id": SKILL_ID,
                "name": SKILL_ID,
                "description": (
                    "Screen an applicant for sanctions-list matches and fraud indicators. "
                    "Input: one text part holding JSON {applicant_id, full_name, date_of_birth, "
                    "country, purpose, amount_eur, bureau: {inquiries_6m, delinquencies_24m, "
                    "open_credit_lines}}, optionally with a data part {applicant_id} naming the "
                    "applicant, which must match. Output: JSON {verdict: clear|review|hit, "
                    "sanctions_match, reasons[], model_used}."
                ),
                "tags": ["screening", "fraud", "sanctions"],
                "inputModes": ["text"],
                "outputModes": ["text"],
            }
        ],
    }


def extract_message(body: Any) -> dict[str, Any]:
    """body["message"], falling back to body["params"]["message"]."""
    if not isinstance(body, dict):
        return {}
    message = body.get("message")
    if not isinstance(message, dict):
        params = body.get("params")
        message = params.get("message") if isinstance(params, dict) else None
    return message if isinstance(message, dict) else {}


def first_text_part(message: dict[str, Any]) -> str:
    for part in message.get("parts") or []:
        if not isinstance(part, dict):
            continue
        text = part.get("text")
        if isinstance(text, str) and text:
            return text
        if part.get("kind") == "text" and isinstance(part.get("text"), str):
            return part["text"]
    return ""


def data_subjects(message: dict[str, Any]) -> list[Any]:
    """The applicant ids the message's data parts name (A2A `data` parts)."""
    out: list[Any] = []
    for part in message.get("parts") or []:
        if isinstance(part, dict) and isinstance(part.get("data"), dict) and "applicant_id" in part["data"]:
            out.append(part["data"]["applicant_id"])
    return out


def parse_payload(text: str) -> dict[str, Any]:
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return {"purpose": text}
    return parsed if isinstance(parsed, dict) else {"purpose": text}


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def task_response(
    verdict: dict[str, Any],
    *,
    outcome_id: str,
    basis: str | None = None,
    basis_signature: str | None = None,
    state: str = "TASK_STATE_COMPLETED",
) -> dict[str, Any]:
    """The final Task. Its metadata carries the declared outcome and its basis (and
    the basis signature), the carrier the gateway reads for a streamed or async task."""
    metadata: dict[str, Any] = {OUTCOME_ID_META: outcome_id}
    if basis is not None:
        metadata[OUTCOME_BASIS_META] = basis
        if basis_signature is not None:
            metadata[OUTCOME_BASIS_SIG_META] = basis_signature
    return {
        "task": {
            "id": str(uuid.uuid4()),
            "contextId": str(uuid.uuid4()),
            "status": {
                "state": state,
                "message": {
                    "messageId": str(uuid.uuid4()),
                    "role": "ROLE_AGENT",
                    "parts": [{"kind": "text", "text": json.dumps(verdict)}],
                },
            },
            "metadata": metadata,
        }
    }


def failed_task(reason: str) -> dict[str, Any]:
    """A final Task in the failed state: the delegation did not complete; no outcome."""
    task = task_response({"error": reason}, outcome_id="", state="TASK_STATE_FAILED")
    task["task"].pop("metadata")
    return task


def create_app(
    settings: Settings | None = None,
    *,
    http_client: httpx.AsyncClient | None = None,
    release: AgentRelease | None = None,
    credential: Credential | None = None,
) -> Starlette:
    settings = settings or Settings.from_env()
    # One credential for the process, so a JWT-SVID is reused until it is
    # due for refresh.
    credential = credential or from_settings(
        settings.credential, settings.api_key, settings.workload_audience,
        mtls_url=settings.gateway_mtls_url, gateway_spiffe_id=settings.gateway_spiffe_id)
    # The release: name + installed version (+ BRUTOR_AGENT_BUILD) on every outbound call.
    release = release or current_release(settings.agent_build)
    card = build_agent_card(settings.public_url, release.version)
    # The demo key the basis is signed with (a malformed value fails at startup).
    signing_key = load_signing_key(settings.basis_signing_key) if settings.basis_signing_key else None

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse(
            {"status": "ok", "agent": release.name, "version": release.version, "build": release.build, "skill": SKILL_ID}
        )

    async def agent_card(_request: Request) -> JSONResponse:
        return JSONResponse(card)

    async def message_send(request: Request) -> JSONResponse:
        correlation = request.headers.get("x-correlation-id", "-")
        depth = request.headers.get(f"{DELEGATION_PREFIX}depth", "-")
        chain_present = any(k.lower().startswith(DELEGATION_PREFIX) for k in request.headers.keys())
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            log.warning("message:send correlation=%s depth=%s error=invalid_json", correlation, depth)
            return JSONResponse({"error": "invalid JSON body"}, status_code=400)
        message = extract_message(body)
        text = first_text_part(message)
        if not text:
            log.warning("message:send correlation=%s depth=%s error=no_text_part", correlation, depth)
            return JSONResponse({"error": "message has no text part"}, status_code=400)
        payload = parse_payload(text)
        # The data part is what the caller's data-scope rule judged; a payload
        # about anyone else is refused, so the check cannot be sidestepped.
        subjects = data_subjects(message)
        if any(s != payload.get("applicant_id") for s in subjects):
            log.warning("message:send correlation=%s depth=%s error=subject_mismatch", correlation, depth)
            return JSONResponse(
                {"error": "the data part's applicant_id does not match the screened applicant"}, status_code=400
            )

        as_of = utc_now()  # when judging started: the basis's as_of
        try:
            if hooks_requested():
                async with DelegateJoin(settings, credential, release, request.headers,
                                        session_id=f"fraud-{uuid.uuid4()}") as join:
                    llm_result, llm_error = await fraud_indicators(
                        settings, payload, request.headers, release, credential, client=http_client, join=join)
            else:
                llm_result, llm_error = await fraud_indicators(
                    settings, payload, request.headers, release, credential, client=http_client)
        except (JoinRefused, HooksRefused) as refused:
            # The gateway will not have this AI System work outside a hooked run: the
            # delegation fails, the caller is told, and no verdict is invented.
            log.warning("message:send correlation=%s depth=%s refused: %s", correlation, depth, refused)
            return JSONResponse(failed_task(str(refused)))
        model_used = settings.classifier_model if llm_result is not None else None
        verdict = verdict_for(payload, llm_result, llm_error, model_used)
        outcome_id = outcome_for(verdict["verdict"])
        log.info(
            "message:send correlation=%s depth=%s chain=%s applicant=%s verdict=%s sanctions=%s model=%s outcome=%s",
            correlation,
            depth,
            "yes" if chain_present else "no",
            payload.get("applicant_id", "-"),
            verdict["verdict"],
            verdict["sanctions_match"],
            model_used or "heuristics-only",
            outcome_id,
        )
        # What the verdict was judged on: the record version, when, under which ruleset.
        basis = build_basis(
            record=record_ref(payload.get("application_id"), payload.get("application_version")),
            as_of=as_of,
            ruleset=settings.fraud_ruleset,
            expires=settings.expires_at(as_of),
        )
        signature = sign_basis(signing_key, settings.basis_signing_kid, basis, outcome_id) if signing_key else None
        # The demo's tamper scene (verify.py): corrupt the signature, never the basis.
        if signature is not None and payload.get("demo_tamper_basis_signature") is True:
            signature = tamper(signature)
        # The same outcome and basis on the response headers (the synchronous carrier).
        headers = {OUTCOME_ID_HEADER: outcome_id, OUTCOME_BASIS_HEADER: basis}
        if signature is not None:
            headers[OUTCOME_BASIS_SIG_HEADER] = signature
        return JSONResponse(
            task_response(verdict, outcome_id=outcome_id, basis=basis, basis_signature=signature), headers=headers
        )

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/.well-known/agent-card.json", agent_card, methods=["GET"]),
        Route("/message:send", message_send, methods=["POST"]),
        Route("/message%3Asend", message_send, methods=["POST"]),
    ]
    @contextlib.asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        yield
        # At shutdown: the mTLS client, and the SVID's private files (the SDK removes them).
        aclose = getattr(credential, "aclose", None)
        if aclose is not None:
            await aclose()

    return Starlette(routes=routes, lifespan=lifespan)
