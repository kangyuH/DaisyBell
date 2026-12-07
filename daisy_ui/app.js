"use strict";
const $ = (id) => document.getElementById(id);
const all = (key) => state.data?.[key] || [];
const state = {
  token: "",
  project: "",
  data: null,
  mode: "batch",
  cursor: null,
  focus: null,
  task: null,
  initial: false,
  wholeBatch: true,
  collapsed: new Set(),
  topicMemory: new Map(),
  displayNames: new Map(),
  manualCopyTask: null,
  run: null,
  time: null,
  beforeRun: null,
  clock: 0,
  projectEpoch: 0,
  dispatcher: null,
  snapshotRevision: null,
  dispatcherBusy: false,
  awaitingStep: false,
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
    : d.toLocaleString("zh-CN", { hour12: false, timeZone: "Asia/Shanghai" });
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
function personLabel(tag, message, id) {
  if (!id) return el(tag, "未知发送者");
  const key = JSON.stringify([message.identity, message.chat_id, id]);
  const node = el(tag, state.displayNames.get(key) || id);
  node.dataset.person = key;
  node.title = id;
  return node;
}

function displayNameMap(entries) {
  const names = new Map();
  for (const entry of entries) {
    if (!entry || ![entry.identity, entry.chat_id, entry.id, entry.name]
        .every(value => typeof value === "string" && value.trim())) continue;
    names.set(JSON.stringify([entry.identity, entry.chat_id, entry.id]), entry.name);
  }
  return names;
}

async function loadDisplayNames() {
  const epoch = state.projectEpoch, token = state.token, project = state.project;
  if (!token || !project) return;
  try {
    const { entries } = await api(url("/display-names"));
    if (epoch !== state.projectEpoch || token !== state.token || project !== state.project ||
        Array.isArray(state.data?.display_names)) return;
    state.displayNames = displayNameMap(entries);
    for (const node of document.querySelectorAll("[data-person]"))
      node.textContent = state.displayNames.get(node.dataset.person) || node.title;
  } catch {
    // Older instances may supply their own optional display-name directory.
  }
}

async function refresh({ observedDispatcher = null, followLatest = false, loadNames = false } = {}) {
  const stamp = ++state.clock;
  // Read the revision first so changes committed during the snapshot are
  // observed again on the next poll. On first login permissions come from the snapshot.
  let dispatcher = observedDispatcher;
  if (!dispatcher && state.dispatcher) dispatcher = await api(url("/dispatcher"));
  if (stamp !== state.clock) return;
  const revision = dispatcher?.revision ?? null;
  const data = await api(url("/snapshot"));
  if (stamp !== state.clock) return;
  if (!dispatcher && data.permissions?.includes("read")) dispatcher = await api(url("/dispatcher"));
  if (stamp !== state.clock) return;
  const oldSteps = steps();
  const atLatestEnd = followLatest && $("tree-time").value === "latest" &&
    (!oldSteps.length || (!state.initial && state.cursor === oldSteps.at(-1)));
  state.data = data;
  if (Array.isArray(data.display_names)) state.displayNames = displayNameMap(data.display_names);
  state.dispatcher = dispatcher;
  state.snapshotRevision = revision;
  renderDispatcher();
  rebuildIndex();
  if (atLatestEnd) jump(steps().length);
  else render();
  if (!Array.isArray(data.display_names) && loadNames && data.messages?.some(m => m.sender || m.mentions?.length))
    void loadDisplayNames();
}
function renderDispatcher() {
  const settings = state.dispatcher;
  $("dispatcher-controls").hidden = !settings?.can_write;
  $("debug-toggle").setAttribute("aria-checked", String(!!settings?.debug_enabled));
  $("debug-toggle").disabled = !settings?.can_write || state.dispatcherBusy;
  $("debug-settings").hidden = !settings?.can_write || !settings.debug_enabled;
  $("dispatcher-runtime").value = settings?.runtime || "";
  const locked = !settings?.debug_enabled || !settings?.can_write || state.dispatcherBusy;
  $("dispatcher-runtime").disabled = locked;
  $("queue-toggle").disabled = locked;
  $("queue-step").disabled = locked || !settings.paused || settings.busy || !settings.can_step;
  $("queue-icon").textContent = settings?.paused ? "▶" : "Ⅱ";
  $("queue-action").textContent = settings?.paused ? "播放" : "暂停";
  let status = "自动领取中";
  if (settings?.paused) {
    status = settings.busy
      ? (state.awaitingStep ? "正在单步处理" : "队列已锁定，等待当前批次结束")
      : (settings.can_step ? "已暂停" : "已暂停 · 没有可领取的批次");
  }
  if ($("queue-state").textContent !== status) $("queue-state").textContent = status;
}

async function updateDispatcher(change, showLatest = false) {
  if (!state.dispatcher || state.dispatcherBusy) return;
  const epoch = state.projectEpoch;
  state.dispatcherBusy = true;
  renderDispatcher();
  try {
    if (showLatest) {
      await refresh();
      if (epoch !== state.projectEpoch || !state.dispatcher?.debug_enabled) return;
      $("tree-time").value = "latest";
      jump(steps().length);
    }
    if (change.action === "step" && !state.dispatcher?.can_step) {
      notice("当前没有可单步领取的批次。");
      return;
    }
    const settings = await api(url("/dispatcher"), "POST", change);
    if (epoch !== state.projectEpoch) return;
    ++state.clock;
    state.dispatcher = settings;
    if (change.action === "step") {
      sessionStorage.removeItem("daisy-step:" + state.project);
      state.awaitingStep = settings.busy;
    }
    const message = { play: "已启用自动领取。", pause: "已停止新的自动领取。", step: "已放行一个批次。" };
    notice(message[change.action] ||
      (change.runtime ? "已保存执行器，将从下次领取起使用。" : "已更新项目 Debug 模式。"));
  } catch (err) {
    if (epoch !== state.projectEpoch) return;
    notice(err.message, true);
    try {
      await refresh();
    } catch {
      // Keep the last confirmed settings visible when the service is unreachable.
    }
  } finally {
    if (epoch === state.projectEpoch) {
      state.dispatcherBusy = false;
      renderDispatcher();
    }
  }
}

$("debug-toggle").onclick = () => {
  if (!state.dispatcher || state.dispatcherBusy) return;
  if (state.dispatcher.debug_enabled) {
    updateDispatcher({ debug_enabled: false });
    return;
  }
  const projectName = $("project").selectedOptions[0].text;
  $("debug-warning").textContent =
    "开启后可以为「" + projectName + "」切换执行器、控制实际队列。播放或单步会让 dispatcher 领取工作，可能产生模型用量。";
  $("debug-dialog").showModal();
};
$("debug-cancel").onclick = () => $("debug-dialog").close();
$("debug-confirm").onclick = () => {
  $("debug-dialog").close();
  updateDispatcher({ debug_enabled: true });
};
$("dispatcher-runtime").onchange = (event) => {
  updateDispatcher({ runtime: event.target.value }, true);
};

$("queue-toggle").onclick = () => {
  const action = state.dispatcher.paused ? "play" : "pause";
  updateDispatcher({ action }, action === "play");
};
$("queue-step").onclick = () => {
  const storageKey = "daisy-step:" + state.project;
  const key = sessionStorage.getItem(storageKey) || crypto.randomUUID();
  sessionStorage.setItem(storageKey, key);
  updateDispatcher({ action: "step", key }, true);
};

let pollingDispatcher = false;
async function pollDispatcher() {
  if (pollingDispatcher || document.hidden || !state.dispatcher || state.dispatcherBusy) return;
  const clock = state.clock;
  pollingDispatcher = true;
  try {
    const current = await api(url("/dispatcher"));
    if (clock !== state.clock || state.dispatcherBusy) return;
    const finished = (state.dispatcher.busy || state.awaitingStep) && !current.busy;
    state.dispatcher = current;
    if (finished) state.awaitingStep = false;
    renderDispatcher();
    if (finished || current.revision !== state.snapshotRevision)
      await refresh({ observedDispatcher: current, followLatest: true });
  } catch {
    if (clock === state.clock && !state.dispatcherBusy)
      $("queue-state").textContent = "队列状态暂时无法读取";
  } finally {
    pollingDispatcher = false;
  }
}
setInterval(pollDispatcher, 3000);
document.addEventListener("visibilitychange", pollDispatcher);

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
    await refresh({ loadNames: true });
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
const index = {};
function topicKey(m) {
  return JSON.stringify([
    m.identity,
    m.chat_id,
    m.topic_id || m.platform_id || m.id,
  ]);
}
function rebuildIndex() {
  index.messages = new Map(all("messages").map((m) => [m.id, m]));
  index.anchors = new Map(all("batches").map((b) => [b.anchor, b]));
  index.events = new Map(all("events").map((e) => [e.id, e]));
  const batches = new Map(all("batches").map((b) => [b.id, b]));
  const receipts = new Map(all("receipts").map((r) => [r.run_id, r]));
  const firstReceipts = new Map();
  index.runAnchors = new Map();
  for (const run of all("runs")) {
    const anchor = batches.get(run.batch_id)?.anchor;
    if (anchor) index.runAnchors.set(run.id, sourceMessage(anchor)?.seq);
    if (run.reason === "mention" && receipts.has(run.id))
      firstReceipts.set(anchor, receipts.get(run.id).created);
  }
  // Messages can be ingested long before their batches finish during a replay.
  index.messageTimes = new Map();
  let time = -Infinity;
  for (const message of all("messages")) {
    time = Math.max(time, message.received, firstReceipts.get(message.id) ?? -Infinity);
    index.messageTimes.set(message.id, time);
  }
  index.membership = new Map(
    all("members").map((m) => [m.message_id, batches.get(m.batch_id)]),
  );
  index.topics = new Map();
  for (const m of all("messages")) {
    const key = topicKey(m);
    if (!index.topics.has(key)) index.topics.set(key, []);
    index.topics.get(key).push(m);
  }
  $("thread").replaceChildren();
  for (const [key, messages] of index.topics) {
    const root =
      messages.find(
        (m) =>
          m.topic_id && (m.id === m.topic_id || m.platform_id === m.topic_id),
      ) || messages[0];
    $("thread").append(
      new Option(
        (root.text || root.id).slice(0, 35) + " · " + messages.length,
        key,
      ),
    );
  }
}
function sourceMessage(id) {
  return index.messages?.get(id);
}
function steps(mode = state.mode) {
  return mode === "batch"
    ? all("batches").map((b) => b.anchor)
    : all("messages").map((m) => m.id);
}
function setPane(value) {
  $("workspace").dataset.pane = value;
  for (const b of document.querySelectorAll(".mobile-tabs button"))
    b.setAttribute("aria-pressed", String(b.dataset.pane === value));
}
function navigate(id, mode = state.mode, batchId = null, focusMember = false) {
  const msg = sourceMessage(id);
  if (!msg) return;
  state.beforeRun = null;
  const own = index.membership.get(id);
  const batch = batchId ? byId("batches", batchId) : own;
  const nextMode = mode === "batch" && batch ? "batch" : "message";
  const cursor = nextMode === "batch" ? batch.anchor : id;
  if (state.cursor !== cursor || state.focus !== id) state.run = null;
  state.wholeBatch = nextMode === "batch" && !focusMember && id === cursor;
  state.mode = nextMode;
  state.initial = false;
  state.cursor = cursor;
  state.focus = id;
  state.task = null;
  state.topicMemory.set(topicKey(msg), id);
  render(true);
}
function jump(index) {
  if (index === 0) {
    state.beforeRun = null;
    state.initial = true;
    state.cursor = null;
    state.focus = null;
    state.run = null;
    state.task = null;
    render(true);
    return;
  }
  const id = steps()[index - 1];
  if (id) navigate(id);
}
function changeMode(mode) {
  if (state.mode === mode) return;
  const own = index.membership.get(state.focus);
  if (state.initial) {
    state.mode = mode;
    render();
    return;
  }
  if (mode === "batch" && !own) {
    const position = sourceMessage(state.cursor)?.seq || 0;
    const next =
      all("batches").find((b) => sourceMessage(b.anchor)?.seq >= position) ||
      all("batches").at(-1);
    if (next) navigate(next.anchor, mode);
  } else navigate(state.focus, mode);
}
function clockValue(m) {
  const raw = m?.platform_ts || m?.received;
  const n = Number(raw);
  if (raw == null) return null;
  const d = Number.isFinite(n)
    ? new Date(n < 1e11 ? n * 1000 : n)
    : new Date(raw);
  return Number.isNaN(d.getTime()) ? null : d;
}
const formatDay = new Intl.DateTimeFormat("sv-SE", {
  timeZone: "Asia/Shanghai",
  year: "numeric",
  month: "2-digit",
  day: "2-digit",
});
function dayOf(m) {
  const d = clockValue(m);
  return d ? formatDay.format(d) : "";
}
function historyCutoff() {
  if ($("tree-time").value === "latest") return null;
  if (state.beforeRun) return state.beforeRun;
  const cursor = sourceMessage(state.cursor);
  if (state.initial || !cursor)
    return { time: all("messages")[0]?.received ?? Infinity, initial: true };
  return { time: index.messageTimes.get(cursor.id), seq: cursor.seq };
}
function eventVisible(event, scope) {
  if (scope == null) return true;
  if (scope.initial || event.created > scope.time) return false;
  if (scope.beforeRun) return event.run_id !== scope.beforeRun;
  // Work in another topic can finish ahead of this cursor's own batch.
  return scope.seq == null || (index.runAnchors.get(event.run_id) ?? -Infinity) <= scope.seq;
}
function scopeTasks(at) {
  if (at == null) return all("tasks");
  const latest = new Map();
  for (const h of all("task_history")) {
    if (h.created > at.time) continue;
    const event = index.events.get(h.event_id);
    if (event ? !eventVisible(event, at) : at.initial && h.event_id !== "seed") continue;
    if (!latest.has(h.task_id) || latest.get(h.task_id).version < h.version)
      latest.set(h.task_id, { ...h, id: h.task_id });
  }
  return all("tasks").flatMap(task => {
    const historical = latest.get(task.id);
    if (!historical) return [];
    return [{ ...historical, goal: task.goal, acceptance: task.acceptance,
      agent_sources: (task.agent_sources || []).filter(source => !at.initial && source.created <= at.time) }];
  });
}
function runsFor(b) {
  return b
    ? all("runs")
        .filter((r) => r.batch_id === b.id)
        .sort((a, b) => a.created - b.created)
    : [];
}
function activeFor(b) {
  const runs = runsFor(b);
  return runs.find((r) => r.id === state.run) || runs[0];
}
function relevant(b) {
  return b && sourceMessage(b.anchor)?.seq <= sourceMessage(state.cursor)?.seq;
}
function focusedActions(b, whole = false) {
  if (!relevant(b)) return [];
  const active = activeFor(b);
  const receipt = all("receipts").find((r) => r.run_id === active?.id);
  if (state.time && (!receipt || receipt.created > state.time.time || state.time.beforeRun === active?.id))
    return [];
  if (whole) return receipt?.actions || [];
  const d = receipt?.dispositions?.find((d) => d.message_id === state.focus);
  return (receipt?.actions || []).filter((a) => d?.actions?.includes(a.ref));
}
function treeActivity(scope) {
  const events = all("events").filter((e) => eventVisible(e, scope));
  const replaced = new Set(events.map((e) => e.supersedes).filter(Boolean));
  const steps = new Map(), own = new Map();
  let lastRun = null;
  for (const event of events) {
    // All events in a dispatcher commit share a run; a manual edit is one commit.
    const key = event.run_id || event.id;
    if (!steps.has(key)) {
      steps.set(key, steps.size + 1);
      lastRun = event.run_id;
    }
    if (!replaced.has(event.id)) own.set(event.task_id, steps.get(key));
  }
  return { own, lastStep: steps.size, lastRun };
}
function heatBand(step, lastStep) {
  if (!step) return "";
  const age = lastStep - step;
  if (age === 0) return "current";
  if (age <= 2) return "recent";
  if (age <= 5) return "warm";
  return "";
}
const heatAge = {
  current: "最近一次有变更的提交",
  recent: "前 1 至 2 次有变更的提交",
  warm: "前 3 至 5 次有变更的提交",
};
function renderTree(reveal) {
  const rows = scopeTasks(state.time),
    nodes = new Map(rows.map((t) => [t.id, t])),
    children = new Map(),
    root = [];
  const impacts = new Map();
  for (const action of focusedActions(
    index.membership.get(state.focus),
    state.wholeBatch,
  )) {
    if (impacts.get(action.task_id) !== "create")
      impacts.set(action.task_id, action.kind);
  }
  const affected = [...impacts.keys()];
  for (const id of affected) {
    let parent = nodes.get(id)?.parent_id;
    while (parent) {
      if (!impacts.has(parent)) impacts.set(parent, "path");
      parent = nodes.get(parent)?.parent_id;
    }
  }
  for (const t of rows) {
    if (!nodes.has(t.parent_id)) root.push(t);
    else {
      if (!children.has(t.parent_id)) children.set(t.parent_id, []);
      children.get(t.parent_id).push(t);
    }
  }
  const activity = treeActivity(state.time);
  const branchStep = new Map(), descendantStep = new Map();
  function rank(t) {
    let newestChild = 0;
    for (const child of children.get(t.id) || [])
      newestChild = Math.max(newestChild, rank(child));
    descendantStep.set(t.id, newestChild);
    const step = Math.max(activity.own.get(t.id) || 0, newestChild);
    branchStep.set(t.id, step);
    return step;
  }
  for (const t of root) rank(t);
  for (const siblings of [root, ...children.values()])
    siblings.sort((a, b) => branchStep.get(b.id) - branchStep.get(a.id));
  const cursorRun = activeFor(index.anchors.get(state.cursor));
  const currentLabel = state.time == null ? "本次"
    : !state.time.beforeRun && cursorRun && cursorRun.id === activity.lastRun ? "本批" : "最近变更";
  if (reveal) {
    state.task =
      affected.find((id) => nodes.has(id)) ||
      (nodes.has(state.task) ? state.task : null);
    for (const tid of impacts.keys()) {
      let t = nodes.get(tid);
      while (t?.parent_id) {
        state.collapsed.delete(t.parent_id);
        t = nodes.get(t.parent_id);
      }
    }
  }
  const tree = $("tree"),
    query = $("filter").value.toLowerCase().trim();
  const visible = new Set();
  if (query) {
    for (const t of rows)
      if ((t.title + " " + t.id).toLowerCase().includes(query)) {
        let node = t;
        while (node && !visible.has(node.id)) {
          visible.add(node.id);
          node = nodes.get(node.parent_id);
        }
      }
  }
  tree.replaceChildren();
  $("tree-count").textContent = rows.length + " 个任务";
  $("fold").disabled = !children.size;
  const unfolded = [...children.keys()].every((id) => !state.collapsed.has(id));
  $("fold").textContent = unfolded ? "折叠全部" : "展开全部";
  $("fold").onclick = () => {
    state.collapsed = new Set(unfolded ? children.keys() : []);
    renderTree(false);
  };
  function branch(t, depth) {
    if (query && !visible.has(t.id)) return;
    const row = el("div", null, "tree-row");
    row.dataset.task = t.id;
    const ownStep = activity.own.get(t.id) || 0, childStep = descendantStep.get(t.id);
    const ownHeat = heatBand(ownStep, activity.lastStep);
    const childHeat = heatBand(childStep, activity.lastStep);
    const hints = [];
    if (ownHeat) {
      row.dataset.heat = ownHeat;
      hints.push("此任务有变更：" + heatAge[ownHeat]);
    }
    if (childStep > ownStep && childHeat && childHeat !== ownHeat) {
      row.dataset.descendantHeat = childHeat;
      hints.push("下级任务有变更：" + heatAge[childHeat]);
    }
    const kind = impacts.get(t.id);
    if (kind) {
      row.dataset.impact = kind;
      row.classList.add(kind === "path" ? "traced" : "affected");
    }
    if (state.task === t.id) row.classList.add("chosen");
    row.style.setProperty("--depth", String(Math.min(depth, 10)));
    const kids = children.get(t.id) || [],
      open = query || !state.collapsed.has(t.id);
    if (kids.length) {
      const fold = button(
        open ? "▾" : "▸",
        () => {
          if (open) state.collapsed.add(t.id);
          else state.collapsed.delete(t.id);
          renderTree(false);
        },
        "fold",
      );
      fold.setAttribute("aria-expanded", String(Boolean(open)));
      const descendantHint = row.dataset.descendantHeat ? "，下级任务有变更：" + heatAge[childHeat] : "";
      fold.setAttribute("aria-label", (open ? "折叠" : "展开") + t.title + descendantHint);
      row.append(fold);
    } else row.append(el("span", "·", "leaf"));
    const item = button(
      t.title,
      () => {
        state.task = t.id;
        state.manualCopyTask = null;
        renderTree(false);
        void copyTaskCommand(t.id);
      },
      "tree-title",
    );
    item.append(el("code", t.id, "tree-task-id"));
    item.setAttribute("aria-label", t.title);
    item.setAttribute("aria-pressed", String(state.task === t.id));
    item.title = "复制拉取命令 · " + t.id;
    if (hints.length) row.title = hints.join("。");
    item.setAttribute("aria-description", ["编号 " + t.id, "选择并复制拉取命令", ...hints].join("。"));
    row.append(item);
    if (ownHeat === "current") row.append(el("small", currentLabel, "heat-label"));
    if (impacts.has(t.id))
      row.append(el("small", kindName(impacts.get(t.id)), "impact"));
    tree.append(row);
    if (open) for (const kid of kids) branch(kid, depth + 1);
  }
  for (const t of root) branch(t, 0);
  if (!tree.childElementCount)
    tree.append(
      el("p", query ? "没有匹配的任务" : "此时尚无任务记录", "empty"),
    );
  const box = $("node-detail"),
    selected = nodes.get(state.task);
  box.replaceChildren();
  box.hidden = !selected;
  if (!selected) return;
  box.append(
    el("h3", selected.title),
    el("p", selected.id + " · 版本 " + selected.version, "meta"),
  );
  if (state.manualCopyTask === selected.id) {
    const input = el("input");
    input.id = "manual-task-command";
    input.readOnly = true;
    input.setAttribute("aria-label", "手动复制拉取命令");
    input.value = taskCommand(selected.id);
    box.append(input);
  }
  const changes = all("events").filter(
    (e) =>
      e.task_id === selected.id &&
      eventVisible(e, state.time),
  );
  const history = el("details");
  history.open = true;
  history.append(el("summary", "事件时间线 · " + changes.length));
  for (const event of [...changes].reverse()) {
    const card = el("div", null, "history");
    card.append(
      el("small", kindName(event.kind) + " · " + date(event.created)),
      el("p", event.body),
    );
    for (const s of all("sources").filter((s) => s.event_id === event.id))
      card.append(linkMessage(s.message_id));
    appendEvidence(card, event);
    history.append(card);
  }
  box.append(history);
  box.append(
    button("查看任务详情", () => openTask(selected.id, state.time), "link"),
  );
}
function taskCommand(id) {
  return "daisy拉取任务 Task " + id;
}

async function copyTaskCommand(id) {
  const epoch = state.projectEpoch;
  try {
    await navigator.clipboard.writeText(taskCommand(id));
    if (epoch === state.projectEpoch && state.task === id) notice("已复制拉取命令");
  } catch {
    if (epoch !== state.projectEpoch || state.task !== id) return;
    state.manualCopyTask = id;
    renderTree(false);
    const input = $("manual-task-command");
    if (input) {
      input.focus();
      input.select();
      notice("请选择复制，或按 Ctrl+C / ⌘C 复制拉取命令。");
    }
  }
}

function kindName(k) {
  return (
    {
      create: "新建",
      follow: "跟进",
      correct: "更正",
      reuse: "沿用",
      path: "路径",
    }[k] || k
  );
}
function receiptScope(receipt) {
  // A receipt describes the whole ledger at commit time, independent of the message cursor.
  return receipt?.created == null ? null : { time: receipt.created };
}
function openTask(id, at = null) {
  state.dialogTask = id;
  state.dialogTime = at;
  const task = scopeTasks(at).find((x) => x.id === id);
  if (!task) return;
  const box = $("task-content");
  box.replaceChildren();
  if (at != null)
    box.append(button("查看最新任务详情", () => openTask(id, null), "link"));
  taskDetail(box, task, at);
  $("task-dialog").dataset.task = id;
  if (!$("task-dialog").open) $("task-dialog").showModal();
}
function linkTask(id, at = null) {
  const atTask = scopeTasks(at).find((t) => t.id === id);
  return button(
    atTask ? label(atTask) : id,
    () => {
      if ($("task-dialog").open) {
        openTask(id, at);
        return;
      }
      let tree = scopeTasks(state.time);
      if (!tree.some((t) => t.id === id)) {
        $("tree-time").value = "latest";
        state.time = null;
        state.beforeRun = null;
        tree = scopeTasks(null);
      }
      state.task = id;
      const parents = new Map(tree.map((t) => [t.id, t.parent_id]));
      for (let parent = parents.get(id); parent; parent = parents.get(parent))
        state.collapsed.delete(parent);
      renderTree(false);
      setPane("tree");
      const row = [...$("tree").querySelectorAll("[data-task]")].find(
        (node) => node.dataset.task === id,
      );
      if (row) row.scrollIntoView({ block: "nearest" });
    },
    "link",
  );
}
function linkMessage(id) {
  const msg = sourceMessage(id);
  const node = button(
    msg ? (msg.text || id).slice(0, 110) : id,
    () => {
      if ($("task-dialog").open) $("task-dialog").close();
      const owner = index.membership.get(id);
      navigate(id, owner ? "batch" : "message", owner?.id, true);
      setPane("chat");
    },
    "link",
  );
  node.dataset.message = id;
  return node;
}
function renderMessages(reveal) {
  const message = sourceMessage(state.focus),
    key = message ? topicKey(message) : null;
  const list = $("messages");
  list.replaceChildren();
  const rows = index.topics.get(key) || [];
  $("thread").value = key || "";
  $("chat-count").textContent = rows.length + " 条话题原文";
  let oldDay = "",
    chosen;
  for (const m of rows) {
    const day = dayOf(m);
    if (day !== oldDay) {
      list.append(el("p", day, "daymark"));
      oldDay = day;
    }
    const on = m.id === state.focus;
    const node = button(
      "",
      () => {
        navigate(m.id, state.mode, null, true);
        setPane("record");
      },
      "bubble" + (on ? " current" : ""),
    );
    node.dataset.message = m.id;
    node.setAttribute("aria-current", String(on));
    const head = el("div", null, "bubble-head");
    head.append(
      personLabel("b", m, m.sender),
      el("small", date(m.platform_ts || m.received)),
    );
    node.append(head);
    const reply = sourceMessage(m.reply_to);
    if (reply)
      node.append(
        el("span", "回复 · " + (reply.text || reply.id).slice(0, 80), "quote"),
      );
    node.append(el("span", m.text || "（无文本）", "bubble-text"));
    if (index.anchors.has(m.id)) node.append(el("small", "唤醒", "badge"));
    list.append(node);
    if (on) chosen = node;
  }
  if (!rows.length) list.append(el("p", "此时尚未选中原始消息", "empty"));
  if (reveal && chosen)
    requestAnimationFrame(() => {
      if (chosen.isConnected && list.clientHeight)
        list.scrollTop +=
          chosen.getBoundingClientRect().top -
          list.getBoundingClientRect().top -
          (list.clientHeight - chosen.offsetHeight) / 2;
    });
}
function render(reveal = false) {
  if (!state.data) return;
  if (!state.initial && !sourceMessage(state.focus)) {
    const first = steps()[0] || all("messages")[0]?.id;
    if (first) {
      state.focus = first;
      state.cursor = first;
      state.wholeBatch = index.anchors.has(first);
      if (!index.anchors.has(first)) state.mode = "message";
    } else state.initial = true;
    reveal = true;
  }
  const options = steps(),
    i = state.initial ? 0 : options.indexOf(state.cursor) + 1,
    msg = sourceMessage(state.focus);
  const own = msg && index.membership.get(msg.id);
  state.time = historyCutoff();
  $("mode-batch").setAttribute("aria-pressed", String(state.mode === "batch"));
  $("mode-message").setAttribute(
    "aria-pressed",
    String(state.mode === "message"),
  );
  $("mode-batch").disabled = !all("batches").length;
  $("mode-message").disabled = !all("messages").length;
  $("counter").textContent =
    i === 0
      ? "回放初态"
      : (state.mode === "batch" ? "唤醒批 " : "消息 ") +
        i +
        " / " +
        options.length;
  $("prev").disabled = i === 0;
  $("next").disabled = i >= options.length;
  $("scrub").max = String(options.length);
  $("scrub").value = String(i);
  $("scrub").disabled = !options.length;
  $("day").value = dayOf(sourceMessage(state.cursor));
  $("position").textContent = state.initial
    ? "初始树"
    : "消息 #" + sourceMessage(state.cursor)?.seq;
  $("record-count").textContent = msg ? "当前原文 #" + msg.seq : "回放初态";
  renderTree(reveal);
  renderMessages(reveal);
  const detail = $("detail");
  detail.replaceChildren();
  detail.dataset.message = msg?.id || "";
  detail.dataset.batch = own?.id || "";
  if (!msg) {
    detail.append(el("p", "选择一步回放以查看原文与处置。", "empty"));
  } else {
    inspectMessage(detail, msg, own);
    if (relevant(own)) batchDetail(detail, own);
    notes(detail, "message", msg.id);
  }
  if (reveal) detail.scrollTop = 0;
  if ($("task-dialog").open && state.dialogTask)
    openTask(state.dialogTask, state.dialogTime);
}
function inspectMessage(parent, msg, batch) {
  const fold = el("details");
  fold.append(
    el("summary", "原文与消息标识"),
    el("p", msg.text, "original"),
    el("p", msg.id + " · " + date(msg.platform_ts || msg.received), "meta"),
  );
  const sender = el("p", "发送者 ", "meta");
  sender.append(personLabel("span", msg, msg.sender));
  fold.append(sender);
  if (msg.mentions?.length) {
    const mentions = el("p", "提及 ", "meta");
    msg.mentions.forEach((id, i) => {
      if (i) mentions.append("、");
      mentions.append("@", personLabel("span", msg, id));
    });
    fold.append(mentions);
  }
  parent.append(fold);
  if (!batch) {
    parent.append(el("h3", "本步没有终态处置"));
    return;
  }
  if (!relevant(batch)) {
    parent.append(
      el("h3", "截至本步尚待判断"),
      button(
        "查看后续处置批",
        () => navigate(msg.id, "batch", batch.id, true),
        "link",
      ),
    );
    return;
  }
  const active = activeFor(batch),
    receipt = all("receipts").find((r) => r.run_id === active?.id);
  const disposition = receipt?.dispositions.find(
    (d) => d.message_id === msg.id,
  );
  const actions = focusedActions(batch);
  parent.append(
    el(
      "h3",
      !disposition
        ? "等待处置"
        : disposition.noop
          ? "本条处置 · 略过"
          : "本条处置 · 已登记",
    ),
  );
  if (disposition?.noop) parent.append(el("p", disposition.noop, "note"));
  for (const act of actions) {
    const card = el("div", null, "history");
    card.append(
      el("small", kindName(act.kind)),
      linkTask(act.task_id, receiptScope(receipt)),
    );
    const event = byId("events", act.event_id);
    if (event) card.append(el("p", event.body));
    for (const s of all("sources").filter((s) => s.event_id === act.event_id))
      card.append(linkMessage(s.message_id));
    parent.append(card);
  }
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
function appendEvidence(card, event) {
  for (const item of event.evidence || []) {
    const evidence = el("p", "依据 · " + (item.label || item.kind) + " ", "meta");
    evidence.append(el("code", item.ref));
    card.append(evidence);
  }
}
function taskDetail(parent, row, asOf = null) {
  parent.append(
    el("h2", label(row)),
    el(
      "p",
      row.id + " · 版本 " + row.version + " · " + (row.status || "—"),
      "meta",
    ),
  );
  if (asOf !== null) parent.append(el("p", "历史时点 " + date(asOf.time), "pill"));
  if (row.parent_id) {
    const p = el("p", "父任务 ");
    p.append(linkTask(row.parent_id, asOf));
    parent.append(p);
  }
  if (row.goal) section(parent, "任务目标").append(el("p", row.goal));
  if (row.acceptance) section(parent, "验收条件").append(el("p", row.acceptance));
  if (row.agent_sources?.length) {
    const sources = section(parent, "办理来源");
    for (const source of row.agent_sources) {
      const entry = el("p", source.source_agent + " · ");
      entry.append(el("code", source.session_id));
      sources.append(entry);
    }
  }
  const events = section(parent, "事件与原话");
  const relevant = all("events").filter(
    (e) => e.task_id === row.id && eventVisible(e, asOf),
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
    appendEvidence(card, ev);
    if (ev.supersedes) card.append(el("small", "更正自 " + ev.supersedes));
    if (asOf === null && can("corrections"))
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
  if (asOf === null) {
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
  const runs = runsFor(row);
  const active = activeFor(row);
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
            $("tree-time").value = "history";
            state.beforeRun = { time: active.started, beforeRun: active.id };
            state.time = state.beforeRun;
            renderTree(false);
            setPane("tree");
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
            linkTask(a.task_id, receiptScope(receipt)),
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
      const oldTask = byId("tasks", state.dialogTask);
      try {
        await refresh();
        const newest = byId("tasks", state.dialogTask);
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
  refresh({ loadNames: true })
    .then(() => notice("已刷新"))
    .catch((e) => notice(e.message, true));
function resetView() {
  ++state.projectEpoch;
  state.dispatcher = null;
  state.snapshotRevision = null;
  state.dispatcherBusy = false;
  state.awaitingStep = false;
  renderDispatcher();
  state.data = null;
  state.mode = "batch";
  state.cursor = null;
  state.focus = null;
  state.task = null;
  state.run = null;
  state.time = null;
  state.beforeRun = null;
  state.initial = false;
  state.dialogTask = null;
  state.topicMemory.clear();
  state.displayNames.clear();
  state.manualCopyTask = null;
  state.collapsed.clear();
  $("message-search").value = "";
  searchMessages();
  $("filter").value = "";
  $("tree-time").value = "history";
  setPane("chat");
  for (const id of [
    "tree",
    "messages",
    "detail",
    "node-detail",
    "task-content",
    "notes-content",
    "thread",
  ])
    $(id).replaceChildren();
  for (const id of ["task-dialog", "notes-dialog", "dialog", "debug-dialog"])
    if ($(id).open) $(id).close();
}
$("exit").onclick = () => {
  state.clock++;
  state.token = "";
  resetView();
  $("workspace").hidden = true;
  $("tools").hidden = true;
  $("login").hidden = false;
  notice("");
};
$("project").onchange = () => {
  state.project = $("project").value;
  resetView();
  refresh({ loadNames: true }).catch((e) => notice(e.message, true));
};
$("filter").oninput = () => renderTree(false);
$("tree-time").onchange = () => {
  state.beforeRun = null;
  state.time = historyCutoff();
  renderTree(false);
};
function searchMessages() {
  const query = $("message-search").value.trim().toLowerCase(),
    box = $("search-results");
  box.replaceChildren();
  box.hidden = !query;
  if (!query) return;
  const matches = all("messages").filter((m) =>
    [m.text, m.id, m.platform_id].some((v) =>
      (v || "").toLowerCase().includes(query),
    ),
  );
  box.append(
    el(
      "p",
      matches.length +
        " 条匹配原文" +
        (matches.length > 60 ? " · 显示前 60 条" : ""),
      "meta",
    ),
  );
  for (const m of matches.slice(0, 60)) {
    const b = button(
      "#" + m.seq + " · " + (m.text || m.id).slice(0, 95),
      () => {
        $("message-search").value = "";
        searchMessages();
        const batch = index.membership.get(m.id);
        navigate(m.id, batch ? "batch" : "message", batch?.id, true);
        setPane("record");
      },
      "match",
    );
    box.append(b);
  }
}
$("message-search").oninput = searchMessages;
$("thread").onchange = () => {
  const key = $("thread").value,
    group = index.topics.get(key) || [];
  const previous = sourceMessage(state.topicMemory.get(key));
  const root = group.find(
    (m) => m.topic_id && (m.id === m.topic_id || m.platform_id === m.topic_id),
  );
  if (group.length) navigate((previous || root || group[0]).id, "message");
};
$("close-task").onclick = () => $("task-dialog").close();
$("close-notes").onclick = () => $("notes-dialog").close();
$("saved").onclick = () => {
  const box = $("notes-content");
  box.replaceChildren();
  for (const n of [...all("notes")].reverse()) {
    const card = el("div", null, "note");
    card.append(el("p", n.body), el("small", date(n.created)));
    const goto = () => {
      if (n.kind === "task") openTask(n.target_id, null);
      else if (n.kind === "message") navigate(n.target_id, "message");
      else if (n.kind === "batch") {
        const b = byId("batches", n.target_id);
        if (b) navigate(b.anchor, "batch");
      }
    };
    if (["task", "message", "batch"].includes(n.kind))
      card.append(
        button(
          "打开关联记录",
          () => {
            $("notes-dialog").close();
            goto();
          },
          "link",
        ),
      );
    box.append(card);
  }
  if (!box.childElementCount) box.append(el("p", "暂无备注", "empty"));
  $("notes-dialog").showModal();
};
$("mode-batch").onclick = () => changeMode("batch");
$("mode-message").onclick = () => changeMode("message");
$("start").onclick = () => jump(0);
$("end").onclick = () => jump(steps().length);
$("prev").onclick = () => jump(Number($("scrub").value) - 1);
$("next").onclick = () => jump(Number($("scrub").value) + 1);
$("scrub").oninput = () => jump(Number($("scrub").value));
$("day").onchange = () => {
  const d = $("day").value,
    id = steps().find((id) => dayOf(sourceMessage(id)) === d);
  if (id) navigate(id);
  else {
    notice("所选日期没有对应的回放步骤");
    $("day").value = dayOf(sourceMessage(state.cursor));
  }
};
for (const b of document.querySelectorAll(".mobile-tabs button"))
  b.onclick = () => setPane(b.dataset.pane);
document.addEventListener("keydown", (ev) => {
  if (
    !state.data ||
    document.querySelector("dialog[open]") ||
    ev.target.closest("input,select,textarea,[contenteditable]")
  )
    return;
  const id = { ArrowLeft: "prev", ArrowRight: "next" }[ev.key];
  if (id && !$(id).disabled) {
    ev.preventDefault();
    $(id).click();
  }
});
setPane("chat");
