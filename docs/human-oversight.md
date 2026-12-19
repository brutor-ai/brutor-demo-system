# Approving a held decision

What happens when the gateway holds a decision for an underwriter, and how to decide it in the Admin Console, from a terminal, or in the Enterprise User Portal. Part of the [Brutor Demo System](../README.md).

Setup gives every approval hold a 24-hour window: the organisation's approval
window (**AI Estate → Resource Groups → Borealis Consumer Finance AB → Governance →
Approvals**, inherited by both AI
Systems) covers every hold — the recommendation band, notes, skill runs and holds raised
while a drift response has demoted the system. If nobody decides in time, the agent
records a note, the application stays in `received`, and the next tick screens it
again and raises a fresh approval, so the queue always shows the current decision
until an underwriter acts. Rejecting an approval hands the application off to
manual review (status `needs_manual_review`, with a note), so it is not screened
into a fresh hold again.


1. Wait for a run to end `application_processed.held_for_underwriter` (the log line says "held for
   underwriter, approval id ..."; `verify.py` lists pending approvals, and so
   does `./demo.sh approve`).
2. Admin Console (http://localhost:3002), **Mission Control → Approvals**. Open
   the request. You see the tool (`applications_set_recommendation`), the
   full arguments (recommendation, amount, rationale, affordability class,
   fraud verdict, the letter) and which policy rule held it. Deciding needs
   `tool_approval:manage`, which the tenant administrator has. **Compliance →
   Human Oversight** shows the tiles (requested, decided by a human, lapsed).
3. Approve (optionally with a note) or reject.
4. On its next tick the agent polls `GET /v1/approvals/{id}/poll` with its
   workload identity, receives the one-time approval token, and re-issues the identical
   write with `X-Approval-Token` as a step of the held run (`apply_approved_decision`,
   outcome `application_processed.underwriter_decision_applied`): the token is bound to
   that run, so the run that was held is the one that ends with the applied decision. A rejection
   hands the application off to manual review (outcome
   `application_processed.sent_to_manual_review`) and the recommendation is dropped. Approvals expire; an expired hold is
   re-raised by the agent, so the queue always holds the current decision.

**From a terminal, or unattended.** `approve.py` makes the same decision
through the same control-plane routes, signed in as the administrator:

```bash
./demo.sh approve                    # list the pending holds (id, application, recommendation, amount)
./demo.sh approve <approval-id>      # approve one
./demo.sh approve --reject <id>      # reject one
./demo.sh approve --all --wait 900   # wait up to 15 minutes for a hold, then approve every pending one
./demo.sh resolve                    # run one agent tick now instead of waiting for the next
```

`approve` exits 0 when every decision was recorded, 1 when the Control Plane
refused one (already decided, expired, gateway unreachable), 3 when `--wait`
ran out with nothing pending.

**Enterprise Edition variant: an underwriter in the User Portal.** The
Enterprise Edition has a User Portal with end-user sign-in, where a member of
the system's resource group can decide instead of an administrator. Run
`./demo.sh up --portal-approver` (or `python setup.py --portal-approver`):
it creates the portal user `underwriter` ("Anna Berg (Underwriter)") in the
end-user group `borealis-underwriters`, binds the group to the demo system,
and writes her credentials to `.demo.env` (`PORTAL_UNDERWRITER_USER` /
`PORTAL_UNDERWRITER_PASSWORD`; the password is generated unless you set
`PORTAL_UNDERWRITER_PASSWORD`). She then decides in the User Portal
(http://localhost:3001), Inbox, Approvals. On a Community Edition gateway,
which serves no User Portal, the flag stops the setup before it creates
anything and says why.

Nothing changes between what the underwriter saw and what is recorded: the
gateway matches the retried call against the approved arguments.
