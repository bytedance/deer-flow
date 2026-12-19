# 公共技能

[总览与目录](../../README.md) · [English](../en/skills.md)

用 `skill_content` 单独比较一个公共技能的正文，保持元数据、脚本、样例和所有辅助文件不变。技能可用、已激活、读过相关材料、按要求产出结果，是四件需要分别核对的事。

## 复现数据字典样例

[准备环境](quick-start.md)后进入 `backend/`。[指导语实验](../../experiments/data-dictionary-guidance.yaml)使用 [#9194](https://github.com/bytedance/deer-flow/pull/9194) 前后的两个提交。先确认本地有这两个对象。

```sh
git cat-file -e '56c5587d97642e2adecab7acf131454703cdf5c1^{commit}'
git cat-file -e '460ff9870b84d72bc22dcb0e7c239617b27a6444^{commit}'
```

浅克隆缺少对象时，在准备阶段从可信上游补齐相应历史。Plan 直接读取本地 Git 对象，不联网获取、不切换分支，也不回退到工作区文件。[Docker SQL 样例](environments.md)也需要这两个提交。

```sh
ARCHIVE=$(mktemp -d)
PYTHONPATH=. uv run --offline python -m scripts.benchmark.agent_tasks pipeline data-dictionary-guidance --batch smoke --archive "$ARCHIVE"
```

打开 `$ARCHIVE/index.md`。应有 **2 对有效结果**，两组各通过两次。[任务](../../tasks/revenue-definition/task.yaml)显式调用 `/data-analysis`。两组[脚本](../../scripted/revenue-definition.yaml)使用相同的合成订单和业务字典。

| 要回答的问题 | 在哪里核查 |
| --- | --- |
| 提供的是预期版本吗 | 查看 `experiment.json` 中的提交和文件摘要，以及各组装配中的技能目录 |
| 触发激活了吗 | 在 `events.jsonl` 中把 `middleware:skill_activation` 与名称、类别和激活文本摘要对应起来 |
| 成功读到相关材料了吗 | 按路径和工具调用 ID 匹配字典读取及其成功回执，确认回执在**首次写入 SQL 之前** |
| 交付符合任务要求吗 | 确认交付 `revenue.json` 和 `answer.sql`。核对两笔净收入 192 元、144 元，合计 336 元，并检查查询模板 |

最后一行对应[任务判据](../../tasks/revenue-definition/probe.py)。冒烟验收时另行核对激活和顺序。文件工具样例无 Shell 权限，不实际执行 SQL。工具选择由脚本固定。通过说明这条路径和判据在脚本下可用。要研究模型如何自主决策，还需真实模型实验。

## 更换技能版本

可以在样例的实验定义中替换如下干预配置。共用模型、任务和重复次数，省略 `subject`、`declared_lever` 和分组配置覆盖。

```yaml
intervention:
  type: skill_content
  skill: data-analysis
  target: SKILL.md
  control:
    revision: 56c5587d97642e2adecab7acf131454703cdf5c1
  treatment:
    revision: 460ff9870b84d72bc22dcb0e7c239617b27a6444
```

1. 审查两个完整提交。在 `skills/public/<skill>/` **目录内**只允许 `SKILL.md` 正文变化。文件头元数据和所有其他文件（包括脚本）必须一致。链接、缺失文件、第二个变化路径或正文相同，都会使计划无效。
2. Plan 将完整目录冻结到 `staged/materials/<arm>/skills/public/<skill>/`，记录每个文件的 SHA-256、提交和激活文本摘要。任一组预览前会在两份材料中查找引用的密钥值。
3. 预览和执行将核验过的副本分别安装到独立的空技能目录。两组预览应各自只提供选定技能，装配描述只允许 `effective_policies.skill_catalog_hash` 变化。Run 将实际装配指纹与本组预览对照。
4. Grade 核验已冻结的文件内容以及记录到的激活事件。不一致时排除该次试验。假设如果要求必须激活或按特定顺序读取，需要加相应检查。仅证明技能可用无法证明实际使用。

要实际运行 SQL，按[执行环境](environments.md)一起选择 Docker 任务和共享环境。同一实验内保持资源限制一致。

---

[执行环境](environments.md) · [证据与观察器](evidence.md) · [判分规则](grading.md)
