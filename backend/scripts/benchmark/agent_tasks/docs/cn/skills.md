# 公共技能

[总览与目录](../../README.md) · [English](../en/skills.md)

用 `skill_content` 单独比较一个公共技能的正文，保持元数据、脚本、样例和所有辅助文件不变。技能可用、已激活、读过相关材料、按要求产出结果，是四件需要分别核对的事。

## 在本机验证适配器

[契约测试](../../../../../tests/test_bench_agent_tasks_run.py)在临时 Git 仓库里创建合成技能的两个提交，在文件交付任务中显式请求激活，验证实际安装的版本、激活摘要和离线评分。浅克隆也能运行。[安装依赖](quick-start.md)后在 `backend/` 执行。

```sh
PYTHONPATH=. uv run --offline python -m pytest -q tests/test_bench_agent_tasks_run.py -k skill_content
```

## 选择两个提交

把专项场景放在[独立目录](tasks.md)中。保留模型、任务和重复次数，移除 `arms`、`declared_lever` 和 `subject`。在 `experiment.yaml` 增加以下配置，用本地可读取的完整提交号替换两个示例值，并将 `skill` 填为公共技能名称。

```yaml
intervention:
  type: skill_content
  skill: data-analysis
  target: SKILL.md
  control:
    revision: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
  treatment:
    revision: bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb
```

1. 审查两个完整提交。在 `skills/public/<skill>/` **目录内**只允许 `SKILL.md` 正文变化。文件头元数据和所有其他文件（包括脚本）必须一致。链接、缺失文件、第二个变化路径或正文相同，都会使计划无效。
2. Plan 将完整目录冻结到 `staged/materials/<arm>/skills/public/<skill>/`，记录每个文件的 SHA-256、提交和激活文本摘要。任一组预览前会在两份材料中查找引用的密钥值。
3. 预览和执行将核验过的副本分别安装到独立的空技能目录。两组预览应各自只提供选定技能，装配描述只允许 `effective_policies.skill_catalog_hash` 变化。Run 将实际装配指纹与本组预览对照。
4. Grade 核验已冻结的文件内容以及记录到的激活事件。不一致时排除该次试验。假设如果要求必须激活或按特定顺序读取，需要加相应检查。仅证明技能可用无法证明实际使用。

将目录路径传给 Plan 和 Pipeline。需要强制验证激活时，应检查试验日志中的 `middleware:skill_activation`，核对技能名、公共类别和预期摘要。脚本只能验证预设路径，模型是否主动调用工具要用另一次真实模型实验验证。需要 Shell 时选择 [Docker 环境](environments.md)。

---

[执行环境](environments.md) · [证据与观察器](evidence.md) · [判分规则](grading.md)
