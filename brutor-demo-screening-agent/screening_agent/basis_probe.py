"""The outcome-basis scene, observed at the running gateway.

    docker compose --profile agent exec screening-agent python -m screening_agent.basis_probe --json

Run inside the screening agent's container (verify.py does it), with the agent's own
credential. Two delegations to the fraud screener on a probe applicant, each in a run of
its own that is closed `cancelled` (a probe is not an application):

    honest     the screener signs its basis; the gateway verifies it against the key on the
               agent card and judges the basis `ok` (or `capped`)
    tampered   the payload asks the screener to corrupt its signature
               (`demo_tamper_basis_signature`); the gateway judges the basis `invalid`, and
               a_delegate raises DelegateDeviated: the screening agent would error the run

It prints `checks` ({name, observed, expected, met}); no token or handle is printed.
Exit status: 0 observed, 2 the probe could not run.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Any

from .config import Settings
from .gateway import DelegateDeviated, Gateway, GatewayError, install_handle_redactor, new_ulid

PROBE_APPLICANT = "CUST-483920"
PROBE_APPLICATION = "APP-00000000-0000"
PROBE_PAYLOAD = {
    "applicant_id": PROBE_APPLICANT,
    "full_name": "Probe Applicant",
    "date_of_birth": "1990-01-01",
    "country": "SE",
    "purpose": "Basis probe",
    "amount_eur": 1000,
    "bureau": {"inquiries_6m": 0, "delinquencies_24m": 0, "open_credit_lines": 1},
    "application_id": PROBE_APPLICATION,
    "application_version": 1,
}


def _delegate(gw: Gateway, settings: Settings, label: str, extra: dict[str, Any]) -> tuple[str, str | None]:
    """(what the gateway judged, the caller basis) for one delegation in its own run."""
    # The run declares the probe's records: the demo system's data scope is enforced and
    # refuses a delegation whose applicant the run does not declare (on_unbound deny).
    with gw.run(f"basis-probe-{label}-{new_ulid()}",
                scope={"application": PROBE_APPLICATION, "applicant": PROBE_APPLICANT}):
        try:
            gw.open_run()
            answer = gw.a2a_delegate(
                settings.fraud_card_id, settings.fraud_capability, {**PROBE_PAYLOAD, **extra},
                subject={"applicant_id": PROBE_APPLICANT}, step_id=f"basis_probe_{label}",
            )
            return answer.basis_conformance, answer.basis
        except DelegateDeviated as exc:
            return exc.basis_conformance or f"deviated: {str(exc)[:120]}", None
        finally:
            try:
                gw.end_run("cancelled")
            except GatewayError:
                pass


def observe(settings: Settings, gw: Gateway | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"probe": "screening_agent.basis_probe", "checks": []}
    gw = gw or Gateway(settings)
    honest, basis = _delegate(gw, settings, "honest", {})
    tampered, _ = _delegate(gw, settings, "tampered", {"demo_tamper_basis_signature": True})
    out["checks"] = [
        {"name": "signed", "observed": f"basis {honest}", "expected": "basis ok or capped",
         "met": honest in ("ok", "capped")},
        {"name": "tampered", "observed": f"basis {tampered}", "expected": "basis invalid (non-conforming)",
         "met": tampered == "invalid"},
    ]
    out["basis"] = basis
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="screening_agent.basis_probe", description=__doc__.split("\n\n")[0])
    parser.add_argument("--json", action="store_true", help="print one JSON document")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s %(message)s")
    install_handle_redactor()
    try:
        settings = Settings.from_env()
    except ValueError as exc:
        print(f"basis_probe: {exc}", file=sys.stderr)
        return 2
    if not settings.fraud_card_id:
        print("basis_probe: needs FRAUD_CARD_ID (run setup.py)", file=sys.stderr)
        return 2
    doc = observe(settings)
    print(json.dumps(doc) if args.json else json.dumps(doc, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
