# How the Scout control code fits together

Start with `contributor.py`, then follow the requested command into
`scout_client.py` and `scout_bridge.py`. The bridge calls the selected Scout
installation. It does not contain a discovery loop or a model client.

```mermaid
flowchart LR
    Agent[User / coding agent] --> Skill[oss-contributor instructions]
    Skill --> CLI[contributor.py scout]
    CLI --> Client[scout_client.py]
    Client -->|local subprocess or SSH stdin| Bridge[scout_bridge.py]
    Bridge --> Scout[Existing Scout library and service]
    Scout --> Queue[Persistent queue and accounting]
    Scout --> Model[Configured inexpensive model backend]
    Scout --> Results[Observations and selected leads]
    Results --> Agent
```

## Where to make a change

| File | Responsibility | Examples of changes that belong here |
| --- | --- | --- |
| `scripts/contributor.py` | Small command launcher | Route `scout`, `worklog` and `knowledge`; forward their arguments |
| `scripts/scout_client.py` | Interface on the agent's machine | Parse CLI options, read a private connection profile, send one request, decode its response |
| `scripts/scout_bridge.py` | One request on the Scout host | Validate the selected installation, read state, save next-start configuration, start or drain the existing controller |
| Existing Scout modules | Background investigation | Discovery, model calls, budgets, deduplication, provider cooldown and queue transitions |
| `scripts/worklog.py`, `scripts/knowledge_notes.py` | Portable contribution helpers | Local investigation records and the bundled lesson snapshot |

The last two helpers are bundled beside the launcher.
`scout knowledge` separately
uses the explicitly selected Scout installation's reader and lesson library.

The bridge remains one file because the client sends its source over SSH stdin.
Splitting it into remotely imported support modules would require deploying and
versioning those files too. Functions inside the bridge separate observation,
configuration and process control without adding that deployment dependency.

## Follow a request

1. **Parse and bind.** The client reads an explicit private profile: transport,
   interpreter, library and run root, plus an optional existing service/plan.
   The profile selects an installation; it does not contain provider credentials.
2. **Send once.** Local requests use a subprocess. SSH requests carry the bridge
   and JSON input over stdin, avoiding command-length and shell-quoting problems.
3. **Use the real backend.** The bridge imports only the selected library and
   checks managed-service source pins. Its `_ServicePlan` names the connection,
   plan, hash, argv and parsed options instead of passing positional tuple fields.
4. **Return evidence.** The bridge emits `{ok: true, result: {...}}` or an error
   envelope. The client rejects malformed responses. A timeout leaves the
   outcome unknown; it does not cause an automatic second request.

The client owns a connection profile. A managed Scout's launch plan owns desired
run options. Runtime heartbeat/process observations describe what is running.
These are separate facts: reading a saved configuration cannot establish that
the live process loaded it. An explicit `bind --replace` updates a connection
after validation and checks that nobody changed the old profile meanwhile.

## Comments worth preserving

- **The original lock decides whether a controller is active.** The bridge's
  control lock only serializes control requests; it is not a replacement for
  Scout's single-runner lock.
- **A PID alone is insufficient.** Status combines process creation identity,
  the held lock, heartbeat freshness and the selected service where applicable.
  `ACTIVE_UNBOUND` must remain distinct from a stopped controller.
- **Record an attempted start before launching.** If transport disappears after
  launch, the retained request prevents treating an ambiguous outcome as a fresh
  start. Confirm current state before taking another action.
- **Stop drains through Scout.** It writes the existing STOP signal and does not
  kill workers. Configuration is saved for the next start, not silently reloaded.
- **Compatibility is bounded.** Older parser extraction only recognizes reviewed
  layouts. The task-chain fallback is read-only metadata, not a new lead selector.

See [scout.md](scout.md) for operation and state interpretation. Run the focused
client/bridge tests against a reviewed Scout installation after changing control
behavior; use an isolated empty queue for lifecycle tests. A passing control
test does not measure discovery quality or PR acceptance.
