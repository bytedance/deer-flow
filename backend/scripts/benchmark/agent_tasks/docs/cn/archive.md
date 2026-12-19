# 归档与重评

[总览与目录](../../README.md) · [English](../en/archive.md)

用归档审查即将执行的设计，保留执行证据，用多版判据评估同一批试验。一个设计只能执行一次，一次执行可以多次评分，每版评分可以生成多份报告。

使用[独立实验目录](tasks.md)时，Plan 和 Run 都传同一个目录。把归档放在目录外。执行冻结计划需要原始材料和一致的运行器。执行完成后，仅保留归档即可重评和生成报告。

## 冻结一份设计

[准备环境](quick-start.md)后在 `backend/` 运行，在检出目录外创建私有目录。重定向文件放在归档旁边。Shell 会在命令运行前先创建文件，而新归档必须从空目录开始。同一时间只允许一个写入方。

```sh
WORK=$(mktemp -d)
ARCHIVE="$WORK/archive"
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks plan smoke --batch pilot --archive "$ARCHIVE" --json > "$WORK/plan.json"
DESIGN_ID=$(uv run --offline python -c 'import json,sys; print(json.load(sys.stdin)["events"][-1]["design"])' < "$WORK/plan.json")
printf '%s\n' "$ARCHIVE/designs/$DESIGN_ID/experiment.json"
```

继续之前先打开打印出的文件。核对解析后的输入、模型、任务与分组顺序、预算、装配、代码版本和证据要求。这里保存了一份 `pilot` 设计。普通预览有独立的执行 ID，不会保存这个目录。

### 执行并发布第一次评分

留在同一个 Shell。以下命令消费已保存的设计，不会重新生成一份计划。最后一行明确指定了评分版本。

```sh
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks run smoke --from-plan "$ARCHIVE/designs/$DESIGN_ID"
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks grade "$ARCHIVE/runs/$DESIGN_ID" --archive "$ARCHIVE" --json > "$WORK/grade.json"
GRADE_ID=$(uv run --offline python -c 'import json,sys; print(json.load(sys.stdin)["events"][-1]["grade"])' < "$WORK/grade.json")
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks report "$ARCHIVE/runs/$DESIGN_ID" --archive "$ARCHIVE" --grade-id "$GRADE_ID"
```

预期一对有效结果，两组均通过。归档命令带 `--json` 时返回单个文档 `{"archive": ROOT, "events": [...]}`。普通输出将各阶段是否完成、样本覆盖和任务成绩分开展示。

## 定位确切文件

```text
archive/
  designs/<design-id>/experiment.json
  runs/<design-id>/trials/<task>/<arm>/<rep>/
  grades/<grade-id>/grades.jsonl
  reports/<report-id>/report.json
  reports/<report-id>/report.md
  events/<event-id>/
  analysis/
  conclusions/
  index.json
  index.md
```

- `designs/` 保存计划、分组预览和冻结的输入。`runs/` 保存执行副本和试验证据。两个目录使用同一个**设计 ID**。`experiment.json` 内的**执行 ID** 绑定执行证据。Run 阶段另有独立的事件 ID。
- **评分 ID** 选定一组判据和结果。替换的评分器会随该版保存。**报告 ID** 指向某版评分生成的一份报告。沿链接核对 `archive.run`、`grade`、`execution_id`、`evidence_sha256` 和 `grade_sha256`。
- `events/` 记录替换了私有路径的命令、UTC 时间、状态、退出码和输出摘要。跳过的阶段有原因，无进程退出码。索引为每次执行选取最近成功的报告，并保留之前的事件引用。
- 补充分析放在 `analysis/`，人工结论放在 `conclusions/`。只想阅读时直接打开已保存的文件。归档 Grade 和 Report 每次都会追加版本，使用 `--verbose` 和 `--markdown` 也一样。普通评分和报告命令会拒绝处理归档内的 Run。

## 复用同一批证据重评

继续在同一个 Shell 操作。`--tasks` 指向的目录下**每道题各有一个子目录**。只使用已审查的材料和 Python 代码。先用完全相同的副本核对能否得到原结果。

```sh
REVIEW=$(mktemp -d)
cp -R scripts/benchmark/agent_tasks/tasks/deliver-csv-summary "$REVIEW/"
RUN="$ARCHIVE/runs/$DESIGN_ID"
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks grade "$RUN" --tasks "$REVIEW" --archive "$ARCHIVE" --json > "$WORK/regrade.json"
NEW_GRADE_ID=$(uv run --offline python -c 'import json,sys; print(json.load(sys.stdin)["events"][-1]["grade"])' < "$WORK/regrade.json")
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks report "$RUN" --archive "$ARCHIVE" --grade-id "$NEW_GRADE_ID" --json > "$WORK/reported.json"
uv run --offline python - "$WORK" <<'PY'
import json
import sys
from pathlib import Path
work = Path(sys.argv[1])
old, new, report = [json.loads((work / name).read_text())["events"][-1]
                    for name in ("grade.json", "regrade.json", "reported.json")]
assert old["grade"] != new["grade"] == report["grade"]
assert old["evidence_sha256"] == new["evidence_sha256"] == report["evidence_sha256"]
assert old["execution_id"] == new["execution_id"] == report["execution_id"]
print(work / "archive" / "reports" / report["id"] / "report.md")
PY
```

断言检查评分 ID 已变化，同时执行和证据保持不变。打开两份报告，应看到同一对结果都通过。每份报告都指明了它所使用的评分版本。

### 验证改判据能改变结果

仅在本次练习中，故意把**临时副本**里的预期总额改错。Agent 交付了 1,400，新判据要求 1,401。保留执行目录原样。

```sh
uv run --offline python - "$REVIEW/deliver-csv-summary/hidden/expected.json" <<'PY'
import json
import sys
from pathlib import Path

path = Path(sys.argv[1])
data = json.loads(path.read_text(encoding="utf-8"))
assert data["grand_total"] == 1400
data["grand_total"] = 1401
path.write_text(json.dumps(data), encoding="utf-8")
PY
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks grade "$RUN" --tasks "$REVIEW" --archive "$ARCHIVE" --json > "$WORK/changed.json"
CHANGED_ID=$(uv run --offline python -c 'import json,sys; print(json.load(sys.stdin)["events"][-1]["grade"])' < "$WORK/changed.json")
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks report "$RUN" --archive "$ARCHIVE" --grade-id "$CHANGED_ID"
```

此时两组应该都只失败 `totals`，这一对仍纳入统计。在新评分中查找 `grader_changed`。旧报告仍显示两组通过。练习后弃用这份演示判据。

实际修正时，用正反样例复核修改后的判据。修改提示、上传材料、轮次安排或预算会改变输入。Grade 可能标记 `task_changed`，无法将其应用于旧证据。输入变化后请重新设计实验。

## 恢复未完成的批次

- 只要记录了试验，就可以为同一 Run 路径追加评分，再明确指定这一版出报告。保留有意使用的 `--tasks` 覆盖。完全没有记录时从新计划开始。
- 已消费的设计不能续跑。要补跑缺失试验，或发生[漂移](operations.md)后，需要重新冻结设计。已经启动但没有留下记录的试验不会计入 `not_started`。
- 归档索引损坏时，先从可信副本恢复再追加。目录名恰好是 `runs/ID` 不足以证明属于归档。由归档冻结的证据在索引丢失后仍受保护。
- 输出管道提前关闭时，后续消息可能不可见。重试前先检查阶段事件和退出状态。摘要有助于发现意外变化，有权限整体替换归档的人也能替换所有摘要。

---

[解读报告](reports.md) · [命令行参考](cli.md) · [排错与隐私](operations.md)
