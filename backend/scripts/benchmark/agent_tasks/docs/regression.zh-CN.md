# Agent Tasks 离线回归矩阵

在 backend 目录用 uv run python -m pytest -q 运行下列文件。真实 Gateway 的用例只替换模型响应。smoke 的完成数、评分通过数、有效配对数和用量完整的配对数分别从 Run、Grade 和 Report 读取。脚本用量是估算值。

| 行为 | tests/ 下的文件 | 测试函数 |
| --- | --- | --- |
| 旧格式、封存和只读 | test_bench_agent_tasks.py | test_frozen_v2_plan_and_seal_are_read_without_rewriting |
| 篡改和移动 | test_bench_agent_tasks.py | test_a_seal_does_not_hold_for_evidence_that_was_changed_or_moved |
| 锁定配置 | test_bench_agent_tasks_run.py | test_plan_refuses_patches_that_reach_runner_owned_settings |
| 相同装配 | test_bench_agent_tasks_run.py | test_plan_cli_refuses_a_lever_the_descriptor_does_not_show |
| 别名 | test_bench_agent_tasks_run.py | test_plan_refuses_arms_that_name_one_value_twice |
| 组内漂移 | test_bench_agent_tasks_run.py | test_an_agent_that_differs_from_the_plan_makes_the_trial_a_harness_error |
| 配对和真实执行 | test_bench_agent_tasks_run.py | test_scripted_experiment_runs_both_arms_through_the_gateway_and_writes_the_contract |
| 判分器不同 | test_bench_agent_tasks_grade.py | test_g3_plan_controls_report_unexpected_duplicates_digest_mismatch_not_graded_and_uneven_exclusions |
| 缺配对 | test_bench_agent_tasks_grade.py | test_report_plans_missing_tasks_and_pairs_from_experiment_json |
| 缺用量 | test_bench_agent_tasks_grade.py | test_missing_metrics_exclude_both_arms_from_every_cost_mean |

## 观察记录关联样例

沿用 TrialRecord 身份。turn、rep、logical_call 和 attempt 从 1 起。logical_call 在同一次 Trial 的同一 caller 内递增。重试沿用原逻辑调用，增加 attempt。caller 可取 lead、subagent:<名称> 或 middleware:<名称>。工具调用 ID 仅作附加信息。

```json
{"execution_id":"0123456789abcdef0123456789abcdef","task_id":"edit","arm":"control","rep":1,"run_id":"run-01","turn":1,"caller":"lead","logical_call":1,"attempt":1,"placement":"MODEL_PHYSICAL"}
```
