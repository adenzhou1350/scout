# Scout

**English** · [简体中文](README.zh-CN.md)

**Continuous discovery for coding agents.**

[Quick start](docs/quickstart.md) · [Merged PRs](https://github.com/search?q=is%3Apr+is%3Apublic+author%3Aadenzhou1350+sort%3Aupdated-desc+is%3Amerged&type=pullrequests) · [Connect your agent](docs/skill-control.md) · [Docs](docs/README.md)

![Scout investigates leads, authors and coding agents verify and fix, and upstream maintainers review. Our open-source work spans 113 merged PRs across 23 projects.](docs/assets/scout-overview.svg)

Choose your repositories, model, and budget. Scout keeps investigating code, issues, and related PRs.
Your coding agent picks up **what might be wrong, who is already working on it, and what to try next**—then continues with reproduction and repair.

Our contributions have been merged into **vLLM, SGLang, TensorRT-LLM, FlashInfer**, and more.
**[Browse all merged PRs →](https://github.com/search?q=is%3Apr+is%3Apublic+author%3Aadenzhou1350+sort%3Aupdated-desc+is%3Amerged&type=pullrequests)**

## What Scout does

**Investigate continuously** → **Hand off leads with context** → **Reproduce and fix with your agent** → **Upstream review**

| Capability | How it works |
| --- | --- |
| **Follow your repositories** | Track selected source paths and issues to find problems worth investigating. |
| **Check existing work** | Read related PRs, discussions, and earlier findings before handing off a lead. |
| **Continue the investigation** | Use the Skill to retrieve source material and next steps, then reproduce and fix. |
| **Keep control** | Set request budgets and stop or resume while retaining queues, history, and lessons. |

### Connect the agent you already use

Connect an instance through the [oss-contributor Skill](docs/skill-control.md), then ask:

> Look through Scout's recent leads, pick a problem worth fixing, and reproduce it before making changes.

Scout investigates; your coding agent implements. The HTTP backend supports OpenAI-compatible APIs.
You choose the model, where it runs, and the budget.

### See where each investigation stands

The dashboard brings sources, model assessments, and follow-ups together.
It also shows when work needs more context, has failed, or is waiting for new material.

<details>
<summary>View the dashboard (Chinese UI)</summary>

![Redacted snapshot of Scout's cumulative dashboard statistics](docs/assets/scout-dashboard.png)

The snapshot contains 4,513 analysis records, including follow-ups and failures; 33 REVIEW records are leads awaiting validation.

</details>

## Get started

Requires Python 3.11+. From the repository root, initialize a separate queue and open the local dashboard:

```text
python scout.py --root runs/scout init
python scout.py dashboard --root runs/scout
```

Neither command calls a model. Configure your model and source scope to start continuous investigation.

**[Full setup guide →](docs/quickstart.md)** · [Models and budgets](docs/models.md) · [Connect an existing instance](docs/skill-control.md)

## Documentation

Detailed guides are currently in Chinese.

- [Architecture](docs/ARCHITECTURE.md): core modules and extension points.
- [Knowledge library](docs/scout_knowledge_delivery.md): save and reuse investigation lessons.
- [Operations reference](skill/oss-contributor/references/scout.md): commands, instance state, and compatibility entry points.

---

Services run from reviewed source snapshots. Credentials, queues, and logs stay in private runtime directories.

Licensed under [MIT](LICENSE). The [vLLM test fixture](tests/fixtures/pinned-evidence-aliases-20261113.json) retains [Apache-2.0](LICENSES/Apache-2.0.txt).
