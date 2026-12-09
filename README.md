# Scout

**English** · [简体中文](README.zh-CN.md)

**Continuous discovery for coding agents.**

[Quick start](docs/quickstart.md) · [Merged PRs](https://github.com/search?q=is%3Apr+is%3Apublic+author%3Aadenzhou1350+sort%3Aupdated-desc+is%3Amerged&type=pullrequests) · [Connect your agent](docs/skill-control.md) · [Docs](docs/README.md)

![Scout investigates leads, authors and coding agents verify and fix, and upstream maintainers review. Our open-source work spans 113 merged PRs across 23 projects.](docs/assets/scout-overview.svg)

Before sending a PR, you need to find out whether a problem still exists and whether someone is already working on it.
Scout investigates the code, issues, and related PRs in the repositories you choose. It saves the relevant sources and suggested next steps,
giving your coding agent a starting point for reproduction and repair.

Our contributions have been merged into **vLLM, SGLang, TensorRT-LLM, FlashInfer**, and more.
**[Browse all merged PRs →](https://github.com/search?q=is%3Apr+is%3Apublic+author%3Aadenzhou1350+sort%3Aupdated-desc+is%3Amerged&type=pullrequests)**

## Use it with your coding agent

Follow the [setup guide](docs/quickstart.md) to choose your repositories and model, then install the [oss-contributor Skill](docs/skill-control.md) and connect your Scout instance.
You can then ask Codex or Claude Code:

> Look through Scout's recent leads, pick a problem worth fixing, and reproduce it before making changes.

You can use a less expensive model for Scout's background investigations and let your coding agent take on the implementation.
The HTTP backend supports OpenAI-compatible APIs, with request and token budgets you can configure. See [model setup](docs/models.md).

## Follow the investigations

The dashboard shows the code or discussion behind each lead, why the model thinks it needs investigation, and what happened next.
Work that needs more context, has failed, or is waiting for new material stays visible too.
You can stop and resume while keeping the queue, investigation history, and saved lessons.

<details>
<summary>View the dashboard (Chinese UI)</summary>

![Scout dashboard showing analysis records, task states, and leads awaiting validation](docs/assets/scout-dashboard.png)

The snapshot contains 4,513 analysis records, including follow-ups and failures; 33 REVIEW records are leads awaiting validation.

</details>

## Get started

Requires **Python 3.11+**. Follow the [setup guide](docs/quickstart.md) to configure your model, select the source scope, and start an investigation.

To look at the interface first, run these commands from the repository root:

```text
python scout.py --root runs/scout init
python scout.py dashboard --root runs/scout
```

These commands only initialize a queue and open the dashboard. They do not start a scan or call a model.

**[Full setup guide →](docs/quickstart.md)** · [Models and budgets](docs/models.md) · [Connect an existing instance](docs/skill-control.md)

## Documentation

Detailed guides are currently in Chinese.

- [Architecture](docs/ARCHITECTURE.md): core modules and extension points.
- [Knowledge library](docs/scout_knowledge_delivery.md): save and reuse investigation lessons.
- [Operations reference](skill/oss-contributor/references/scout.md): commands, instance state, and compatibility entry points.

---

Licensed under [MIT](LICENSE). The [vLLM test fixture](tests/fixtures/pinned-evidence-aliases-20261113.json) retains [Apache-2.0](LICENSES/Apache-2.0.txt).
