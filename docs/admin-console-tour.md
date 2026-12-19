# What to look at in the Admin Console

Where the demo shows up in the Admin Console once it has run. Part of the [Brutor Demo System](../README.md).

In the Admin Console (http://localhost:3002; sign in as the administrator of
your installation, `BRUTOR_DEFAULT_TENANT_ADMIN_USERNAME` /
`BRUTOR_DEFAULT_TENANT_ADMIN_PASSWORD` in Brutor's `.env`):

- **AI Estate → AI Systems → Brutor Demo System.** *Lifecycle*: stage `active`: a
  high-risk AI System in production requires proof of possession (`workload_pop`),
  which its agent presents with DPoP, and the gate recorded the floor it held the
  move to. *Contract*: the minted, approved and promoted configuration; `drifted` turns
  true the moment you change anything bound to the system. *Signals*:
  completion, error and cost against the envelope, drift, liveness. *Runs*:
  one row per application; open one to see its three steps (gather, assess,
  decide) over the eight nodes' calls, the model calls,
  the skill call, the fraud screener at depth 1 with a verified chain, the steps
  counted by continuity (`handle` for the agent's own, `chain` for the fraud
  screener's), and the guardrail and policy counters. A held run that an
  underwriter approved shows the applied decision as its last step. *Contract,
  Run continuity*: `required_for_protected` and the protected actions.
- **AI Estate → Resource Groups → Brutor Demo System → Governance → Identity.**
  The calls at `workload_pop`, the credential forms each agent can present and
  why not the others (its binding `pop`). The Fraud Screener is `active` too;
  its *Governance → Identity* tab lists its certificate calls under its SPIFFE
  ID, with the number of certificates (SPIRE renews the X.509-SVID hourly).
- **AI Estate → Resources → Identity Providers.** Borealis SPIRE (demo), its
  trust bundle source and state.
- **Mission Control → Analytics → Cost.** The model/tool split of the demo's
  spend: the bureau and fraud screener prices declared in EUR and charged in USD
  (see Declared tool prices).
- **Mission Control → Analytics → Agents.** The two agent identities, what they
  called, what was allowed and what was denied.
- **Mission Control → Approvals.** Every held decision (a decline or a loan
  over 25,000 EUR) waits here with its full arguments, for an administrator
  with `tool_approval:manage` to approve or reject.
- **Compliance → Obligations** (framework EU AI Act). The obligations board with
  dates; the profile, transparency, incidents and the monthly report are the
  sibling sections **Compliance → Profiles**, **Transparency**, **Incidents** and
  **Reports**.
- **Compliance → Human Oversight.** The tiles: requested, decided by a human,
  lapsed.
- **Compliance → Evidence Ledger.** Sealed records: every bureau read (the system is
  flagged `sensitive_data`) and every governed verdict, verifiable against
  the tenant's public key at `/.well-known/brutor-evidence-keys.json`.
