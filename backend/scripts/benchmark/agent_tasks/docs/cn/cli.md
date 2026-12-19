# 命令行参考

[总览与目录](../../README.md) · [English](../en/cli.md)

完成[准备](quick-start.md)后在 `backend/` 运行。`EXP` 可以是内置实验名、复用内置任务的 YAML 文件或[自带任务的目录](tasks.md)。原生证据使用普通模块。需要测试观察器的脚本样例在计划和执行时使用 `PYTHONPATH=.:tests` 和 `-m support.agent_tasks_offline`。

```sh
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks --help
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks report --help
```

## 选择输出形式

| 命令 | 普通目录 | 版本归档 |
| --- | --- | --- |
| `validate-tasks [ID ...]` | 自检指定内置任务，省略 ID 时检查全部五题 | `pipeline` 自检选中的任务 |
| `validate-tasks --experiment EXP` | 按实验选择自检，支持本地任务及正反例。不能同时指定任务 ID | Plan 还检查脚本并装配两组 |
| `plan EXP` | 预览。可用 `--out DIR` 保存计划文件 | `--archive ROOT --batch BATCH` 冻结设计 |
| `run EXP` | `--out DIR` 新建计划并执行 | `--from-plan ROOT/designs/ID` 一次性消费该设计 |
| `grade DIR` | 写入或替换 `DIR/grades.jsonl` | DIR 传 `ROOT/runs/ID`，用 `--archive ROOT` 追加评分 |
| `report DIR` | 写入 `DIR/report.json` 和 `DIR/report.md` | 传 `ROOT/runs/ID` 和 `--archive ROOT --grade-id G` 追加报告 |
| `pipeline EXP` | 需要归档 | `--archive ROOT --batch BATCH` 运行全部五个阶段 |

`BATCH` 可选 `smoke`、`pilot` 或 `formal`。可能请求供应商的运行需要在 `run` 或 `pipeline` 指定 `--live`。测试入口拒绝真实模型执行。使用凭据前先读[排错与隐私](operations.md)。

### 分别运行普通命令

```sh
OUT=$(mktemp -d)
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks validate-tasks
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks plan smoke
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks run smoke --out "$OUT/smoke"
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks grade "$OUT/smoke"
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks report "$OUT/smoke"
```

`plan --out` 和 `run --out` 各自使用全新或空目录。普通预览保存的目录不能传给 `--from-plan`。要审阅并执行指定计划，请用[版本归档](archive.md)。只读已发布报告时直接打开文件，以免写出新版本。

## 解读进度和摘要

进度发往 stderr，结果发往 stdout。交互终端原地刷新，日志和 `TERM=dumb` 使用普通文本行。短暂阶段可能在两次采样之间结束。机器输出会关闭进度，诊断仍可能出现在 stderr。

- **Plan** 每题每组各预览一次装配，不执行试验。摘要展示生效设置、改动文件、不同的装配路径、组间指纹、环境和实际模型模式。`inherited` 表示未覆盖。除布尔值和空值外，非数值设置会隐藏。允许装配相同的源码实验可能显示相同指纹。
- **Run** 还会计入重复次数。一道题重复两次，需要两次装配、四次试验。界面采样 `progress.json`，展示阶段、轮次和最近最多四次试验。记录两次后估算剩余时间，不含计划耗时。已记录的中断和错误都计入进度。最终指纹一栏核对每次试验是否与**本组预览**一致。完成执行表示采集到了证据，是否通过由 Grade 决定。
- **Grade** 统计发现的试验目录，包括封存损坏的目录。分别核对缺失和多出的目录。即使 `Found` 等于 `Planned` 也可能缺题。封存校验通过仍可能缺少判分证据。两组都失败的检查项本身无法确定失败原因。
- **Report** 有计划时会对照封存文件逐行校验。查看覆盖、观测、仅一组通过的配对和注意事项。简版每个方向最多展示三个例子。`--verbose` 增加逐题比较、排除项、拒绝的记录、清单缺口和未分类错误对结论的影响。

## 选择机器输出

| 模式 | stdout 上的文档 |
| --- | --- |
| 普通 `plan --json` | 完整实验记录 |
| 普通 `run --json` | 执行摘要，包含计数和问题 |
| 普通 `grade --json` | 评分摘要，单次判定保存在 `grades.jsonl` |
| 普通 `report --json` | 完整的 `report.json` |
| 包括 `pipeline` 在内的归档命令带 `--json` | 一个含 `archive` 和有序 `events` 的对象 |
| `report --markdown` | 本次写出的 Markdown 文档，归档也适用 |

`grade` 可选 `--json` 或 `--verbose`。`report` 可在 `--json`、`--markdown` 和 `--verbose` 中选一个。Grade 的 `--tasks DIR` 指定审查过的替代任务库。

- Run 提供 `planned`、`started`、`recorded`、`not_started`、`interrupted`、`overall`、`arms`、`fingerprints` 和 `issues`。将 `usage_complete` 与 `total_tokens` 一起读。文本中的 `>=` 表示下界，`N/A` 表示数据不可用。原始合计覆盖所有已记录试验。
- Grade 提供 `experiment`、`out`、`grades_file`、`has_plan`、`planned`、`found`、`missing`、`unplanned`、`verified`、`unverified`、`passed`、`failed`、`unscored`、`arms`、`checks_passed` 和 `checks_run`。还要检查 `grader_source`（`staged`、`override` 或 `library`）、`tasks_dir`、`grader_changed`、`task_changed`、`task_changed_during_grading`、`issues` 和 `stray_directories`。
- 缺少计划时，实验标识和计划、缺失、计划外、已核验的计数都为空，Grade 无法核验该次执行。人读版 Run 和 Grade 最多展示五个问题。用 `grade --verbose` 查看全部标记、检查 ID、类型、回执和评分器摘要。检查详情和异常消息保留在私有评分文件中。

## 根据退出码处理

| 退出码 | 含义和处理 |
| --- | --- |
| `0` | 命令完成。仍可能只运行了一部分、全部无法评分或有效配对为零。应用 [CI 检查](ci.md) |
| `1` | 自检失败、执行或读写故障，或全部试验都是 Harness 错误。检查阶段事件和日志 |
| `2` | 参数错误、输入被拒，或计划和评分行格式无效。先修正输入 |
| `130` | 执行中断。检查已保存记录和阶段状态 |

执行目录不存在、没有试验或评分器目录无效时，原评分保持不变。普通 Grade 在最后原子替换文件。Report 在保存前拒绝畸形输入。写入时中断可能导致两份文件不同步，可重新运行普通 Report 或针对同一归档评分追加报告。如果只在打印摘要时中断，先查看已保存文件。

---

[归档与重评](archive.md) · [Python 接口](python.md) · [排错与隐私](operations.md)
