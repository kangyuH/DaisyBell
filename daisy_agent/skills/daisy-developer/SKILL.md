---
name: daisy-developer
description: 在 Codex 或 Cursor 中办理、恢复和交接 Daisy 开发任务，读取目标与证据、记录进展、拆建子任务和发送有任务归属的飞书消息。
metadata:
  version: "1.2.0"
---

# 办理 Daisy 开发任务

用项目配置中的 Daisy MCP，以开发者身份操作。每次调用带 `project`。一段宿主对话可以办理多个任务，同一任务也可以在另一台机器上接手。会话来源只标识办理记录，项目授权由服务端验证。

## 开工或恢复

- 用户给出任务 URI、项目和任务 ID 时，直接用 `task_detail(project, task_id)` 读取当前目标、验收条件、父子关系、版本、事件和依据。任务 URI 指定的项目应与操作者选定的项目一致。
- 只有标题或线索时，用 `search_tasks(project, query)`；恢复当前聊天时用 `search_tasks(project, source_agent, session_id)`。使用宿主报告的原生会话 ID，Codex 使用 `codex`，Cursor 使用 `cursor`。分页用返回的游标。核对标题、父路径和状态再打开详情。多个匹配时展示候选，请用户选定。当前聊天没有关联且没有任务线索时，继续用户原本的工作。
- 项目启动钩子可能已提供详情摘要。用户在本轮明确指定的任务优先。MCP 延迟就绪时，在第一次办理操作重做上述读取。无法读取时保留待办意图，告知具体缺少的连接或授权。
- 用户已指明办理目标后，用 `attach_task_source` 带上 `project`、`task_id`、`source_agent`、原生 `session_id` 和 `request_key`。仅供浏览时保持只读。获得 `daisy_session_id` 后可以用它标识后续写入的来源。宿主未提供原生 ID 时，仍可查任务；需要登记时获取真实的宿主会话 ID。任务详情中的其他办理来源用于交接，当前操作者只登记自己的来源。

## 写入和交接

- 用 `append_task_event` 记录已经发生的进展、阻塞或交接。携带 `project`、`task_id`、`kind`、`body`、办理来源、`request_key`。关联依据可传 `evidence: [{kind, ref, label}]`，其中 `label` 可省略。改变状态时一并传 `status` 和刚读到的 `expected_version`。
- 用 `create_subtask` 在选定父任务下拆出可独立验收的工作，携带 `project`、`parent_id`、`title`、`goal`、字符串 `acceptance`、办理来源及 `request_key`。若拆分依赖当前父任务状态，一并传 `expected_parent_version`。用返回的子任务 URI 交接。
- 写请求的来源字段平铺传入 `source_agent` 加 `session_id`，或使用已返回的 `daisy_session_id`。为每个逻辑写入选一个稳定、唯一的请求键。响应丢失时用原键和完全相同的参数重试。键内容冲突时查明原操作；版本冲突时重读详情，重新判断是否仍需改动，为改变过的操作生成新键。拿到回执后报告事件 ID、任务 URI 或新版本，可用 `task_detail` 核实。开发任务写入只作用于 Daisy 账本。

## 回复任务中的飞书消息

1. 在 `task_detail` 的 `events[].messages[]` 找到用户要回复的原话，按正文、发送人和时间确认。使用该消息的整数 `seq`。不要用事件序号、数组位置、会话 ID 或手抄的飞书 ID。多条消息都符合时先澄清，不默认回复最后一条。
2. 通过 `send_message` 传当前 `project`、`task_id`、数字 `reply_to` 和 `text`。示例中的 42 代表选中的消息序号。
   ```json
   {"project":"sample","task_id":"T-1","reply_to":42,"text":"报告已整理好。","dry_run":true}
   ```
3. Daisy 使用原消息的群和机器人，自动选择普通引用或话题内回复。正文默认 @ 原消息的用户发送者，跳过机器人及无法识别的身份，不沿用原文的 @ 列表。**仅当用户明确要求额外通知某人**时加 `notify`，例如 `["小林"]`。使用群内准确显示名，重复的人只通知一次。重名或找不到时停下核对。不要传群、机器人、线程开关或 Open ID，也不要把 @ 写进富文本参数。
4. 用 `dry_run: true` 核对 `source_seq`、群、机器人、回复方式、`mentions` 和正文。指定额外通知时，预览和发送都会只读查询该群成员。用户授权相应的群、身份与内容后，用相同的输入去掉 `dry_run` 发送。预览结果中的飞书参数无需回填。按序号回复时 Daisy 自动生成去重键，重试保持输入一致。
5. 正文可用 `markdown: true` 和 `attachment_keys`。单独发送文件、图片、语音或视频时，沿用同一数字 `reply_to`，用 `msg_type` 和 `media` 替代 `text`。单独媒体不带 @，额外通知放在正文。媒体可用资源 `key`、公网 `url` 或 `filename` 加 `data_base64`，视频还需 `video_cover`。

## 回执和异常

- 成功后报告飞书 `message_id`，可在 `task_detail.outbound_messages` 核实归属。响应丢失时使用原参数查询同一回执。
- 遇到 `platform_error`，读取 `error.details` 中的 `stage`、`reason`、`action` 及可能的 `platform_code`、`log_id`。区分消息无效、群成员关系、权限和超时。消息无效时重读任务，按原话确认序号。权限或绑定问题应报告并停止。
- `unknown` 表示可能已送达，先核对飞书记录，禁止换键重发。失败后不得自行更换目标、改用个人身份或绕过 Daisy 调用飞书 CLI。

## 主动发送新消息

只有用户明确要求另发消息时才省略 `reply_to`。传 `project`、`task_id`、稳定的 `key` 和正文或媒体。项目有多个绑定时，按用户指定的目标提供 `binding_chat_id` 和 `binding_identity`。原生卡片等可用 `msg_type` 和 `content`。同样先核对预览与授权。
