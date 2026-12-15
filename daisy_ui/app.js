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
  dialogTask: null,
  dialogTime: null,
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
function timestamp(value) {
  if (typeof value !== "number" && (typeof value !== "string" || !value.trim())) return null;
  const n = Number(value);
  const ms = Number.isFinite(n) ? (n < 1e11 ? n * 1000 : n) : Date.parse(value);
  const d = new Date(ms);
  return ms > 0 && Number.isFinite(d.getTime()) ? d : null;
}
function date(value) {
  const d = value instanceof Date ? value : timestamp(value);
  return d ? d.toLocaleString("zh-CN", { hour12: false, timeZone: "Asia/Shanghai" }) : "—";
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
  const enteringProject = !state.data;
  const oldSteps = steps();
  const atLatestEnd = followLatest && !document.querySelector("dialog[open]") && $("tree-time").value === "latest" &&
    (!oldSteps.length || (!state.initial && state.cursor === oldSteps.at(-1)));
  state.data = data;
  if (Array.isArray(data.display_names)) state.displayNames = displayNameMap(data.display_names);
  state.dispatcher = dispatcher;
  state.snapshotRevision = revision;
  renderDispatcher();
  rebuildIndex();
  if (enteringProject) $("tree-time").value = "latest";
  if (enteringProject || atLatestEnd) {
    if (!all("batches").length && all("messages").length) state.mode = "message";
    jump(steps().length);
  } else render();
  if (!Array.isArray(data.display_names) && loadNames && data.messages?.some(m => m.sender || m.mentions?.length))
    void loadDisplayNames();
}
function renderEntries(settings, locked) {
  const select = $("dispatcher-runtime");
  const entries = settings?.entries || [];
  const selected = settings?.runtime || "";
  const unavailable = selected && !entries.includes(selected);
  // Avoid disturbing an open menu on each status poll.
  const key = JSON.stringify([entries, unavailable ? selected : null]);
  if (select.dataset.options !== key) {
    const options = [new Option("跟随本机默认", ""), ...entries.map(name => new Option(name, name))];
    if (unavailable) {
      const previous = new Option(selected, selected);
      previous.disabled = true;
      options.push(previous);
    }
    select.replaceChildren(...options);
    select.dataset.options = key;
  }
  if (select.value !== selected) select.value = selected;
  select.disabled = locked || (!entries.length && !selected);
  const hint = $("entry-state");
  const text = unavailable ? "当前入口暂不可选，可切换或恢复本机默认。"
    : entries.length ? "" : "入口暂不可选，等待调度器上报。";
  if (hint.textContent !== text) hint.textContent = text;
  hint.hidden = !text;
}

function renderDispatcher() {
  const settings = state.dispatcher;
  $("dispatcher-controls").hidden = !settings?.can_write;
  $("debug-toggle").setAttribute("aria-checked", String(!!settings?.debug_enabled));
  $("debug-toggle").disabled = !settings?.can_write || state.dispatcherBusy;
  $("debug-settings").hidden = !settings?.can_write || !settings.debug_enabled;
  const locked = !settings?.debug_enabled || !settings?.can_write || state.dispatcherBusy;
  renderEntries(settings, locked);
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
    if ("runtime" in change) {
      notice(change.runtime ? "已保存入口，下次领取生效。" : "下次领取将使用本机默认入口。");
    } else notice(message[change.action] || "已更新项目 Debug 模式。");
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
    "开启后可以为「" + projectName + "」切换 Agent 入口、控制实际队列。播放或单步会让 dispatcher 领取工作，可能产生模型用量。";
  $("debug-dialog").showModal();
};
$("debug-cancel").onclick = () => $("debug-dialog").close();
$("debug-confirm").onclick = () => {
  $("debug-dialog").close();
  updateDispatcher({ debug_enabled: true });
};
$("dispatcher-runtime").onchange = (event) => {
  updateDispatcher({ runtime: event.target.value || null }, true);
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
  index.eventRuns = new Map();
  for (const receipt of receipts.values()) {
    for (const action of receipt.actions || []) {
      if (action.kind !== "reuse" && action.event_id)
        index.eventRuns.set(action.event_id, receipt.run_id);
    }
  }
  index.eventSources = new Map();
  for (const { event_id, message_id } of all("sources")) {
    if (!index.eventSources.has(event_id)) index.eventSources.set(event_id, []);
    index.eventSources.get(event_id).push(message_id);
  }
  index.replacements = new Map(all("events").filter(e => e.supersedes).map(e => [e.supersedes, e]));
  index.fragments = new Map();
  const groups = new Map();
  for (const f of all("fragments")) {
    if (!index.fragments.has(f.event_id)) index.fragments.set(f.event_id, []);
    index.fragments.get(f.event_id).push(f);
    if (!groups.has(f.group_id)) groups.set(f.group_id, []);
    groups.get(f.group_id).push(f);
  }
  // Audit the entire instruction, including outputs that were literal extracts.
  index.rewrites = [...groups.values()].filter(group => group.some(f => f.mode === "rewrite"))
    .sort((a, b) => index.events.get(b[0].event_id).seq - index.events.get(a[0].event_id).seq);
  if ($("rewrite-dialog").open) renderRewrites();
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
function navigate(id, mode = state.mode, batchId = null, focusMember = false, runId = null) {
  const msg = sourceMessage(id);
  if (!msg) return;
  state.beforeRun = null;
  const own = index.membership.get(id);
  const batch = batchId ? byId("batches", batchId) : own;
  const nextMode = mode === "batch" && batch ? "batch" : "message";
  const cursor = nextMode === "batch" ? batch.anchor : id;
  if (runId || batch?.id !== index.membership.get(state.focus)?.id) state.run = runId;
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
  return timestamp(m?.platform_ts) || timestamp(m?.received);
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
  const run = index.eventRuns.get(event.id);
  if (scope.beforeRun) return run !== scope.beforeRun;
  // Work in another topic can finish ahead of this cursor's own batch.
  return scope.seq == null || (index.runAnchors.get(run) ?? -Infinity) <= scope.seq;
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
function activeFor(b, runs = runsFor(b)) {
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
    const run = index.eventRuns.get(event.id);
    const key = run || event.id;
    if (!steps.has(key)) {
      steps.set(key, steps.size + 1);
      lastRun = run;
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
        const previous = tree.querySelector(".tree-row.chosen");
        previous?.classList.remove("chosen");
        previous?.querySelector(".tree-title").setAttribute("aria-pressed", "false");
        state.task = t.id;
        row.classList.add("chosen");
        item.setAttribute("aria-pressed", "true");
        openTask(t.id);
      },
      "tree-title",
    );
    item.append(el("code", t.id, "tree-task-id"));
    item.setAttribute("aria-label", t.title);
    item.setAttribute("aria-pressed", String(state.task === t.id));
    item.title = "打开任务详情 · " + t.id;
    item.setAttribute("aria-haspopup", "dialog");
    if (hints.length) row.title = hints.join("。");
    item.setAttribute("aria-description", ["编号 " + t.id, "查看任务详情", ...hints].join("。"));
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
}
function taskCommand(project, id) {
  // Match the percent-encoded path segments returned by developer.task_uri.
  const segment = value => encodeURIComponent(value).replace(/[!'()*]/g, c => "%" + c.charCodeAt(0).toString(16).toUpperCase());
  const uri = "daisy://projects/" + segment(project) + "/tasks/" + segment(id);
  return "请通过已连接的 Daisy MCP 先读取 skill://daisy-developer/SKILL.md，仅拉取并概述以下任务。保持只读，不执行任务、不关联会话、不写入记录、不发送消息。任务 URI 为 " + uri;
}

async function copyTaskCommand(id) {
  const epoch = state.projectEpoch;
  const command = taskCommand(state.project, id);
  const stillOpen = () => $("task-dialog").open && state.dialogTask === id && state.projectEpoch === epoch;
  const status = $("task-copy-status");
  try {
    await navigator.clipboard.writeText(command);
    if (stillOpen()) status.textContent = "已复制提示词";
  } catch {
    if (!stillOpen()) return;
    const input = el("input");
    input.id = "manual-task-command";
    input.readOnly = true;
    input.value = command;
    input.setAttribute("aria-label", "手动复制拉取命令");
    status.replaceChildren("请手动复制提示词（Ctrl+C / ⌘C）", input);
    input.focus();
    input.select();
  }
}
$("copy-task").onclick = () => copyTaskCommand(state.dialogTask);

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
  const task = scopeTasks(at).find((row) => row.id === id);
  if (!task) return;
  const dialog = $("task-dialog");
  state.dialogTask = id;
  state.dialogTime = at;
  dialog.dataset.task = id;
  $("task-copy-status").replaceChildren();
  renderTaskDialog(task);
  if (!dialog.open) dialog.showModal();
  selectDetailTab(dialog, "task-content", true);
  $("task-content").scrollTop = 0;
  $("task-sessions").scrollTop = 0;
}

function renderTaskDialog(task = scopeTasks(state.dialogTime).find((row) => row.id === state.dialogTask)) {
  if (!task) return;
  $("task-heading").textContent = label(task);
  const timeline = $("task-content");
  timeline.replaceChildren();
  if (state.dialogTime != null)
    timeline.append(button("查看最新任务详情", () => openTask(task.id), "link"));
  taskDetail(timeline, task, state.dialogTime);
  const sessions = $("task-sessions");
  sessions.replaceChildren();
  for (const source of task.agent_sources || []) {
    const card = el("div", null, "history");
    card.append(el("strong", source.source_agent), el("p", source.session_id, "original"));
    const details = [source.actor, source.created != null ? "关联于 " + date(source.created) : null];
    card.append(el("small", details.filter(Boolean).join(" · "), "meta"));
    sessions.append(card);
  }
  if (!sessions.childElementCount) sessions.append(el("p", "暂无关联会话", "empty"));
}

function linkTask(id, at = null) {
  const task = scopeTasks(at).find((row) => row.id === id);
  const node = button(task ? label(task) : id, () => openTask(id, at), "link");
  node.setAttribute("aria-haspopup", "dialog");
  return node;
}

function selectDetailTab(dialog, panelId, focus = false) {
  for (const tab of dialog.querySelectorAll('[role="tab"]')) {
    const panel = $(tab.getAttribute("aria-controls"));
    const selected = panel.id === panelId;
    tab.setAttribute("aria-selected", String(selected));
    tab.tabIndex = selected ? 0 : -1;
    panel.hidden = !selected;
    if (selected && focus) tab.focus();
  }
}

for (const dialog of document.querySelectorAll(".detail-dialog")) {
  // A selection or scrollbar drag starting inside the panel must not dismiss it.
  function onBackdrop(event) {
    if (event.target !== dialog) return false;
    const { left, top, right, bottom } = dialog.getBoundingClientRect();
    return event.clientX < left || event.clientX >= right || event.clientY < top || event.clientY >= bottom;
  }
  let pressedOutside = false;
  dialog.addEventListener("pointerdown", event => {
    pressedOutside = event.button === 0 && onBackdrop(event);
  });
  dialog.addEventListener("click", event => {
    if (pressedOutside && onBackdrop(event)) dialog.close();
    pressedOutside = false;
  });

  const tabs = [...dialog.querySelectorAll('[role="tab"]')];
  for (const [i, tab] of tabs.entries()) {
    tab.onclick = () => selectDetailTab(dialog, tab.getAttribute("aria-controls"));
    tab.onkeydown = (event) => {
      const next = {
        ArrowLeft: (i + tabs.length - 1) % tabs.length,
        ArrowRight: (i + 1) % tabs.length,
        Home: 0,
        End: tabs.length - 1,
      }[event.key];
      if (next == null) return;
      event.preventDefault();
      selectDetailTab(dialog, tabs[next].getAttribute("aria-controls"), true);
    };
  }
}

function openMessage(id, mode = "batch", panelId = "message-task", runId = null) {
  if (!sourceMessage(id)) return;
  if ($("task-dialog").open) $("task-dialog").close();
  const dialog = $("message-dialog");
  setPane("chat");
  navigate(id, mode, null, true, runId);
  if (!dialog.open) {
    renderMessageDialog();
    $("messages").querySelector('[aria-current="true"]')?.focus({ preventScroll: true });
    dialog.showModal();
  }
  selectDetailTab(dialog, panelId, true);
  $(panelId).scrollTop = 0;
}

function messageButton(id, label, cls) {
  const node = button(label, () => openMessage(id), cls);
  node.dataset.message = id;
  node.setAttribute("aria-haspopup", "dialog");
  return node;
}
function linkMessage(id, fullText = false) {
  const text = sourceMessage(id)?.text || id;
  return messageButton(id, fullText ? text : text.slice(0, 110), "link");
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
      () => openMessage(m.id, state.mode),
      "bubble" + (on ? " current" : ""),
    );
    node.dataset.message = m.id;
    node.setAttribute("aria-current", String(on));
    node.setAttribute("aria-haspopup", "dialog");
    const head = el("div", null, "bubble-head");
    head.append(
      personLabel("b", m, m.sender),
      el("small", date(clockValue(m))),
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
    i = state.initial ? 0 : options.indexOf(state.cursor) + 1;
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
  const focused = document.activeElement;
  const focusedDialog = focused?.closest(".detail-dialog");
  renderTree(reveal);
  renderMessages(reveal);
  if ($("message-dialog").open) renderMessageDialog();
  if ($("task-dialog").open) renderTaskDialog();
  if (focusedDialog?.open && !focused.isConnected)
    focusedDialog.querySelector('[role="tab"][aria-selected="true"]')?.focus();
}

function renderMessageDialog() {
  const msg = sourceMessage(state.focus);
  if (!msg) {
    $("message-dialog").close();
    return;
  }
  const batch = index.membership.get(msg.id);
  const task = $("message-task"), members = $("batch-messages"), runs = $("batch-runs");
  $("message-dialog").dataset.message = msg.id;
  $("message-dialog").dataset.batch = batch?.id || "";
  $("message-heading").textContent = "消息 #" + msg.seq;
  for (const panel of [task, members, runs]) panel.replaceChildren();
  const runsForBatch = runsFor(batch);
  const active = activeFor(batch, runsForBatch);
  const receipt = all("receipts").find((row) => row.run_id === active?.id);
  if (runsForBatch.length > 1) {
    const runLabel = "所选运行 · " + (active.reason === "rerun" ? "人工重跑" : "首次处理") + " · " + date(active.created);
    task.append(el("p", runLabel, "meta"));
    members.append(el("p", runLabel, "meta"));
  }
  inspectMessage(task, msg, batch, receipt);
  task.append(originalMessage(msg));
  notes(task, "message", msg.id);
  if (batch) {
    if (!relevant(batch)) {
      for (const panel of [members, runs]) {
        const later = el("div", null, "note");
        later.append(el("p", "此批次在回放时点之后触发，以下为账本中的批次记录。"),
          button("跳到批次触发时点", () => navigate(msg.id, "batch", batch.id, true), "link"));
        panel.append(later);
      }
    }
    batchMessages(members, batch, receipt);
    batchDetail(runs, batch, runsForBatch, active, receipt);
  } else {
    members.append(el("p", "这条消息尚未归入批次", "empty"));
    runs.append(el("p", "这条消息暂无批次运行记录", "empty"));
  }
}
function originalMessage(msg) {
  const fold = el("details");
  fold.append(
    el("summary", "原文与消息标识"),
    el("p", msg.text, "original"),
    el("p", msg.id + " · " + date(clockValue(msg)), "meta"),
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
  return fold;
}

function inspectMessage(parent, msg, batch, receipt) {
  if (msg.reply_to_task_id) {
    const reply = section(parent, "回复关联的任务");
    reply.append(linkTask(msg.reply_to_task_id));
  }
  for (const edge of all("sources").filter((s) => s.message_id === msg.id)) {
    const event = index.events.get(edge.event_id);
    if (!event || event.origin === "dispatch" || !eventVisible(event, state.time)) continue;
    const item = el("div", null, "history");
    item.append(el("small", (event.origin === "work" ? "工作记录依据" : "关联事件") + " · " + date(event.created)),
      linkTask(event.task_id, { time: event.created }), el("p", event.body));
    parent.append(item);
  }
  if (!batch) {
    parent.append(el("p", "这条消息尚未归入批次", "muted"));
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
  const disposition = receipt?.dispositions?.find((d) => d.message_id === msg.id);
  const actions = (receipt?.actions || []).filter((action) => disposition?.actions?.includes(action.ref));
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
    for (const id of index.eventSources.get(act.event_id) || []) {
      const parts = messageFragments(act.event_id, id), message = sourceMessage(id);
      if (parts.length && message) {
        const content = fragmentText(message, parts);
        card.append(id === msg.id ? content : timelineMessage(message, content));
      } else card.append(linkMessage(id));
    }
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
function messageFragments(eventId, messageId) {
  return index.fragments.get(eventId)?.filter(f => f.message_id === messageId)
    .sort((a, b) => a.start - b.start) || [];
}
function highlightedSource(message, fragment, wholeGroup = false) {
  // Ledger offsets are Unicode code points. JS string indices count UTF-16 units.
  const chars = Array.from(message.text);
  const start = wholeGroup ? fragment.start : fragment.original_start ?? fragment.start;
  const end = wholeGroup ? fragment.end : fragment.original_end ?? fragment.end;
  const line = el("p", null, "original");
  line.append(chars.slice(0, start).join(""), el("mark", chars.slice(start, end).join("")),
    chars.slice(end).join(""));
  return line;
}
function fragmentText(message, parts) {
  const content = el("div");
  for (const part of parts) {
    if (part.mode === "rewrite") content.append(el("span", "拆分改写", "badge rewrite-label"));
    content.append(el("p", part.text || "（无文本）", "timeline-text"));
    if (part.mode === "original") continue;
    const fold = el("details", null, "fragment-source");
    fold.append(el("summary", "查看完整原文"));
    fold.ontoggle = () => {
      if (fold.open && !fold.querySelector("p")) fold.append(highlightedSource(message, part));
    };
    content.append(fold);
  }
  return content;
}
function timelineMessage(message, content) {
  const row = el("div", null, "timeline-message");
  const jump = messageButton(message.id, "", "message-jump");
  jump.title = "查看消息详情";
  jump.setAttribute("aria-label", "查看消息 #" + message.seq + " 详情");
  row.append(content, jump);
  return row;
}
function messageEvidence(id, label) {
  const message = sourceMessage(id);
  const text = el("p", label + (message?.text || id).slice(0, 110), "meta");
  return message ? timelineMessage(message, text) : text;
}
function appendEvidence(card, event) {
  const linked = new Set();
  for (const item of event.evidence || []) {
    const label = "依据 · " + (item.label || item.kind) + " ";
    if (item.kind === "message") {
      card.append(messageEvidence(item.ref, label));
      linked.add(item.ref);
    } else {
      const evidence = el("p", label, "meta");
      evidence.append(el("code", item.ref));
      card.append(evidence);
    }
  }
  for (const id of index.eventSources.get(event.id) || []) {
    if (linked.has(id)) continue;
    const parts = messageFragments(event.id, id), message = sourceMessage(id);
    if (parts.length && message) card.append(timelineMessage(message, fragmentText(message, parts)));
    else card.append(messageEvidence(id, "引用原文 · "));
  }
}
function timelineRows(taskId, scope) {
  const rows = [];
  for (const event of all("events")) {
    if (event.task_id !== taskId || !eventVisible(event, scope)) continue;
    const replacement = index.replacements.get(event.id);
    if (replacement && eventVisible(replacement, scope) &&
        (event.origin === "dispatch" || index.fragments.has(event.id))) continue;
    const sources = index.eventSources.get(event.id) || [];
    if (event.origin === "dispatch" && sources.length) {
      for (const id of sources) {
        const message = sourceMessage(id);
        rows.push({ event, id, message, time: clockValue(message) });
      }
    } else rows.push({ event, time: timestamp(event.created) });
  }
  return rows.sort((a, b) => (b.time?.getTime() ?? -Infinity) - (a.time?.getTime() ?? -Infinity)
    || b.event.seq - a.event.seq || (b.message?.seq ?? 0) - (a.message?.seq ?? 0));
}
function timelineCard(row, sessions) {
  const { event, message, time } = row;
  const card = el("div", null, "history timeline-entry");
  card.dataset.event = event.id;
  const header = el("div", null, "bubble-head");
  if (event.origin === "dispatch") {
    if (message) {
      header.append(personLabel("b", message, message.sender), el("small", date(time)));
      const parts = messageFragments(event.id, message.id);
      const content = fragmentText(message, parts.length ? parts : [{ mode: "original", text: message.text }]);
      content.prepend(header);
      card.append(timelineMessage(message, content));
    } else card.append(el("p", row.id ? "无法读取原文 · " + row.id : "没有关联原文", "muted"));
  } else {
    header.append(el("b", event.actor || "未知记录者"), el("small", "登记于 " + date(time)));
    const label = { work: "工作记录", subtask: "创建子任务", correction: "人工更正" }[event.origin];
    card.append(header, el("small", [label, event.kind].filter(Boolean).join(" · "), "meta"), el("p", event.body));
    const session = event.daisy_session_id && sessions?.find(s => s.daisy_session_id === event.daisy_session_id);
    if (session) card.append(el("small", session.source_agent + " · " + session.session_id, "meta"));
    appendEvidence(card, event);
  }
  if (event.supersedes) card.append(el("small", "更正自 " + event.supersedes));
  return card;
}
function taskDetail(parent, row, asOf = null) {
  parent.append(
    el("p", row.id + " · 版本 " + row.version + " · " + (row.status || "—"), "meta"),
    el("p", asOf === null ? "最新账本" : "历史时点 " + date(asOf.time), "pill"),
  );
  if (row.parent_id) {
    const p = el("p", "父任务 ");
    p.append(linkTask(row.parent_id, asOf));
    parent.append(p);
  }
  if (row.goal) section(parent, "任务目标").append(el("p", row.goal));
  if (row.acceptance) section(parent, "验收条件").append(el("p", row.acceptance));
  const events = section(parent, "事件与来源");
  const entries = timelineRows(row.id, asOf);
  const shownActions = new Set();
  for (const entry of entries) {
    const ev = entry.event;
    const card = timelineCard(entry, row.agent_sources);
    if (asOf === null && can("corrections") && !shownActions.has(ev.id)) {
      shownActions.add(ev.id);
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
                    sources: index.eventSources.get(ev.id) || [],
                  },
                  true,
                ),
            ),
          "link",
        ),
      );
    }
    events.append(card);
  }
  if (!entries.length) events.append(el("p", "该时点没有已登记事件", "muted"));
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
        "尝试 " + (index + 1) + " · 选定入口 " + (item.product || "未登记"),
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
      el("p", "启动上报　" + (item.session_started ? date(item.session_started) : "未登记"), "meta"),
    );
    if (item.exit_code != null)
      card.append(el("p", "退出码　" + item.exit_code, "meta"));
    box.append(card);
  }
}
function batchMessages(parent, batch, receipt) {
  const members = all("members").filter((m) => m.batch_id === batch.id)
    .sort((a, b) => a.position - b.position);
  parent.append(el("p", batch.id + " · " + members.length + " 条消息", "meta"));
  const dispositions = new Map(receipt?.dispositions?.map((d) => [d.message_id, d]));
  const actions = new Map(receipt?.actions?.map((a) => [a.ref, a]));
  for (const member of members) {
    const msg = sourceMessage(member.message_id);
    const item = el("div", null, "msg batch-message");
    if (msg) {
      const head = el("div", null, "bubble-head");
      head.append(personLabel("b", msg, msg.sender), el("small", date(clockValue(msg))));
      item.append(head);
    }
    if (member.message_id === state.focus) {
      item.dataset.current = "";
      item.append(el("small", "当前消息", "badge"));
    }
    item.append(linkMessage(member.message_id, true));
    const disposition = dispositions.get(member.message_id);
    if (!disposition) item.append(el("small", "等待处置"));
    else if (disposition.noop) item.append(el("p", "略过 · " + disposition.noop, "meta"));
    else {
      for (const ref of disposition.actions || []) {
        const action = actions.get(ref);
        if (action) item.append(el("small", kindName(action.kind) + " "), linkTask(action.task_id, receiptScope(receipt)));
      }
    }
    parent.append(item);
  }
}
function batchDetail(parent, row, runs, active, receipt) {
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
      $("batch-runs").querySelector("select").focus();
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
            $("message-dialog").close();
            renderTree(false);
            setPane("tree");
            $("tree-time").focus();
          },
          "link",
        ),
      );
    attemptDetails(parent, active.id);
  } else runBox.append(el("p", "没有处理记录", "muted"));
  if (!relevant(row)) return;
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
  state.dialogTime = null;
  state.collapsed.clear();
  $("message-search").value = "";
  $("rewrite-search").value = "";
  searchMessages();
  $("filter").value = "";
  setPane("chat");
  for (const id of [
    "tree",
    "messages",
    "message-task",
    "batch-messages",
    "batch-runs",
    "task-content",
    "task-sessions",
    "task-copy-status",
    "notes-content",
    "rewrite-content",
    "thread",
  ])
    $(id).replaceChildren();
  for (const id of ["task-dialog", "message-dialog", "notes-dialog", "rewrite-dialog", "dialog", "debug-dialog"])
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
        openMessage(m.id);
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
$("close-message").onclick = () => $("message-dialog").close();
$("close-task").onclick = () => $("task-dialog").close();
$("close-notes").onclick = () => $("notes-dialog").close();
for (const id of ["message-dialog", "task-dialog"]) {
  $(id).addEventListener("close", () => {
    if ($("workspace").hidden || document.activeElement !== document.body) return;
    const openDialog = document.querySelector("dialog[open]");
    if (openDialog) {
      openDialog.querySelector('[role="tab"][aria-selected="true"]')?.focus();
      return;
    }
    const selector = id === "message-dialog" ? '#messages [aria-current="true"]' : '#tree .tree-row.chosen .tree-title';
    document.querySelector(selector)?.focus({ preventScroll: true });
  });
}
function rewriteOutput(part, task) {
  const event = index.events.get(part.event_id);
  const next = index.replacements.get(event.id);
  const row = el("div", null, next ? "history replaced" : "history");
  const target = el("div", null, "row");
  const openEvent = (e) => {
    openTask(e.task_id, { time: e.created });
    const entry = [...$("task-content").querySelectorAll(".timeline-entry")].find(x => x.dataset.event === e.id);
    entry?.scrollIntoView({ block: "center" });
  };
  const rewritten = part.mode === "rewrite";
  target.append(el("span", rewritten ? "改写" : "原文", rewritten ? "badge rewrite-label" : "badge"),
    button(label(task), () => openEvent(event), "link"),
    el("small", event.origin === "correction" ? "人工更正" : kindName(event.kind)));
  if (next) target.append(button("已更正 · 查看后续", () => openEvent(next), "link"));
  else target.append(el("small", "当前有效"));
  row.append(target, el("p", part.text), el("small", event.id + " · " + date(event.created)));
  return row;
}
function renderRewrites() {
  const box = $("rewrite-content");
  const tasks = new Map(all("tasks").map(t => [t.id, t]));
  const query = $("rewrite-search").value.trim().toLowerCase();
  const results = document.createDocumentFragment();
  let count = 0;
  for (const group of index.rewrites) {
    const first = group[0], message = sourceMessage(first.message_id);
    const taskFor = (part) => tasks.get(index.events.get(part.event_id).task_id);
    if (query) {
      const fields = [message.text, message.id, ...group.flatMap(f => [f.text, label(taskFor(f)), taskFor(f)?.id])];
      if (!fields.some(value => value?.toLowerCase().includes(query))) continue;
    }
    count++;
    const card = el("section", null, "rewrite-group");
    const heading = el("div", null, "row");
    const runId = index.eventRuns.get(first.event_id);
    heading.append(el("h3", "消息 #" + message.seq), personLabel("b", message, message.sender),
      el("small", date(clockValue(message))), messageButton(message.id, "查看会话", "link"));
    if (runId) heading.append(button("批次与运行", () => openMessage(message.id, "batch", "batch-runs", runId), "link"));
    const original = highlightedSource(message, first, true);
    original.classList.add("rewrite-input");
    card.append(heading, original);
    for (const part of group) card.append(rewriteOutput(part, taskFor(part)));
    results.append(card);
  }
  $("rewrite-count").textContent = count + " / " + index.rewrites.length + " 组";
  if (!count) results.append(el("p", query ? "没有匹配的记录" : "本项目暂无拆分改写", "empty"));
  box.replaceChildren(results);
}
$("rewrites").onclick = () => {
  $("rewrite-search").value = "";
  renderRewrites();
  $("rewrite-dialog").showModal();
  $("rewrite-search").focus();
  $("rewrite-content").scrollTop = 0;
};
$("rewrite-search").oninput = renderRewrites;
$("close-rewrites").onclick = () => $("rewrite-dialog").close();
$("saved").onclick = () => {
  const box = $("notes-content");
  box.replaceChildren();
  for (const n of [...all("notes")].reverse()) {
    const card = el("div", null, "note");
    card.append(el("p", n.body), el("small", date(n.created)));
    const goto = () => {
      if (n.kind === "task") openTask(n.target_id, null);
      else if (n.kind === "message") openMessage(n.target_id, "message");
      else if (n.kind === "batch") {
        const b = byId("batches", n.target_id);
        if (b) openMessage(b.anchor, "batch", "batch-runs");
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
