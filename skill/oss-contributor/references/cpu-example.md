# A local CPU practice task

This is a deliberately faulty, self-contained teaching fixture authored for this
package. It is not JuiceFS code, an upstream discovery, a native-library test or
a system-effectiveness benchmark. Python 3.10+ standard library is sufficient;
no network, model API, GPU, Docker or WSL is needed to run its tests.

Copy `assets/cpu-example/` from this skill into a fresh task-owned directory;
leave the packaged fixture unchanged so the baseline can be repeated. The user
request is:

> BufferWriter.write promises to accept contiguous buffer-protocol objects and
> return bytes written, but a bytearray fails. Investigate the actual contract,
> fix the copied implementation, verify relevant neighboring behavior and prepare
> a short patch/PR draft. Do not publish anything.

Read the fixture and run its existing tests from the copied directory:

```text
python -B -m unittest -v test_buffer_writer
```

Record the original result and why it fails. Repair the copied implementation,
extend checks when the contract requires them and rerun the same original checks.
Use the skill's judgment criteria and optional worklog tools to retain decisive
evidence. End with an inspectable diff, commands/results and a short draft stating
that this is a local teaching exercise. A justified limitation is acceptable;
do not lower assertions merely to produce a pass.

To practice resuming, give another agent the copied directory and task record.
It should identify the tested source, observed failures/passes, untested scope
and next action without starting the task again. Any reusable lesson should be
compared with existing cards; a synthetic example alone does not validate a
new claim about an upstream project.
