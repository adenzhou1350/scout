# 经验库

经验卡保存可复用的判断：什么条件下值得检查、已有证据支持什么、什么情况下
不能套用。检索结果供调查参考，不能代替当前问题的复现。

## 两个入口

- `contributor.py scout knowledge "query"`：读取已连接 Scout 实例的经验库。
- `contributor.py knowledge search "query"`：读取 Skill 自带的离线快照。

Skill 的安装和连接见 [操作指南](skill-control.md)。修改其中一份库，不会自动更新另一份。

## 在源码目录里检查

默认经验卡位于 [`knowledge/lessons/`](../knowledge/lessons/)。这些命令仅访问本地文件：

```text
python scripts/knowledge_notes.py search "routing weight" --limit 3
python scripts/knowledge_notes.py check
```

搜索按文本相关性排序。找到的卡是否适用，需要结合实际源码、调用条件和证据判断。

## 添加或修订

从一张已有卡的结构开始，填写 `id`、`title`、`applies_when`、`lesson`、
`avoid_when`、`evidence` 和 `status`。证据使用公开链接，说明它支持的具体结论。
状态区分假设、已验证结论和反例；不要把局部验证写成普遍保证。

```text
python scripts/knowledge_notes.py add --file lesson.json
python scripts/knowledge_notes.py add --file lesson.json --replace
python scripts/knowledge_notes.py check
```

`--replace` 用于更新已有的同名卡，执行前应审阅变化。另一个目录可用
`--directory PATH` 指定，该参数放在 `search`、`add` 或 `check` 前面。

不要把机器地址、私有日志、个人路径、凭据或未公开讨论放进卡片。将具体运行记录
留在运行目录，只提炼可公开复用的经验。

## 更新运行中的实例

修改仓库不等于更新正在运行的服务。先确认实例实际加载的代码和经验库位置，
再通过该实例的部署方式更新；不要用新建空队列替换已有调查记录。

返回 [文档索引](README.md)。
