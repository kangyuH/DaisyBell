# Daisy

[简体中文](README.md) · **English**

Daisy is a self-hosted project workspace that turns Feishu conversations into tasks you can trace back to the original messages. When you take over a task, one timeline shows what the team asked for, what changed, and how someone verified the result.

## From a chat message to a handoff

> A few entries from the evening of March 31 might have ended up in April’s report. @Daisy, could you check which month they belong to and share the test results?

When you mention the bot in a connected Feishu chat, Daisy sends the pending messages in that topic to the dispatcher agent your team has configured. The agent can create **Check month boundary** under **Monthly report** or add an update to an existing task.

- **Check the wording.** Select **查看原文** (View original) to check whether your teammate reported a confirmed error or asked you to investigate a possible one. If one message covers several tasks, you can open the full message from each one.
- **Follow the investigation.** Open **任务信息** (Task details) for the goal and acceptance criteria. **事件记录** (Timeline) shows who reproduced the issue and which test they used. If you remember only a phrase, press `Ctrl+K` (`⌘K` on macOS) to search messages, senders, and tasks.
- **Hand off the task.** Select **复制提示词** (Copy prompt) and paste the prompt into a Codex or Cursor session connected to Daisy. It asks the assistant to summarize the task without changing it or sending a message. The next person can then ask their assistant to record the verification result for the team.

## Try a handoff locally

Two simulated clients share a monthly report task. You only need **Python 3.11 or later**. The demo runs without a Feishu account, a model, or a coding assistant.

Download or clone this repository and open two terminals at its root. The demo creates `$HOME/daisy-demo` for you. If it already exists, use a fresh path in both commands.

In **terminal 1**, start the local workbench and leave it running.

```bash
python3 -m acceptance.developer_handoff serve "$HOME/daisy-demo"
```

Once you see the listening address, run the handoff in **terminal 2**.

```bash
python3 -m acceptance.developer_handoff wire "$HOME/daisy-demo"
```

1. Open the address from the first terminal (`http://127.0.0.1:<port>`) in your browser. Sign in to the read-only workbench with the token in `$HOME/daisy-demo/human.token`.
2. Under **任务** (Tasks), open **Monthly report** and find the test reference `tests/month-boundary`. Open its child **Check month boundary** to see the second person’s verification entry, **Month boundary verified**.
3. Press `Ctrl+C` in the first terminal to stop the demo. The data and tokens stay on your machine.

## Try the project Wiki

[Edit a fictional atlas](docs/project-wiki.md#try-a-private-example), publish a new edition and compare text and images in the selected and latest editions. The exercise needs Git and the [Wiki dependencies](daisy_wiki/requirements.txt). It removes the temporary library on exit.

## Set up Daisy for your team

- [Start the workbench](docs/guide.md#start-a-service) or [run it in a container](docs/guide.md#run-the-core-in-a-container). Daisy stores tasks and messages in a SQLite database you manage.
- [Connect a Feishu chat](docs/guide.md#connect-an-authorized-feishu-chat) and [set up a dispatcher](docs/guide.md#run-a-dispatcher-on-an-agent-machine). Daisy can record messages before anyone mentions the bot. [Replying to a chat](docs/guide.md#send-or-reply-from-a-task) requires separate authorization.
- [Connect a coding assistant](docs/guide.md#connect-a-developer-agent). With the Model Context Protocol (MCP), developers can read tasks, create subtasks, and record progress in projects they have access to.

[Technical guide](docs/guide.md) · [MIT license](LICENSE)
