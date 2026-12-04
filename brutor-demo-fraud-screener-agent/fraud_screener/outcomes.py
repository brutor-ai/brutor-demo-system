"""The fraud screener's declared outcomes (DESIGN.md section 8, "Delegated outcomes").

`outcomes.json` beside this module is the ONE statement of how a screening
may end: `screening_completed` with the verdict as its variant (`clear`,
`review`, `hit`). brutor-demo-setup PUTs it as the Fraud Screener AI System's
catalogue. Every completed task reports its outcome twice, because the
gateway accepts either carrier:

    X-Brutor-Outcome-Id: screening_completed.<verdict>      (HTTP response header, sync)
    task.metadata["brutor.outcome.id"]                       (the final Task, streamed / async)

The gateway checks it against this system's active contract and hands the
checked pair (id + X-Brutor-Outcome-Conformance) to the caller.
"""

from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

CATALOGUE_FILE = Path(__file__).with_name("outcomes.json")

OUTCOME_ID_HEADER = "X-Brutor-Outcome-Id"
OUTCOME_ID_META = "brutor.outcome.id"
OUTCOME_ID_RE = re.compile(r"^[a-z0-9_-]{1,48}(\.[a-z0-9_-]{1,48})?$")
OUTCOME_BASIS_HEADER = "X-Brutor-Outcome-Basis"
OUTCOME_BASIS_META = "brutor.outcome.basis"
OUTCOME_BASIS_SIG_HEADER = "X-Brutor-Outcome-Basis-Signature"
OUTCOME_BASIS_SIG_META = "brutor.outcome.basis_signature"
BASIS_JWS_TYP = "brutor-outcome-basis+jws"
SCREENING_COMPLETED = "screening_completed"
_RECORD_ID_RE = re.compile(r"^[A-Za-z0-9._~-]{1,128}$")


@lru_cache(maxsize=1)
def catalogue() -> list[dict[str, Any]]:
    return json.loads(CATALOGUE_FILE.read_text(encoding="utf-8"))["outcomes"]


def full_ids() -> frozenset[str]:
    out: set[str] = set()
    for outcome in catalogue():
        variants = outcome.get("variants") or []
        out.update(f"{outcome['id']}.{v['id']}" for v in variants) if variants else out.add(outcome["id"])
    return frozenset(out)


def outcome_for(verdict: str) -> str:
    """`screening_completed.<verdict>`, if this agent declares it; else ValueError
    (a verdict the catalogue does not name is a bug, never sent)."""
    outcome_id = f"{SCREENING_COMPLETED}.{verdict}"
    if not OUTCOME_ID_RE.fullmatch(outcome_id) or outcome_id not in full_ids():
        raise ValueError(f"verdict {verdict!r} has no declared outcome in {CATALOGUE_FILE.name}")
    return outcome_id


def record_ref(application_id: Any, application_version: Any) -> str | None:
    """`application:<id>@<version>`, or None when the payload does not name a
    well-formed record (the basis then carries no `record`, and the gateway
    records `missing`). Versions are decimal integers, `@14`, never `@v14`."""
    if not isinstance(application_id, str) or not _RECORD_ID_RE.fullmatch(application_id):
        return None
    if isinstance(application_version, bool) or not isinstance(application_version, int):
        return None
    if not 0 <= application_version <= 999_999_999:
        return None
    return f"application:{application_id}@{application_version}"


def _utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def build_basis(*, record: str | None, as_of: datetime, ruleset: str, expires: datetime) -> str:
    """The basis value: record, as_of (when judging started), ruleset, expires (when the
    verdict stops being good: `Settings.expires_at`, FRAUD_VERDICT_TTL_SECONDS after as_of)."""
    entries = []
    if record is not None:
        entries.append(f"record={record}")
    entries.append(f"as_of={_utc(as_of)}")
    entries.append(f"ruleset={ruleset}")
    entries.append(f"expires={_utc(expires)}")
    return "; ".join(entries)


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def load_signing_key(seed_b64: str):
    """The demo Ed25519 private key from its base64url seed; ValueError if malformed."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    try:
        seed = base64.urlsafe_b64decode(seed_b64 + "=" * (-len(seed_b64) % 4))
        if len(seed) != 32:
            raise ValueError("seed must be 32 bytes")
        return Ed25519PrivateKey.from_private_bytes(seed)
    except Exception as exc:  # never echo the value
        raise ValueError("FRAUD_BASIS_SIGNING_KEY is not a base64url Ed25519 seed (32 bytes)") from exc


def sign_basis(key, kid: str, basis: str, outcome_id: str) -> str:
    """Detached JWS (RFC 7515 Appendix F) over the basis value, EdDSA, bound to the
    outcome id: `<protected>..<signature>`."""
    protected = _b64(json.dumps(
        {"alg": "EdDSA", "kid": kid, "typ": BASIS_JWS_TYP, "oid": outcome_id},
        separators=(",", ":")).encode())
    signing_input = f"{protected}.{_b64(basis.encode('utf-8'))}".encode("ascii")
    return f"{protected}..{_b64(key.sign(signing_input))}"


def tamper(signature: str) -> str:
    """The demo's tamper switch (payload `demo_tamper_basis_signature`): the same token with
    its first signature character changed (canonical base64url, a different signature), so the gateway judges it `invalid`. The basis text
    and the key are untouched; only the signature no longer verifies."""
    head, sep, tail = signature.rpartition("..")
    flipped = "A" if tail[0] != "A" else "B"
    return f"{head}{sep}{flipped}{tail[1:]}"
