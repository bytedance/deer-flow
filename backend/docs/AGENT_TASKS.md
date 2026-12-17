# Agent Tasks paired experiments

Run the [benchmark commands](../scripts/benchmark/agent_tasks/README.md) from backend.
The [offline coverage matrix](../scripts/benchmark/agent_tasks/docs/regression.zh-CN.md) links the behaviors to the owning tests.

Configuration experiments still use `declared_lever` and two `arms`.
The plan records comparison version 1, the changed paths and the exact sequence of
task, arm and repetition. Odd repetitions start with control. Even ones start
with treatment. A plan needs the assembly fingerprint for each arm of each task.
Two references resolving to the same setting invalidate a configuration
contrast, as do two identical assemblies. Older plans without comparison
metadata retain the original configuration rules.

In the synthetic editing check, both arms write a draft, attempt a blind
overwrite, read the file and submit the final revision. Compare the
`deerflow_write_block` receipts in the tool messages separately from delivery
and final bytes. Successful recovery can leave identical correct files.
