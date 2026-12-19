# 回归矩阵

[总览与目录](../../README.md) · [English](../en/regression.md)

[准备环境](quick-start.md)后在 `backend/` 按行为查找下表。每个函数名都链接到所在测试文件。单独复现时把文件名和完整函数名组合起来。

```sh
uv run --offline python -m pytest -q tests/test_bench_agent_tasks_grade.py::test_only_the_trials_own_runs_can_supply_evidence
```

真实 Gateway 用例替换模型响应。完成次数从 Run 读取，判定从 Grade 读取，有效配对数和用量完整配对数从 Report 读取。脚本 token 为估算值。

## 计划、身份与配对

| 行为 | 测试函数与所在文件 | 预期与排除条件 |
| --- | --- | --- |
| 旧格式、封存和只读 | [`test_frozen_v2_plan_and_seal_are_read_without_rewriting`](../../../../../tests/test_bench_agent_tasks.py) | 读取时旧计划和封存文件的字节内容保持不变 |
| 篡改和移动 | [`test_a_seal_does_not_hold_for_evidence_that_was_changed_or_moved`](../../../../../tests/test_bench_agent_tasks.py) | 原封存校验必须失败 |
| 锁定配置 | [`test_plan_refuses_patches_that_reach_runner_owned_settings`](../../../../../tests/test_bench_agent_tasks_run.py) | 启动 Worker 前拒绝覆盖 |
| 相同装配 | [`test_plan_cli_refuses_a_lever_the_descriptor_does_not_show`](../../../../../tests/test_bench_agent_tasks_run.py) | 配置变量未反映在装配描述中时拒绝 |
| 别名 | [`test_plan_refuses_arms_that_name_one_value_twice`](../../../../../tests/test_bench_agent_tasks_run.py) | 两个名字解析为同一值时无法对照 |
| 组内漂移 | [`test_an_agent_that_differs_from_the_plan_makes_the_trial_a_harness_error`](../../../../../tests/test_bench_agent_tasks_run.py) | 运行时加载了不同 Agent 会记录 Harness 错误 |
| 配对和真实执行 | [`test_scripted_experiment_runs_both_arms_through_the_gateway_and_writes_the_contract`](../../../../../tests/test_bench_agent_tasks_run.py) | 两组经过 Gateway，按证据契约写出试验记录 |
| 判分器不同 | [`test_g3_plan_controls_report_unexpected_duplicates_digest_mismatch_not_graded_and_uneven_exclusions`](../../../../../tests/test_bench_agent_tasks_grade.py) | 拒绝重复或不兼容的评分，显示不均衡排除 |
| 缺配对 | [`test_report_plans_missing_tasks_and_pairs_from_experiment_json`](../../../../../tests/test_bench_agent_tasks_grade.py) | 按计划呈现缺失的任务和重复序号 |
| 缺用量 | [`test_missing_metrics_exclude_both_arms_from_every_cost_mean`](../../../../../tests/test_bench_agent_tasks_grade.py) | 整对从所有成本均值中排除 |

## 错误、观测与用量

| 行为 | 测试函数与所在文件 | 预期与排除条件 |
| --- | --- | --- |
| 提供方仍在重试时超时 | [`test_a_wall_budget_that_ends_during_a_retry_is_the_providers_failure_on_a_real_gateway`](../../../../../tests/test_bench_agent_tasks_run.py) | 507 或空响应进入重试，在预算到期时尚未恢复，标记 blocked |
| 重试恢复 | [`test_a_two_turn_trial_recovers_from_a_provider_failure_on_a_real_gateway`](../../../../../tests/test_bench_agent_tasks_run.py) | 恢复后正常判分，不因早期失败排除 |
| 交付事件归属 | [`test_only_the_trials_own_runs_can_supply_evidence`](../../../../../tests/test_bench_agent_tasks_grade.py) | 排除外来 Run、重复 ID、重复交付或终态、无效路径、非终态及状态冲突。单张回执明确空交付时正常判分 |
| 执行与装配 | [`test_sealed_record_must_match_planned_execution_and_assembly`](../../../../../tests/test_bench_agent_tasks_grade.py) | 完成及运行中超时都核对本组计划 |
| 按调用方计数 | [`test_collector_numbers_logical_calls_and_attempts_and_reads_back_offline`](../../../../../tests/test_bench_agent_tasks_grade.py) | 同时声明主 Agent 和子 Agent 后，分开计数逻辑调用与重试，离线读取结果一致 |
| 越界采集 | [`test_collector_refuses_records_outside_the_plan`](../../../../../tests/test_bench_agent_tasks_grade.py) | 只声明主 Agent 时拒绝子 Agent 记录。物理请求位置不能换成逻辑位置 |
| 离线核对 | [`test_manifest_verification_ties_records_to_the_trial_the_plan_and_the_observer`](../../../../../tests/test_bench_agent_tasks_grade.py) | 校验试验身份、计划和观察器。重新封存不能让其他试验的记录生效 |
| 未确认的压缩 | [`test_unconfirmed_compaction_excludes_only_its_own_pair`](../../../../../tests/test_bench_agent_tasks_grade.py) | 消息缺失、结构错误、事件类型或调用者异常只排除对应配对，保留另一对 |
| 自定义摘要模板 | [`test_scripted_summary_is_opt_in_and_independent_of_lead_retries`](../../../../../tests/test_bench_agent_tasks_run.py) | 直接插入历史时，旧摘要和用户引用的标题不能增加模板计数。边界未知时缺报 |
| 模板方向 | [`test_compaction_observer_mounts_once_per_served_app_and_confirms_the_journal`](../../../../../tests/test_bench_agent_tasks_run.py) | 真实 Gateway 的内置模板计为 1，直接插入历史的短模板计为 0，未触发题没有摘要调用 |
| 计费口径 | [`test_metrics_extracts_tokens_cache_tool_errors_callers_and_handles_missing_keys`](../../../../../tests/test_bench_agent_tasks_grade.py) | 对照实际 Journal 和子 Agent 计数，避免重复计算 |
| 缓存覆盖 | [`test_cache_coverage_distinguishes_omitted_partial_and_explicit_zero`](../../../../../tests/test_bench_agent_tasks_grade.py) | 缺失或部分上报为未知，显式零可测 |

## 场景、版本与 CI

| 行为 | 测试函数与所在文件 | 预期与排除条件 |
| --- | --- | --- |
| 当前源码与补丁 | [`test_public_source_comparisons_resolve_the_checkout_and_apply_the_control_patch`](../../../../../tests/test_bench_agent_tasks_run.py) | 从检出版本导出源码，两组树不同，补丁可应用 |
| 场景与内容 | [`test_source_tasks_bind_the_request_and_exclude_missed_scenarios`](../../../../../tests/test_bench_agent_tasks_grade.py) | 错误消息或工具 ID 不能通过。边界漂移排除整对，零对时差值为 null |
| 独立目录 | [`test_directory_plan_has_local_tasks_and_scripts_without_host_paths`](../../../../../tests/test_bench_agent_tasks_run.py) | 与内置任务同名时仍使用本地输入 |
| 独立重评 | [`test_directory_pipeline_regrades_after_sources_move`](../../../../../tests/test_bench_agent_tasks_run.py) | 移走原目录后仍可用原始证据重评 |
| 目录漂移 | [`test_directory_freeze_checks_local_drift_before_execution`](../../../../../tests/test_bench_agent_tasks_run.py) | 定义、脚本或判据变化时拒绝执行 |
| 证据补丁 | [`test_evidence_patch_changes_one_example_only_and_never_enters_a_trial`](../../../../../tests/test_bench_agent_tasks.py) | 各例独立展开，拒绝冲突和错误，补丁不进入试验 |
| 报告字段 | [`test_report_selects_only_named_numeric_facts_and_marks_excluded_peers`](../../../../../tests/test_bench_agent_tasks_grade.py) | 只显示声明的数值、布尔值和未知状态，标出被排除的另一组 |
| 版本链接 | [`test_archive_consumes_one_plan_and_appends_two_grades_and_reports`](../../../../../tests/test_bench_agent_tasks_run.py) | 试验链接以设计 ID 定位，每一版报告分别指向自己的 Grade |
| CI 版本核验 | [`test_ci_accepts_only_its_complete_clean_pipeline_and_bound_report`](../../../../../tests/test_bench_agent_tasks_run.py) | 拒绝错误提交、阶段、执行、评分、文件摘要及越界 ID |
| CI 负例 | [`test_ci_rejects_a_completed_grade_without_a_valid_pair`](../../../../../tests/test_bench_agent_tasks_run.py) | 篡改一侧封存后，流水线仍可完成，CI 必须因覆盖不足拒绝 |
| 触发与阴性对照 | [`test_ci_requires_the_observed_template_contrast_and_confirmed_zero`](../../../../../tests/test_bench_agent_tasks_run.py) | 观察缺失、模板标记异常和未确认零次均不能放行 |
| 分轮输入 | [`test_turn_materials_and_persistent_edits`](../../../../../tests/test_bench_agent_tasks_run.py) | 2 轮和 6 轮的文件可见性、回读和最终交付独立检查 |

## 材料、隔离与文档

| 行为 | 测试函数与所在文件 | 预期与排除条件 |
| --- | --- | --- |
| 技能激活 | [`test_skill_content_frozen_activation_and_offline_grading`](../../../../../tests/test_bench_agent_tasks_run.py) | 核对暂存技能、激活记录和离线评分 |
| 镜像漂移 | [`test_replay_rejects_changed_image_before_running_probe`](../../../../../tests/test_bench_agent_tasks_run.py) | 预检启动前拒绝变化的镜像 |
| 可选 Docker | [`test_delivery_in_isolated_docker`](../../../../../tests/test_bench_agent_tasks_run.py) | 准备好本地镜像后，验证跨调用状态、试验隔离及资源清理 |
| 命令行示例 | [`test_help_names_each_json_document_and_every_example_parses`](../../../../../tests/test_bench_agent_tasks.py) | 使用真实解析器验证已发布命令的参数 |
| 指南结构 | [`test_agent_task_guides_are_paired_and_reachable`](../../../../../tests/test_bench_agent_tasks.py) | 两种语言的专题与示例一致，本地链接可达 |

Docker 用例的启用方式见[执行环境](environments.md)。完整套件见[版本验收](acceptance.md)。先在干净浅克隆验证[快速入门](quick-start.md)、[上下文开关](experiments.md)、[CI 核验程序](ci.md)和[源码样例](middleware.md)。在含有两份提交的检出里验证[技能实验](skills.md)。除汇总数字外，核查报告链接与失败检查 ID。

## 解读一条观测的身份

下面的片段省略了 `record_version`、`evidence`、`provider`、`seq` 和 `facts`。可解析的[完整样例](../../tasks/system-stable-tool-result/reference/evidence.json)包含这些字段。轮次、重复序号、逻辑调用和尝试序号从 1 开始。重试沿用逻辑调用序号。调用范围可包括主 Agent 或子 Agent，实际的子 Agent 记录带有名称。压缩使用独立的 `event` 身份，日志中间件名称不能替代观察记录的调用方。

```json
{
  "trial": {"execution_id": "00000000000000000000000000000000", "task_id": "system-stable-tool-result", "arm": "fixture", "rep": 1},
  "call": {"run_id": "run-1", "turn": 1, "caller": "lead", "logical_call": 1, "attempt": 1, "placement": "model_physical"}
}
```

---

[版本验收](acceptance.md) · [证据与观察器](evidence.md) · [排错与隐私](operations.md)
