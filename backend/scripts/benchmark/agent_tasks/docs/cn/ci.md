# CI 接入

[总览与目录](../../README.md) · [English](../en/ci.md)

命令非零退出时停止作业。零退出只说明各阶段已经完成。作业还要根据**本次调用产出的指定报告**决定是否放行。即使报告正常生成，也可能没有一对可比较的结果。

## 运行仓库现有检查

在干净检出中[安装开发依赖](quick-start.md)。从 `backend/` 运行与基准工作流相同的[验收程序](../../../../../tests/support/agent_tasks_ci.py)。

```sh
CI_ARCHIVE=$(mktemp -d)
PYTHONPATH=.:tests uv run --no-sync python -m support.agent_tasks_ci --archive "$CI_ARCHIVE" --expected-head "$(git rev-parse HEAD)"
```

命令打印一份简短的 JSON 摘要，包含提交、报告 ID、配对数、成本覆盖和模板计数。证据保存在私有归档。这个冒烟作业无需付费模型、前端、PostgreSQL 或 Docker。

| 实验 | 该作业要求 |
| --- | --- |
| `smoke` | 恰好一对文件交付，两次试验都通过 |
| `compaction-observation` | 恰好两对，四次试验均通过，压缩证据完整 |
| 两组的 `compaction-single` | 第 3 轮观测到一个事件，摘要调用一次，标记计数 A 组 0、B 组 1 |
| 两组的 `compaction-none` | `no_events_confirmed`，预期与实收记录均为零，摘要调用零次 |

两项实验都要核对完整的任务、组别、重复序号集合，分类均为 `behavior`，没有额外或排除的记录，成本覆盖完整，汇总通过率均为 1，差值为零。即使文件内部一致，未达到预期也会拒绝放行。

### 在自定义作业中验证单次调用

以下例子只复用现有的 `smoke` 策略。请让所在 Shell 步骤在出错时停止。JSON 文件保存在空归档外。在 CI 中，应从可信的作业上下文传入检出的提交 SHA。本地例子在执行前记录该值。

```sh
WORK=$(mktemp -d)
ROOT="$WORK/archive"
EXPECTED_HEAD=$(git rev-parse HEAD)
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks pipeline smoke --batch smoke --archive "$ROOT" --json > "$WORK/result.json"
PYTHONPATH=.:tests uv run --offline python - "$ROOT" "$WORK/result.json" "$EXPECTED_HEAD" <<'PY'
import json
import sys
from pathlib import Path

from support.agent_tasks_ci import verify_pipeline

archive, result, head = sys.argv[1:]
document = json.loads(Path(result).read_text(encoding="utf-8"))
print(json.dumps(verify_pipeline(Path(archive), document, "smoke", head)))
PY
```

`verify_pipeline` 只认识仓库内这两项实验。为其他实验编写策略时，可以沿用它的身份核验和一致性检查，根据实验调整预期任务和差异。

## 给另一项改动设置放行条件

1. **确认代码。** 核对检出 SHA、工作区差异、实验、批次、模型和计划任务。使用实际检出的提交。PR 作业可能测试临时生成的合并提交。
2. **沿用本次返回的事件。** 要求 `validate → plan → run → grade → report` 全部完成并正常退出。核对归档根目录。将计划 ID 与 `run.design`、`run.run` 对齐，依次核对执行事件 ID、独立的 `execution_id`、评分 ID 和报告 ID。按事件核验四个目录的摘要。
3. **读取 `reports/<报告事件 ID>/report.json`。** 核对 `archive.run`、`execution_id`、`evidence_sha256`、`grade`、`grade_sha256`、`report` 和 `batch`。对照事件与报告中的计数。索引和文件时间可能指向稍后产生的版本。
4. **先查覆盖，再查质量。** 验证任务 × 组别 × 重复序号的准确集合，核对计划数、有效数、成本配对数和排除原因。需要比较时，缺少证据或差值为空都应拒绝。汇总通过率要和逐次结果一致。
5. **写清预期差异。** 对[系统提示稳定性](middleware.md)要求两对均有效、A 组两题都只在 `system-stable` 上失败、B 组两题均通过。对于 PR 自带的[实验目录](tasks.md)，将目录路径交给 `pipeline`，用自己的策略检查任务 ID。内置冒烟验收器只接受指定的两项设计。
6. **测试拒绝路径。** 在一次性样例中模拟提交不符、评分过期、缺少试验、标记方向颠倒或汇总矛盾，确认策略非零退出。对外只输出经过审查的计数和标识。

## GitHub 何时运行

[工作流](../../../../../../.github/workflows/backend-benchmark-tests.yml)将 10 分钟的脚本冒烟作业与 20 分钟、使用 PostgreSQL 17 的基准测试作业分开。两者都覆盖满足路径条件的非草稿 PR，以及向 `main` 或 `*-dev` 的推送。路径过滤覆盖基准源码、后端指南、测试基础设施、依赖文件、工作流和五个中间件文件。新增中间件时要查实际过滤规则。其他路径可用 **Run workflow** 手动触发。

排查只在 CI 出现的问题时，对齐工作流中的 Python 和 uv 版本。在 `backend/` 运行 `make test-benchmark` 覆盖更完整的测试。运行 PostgreSQL 用例时先用 `uv sync --locked --group dev --extra postgres` 安装驱动，将 `TEST_POSTGRES_URI` 指向独立测试库。

使用只读仓库权限，禁用检出凭据持久化。候选代码、Python 判据和工具都会在执行机上运行。付费或带凭据的实验要放在独立、可信的作业中。归档、评分行、提示、工具输出、日志、本地路径和原始报告应私下保存。作业摘要只发布精简的验收结果。

---

[归档与重评](archive.md) · [解读报告](reports.md) · [版本验收](acceptance.md)
