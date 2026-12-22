# Daisy

**简体中文** · [English](README.en.md)

Daisy 是一款可自托管的项目工作台，帮助团队把飞书群里的讨论整理成可追溯的任务。接手一项工作时，你可以在同一条时间线上读到最初的要求、后续变更和验证结果。

## 从群里的一句话到任务交接

> 3 月 31 日晚上的几条记录好像算进了 4 月的月报。@Daisy 请核对这些记录应该归在哪个月，并附上测试结果。

在已接入的飞书群里 @ 机器人后，Daisy 会把同一话题中待处理的消息交给团队配置的分派代理。代理可以在「月报」下创建「核对跨月记录」子任务，也可以把新进展补充到已有任务中。

- **核对原话。** 点「查看原文」，确认同事是在报告已查实的错误，还是请你核实一个疑点。即使一条消息涉及多项工作，也能从各自的任务回到完整原文。
- **跟进核查。** 在「任务信息」里看目标和验收条件，在「事件记录」里看谁复现了问题、用的是哪个测试。只记得一句话时，按 `Ctrl+K`（macOS 上用 `⌘K`）搜索消息、发言人或任务。
- **交给下一位同事。** 点「复制提示词」，把提示词粘贴到已连接 Daisy 的 Codex 或 Cursor 会话里。助手会先概述任务，不修改记录，也不发送消息。接手人可以再请助手记录验证结果，团队就能在同一项任务里看到更新。

## 在本机体验一次交接

演示用两个模拟客户端交接一项月报核查任务。只需 **Python 3.11 或更高版本**，无需飞书账号、模型或编程助手。

下载或克隆本仓库，在项目根目录打开两个终端。演示会自动创建 `$HOME/daisy-demo`。如果目录已存在，请把下面两条命令中的路径都换成同一个新路径。

在**终端一**启动本地工作台，保持窗口打开。

```bash
python3 -m acceptance.developer_handoff serve "$HOME/daisy-demo"
```

等终端一显示监听地址后，在**终端二**运行演示。

```bash
python3 -m acceptance.developer_handoff wire "$HOME/daisy-demo"
```

1. 在浏览器打开终端一显示的地址（`http://127.0.0.1:<端口>`），用 `$HOME/daisy-demo/human.token` 文件中的令牌登录只读工作台。
2. 在「任务」中打开 **Monthly report**，找到测试依据 `tests/month-boundary`。再打开子任务 **Check month boundary**，查看另一位同事留下的验证记录 **Month boundary verified**。
3. 体验结束后，在终端一按 `Ctrl+C` 停止演示。演示数据和令牌保留在本机。

## 试用项目知识库

要在同一工作台改一页 Wiki、发布新版，再对照项目采用版和最新发布版的原文与图片，可以运行[虚构图册演示](docs/project-wiki.md#try-a-private-example)。演示使用临时目录，退出即清理。它需要 Git 和 [Wiki 依赖](daisy_wiki/requirements.txt)。

## 在团队中使用

- [部署工作台](docs/guide.md#start-a-service)或[使用容器](docs/guide.md#run-the-core-in-a-container)。Daisy 将任务和消息保存在你管理的 SQLite 数据库中。
- [接入飞书群](docs/guide.md#connect-an-authorized-feishu-chat)并[配置分派代理](docs/guide.md#run-a-dispatcher-on-an-agent-machine)。群消息可以在有人 @ 机器人之前就被记录。向群里[回复消息](docs/guide.md#send-or-reply-from-a-task)需要单独授权。
- [连接编程助手](docs/guide.md#connect-a-developer-agent)。通过模型上下文协议（MCP），每位开发者都能在授权的项目中读取任务、拆分子任务并记录进展。

[完整技术指南（英文）](docs/guide.md) · [MIT 许可证](LICENSE)
