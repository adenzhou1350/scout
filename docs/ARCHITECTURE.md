# 代码结构

Scout 持续调查公开源码和讨论，将结果保存在本地队列里。编程 Agent
通过 Skill 读取线索，再进行复现、修复和贡献。

```mermaid
flowchart LR
    Sources[GitHub 源码与讨论] --> Scout[调查与队列]
    Scout --> Model[模型后端]
    Model --> Scout
    Scout --> Dashboard[本地看板]
    Agent[编程 Agent] --> Skill[Skill 客户端]
    Skill --> Bridge[本地或 SSH 桥]
    Bridge --> Scout
    Agent --> Fix[复现与修复]
```

## 从哪里读

| 职责 | 入口 |
| --- | --- |
| 统一命令行 | [`scout.py`](../scout.py) |
| 队列、预算与模型调用 | [`kimi_scout.py`](../scripts/kimi_scout.py) |
| 源码采集与后续调查 | [`kimi_scout_research.py`](../scripts/kimi_scout_research.py) |
| OpenAI 兼容 HTTP 接口 | [`scout_openai_backend.py`](../scripts/scout_openai_backend.py) |
| 看板 | [`kimi_scout_dashboard.py`](../scripts/kimi_scout_dashboard.py) |
| Skill 客户端与实例操作 | [`scout_client.py`](../skill/oss-contributor/scripts/scout_client.py) / [`scout_bridge.py`](../skill/oss-contributor/scripts/scout_bridge.py) |
| 导出 Skill | [`export_contributor_skill.py`](../scripts/export_contributor_skill.py) |

内部模块保留兼容名称；日常使用从 `scout.py` 进入。Skill 连接指定的实例，
不会另建调度器。状态查询、停止请求和启动操作的语义见 [控制参考](../skill/oss-contributor/references/scout.md)。

## 源码与运行数据分开

- 源码目录：程序、模板、默认经验卡和测试。
- 运行目录：队列、来源缓存、当前状态与模型结果。
- 私有配置：模型凭据、连接信息，以及可选的服务启动计划。

模型只分析传入的材料。执行测试、访问机器和提交 PR 由后续的 Agent
在任务授权范围内完成。

## 修改后验证

```text
python -m pip install -r requirements.txt
python -B -m unittest discover -s tests
```

使用临时运行目录和离线测试，不操作正在运行的实例。更新已部署版本时，
先停止接收新任务并等待收尾，备份队列，再切换源码和检查实际加载的版本。

返回 [文档索引](README.md)。
