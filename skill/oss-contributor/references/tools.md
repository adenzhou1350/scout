# Tools and durable task records

The portable package needs Python 3.10+ and the standard library for its two
local tools. The target project's tests have their own dependencies. Resolve
`SKILL_ROOT` to the directory containing this SKILL.md, use absolute script paths
from any target working directory, and use the available Python interpreter.

```text
python <SKILL_ROOT>/scripts/contributor.py knowledge search "buffer lifetime" --limit 3
python <SKILL_ROOT>/scripts/contributor.py worklog init --run <TASK_DIR> --objective "Investigate the reported behavior" --source "repo and baseline commit" --workload "affected caller and input" --hardware "observed OS/runtime/device"
python <SKILL_ROOT>/scripts/contributor.py worklog record --run <TASK_DIR> --kind baseline --summary "Original fails in the affected call" --evidence <BASELINE_LOG> --command "the command actually run"
python <SKILL_ROOT>/scripts/contributor.py worklog record --run <TASK_DIR> --kind correctness --summary "Candidate passes the focused and neighboring cases" --evidence <CANDIDATE_LOG> --command "the command actually run" --source "repo and candidate commit or identified worktree"
python <SKILL_ROOT>/scripts/contributor.py worklog record --run <TASK_DIR> --kind decision --status INCONCLUSIVE --summary "State the evidence, remaining gap and useful next action"
python <SKILL_ROOT>/scripts/contributor.py worklog status --run <TASK_DIR>
```

Replace bracketed values with observed context; they are not shell variables.
Quote paths/text for the caller's shell. Keep the notebook outside tracked source
or in the target's ignored task directory. Existing notes need no conversion.

`worklog` is bookkeeping: it never executes the command string or infers results.
It hashes linked evidence and reports missing/changed files on status; its status
command can succeed while reporting drift, so inspect the result. Preserve or
re-record changed evidence before relying on it. One writer owns a notebook.
ACCEPT/REJECT/INCONCLUSIVE are explicit scoped judgments, not automatic readiness
or permission to publish. For a normal bugfix, record a plain decision. Optional
candidate/family/frontier fields are for measured performance experiments and
require actual latency for an accepted candidate.

`knowledge` searches complete cards with conditions, exceptions and public
evidence. Scores are lexical overlap, not truth or applicability. Query a few
relevant terms and read the matching cards; do not load the whole library.
`knowledge check` checks structure and duplicates offline, not scientific merit.

The exported `knowledge/lessons/` is a snapshot of the maintained library, not a
live connection to the source checkout or Scout. Use an explicit maintained
directory for updates when one exists:

```text
python <SKILL_ROOT>/scripts/contributor.py knowledge --directory <LESSON_DIR> search "your finding"
python <SKILL_ROOT>/scripts/contributor.py knowledge --directory <LESSON_DIR> add --file <REVIEWED_CARD_JSON>
python <SKILL_ROOT>/scripts/contributor.py knowledge --directory <LESSON_DIR> check
```

Read `knowledge/README.md` in the exported package (or in the source repository)
for the card format and replacement rules. Search before adding, use the same
stable id for the same lesson, and keep private evidence out of public cards.
Updates are reviewed explicitly; re-exporting does not merge installed changes.
Do not silently overwrite an installed library to update it.

## Execution and optional specialist tools

Run project tests with the agent's existing command tools. Capture the real exit
status and decisive output; logging commands must not mask test failure. A
capture script is not a security sandbox or automatic dependency installer.
Use the repository's normal runner and available authorized environment.

For short isolated checks, use an installed `agent-sandbox` skill with its MCP
tools or explicitly configured client. Choose an existing profile whose runtime
matches the reviewed test; follow that skill's health, evidence and cleanup
checks. Its `operator_check.py` compares reviewed GPU operators, not CPU tests.
Use the project's own test runner inside a matching CPU profile for CPU work;
GPU execution still requires the sandbox's current admission checks.

When an explicitly selected Scout checkout is available, reuse its documented
`scout_native_run` and package overlay helpers if suitable. Invoke its CLI or
reviewed export; do not import a guessed sibling checkout or start its services.

For GPU work, use the target project's profiling tools and a matching device.
Hardware profiling tools and GPU runtimes are not bundled with this Skill.
Hardware inventory, CPU simulation and compiler inspection do not replace real
device correctness/performance evidence. Do not translate a working kernel to
another language simply to fit an available tool.

The entrypoint in a source checkout uses that checkout's existing helpers; the
exported entrypoint uses the bundled copies. Both preserve the tools' arguments,
caller working directory, output and exit code. The `scout` command dispatches
the separate client/bridge described in [scout.md](scout.md). It operates an
explicitly configured existing instance; the Scout engine, provider credentials,
queue data and machine configuration are not bundled. Worklog and ordinary
knowledge commands do not call that backend.
