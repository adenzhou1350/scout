# 用 Skill 操作 Scout

Scout 在后台做初筛，agent 读取少量结果，再接手需要判断和实现的工作。
本页适合已有 Scout 实例；新建实例从 [README](../README.md) 开始。

## 安装与连接

将完整 Skill 导出到 agent 能发现的**新目录**，例如 PowerShell：

```powershell
python scripts/export_contributor_skill.py --dest "$env:USERPROFILE/.codex/skills/oss-contributor"
```

设置过 `CODEX_HOME` 时，改用它下面的 `skills/oss-contributor`。
目标已存在时，先导出到其他目录检查差异，再更新自己的安装。

按 [连接字段说明](../skill/oss-contributor/references/scout.md)准备私有 JSON：
实际解释器、Scout 的 `scripts` 目录、队列目录，以及本地或 SSH 连接。
若由 systemd 管理，还要填写当前 unit 和启动 plan。凭据留在原模型配置中。

以下 `SKILL_DIR` 替换成安装目录：

```text
python SKILL_DIR/scripts/contributor.py scout bind --from PRIVATE_CONNECTION_JSON
python SKILL_DIR/scripts/contributor.py scout status
python SKILL_DIR/scripts/contributor.py scout observations --limit 2
```

`bind` 只保存连接。默认配置位于 `$CODEX_HOME/oss-contributor/scout.json`，
未设置 `CODEX_HOME` 时为 `~/.codex/oss-contributor/scout.json`。
其他实例可用 `scout --profile PRIVATE_PROFILE ...` 选择。

装好后可以直接对 agent 说：“看看 Scout 最近的结果，有没有值得接手的问题。”

## 日常操作

下表命令接在 `python SKILL_DIR/scripts/contributor.py scout` 后面：

| 想做什么 | 命令 |
| --- | --- |
| 查看运行状态 / 保存的配置 | `status` / `config` |
| 最近结果 / 可接手候选 | `observations --limit 2` / `leads --limit 2` |
| 任务详情 / 后续任务与交付记录 | `job SOURCE_ID` / `inspect SOURCE_ID` |
| 搜索 Scout 的经验库 | `knowledge "affected contract"` |
| 启动 / 停止接新任务并等待收尾 | `start` / `stop` |
| 已确认停止后恢复 | `start --resume` |
| 修改下次启动的预算 | `configure --set max-jobs=20 --set token-budget=200000` |

保存配置不会重启服务；`config` 里的值不一定已经应用到当前进程。
`stop` 发出停止请求后，用 `status` 确认收尾完成。网络超时表示结果未知，先查看状态。

## 常见问题

### 前台运行转 Skill 管理

直接用 `scout.py ... run` 启动的前台进程没有 Skill 的启动回执，连接后可能显示
`ACTIVE_UNBOUND`。`bind` 只保存连接，重新绑定不会接管这个进程；仍可用
`observations`、`job` 等只读命令查看结果。

需要交给 Skill 后台管理时，先向原实例发出 `stop`，等待原终端命令退出；再确认
`status` 为 `STOPPED`、`runner_lock` 为 `FREE`。核对连接的 `run_args` 保留原模型、
扫描范围和预算；研究模板和模型配置路径应改为指向原文件的绝对路径，后台工作目录是队列目录。
核对后执行 `start --resume`。如果退出状态仍未知，先继续核对，不要重复启动。

### 已有连接显示 ACTIVE_UNBOUND

**状态是 `ACTIVE_UNBOUND`？** 有活动实例，但当前连接无法确认它的身份。
先核对实际 PID、unit、plan 和代码目录；不要另起一个进程。
确认部署已经变化后，显式更新本地连接：

```text
python SKILL_DIR/scripts/contributor.py scout bind --replace --from VERIFIED_CONNECTION_JSON
```

这不会重启 Scout；若旧连接在验证期间被其他人修改，会拒绝覆盖。

### 两种经验检索有什么区别？

`scout knowledge` 读取选定实例的实际经验库；
`contributor.py knowledge search` 读取 Skill 自带的快照，不需要连接服务。

完整参数见 [控制参考](../skill/oss-contributor/references/scout.md)。
想修改实现，接着看 [代码结构](ARCHITECTURE.md)。
