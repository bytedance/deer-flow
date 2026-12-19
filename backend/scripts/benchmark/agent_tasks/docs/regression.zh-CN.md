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

## v0.1 放行检查

从仓库根目录按[实施范围与验收](./implementation-plan.zh-CN.md)运行完整套件。下面的用例位于 `backend/tests/`。使用 `uv run python -m pytest -q tests/<文件>::<测试函数>` 可以单独复现。表中 A 为 control，B 为 treatment。

| 行为 | 文件 | 测试函数 | 预期与排除条件 |
| --- | --- | --- | --- |
| 提供方仍在重试时超时 | test_bench_agent_tasks_run.py | test_a_wall_budget_that_ends_during_a_retry_is_the_providers_failure_on_a_real_gateway | 507 或空响应进入重试，在预算到期时尚未恢复，标记 blocked |
| 重试恢复 | test_bench_agent_tasks_run.py | test_a_two_turn_trial_recovers_from_a_provider_failure_on_a_real_gateway | 恢复后正常判分，不因早期失败排除 |
| 交付事件归属 | test_bench_agent_tasks_grade.py | test_only_the_trials_own_runs_can_supply_evidence | 排除外来 Run、重复 ID、重复交付或终态、无效路径、非终态及状态冲突。单张回执明确空交付时正常判分 |
| 执行与装配 | test_bench_agent_tasks_grade.py | test_sealed_record_must_match_planned_execution_and_assembly | 完成及运行中超时都核对本组计划 |
| 按调用方计数 | test_bench_agent_tasks_grade.py | test_collector_numbers_logical_calls_and_attempts_and_reads_back_offline | 同时声明主 Agent 和子 Agent 后，分开计数逻辑调用与重试，离线读取结果一致 |
| 越界采集 | test_bench_agent_tasks_grade.py | test_collector_refuses_records_outside_the_plan | 只声明主 Agent 时拒绝子 Agent 记录。物理请求位置不能换成逻辑位置 |
| 离线核对 | test_bench_agent_tasks_grade.py | test_manifest_verification_ties_records_to_the_trial_the_plan_and_the_observer | 校验试验身份、计划和观察器。重新封存不能让其他试验的记录生效 |
| 未确认的压缩 | test_bench_agent_tasks_grade.py | test_unconfirmed_compaction_excludes_only_its_own_pair | 消息缺失、结构错误、事件类型或调用者异常只排除对应配对，保留另一对 |
| 自定义摘要模板 | test_bench_agent_tasks_run.py | test_scripted_summary_is_opt_in_and_independent_of_lead_retries | 直接插入历史时，旧摘要和用户引用的标题不能增加模板计数。边界未知时缺报 |
| 模板方向 | test_bench_agent_tasks_run.py | test_compaction_observer_mounts_once_per_served_app_and_confirms_the_journal | 真实 Gateway 的内置模板计为 1，直接插入历史的短模板计为 0，未触发题没有摘要调用 |
| 计费口径 | test_bench_agent_tasks_grade.py | test_metrics_extracts_tokens_cache_tool_errors_callers_and_handles_missing_keys | 对照实际 Journal 和子 Agent 计数，避免重复计算 |
| 缓存覆盖 | test_bench_agent_tasks_grade.py | test_cache_coverage_distinguishes_omitted_partial_and_explicit_zero | 缺失或部分上报为未知，显式零可测 |
| 当前源码与补丁 | test_bench_agent_tasks_run.py | test_public_source_comparisons_resolve_the_checkout_and_apply_the_control_patch | 从检出版本导出源码，两组树不同，补丁可应用 |
| 场景与内容 | test_bench_agent_tasks_grade.py | test_source_tasks_bind_the_request_and_exclude_missed_scenarios | 错误消息或工具 ID 不能通过。边界漂移排除整对，零对时差值为 null |
| SQL 金额 | test_bench_agent_tasks_grade.py | test_revenue_sql_template_numeric_literals | 允许等值除数，拒绝错误列、金额和状态 |
| 报告字段 | test_bench_agent_tasks_grade.py | test_report_selects_only_named_numeric_facts_and_marks_excluded_peers | 只显示声明的数值、布尔值和未知状态，标出被排除的另一组 |
| 版本链接 | test_bench_agent_tasks_run.py | test_archive_consumes_one_plan_and_appends_two_grades_and_reports | 试验链接以设计 ID 定位，每一版报告分别指向自己的 Grade |
| CI 版本核验 | test_bench_agent_tasks_run.py | test_ci_accepts_only_its_complete_clean_pipeline_and_bound_report | 拒绝错误提交、阶段、执行、评分、文件摘要及越界 ID |
| CI 负例 | test_bench_agent_tasks_run.py | test_ci_rejects_a_completed_grade_without_a_valid_pair | 篡改一侧封存后，流水线仍可完成，CI 必须因覆盖不足拒绝 |
| 触发与阴性对照 | test_bench_agent_tasks_run.py | test_ci_requires_the_observed_template_contrast_and_confirmed_zero | 观察缺失、模板标记异常和未确认零次均不能放行 |
| 分轮输入 | test_bench_agent_tasks_run.py | test_turn_materials_and_persistent_edits | 2 轮和 6 轮的文件可见性、回读和最终交付独立检查 |

## 验证可执行示例

先在干净的浅克隆验证[首次运行](../../../../docs/AGENT_TASKS.md#first-run)、[配置开关](../../../../docs/AGENT_TASKS.md#compare-one-context-switch)和[CI 消费者](../../../../docs/AGENT_TASKS.md#read-a-result-and-use-it-in-ci)。然后运行[源码校准和三档边界](../../../../docs/AGENT_TASKS.md#context-budget-boundary)及[系统提示稳定性](../../../../docs/AGENT_TASKS.md#system-prompt-stability)。检查 `report.md` 的配对数、任务级失败项和证据链接。使用具备所需提交和镜像的完整仓库验证[三个 Skill 实验](./environments.zh-CN.md#复现-9194)，另跑容器隔离测试。脚本模型不支持对真实模型成功率、计费或缓存改进作推断。

## 观察记录关联样例

下面仅展示 `model_requests.v1` 的身份字段，省略 `record_version`、`evidence`、`provider`、`seq` 和 `facts`。可解析的完整样例见[参考证据](../tasks/budget-exact/reference/evidence.json)。`turn`、`rep`、`logical_call` 和 `attempt` 从 1 起。重试沿用同一调用序号。调用者范围为 `lead` 或 `subagent`，子 Agent 的调用记录带名称。压缩观察使用独立的 `event` 身份，日志中间件名称不能替代观察记录的调用者。

```json
{
  "trial": {"execution_id": "00000000000000000000000000000000", "task_id": "budget-exact", "arm": "fixture", "rep": 1},
  "call": {"run_id": "run-1", "turn": 1, "caller": "lead", "logical_call": 1, "attempt": 1, "placement": "model_physical"}
}
```
