# 配置模型并运行

Scout 可以连接提供 OpenAI 兼容接口的模型服务。采集、队列和预算由 Scout
管理；模型只分析提供给它的材料。下面使用 HTTP 后端。

## 1. 准备环境和配置

使用 Python 3.11+，在运行 Scout 的同一个 Python 环境里安装 HTTP 依赖：

```text
python -m pip install -r requirements.txt
```

在仓库外保存一个私有配置文件，例如 `PRIVATE_MODEL_JSON`：

```json
{
  "endpoint": "https://api.example.invalid/v1/chat/completions",
  "model": "your-model-name",
  "alias": "my-scout-model",
  "api_key": "REPLACE_WITH_YOUR_KEY"
}
```

把示例地址、模型名和密钥换成自己的。`endpoint` 是**完整请求地址**，不是
只到 `/v1` 的 base URL；`alias` 是必填的模型显示标签。无需鉴权的服务
可以省略 `api_key`。配置和密钥不要提交到 Git。

使用 Responses API 时，将地址改为服务的完整 Responses 地址，并添加
`"api_format": "responses"`。默认是 `chat_completions`。仅对明确需要的
本地 HTTP 服务添加 `"allow_http": true`；其他情况使用 HTTPS。

## 2. 选择范围并启动

先查看 [研究模板](../templates/scout-research.json)。附带模板以 vLLM 的
quantization 和 fused-MoE 为例。运行前检查仓库、分支和源码范围；模型配置决定调用哪个模型。

下面的 `PYTHON_PATH` 换成实际 Python 解释器的绝对路径，`PRIVATE_MODEL_JSON`
换成刚保存的配置路径。可用 `python -c "import sys; print(sys.executable)"`
查看当前解释器。含空格的路径加引号。

```text
python scout.py --root runs/scout init
python scout.py --root runs/scout run --python PYTHON_PATH --openai-backend-config PRIVATE_MODEL_JSON --research templates/scout-research.json --hours 0 --max-jobs 12 --token-budget 200000
```

这条命令以前台方式运行。`hours=0` 表示持续运行；示例仍保留每滚动 24 小时
12 次尝试和 200,000 token／预留单位的上限。达到预算后等待额度恢复，
不是无限调用。不要为了持续运行而把预算也改成 0。

需要终端关闭后继续运行时，用已有服务管理器，或通过
[Skill 的 `start`](skill-control.md) 启动已绑定的实例。

## 3. 查看与停止

```text
python scout.py --root runs/scout observations --limit 2
python scout.py dashboard --root runs/scout
python scout.py --root runs/scout stop
```

看板默认只监听本机。`stop` 停止接新任务，并等待在途调用结束；结果中的线索
仍需要复现和验证。日常筛选、查看任务链和恢复实例可交给 [Skill](skill-control.md)。

## 其他后端与兼容

`reasoning_effort`、`thinking_mode` 等可选字段依赖具体服务的支持；不填时保留
服务默认。Responses 协议不接受 `thinking_mode`。完整字段校验在
[`scout_openai_backend.py`](../scripts/scout_openai_backend.py)。

其他后端和全部运行参数可用 `python scout.py run --help` 查看。
HTTP 配置是上面的推荐起点；SDK 和远程后端需要自行准备对应环境。


## GitHub 读取认证

公开仓库可以匿名读取，但部分搜索需要认证，匿名 API 额度也较低。
需要认证时，在启动命令中增加 `--github-auth`，并在运行环境里提供
`GH_TOKEN` 或 `GITHUB_TOKEN`；也可使用已配置的 Git credential helper。
Scout 仅将该凭证用于 GitHub 公开 API 的只读请求，不把它写入研究模板或模型提示词。
