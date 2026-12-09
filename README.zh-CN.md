# Scout

[English](README.md) · **简体中文**

**为你的编程 Agent 持续寻找值得修复的问题。**

[开始使用](docs/quickstart.md) · [已合入 PR](https://github.com/search?q=is%3Apr+is%3Apublic+author%3Aadenzhou1350+sort%3Aupdated-desc+is%3Amerged&type=pullrequests) · [接上你的 Agent](docs/skill-control.md) · [文档](docs/README.md)

![Scout 调查问题，作者与 Agent 复现和修复，上游社区评审；我们的 113 个 PR 已合入 23 个项目](docs/assets/scout-overview-zh-CN.svg)

想给一个项目提 PR，得先翻源码和 Issue，看看问题是否还在、有没有人在修。
Scout 持续做这部分调查，保留相关代码、讨论和下一步建议。
你可以让编程 Agent 从这些材料接着复现和修复。

我们的开源贡献已合入 **vLLM、SGLang、TensorRT-LLM、FlashInfer** 等项目。
**[查看全部已合入 PR →](https://github.com/search?q=is%3Apr+is%3Apublic+author%3Aadenzhou1350+sort%3Aupdated-desc+is%3Amerged&type=pullrequests)**

## 和你已有的 Agent 一起用

先按[上手步骤](docs/quickstart.md)配好仓库和模型，再安装 [oss-contributor Skill](docs/skill-control.md)、连接 Scout 实例。
之后可以直接对 Codex / Claude Code 说：

> 看看 Scout 最近找到的线索，挑一个值得修的问题，先复现再改。

你可以给 Scout 选用费用较低的模型做后台调查，让编程 Agent 接手需要动手的部分。
HTTP 后端支持 OpenAI 兼容接口，可以设置请求和 token 预算，见[模型配置](docs/models.md)。

## 查看调查进度

看板里能看到线索来自哪段代码或讨论、模型为什么认为值得继续查，以及后续跟进到了哪一步。
缺少材料、失败或等待中的任务也会保留。
停止后，队列、历史调查和经验会保留，之后可以继续运行。

<details>
<summary>看看运行界面</summary>

![Scout 看板：分析记录、任务状态和待验证线索](docs/assets/scout-dashboard.png)

截图中的 4,513 条分析记录包括跟进和失败；33 条 REVIEW 是待验证线索。

</details>

## 开始使用

需要 **Python 3.11+**。按[完整上手步骤](docs/quickstart.md)配置模型和扫描范围，启动第一轮调查。

如果想先看看界面，可以从仓库根目录运行：

```text
python scout.py --root runs/scout init
python scout.py dashboard --root runs/scout
```

这两步只初始化队列、打开看板，不会启动扫描或调用模型。

**[完整上手步骤 →](docs/quickstart.md)** · [模型与预算](docs/models.md) · [连接已有实例](docs/skill-control.md)

## 文档

- [代码结构](docs/ARCHITECTURE.md)：核心模块与扩展入口。
- [经验库](docs/scout_knowledge_delivery.md)：保存和复用调查经验。
- [操作参考](skill/oss-contributor/references/scout.md)：命令、实例状态与兼容入口。

---

采用 [MIT 许可证](LICENSE)。[vLLM 测试样例](tests/fixtures/pinned-evidence-aliases-20261113.json)保留 [Apache-2.0 许可](LICENSES/Apache-2.0.txt)。
