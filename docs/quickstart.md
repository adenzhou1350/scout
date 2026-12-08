# 快速开始

需要 **Python 3.11+**；HTTP 后端还需要 `httpx`，
安装和配置见 [模型配置](models.md)。从仓库根目录执行；示例把运行数据放在 Git 已忽略的 `runs/scout` 目录。

## 1. 创建队列

```text
python scout.py --root runs/scout init
python scout.py --root runs/scout status
```

这两条命令不调用模型。已有实例可直接跳到 [Skill 连接步骤](skill-control.md)。

## 2. 配置模型，启动扫描

按 [模型配置](models.md)准备私有配置文件，选择模型、解释器和预算，然后运行：

```text
python scout.py --root runs/scout run --python PYTHON_PATH --openai-backend-config PRIVATE_MODEL_JSON --research templates/scout-research.json --hours 1 --max-jobs 8 --token-budget 100000
```

示例运行 1 小时，每滚动 24 小时最多尝试 8 次模型请求。研究模板选择扫描范围，模型配置选择调用哪个模型。
附带模板以 vLLM 的量化和 fused-MoE 为例。换项目时，除 `repo`、`ref` 和
`source_prefixes`，也要检查 `question`、`issue_required_labels`、`issue_topic`
及 `import_contract_intake`；不适用的可选筛选删除或重配，避免仍按 vLLM 的主题和测试路径找问题。

另开终端查看结果，或打开本地仪表盘：

```text
python scout.py --root runs/scout observations --limit 2
python scout.py dashboard --root runs/scout
```

看板只显示进度，不会启动扫描。刚初始化、还没执行 `run` 时，没有任务和运行信息是正常的。

## 3. 让 agent 接手

把完整 Skill 导出到 agent 能发现的**新目录**：

```text
python scripts/export_contributor_skill.py --dest PATH_TO_SKILLS/oss-contributor
```

[连接已有 Scout](skill-control.md)后，可以直接说：

> 看看 Scout 最近两条结果，选一个值得做的问题，先复现和验证，再决定要不要修。

线索会保留来源、已有分析和未知项。是否成立、怎样修复、是否提交 PR，由后续验证决定。

如果第 2 步的前台进程仍在运行，Skill 可能显示 `ACTIVE_UNBOUND`；这是尚未确认管理身份，
不等于扫描失败。可以继续只读查看结果，先不要再启动一个实例，见 [前台运行转 Skill 管理](skill-control.md#前台运行转-skill-管理)。


返回 [Scout 首页](../README.md)。
