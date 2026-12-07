# brutor-demo-dotnet-letters

The loan letters of the Brutor Demo System, written from **.NET** through runtime hooks
(Enterprise Edition). It plays the same five letters as the Python agent's ACS scene, with a
workload identity of its own, so the same policies judge a process that is not Python:

| Letter | Decided by |
|---|---|
| a decline with no `reason_code` | the customer's Cedar manifest |
| a letter that promises an approval | the customer's Rego manifest |
| a letter under `/outbox/` | Brutor's argument policy |
| a letter with a phone number | the Rego manifest, on Brutor's PII annotation |
| a compliant letter | allowed, and written |

```bash
./demo.sh up --require-hooks     # or plain `up`: step 11h gives this agent its identity and grant
./demo.sh acs-dotnet-scene       # builds the image, runs it once, checks the Control Plane's decisions
```

It uses `Brutor.RuntimeHooks` (a `HookSession` around `write_file`: `PreToolCallAsync`, the write only
when `Proceeds`, `PostToolCallAsync`) and `Brutor.AgentAuth.Spiffe` (`WorkloadAuth`: the JWT-SVID from
the SPIRE agent, no key in the process). `Program.cs` prints one JSON object per line, in the shape of
`python -m screening_agent.scenes acs`. The image restores the packages from `packages/` (git-ignored;
`BRUTOR_DOTNET_PACKAGES` is the folder `demo.sh` copies the `.nupkg` files from) and then from nuget.org.
Its fixed user id (10103) is what SPIRE's unix attestor tells it apart by.

.NET 8. `Brutor.RuntimeHooks` is licensed for the Enterprise Edition.
