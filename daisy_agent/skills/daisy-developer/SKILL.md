---
name: daisy-developer
description: 在 Codex 或 Cursor 中办理、恢复和交接 Daisy 开发任务，读取目标与证据、记录进展、拆建子任务和发送有任务归属的飞书消息。
metadata:
  version: "1.1.0"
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

## 发送飞书消息

- 用 `send_message` 提交 `project`、`task_id` 和稳定的 `key`。如项目有多个群或发送身份，用 `binding_chat_id` 和 `binding_identity` 选定用户指定的目标。用户已授权对应的收件群、发送身份和内容后才实际发送。
- 文本用 `text`。需要 Markdown 渲染或 @ 人时，传 `markdown: true` 或 `mention_open_ids`。卡片、名片、自定义富文本和已有资源 Key 的消息可传 `msg_type` 和原生 JSON 对象 `content`。可以给富文本加 `attachment_keys`。
- 发送媒体也可以传 `msg_type` 和 `media`。媒体来源使用 `key`、公网 HTTP 或 HTTPS `url`，或 `filename` 加 `data_base64`。发视频时另传同样格式的 `video_cover`。
- 引用回复用 `reply_to`。要发到目标话题线程，再传 `reply_in_thread: true`。对尚未入账的飞书消息，发送时需通过绑定机器人的群归属校验。
- 用 `dry_run: true` 预览目标和消息内容。预览中，待上传媒体显示占位 Key，待核验回复目标显示 `reply_verified: false`。确认后用相同参数和 `key` 正式发送。
- 发送成功后报告飞书 `message_id`，可在任务详情的 `outbound_messages` 核实关联。响应丢失时用相同的 `key` 和参数查询回执。若回执是 `unknown`，先核实飞书是否已送达，再决定后续操作。
