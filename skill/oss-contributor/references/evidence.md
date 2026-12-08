# Choose evidence for the claim

Use these distinctions when an observation is ambiguous; they are not a new
status machine or a requirement to collect every kind of evidence.

| Observation | Supports | Still needs judgment |
| --- | --- | --- |
| Suspicious source or model lead | A hypothesis and next inspection | Supported caller, actual defect, impact and related work |
| Import/setup error or missing backend | An environment limitation | Whether target code fails once runnable |
| Isolated original failure and candidate pass | Behavior of that reproduction | Faithful dependencies, reachable caller and project integration |
| Native original failure and candidate pass | A repair within the exercised contract | Neighboring behavior, omitted backends and contribution value |
| Relevant project regressions pass | Coverage of those tests on that environment | Unexecuted integration, platforms and broader model quality |
| Matched repeated timings | Performance for the measured workload | End-to-end benefit and other devices/shapes/modes |
| Worklog ACCEPT / knowledge check / file hash | Recorded judgment / structure / file identity | Correctness, PR readiness or maintainer approval |

Keep the original and candidate source identities, environment and decisive
commands with the results. Verify which source was actually imported or loaded
when overlays, installed wheels, native libraries or compilation caches are in
play. Reusing a native library is valid when relevant, but is not a fresh build
of the current target revision.

An effective regression distinguishes the bug from a neighboring correct case.
Use the same test and assertions against both versions where possible. Ensure
the original fails for the intended behavior, not a broken test. Test actual
public contracts before relying on a helper-only test or mock; describe any
remaining integration gap. Adapt fixture paths without silently relaxing the
assertions, tolerances or workload.

For buffer/native interop, inspect byte count, accepted exporters, contiguity,
ownership and error cleanup when relevant. For autograd or optional outputs,
distinguish an input/state being present from an output/gradient being requested.
These are examples of contract questions, not assumptions about every defect.

For performance, match source, dtype/shape, numerical policy, runtime mode,
device and measurement method. Account for cold setup, compilation and competing
load; use interleaved/randomized repeats when order can confound a comparison.
Report scope and variability. Kernel time is not end-to-end model latency, and
correctness does not follow from speed. Do not invent a latency for an ordinary
bugfix just to fit an optimization record.

Stop or change approach when another environment repair has little expected
value. Preserve timeouts, crashes and partial runs as observations; a later pass
does not erase them. Record what additional evidence would resolve uncertainty.
