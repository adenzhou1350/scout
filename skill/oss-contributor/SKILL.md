---
name: oss-contributor
license: MIT
description: Investigate an upstream issue or Scout lead, reproduce and validate a focused repair, and prepare or maintain a contribution. Also configure, start, stop, and read an explicitly bound Scout instance while retaining its model backend and queue. Ordinary local edits do not need this workflow.
metadata:
  short-description: Useful upstream fixes with reproducible evidence
---

# Open source contributor

Deliver a useful, reviewable change, or an evidence-backed reason to stop with a
concrete reopening condition. Use the existing coding agent for investigation
and implementation. Choose the order and depth of work by the question, expected
value, available environment and user scope; these are decision criteria, not
mandatory stages or a requirement to create several agents.

## Start from the actual task

Accept a specific issue, repository observation, saved investigation or Scout
handoff. Respect the user's selected project and existing authorization. Read the
target repository's instructions and relevant contribution rules. Check current
source, related implementations and ownership before starting a competing patch.
An explicit issue needs no discovery service. For Scout input or service control,
read [scout.md](references/scout.md). Use its bound backend for inexpensive model
work and continuous discovery; the main agent handles selected owner decisions.
Do not replace that backend with main-model calls or start discovery to fill idle
capacity. Preserve the existing model, prompts, scope, queue and budgets unless
the user asks to change them. Control actions follow the user's existing authority.

On resume, read the existing task record and inspect the actual worktree before
repeating experiments. Preserve unrelated changes. Keep source revision, affected
caller, environment, decisive commands/results, uncertainties and next action in
one existing record. [tools.md](references/tools.md) describes optional local
bookkeeping and lesson retrieval; existing useful records need no migration.

## Investigate and repair

Trace the supported caller to the suspected behavior. Search relevant prior
lessons when they could save investigation; read their conditions and evidence,
and overturn advice that does not fit. A model hypothesis, source fragment or
retrieval score does not establish a defect or user impact.

Establish a runnable baseline and a discriminating reproduction on the relevant
path. Check that the original failure comes from that behavior rather than
imports, dependency versions, missing hardware or the test itself. Isolated
screens can guide investigation; retain their limits when moving to native tests.
Read [evidence.md](references/evidence.md) when selecting or interpreting checks.

Choose the smallest coherent repair of the root cause and its affected contract.
Match the repository's design and public test style. Keep independent experiments
out of the upstream diff unless they are useful maintained regressions. Reuse
native tests and existing execution tools; do not build another runner per issue.

Compare original and candidate with matching inputs, assertions and environment.
Add relevant controls and neighboring regressions. Select CPU, real GPU or other
backends according to the path being changed; a GPU bugfix need not become an
optimization study. For performance claims, preserve numerical requirements and
compare representative matched workloads with repeated measurements. Optional
hardware/compiler tools are described in [tools.md](references/tools.md).

Use current resource authority and site rules for execution. A lead or lesson
does not authorize a new machine, installation, service change or publication.
Do not disturb other workloads. When the environment or outcome remains unknown,
record the limitation and choose a bounded useful next check or stop; do not
replay an unknown remote outcome as if it had never executed.

## Deliver and retain useful experience

Inspect the resulting diff. Explain the user-visible problem, root cause, repair,
observed validation and remaining limits. Keep isolated success, native regression
coverage, performance evidence, readiness and maintainer acceptance distinct.
No bookkeeping status certifies these claims. Publication and PR maintenance use
the user's existing scope and the target's rules; a request for a draft remains
a draft. Follow concrete CI/review feedback on the current revision and avoid
duplicate public comments or repeated checks with no new signal.

Record a justified accept, reject or inconclusive decision with its scope and
next action. Preserve actual failure evidence and reopening conditions. Extract
a lesson only when it changes a future decision; search for duplicates, retain
applicability, exceptions and evidence, and avoid private logs or machine details.
Keep case-specific ownership/deferral history in the task record rather than a
universal rule. Writing a lesson is not proof that another agent consumed or
benefited from it; updates to separate Scout snapshots are explicit.

For a local, dependency-free practice task, use
[cpu-example.md](references/cpu-example.md). It is a deliberately faulty teaching
fixture, not an upstream finding or evidence of improved contribution yield.
