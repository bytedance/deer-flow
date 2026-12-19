# Python 接口

[总览与目录](../../README.md) · [English](../en/python.md)

在 Python 程序中导入[公共 core 接口](../../core/__init__.py)，可以直接操作普通本地输出目录。需要多版归档和阶段事件时，使用[归档命令](archive.md)。Python 调用方无需依赖 CLI 展示代码。

## 跑通离线流程

[准备环境](quick-start.md)后从 `backend/` 启动 `PYTHONPATH=. uv run --offline python`，执行以下代码。它会创建独立的私有目录，并启动本地 Gateway 工作进程。

```python
from pathlib import Path
from tempfile import mkdtemp

from scripts.benchmark.agent_tasks import core

spec = core.load_experiment(core.resolve_experiment("smoke"))
tasks = spec.load_tasks()
out = Path(mkdtemp(prefix="agent-tasks-"))
events = []

preview = core.plan_experiment(spec, tasks, progress=events.append)
records = core.run_experiment(spec, tasks, out=out, progress=events.append)
run_summary = core.summarize_run(out, records)
grades, grade_summary = core.grade_with_summary(out, progress=events.append)
report = core.build_report(out, progress=events.append)

assert len(records) == len(grades) == 2
assert grade_summary.data()["passed"] == 2
assert report["paired"]["pairs"] == report["paired"]["cost_pairs"] == 1
assert report["experiment"]["execution_id"] != preview.execution_id
print(out / "report.md")
```

预览是可选步骤，只做装配，不调用供应商。`run_experiment` 会生成**自己的计划**并按执行顺序返回 `TrialRecord`。`out` 使用全新或空目录。需要供应商的实验必须显式传 `live=True`。[隐私和成本限制](operations.md)同样适用。

复现[独立实验](tasks.md)时，将 `"smoke"` 换成实验目录路径。保留 `spec.load_tasks()`，让 Plan 和 Run 共用本地任务和脚本。直接调用 `core.load_tasks(spec.tasks)` 会读取内置任务库。

## 选择需要的返回值

| 调用 | 返回值和写入行为 |
| --- | --- |
| `resolve_experiment`、`load_experiment`、`spec.load_tasks()` | 传入内置名称、单个 YAML 或目录，自动加载对应任务库。指定任务库时也可用 `core.load_tasks(ids, tasks_dir=...)` |
| `plan_experiment` | 返回 `ExperimentRecord`。可用 `out=` 保存预览文件。`scripts_dir=` 指定脚本来源，Run 同样支持 |
| `summarize_run(out, records)` | 读取保存的计划，计算执行计数和 token 合计，包含尚未评分的记录 |
| `grade_experiment(out)` | 返回判定并写入 `grades.jsonl`，没有试验时也会写空文件 |
| `grade_with_summary(out)` | 只评分一次，同时返回同样的判定和 `GradeSummary`。没有试验时默认保留原评分。`data()` 返回可转为 JSON 的摘要 |
| `build_report(out)` | 从保存的评分生成字典并写入 `report.json` 和 `report.md` |

每次评分选择一个评分函数即可。两者都接受 `tasks_dir=` 指定审查过的替代评分器，接受 `progress=` 注册回调。更换评分器仍要保持输入相同。仅凭执行状态 `completed` 无法判定通过。

## 监听进度

沿用上文收集的列表，只打印这次可信本地执行的选定字段。

```python
for event in events:
    if event.phase == "trial_finished":
        record = event.record
        assert record is not None
        print(record.task_id, record.arm, record.rep, record.status)
    elif event.phase == "report_verifying":
        print(event.current, event.total)
```

[回调](../../core/progress.py)同步执行，请保持简短。普通回调异常会被忽略，避免展示层故障终止试验。必须执行的断言写在回调外。不要把整份计划或试验记录暴露在作业日志中。

- `planned` 携带本次执行计划。`trial_finished` 在父进程封存证据后携带试验记录。中断时，执行器会先交付已记录的试验，再重新抛出 `KeyboardInterrupt`。
- 评分事件包含阶段、实验名、目录键和计数。报告依次经过 `report_reading`、逐行 `report_verifying`、`report_pairing`、`report_computing`、`report_analyzing` 和 `report_saving`。事件不携带尚未验证的试验文本。Report 在保存阶段之前不写文件。
- 用已保存的[报告](reports.md)和检查结果做决策。回调流是临时的，消费方丢失更新也不会改变证据。

---

[命令行参考](cli.md) · [解读报告](reports.md) · [架构与职责](arch.md)
