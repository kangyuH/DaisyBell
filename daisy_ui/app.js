"use strict";
const $ = (id) => document.getElementById(id);
const all = (key) => state.data?.[key] || [];
const state = {
  token: "",
  project: "",
  data: null,
  tab: "batch",
  id: null,
  run: null,
  time: null,
  clock: 0,
};
let submitAction = null;

function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = String(text);
  if (cls) node.className = cls;
  return node;
}
function button(text, handler, cls = "") {
  const node = el("button", text, cls);
  node.type = "button";
  node.addEventListener("click", handler);
  return node;
}
function section(parent, title) {
  const box = el("section");
  box.append(el("h3", title));
  parent.append(box);
  return box;
}
function byId(key, id) {
  return all(key).find((item) => item.id === id);
}
function label(row) {
  return typeof row === "string"
    ? row
    : row?.title || row?.name || row?.id || "—";
}
function can(action) {
  return state.data?.permissions?.includes(action) ?? true;
}
function date(value) {
  if (!value) return "—";
  const n = Number(value);
  const d = Number.isFinite(n)
    ? new Date(n < 1e11 ? n * 1000 : n)
    : new Date(value);
  return Number.isNaN(d.getTime())
    ? "—"
    : d.toLocaleString("zh-CN", { hour12: false });
}
function notice(message, error = false) {
  $("notice").textContent = message;
  $("notice").classList.toggle("error", error);
}
async function api(path, method = "GET", data) {
  const response = await fetch(path, {
    method,
    cache: "no-store",
    redirect: "error",
    headers: {
      Authorization: "Bearer " + state.token,
      ...(data ? { "Content-Type": "application/json" } : {}),
    },
    body: data ? JSON.stringify(data) : undefined,
  });
  const result = await response.json().catch(() => ({}));
  if (!response.ok) {
    const msg =
      result.error?.message ||
      result.message ||
      (typeof result.error === "string" && result.error);
    const err = new Error(msg || "请求失败 HTTP " + response.status);
    err.status = response.status;
    throw err;
  }
  return result;
}
function url(suffix) {
  return "/api/projects/" + encodeURIComponent(state.project) + suffix;
}
async function refresh() {
  const stamp = ++state.clock;
  const data = await api(url("/snapshot"));
  if (stamp !== state.clock) return;
  state.data = data;
  $("project-name").textContent =
    $("project").selectedOptions[0]?.textContent || label(data.project);
  render();
}
async function signIn(event) {
  event.preventDefault();
  state.token = $("token").value.trim();
  try {
    const { projects } = await api("/api/projects");
    if (!projects?.length) throw new Error("此身份没有可查看的项目");
    $("project").replaceChildren();
    for (const item of projects)
      $("project").append(new Option(label(item), item.id));
    state.project = $("project").value;
    await refresh();
    $("token").value = "";
    $("login").hidden = true;
    $("tools").hidden = false;
    $("workspace").hidden = false;
    notice("");
  } catch (err) {
    state.token = "";
    notice(err.message, true);
  }
}
function select(tab, id = null, run = null, keepTime = false) {
  state.tab = tab;
  state.id = id;
  state.run = run;
  if (!keepTime) state.time = null;
  $("filter").value = "";
  render();
}
function taskList() {
  if (state.time == null) return all("tasks");
  const latest = new Map();
  for (const h of all("task_history")) {
    if (h.created > state.time) continue;
    if (!latest.has(h.task_id) || latest.get(h.task_id).version < h.version) {
      latest.set(h.task_id, { ...h, id: h.task_id });
    }
  }
  return [...latest.values()];
}
function tasksInOrder() {
  const rows = taskList(),
    ids = new Set(rows.map((r) => r.id)),
    seen = new Set(),
    result = [];
  const children = new Map();
  for (const row of rows) {
    const parent = ids.has(row.parent_id) ? row.parent_id : null;
    if (!children.has(parent)) children.set(parent, []);
    children.get(parent).push(row);
  }
  function visit(row, depth) {
    if (seen.has(row.id)) return;
    seen.add(row.id);
    result.push({ ...row, depth });
    for (const child of children.get(row.id) || []) visit(child, depth + 1);
  }
  for (const top of children.get(null) || []) visit(top, 0);
  for (const missing of rows) visit(missing, 0);
  return result;
}
function sourceMessage(id) {
  return byId("messages", id);
}
function linkTask(id, at = null) {
  const history =
    at === null
      ? null
      : all("task_history")
          .filter((h) => h.task_id === id && h.created <= at)
          .sort((a, b) => b.version - a.version)[0];
  const task = history || byId("tasks", id);
  return button(
    task ? label(task) : id,
    () => {
      state.time = at;
      select("task", id, null, true);
    },
    "link",
  );
}
function linkMessage(id) {
  const msg = sourceMessage(id);
  return button(
    msg ? (msg.text || id).slice(0, 110) : id,
    () => select("message", id),
    "link",
  );
}
function render() {
  if (!state.data) return;
  for (const tab of ["batch", "task", "message"])
    $(tab + "-tab").setAttribute("aria-pressed", String(state.tab === tab));
  const task = state.tab === "task",
    message = state.tab === "message";
  const rows = task
    ? tasksInOrder()
    : [...all(message ? "messages" : "batches")].reverse();
  if (!rows.some((row) => row.id === state.id)) state.id = rows[0]?.id || null;
  const query = $("filter").value.trim().toLowerCase();
  const menu = $("list");
  menu.replaceChildren();
  if (task && state.time !== null)
    menu.append(
      button(
        "返回当前任务树",
        () => {
          state.time = null;
          render();
        },
        "link",
      ),
    );
  for (const row of rows) {
    const name = task
      ? label(row)
      : message
        ? row.text
        : sourceMessage(row.anchor)?.text;
    const meta = task
      ? (row.status || "任务") + " · v" + row.version
      : date(row.created || row.platform_ts || row.received);
    if (
      ![name, row.id, meta].some((v) =>
        String(v || "")
          .toLowerCase()
          .includes(query),
      )
    )
      continue;
    const node = button(
      "",
      () => {
        state.id = row.id;
        state.run = null;
        render();
      },
      "item" + (row.id === state.id ? " selected" : ""),
    );
    const caption = name || row.id;
    node.append(
      el("b", caption.length > 75 ? caption.slice(0, 75) + "…" : caption),
      el("small", meta),
    );
    if (task)
      node.style.paddingInlineStart = Math.min(row.depth, 12) * 13 + 8 + "px";
    menu.append(node);
  }
  if (!menu.childNodes.length)
    menu.append(el("p", "没有符合条件的记录", "muted"));
  const detail = $("detail");
  detail.replaceChildren();
  const row = rows.find((r) => r.id === state.id);
  if (!row) {
    detail.append(el("h2", "暂无记录"));
    return;
  }
  if (task) taskDetail(detail, row);
  else if (message) messageDetail(detail, row);
  else batchDetail(detail, row);
}
function notes(parent, kind, id) {
  const box = section(parent, "人工备注");
  const items = all("notes").filter(
    (n) => n.kind === kind && n.target_id === id,
  );
  for (const n of items) {
    const p = el("div", null, "note");
    p.append(el("p", n.body), el("small", n.actor + " · " + date(n.created)));
    box.append(p);
  }
  if (!items.length) box.append(el("p", "暂无备注", "muted"));
  if (can("notes"))
    box.append(
      button("添加备注", () =>
        modal(
          "添加备注",
          [{ name: "body", label: "复核意见", area: true }],
          (data) => perform("/notes", { kind, target_id: id, ...data }, false),
        ),
      ),
    );
}
function messageDetail(parent, row) {
  parent.append(
    el("h2", "消息原文"),
    el("div", row.id + " · " + date(row.platform_ts || row.received), "meta"),
    el("div", row.text || "（无文本）", "msg"),
    el(
      "p",
      "发送者 " +
        (row.sender || "未知") +
        " · 话题 " +
        (row.topic_id || "未识别"),
      "meta",
    ),
  );
  const sources = section(parent, "关联的任务和事件");
  const links = all("sources").filter((s) => s.message_id === row.id);
  for (const source of links) {
    const ev = byId("events", source.event_id);
    if (!ev) continue;
    const p = el("div", null, "history");
    p.append(
      linkTask(ev.task_id),
      el("p", ev.body),
      el("small", date(ev.created)),
    );
    sources.append(p);
  }
  if (!links.length) sources.append(el("p", "尚未关联任务事件", "muted"));
  const batch = section(parent, "归属批次");
  const members = all("members").filter((m) => m.message_id === row.id);
  for (const member of members)
    batch.append(
      button(member.batch_id, () => select("batch", member.batch_id), "link"),
    );
  if (!members.length) batch.append(el("p", "未进入批次", "muted"));
  notes(parent, "message", row.id);
}
function taskDetail(parent, row) {
  parent.append(
    el("h2", label(row)),
    el(
      "p",
      row.id + " · 版本 " + row.version + " · " + (row.status || "—"),
      "meta",
    ),
  );
  if (state.time !== null)
    parent.append(el("p", "历史时点 " + date(state.time), "pill"));
  if (row.parent_id) {
    const p = el("p", "父任务 ");
    p.append(linkTask(row.parent_id, state.time));
    parent.append(p);
  }
  const events = section(parent, "事件与原话");
  const relevant = all("events").filter(
    (e) =>
      e.task_id === row.id && (state.time === null || e.created <= state.time),
  );
  for (const ev of [...relevant].reverse()) {
    const card = el("div", null, "history");
    card.append(
      el(
        "small",
        date(ev.created) + " · " + (ev.actor || "") + " · " + ev.kind,
      ),
      el("p", ev.body || ""),
    );
    for (const s of all("sources").filter((s) => s.event_id === ev.id))
      card.append(linkMessage(s.message_id));
    if (ev.supersedes) card.append(el("small", "更正自 " + ev.supersedes));
    if (state.time === null && can("corrections"))
      card.append(
        button(
          "更正事件归属",
          () =>
            modal(
              "更正事件归属",
              [
                {
                  name: "task_id",
                  label: "目标任务",
                  options: all("tasks").map((t) => [t.id, label(t)]),
                  value: row.id,
                },
                { name: "body", label: "更正说明与依据", area: true },
              ],
              (data) =>
                perform(
                  "/corrections",
                  {
                    ...data,
                    version: byId("tasks", data.task_id).version,
                    event_id: ev.id,
                    sources: all("sources")
                      .filter((s) => s.event_id === ev.id)
                      .map((s) => s.message_id),
                  },
                  true,
                ),
            ),
          "link",
        ),
      );
    events.append(card);
  }
  if (!relevant.length) events.append(el("p", "该时点没有已登记事件", "muted"));
  if (state.time === null) {
    if (can("corrections"))
      parent.append(
        button("提交正式更正", () =>
          modal(
            "更正任务",
            [
              { name: "title", label: "任务标题", value: row.title },
              { name: "status", label: "任务状态", value: row.status },
              {
                name: "parent_id",
                label: "父任务",
                optional: true,
                options: [
                  ["", "项目根"],
                  ...all("tasks")
                    .filter((t) => t.id !== row.id)
                    .map((t) => [t.id, label(t)]),
                ],
                value: row.parent_id,
              },
              { name: "body", label: "更正内容与依据", area: true },
            ],
            (data) =>
              perform(
                "/corrections",
                {
                  task_id: row.id,
                  version: row.version,
                  ...data,
                  parent_id: data.parent_id || null,
                },
                true,
              ),
          ),
        ),
      );
    notes(parent, "task", row.id);
  }
}
const outcomeLabels = {
  completed: "正常结束",
  startup_failed: "启动失败",
  failed: "运行失败",
  timeout: "会话超时",
  cancelled: "已取消",
  lease_lost: "已失去租约",
  interrupted: "会话中断",
  recovered: "已恢复",
  lease_expired: "租约到期",
  released: "已交还",
  receipt_confirmed: "已确认业务回执",
};
function attemptDetails(parent, runId) {
  const attempts = all("attempts")
    .filter((item) => item.run_id === runId)
    .sort((left, right) => left.started - right.started || left.id - right.id);
  const box = section(parent, "Daemon 运行尝试");
  if (!attempts.length) {
    box.append(el("p", "暂无领取记录", "muted"));
    return;
  }
  for (const [index, item] of attempts.entries()) {
    const card = el("div", null, "history");
    const heading = el("div", null, "bar");
    heading.append(
      el(
        "strong",
        "尝试 " + (index + 1) + " · " + (item.product || "产品未登记"),
      ),
      el(
        "span",
        outcomeLabels[item.outcome] ||
          item.outcome ||
          (item.ended ? "结束原因未登记" : "未报告结束"),
        "pill",
      ),
    );
    card.append(
      heading,
      el(
        "p",
        "领取者 " +
          (item.owner || "未知") +
          " · " +
          date(item.started) +
          (item.ended ? " → " + date(item.ended) : ""),
        "meta",
      ),
      el("p", "Skill 版本　" + (item.skill_version || "未登记"), "meta"),
      el("p", "产品会话　" + (item.session_id || "未提供"), "meta"),
    );
    if (item.session_started)
      card.append(el("p", "会话启动　" + date(item.session_started), "meta"));
    if (item.exit_code != null)
      card.append(el("p", "退出码　" + item.exit_code, "meta"));
    box.append(card);
  }
}
function batchDetail(parent, row) {
  const anchor = sourceMessage(row.anchor);
  parent.append(
    el("h2", "消息批次"),
    el("div", row.id + " · " + date(row.created), "meta"),
  );
  if (anchor) {
    const b = el("div", "触发提及 ", "msg");
    b.append(linkMessage(anchor.id));
    parent.append(b);
  }
  const runs = all("runs")
    .filter((r) => r.batch_id === row.id)
    .sort((a, b) => b.created - a.created);
  const active = runs.find((r) => r.id === state.run) || runs[0];
  state.run = active?.id;
  const receipts = all("receipts"),
    receipt = receipts.find((r) => r.run_id === state.run);
  const runBox = section(parent, "处理记录");
  if (active) {
    const choice = document.createElement("select");
    choice.setAttribute("aria-label", "选择处理记录");
    for (const r of runs)
      choice.append(
        new Option(
          (r.reason === "rerun" ? "人工重跑" : "首次处理") +
            " · " +
            date(r.created) +
            " · " +
            r.id,
          r.id,
        ),
      );
    choice.value = active.id;
    choice.onchange = () => {
      state.run = choice.value;
      render();
    };
    runBox.append(
      choice,
      el(
        "p",
        (receipt ? "业务已提交" : "等待业务回执") + " · 队列 " + active.state,
        "meta",
      ),
    );
    if (active.instruction) runBox.append(el("p", active.instruction, "note"));
    if (active.previous_run_id)
      runBox.append(
        button(
          "查看对照运行 " + active.previous_run_id,
          () => {
            state.run = active.previous_run_id;
            render();
          },
          "link",
        ),
      );
    if (active.started)
      runBox.append(
        button(
          "查看处理开始时的任务树",
          () => {
            state.time = active.started;
            select("task", null, null, true);
          },
          "link",
        ),
      );
    attemptDetails(parent, active.id);
  } else runBox.append(el("p", "没有处理记录", "muted"));
  const members = all("members")
    .filter((m) => m.batch_id === row.id)
    .sort((a, b) => a.position - b.position);
  const box = section(parent, "批次成员与本次处置");
  for (const m of members) {
    const item = el("div", null, "msg");
    item.append(linkMessage(m.message_id));
    const d = receipt?.dispositions?.find((d) => d.message_id === m.message_id);
    if (!d) item.append(el("small", "等待处置"));
    else if (d.noop) item.append(el("p", "略过 · " + d.noop, "meta"));
    else
      for (const ref of d.actions || []) {
        const a = receipt.actions?.find((a) => a.ref === ref);
        if (a)
          item.append(
            el("small", a.kind + " "),
            linkTask(a.task_id, receipt.created ?? null),
          );
      }
    box.append(item);
  }
  if (can("retries") && active?.state === "failed" && !receipt)
    parent.append(
      button("恢复处理", () =>
        modal(
          "恢复原处理请求",
          [{ name: "reason", label: "恢复原因", area: true }],
          (data) => perform("/retries", { run_id: active.id, ...data }, true),
        ),
      ),
    );
  if (can("reruns") && receipt)
    parent.append(
      button("要求重新判断", () =>
        modal(
          "重新处理原批次",
          [{ name: "instruction", label: "本次要求与依据", area: true }],
          (data) =>
            perform(
              "/reruns",
              { batch_id: row.id, previous_run_id: active?.id, ...data },
              true,
            ),
        ),
      ),
    );
  notes(parent, "batch", row.id);
}
function modal(title, fields, action) {
  submitAction = action;
  $("action-title").textContent = title;
  $("fields").replaceChildren();
  $("form-error").textContent = "";
  for (const field of fields) {
    const label = el("label", field.label),
      entry = el(field.options ? "select" : field.area ? "textarea" : "input");
    if (field.options)
      for (const [value, name] of field.options)
        entry.append(new Option(name, value));
    entry.name = field.name;
    entry.value = field.value || "";
    entry.required = !field.optional;
    label.append(entry);
    $("fields").append(label);
  }
  $("dialog").showModal();
}
async function perform(suffix, data, idempotent) {
  let storageKey;
  if (idempotent) {
    const payload = new TextEncoder().encode(
      JSON.stringify([state.project, suffix, data]),
    );
    const hash = Array.from(
      new Uint8Array(await crypto.subtle.digest("SHA-256", payload)),
      (x) => x.toString(16).padStart(2, "0"),
    ).join("");
    storageKey = "daisy.pending." + hash;
    data.key = sessionStorage.getItem(storageKey) || crypto.randomUUID();
    sessionStorage.setItem(storageKey, data.key);
  }
  const result = await api(url(suffix), "POST", data);
  if (storageKey) sessionStorage.removeItem(storageKey);
  if (result.run_id) state.run = result.run_id;
  notice(
    "已保存 · " + (result.run_id || result.event_id || result.id || "完成"),
  );
}
$("action-form").onsubmit = async (event) => {
  event.preventDefault();
  $("submit").disabled = true;
  try {
    await submitAction(Object.fromEntries(new FormData(event.currentTarget)));
    $("dialog").close();
    await refresh();
  } catch (err) {
    $("form-error").textContent = err.message;
    if (err.status === 409) {
      const oldTask = byId("tasks", state.id);
      try {
        await refresh();
        const newest = byId("tasks", state.id);
        if (oldTask && newest)
          $("form-error").textContent +=
            "。任务现为 v" +
            newest.version +
            "「" +
            label(newest) +
            "」。请关闭并依据最新事件重新确认。";
      } catch (_) {
        $("form-error").textContent += "。请刷新后查看当前版本。";
      }
    }
    if (!$("dialog").open) notice(err.message, true);
  } finally {
    $("submit").disabled = false;
  }
};
$("signin").onsubmit = signIn;
$("cancel").onclick = () => $("dialog").close();
$("sync").onclick = () =>
  refresh()
    .then(() => notice("已刷新"))
    .catch((e) => notice(e.message, true));
$("exit").onclick = () => {
  state.clock++;
  state.token = "";
  state.data = null;
  $("detail").replaceChildren();
  $("list").replaceChildren();
  $("workspace").hidden = true;
  $("tools").hidden = true;
  $("login").hidden = false;
  notice("");
};
$("project").onchange = () => {
  state.project = $("project").value;
  state.id = null;
  state.run = null;
  state.time = null;
  state.data = null;
  $("list").replaceChildren();
  $("detail").replaceChildren();
  refresh().catch((e) => notice(e.message, true));
};
$("filter").oninput = render;
const messagesTab = button("消息原文", () => select("message"));
messagesTab.id = "message-tab";
$("task-tab").after(messagesTab);
$("task-tab").onclick = () => select("task");
$("batch-tab").onclick = () => select("batch");
