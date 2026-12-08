# Scout control, intake and feedback

Scout supplies hypotheses and context; an issue supplied by the user needs no
discovery service. Installing this skill does not start Scout or broaden its scope.

## Everyday use

With an existing default connection, start with a bounded read:

```text
python <SKILL_ROOT>/scripts/contributor.py scout status
python <SKILL_ROOT>/scripts/contributor.py scout config
python <SKILL_ROOT>/scripts/contributor.py scout observations --limit 2
python <SKILL_ROOT>/scripts/contributor.py scout inspect <SOURCE_ID>
python <SKILL_ROOT>/scripts/contributor.py scout leads --limit 2
```

`config` describes the selected saved configuration. Check `status` before
attributing that configuration or knowledge snapshot to the current process.
Read `job <SOURCE_ID>` when the bounded summary leaves a concrete question;
it can return the full retained packet and answer. Observations are hypotheses,
and `NO_LEAD` is not proof that the upstream code has no defect.

| Status | Meaning and next step |
| --- | --- |
| `RUNNING` | Lock, heartbeat and the selected process/service agree; this does not establish provider health or useful findings. |
| `ACTIVE_UNBOUND` | The runner lock is held, but identity or heartbeat is not fully confirmed. Inspect the live PID and owning service; do not start a competing controller. |
| `STARTING` | A process is observed but running evidence is incomplete. Read status again before deciding what happened. |
| `STOP_REQUESTED` | The STOP signal is present while the runner still holds the lock. Wait for drain completion. |
| `STOPPED`, `IDLE`, `INTERRUPTED` | The observed controller is not running; retained state differs. Preserve its queue and inspect the requested action before restarting. |
| `UNKNOWN` | Observation or transport was inconclusive. Inspect the same instance without replaying an ambiguous mutation. |

If another task deploys a new service/library, a saved profile can become stale
while Scout keeps running. Verify the current process, unit, plan and source
identity, prepare an updated connection file, then explicitly replace the binding:

```text
python <SKILL_ROOT>/scripts/contributor.py scout bind --replace --from <VERIFIED_CONNECTION_JSON>
```

This changes only the local connection after validation, detects concurrent
profile edits and does not restart Scout. There is no automatic rebinding.

## Connect once, operate the same backend

Scout owns collection, model calls, deduplication, budgets and persistent queues.
The main agent reads bounded observations and selected leads; it should not redo
every investigation or poll an unchanged queue continuously.

The existing Scout host needs its own Python 3.11+ environment and library. The
skill's notebook/knowledge tools still need only Python 3.10+. Keep connection
profiles and provider credentials outside the exported skill and Git. An explicit
profile binds these fields (replace the example paths with verified values):

```json
{
  "version": 1,
  "transport": "ssh",
  "ssh": {"host": "existing-scout-alias", "config": "/local/private/ssh-config"},
  "python": "/remote/scout-env/bin/python",
  "library": "/remote/reviewed-runtime/scripts",
  "root": "/remote/existing-run",
  "service": {
    "unit": "existing-scout.service",
    "plan": "/remote/private/start-plan.json",
    "launcher": "/remote/reviewed-boot/scout_runtime_entry.py",
    "xdg_runtime_dir": "/run/user/1000"
  }
}
```

For local control use `transport: "local"`, omit `ssh`, and select local absolute
paths. For an unmanaged instance omit `service` and supply `run_args`, the exact
existing Scout run options after `run`, including an explicitly chosen backend
and interpreter. Do not include `--root` or `run` in that list. A systemd profile
uses the actual pinned launch plan; omit `run_args` to avoid a second stale copy.
The client does not provision SSH, environments, systemd units or providers.
The service's actual ExecStart must match the selected interpreter, launcher and
plan. An optional `launcher_sha256` can retain an already verified startup-tool
identity. The default launcher is `scout_runtime_entry.py` in the selected library;
specify its verified path when an existing deployment uses a separate boot copy.

Replace placeholders with verified paths and quote them for your shell:

```text
python <SKILL_ROOT>/scripts/contributor.py scout --profile <PRIVATE_PROFILE> bind --from <VERIFIED_CONNECTION_JSON>
```

`bind` validates and saves the connection only. The default profile is
`$CODEX_HOME/oss-contributor/scout.json` (or `~/.codex/oss-contributor/scout.json`);
`OSS_CONTRIBUTOR_SCOUT_PROFILE` can explicitly select another. No profile is
bundled. An unavailable connection is an unknown observation, not a stopped job.
Without `--replace`, binding refuses to overwrite an existing profile.
SSH uses the existing configuration with strict host-key checking and no retry.
Long requests go over stdin. Do not replay a timed-out mutation; inspect the same
instance and retained state first.

## Configure and control continuous operation

```text
python <SKILL_ROOT>/scripts/contributor.py scout --profile <PRIVATE_PROFILE> configure --set hours=0 --set max-jobs=12 --set token-budget=200000
python <SKILL_ROOT>/scripts/contributor.py scout --profile <PRIVATE_PROFILE> start
python <SKILL_ROOT>/scripts/contributor.py scout --profile <PRIVATE_PROFILE> stop
python <SKILL_ROOT>/scripts/contributor.py scout --profile <PRIVATE_PROFILE> status
python <SKILL_ROOT>/scripts/contributor.py scout --profile <PRIVATE_PROFILE> start --resume
```

The numbers above are examples, not replacements for the user's current policy.
`hours=0` means run continuously; `max-jobs=0` or `token-budget=0` disables a cost
bound. Never infer the latter from a request for continuous operation. Retain
existing limits and model settings when adding the control entrypoint. Use
`configure --args-json <REVIEWED_ARGV_ARRAY>` for an explicit full argument update.
Research scope is selected by the existing `--research` config; model/provider
settings stay in the existing private backend config. Do not silently rewrite
their contents or choose a faster model as part of interface work.
Use `--set python=/absolute/interpreter` to select the worker interpreter. The
client preserves the older option spelling required by pinned installations.

Configuration is validated before saving. For systemd it changes only the
existing launch plan's argv with a hash check, preserving its source pins and
other fields; local unmanaged profiles save the desired run options. It does
not restart a process or hot-reload research configuration. Read the saved config
and actual runtime separately. When no matching startup record exists, whether
all desired arguments are currently applied may remain unknown.

`start` reuses the same root and original Scout single-runner lock. Managed
instances start through their existing systemd user unit (Restart=no); unmanaged
ones detach the actual Scout controller. A start request is STARTING until its
process identity, held runner lock and fresh heartbeat agree. Do not launch a
second instance because the first response was slow. `stop` writes Scout's STOP
signal: no new claims, bounded in-flight calls drain. STOP_REQUESTED is not proof
of exit. Observe completion before an explicit `start --resume` clears STOP.
No force-kill or automatic restart is supplied. A stopped or crashed controller
retains its queues and accounting; unknown prior requests are not requeued.

For a genuinely new instance, `init` creates its Scout database explicitly.
Read commands never initialize a missing root. To send a reviewed public-source
packet to the existing queue, use `submit --packet <PACKET_JSON>`; existing Scout
validation, duplicate handling and budget admission still apply. Enqueuing is
not immediate execution or permission to publish. Do not start the separate
delivery worker just to read leads.

The `scout knowledge` command queries the selected Scout instance's library.
The packaged lesson snapshot is available through the separate `knowledge` command.

## Interpret results and hand off

Carry the source revision, affected caller, reproduction, environment and missing
checks into the investigation. Delivery labels do not imply independent review
or native qualification; check current source and related work before adoption.

When selecting from a live queue, use its supported `select_leads` path and
owner deferrals. Raw REVIEW rows may be superseded ancestors. Carry existing owner exclusions
with repeated `leads --exclude-source-id <ID>` options; narrow retained intake
with `--source-id <ID>`. Add `--include-needs-context` only for one explicit
retained source; the actual reader keeps its original state and admission rules.
Use `inspect` for read-only task-chain metadata on saved source IDs. It uses the selected Scout's
owner-intake helper when present, or a bounded read-only compatibility query for
older deployments. The query does not determine lead eligibility. A completed
child or deferred item is not a reason to reset the queue. Do not replay unknown
model/execution outcomes or consume more budget merely to obtain a candidate.

Isolated before-fail/after-pass may coexist with official_suite_passed=false,
production_reachability_confirmed=false and pr_ready=false. Preserve these
limits and investigate the native caller. Model output and retrieved advice do
not grant execution or publishing authority. The responsible coding agent can
make decisions within existing user authority without adding approval ceremonies.

Keep reusable lessons separate from an issue's ownership and deferral notes.

Scout and the packaged library are separate snapshots; synchronize reviewed
updates explicitly. Retrieval alone does not prove a lesson was used or useful.

PR creation/updates use the user's GitHub tools and authorized scope. Scout's
`mark_pr` records an existing URL; it does not create a PR or certify readiness.

For code maintenance, see the [control code map](architecture.md). It explains
the client/bridge boundary and the invariants behind the less obvious comments.
