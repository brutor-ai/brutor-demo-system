"""screening_agent.basis_probe against the fake gateway: an honest delegation judged ok, a
tampered one judged invalid, each in its own cancelled run."""

from screening_agent import basis_probe


def test_honest_ok_and_tampered_invalid(settings, fake):
    original = fake._a2a

    def a2a(body):
        payload = __import__("json").loads(body["message"]["parts"][0]["text"])
        fake.fraud_basis_conformance = "invalid" if payload.get("demo_tamper_basis_signature") else "ok"
        return original(body)

    fake._a2a = a2a
    doc = basis_probe.observe(settings, fake.gateway(settings))
    assert [(c["name"], c["met"]) for c in doc["checks"]] == [("signed", True), ("tampered", True)]
    assert doc["basis"].startswith("record=application:APP-00000000-0000@1;")
    assert [p.get("demo_tamper_basis_signature") for p in fake.a2a_payloads] == [None, True]
    assert [e["body"]["state"] for e in fake.run_ends] == ["cancelled", "cancelled"]


def test_a_gateway_that_accepts_the_tampered_signature_is_caught(settings, fake):
    doc = basis_probe.observe(settings, fake.gateway(settings))  # the fake always answers ok
    assert [c["met"] for c in doc["checks"]] == [True, False]


def test_each_delegation_declares_the_probe_applicant_in_its_run_s_scope(settings, fake):
    """The demo system's data scope is enforced with `on_unbound: deny`, and its
    `a2a:<fraud card>` rule reads `applicant_id`: a delegation in a run that declares
    no applicant is refused (unbound) before the screener sees it."""
    basis_probe.observe(settings, fake.gateway(settings))
    scopes = [c.headers.get("x-brutor-run-scope") for c in fake.calls_of("a2a")]
    assert len(scopes) == 2
    assert all(s and f"applicant={basis_probe.PROBE_APPLICANT}" in s.split("; ") for s in scopes), scopes
    assert all(f"application={basis_probe.PROBE_APPLICATION}" in s.split("; ") for s in scopes), scopes
