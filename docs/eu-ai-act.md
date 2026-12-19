# EU AI Act mapping

What the demo does for each EU AI Act article that applies to a high-risk creditworthiness system, and where to see it. Part of the [Brutor Demo System](../README.md).

| Article | What the demo does | Where to look |
|---|---|---|
| Art 6 + Annex III 5(b) | Declared high-risk creditworthiness system; the fraud screener declared minimal under the fraud carve-out | AI System, Compliance tab; profile |
| Art 9 risk management | `docs/risk-assessment.md` on file as `risk_assessment` evidence; response policy downgrades autonomy on drift | Evidence rows; Response policies |
| Art 10 data governance | `docs/data-governance.md`; synthetic data only; bureau reads sealed as sensitive reads | Evidence rows; Evidence Ledger |
| Art 11 + Annex IV | Technical documentation export | `GET /v1/admin/ai-systems/{gid}/documentation?framework=eu-ai-act` |
| Art 12 logging | Every action is a proxy_logs row in a signed chain; sealed action records per verdict | Runs, Audit chains, Evidence Ledger |
| Art 13 transparency to deployers | `docs/instructions-for-use.md` | Evidence + profile reference |
| Art 14 human oversight | Argument band holds every decline and every loan over 25,000 for an underwriter; operator run abort | Admin Console: Mission Control → Approvals (or `./demo.sh approve`); Compliance → Human Oversight tiles; `GET /compliance/oversight` |
| Art 15 accuracy/robustness | Envelope caps, guardrails, `eval_report` evidence, continuous checks | AI System → Contract; Mission Control → Inbox (checks) |
| Art 26 deployer obligations | Owner + oversight assignment declared; FRIA on file (Art 27) | AI System → Lifecycle: gate requirements |
| Art 27 FRIA | `docs/fria.md` as `impact_assessment`; required by the gate for high risk | AI System → Lifecycle |
| Art 49 registration | Asset register sync | Asset Register |
| Art 50 transparency to persons | Disclosure sentence in every letter; notice config | `GET /compliance/transparency` |
| Art 72 post-market monitoring | Liveness, drift, health, weekly digest, monthly report | Mission Control; Compliance → Reports |
| Art 73 serious incidents | Incident endpoint with the 15/10/2-day deadline rules; `verify.py --open-incident` shows the flow | Compliance → Incidents |
