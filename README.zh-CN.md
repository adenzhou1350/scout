# Scout

[English](README.md) · **简体中文**

**为你的编程 Agent 持续寻找值得修复的问题。**

[开始使用](docs/quickstart.md) · [已合入 PR](https://github.com/search?q=is%3Apr+is%3Apublic+author%3Aadenzhou1350+sort%3Aupdated-desc+is%3Amerged&type=pullrequests) · [接上你的 Agent](docs/skill-control.md) · [文档](docs/README.md)

![Scout 调查问题，作者与 Agent 复现和修复，上游社区评审；我们的 113 个 PR 已合入 23 个项目](docs/assets/scout-overview-zh-CN.svg)

选好仓库、模型和预算，Scout 持续查源码、追 Issue、找相关 PR。
接手时，你的编程 Agent 已经知道**哪里可能有问题、别人是否在修、下一步该试什么**，
可以直接继续调查、写复现、改代码。

我们的开源贡献已合入 **vLLM、SGLang、TensorRT-LLM、FlashInfer** 等项目。
**[查看全部已合入 PR →](https://github.com/search?q=is%3Apr+is%3Apublic+author%3Aadenzhou1350+sort%3Aupdated-desc+is%3Amerged&type=pullrequests)**

## Scout 帮你做什么

**持续调查** → **带上下文的线索** → **Agent 复现与修复** → **上游评审**

| 能力 | Scout 怎么做 |
| --- | --- |
| **盯住你关心的仓库** | 按源码范围跟踪代码和 Issue，把值得继续看的疑点找出来。 |
| **先看看别人做过什么** | 一起查相关 PR、已有讨论和之前的结论，让 Agent 接手时有据可查。 |
| **把调查接着做下去** | 通过 Skill 读取原始材料和下一步，继续复现与修复。 |
| **预算和进度留在手里** | 控制调用预算，随时启停；队列、历史调查和经验都保留。 |

### 接入你已有的 Agent

通过 [oss-contributor Skill](docs/skill-control.md) 连接实例后，可以直接说：

> 看看 Scout 最近找到的线索，挑一个值得修的问题，先复现再改。

Scout 负责持续调查，你的编程 Agent 负责实现。HTTP 后端支持 OpenAI 兼容接口，
模型、运行位置和预算都由你选择。

### 跑到哪一步，打开看板就知道

看板把来源材料、模型判断和后续跟进放在同一处。
遇到缺少上下文、运行失败或等待新材料，也能看到停在哪一步。

<details>
<summary>看看运行界面</summary>

![Scout 累计统计的脱敏冻结截图](docs/assets/scout-dashboard.png)

截图中的 4,513 条分析记录包括跟进和失败；33 条 REVIEW 是待验证线索。

</details>

## 开始使用

需要 Python 3.11+。从仓库根目录初始化一个独立队列，再打开本地工作台：

```text
python scout.py --root runs/scout init
python scout.py dashboard --root runs/scout
```

这两步不调用模型。配置模型和扫描范围后，就可以开始持续调查。

**[完整上手步骤 →](docs/quickstart.md)** · [模型与预算](docs/models.md) · [连接已有实例](docs/skill-control.md)

## 文档

- [代码结构](docs/ARCHITECTURE.md)：核心模块与扩展入口。
- [经验库](docs/scout_knowledge_delivery.md)：保存和复用调查经验。
- [操作参考](skill/oss-contributor/references/scout.md)：命令、实例状态与兼容入口。

---

运行服务使用审阅过的源码快照。凭据、队列与日志保留在私有运行目录。

采用 [MIT 许可证](LICENSE)。[vLLM 测试样例](tests/fixtures/pinned-evidence-aliases-20261113.json)保留 [Apache-2.0 许可](LICENSES/Apache-2.0.txt)。
