# 解读报告

[总览与目录](../../README.md) · [English](../en/reports.md)

先从归档的 `index.md` 进入目标评分版本对应的 **`reports/<report-id>/report.md`**。自动化读取同目录的 `report.json`。后续重评可能改变索引默认显示的版本。CI 应[按本次报告事件选取版本](ci.md)。

## 从证据开始读

1. 核对实验、提交、批次、模型和声明的唯一变量，查看生效值与装配路径。人读报告可以显示配置中的数字、布尔值和空值，会隐藏字符串与对象。仅有装配差异无法证明目标行为发生。
2. 先看覆盖和排除，再看通过率。检查 `unexpected_rows`，分别查看**两组**丢失试验的原因。两边丢失不均衡可能改变剩余样本的构成。
3. 从逐次试验表进入对应评分和私有试验文件。核实场景是否命中、哪些检查失败，再读选定的观测值和逐题结果。有评分记录的试验仍可能未纳入比较。
4. 查看成本覆盖、缓存位置和 `caveats`。提出改动建议时附上样本量，并在结论旁记录准确的版本标识。

## 核对分母

| `paired` 下的字段 | 含义 |
| --- | --- |
| `planned_pairs` | 计划中所有任务与重复序号的组合 |
| `pairs_with_trials` | **至少一侧**已有试验目录的计划组合数。只有一侧也会计数 |
| `pairs` | 有效配对数，两组通过率共用这个分母 |
| `cost_pairs` | 双方都有指标且未检测到用量缺口的有效配对数 |
| `cost_excluded_pairs` | 通过率纳入、成本比较排除的配对数 |
| `excluded_pairs` | 排除的组合及原因，同时核查 `excluded_trials_by_arm` |
| `concordant` 与 `discordant` | 两组都通过、都失败、仅 A 通过或仅 B 通过 |

`control_pass_rate` 和 `treatment_pass_rate` 是比例。`pass_rate_delta_pp` 为 100 × (B − A)，单位是百分点。没有有效配对时差值为 `null`。显示为 `N/A` 的数值表示未知。CLI 中 token 与时间的差值是基于成本配对的相对变化。

以[三个预算档位](middleware.md)为例，A 组通过 2/3，B 组通过 3/3，差值约为 **+33.3 个百分点**。查看 `discordant.treatment_only`，应指向 `budget-exact`，只有 A 组的 `history` 失败。如果这一对被排除，余下的 2/2 对 2/2 就无法回答恰好装下时的行为是否正确。

## 追溯一个观测值

[系统提示复现实验](middleware.md)两组都收到了成功的工具回执。在 `trial_checks[]` 中找到 `system-stable-tool-result` 第一次重复。两行应都纳入比较。A 组的 `facts` 中 `system-stable.distinct_prompts = 2`，`system-stable` 失败。B 组只有一份不同的系统提示，检查通过。这就把总分差异定位到了具体行为。

[压缩实验](compaction.md)中两组都是满分。比较 `facts["summary-request.template_markers.active_user_requirements"]` 和对应的 `observations`，计数从 0 变为 1。相邻阴性对照为 `no_events_confirmed`，模型仍然发生过调用。

任务作者通过 `report_fields` 选择检查结果 `fields` 下的路径。Grade 冻结选择，Report 给每个键加上检查 ID 前缀。缺失值以及既非数字也非布尔的值显示为空。旧评分可能没有选择字段。选择前请检查键名和值是否包含敏感信息。

在 `backend/` 将 `REPORT` 设为选定版本 **report.json 的绝对路径**，运行下面的脚本，在本地打印分母和逐项结果。

```sh
uv run --offline python - "$REPORT" <<'PY'
import json
import sys
from pathlib import Path

report = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
paired = report["paired"]
print(report["experiment"]["name"], report["archive"]["report"])
for field in ("planned_pairs", "pairs_with_trials", "pairs", "cost_pairs", "pass_rate_delta_pp"):
    print(field, paired[field])
for row in report["trial_checks"]:
    print(row["task_id"], row["rep"], row["arm"], row["included"],
          row["failed_checks"], row["facts"])
PY
```

## 解释成本与覆盖

- `arms.<arm>.cost` 给出平均输入、输出、总 token 和耗时。`lead_turns` 统计主 Agent 的响应。Gateway 用量可能包含子 Agent 和中间件。当前 Gateway 会在父 Run 统计子 Agent 调用次数。中间件及旧版子 Agent 记录可能只增加 token，不增加次数。
- Grade 对照 Run 记录和事件流中的响应用量。Run 缺失、没有用量或低于事件累计值时，只保留可确认的下界并标记 `usage_incomplete`。该对仍可参与质量比较。任一组无指标或发现用量缺口时，整对退出所有成本列。
- 供应商可能遗漏子 Agent 或中间件的用量。HTTP 记录无法揭示所有遗漏。成本覆盖完整只表示**未检测到缺口**。脚本 token 是估算值，不能据此推算实际账单。
- 显式上报零次缓存读取才是实测零。任意主 Agent 响应缺少计数会得到 `cache_read_tokens: null`，该次试验不参与缓存聚合。查看 `cache_measured` 和 `cache_unreported`。读取超过输入量会标记 `invalid_cache_read` 且不计命中率。总 token 覆盖独立计算。旧证据可通过重评区分遗漏和零。
- 先跑的一组可能遇到冷缓存。发生缓存读取时，在 `cache_by_position` 内按相同位置比较。只有一次重复时总是 A 组先跑，第二次会反转顺序。

## 限定结论

逐题 `labels` 包括 `no-lift`、`negative-delta`、`control-saturated`、`treatment-saturated` 和 `flaky`。对照组满分时，这批样本无法再显示通过率提升。总体差值为零时仍需检查逐题变化。

每题有效重复少于三次或差距小于三个百分点时，报告会提醒谨慎解读。超过这些数值也不足以证明显著性。系统不做显著性检验。对确定性回归，仍然可以要求一个配对严格满足特定约束。

---

[判分规则](grading.md) · [归档与重评](archive.md) · [CI 接入](ci.md)
