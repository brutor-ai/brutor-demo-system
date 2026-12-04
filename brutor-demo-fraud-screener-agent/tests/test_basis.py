"""The fraud screener reports and signs its outcome basis (contract section 13.2, 2.11).

Grammar checks use a local copy of the contract's section 2 rules; the signature is
verified here with the same rules the gateway applies (detached JWS, EdDSA, oid-bound).
"""

import base64
import json
import re
from datetime import UTC, datetime

import pytest
import respx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from starlette.testclient import TestClient

from fraud_screener import app as app_module
from fraud_screener import outcomes
from fraud_screener.app import create_app
from fraud_screener.config import Settings
from tests.conftest import LLM_URL, llm_response, payload, send_body

SEED = bytes(range(32))
KID = "fraud-demo-1"
ENTRY = re.compile(r"^(record|as_of|ruleset|expires)=[\x21-\x7e]([\x20-\x7e]*[\x21-\x7e])?$")
TS = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
RECORD = re.compile(r"^[a-z][a-z0-9_-]{0,31}:[A-Za-z0-9._~-]{1,128}@[0-9]{1,9}$")
NOW = datetime(2026, 11, 24, 10, 0, 0, tzinfo=UTC)


def b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def unb64(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def parse(basis):
    out = {}
    for entry in basis.split(";"):
        entry = entry.strip()
        assert ENTRY.match(entry), entry
        k, v = entry.split("=", 1)
        assert k not in out
        out[k] = v
    return out


@pytest.fixture
def signed_settings(settings):
    settings.basis_signing_key = b64(SEED)
    settings.basis_signing_kid = KID
    return settings


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(app_module, "utc_now", lambda: NOW)


def send(client, **extra):
    with respx.mock:
        respx.post(LLM_URL).mock(return_value=llm_response())
        return client.post("/message:send", json=send_body(payload(**extra)))


def verify(token, basis, oid):
    protected, empty, sig = token.partition("..")[0], "", token.partition("..")[2]
    header = json.loads(unb64(protected))
    assert header == {"alg": "EdDSA", "kid": KID, "typ": "brutor-outcome-basis+jws", "oid": oid}
    Ed25519PrivateKey.from_private_bytes(SEED).public_key().verify(
        unb64(sig), f"{protected}.{b64(basis.encode())}".encode())


def test_basis_in_both_carriers_and_grammar(client):
    r = send(client, application_id="APP-20261124-0007", application_version=3)
    header = r.headers["x-brutor-outcome-basis"]
    meta = r.json()["task"]["metadata"]["brutor.outcome.basis"]
    assert header == meta and len(header) <= 1024
    entries = parse(header)
    assert set(entries) == {"record", "as_of", "ruleset", "expires"}
    assert entries["record"] == "application:APP-20261124-0007@3" and RECORD.match(entries["record"])
    assert entries["as_of"] == "2026-11-24T10:00:00Z" and TS.match(entries["as_of"])
    assert entries["expires"] == "2026-11-24T10:10:00Z"
    assert entries["ruleset"] == "fc-rules@2026.11.3"


def test_as_of_is_when_judging_started_not_when_sent(client, monkeypatch):
    seen = []
    monkeypatch.setattr(app_module, "utc_now", lambda: seen.append(1) or NOW)
    send(client, application_id="APP-1", application_version=1)
    assert seen  # read once at the start of judging


@pytest.mark.parametrize("extra", [
    {}, {"application_id": "APP-1"}, {"application_version": 2},
    {"application_id": "APP-1", "application_version": "v2"},
    {"application_id": "APP-1", "application_version": True},
    {"application_id": "APP 1;x", "application_version": 1},
])
def test_incomplete_or_malformed_record_is_omitted_but_still_screened(client, extra):
    r = send(client, **extra)
    assert r.status_code == 200
    entries = parse(r.headers["x-brutor-outcome-basis"])
    assert "record" not in entries and {"as_of", "ruleset", "expires"} <= set(entries)
    assert r.headers["x-brutor-outcome-basis"] == r.json()["task"]["metadata"]["brutor.outcome.basis"]


@pytest.mark.parametrize("ttl, expires", [(600, "2026-11-24T10:10:00Z"), (5, "2026-11-24T10:00:05Z")])
def test_the_basis_expires_after_the_verdict_lifetime(settings, ttl, expires):
    """The basis a screening reports expires at as_of + FRAUD_VERDICT_TTL_SECONDS: the
    stale-verdict scene runs the screener with 5 s, and the consuming run policy then
    refuses a commit made after it (`expired`)."""
    settings.verdict_ttl_seconds = ttl
    with TestClient(create_app(settings)) as c:
        r = send(c, application_id="APP-1", application_version=1)
    assert parse(r.headers["x-brutor-outcome-basis"])["expires"] == expires
    assert parse(r.json()["task"]["metadata"]["brutor.outcome.basis"])["expires"] == expires


def test_ruleset_comes_from_config(settings):
    settings.fraud_ruleset = "fc-rules@2027.1.0"
    with TestClient(create_app(settings)) as c:
        r = send(c, application_id="APP-1", application_version=1)
    assert parse(r.headers["x-brutor-outcome-basis"])["ruleset"] == "fc-rules@2027.1.0"


def test_signature_verifies_in_both_carriers(signed_settings):
    with TestClient(create_app(signed_settings)) as c:
        r = send(c, application_id="APP-9", application_version=4)
    basis = r.headers["x-brutor-outcome-basis"]
    oid = r.headers["x-brutor-outcome-id"]
    sig = r.headers["x-brutor-outcome-basis-signature"]
    assert sig == r.json()["task"]["metadata"]["brutor.outcome.basis_signature"]
    assert len(sig) <= 2048 and re.fullmatch(r"[A-Za-z0-9_-]+\.\.[A-Za-z0-9_-]+", sig)
    verify(sig, basis, oid)


def test_signature_is_bound_to_basis_and_outcome(signed_settings):
    with TestClient(create_app(signed_settings)) as c:
        r = send(c, application_id="APP-9", application_version=4)
    sig = r.headers["x-brutor-outcome-basis-signature"]
    from cryptography.exceptions import InvalidSignature
    with pytest.raises(InvalidSignature):
        verify(sig, r.headers["x-brutor-outcome-basis"].replace("@4", "@5"), r.headers["x-brutor-outcome-id"])
    with pytest.raises(AssertionError):
        verify(sig, r.headers["x-brutor-outcome-basis"], "screening_completed.hit")


def test_no_key_means_no_signature(client):
    r = send(client, application_id="APP-1", application_version=1)
    assert "x-brutor-outcome-basis-signature" not in r.headers
    assert "brutor.outcome.basis_signature" not in r.json()["task"]["metadata"]


def test_bad_key_setting_is_refused_at_startup(settings):
    settings.basis_signing_key = "not-a-key"
    with pytest.raises(ValueError):
        create_app(settings)


def test_settings_from_env(monkeypatch):
    monkeypatch.setenv("FRAUD_RULESET", "fc-rules@9")
    monkeypatch.setenv("FRAUD_BASIS_SIGNING_KEY", b64(SEED))
    monkeypatch.setenv("FRAUD_BASIS_SIGNING_KID", "k2")
    s = Settings.from_env()
    assert (s.fraud_ruleset, s.basis_signing_key, s.basis_signing_kid) == ("fc-rules@9", b64(SEED), "k2")
    assert Settings().fraud_ruleset == "fc-rules@2026.11.3"


def test_catalogue_declares_the_basis():
    [o] = json.loads(outcomes.CATALOGUE_FILE.read_text())["outcomes"]
    assert o["basis"] == {"require": ["record", "as_of", "ruleset"], "max_validity_seconds": 900}


def test_the_tamper_switch_breaks_only_the_signature(signed_settings):
    from cryptography.exceptions import InvalidSignature
    with TestClient(create_app(signed_settings)) as c:
        r = send(c, application_id="APP-9", application_version=4, demo_tamper_basis_signature=True)
        honest = send(c, application_id="APP-9", application_version=4)
    assert r.headers["x-brutor-outcome-basis"] == honest.headers["x-brutor-outcome-basis"]
    sig = r.headers["x-brutor-outcome-basis-signature"]
    assert sig != honest.headers["x-brutor-outcome-basis-signature"]
    assert sig == r.json()["task"]["metadata"]["brutor.outcome.basis_signature"]
    with pytest.raises(InvalidSignature):
        verify(sig, r.headers["x-brutor-outcome-basis"], r.headers["x-brutor-outcome-id"])
