# Declared outcomes

How each run ends with an outcome the AI System declared, and how the fraud screener's verdict carries a signed basis the gateway checks. Part of the [Brutor Demo System](../README.md).

Each agent ships the catalogue of how its runs may end inside its package, and
that one file is what the agent validates its `X-Brutor-Outcome-Id` against and
what `setup.py` declares on the AI System (`PUT /v1/admin/ai-systems/{id}/outcomes`)
before minting the contract:

- **Screening agent** (`screening_agent/outcomes.json`): `application_processed`
  (counts toward the operating baseline) with the variants `loan_approved`,
  `loan_rejected`, `loan_referred` (the recorded recommendation),
  `held_for_underwriter`, `underwriter_decision_applied`,
  `underwriter_hold_renewed`, `underwriter_hold_closed` and
  `sent_to_manual_review`; and two **no-work** outcomes that do not count:
  `no_applications_available` (a tick with nothing to screen) and
  `applications_dispatched` (a tick that found work and handed it to
  per-application runs). An empty poll is therefore never read as a success of
  the work, and does not dilute cost per processed outcome or the baselines.
- **Fraud screener** (`fraud_screener/outcomes.json`): `screening_completed`
  with `clear`, `review`, `hit`, returned on every A2A response as
  `X-Brutor-Outcome-Id` and in the final Task's `metadata["brutor.outcome.id"]`.
  The gateway checks it against the screener's contract and hands the caller
  `X-Brutor-Outcome-Conformance`; the screening agent fails the run (like an
  unreachable delegate) on anything but a `declared` outcome among the three it
  expects, and branches on that checked value, not on the response body. Its
  dependency edge declares the same three as `expected_outcomes`.

## The outcome basis (what the screening was judged on)

The fraud screener's outcome carries its basis. Every record in the applications MCP server
has a `version`; the screening agent sends the version it read with the delegation, and the
screener reports `record=application:<id>@<version>; as_of=...; ruleset=fc-rules@2026.11.3;
expires=...` on both carriers and signs it (a demo Ed25519 key; `setup.py` writes its seed to
the git-ignored `.demo.env`, never printed, and registers the public JWK as the card's
`outcome_signing_jwks`). The gateway judges the basis against the screener's catalogue
(`require: record, as_of, ruleset`, validity at most 900 s), seals the record id as
`rid1:<key version>:<hmac>` (the key version the gateway sealed it under, such as `boot-4f112d0d1e5`; the application id is never stored in clear in the sealed form), verifies
the signature, and hands the caller `X-Brutor-Outcome-Basis-Conformance`. The screening agent
accepts only `ok` and `capped`. `setup.py` also switches `delegate_basis_health` on for the
screener, so its served basis deviations count in its health.

```bash
# after a full screening run (section "Quick start"):
python verify.py            # the basis lines, then the tampered-signature probe
```

Expected (abridged; sealed values differ):

```text
✓ basis.served: conformance=ok
✓ basis.record: sealed record kind=application version=1 id_hmac=rid1 form
✓ basis.signature: basis_signature=verified kid=fraud-demo-1
✓ basis.expires: effective expiry 2026-11-24T10:10:00Z
✓ basis.no_clear_id: the served call and its sealed basis hold no application id
✓ basis.outbound: the run's outbound action names application:APP-20261124-0007@1
✓ probe.basis.signed: basis ok (expected: basis ok or capped)
✓ probe.basis.tampered: basis invalid (expected: basis invalid (non-conforming))
```

`basis.no_clear_id` and `basis.outbound` need the application the run was for, read
independently of the basis: the agent opens each run with `POST /v1/runs`, so the Control
Plane knows the run by its root task id, not by the agent's `bds-<application>-<ulid>`, and
`verify.py` takes the application from the gateway's record of the run's own
`applications_get` call (its arguments, `GET /v1/admin/proxy-logs/thread/{correlation_id}`).

The tampered scene is `docker compose --profile agent exec screening-agent python -m
screening_agent.basis_probe --json`: two delegations on a probe applicant, the second asking
the screener to corrupt its signature (`demo_tamper_basis_signature`); the gateway judges it
`invalid` and the screening agent would fail the run. The version check is a system-of-record
fact: if `applications_update` changes an application between the screening agent's read and
its recommendation, `applications_set_recommendation` answers `version_conflict` and the run
errors `tool_failed` with nothing recorded.

The scheduler's tick is its own run (`bds-tick-<ulid>`), closed with one of the
two no-work outcomes before any application is screened; each application is a
run of its own.
